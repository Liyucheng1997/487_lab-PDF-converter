"""转换流水线：OCR → 全书结构分析 → 分块校对排版 → 拼接 → 生成 EPUB。

每一步的中间结果都落盘，任务中断（取消、额度用完、关机）后可以从断点继续。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import prompts
from .config import ROOT, subprocess_env
from .epub import BookMeta, build_epub, iter_headings, validate_epub
from .llm import Cancelled, LLMError, QuotaError, call_with_retry, image_block, text_block

_IMG_REF = re.compile(r"!\[[^\]]*\]\((images/[^)\s]+)\)")


class Paused(Exception):
    """任务需要暂停（额度用完等），之后可继续。"""


# ---------------------------------------------------------------- OCR

def run_ocr(job) -> None:
    opts = job.options
    cmd = [sys.executable, "-m", "app.ocr_worker", "--pdf", str(job.pdf_path), "--out", str(job.dir),
           "--tier", opts.get("tier", "standard"), "--pages", opts.get("pages", "") or ""]
    log_path = job.dir / "ocr.log"
    job.set_stage("ocr", message="正在准备 OCR…")
    with open(log_path, "ab") as logf:
        proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=logf, env=subprocess_env(),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        job.registry.add(proc)
        error = ""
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
                if kind == "info":
                    job.page_count = ev.get("selected", 0)
                    job.total_pages = ev.get("total_pages", 0)
                    job.touch()
                elif kind == "render":
                    job.progress("ocr", 0, ev["total"], message=f"渲染页面图像 {ev['done']}/{ev['total']}")
                elif kind == "ocr":
                    job.progress("ocr", ev["done"], ev["total"], message=f"OCR 识别 {ev['done']}/{ev['total']} 页")
                elif kind == "status":
                    job.set_message(ev.get("message", ""))
                elif kind == "error":
                    error = ev.get("message", "")
            proc.wait()
        finally:
            job.registry.discard(proc)
    if job.registry.cancelled.is_set():
        raise Cancelled()
    if proc.returncode != 0:
        tail = ""
        try:
            tail = log_path.read_text("utf-8", "replace")[-600:]
        except OSError:
            pass
        raise RuntimeError(f"OCR 失败：{error or tail or proc.returncode}")


def load_pages(job) -> list[dict]:
    pages = []
    for f in sorted((job.dir / "ocr" / "pages").glob("p*.json")):
        pages.append(json.loads(f.read_text("utf-8")))
    return pages


# ---------------------------------------------------------------- 结构分析

def fallback_outline(job, pages: list[dict]) -> dict:
    items = []
    for p in pages:
        for h in p.get("headings", []):
            items.append({"level": min(int(h.get("level", 1)), 4), "text": h["text"], "page": p["page"]})
    headers: dict[str, int] = {}
    for p in pages:
        for e in p.get("extras", []):
            if e["type"] in ("header", "footer"):
                headers[e["text"]] = headers.get(e["text"], 0) + 1
    title = re.sub(r"[_\-\s]*(扫描版|影印版|高清|完整版|带书签|OCR)\S*$", "", Path(job.filename).stem).strip() or Path(job.filename).stem
    return {
        "title": title, "subtitle": "", "author": "", "publisher": "", "language": "zh-CN",
        "running_headers": [h for h, c in headers.items() if c >= 2][:12],
        "heading_style": "", "outline": items,
    }


def _parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型没有返回 JSON")
    return json.loads(text[start:end + 1])


def analyze_outline(job, pages: list[dict]) -> dict:
    path = job.dir / "outline.json"
    if path.exists():
        return json.loads(path.read_text("utf-8"))
    base = fallback_outline(job, pages)
    if job.options.get("proofread", "vision") == "off":
        return base
    job.set_stage("outline", message="Opus 正在分析全书结构…")
    job.progress("outline", 0, 1)

    front, used = [], 0
    for p in pages[:16]:
        chunk = f"[第 {p['page']} 页]\n{p['markdown']}"
        if used + len(chunk) > 14000:
            break
        front.append(chunk)
        used += len(chunk)
    headings = [(p["page"], h["text"]) for p in pages for h in p.get("headings", [])]
    user = prompts.outline_user("\n\n".join(front), headings[:1500], len(pages), job.filename)
    try:
        res = call_with_retry(prompts.OUTLINE_SYSTEM, [text_block(user)], effort=job.options.get("effort", "medium"),
                              registry=job.registry, on_retry=lambda n, e: job.log(f"结构分析重试第 {n} 次：{e}"))
        job.add_usage(res)
        data = _parse_json(res.text)
        outline = {**base, **{k: v for k, v in data.items() if v not in (None, "", [])}}
        outline["outline"] = [
            {"level": max(1, min(4, int(it.get("level", 1)))), "text": str(it.get("text", "")).strip(), "page": int(it.get("page") or 0)}
            for it in (data.get("outline") or []) if str(it.get("text", "")).strip()
        ] or base["outline"]
        job.log(f"结构分析完成：《{outline['title']}》，{len(outline['outline'])} 个章节标题")
    except QuotaError as e:
        raise Paused(f"订阅额度暂时用完或被限流：{e}") from e
    except (LLMError, ValueError, json.JSONDecodeError) as e:
        job.log(f"结构分析失败，改用 OCR 检测到的标题：{e}")
        outline = base
    path.write_text(json.dumps(outline, ensure_ascii=False, indent=1), encoding="utf-8")
    job.progress("outline", 1, 1)
    return outline


# ---------------------------------------------------------------- 分块校对

def make_chunks(pages: list[dict], mode: str) -> list[list[dict]]:
    max_pages = 4 if mode == "vision" else 6
    max_chars = 7000
    chunks: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for p in pages:
        n = len(p["markdown"])
        if cur and (len(cur) >= max_pages or size + n > max_chars):
            chunks.append(cur)
            cur, size = [], 0
        cur.append(p)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def _page_text(p: dict, mode: str) -> str:
    text = p["markdown"] or "（OCR 未识别出内容）"
    notes = [e["text"] for e in p.get("extras", []) if e["type"] in ("page_footnote", "footnote", "aside_text")]
    if notes:
        text += "\n\n[页面脚注/边注，OCR 单独识别]\n" + "\n".join(notes)
    return text


def _strip_wrapper(text: str) -> str:
    t = text.strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```\s*$", t, re.S)
    if m and m.group(1).count("```") % 2 == 0:      # 模型把全文包进了一个代码围栏
        t = m.group(1).strip()
    return re.sub(r"</?page[^>]*>", "", t).strip()


def _drop_echoed_heading(out: str, raw: str, prev_tail: str) -> str:
    """模型偶尔会把上一页末尾的标题再写一遍（或写成“××（续）”）。本批 OCR 里没有、
    却和上一页结尾的标题对得上的开头标题，直接去掉。"""
    lines = out.split("\n")
    first = next((i for i, ln in enumerate(lines) if ln.strip() and not ln.startswith("<!--")), None)
    if first is None:
        return out
    m = re.match(r"^#{1,6}\s+(.+)$", lines[first])
    if not m:
        return out
    head = _norm(m.group(1))
    prev_heads = [_norm(x) for x in re.findall(r"^#{1,6}\s+(.+)$", prev_tail, re.M)]
    if head and head not in _norm(raw) and any(p and (p in head or head in p) for p in prev_heads):
        del lines[first]
        return "\n".join(lines).lstrip("\n")
    return out


_TOC_LINE = re.compile(r"([.…·•\-_]\s?){3,}\s*[\divxIVX]+\s*$")
_TOC_WORDS = {"目录", "目次", "contents", "tableofcontents"}


def _check_lines(md: str) -> list[tuple[str, str]]:
    """取出一页 OCR 文本里值得核对的行，返回 [(原文, 归一化文本)]；目录行、图表、公式不核对。"""
    out = []
    for ln in md.split("\n"):
        s = ln.strip()
        if not s or s.startswith(("![", "|", "```", "$$", "<", "\\")) or _TOC_LINE.search(s):
            continue
        plain = re.sub(r"\$[^$\n]*\$", "", s)
        plain = re.sub(r"^(#{1,6}|[-*+]|\d+[.)、])\s+", "", plain)
        n = _norm(plain)
        if len(n) >= 2 and n not in _TOC_WORDS:
            out.append((plain.strip(), n))
    return out


def find_omissions(chunk: list[dict], out: str) -> list[str]:
    """把校对结果和 OCR 原文逐页比对，找出可能被模型漏掉的内容（返回给人和模型看的描述）。"""
    target = _norm(re.sub(r"\$[^$\n]*\$", "", out))
    problems: list[str] = []
    for p in chunk:
        md = p["markdown"]
        lines = _check_lines(md)
        if not lines:
            continue
        toc_like = sum(1 for ln in md.split("\n") if _TOC_LINE.search(ln.strip())) >= 3
        heads = {_norm(h["text"]) for h in p.get("headings", [])}
        missing, missing_heads = [], []
        for text, n in lines:
            if len(n) <= 14:
                k = max(2, int(len(n) * 0.6))
                ok = n in target or (len(n) >= 4 and (n[:k] in target or n[-k:] in target))
            else:
                mid = len(n) // 2
                ok = n[:10] in target or n[mid - 5:mid + 5] in target or n[-10:] in target
            if not ok:
                missing.append(text)
                if n in heads:
                    missing_heads.append(text)
        if toc_like and len(missing) <= len(lines):
            continue        # 目录页本来就不输出
        if missing_heads:
            problems.append(f"第 {p['page']} 页的标题：" + "；".join(missing_heads[:4]))
        body_missing = [m for m in missing if m not in missing_heads]
        if body_missing and len(missing) / len(lines) >= 0.4:
            sample = "；".join(m[:24] + ("…" if len(m) > 24 else "") for m in body_missing[:3])
            problems.append(f"第 {p['page']} 页的文字（共 {len(body_missing)} 处）：{sample}")
    return problems


def proofread_chunk(job, idx: int, chunk: list[dict], prev_tail: str, book: str, mode: str, depth: int = 0,
                    feedback: str = "") -> str:
    raw = "\n\n".join(p["markdown"] for p in chunk if p["markdown"])
    if not raw.strip() and mode != "vision":
        return "<!--EMPTY-->"
    blocks = [text_block(book)]
    with_images = False
    if mode == "vision":
        for p in chunk:
            img = job.dir / "pages" / f"p{p['page']:04d}.jpg"
            if img.exists():
                blocks.append(image_block(img))
                with_images = True
    blocks.append(text_block(prompts.pages_block([(p["page"], _page_text(p, mode)) for p in chunk], prev_tail, with_images)))
    if feedback:
        blocks.append(text_block(feedback))

    try:
        res = call_with_retry(prompts.PROOFREAD_SYSTEM, blocks, effort=job.options.get("effort", "medium"),
                              registry=job.registry,
                              on_retry=lambda n, e: job.log(f"第 {chunk[0]['page']}–{chunk[-1]['page']} 页重试第 {n} 次：{e}"))
    except QuotaError as e:
        raise Paused(f"订阅额度暂时用完或被限流：{str(e)[:200]}") from e
    except LLMError as e:
        job.log(f"⚠ 第 {chunk[0]['page']}–{chunk[-1]['page']} 页校对失败，保留 OCR 原文：{e}")
        job.warnings += 1
        return raw
    job.add_usage(res)

    if res.stop_reason == "max_tokens" and len(chunk) > 1 and depth < 3:
        mid = len(chunk) // 2
        a = proofread_chunk(job, idx, chunk[:mid], prev_tail, book, mode, depth + 1)
        b = proofread_chunk(job, idx, chunk[mid:], chunk[mid - 1]["markdown"][-300:], book, mode, depth + 1)
        return a.rstrip() + "\n\n" + b.lstrip()
    out = _strip_wrapper(res.text)
    if res.stop_reason == "refusal" or not out:
        job.log(f"⚠ 第 {chunk[0]['page']}–{chunk[-1]['page']} 页模型没有给出结果，保留 OCR 原文")
        job.warnings += 1
        return raw

    out = _drop_echoed_heading(out, raw, prev_tail)

    # 图片引用必须和 OCR 结果一致：多出来的删掉，漏掉的补回
    want = list(dict.fromkeys(_IMG_REF.findall(raw)))
    have = set(_IMG_REF.findall(out))
    for extra in have - set(want):
        out = re.sub(r"!\[[^\]]*\]\(" + re.escape(extra) + r"\)\n?", "", out)
    missing = [w for w in want if w not in have]
    if missing and "<!--EMPTY-->" not in out:
        out = out.rstrip() + "\n\n" + "\n\n".join(f"![]({m})" for m in missing)
        job.log(f"第 {chunk[0]['page']}–{chunk[-1]['page']} 页：补回了 {len(missing)} 张被漏掉的插图")
    # 漏内容自检：发现可能的遗漏就带着提示重做一次，取遗漏更少的那份
    problems = find_omissions(chunk, out)
    if problems and not feedback and depth == 0:
        job.log(f"第 {chunk[0]['page']}–{chunk[-1]['page']} 页可能有遗漏，自动重做一次：" + " / ".join(problems)[:300])
        second = proofread_chunk(job, idx, chunk, prev_tail, book, mode, depth, prompts.omission_feedback(problems))
        left = find_omissions(chunk, second)
        if len(left) <= len(problems):
            if left:
                job.log(f"⚠ 第 {chunk[0]['page']}–{chunk[-1]['page']} 页重做后仍有 OCR 文字未出现在结果里，建议对照原书检查：" + " / ".join(left)[:300])
                job.warnings += 1
            return second
    if len(raw) > 600 and len(out) < len(raw) * 0.25 and "<!--EMPTY-->" not in out:
        job.log(f"⚠ 第 {chunk[0]['page']}–{chunk[-1]['page']} 页校对后内容明显变短（{len(raw)}→{len(out)} 字），请留意")
        job.warnings += 1
    return out


def proofread_all(job, pages: list[dict], outline: dict) -> list[str]:
    mode = job.options.get("proofread", "vision")
    chunk_dir = job.dir / "chunks"
    chunk_dir.mkdir(exist_ok=True)
    chunks = make_chunks(pages, "vision" if mode == "vision" else "text")
    plan = [[p["page"] for p in c] for c in chunks]
    plan_path = chunk_dir / "plan.json"
    if plan_path.exists() and json.loads(plan_path.read_text("utf-8")) != plan:
        for f in chunk_dir.glob("c*.md"):      # 页码范围或分块方式变了，旧结果作废
            f.unlink()
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    if mode == "off":
        return ["\n\n".join(p["markdown"] for p in c) for c in chunks]

    book = prompts.book_block(outline)
    outputs: list[str | None] = [None] * len(chunks)
    todo = []
    for i, c in enumerate(chunks):
        f = chunk_dir / f"c{i + 1:04d}.md"
        if f.exists():
            outputs[i] = f.read_text("utf-8")
        else:
            todo.append(i)
    done = len(chunks) - len(todo)
    job.set_stage("proofread", message=f"Opus 5.5 校对排版 {done}/{len(chunks)} 批")
    job.progress("proofread", done, len(chunks))
    if not todo:
        return [o or "" for o in outputs]

    lock = threading.Lock()
    paused: list[Exception] = []

    def work(i: int) -> None:
        if paused or job.registry.cancelled.is_set():
            return
        c = chunks[i]
        prev_tail = ""
        if i > 0:
            prev_tail = "\n".join(chunks[i - 1][-1]["markdown"].strip().split("\n")[-3:])[-400:]
        try:
            out = proofread_chunk(job, i, c, prev_tail, book, mode)
        except (Paused, Cancelled) as e:
            paused.append(e)
            return
        (chunk_dir / f"c{i + 1:04d}.md").write_text(out, encoding="utf-8")
        outputs[i] = out
        nonlocal done
        with lock:
            done += 1
            job.progress("proofread", done, len(chunks), message=f"Opus 5.5 校对排版 {done}/{len(chunks)} 批")

    workers = max(1, min(8, int(job.options.get("concurrency", 3))))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, i) for i in todo]
        for f in as_completed(futures):
            f.result()
    if job.registry.cancelled.is_set():
        raise Cancelled()
    if paused:
        raise paused[0]
    return [o or "" for o in outputs]


# ---------------------------------------------------------------- 拼接

_CJK = re.compile(r"[⺀-鿿豈-﫿＀-￯　-〿]")
_BLOCK_END = re.compile(r"(^\s*(```|~~~|\$\$|\||#{1,6}\s|!\[|[-*_]{3,}\s*$|<)|\$\$\s*$|</\w+>\s*$)")


def assemble(parts: list[str]) -> str:
    book = ""
    for part in parts:
        t = part.strip()
        if not t or t.startswith("<!--EMPTY-->"):
            continue
        t = t.replace("<!--EMPTY-->", "").strip()
        cont = t.startswith("<!--CONTINUE-->")
        t = t.replace("<!--CONTINUE-->", "").strip()
        if not t:
            continue
        if cont and book:
            last_line = book.rstrip().split("\n")[-1]
            first_line = t.split("\n", 1)[0]
            if not _BLOCK_END.search(last_line) and not _BLOCK_END.search(first_line) and not last_line.startswith("[^"):
                a, b = book.rstrip(), t
                if a.endswith("-") and len(a) > 1 and a[-2].isascii() and a[-2].isalpha() and b[:1].isascii() and b[:1].islower():
                    book = a[:-1] + b
                elif _CJK.match(a[-1]) or _CJK.match(b[0]):
                    book = a + b
                else:
                    book = a + " " + b
                continue
        book = (book.rstrip() + "\n\n" + t) if book else t
    return re.sub(r"\n{3,}", "\n\n", book).strip() + "\n"


def _norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s, flags=re.U).lower()


def normalize_headings(md: str, outline: dict) -> str:
    """按全书大纲统一标题层级，避免不同批次之间层级不一致。"""
    levels: dict[str, int] = {}
    for it in outline.get("outline") or []:
        levels.setdefault(_norm(it["text"]), int(it["level"]))
    if not levels:
        return md
    lines = md.split("\n")
    for i, level, text in iter_headings(md):
        want = levels.get(_norm(re.sub(r"[*_`]", "", text)))
        if want and want != level:
            lines[i] = "#" * want + " " + text
    return "\n".join(lines)


def check_outline(job, md: str, outline: dict) -> None:
    """全书层面再核对一遍：大纲里的章节标题是否都出现在了成书里。"""
    if job.options.get("proofread") == "off":
        return
    have = {_norm(re.sub(r"[*_`]", "", t)) for _, _, t in iter_headings(md)}
    first_page = min((p for p in (it.get("page") or 0 for it in outline.get("outline") or []) if p), default=0)
    missing = []
    for it in outline.get("outline") or []:
        n = _norm(it["text"])
        if n and n not in have and not any(n in h or h in n for h in have if len(h) >= 4):
            missing.append(it["text"])
    selected = bool(job.options.get("pages"))
    if missing and not selected:
        job.log(f"⚠ 大纲中有 {len(missing)} 个标题没有出现在正文里（可能是目录与正文写法不同，或该处被漏掉）：" + "；".join(missing[:15]))
        job.warnings += 1


# ---------------------------------------------------------------- 生成

def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s).strip(" .")
    return s[:80] or "book"


def build_outputs(job, md: str, outline: dict) -> None:
    job.set_stage("build", message="正在生成 EPUB…")
    job.progress("build", 0, 1)
    out_dir = job.dir / "output"
    out_dir.mkdir(exist_ok=True)
    title = outline.get("title") or Path(job.filename).stem
    if outline.get("subtitle"):
        full_title = f"{title}：{outline['subtitle']}"
    else:
        full_title = title
    meta = BookMeta(title=full_title, author=outline.get("author", ""), publisher=outline.get("publisher", ""),
                    language=outline.get("language") or "zh-CN")
    (job.dir / "book.md").write_text(md, encoding="utf-8")

    cover = None
    if job.options.get("cover", True):
        imgs = sorted((job.dir / "pages").glob("p*.jpg"))
        cover = imgs[0] if imgs else None
    base = safe_name(title)
    epub_path = out_dir / f"{base}.epub"
    stats = build_epub(md, job.dir / "ocr" / "images", epub_path, meta, cover=cover,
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
    job.stats = stats
    job.progress("build", 1, 1)
    job.log(f"完成：{stats['sections']} 个章节文件，{stats['toc_entries']} 条目录，{stats['images']} 张图，{stats['formulas']} 个公式")


def run_job(job) -> None:
    """执行（或继续）一个任务。异常由调用方按类型处理。"""
    t0 = time.time()
    run_ocr(job)
    pages = load_pages(job)
    if not pages:
        raise RuntimeError("OCR 没有得到任何页面")
    job.page_count = len(pages)
    job.progress("ocr", len(pages), len(pages))
    if not any(p["markdown"].strip() for p in pages):
        raise RuntimeError("OCR 没有识别出任何文字，请确认 PDF 没有加密或损坏")
    outline = analyze_outline(job, pages)
    job.title = outline.get("title") or job.title
    job.touch()
    parts = proofread_all(job, pages, outline)
    md = normalize_headings(assemble(parts), outline)
    check_outline(job, md, outline)
    build_outputs(job, md, outline)
    job.log(f"本次运行用时 {int(time.time() - t0)} 秒")
