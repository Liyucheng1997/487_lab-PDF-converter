"""OCR 子进程：用 MinerU 逐批识别 PDF 页面，按页保存结果。

单独放在一个进程里，是因为 OCR 模型占用显存、内部还会再开子进程渲染 PDF，
和网页服务隔离开更稳；进度通过标准输出的 JSON 行汇报给主进程。

    python -m app.ocr_worker --pdf book.pdf --out data/jobs/<id> --tier standard --pages 1-50
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path


def emit(**kw):
    sys.stdout.write(json.dumps(kw, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def parse_page_spec(spec: str, total: int) -> list[int]:
    """'1-5,8,12-' → 页码列表（从 1 开始）。空字符串表示全部。"""
    spec = (spec or "").replace("，", ",").replace(" ", "")
    if not spec or spec.lower() == "all":
        return list(range(1, total + 1))
    pages: set[int] = set()
    for part in spec.split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            start = int(a) if a else 1
            end = int(b) if b else total
        else:
            start = end = int(part)
        for p in range(max(1, start), min(total, end) + 1):
            pages.add(p)
    return sorted(pages)


def render_page_images(pdf: Path, pages: list[int], out_dir: Path, long_side: int = 2000):
    """把页面渲染成 JPEG，供 Opus 对照校对和做封面。"""
    import pypdfium2 as pdfium

    out_dir.mkdir(parents=True, exist_ok=True)
    doc = pdfium.PdfDocument(str(pdf))
    try:
        for n, p in enumerate(pages, 1):
            target = out_dir / f"p{p:04d}.jpg"
            if not target.exists():
                page = doc[p - 1]
                w, h = page.get_size()
                scale = min(long_side / max(w, h), 4.0)
                img = page.render(scale=scale).to_pil().convert("RGB")
                tmp = target.with_suffix(".tmp")
                img.save(tmp, "JPEG", quality=82, optimize=True)
                tmp.replace(target)
                page.close()
            if n % 5 == 0 or n == len(pages):
                emit(event="render", done=n, total=len(pages))
    finally:
        doc.close()


_SKIP_TYPES = {"header", "footer", "page_number", "page_footnote", "aside_text", "footnote"}


def page_record(page_no: int, md: str, blocks: list[dict]) -> dict:
    headings, extras = [], []
    for b in blocks:
        t = b.get("type", "")
        content = (b.get("content") or "").strip()
        if not content:
            continue
        if t in ("title", "paragraph_title", "doc_title"):
            headings.append({"level": int(b.get("level") or 1), "text": content})
        elif t in _SKIP_TYPES:
            extras.append({"type": t, "text": content})
    return {"page": page_no, "markdown": md.strip(), "headings": headings, "extras": extras}


def run(args) -> int:
    pdf = Path(args.pdf)
    out = Path(args.out)
    ocr_dir = out / "ocr"
    img_dir = ocr_dir / "images"
    page_dir = ocr_dir / "pages"
    for d in (img_dir, page_dir):
        d.mkdir(parents=True, exist_ok=True)

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf))
    total_pages = len(doc)
    doc.close()
    pages = parse_page_spec(args.pages, total_pages)
    if not pages:
        emit(event="error", message="页码范围内没有页面")
        return 2
    emit(event="info", total_pages=total_pages, selected=len(pages))

    render_page_images(pdf, pages, out / "pages")

    todo = [p for p in pages if not (page_dir / f"p{p:04d}.json").exists()]
    done = len(pages) - len(todo)
    emit(event="ocr", done=done, total=len(pages))
    if not todo:
        return 0

    emit(event="status", message="正在加载 OCR 模型（首次使用会自动下载约 3 GB 模型）…")
    from mineru.parser import MinerUParser, ParseResult
    from mineru.parser.writer import FileBasedDataWriter
    from docvortex.export import materialize_middle

    parser = MinerUParser(tier=args.tier)
    batches: list[list[int]] = []
    for p in todo:      # 连续页码凑成一批
        if batches and len(batches[-1]) < args.batch and batches[-1][-1] == p - 1:
            batches[-1].append(p)
        else:
            batches.append([p])

    t_start = time.time()
    try:
        for batch in batches:
            rng = f"{batch[0]}-{batch[-1]}"
            result = parser.parse(str(pdf), page_range=rng)
            middle, assets = materialize_middle(result.middle_json)
            for rel, payload in assets.items():
                name = rel.replace("\\", "/").split("/")[-1]
                (img_dir / name).write_bytes(payload)
            whole = ParseResult(middle_json=middle)
            structured = {pg["page_idx"]: pg.get("blocks", []) for pg in whole.structured_content().get("pages", [])}
            seen = set()
            for page in middle.pages:
                idx = int(page.page_idx)
                single = ParseResult(middle_json=middle.model_copy(update={"pages": [page]}))
                rec = page_record(idx + 1, single.markdown(), structured.get(idx, []))
                _write_json(page_dir / f"p{idx + 1:04d}.json", rec)
                seen.add(idx + 1)
            for p in batch:           # 解析器没有返回的页（空白页等）也落盘，避免反复重试
                if p not in seen:
                    _write_json(page_dir / f"p{p:04d}.json", page_record(p, "", []))
            done += len(batch)
            emit(event="ocr", done=done, total=len(pages), secs=round(time.time() - t_start, 1))
    finally:
        try:
            parser.close()
        except Exception:  # noqa: BLE001
            pass
    return 0


def _write_json(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tier", default="standard")
    ap.add_argument("--pages", default="")
    ap.add_argument("--batch", type=int, default=8)
    args = ap.parse_args()
    try:
        code = run(args)
    except Exception as e:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        emit(event="error", message=f"{type(e).__name__}: {e}")
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
