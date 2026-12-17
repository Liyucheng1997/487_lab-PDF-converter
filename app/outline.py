"""全书结构：书名等信息，以及每个标题的层级。

OCR 只能告诉我们“这一行像标题”，分不清是章、节还是栏目名。这里把全书的疑似标题
一次性交给模型逐个定级（只发标题文字，不发正文）；没有模型可用时，按 PDF 书签和
编号样式（第X章、1.2、1.2.3 …）推断。
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from .blocks import Block, norm

MINOR = 5      # 不进目录的小标题在 Markdown 里用的级别（#####）

_CN_NUM = "一二三四五六七八九十百零〇两\\d"
_SHAPES: list[tuple[str, re.Pattern]] = [
    ("part", re.compile(rf"^第\s*[{_CN_NUM}]+\s*(部分|篇|卷|编|部)|^(Part|PART)\s+[\dIVXivx]+")),
    ("chapter", re.compile(rf"^第\s*[{_CN_NUM}]+\s*章|^(Chapter|CHAPTER)\s+\d+")),
    ("section", re.compile(rf"^第\s*[{_CN_NUM}]+\s*节")),
    ("appendix", re.compile(r"^(附录|附錄|Appendix|APPENDIX)")),
    ("front", re.compile(r"^(前言|序言?|自序|代序|译序|译者序|出版说明|目录|后记|跋|致谢|参考文献|索引|结语|引言|导言|导论|绪论"
                         r"|Preface|Foreword|Index|References|Bibliography|Acknowledge?ments?|Introduction|Contents)\s*$", re.I)),
    ("a", re.compile(r"^[A-Z]\.\d+(\.\d+)*(?=[\s.、．]|[^\d.])")),
    ("n", re.compile(r"^\d+(\.\d+)*(?=[\s.、．]|[^\d.%])")),
    ("cn1", re.compile(r"^[一二三四五六七八九十]+\s*[、.．]")),
    ("cn2", re.compile(r"^[（(][一二三四五六七八九十]+[)）]")),
]


def shape(text: str) -> str:
    """标题的编号样式，如 chapter / n2（形如 1.2）/ n3（形如 1.2.3）。认不出返回空串。"""
    t = text.strip().lstrip("*").strip()
    for name, pat in _SHAPES:
        m = pat.match(t)
        if m:
            if name in ("n", "a"):
                rest = t[m.end():]
                if len(re.findall(r"\w", rest)) < 2 and not re.search(r"[\u4e00-\u9fff]", rest):   # 光有编号没有标题文字（如习题号“2.54 ◆”）
                    return ""
                return f"{name}{m.group(0).rstrip('.').count('.') + 1}"
            return name
    return ""


def signature(text: str) -> str:
    """把数字抹掉后的标题文字，用来认出同一类栏目（“练习题 2.6 答案”和“练习题 3.1 答案”）。"""
    return re.sub(r"\d+", "#", norm(text))


def default_levels(shapes: set[str]) -> dict[str, int]:
    base = 2 if "part" in shapes else 1
    lv = {"part": 1, "chapter": base, "front": 1, "appendix": base, "section": base + 1}
    for d in range(1, 6):
        lv[f"n{d}"] = lv[f"a{d}"] = min(4, base + d - 1)
    lv["cn1"] = min(4, base + 1)
    lv["cn2"] = min(4, base + 2)
    return lv


def read_bookmarks(pdf: Path) -> list[tuple[int, str, int]]:
    """PDF 自带的书签：[(层级从 0 起, 标题, 页码从 1 起，未知为 0)]。"""
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(str(pdf))
        try:
            out = []
            for it in doc.get_toc(max_depth=6):
                title = (it.get_title() if hasattr(it, "get_title") else getattr(it, "title", "")) or ""
                page = None
                try:
                    dest = it.get_dest() if hasattr(it, "get_dest") else None
                    page = dest.get_index() if dest is not None else getattr(it, "page_index", None)
                except Exception:  # noqa: BLE001
                    page = getattr(it, "page_index", None)
                title = re.sub(r"\s+", " ", title).strip()
                if title:
                    out.append((int(it.level), title, int(page) + 1 if page is not None else 0))
            return out[:2000]
        finally:
            doc.close()
    except Exception:  # noqa: BLE001
        return []


def fallback_levels(heads: list[Block], bookmarks: list[tuple[int, str, int]]) -> dict[int, int]:
    """不调用模型时的定级：书签优先，其次编号样式；都对不上的作为小标题。"""
    marks: dict[str, int] = {}
    top = min((lv for lv, _, _ in bookmarks), default=0)
    if bookmarks and sum(1 for lv, _, _ in bookmarks if lv == top) == 1 and len(bookmarks) > 3:
        top += 1                              # 只有一个根书签（通常是书名）时，从它的下一级算起
    for lv, title, _ in bookmarks:
        if lv >= top:
            marks.setdefault(norm(title), min(4, lv - top + 1))
    shapes = {shape(b.text) for b in heads} - {""}
    defaults = default_levels(shapes)
    structured = len(marks) >= 3 or sum(1 for b in heads if shape(b.text)) >= 5
    out: dict[int, int] = {}
    for b in heads:
        key = norm(b.text)
        if key in marks:
            out[b.hid] = marks[key]
            continue
        sh = shape(b.text)
        if sh:
            out[b.hid] = defaults.get(sh, 2)
        else:
            out[b.hid] = 0 if structured else max(1, min(3, b.level or 2))
    return out


def parse_outline(text: str) -> tuple[dict, dict[int, tuple[int, str]]]:
    """解析模型输出：前半是 `键: 值`，`---` 之后每行 `序号<TAB>级别[<TAB>纠正后的标题]`。"""
    meta: dict[str, str] = {}
    levels: dict[int, tuple[int, str]] = {}
    t = re.sub(r"^```\w*\s*\n|\n```\s*$", "", text.strip())
    head, _, body = t.partition("\n---")
    for line in head.split("\n"):
        m = re.match(r"^\s*(title|subtitle|author|publisher|language|headers)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            meta[m.group(1).lower()] = m.group(2).strip()
    for line in (body or t).split("\n"):
        m = re.match(r"^\s*(\d+)\s*[\t ]\s*(-?\d)\s*(?:[\t ]\s*(.+))?$", line)
        if m:
            levels[int(m.group(1))] = (max(-1, min(4, int(m.group(2)))), (m.group(3) or "").strip())
    return meta, levels


def apply_levels(blocks: list[Block], levels: dict[int, int], fixes: dict[int, str] | None = None) -> None:
    """把定级结果写回标题块。没有定级的标题（校对时新认出的）按同样编号样式的多数级别处理。"""
    fixes = fixes or {}
    votes: dict[str, Counter] = {}
    for b in blocks:
        if b.kind == "heading" and b.hid in levels and levels[b.hid] >= 1:
            sh = shape(b.text)
            if sh:
                votes.setdefault(sh, Counter())[levels[b.hid]] += 1
    by_shape = {sh: c.most_common(1)[0][0] for sh, c in votes.items()}
    sig_votes: dict[str, Counter] = {}
    for b in blocks:
        if b.kind == "heading" and b.hid in levels and levels[b.hid] >= 0 and re.search(r"\d", b.text):
            sig_votes.setdefault(signature(b.text), Counter())[levels[b.hid]] += 1
    by_sig = {s: c.most_common(1)[0][0] for s, c in sig_votes.items()}
    for b in blocks:
        if b.kind != "heading" or b.drop:
            continue
        lv = levels.get(b.hid) if b.hid >= 0 else None
        if lv is None:
            lv = by_sig.get(signature(b.text), by_shape.get(shape(b.text), 0))
        if lv == -1 and b.marked:
            lv = 0
        if lv >= 1:
            b.level = lv
            if b.hid in fixes and fixes[b.hid] and len(norm(fixes[b.hid])) >= max(1, len(norm(b.text)) // 2):
                b.text = fixes[b.hid]
        elif lv == 0:
            b.level = MINOR
        else:
            b.kind, b.level = "text", 0
