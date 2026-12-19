"""转换流水线：OCR ∥ 分批校对 → 全书结构 → 排版整理 → 生成 EPUB。

和第一版相比的几处关键变化（为什么上一版一本 1600 页的书两小时都转不完、还耗光额度）：

- OCR 同时开几个子进程；页面一识别出来就送去校对，两件事并行，而不是先等 OCR 全部结束。
- 模型不再把正文重写一遍，只输出“修改清单”（改哪个错字、哪两段要接起来、哪一块是页眉），
  由程序应用到 OCR 原文上。输出量降到原来的几十分之一，默认也不再发送整页扫描图。
- 页眉页脚、目录页、全半角标点、图题、标题层级、跨页段落都由程序处理，不消耗额度。
- 每一步的中间结果都落盘，任务中断（取消、额度用完、关机）后从断点继续；
  额度用完时也可以选择“直接生成”，没校对到的部分用 OCR 原文加程序整理。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import blocks as B
from . import outline as O
from . import prompts
from .config import MODEL_NAMES, ROOT, subprocess_env
from .epub import BookMeta, build_epub, validate_epub
from .llm import Cancelled, LLMError, QuotaError, call_with_retry, image_block, text_block
from .ocr_worker import parse_page_spec

_IMG_REF = re.compile(r"!\[[^\]]*\]\((images/[^)\s]+)\)")
OCR_BATCH = 8


class Paused(Exception):
    """任务需要暂停（额度用完等），之后可继续。"""


def proof_mode(job) -> str:
    """off / fast / careful。旧任务里的 vision、text 都按 fast 处理。"""
    m = job.options.get("proofread", "fast")
    return m if m in ("off", "fast", "careful") else "fast"


# ---------------------------------------------------------------- OCR

def _gpu_free_mb() -> int | None:
    try:
        p = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        vals = [int(x) for x in p.stdout.decode("ascii", "ignore").split() if x.strip().isdigit()]
        return max(vals) if vals else None
    except Exception:  # noqa: BLE001
        return None


def ocr_worker_count(tier: str, n_batches: int, setting) -> int:
    """同时开几个 OCR 进程。每个进程的视觉模型约占 3.7 GB 显存。"""
    if str(setting).isdigit():
        n = int(setting)
    elif tier == "basic":
        n = 3 if (os.cpu_count() or 4) >= 12 else 2
    else:
        free = _gpu_free_mb()
        n = 1 if free is None else 3 if free >= 11500 else 2 if free >= 7800 else 1
    return max(1, min(n, 4, max(1, n_batches // 2)))


class OcrRunner:
    """在后台跑 OCR 子进程，随时可以查询哪些页已经识别完。"""

    def __init__(self, job):
        import pypdfium2 as pdfium

        self.job = job
        doc = pdfium.PdfDocument(str(job.pdf_path))
        try:
            self.total_pages = len(doc)
        finally:
            doc.close()
        self.pages = parse_page_spec(job.options.get("pages", "") or "", self.total_pages)
        self.page_dir = job.dir / "ocr" / "pages"
        self.done: set[int] = {p for p in self.pages if (self.page_dir / f"p{p:04d}.json").exists()}
        self.error = ""
        self.finished = threading.Event()
        self._lock = threading.Lock()
        self._base = len(self.done)

    def start(self) -> None:
        job = self.job
        job.page_count, job.total_pages = len(self.pages), self.total_pages
        job.set_stage("ocr", message="正在准备 OCR…")
        job.progress("ocr", len(self.done), len(self.pages))
        threading.Thread(target=self._run, daemon=True, name="ocr-runner").start()

    def _run(self) -> None:
        job = self.job
        try:
            workers = None
            for attempt in range(2):
                todo = [p for p in self.pages if p not in self.done]
                if not todo or job.registry.cancelled.is_set():
                    break
                batches: list[list[int]] = []
                for p in todo:
                    if batches and len(batches[-1]) < OCR_BATCH and batches[-1][-1] == p - 1:
                        batches[-1].append(p)
                    else:
                        batches.append([p])
                if workers is None:
                    workers = ocr_worker_count(job.options.get("tier", "standard"), len(batches), job.options.get("ocr_workers", "auto"))
                    job.log(f"OCR：{len(todo)} 页待识别，同时运行 {workers} 个识别进程")
                err = self._round(batches, workers)
                missing = [p for p in self.pages if p not in self.done]
                if not missing or job.registry.cancelled.is_set():
                    break
                if attempt == 0 and workers > 1:
                    job.log(f"⚠ 有识别进程异常退出（{err[:200] or '原因未知'}），改用 1 个进程重试剩下的 {len(missing)} 页")
                    workers = 1
                    continue
                self.error = err or "OCR 进程异常退出"
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.finished.set()

    def _round(self, batches: list[list[int]], workers: int) -> str:
        job = self.job
        errors: list[str] = []
        threads = []
        for i in range(workers):
            mine = batches[i::workers]
            if not mine:
                continue
            spec = ",".join(f"{b[0]}-{b[-1]}" for b in mine)
            t = threading.Thread(target=self._worker, args=(i, spec, errors), daemon=True, name=f"ocr-{i}")
            t.start()
            threads.append(t)
            time.sleep(1.5 if workers > 1 else 0)      # 错开模型加载，避免同时抢显存
        for t in threads:
            t.join()
        return "；".join(dict.fromkeys(errors))

    def _worker(self, idx: int, spec: str, errors: list[str]) -> None:
        job = self.job
        cmd = [sys.executable, "-m", "app.ocr_worker", "--pdf", str(job.pdf_path), "--out", str(job.dir),
               "--tier", job.options.get("tier", "standard"), "--pages", spec, "--batch", str(OCR_BATCH)]
        log_path = job.dir / ("ocr.log" if idx == 0 else f"ocr{idx}.log")
        error = ""
        with open(log_path, "ab") as logf:
            proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=logf, env=subprocess_env(),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            job.registry.add(proc)
            try:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    kind = ev.get("event")
                    if kind == "ocr":
                        with self._lock:
                            self.done.update(p for p in ev.get("pages", []) if (self.page_dir / f"p{p:04d}.json").exists())
                            n = len(self.done)
                        job.progress("ocr", n, len(self.pages), message=f"OCR 识别 {n}/{len(self.pages)} 页")
                    elif kind == "status" and len(self.done) == self._base:
                        job.set_message(ev.get("message", ""))
                    elif kind == "error":
                        error = ev.get("message", "")
                proc.wait()
            finally:
                job.registry.discard(proc)
        if proc.returncode != 0 and not job.registry.cancelled.is_set():
            if not error:
                try:
                    error = log_path.read_text("utf-8", "replace")[-400:]
                except OSError:
                    error = f"退出码 {proc.returncode}"
            errors.append(error)

    def record(self, page: int) -> dict:
        return json.loads((self.page_dir / f"p{page:04d}.json").read_text("utf-8"))


# ---------------------------------------------------------------- 页面图像（只在需要时渲染）

_render_lock = threading.Lock()


def page_image(job, page: int, long_side: int = 1568) -> Path:
    """把某一页渲染成 JPEG，供模型对照或做封面。1568 像素是 Claude 不再缩小图片的上限。"""
    target = job.dir / "pages" / f"p{page:04d}_{long_side}.jpg"
    if target.exists():
        return target
    import pypdfium2 as pdfium

    with _render_lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        doc = pdfium.PdfDocument(str(job.pdf_path))
        try:
            pg = doc[page - 1]
            w, h = pg.get_size()
            img = pg.render(scale=min(long_side / max(w, h), 4.0)).to_pil().convert("RGB")
            tmp = target.with_suffix(".tmp")
            img.save(tmp, "JPEG", quality=80, optimize=True)
            tmp.replace(target)
        finally:
            doc.close()
    return target


# ---------------------------------------------------------------- 旧版结果（整页重写的 Markdown）继续利用

def load_legacy(job) -> dict[int, tuple[list[int], str]]:
    """第一版把每批页面重写成 chunks/cNNNN.md。这些结果质量很高、也花了不少额度，直接沿用。
    返回 {该批第一页: (该批全部页码, markdown)}。"""
    plan_path = job.dir / "chunks" / "plan.json"
    if not plan_path.exists():
        return {}
    try:
        plan = json.loads(plan_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out = {}
    for i, pages in enumerate(plan):
        f = job.dir / "chunks" / f"c{i + 1:04d}.md"
        if pages and f.exists():
            out[int(pages[0])] = ([int(p) for p in pages], f.read_text("utf-8"))
    return out


def legacy_blocks(md: str, page: int) -> list[B.Block]:
    t = md.strip()
    if not t or t.replace("<!--EMPTY-->", "").strip() == "":
        return []
    cont = t.startswith("<!--CONTINUE-->")
    t = t.replace("<!--CONTINUE-->", "").replace("<!--EMPTY-->", "").strip()
    bl = B.split_blocks(t, page)
    if cont and bl and bl[0].kind == "text":
        bl[0].join = True
    return bl


# ---------------------------------------------------------------- 分批校对

@dataclass
class Chunk:
    pages: list[int]
    recs: list[dict]
    tail: str
    key: str = ""
    ops: list | None = None
    status: str = "todo"        # todo / done / failed / skip
    stat: dict = field(default_factory=dict)


def chunk_blocks(recs: list[dict]) -> list[B.Block]:
    bl = [b for r in recs for b in B.split_blocks(r["markdown"], r["page"])]
    B.number_blocks(bl)
    return bl


class Proofreader:
    """页面按顺序喂进来，凑够一批就交给模型找错；结果是每批一份修改清单。"""

    def __init__(self, job, total: int):
        self.job = job
        self.mode = proof_mode(job)
        self.model = job.options.get("model", "sonnet")
        self.skip = self.mode == "off" or bool(job.options.get("finish_now"))
        self.total = total
        self.max_pages, self.max_chars = (4, 9000) if self.mode == "careful" else (12, 15000)
        self.dir = job.dir / "proof"
        self.dir.mkdir(exist_ok=True)
        self.legacy = load_legacy(job)
        self.legacy_cover = {p: first for first, (pages, _) in self.legacy.items() for p in pages}
        self.chunks: list[Chunk] = []
        self.paused = ""
        self.settled = 0                # 已经有结论的页数（校对完、无需校对、或跳过）
        self.auto_pages: set[int] = set()   # 目录页、空白页：不送模型
        self._cur: list[dict] = []
        self._chars = 0
        self._tail = ""
        self._lock = threading.Lock()
        self._look_budget = max(6, total // 12)
        self._pool = ThreadPoolExecutor(max_workers=max(1, min(8, int(job.options.get("concurrency", 4)))),
                                        thread_name_prefix="proof")
        self._title = re.sub(r"\.pdf$", "", job.filename, flags=re.I)
        if self.mode != "off":
            job.progress("proofread", 0, total)

    # -- 喂页面
    def feed(self, recs: list[dict], final: bool = False) -> None:
        for r in recs:
            p, md = r["page"], r["markdown"]
            if p in self.legacy_cover:
                self._close()
                if self.legacy_cover[p] == p:
                    lines = [ln for ln in self.legacy[p][1].strip().split("\n") if ln.strip() and not ln.startswith("<!--")]
                    self._tail = lines[-1][-300:] if lines else self._tail
                self._settle(1)
                continue
            if not md.strip() or B.is_toc_page(md):
                self.auto_pages.add(p)
                self._settle(1)
                continue
            if self._cur and (len(self._cur) >= self.max_pages or self._chars + len(md) > self.max_chars):
                self._close()
            self._cur.append(r)
            self._chars += len(md)
        if final:
            self._close()

    def _close(self) -> None:
        if not self._cur:
            return
        recs, self._cur, self._chars = self._cur, [], 0
        ch = Chunk([r["page"] for r in recs], recs, self._tail)
        bl = chunk_blocks(recs)
        body = B.render_for_llm(bl)
        ch.key = hashlib.sha1(f"{self.mode}\n{ch.tail}\n{body}".encode("utf-8")).hexdigest()[:16]
        texts = [b.text for b in bl if b.kind == "text"]
        self._tail = texts[-1][-300:] if texts else ""
        self.chunks.append(ch)
        saved = self._path(ch)
        if saved.exists():
            try:
                data = json.loads(saved.read_text("utf-8"))
                if data.get("key") == ch.key:
                    ch.ops, ch.status = data.get("ops") or [], "done"
            except (OSError, json.JSONDecodeError):
                pass
        if ch.status == "done":
            self._settle(len(ch.pages))
        elif self.skip:
            ch.status = "skip"
            self._settle(len(ch.pages))
        elif self.paused:
            ch.status = "skip"
        else:
            self._pool.submit(self._work, ch, bl, body)

    def _path(self, ch: Chunk) -> Path:
        return self.dir / f"{ch.pages[0]:04d}-{ch.pages[-1]:04d}.json"

    def _settle(self, n: int) -> None:
        if self.mode == "off":
            return
        with self._lock:
            self.settled += n
            done = self.settled
        self.job.progress("proofread", done, self.total)

    # -- 调用模型
    def _call(self, system: str, content: list[dict], label: str):
        job = self.job
        try:
            res = call_with_retry(system, content, model=self.model, effort="low", registry=job.registry, attempts=2,
                                  on_retry=lambda n, e: job.log(f"{label} 重试第 {n} 次：{str(e)[:160]}"))
        except QuotaError as e:
            self.paused = str(e)[:200]
            return None
        job.add_usage(res)
        return res

    def _work(self, ch: Chunk, bl: list[B.Block], body: str) -> None:
        job = self.job
        label = f"第 {ch.pages[0]}–{ch.pages[-1]} 页"
        try:
            if self.paused or job.registry.cancelled.is_set():
                ch.status = "skip"
                return
            careful = self.mode == "careful"
            content = [text_block(prompts.book_block(job.title or self._title))]
            if careful:
                content += [image_block(page_image(job, p)) for p in ch.pages]
            content.append(text_block(prompts.pages_block(body, ch.tail, ch.pages, careful)))
            res = self._call(prompts.proofread_system(careful, not careful), content, label)
            if res is None:
                ch.status = "skip"
                return
            ops, bad = B.parse_ops(res.text)
            if not ops and bad:
                job.log(f"⚠ {label}：模型的输出不是修改清单，这一批保留 OCR 原文")
                job.warnings += 1
                ch.status = "failed"
                return
            look = sorted({int(op[1]) for op in ops if op[0] == "look" and len(op) > 1 and str(op[1]).isdigit()} & set(ch.pages))
            ops = [op for op in ops if op[0] != "look"]
            if look and not careful:
                ops += self._recheck(ch, bl, ops, look[:3], label)
            ch.ops, ch.status = ops, "done"
            tmp = self._path(ch).with_suffix(".tmp")
            tmp.write_text(json.dumps({"key": ch.key, "pages": ch.pages, "ops": ops}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path(ch))
        except Cancelled:
            ch.status = "skip"
        except LLMError as e:
            job.log(f"⚠ {label} 校对失败，这一批保留 OCR 原文：{str(e)[:200]}")
            job.warnings += 1
            ch.status = "failed"
        except Exception as e:  # noqa: BLE001
            job.log(f"⚠ {label} 校对出错（{type(e).__name__}: {e}），这一批保留 OCR 原文")
            job.warnings += 1
            ch.status = "failed"
        finally:
            if ch.status != "skip" or not self.paused:
                self._settle(len(ch.pages))

    def _recheck(self, ch: Chunk, bl: list[B.Block], ops: list, pages: list[int], label: str) -> list:
        """模型说某几页不看原图修不好：把这几页的扫描图发过去再核对一次。"""
        with self._lock:
            if self._look_budget < len(pages):
                return []
            self._look_budget -= len(pages)
        patched = copy.deepcopy(bl)
        B.apply_ops(patched, ops)
        sub = [b for b in patched if b.page in pages and not b.drop]
        if not sub:
            return []
        content = [text_block(prompts.book_block(self.job.title or self._title))]
        content += [image_block(page_image(self.job, p)) for p in pages]
        content.append(text_block(prompts.pages_block(B.render_for_llm(sub), "", pages, True)))
        res = self._call(prompts.proofread_system(True, False), content, label + "（对照原图）")
        if res is None:
            return []
        more, _ = B.parse_ops(res.text)
        more = [op for op in more if op[0] in ("fix", "set")]
        self.job.log(f"{label}：对照第 {'、'.join(map(str, pages))} 页原图复核，补充 {len(more)} 处修改")
        return more

    def wait(self) -> None:
        self._pool.shutdown(wait=True)

    def abort(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------- 全书的块

def book_blocks(recs: list[dict], proof: Proofreader) -> dict[int, list[B.Block]]:
    """全书每页的块。目录页整页标记为删除；沿用旧版结果的页直接用旧版 Markdown。"""
    out: dict[int, list[B.Block]] = {}
    hid = 0
    for r in recs:
        p = r["page"]
        if p in proof.legacy_cover:
            bl = legacy_blocks(proof.legacy[p][1], p) if proof.legacy_cover[p] == p else []
        else:
            bl = B.split_blocks(r["markdown"], p)
            if p in proof.auto_pages:
                for b in bl:
                    b.drop = True
        for b in bl:
            if b.kind == "heading" and not b.drop:
                b.hid = hid
                hid += 1
        out[p] = bl
    return out


# ---------------------------------------------------------------- 结构分析

def guess_title(filename: str) -> str:
    stem = Path(filename).stem
    return re.sub(r"[_\-\s]*(扫描版|影印版|高清|完整版|带书签|OCR|清晰版)\S*$", "", stem).strip() or stem


def analyze_outline(job, recs: list[dict], page_blocks: dict[int, list[B.Block]], use_llm: bool) -> dict:
    heads = [b for r in recs for b in page_blocks[r["page"]] if b.kind == "heading" and b.hid >= 0]
    key = hashlib.sha1("\n".join(f"{b.page}\t{b.text}" for b in heads).encode("utf-8")).hexdigest()[:16]
    path = job.dir / "outline.json"
    if path.exists():
        try:
            saved = json.loads(path.read_text("utf-8"))
            if "key" not in saved:                      # 第一版的大纲格式不同，留个备份
                path.replace(job.dir / "outline.v1.json")
            if saved.get("key") == key and (saved.get("source") == "llm" or not use_llm):
                saved["levels"] = {int(k): v for k, v in saved["levels"].items()}
                saved["fixes"] = {int(k): v for k, v in saved.get("fixes", {}).items()}
                return saved
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            pass

    sample = "".join(r["markdown"] for r in recs[:40])
    cjk = len(re.findall(f"[{B.CJK}]", sample))
    bookmarks = O.read_bookmarks(job.pdf_path)
    outline = {
        "key": key, "source": "fallback", "title": guess_title(job.filename), "subtitle": "", "author": "",
        "publisher": "", "language": "zh-CN" if cjk > len(sample) * 0.15 else "en", "headers": [],
        "levels": O.fallback_levels(heads, bookmarks), "fixes": {},
    }
    if use_llm:
        job.set_stage("outline", message="正在分析全书结构…")
        job.progress("outline", 0, 1)
        front, used = [], 0
        for r in recs[:16]:
            piece = f"[第 {r['page']} 页]\n{r['markdown']}"
            if used + len(piece) > 12000:
                break
            front.append(piece)
            used += len(piece)
        listed, size = [], 0
        for b in heads:
            size += len(b.text) + 12
            if size > 90000:
                break
            listed.append((b.hid, b.page, b.text[:80]))
        user = prompts.outline_user("\n\n".join(front), bookmarks[:400], listed, len(recs), job.filename)
        model = job.options.get("model", "sonnet")
        try:
            res = call_with_retry(prompts.OUTLINE_SYSTEM, [text_block(user)], model="sonnet" if model == "haiku" else model,
                                  effort="medium", registry=job.registry, attempts=2,
                                  on_retry=lambda n, e: job.log(f"结构分析重试第 {n} 次：{str(e)[:160]}"))
            job.add_usage(res)
            meta, levels = O.parse_outline(res.text)
            if not levels and listed:
                raise ValueError("模型没有按格式给出标题层级")
            for k in ("title", "subtitle", "author", "publisher", "language"):
                if meta.get(k):
                    outline[k] = meta[k]
            outline["headers"] = [h.strip() for h in re.split(r"[|｜]", meta.get("headers", "")) if h.strip()][:30]
            for hid, (lv, text) in levels.items():
                outline["levels"][hid] = lv
                if text:
                    outline["fixes"][hid] = text
            outline["source"] = "llm"
            n_real = sum(1 for v in outline["levels"].values() if v >= 1)
            job.log(f"结构分析完成：《{outline['title']}》，{len(heads)} 个疑似标题中 {n_real} 个进目录")
        except QuotaError as e:
            job.log(f"结构分析时额度不足，先按书签和编号样式定标题层级：{str(e)[:120]}")
        except (LLMError, ValueError) as e:
            job.log(f"结构分析失败，改按书签和编号样式定标题层级：{str(e)[:200]}")
        job.progress("outline", 1, 1)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(outline, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return outline


# ---------------------------------------------------------------- 拼成全书

def assemble_book(job, recs: list[dict], page_blocks: dict[int, list[B.Block]], proof: Proofreader, outline: dict) -> str:
    total = {"fix": 0, "set": 0, "join": 0, "drop": 0, "head": 0, "skipped": 0}
    llm_pages: set[int] = set()
    for ch in proof.chunks:
        if ch.ops is None:
            continue
        bl = [b for p in ch.pages for b in page_blocks[p]]
        B.number_blocks(bl)
        stat = B.apply_ops(bl, ch.ops)
        for k in total:
            total[k] += stat[k]
        llm_pages.update(ch.pages)
    for p in page_blocks:
        page_blocks[p] = B.expand(page_blocks[p])

    ordered = [b for r in recs for b in page_blocks[r["page"]]]
    fresh = [r for r in recs if r["page"] not in proof.legacy_cover]

    # 没有经过模型的页：按标点规则判断跨页段落
    prev: B.Block | None = None
    for r in recs:
        live = [b for b in page_blocks[r["page"]] if not b.drop]
        if live and prev is not None and r["page"] not in llm_pages and r["page"] not in proof.legacy_cover:
            if B.looks_continued(prev, live[0]):
                live[0].join = True
                total["join"] += 1
        if live:
            prev = live[-1]

    for r in fresh:
        notes = [e["text"] for e in r.get("extras", []) if e["type"] in ("page_footnote", "footnote")]
        if notes:
            B.attach_footnotes(page_blocks[r["page"]], r["page"], notes)

    O.apply_levels(ordered, outline["levels"], outline.get("fixes"))
    headers = B.find_running_headers(fresh, outline.get("headers"))
    B.drop_running_headers(ordered, headers, exempt=set(proof.legacy_cover))
    B.typeset(ordered)

    raw_pages = len([r for r in fresh if r["page"] not in llm_pages and r["page"] not in proof.auto_pages])
    job.stats_proof = {**total, "llm_pages": len(llm_pages) + sum(1 for r in recs if r["page"] in proof.legacy_cover), "raw_pages": raw_pages if proof.mode != "off" else 0,
                       "toc_pages": len(proof.auto_pages)}
    if proof.mode != "off":
        job.log(f"校对汇总：改正 {total['fix'] + total['set']} 处，接合 {total['join']} 个被拆开的段落，"
                f"去掉 {total['drop']} 个非正文块" + (f"，{total['skipped']} 条无法定位的修改已忽略" if total["skipped"] else ""))
        if raw_pages:
            job.log(f"⚠ 有 {raw_pages} 页没有经过模型校对（额度不足或请求失败），用的是 OCR 原文加程序整理")
            job.warnings += 1
    return B.assemble(ordered, page_marks=True)


# ---------------------------------------------------------------- 生成

def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s).strip(" .")
    return s[:80] or "book"


def build_outputs(job, md: str, outline: dict, first_page: int) -> None:
    job.set_stage("build", message="正在生成 EPUB…")
    job.progress("build", 0, 1)
    out_dir = job.dir / "output"
    out_dir.mkdir(exist_ok=True)
    title = outline.get("title") or Path(job.filename).stem
    full_title = f"{title}：{outline['subtitle']}" if outline.get("subtitle") else title
    meta = BookMeta(title=full_title, author=outline.get("author", ""), publisher=outline.get("publisher", ""),
                    language=outline.get("language") or "zh-CN")
    marked_md, md = md, B.strip_page_marks(md)      # 页码标记只进 EPUB，导出的 Markdown 里不要
    (job.dir / "book.md").write_text(md, encoding="utf-8")

    cover = None
    if job.options.get("cover", True):
        try:
            cover = page_image(job, first_page, 2000)
        except Exception as e:  # noqa: BLE001
            job.log(f"封面渲染失败，不使用封面：{e}")
    base = safe_name(title)
    for old in out_dir.glob("*"):
        if old.is_file():
            old.unlink()
    epub_path = out_dir / f"{base}.epub"
    stats = build_epub(marked_md, job.dir / "ocr" / "images", epub_path, meta, cover=cover,
                       math_format=job.options.get("math", "mathml"), log=job.log)
    problems = validate_epub(epub_path)
    for p in problems[:10]:
        job.log(f"⚠ EPUB 自检：{p}")
    if stats["formula_failures"]:
        job.log(f"⚠ 有 {stats['formula_failures']} 个公式无法转换，已保留 LaTeX 原文")
    if stats["missing_images"]:
        job.log(f"⚠ 有 {len(stats['missing_images'])} 处图片引用找不到文件")
    job.warnings += len(problems) + stats["formula_failures"] + len(stats["missing_images"])

    md_zip = out_dir / f"{base}.md.zip"
    used = set(_IMG_REF.findall(md))
    with zipfile.ZipFile(md_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{base}.md", md)
        for ref in sorted(used):
            f = job.dir / "ocr" / ref
            if f.exists():
                z.write(f, ref)

    job.title = full_title
    job.author = meta.author
    job.outputs = {"epub": epub_path.name, "md": md_zip.name}
    job.stats = {**stats, **getattr(job, "stats_proof", {})}
    job.progress("build", 1, 1)
    job.log(f"完成：{stats['sections']} 个章节文件，{stats['toc_entries']} 条目录，{stats['images']} 张图，{stats['formulas']} 个公式，"
            f"{stats['pages']} 个原书页码标记")


def run_job(job) -> None:
    """执行（或继续）一个任务。异常由调用方按类型处理。"""
    t0 = time.time()
    job.warnings = 0
    mode = proof_mode(job)
    finish_now = bool(job.options.get("finish_now"))
    ocr = OcrRunner(job)
    if not ocr.pages:
        raise RuntimeError("页码范围内没有页面")
    proof = Proofreader(job, len(ocr.pages))
    if proof.legacy:
        job.log(f"沿用上一版已经校对好的 {len(set(proof.legacy_cover) & set(ocr.pages))} 页")
    ocr.start()

    recs: list[dict] = []
    try:
        while True:
            finished = ocr.finished.is_set()
            new = []
            while len(recs) + len(new) < len(ocr.pages) and ocr.pages[len(recs) + len(new)] in ocr.done:
                new.append(ocr.record(ocr.pages[len(recs) + len(new)]))
            if new:
                recs.extend(new)
                proof.feed(new)
            if job.registry.cancelled.is_set():
                raise Cancelled()
            if finished and len(recs) == len(ocr.pages):
                break
            if finished and not new:
                break
            ocr.finished.wait(0.5)
        if len(recs) < len(ocr.pages):
            raise RuntimeError(f"OCR 失败：{ocr.error or '有页面没有识别出来'}")
        job.progress("ocr", len(recs), len(recs))
        if not any(r["markdown"].strip() for r in recs):
            raise RuntimeError("OCR 没有识别出任何文字，请确认 PDF 没有加密或损坏")
        proof.feed([], final=True)
        if mode != "off":
            job.set_stage("proofread", message=f"{MODEL_NAMES.get(proof.model, proof.model)} 正在校对…")

        page_blocks = book_blocks(recs, proof)
        outline = analyze_outline(job, recs, page_blocks, use_llm=mode != "off" and not finish_now and not proof.paused)
        job.title = outline.get("title") or job.title
        job.touch()
        if mode != "off":
            job.set_stage("proofread", message=f"{MODEL_NAMES.get(proof.model, proof.model)} 正在校对…")
        proof.wait()
    except BaseException:
        proof.abort()
        raise
    if job.registry.cancelled.is_set():
        raise Cancelled()
    if proof.paused and not finish_now:
        raise Paused(f"订阅额度暂时用完或被限流：{proof.paused}")
    if mode != "off":
        job.progress("proofread", len(recs), len(recs))

    md = assemble_book(job, recs, page_blocks, proof, outline)
    build_outputs(job, md, outline, ocr.pages[0])
    job.log(f"本次运行用时 {int(time.time() - t0)} 秒")
