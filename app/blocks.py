"""把 OCR 得到的每页 Markdown 拆成“块”，在块上做确定性的排版整理，并应用模型给出的修改清单。

为什么不让模型把全文重写一遍：OCR 文本里真正需要改的字通常不到 5%，其余的修改
（全角半角标点、图题格式、标题层级、跨页段落、页眉页脚）用程序就能做对。让模型只
输出“改哪里”，输出量降到原来的几十分之一，速度和额度消耗都随之下降，也不会出现
模型漏抄、擅自改写的问题。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

CJK = r"⺀-鿿豈-﫿"
_CJK_CH = re.compile(f"[{CJK}]")
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_IMG_ONLY = re.compile(r"^(!\[[^\]]*\]\([^)\s]+\)\s*)+$")
_LIST = re.compile(r"^\s{0,3}([-*+]|\d{1,3}[.)])\s+")
_TOC_LINE = re.compile(r"([.…·•\-_]\s?){3,}\s*[\divxIVX]+\s*$|\S\s+\d{1,4}\s*$")
_TOC_DOTS = re.compile(r"([.…·•]\s?){4,}")
_TOC_WORDS = {"目录", "目次", "contents", "tableofcontents"}


@dataclass
class Block:
    page: int
    kind: str            # text / heading / code / math / table / image / list
    text: str
    level: int = 0       # 标题级别
    id: int = 0          # 在一批页面内的编号，给模型引用
    join: bool = False   # 接在上一个正文块后面（跨页或被 OCR 误拆的段落）
    drop: bool = False
    marked: bool = False  # 模型认定为标题 / 非标题，后续不再按启发式改动
    hid: int = -1        # 全书“疑似标题”序号，用来对应结构分析的定级结果
    notes: list[str] = field(default_factory=list)   # 本块引出的脚注定义
    more: list["Block"] = field(default_factory=list)   # 整块重写后多出来的块，紧跟在本块之后


def norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s, flags=re.U).lower()


# ---------------------------------------------------------------- 拆块

def split_blocks(md: str, page: int) -> list[Block]:
    """按空行把一页 Markdown 拆成块；代码围栏、$$ 公式、表格各自保持完整。"""
    blocks: list[Block] = []
    cur: list[str] = []
    fence = ""
    in_math = False

    def flush():
        if not cur:
            return
        text = "\n".join(cur).strip("\n")
        cur.clear()
        if text.strip():
            blocks.append(_classify(text, page))

    for line in md.replace("\r\n", "\n").split("\n"):
        if fence:
            cur.append(line)
            m = _FENCE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and line.strip() == m.group(1):
                fence = ""
                flush()
            continue
        if in_math:
            cur.append(line)
            if line.rstrip().endswith("$$"):
                in_math = False
                flush()
            continue
        m = _FENCE.match(line)
        if m:
            flush()
            fence = m.group(1)
            cur.append(line)
            continue
        s = line.strip()
        if s.startswith("$$"):
            flush()
            cur.append(line)
            if len(s) > 2 and s.endswith("$$") and s != "$$":
                flush()
            else:
                in_math = True
            continue
        if not s:
            flush()
            continue
        if _HEADING.match(line):
            flush()
            cur.append(line)
            flush()
            continue
        cur.append(line)
    flush()
    return blocks


def _classify(text: str, page: int) -> Block:
    first = text.lstrip().split("\n", 1)[0]
    s = text.strip()
    if _FENCE.match(first):
        return Block(page, "code", text)
    if s.startswith("$$"):
        return Block(page, "math", s)
    h = _HEADING.match(s) if "\n" not in s else None
    if h:
        return Block(page, "heading", h.group(2).strip(), level=len(h.group(1)))
    if _IMG_ONLY.match(s):
        return Block(page, "image", s)
    if s.startswith("<table") or (s.startswith("|") and "\n" in s):
        return Block(page, "table", s)
    if _LIST.match(first):
        return Block(page, "list", text)
    return Block(page, "text", s)


def to_markdown(b: Block) -> str:
    if b.kind == "heading":
        return "#" * max(1, min(6, b.level or 2)) + " " + b.text
    return b.text


# ---------------------------------------------------------------- 目录页、页眉

def is_toc_page(md: str) -> bool:
    """整页基本都是“标题……页码”这样的目录行。"""
    lines = [ln.strip() for ln in md.split("\n") if ln.strip() and not ln.strip().startswith("![")]
    lines = [re.sub(r"^(#{1,6}|[-*+])\s+", "", ln) for ln in lines]
    lines = [ln for ln in lines if norm(ln) not in _TOC_WORDS]
    if len(lines) < 4:
        return False
    toc = sum(1 for ln in lines if _TOC_LINE.search(re.sub(r"[*_`|]|</?t[dr]>", " ", ln).strip()) and len(ln) < 120)
    dots = sum(1 for ln in lines if _TOC_DOTS.search(ln))
    return toc / len(lines) >= 0.7 or dots / len(lines) >= 0.5


def find_running_headers(pages: list[dict], extra: list[str] | None = None) -> set[str]:
    """找出 OCR 没有标成页眉、混进正文的页眉文字：在很多页的开头（或结尾）反复出现的短行。"""
    first: dict[str, int] = {}
    for p in pages:
        blocks = [ln.strip() for ln in p["markdown"].split("\n") if ln.strip()]
        for ln in {b for b in (blocks[:1] + blocks[-1:])}:
            key = norm(re.sub(r"^#{1,6}\s+", "", ln))
            key = re.sub(r"\d+", "", key)          # “第 3 章 … 105” 这类带页码的页眉
            if 2 <= len(key) <= 60:
                first[key] = first.get(key, 0) + 1
    limit = max(4, len(pages) // 100)
    found = {k for k, c in first.items() if c >= limit}
    found |= {re.sub(r"\d+", "", norm(h)) for h in (extra or []) if norm(h)}
    # OCR 已经单独识别出来的页眉也算上：同样的字偶尔会漏进正文
    tagged: dict[str, int] = {}
    for p in pages:
        for e in p.get("extras", []):
            if e["type"] in ("header", "footer"):
                k = re.sub(r"\d+", "", norm(e["text"]))
                if len(k) >= 2:
                    tagged[k] = tagged.get(k, 0) + 1
    found |= {k for k, c in tagged.items() if c >= 3}
    found.discard("")
    return found


def drop_running_headers(blocks: list[Block], headers: set[str], exempt: set[int] | None = None) -> None:
    """每页第一个、最后一个块如果就是页眉文字，去掉。

    页眉常常就是章名（“第 3 章 程序的机器级表示”），所以真正的章节标题第一次出现时要留下，
    之后在页面顶端重复出现的才是页眉。exempt 里的页不做删除，只用来记录出现过的标题。
    """
    exempt = exempt or set()
    by_page: dict[int, list[Block]] = {}
    for b in blocks:
        if not b.drop:
            by_page.setdefault(b.page, []).append(b)
    seen: set[str] = set()

    def key_of(b: Block) -> str:
        return re.sub(r"\d+", "", norm(b.text))

    for page, items in by_page.items():
        if page not in exempt:
            for b in ([items[0], items[-1]] if len(items) > 1 else items[:1]):
                if b.kind not in ("heading", "text") or len(b.text) > 80 or b.marked:
                    continue
                k = key_of(b)
                if k not in headers:
                    continue
                if b.kind == "heading" and 1 <= b.level <= 4 and k not in seen:
                    continue
                b.drop = True
        for b in items:
            if b.kind == "heading" and not b.drop and 1 <= b.level <= 4:
                seen.add(key_of(b))


# ---------------------------------------------------------------- 标点与空格

_PROTECT = re.compile(r"(`[^`\n]+`|\$[^$\n]+\$|!\[[^\]]*\]\([^)]*\)|\[[^\]]*\]\([^)]*\)|https?://\S+|<[^>]+>|\[\^[^\]]+\])")
_HALF2FULL = {",": "，", ";": "；", ":": "：", "?": "？", "!": "！"}
_FULL_PUNCT = "，。；：？！、）》」』】”’"
_OPEN_FULL = "（《「『【“‘"


def _is_cjk(ch: str) -> bool:
    return bool(ch) and bool(_CJK_CH.match(ch))


def fix_punct(text: str) -> str:
    """中文段落里的半角标点改成全角，去掉全角标点两侧多余的空格。代码、公式、链接不动。"""
    cjk = len(_CJK_CH.findall(text))
    if cjk < 4 or cjk / max(1, len(text)) < 0.2:
        return text
    parts = _PROTECT.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = _fix_punct_plain(parts[i], parts[i - 1][-1:] if i else "", parts[i + 1][:1] if i + 1 < len(parts) else "")
    out = "".join(parts)
    out = re.sub(rf" +([{_FULL_PUNCT}])", r"\1", out)
    out = re.sub(rf"([{_FULL_PUNCT}{_OPEN_FULL}]) +", r"\1", out)
    out = re.sub(rf"(?<=[{CJK}{_FULL_PUNCT}]) +([{_OPEN_FULL}])", r"\1", out)
    return out


def _fix_punct_plain(s: str, before: str, after: str) -> str:
    chars = list(s)
    n = len(chars)

    def prev_ch(i: int) -> str:
        j = i - 1
        while j >= 0 and chars[j] == " ":
            j -= 1
        return chars[j] if j >= 0 else before

    def next_ch(i: int) -> str:
        j = i + 1
        while j < n and chars[j] == " ":
            j += 1
        return chars[j] if j < n else after

    def cjkish(ch: str) -> bool:
        return _is_cjk(ch) or ch in _FULL_PUNCT or ch in _OPEN_FULL

    stack: list[tuple[int, bool]] = []
    for i, ch in enumerate(chars):                 # 先定括号，后面判断冒号、逗号时才知道旁边是不是全角括号
        if ch == "(":
            direct = chars[i - 1] if i else before
            inner = next_ch(i)
            conv = (cjkish(prev_ch(i)) and not (direct.isascii() and direct.isalnum())) or _is_cjk(inner)
            stack.append((i, conv))
        elif ch == ")":
            if stack:
                j, conv = stack.pop()
                if conv or cjkish(prev_ch(i)):
                    chars[j], chars[i] = "（", "）"
            elif cjkish(prev_ch(i)) and cjkish(next_ch(i)):
                chars[i] = "）"
    for i, ch in enumerate(chars):
        if ch in _HALF2FULL:
            p, q = prev_ch(i), next_ch(i)
            if p.isdigit() and q.isdigit() and ch in ",:" and (i + 1 < n and chars[i + 1] != " "):
                continue                      # 1,000  12:30
            if ch == ":" and chars[i + 1:i + 3] == ["/", "/"]:
                continue
            if cjkish(p) or cjkish(q):
                chars[i] = _HALF2FULL[ch]
    return "".join(chars)


def space_heading(text: str) -> str:
    """标题里中文和数字、字母之间统一留一个空格（“练习题2.6答案” → “练习题 2.6 答案”）。“第1章”这类保持原样。"""
    if re.match(r"^第\s*[\d一二三四五六七八九十百]+\s*[章节部篇卷编]", text) or "$" in text or "`" in text:
        return text
    t = re.sub(rf"([{CJK}])([A-Za-z0-9])", r"\1 \2", text)
    return re.sub(rf"([A-Za-z0-9%])([{CJK}])", r"\1 \2", t)


# ---------------------------------------------------------------- 图题、表题、脚注

_FIG_CAP = re.compile(r"^(图|圖|插图|Figure|Fig\.?|FIGURE)\s*[\dA-Za-z一二三四五六七八九十]+[-.．·—–\d]*")
_TAB_CAP = re.compile(r"^(表|Table|TABLE)\s*[\dA-Za-z一二三四五六七八九十]+[-.．·—–\d]*")


def mark_captions(blocks: list[Block]) -> None:
    """紧挨着图片的“图 1-2 ……”、紧挨着表格的“表 3 ……”写成整段斜体，生成 EPUB 时会排成图题。"""
    live = [b for b in blocks if not b.drop]
    for i, b in enumerate(live):
        if b.kind != "text" or "\n" in b.text or len(b.text) > 200 or b.join:
            continue
        t = b.text.strip()
        if t.startswith("*") and t.endswith("*"):
            continue
        prev = live[i - 1] if i else None
        nxt = live[i + 1] if i + 1 < len(live) else None
        near_img = (prev and prev.kind == "image") or (nxt and nxt.kind == "image")
        near_tab = (prev and prev.kind == "table") or (nxt and nxt.kind == "table")
        if (near_img and _FIG_CAP.match(t)) or (near_tab and _TAB_CAP.match(t)):
            b.text = "*" + t.replace("*", "") + "*"
            b.kind = "caption"
    # 图题印在图的上方时，挪到图的下方（EPUB 里图题统一跟在图后）
    for i in range(len(live) - 1):
        a, c = live[i], live[i + 1]
        if a.kind == "caption" and c.kind == "image" and _FIG_CAP.match(a.text.strip("*")) and (i == 0 or live[i - 1].kind != "image"):
            a.kind, a.text, c.kind, c.text = c.kind, c.text, a.kind, a.text


_NOTE_MARK = re.compile(r"^\s*([①-⑳㉑-㉟]|\[\d{1,2}\]|〔\d{1,2}〕|\(\d{1,2}\)|（\d{1,2}）|\d{1,2}(?=[\s.、．)]|[^\d\s])|\*{1,3}|†|‡)\s*[.、．)]?\s*")


def attach_footnotes(blocks: list[Block], page: int, notes: list[str]) -> None:
    """把 OCR 单独识别出的页面脚注接回正文：找得到注码就在注码处引用，找不到就挂在本页最后一段。"""
    texts = [b for b in blocks if b.kind in ("text", "list") and not b.drop]
    if not texts or not notes:
        return
    k = 0
    for raw in notes:
        for note in _split_notes(raw):
            k += 1
            ref = f"[^p{page}-{k}]"
            m = _NOTE_MARK.match(note)
            mark = m.group(1) if m else ""
            body = note[m.end():].strip() if m else note.strip()
            if not body:
                continue
            host = None
            if mark:
                for cand in _mark_variants(mark):
                    for b in texts:
                        pos = _find_mark(b.text, cand)
                        if pos >= 0:
                            b.text = b.text[:pos] + ref + b.text[pos + len(cand):]
                            host = b
                            break
                    if host:
                        break
            if host is None:
                host = texts[-1]
                host.text = host.text.rstrip() + ref
            host.notes.append(f"{ref}: {body}")


def _split_notes(raw: str) -> list[str]:
    parts = re.split(r"\n+|(?<=[。.；;])\s*(?=[①-⑳])", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def _mark_variants(mark: str) -> list[str]:
    digits = re.sub(r"\D", "", mark)
    if digits:
        return [f"$^{{{digits}}}$", f"$^{digits}$", f"^{digits}^", f"<sup>{digits}</sup>", f"[{digits}]", f"〔{digits}〕"]
    return [mark]


def _find_mark(text: str, mark: str) -> int:
    if mark.startswith("*"):                  # 星号注码要和强调语法区分开：只认紧跟在文字后的孤立星号
        m = re.search(r"(?<=[^\s*])" + re.escape(mark) + r"(?![*\w])", text)
        return m.start() if m and text.count("*") % 2 == 1 else -1
    return text.find(mark)


# ---------------------------------------------------------------- 段落衔接

_END_OK = "。！？!?.：:；;…”’」』）)】》*`|>—"
_SOFT_END = re.compile(rf"[{CJK}，、,A-Za-z0-9（(《“‘\-]$")


def looks_continued(prev: Block, nxt: Block) -> bool:
    """没有模型判断时的兜底：上一页最后一段没有收尾，下一页开头看起来是接着写的。"""
    if prev.kind != "text" or nxt.kind != "text":
        return False
    a, b = prev.text.rstrip(), nxt.text.lstrip()
    if not a or not b or a.startswith("*") or len(a) < 30:
        return False
    if a[-1] in _END_OK or not _SOFT_END.search(a):
        return False
    if _LIST.match(b) or b[0] in "#>|![（(①" or re.match(r"^(图|表|Figure|Table)\s*\d", b):
        return False
    if _is_cjk(a[-1]) or a[-1] in "，、":
        return True
    return b[0].islower() or a[-1] in ",-"


def join_text(a: str, b: str) -> str:
    a, b = a.rstrip(), b.lstrip()
    if not a or not b:
        return a + b
    if a.endswith("-") and len(a) > 1 and a[-2].isascii() and a[-2].isalpha() and b[0].isascii() and b[0].islower():
        return a[:-1] + b
    if _is_cjk(a[-1]) or _is_cjk(b[0]) or a[-1] in _FULL_PUNCT + _OPEN_FULL or b[0] in _FULL_PUNCT:
        return a + b
    return a + " " + b


# ---------------------------------------------------------------- 给模型看的文本、修改清单

def number_blocks(blocks: list[Block]) -> None:
    for i, b in enumerate(blocks, 1):
        b.id = i


def render_for_llm(blocks: list[Block]) -> str:
    out: list[str] = []
    page = None
    for b in blocks:
        if b.page != page:
            if page is not None:
                out.append("</page>")
            out.append(f'<page n="{b.page}">')
            page = b.page
        body = to_markdown(b)
        out.append(f"[{b.id}] {body}" if "\n" not in body else f"[{b.id}]\n{body}")
    if page is not None:
        out.append("</page>")
    return "\n".join(out)


def parse_ops(text: str) -> tuple[list[list], int]:
    """解析模型输出的修改清单（每行一个 JSON 数组）。返回 (操作列表, 无法解析的行数)。"""
    ops: list[list] = []
    bad = 0
    t = text.strip()
    t = re.sub(r"^```(?:json|jsonl)?\s*\n|\n```\s*$", "", t)
    if t.startswith("[["):                      # 模型把所有操作包进了一个大数组
        try:
            data = json.loads(t)
            return [o for o in data if isinstance(o, list) and o], 0
        except json.JSONDecodeError:
            pass
    for line in t.split("\n"):
        s = line.strip().rstrip(",")
        if not s or not s.startswith("["):
            if s and s.upper() not in ("OK", "[]", "无", "NONE"):
                bad += 1
            continue
        try:
            op = json.loads(s)
        except json.JSONDecodeError:
            bad += 1
            continue
        if isinstance(op, list) and op and isinstance(op[0], str):
            ops.append(op)
        elif op:
            bad += 1
    return ops, bad


def _edit_size(old: str, new: str) -> int:
    """两段文字不同的字符数（去掉相同的前后缀后，较长一边的长度）。"""
    a, b = old, new
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    j = 0
    while j < min(len(a), len(b)) - i and a[-1 - j] == b[-1 - j]:
        j += 1
    return max(len(a), len(b)) - i - j


def _flex(old: str) -> re.Pattern | None:
    """允许空白差异的匹配：模型抄写原文时常会多一个或少一个空格。"""
    toks = [re.escape(c) for c in re.sub(r"\s+", "", old)]
    if len(toks) < 2:
        return None
    return re.compile(r"\s*".join(toks))


def apply_ops(blocks: list[Block], ops: list[list]) -> dict:
    """把修改清单应用到块上。无法定位、或看起来像在删改正文的操作一律跳过。"""
    by_id = {b.id: b for b in blocks}
    stat = {"fix": 0, "set": 0, "join": 0, "drop": 0, "head": 0, "skipped": 0, "look": []}

    def get(i) -> Block | None:
        try:
            return by_id.get(int(i))
        except (TypeError, ValueError):
            return None

    for op in ops:
        name = str(op[0]).lower()
        if name == "look":
            stat["look"].extend(int(x) for x in op[1:] if str(x).isdigit())
            continue
        b = get(op[1]) if len(op) > 1 else None
        if b is None:
            stat["skipped"] += 1
            continue
        if name == "fix" and len(op) >= 4 and isinstance(op[2], str) and isinstance(op[3], str):
            old, new = op[2], op[3]
            if not old or old == new:
                continue
            body = to_markdown(b) if b.kind == "heading" else b.text
            if old in body:
                body = body.replace(old, new, 1)
            else:
                pat = _flex(old)
                m = pat.search(body) if pat else None
                if not m:
                    stat["skipped"] += 1
                    continue
                body = body[:m.start()] + new + body[m.end():]
            if len(old) > 40 and len(new) < len(old) * 0.5:      # 不允许借“改错”删掉大段正文
                stat["skipped"] += 1
                continue
            if b.kind in ("text", "list", "heading") and _edit_size(old, new) > max(8, len(old) // 2):
                stat["skipped"] += 1                              # 改动太大，不像是在纠正错字，更像改写
                continue
            _set_body(b, body)
            stat["fix"] += 1
        elif name == "set" and len(op) >= 3 and isinstance(op[2], str):
            new = op[2].strip()
            if not new or (b.kind in ("text", "list") and len(b.text) > 80 and len(new) < len(b.text) * 0.6):
                stat["skipped"] += 1
                continue
            if b.kind == "image":
                stat["skipped"] += 1
                continue
            _set_body(b, new, reclassify=True)
            stat["set"] += 1
        elif name == "join":
            if b.kind in ("text", "list"):
                b.join = True
                stat["join"] += 1
        elif name == "drop":
            if b.kind in ("image", "code", "math") or (b.kind == "text" and len(b.text) > 400 and not is_toc_page(b.text)):
                stat["skipped"] += 1       # 插图、代码、公式和大段正文不能删
                continue
            b.drop = True
            stat["drop"] += 1
        elif name == "head":
            if b.kind in ("text", "heading") and "\n" not in b.text and len(b.text) <= 120:
                if b.kind == "text":
                    b.text = b.text.strip("*").strip()
                    b.level = 0
                b.kind, b.marked = "heading", True
                stat["head"] += 1
        elif name == "text":
            if b.kind == "heading":
                b.kind, b.level, b.marked = "text", 0, True
                stat["head"] += 1
        else:
            stat["skipped"] += 1
    return stat


def _set_body(b: Block, body: str, reclassify: bool = False) -> None:
    if b.kind == "heading" and not reclassify:
        h = _HEADING.match(body.strip())
        b.text = h.group(2).strip() if h else body.strip().lstrip("#").strip()
        return
    if reclassify:
        parts = split_blocks(body, b.page)      # 模型重写时可能把一个块整理成“代码 + 段落 + 标题”几块
        if not parts:
            return
        nb = parts[0]
        if b.kind == "heading" and nb.kind == "text" and len(parts) == 1:
            b.text = nb.text
            return
        if nb.kind == "heading" and b.kind != "heading":
            b.marked = True
        b.kind, b.text, b.level = nb.kind, nb.text, nb.level or b.level
        for extra in parts[1:]:
            extra.marked = extra.kind == "heading"
        b.more = parts[1:]
        return
    b.text = body


def expand(blocks: list[Block]) -> list[Block]:
    """把整块重写时多出来的块展开到列表里。"""
    out: list[Block] = []
    for b in blocks:
        out.append(b)
        if b.more:
            out.extend(b.more)
            b.more = []
    return out


# ---------------------------------------------------------------- 整理与拼接

def typeset(blocks: list[Block]) -> None:
    """确定性的排版整理：标点、图题。"""
    for b in blocks:
        if b.drop:
            continue
        if b.kind == "heading":
            b.text = space_heading(fix_punct(b.text))
        elif b.kind == "text":
            b.text = fix_punct(b.text)
        elif b.kind == "list":
            b.text = "\n".join(fix_punct(ln) for ln in b.text.split("\n"))
    mark_captions(blocks)


# 原书页码标记：正文里“从这里开始是原书第 N 页”。用私用区字符包着页码，Markdown 渲染时原样穿过，
# 生成 EPUB 时换成看不见的锚点（阅读器靠它把 EPUB 和原 PDF 对上页），导出 Markdown 时去掉。
PAGE_MARK = "\ue000{}\ue001"
PAGE_MARK_RE = re.compile("\ue000(\\d+)\ue001")


def strip_page_marks(md: str) -> str:
    md = re.sub("(?m)^(?:\ue000\\d+\ue001)+\n+", "", md)
    return PAGE_MARK_RE.sub("", md)


def assemble(blocks: list[Block], page_marks: bool = False) -> str:
    """把全书的块拼成 Markdown：接续的段落并入上一段，脚注定义跟在所属段落之后。

    page_marks：在每一页内容开始的地方插入原书页码标记。
    """
    out: list[str] = []
    pending_notes: list[str] = []
    last_text = -1                    # out 中最近一个正文段落的下标
    cur_page = None

    def flush_notes():
        nonlocal last_text
        if pending_notes:
            out.extend(pending_notes)
            pending_notes.clear()
            last_text = -1

    for b in blocks:
        if b.drop or not b.text.strip():
            continue
        mark = ""
        if page_marks and b.page != cur_page:
            cur_page = b.page
            mark = PAGE_MARK.format(b.page)
        if b.kind == "text" and b.join and last_text >= 0:
            joined = join_text(out[last_text], b.text)
            if mark:                  # 段落跨页：标记插在两页文字相接的位置
                tail = b.text.lstrip()
                at = len(joined) - len(tail) if joined.endswith(tail) else len(joined)
                joined = joined[:at] + mark + joined[at:]
            out[last_text] = joined
            pending_notes.extend(b.notes)
            continue
        if b.kind in ("text", "heading"):
            flush_notes()
        if mark and b.kind != "heading":
            out.append(mark)
        out.append(to_markdown(b))
        if b.kind == "text":
            last_text = len(out) - 1
        elif b.kind in ("heading", "list", "code", "table"):
            last_text = -1 if b.kind == "heading" else last_text
        if mark and b.kind == "heading":      # 标题要留在章节文件的开头，标记放在它后面
            out.append(mark)
        pending_notes.extend(b.notes)
    flush_notes()
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(out)).strip() + "\n"
