"""任务对象与任务队列。任务按顺序逐本处理，状态持久化在 data/jobs/<id>/job.json。"""
from __future__ import annotations

import json
import queue
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from .config import DEFAULT_OPTIONS, JOBS_DIR
from .llm import Cancelled, ProcRegistry
from .pipeline import Paused, run_job

STAGES = ["ocr", "outline", "proofread", "build"]
WEIGHTS = {"ocr": 0.55, "outline": 0.03, "proofread": 0.37, "build": 0.05}
QUOTA_RETRY_SECONDS = 15 * 60


class Job:
    def __init__(self, manager: "JobManager", job_id: str, filename: str, options: dict):
        self.manager = manager
        self.id = job_id
        self.filename = filename
        self.options = {**DEFAULT_OPTIONS, **(options or {})}
        if self.options.get("proofread") not in ("off", "fast", "careful"):      # 第一版的 vision / text
            self.options["proofread"] = "fast"
        self.options.pop("effort", None)
        self.dir = JOBS_DIR / job_id
        self.pdf_path = self.dir / "source.pdf"
        self.source = ""                # 直接转换本机上的 PDF（不复制）时的原文件路径
        self.ref = ""                   # 调用方自己的标识（如 AI Reader 里的图书 id），原样带回
        self.status = "queued"          # queued / running / paused / done / error / canceled
        self.stage = ""
        self.message = "排队中"
        self.error = ""
        self.pause_reason = ""
        self.paused_at = 0.0
        self.created = time.time()
        self.started = 0.0
        self.elapsed = 0.0              # 累计运行秒数（不含排队、暂停）
        self.stages = {s: {"done": 0, "total": 0, "started": 0.0, "at": 0.0} for s in STAGES}
        self.page_count = 0
        self.total_pages = 0
        self.title = ""
        self.author = ""
        self.outputs: dict[str, str] = {}
        self.stats: dict = {}
        self.usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        self.warnings = 0
        self.size = 0
        self.registry = ProcRegistry()
        self._lock = threading.Lock()
        self._last_save = 0.0

    def set_source(self, path: str, ref: str = ""):
        """记下原文件位置。任务目录里没有 source.pdf 副本时，就直接读原文件。"""
        self.source = path or ""
        if ref:
            self.ref = ref
        if self.source and not (self.dir / "source.pdf").exists():
            self.pdf_path = Path(self.source)

    # ---- 状态更新（由流水线线程调用）
    def touch(self, force: bool = False):
        self.manager.bump()
        now = time.time()
        if force or now - self._last_save > 2:
            self._last_save = now
            self.save()

    def set_stage(self, stage: str, message: str = ""):
        self.stage = stage
        st = self.stages[stage]
        if not st["started"]:
            st["started"] = time.time()
        if message:
            self.message = message
        self.touch(force=True)

    def set_message(self, message: str):
        self.message = message
        self.touch()

    def progress(self, stage: str, done: int, total: int, message: str = ""):
        st = self.stages[stage]
        if not st["started"]:
            st["started"] = time.time()
        if done > st["done"] and not st.get("base_at"):
            st["base_at"], st["base_done"] = time.time(), st["done"]     # 本次运行的起点，用于估算剩余时间
        st["done"], st["total"], st["at"] = done, total, time.time()
        if message:
            self.message = message
        self.touch()

    def log(self, text: str):
        line = f"{time.strftime('%H:%M:%S')}  {text}\n"
        with self._lock:
            with open(self.dir / "job.log", "a", encoding="utf-8") as f:
                f.write(line)

    def add_usage(self, res):
        with self._lock:
            self.usage["calls"] += 1
            self.usage["input_tokens"] += res.input_tokens
            self.usage["output_tokens"] += res.output_tokens

    # ---- 序列化
    def percent(self) -> float:
        if self.status == "done":
            return 100.0
        weights = dict(WEIGHTS)
        if self.options.get("proofread") == "off":
            weights = {"ocr": 0.94, "outline": 0, "proofread": 0, "build": 0.06}
        total = 0.0
        for s in STAGES:
            st = self.stages[s]
            if st["total"]:
                total += weights[s] * min(1.0, st["done"] / st["total"])
        return round(total * 100, 1)

    def eta(self) -> int | None:
        """剩余时间。OCR 和校对同时进行，取两者中更晚结束的那个。"""
        if self.status != "running":
            return None
        best = None
        for s in ("ocr", "proofread"):
            st = self.stages[s]
            if not st["total"] or st["done"] >= st["total"]:
                continue
            gained = st["done"] - st.get("base_done", 0)
            if not st.get("base_at") or gained < 8 or st["at"] <= st["base_at"]:
                return None
            left = (st["at"] - st["base_at"]) / gained * (st["total"] - st["done"])
            best = max(best or 0, left)
        return int(best) if best is not None else None

    def to_dict(self) -> dict:
        running_for = (time.time() - self.started) if self.status == "running" and self.started else 0
        return {
            "id": self.id, "filename": self.filename, "title": self.title, "author": self.author,
            "status": self.status, "stage": self.stage, "message": self.message, "error": self.error,
            "pause_reason": self.pause_reason, "created": self.created,
            "elapsed": int(self.elapsed + running_for), "eta": self.eta(), "percent": self.percent(),
            "stages": {s: {"done": v["done"], "total": v["total"]} for s, v in self.stages.items()},
            "page_count": self.page_count, "total_pages": self.total_pages, "options": self.options,
            "outputs": self.outputs, "stats": self.stats, "usage": self.usage, "warnings": self.warnings,
            "size": self.size, "source": self.source, "ref": self.ref,
        }

    def save(self):
        data = self.to_dict()
        data["elapsed"] = self.elapsed
        data["paused_at"] = self.paused_at
        tmp = self.dir / "job.json.tmp"
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.dir / "job.json")
        except OSError:
            pass

    @classmethod
    def load(cls, manager: "JobManager", path: Path) -> "Job":
        d = json.loads(path.read_text("utf-8"))
        job = cls(manager, d["id"], d["filename"], d.get("options") or {})
        for k in ("status", "stage", "message", "error", "pause_reason", "created", "page_count", "total_pages",
                  "title", "author", "outputs", "stats", "usage", "warnings", "size", "elapsed", "paused_at", "ref"):
            if k in d:
                setattr(job, k, d[k])
        job.set_source(d.get("source") or "")
        for s, v in (d.get("stages") or {}).items():
            if s in job.stages:
                job.stages[s].update({"done": v.get("done", 0), "total": v.get("total", 0)})
        if job.status in ("running", "queued"):      # 上次没跑完（服务被关掉）
            job.status = "paused"
            job.pause_reason = "restart"
            job.message = "服务重启过，点“继续”从断点接着转换"
        return job


class JobManager:
    def __init__(self):
        self.jobs: dict[str, Job] = {}
        self.version = 0
        self._q: queue.Queue[str] = queue.Queue()
        self._lock = threading.Lock()
        for f in sorted(JOBS_DIR.glob("*/job.json")):
            try:
                job = Job.load(self, f)
                self.jobs[job.id] = job
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        threading.Thread(target=self._worker, daemon=True, name="job-worker").start()
        threading.Thread(target=self._auto_resume, daemon=True, name="quota-retry").start()

    def bump(self):
        self.version += 1

    def list(self) -> list[dict]:
        return [j.to_dict() for j in sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)]

    def create(self, filename: str, options: dict) -> Job:
        job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        job = Job(self, job_id, filename, options)
        job.dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self.jobs[job_id] = job
        return job

    def enqueue(self, job: Job):
        job.status = "queued"
        job.error = ""
        job.pause_reason = ""
        job.message = "排队中"
        job.registry = ProcRegistry()
        job.touch(force=True)
        self._q.put(job.id)

    def cancel(self, job: Job):
        if job.status in ("running", "queued", "paused"):
            was_running = job.status == "running"
            job.registry.kill_all()
            if not was_running:
                job.status = "canceled"
                job.message = "已取消"
                job.touch(force=True)

    def delete(self, job: Job):
        job.registry.kill_all()
        with self._lock:
            self.jobs.pop(job.id, None)

        def rm():
            for _ in range(20):
                if job.status != "running":
                    break
                time.sleep(0.5)
            shutil.rmtree(job.dir, ignore_errors=True)

        threading.Thread(target=rm, daemon=True).start()
        self.bump()

    def shutdown(self):
        """服务要退出了：停掉所有 OCR、校对子进程（任务下次可以从断点继续）。"""
        for job in list(self.jobs.values()):
            job.registry.kill_all()

    # ---- 后台线程
    def _worker(self):
        while True:
            job_id = self._q.get()
            job = self.jobs.get(job_id)
            if not job or job.status != "queued":
                continue
            job.status = "running"
            job.started = time.time()
            for st in job.stages.values():
                st.pop("base_at", None)
                st.pop("base_done", None)
            job.message = "开始转换"
            job.log(f"开始处理（OCR 档位 {job.options['tier']}，校对 {job.options.get('proofread')}，模型 {job.options.get('model')}）")
            job.touch(force=True)
            try:
                run_job(job)
                job.status = "done"
                job.stage = "done"
                job.message = "转换完成"
            except Cancelled:
                job.status = "canceled"
                job.message = "已取消，可点“继续”从断点接着转换"
                job.log("任务被取消")
            except Paused as e:
                job.status = "paused"
                job.pause_reason = "quota"
                job.paused_at = time.time()
                job.message = f"{e}。已完成的部分已保存，约 15 分钟后自动重试；也可以点“直接生成”，没校对到的部分用 OCR 原文。"
                job.log(f"暂停：{e}")
            except Exception as e:  # noqa: BLE001
                if job.registry.cancelled.is_set():
                    job.status = "canceled"
                    job.message = "已取消"
                else:
                    job.status = "error"
                    job.error = str(e)[:800]
                    job.message = "转换出错"
                    job.log("出错：" + traceback.format_exc())
            finally:
                job.options.pop("finish_now", None)
                job.elapsed += time.time() - job.started
                job.started = 0.0
                if job.id in self.jobs:
                    job.touch(force=True)

    def _auto_resume(self):
        while True:
            time.sleep(30)
            for job in list(self.jobs.values()):
                if job.status == "paused" and job.pause_reason == "quota" and time.time() - job.paused_at > QUOTA_RETRY_SECONDS:
                    job.log("自动重试")
                    self.enqueue(job)
