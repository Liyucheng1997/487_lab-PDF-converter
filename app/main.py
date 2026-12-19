"""网页服务：上传 PDF、查看进度、下载成品。只监听本机。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import DEFAULT_OPTIONS, MINERU_HOME, MODEL_NAMES, TOOLS_DIR, WEB_DIR
from .jobs import JobManager
from .llm import auth_status

app = FastAPI(title="PDF 转 EPUB")
manager = JobManager()

_ALLOWED = {
    "tier": {"basic", "standard", "advanced"},
    "proofread": {"fast", "careful", "off"},
    "model": {"haiku", "sonnet", "opus"},
    "ocr_workers": {"auto", "1", "2", "3"},
    "math": {"mathml", "svg"},
}


def clean_options(raw: str) -> dict:
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        data = {}
    opts = dict(DEFAULT_OPTIONS)
    for k, allowed in _ALLOWED.items():
        if str(data.get(k)) in allowed:
            opts[k] = str(data[k])
    opts["cover"] = bool(data.get("cover", True))
    try:
        opts["concurrency"] = max(1, min(8, int(data.get("concurrency", DEFAULT_OPTIONS["concurrency"]))))
    except (TypeError, ValueError):
        pass
    pages = str(data.get("pages") or "").strip().replace("，", ",").replace("—", "-").replace("–", "-").replace(" ", "")
    if pages and not all(c.isdigit() or c in ",-" for c in pages):
        raise HTTPException(400, "页码范围格式不对，示例：1-50 或 1-20,35,40-")
    opts["pages"] = pages
    return opts


def get_job(job_id: str):
    job = manager.jobs.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    return job


@app.get("/api/status")
def status():
    models = MINERU_HOME / "models"
    have_basic = (models / "MinerU-4_models_onnx" / ".mineru_files.json").exists()
    have_vlm = any((models / "MinerU2.5-Pro-2605-1.2B-GGUF").glob("*.gguf"))
    return {
        "models": MODEL_NAMES,
        "claude": auth_status(),
        "ocr": {"basic": have_basic, "standard": have_basic and have_vlm},
        "mathjax": bool(shutil.which("node")) and (TOOLS_DIR / "node_modules" / "mathjax-full").exists(),
        "defaults": DEFAULT_OPTIONS,
    }


@app.get("/api/jobs")
def list_jobs():
    return {"version": manager.version, "jobs": manager.list()}


@app.post("/api/jobs")
async def create_job(file: UploadFile = File(...), options: str = Form("{}")):
    name = Path(file.filename or "book.pdf").name
    if not name.lower().endswith(".pdf"):
        raise HTTPException(400, "只支持 PDF 文件")
    opts = clean_options(options)
    job = manager.create(name, opts)
    size = 0
    try:
        with open(job.pdf_path, "wb") as f:
            head = await file.read(1024 * 1024)
            if not head.lstrip().startswith(b"%PDF"):
                raise HTTPException(400, "这个文件不是有效的 PDF")
            while head:
                f.write(head)
                size += len(head)
                head = await file.read(4 * 1024 * 1024)
    except Exception:
        manager.delete(job)
        raise
    job.size = size
    job.log(f"收到文件 {name}（{size / 1048576:.1f} MB）")
    manager.enqueue(job)
    return job.to_dict()


@app.post("/api/jobs/local")
def create_local_job(body: dict = Body(...)):
    """直接转换本机上的 PDF（给 AI Reader 等本机程序用）：不上传、不复制，成品由调用方取走。

    同一个文件以前转过（文件名、大小、页码范围都一样）就接着用那次的结果：
    已经做完的 OCR 和校对不会重做，只重新生成 EPUB。
    """
    path = Path(str(body.get("path") or ""))
    if not path.is_file() or path.suffix.lower() != ".pdf":
        raise HTTPException(400, "找不到这个 PDF 文件")
    try:
        with open(path, "rb") as f:
            if not f.read(1024).lstrip().startswith(b"%PDF"):
                raise HTTPException(400, "这个文件不是有效的 PDF")
    except OSError as e:
        raise HTTPException(400, f"读不了这个文件：{e}") from None
    opts = clean_options(json.dumps(body.get("options") or {}))
    size = path.stat().st_size
    ref = str(body.get("ref") or "")

    def same(j) -> bool:
        if (j.options.get("pages") or "") != opts["pages"]:
            return False
        if j.source and os.path.normcase(j.source) == os.path.normcase(str(path)):
            return True
        return j.filename == path.name and j.size == size

    old = next((j for j in sorted(manager.jobs.values(), key=lambda j: j.created, reverse=True) if same(j)), None)
    if old and body.get("reuse", True):
        if old.status not in ("running", "queued"):
            old.set_source(str(path), ref)
            if not old.pdf_path.exists():
                raise HTTPException(410, "原始 PDF 已不存在")
            for k in ("math", "cover"):
                old.options[k] = opts[k]
            old.log("再次转换：沿用已有的 OCR 和校对结果")
            manager.enqueue(old)
        elif ref:
            old.ref = ref
        return {**old.to_dict(), "reused": True}

    job = manager.create(path.name, opts)
    job.set_source(str(path), ref)
    job.size = size
    job.log(f"转换本机文件 {path}（{size / 1048576:.1f} MB）")
    manager.enqueue(job)
    return job.to_dict()


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    job = get_job(job_id)
    manager.cancel(job)
    return job.to_dict()


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str):
    job = get_job(job_id)
    if job.status in ("running", "queued"):
        raise HTTPException(409, "任务正在进行中")
    if not job.pdf_path.exists():
        raise HTTPException(410, "原始 PDF 已不存在")
    manager.enqueue(job)
    return job.to_dict()


@app.post("/api/jobs/{job_id}/finish")
def finish_job(job_id: str):
    """不再等额度恢复：没校对到的部分直接用 OCR 原文加程序整理，马上生成 EPUB。"""
    job = get_job(job_id)
    if job.status in ("running", "queued"):
        raise HTTPException(409, "任务正在进行中")
    if not job.pdf_path.exists():
        raise HTTPException(410, "原始 PDF 已不存在")
    job.options["finish_now"] = True
    manager.enqueue(job)
    return job.to_dict()


@app.post("/api/jobs/{job_id}/rebuild")
def rebuild_job(job_id: str, request_options: dict | None = None):
    """换一种公式格式等设置后重新生成 EPUB（不重新 OCR 和校对）。"""
    job = get_job(job_id)
    if job.status in ("running", "queued"):
        raise HTTPException(409, "任务正在进行中")
    for k in ("math",):
        if request_options and request_options.get(k) in _ALLOWED[k]:
            job.options[k] = request_options[k]
    if request_options and "cover" in request_options:
        job.options["cover"] = bool(request_options["cover"])
    manager.enqueue(job)
    return job.to_dict()


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    job = get_job(job_id)
    manager.delete(job)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/log", response_class=PlainTextResponse)
def job_log(job_id: str):
    job = get_job(job_id)
    path = job.dir / "job.log"
    return path.read_text("utf-8", "replace")[-60000:] if path.exists() else ""


@app.get("/api/jobs/{job_id}/download/{kind}")
def download(job_id: str, kind: str):
    job = get_job(job_id)
    name = job.outputs.get(kind)
    if not name:
        raise HTTPException(404, "文件还没有生成")
    path = job.dir / "output" / name
    if not path.exists():
        raise HTTPException(404, "文件不存在")
    media = "application/epub+zip" if kind == "epub" else "application/zip"
    return FileResponse(path, media_type=media,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


_PREVIEW_TYPES = {
    ".xhtml": "application/xhtml+xml", ".css": "text/css", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp",
}


@app.get("/api/jobs/{job_id}/preview/{path:path}")
def preview(job_id: str, path: str):
    """直接在浏览器里翻看生成的 EPUB（从压缩包里取文件），方便下载前检查排版。"""
    job = get_job(job_id)
    name = job.outputs.get("epub")
    if not name:
        raise HTTPException(404, "EPUB 还没有生成")
    media = _PREVIEW_TYPES.get(Path(path).suffix.lower())
    if not media:
        raise HTTPException(404, "不支持预览这种文件")
    try:
        with zipfile.ZipFile(job.dir / "output" / name) as z:
            data = z.read("OEBPS/" + path)      # 只能取压缩包内的条目，不会碰到磁盘上的其他文件
            if media == "application/xhtml+xml":
                data = _preview_chrome(z, path, data)
    except (KeyError, OSError, zipfile.BadZipFile):
        raise HTTPException(404, "文件不存在") from None
    return Response(data, media_type=media, headers={"Cache-Control": "no-store"})


_PREVIEW_STYLE = """<style>
html { background: #f5f5f7; }
body { max-width: 44em; margin: 0 auto !important; padding: 28px 40px 110px !important; background: #fff; min-height: 100vh; box-sizing: border-box; font-size: 17px; }
body.cover { padding-top: 60px !important; }
.pv-bar { position: fixed; left: 50%; bottom: 22px; transform: translateX(-50%); display: flex; gap: 4px; padding: 5px; border-radius: 99px;
  background: rgba(29, 29, 31, 0.92); box-shadow: 0 10px 30px rgba(0, 0, 0, 0.25); font: 500 13px -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif; text-indent: 0; }
.pv-bar a, .pv-bar span { padding: 7px 16px; border-radius: 99px; color: #fff; text-decoration: none; white-space: nowrap; }
.pv-bar a:hover { background: rgba(255, 255, 255, 0.16); }
.pv-bar span { color: rgba(255, 255, 255, 0.35); }
@media (prefers-color-scheme: dark) { html { background: #000; } body { background: #1c1c1e; color: #f5f5f7; } a { color: #409cff; } }
</style>"""


def _preview_chrome(z: zipfile.ZipFile, path: str, data: bytes) -> bytes:
    """预览时给页面加上版心、深色模式和“上一章 / 目录 / 下一章”导航（EPUB 文件本身不变）。"""
    import re

    opf = z.read("OEBPS/content.opf").decode("utf-8")
    hrefs = dict(re.findall(r'<item id="([^"]+)" href="([^"]+)"', opf))
    spine = [hrefs[i] for i in re.findall(r'<itemref idref="([^"]+)"', opf) if i in hrefs]
    depth = path.count("/")
    up = "../" * depth

    def link(label: str, target: str | None) -> str:
        return f'<a href="{up}{target}">{label}</a>' if target else f"<span>{label}</span>"

    idx = spine.index(path) if path in spine else -1
    prev_ = spine[idx - 1] if idx > 0 else None
    next_ = spine[idx + 1] if 0 <= idx < len(spine) - 1 else (spine[0] if idx < 0 and spine else None)
    bar = (f'<div class="pv-bar">{link("上一章", prev_)}{link("目录", "nav.xhtml" if path != "nav.xhtml" else None)}'
           f'{link("下一章" if idx >= 0 else "开始阅读", next_)}</div>')
    text = data.decode("utf-8").replace("</head>", _PREVIEW_STYLE + "</head>", 1)
    text = text.replace("</body>", bar + "</body>", 1)
    return text.encode("utf-8")


@app.post("/api/jobs/{job_id}/open-folder")
def open_folder(job_id: str):
    job = get_job(job_id)
    target = job.dir / "output"
    if not target.exists():
        target = job.dir
    if hasattr(os, "startfile"):
        os.startfile(str(target))  # noqa: S606 - 只打开本任务自己的输出目录
    return {"ok": True}


@app.get("/api/events")
async def events(request: Request):
    """服务器推送：任务状态有变化就把最新列表发给页面。"""

    async def stream():
        last = -1
        idle = 0
        while True:
            if await request.is_disconnected():
                break
            running = any(j.status == "running" for j in manager.jobs.values())
            if manager.version != last or (running and idle >= 4):
                last = manager.version
                idle = 0
                payload = json.dumps({"version": last, "jobs": manager.list()}, ensure_ascii=False)
                yield f"data: {payload}\n\n"
            else:
                idle += 1
                if idle % 30 == 0:
                    yield ": keep-alive\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")
