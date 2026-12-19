"""把校对后的 Markdown 排成 EPUB 3 电子书。

支持：章节拆分与多级目录、图片与图题、表格、代码块、脚注（阅读器内弹出）、
LaTeX 公式（MathML 或 SVG 图片）、封面。
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import shutil
import subprocess
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree
from lxml import html as lhtml
from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin

from .blocks import PAGE_MARK_RE
from .config import TOOLS_DIR

XHTML_NS = "http://www.w3.org/1999/xhtml"

# ---------------------------------------------------------------- 样式

BOOK_CSS = """@charset "utf-8";
html, body { margin: 0; padding: 0; }
body { line-height: 1.8; text-align: justify; overflow-wrap: break-word; word-wrap: break-word; }
h1, h2, h3, h4, h5, h6 { font-weight: bold; line-height: 1.4; text-align: left; text-indent: 0;
  page-break-after: avoid; break-after: avoid; hyphens: none; -epub-hyphens: none; }
h1 { font-size: 1.6em; margin: 2.2em 0 1.4em; text-align: center; }
h2 { font-size: 1.3em; margin: 1.9em 0 0.8em; }
h3 { font-size: 1.12em; margin: 1.6em 0 0.6em; }
h4, h5, h6 { font-size: 1em; margin: 1.3em 0 0.5em; }
p { margin: 0.55em 0; orphans: 2; widows: 2; }
body.cjk p { text-indent: 2em; margin: 0.35em 0; }
a { text-decoration: none; }
blockquote { margin: 1em 0; padding: 0 0 0 1em; border-left: 0.2em solid #999; }
body.cjk blockquote p { text-indent: 0; }
ul, ol { margin: 0.6em 0; padding-left: 2em; }
li { margin: 0.2em 0; }
li p, td p, th p, body.cjk li p, body.cjk td p, body.cjk th p { text-indent: 0; margin: 0.2em 0; }
hr { border: 0; border-top: 1px solid #999; margin: 2em 25%; }

pre { font-family: "SF Mono", Menlo, Consolas, "DejaVu Sans Mono", "Courier New", monospace;
  font-size: 0.82em; line-height: 1.55; text-align: left; text-indent: 0;
  white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-all; tab-size: 4;
  margin: 1em 0; padding: 0.8em 1em; border-radius: 6px; background: rgba(127, 127, 127, 0.13);
  hyphens: none; -epub-hyphens: none; }
code { font-family: "SF Mono", Menlo, Consolas, "DejaVu Sans Mono", "Courier New", monospace;
  font-size: 0.9em; padding: 0 0.25em; border-radius: 3px; background: rgba(127, 127, 127, 0.13); }
pre code { font-size: 1em; padding: 0; background: none; }

figure { margin: 1.3em 0; padding: 0; text-align: center; text-indent: 0; page-break-inside: avoid; break-inside: avoid; }
figure img { max-width: 100%; height: auto; }
img { max-width: 100%; }
figcaption, p.caption, body.cjk p.caption { font-size: 0.88em; line-height: 1.5; text-align: center; text-indent: 0; margin: 0.6em 0; }
figcaption em, p.caption em { font-style: normal; }

.table-wrap { margin: 1em 0; overflow-x: auto; text-indent: 0; }
table { border-collapse: collapse; margin: 0 auto; font-size: 0.9em; line-height: 1.5; max-width: 100%; }
th, td { border: 1px solid #888; padding: 0.3em 0.6em; text-align: left; text-indent: 0; vertical-align: top; }
th { font-weight: bold; background: rgba(127, 127, 127, 0.13); }

.math-block { margin: 1em 0; text-align: center; text-indent: 0; overflow-x: auto; overflow-y: hidden; }
.math-block .eqno { float: right; margin-left: 0.5em; }
img.math-inline { max-width: none; }
img.math-display { max-width: 100%; }
.math-src { font-size: 0.85em; }

sup { font-size: 0.72em; line-height: 0; }
.footnotes-sep { margin: 2.5em 0 0; border-top: 1px solid #999; width: 30%; margin-left: 0; }
section.footnotes { font-size: 0.86em; line-height: 1.6; }
section.footnotes ol { padding-left: 1.8em; }
section.footnotes p, body.cjk section.footnotes p { text-indent: 0; }
aside.footnote p, body.cjk aside.footnote p { text-indent: 0; }

p.pb, body.cjk p.pb { margin: 0; height: 0; text-indent: 0; }

body.cover { text-align: center; }
body.cover img { max-width: 100%; max-height: 100%; }
nav#toc ol { list-style: none; padding-left: 1.2em; }
nav#toc > ol { padding-left: 0; }
nav#toc li { margin: 0.3em 0; }
"""

ALLOWED_TAGS = {
    "p", "br", "hr", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6", "a", "img", "em", "strong", "b", "i", "u",
    "s", "del", "ins", "sub", "sup", "code", "pre", "kbd", "samp", "var", "blockquote", "ul", "ol", "li", "dl", "dt",
    "dd", "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col", "figure", "figcaption",
    "section", "aside", "small", "mark", "cite", "q", "abbr", "ruby", "rt", "rp",
}
ALLOWED_ATTRS = {"id", "class", "href", "src", "alt", "title", "colspan", "rowspan", "lang", "start", "type",
                 "data-epub-type", "data-m", "role", "style"}


@dataclass
class TocItem:
    level: int
    text: str
    href: str
    children: list["TocItem"] = field(default_factory=list)


@dataclass
class BookMeta:
    title: str = "未命名"
    author: str = ""
    publisher: str = ""
    language: str = "zh-CN"
    description: str = ""


# ---------------------------------------------------------------- Markdown 预处理

_FENCE = re.compile(r"^(\s{0,3})(`{3,}|~{3,})")
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")


def iter_headings(md: str):
    """逐行找出代码块之外的标题，产出 (行号, 级别, 文本)。"""
    fence = None
    for i, line in enumerate(md.split("\n")):
        m = _FENCE.match(line)
        if m:
            mark = m.group(2)[0]
            if fence is None:
                fence = mark
            elif fence == mark:
                fence = None
            continue
        if fence is None:
            h = _HEADING.match(line)
            if h:
                yield i, len(h.group(1)), h.group(2).strip()


def split_sections(md: str, max_chars: int = 120_000) -> list[tuple[str, str]]:
    """按最高一级标题把全书切成若干文件；过长的章再按下一级标题切。返回 [(标题, markdown)]。"""
    lines = md.split("\n")
    heads = [h for h in iter_headings(md) if h[1] <= 4]      # 5、6 级是不进目录的小标题，不用来分章
    if not heads:
        return [("正文", md)]
    top = min(lv for _, lv, _ in heads)

    def cut(start: int, end: int, level: int, default_title: str) -> list[tuple[str, str]]:
        idx = [(i, t) for i, lv, t in heads if start <= i < end and lv == level]
        out: list[tuple[str, str]] = []
        if not idx:
            return [(default_title, "\n".join(lines[start:end]))]
        if idx[0][0] > start:
            pre = "\n".join(lines[start:idx[0][0]])
            if pre.strip():
                out.append((default_title, pre))
        for k, (i, title) in enumerate(idx):
            j = idx[k + 1][0] if k + 1 < len(idx) else end
            body = "\n".join(lines[i:j])
            if len(body) > max_chars and level < 3:
                sub = cut(i, j, level + 1, title)
                out.extend(sub)
            else:
                out.append((title, body))
        return out

    return cut(0, len(lines), top, "扉页")


# ---------------------------------------------------------------- 公式

_TAG = re.compile(r"\\tag\*?\s*\{([^{}]*)\}")


def _clean_tex(tex: str) -> tuple[str, str]:
    """去掉 \\tag{…}，返回 (公式, 编号)。"""
    eqno = ""
    m = _TAG.search(tex)
    if m:
        eqno = m.group(1).strip()
        tex = _TAG.sub("", tex)
    return tex.strip(), eqno


def convert_math(items: list[dict], fmt: str, log=None) -> list[dict]:
    """批量把 LaTeX 转成 MathML 或 SVG。优先用 MathJax（需要 Node），不可用时退回 latex2mathml。"""
    if not items:
        return []
    script = TOOLS_DIR / "texmath.cjs"
    node = shutil.which("node")
    if node and script.exists() and (TOOLS_DIR / "node_modules" / "mathjax-full").exists():
        try:
            p = subprocess.run([node, str(script), fmt], input=json.dumps(items).encode("utf-8"),
                               capture_output=True, timeout=600, cwd=str(TOOLS_DIR),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if p.returncode == 0:
                return json.loads(p.stdout.decode("utf-8"))
            if log:
                log(f"MathJax 转换失败，改用备用转换器：{p.stderr.decode('utf-8', 'replace')[:200]}")
        except Exception as e:  # noqa: BLE001
            if log:
                log(f"MathJax 转换失败，改用备用转换器：{e}")
    from latex2mathml.converter import convert as l2m

    out = []
    for it in items:
        try:
            mml = l2m(it["tex"], display="block" if it["display"] else "inline")
            etree.fromstring(mml.encode("utf-8"))
            out.append({"ok": True, "mathml": mml})
        except Exception as e:  # noqa: BLE001
            out.append({"ok": False, "error": str(e)})
    return out


#   MathML Core（Chromium 系阅读器）不再支持 mathvariant 属性，ℝ、𝒩、粗体向量等要直接换成
#   Unicode 数学字母才能正确显示。下面是各种字体在 Unicode 里的起始码位：(大写, 小写, 数字)。
_VARIANT_BASE = {
    "bold": (0x1D400, 0x1D41A, 0x1D7CE),
    "italic": (0x1D434, 0x1D44E, None),
    "bold-italic": (0x1D468, 0x1D482, None),
    "script": (0x1D49C, 0x1D4B6, None),
    "bold-script": (0x1D4D0, 0x1D4EA, None),
    "fraktur": (0x1D504, 0x1D51E, None),
    "double-struck": (0x1D538, 0x1D552, 0x1D7D8),
    "bold-fraktur": (0x1D56C, 0x1D586, None),
    "sans-serif": (0x1D5A0, 0x1D5BA, 0x1D7E2),
    "bold-sans-serif": (0x1D5D4, 0x1D5EE, 0x1D7EC),
    "sans-serif-italic": (0x1D608, 0x1D622, None),
    "sans-serif-bold-italic": (0x1D63C, 0x1D656, None),
    "monospace": (0x1D670, 0x1D68A, 0x1D7F6),
}
_VARIANT_GREEK = {"bold": (0x1D6A8, 0x1D6C2), "italic": (0x1D6E2, 0x1D6FC), "bold-italic": (0x1D71C, 0x1D736)}
_VARIANT_HOLES = {      # Unicode 里早就单独编码的字母
    "script": {"B": "ℬ", "E": "ℰ", "F": "ℱ", "H": "ℋ", "I": "ℐ", "L": "ℒ", "M": "ℳ", "R": "ℛ", "e": "ℯ", "g": "ℊ", "o": "ℴ"},
    "fraktur": {"C": "ℭ", "H": "ℌ", "I": "ℑ", "R": "ℜ", "Z": "ℨ"},
    "double-struck": {"C": "ℂ", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ"},
    "italic": {"h": "ℎ"},
}
_VARIANT_ALIAS = {"-tex-calligraphic": "script", "-tex-bold-calligraphic": "bold-script", "-tex-mathit": "italic",
                  "-tex-oldstyle": "normal", "-tex-bold-oldstyle": "bold", "-tex-variant": "normal"}
_VARIANT_TOKEN = re.compile(r'<(mi|mn|mo|mtext)([^>]*?)\smathvariant="([^"]+)"([^>]*)>([^<]*)</\1>')


def _map_variant_char(ch: str, variant: str) -> str:
    hole = _VARIANT_HOLES.get(variant, {}).get(ch)
    if hole:
        return hole
    upper, lower, digit = _VARIANT_BASE[variant]
    if "A" <= ch <= "Z":
        return chr(upper + ord(ch) - 65)
    if "a" <= ch <= "z":
        return chr(lower + ord(ch) - 97)
    if "0" <= ch <= "9" and digit:
        return chr(digit + ord(ch) - 48)
    greek = _VARIANT_GREEK.get(variant)
    if greek:
        if "Α" <= ch <= "Ω" and ch != "΢":
            return chr(greek[0] + ord(ch) - 0x391)
        if "α" <= ch <= "ω":
            return chr(greek[1] + ord(ch) - 0x3B1)
    return ch


def portable_mathml(mml: str) -> str:
    """把 mathvariant 属性换成对应的 Unicode 数学字母，让不同阅读器显示一致。"""

    def repl(m: re.Match) -> str:
        tag, pre, variant, post, text = m.groups()
        variant = _VARIANT_ALIAS.get(variant, variant)
        raw = html.unescape(text)
        if variant not in _VARIANT_BASE or (variant == "italic" and len(raw) != 1):
            keep = f' mathvariant="{variant}"' if variant in ("normal", "italic", "bold") else ""
            return f"<{tag}{pre}{keep}{post}>{text}</{tag}>"
        mapped = "".join(_map_variant_char(c, variant) for c in raw)
        normal = ' mathvariant="normal"' if tag == "mi" and len(raw) == 1 else ""
        return f"<{tag}{pre}{normal}{post}>{html.escape(mapped, quote=False)}</{tag}>"

    return _VARIANT_TOKEN.sub(repl, mml)


# ---------------------------------------------------------------- 渲染

class Renderer:
    def __init__(self, image_dir: Path, lang: str):
        self.image_dir = image_dir
        self.lang = lang
        self.math: list[dict] = []
        self.images: dict[str, Path] = {}     # epub 内文件名 -> 源文件
        self.missing_images: list[str] = []
        self.page_anchors: dict[int, str] = {}     # 原书页码 -> "章节文件#pg-N"
        self._file = ""
        md = MarkdownIt("commonmark", {"html": True, "xhtmlOut": True, "typographer": False})
        md.enable(["table", "strikethrough"])
        md.use(dollarmath_plugin, allow_labels=False, allow_space=True, allow_digits=True, double_inline=True)
        md.use(footnote_plugin)
        # 直接登记到规则表（add_render_rule 会把函数重新绑定到渲染器对象上，拿不到本对象的状态）
        md.renderer.rules["math_inline"] = self._math_inline
        md.renderer.rules["math_inline_double"] = self._math_block
        md.renderer.rules["math_block"] = self._math_block
        md.renderer.rules["image"] = self._image
        self.md = md

    # -- 公式先放占位符，全书渲染完后统一转换
    def _add_math(self, tex: str, display: bool) -> int:
        tex, eqno = _clean_tex(PAGE_MARK_RE.sub("", tex))
        self.math.append({"tex": tex, "display": display, "eqno": eqno})
        return len(self.math) - 1

    def _math_inline(self, tokens, idx, options, env):
        i = self._add_math(tokens[idx].content, False)
        return f'<span data-m="{i}"></span>'

    def _math_block(self, tokens, idx, options, env):
        i = self._add_math(tokens[idx].content, True)
        return f'<div data-m="{i}"></div>\n'

    def _image(self, tokens, idx, options, env):
        tok = tokens[idx]
        src = (tok.attrGet("src") or "").strip()
        alt = html.escape(tok.content or "", quote=True)
        name = src.replace("\\", "/").split("/")[-1].split("?")[0]
        path = self.image_dir / name
        if not name or not path.exists():
            self.missing_images.append(src)
            return f"<span>[图片缺失：{html.escape(src)}]</span>"
        self.images[name] = path
        return f'<img src="../images/{html.escape(name, quote=True)}" alt="{alt}"/>'

    def render(self, md_text: str, file_name: str) -> tuple[str, list[tuple[int, str, str]]]:
        """渲染一个章节文件，返回 (XHTML 正文片段, [(级别, 标题文本, 锚点)])。"""
        self._file = file_name
        tokens = self.md.parse(md_text, {})
        heads: list[tuple[int, str, str]] = []
        n = 0
        for i, tok in enumerate(tokens):
            if tok.type == "heading_open":
                n += 1
                hid = f"h{n}"
                tok.attrSet("id", hid)
                inline = tokens[i + 1]
                heads.append((int(tok.tag[1]), _plain_text(inline), hid))
        body = self.md.renderer.render(tokens, self.md.options, {})
        return self._to_xhtml(body), heads

    def _to_xhtml(self, body: str) -> str:
        if not body.strip():
            return ""
        root = lhtml.fragment_fromstring(body, create_parent="div")
        for el in list(root.iter()):
            if not isinstance(el.tag, str):      # 注释、处理指令：删掉但保留其后的文字
                if el.getparent() is not None:
                    el.drop_tree()
                continue
            tag = el.tag.lower()
            if tag in ("script", "style", "iframe", "object", "embed", "form", "input", "button", "link", "meta"):
                el.drop_tree()
                continue
            if el is not root and tag not in ALLOWED_TAGS:
                el.drop_tag()
                continue
            for k in list(el.attrib):
                if k.lower() not in ALLOWED_ATTRS or k.lower().startswith("on"):
                    del el.attrib[k]
        self._figures(root)
        self._tables(root)
        self._footnotes(root)
        self._page_marks(root)
        parts = []
        if root.text and root.text.strip():
            parts.append(f"<p>{html.escape(root.text.strip())}</p>")
        for child in root:
            parts.append(etree.tostring(child, encoding="unicode", method="xml"))
        out = PAGE_MARK_RE.sub("", "\n".join(parts))      # 属性值里万一还有残留的标记
        return out.replace("data-epub-type=", "epub:type=")

    # -- 原书页码标记 → 看不见的锚点 <span epub:type="pagebreak" id="pg-N"/>
    def _anchor(self, num: str):
        span = etree.Element("span")
        n = int(num)
        if n not in self.page_anchors:      # 同一页只留第一个锚点
            self.page_anchors[n] = f"{self._file}#pg-{n}"
            span.set("id", f"pg-{n}")
            span.set("data-epub-type", "pagebreak")
            span.set("role", "doc-pagebreak")
            span.set("aria-label", str(n))
        return span

    def _page_marks(self, root):
        # 单独成段的标记：并到后面那个块的开头（空段落在分栏排版里可能落到上一页的末尾）
        for p in reversed(list(root.iter("p"))):
            text = (p.text or "").strip()
            if len(p) or not text or PAGE_MARK_RE.sub("", text):
                continue
            spans = [self._anchor(n) for n in PAGE_MARK_RE.findall(text)]
            prev = p.getprevious()
            if prev is not None and prev.tag in ("h1", "h2", "h3", "h4", "h5", "h6"):      # 这一页以标题开头
                prev.extend(spans)
                p.drop_tree()
                continue
            target = p.getnext()
            while target is not None and target.tag in ("ul", "ol", "blockquote", "section", "aside", "dl"):
                target = target[0] if len(target) else None
            if target is None or not isinstance(target.tag, str) or target.tag in ("hr", "table", "img", "br"):
                p.text = None
                p.set("class", "pb")
                p.extend(spans)
                continue
            spans[-1].tail = target.text
            target.text = None
            for i, s in enumerate(spans):
                target.insert(i, s)
            p.drop_tree()
        # 段落中间的标记（跨页的段落）
        for el in list(root.iter()):
            if not isinstance(el.tag, str):
                continue
            if el.text and "\ue000" in el.text:
                parts = PAGE_MARK_RE.split(el.text)
                el.text = parts[0]
                for k in range(1, len(parts), 2):
                    s = self._anchor(parts[k])
                    s.tail = parts[k + 1]
                    el.insert(k // 2, s)
            if el is not root and el.tail and "\ue000" in el.tail:
                parts = PAGE_MARK_RE.split(el.tail)
                el.tail = parts[0]
                parent, at = el.getparent(), el.getparent().index(el)
                for k in range(1, len(parts), 2):
                    s = self._anchor(parts[k])
                    s.tail = parts[k + 1]
                    at += 1
                    parent.insert(at, s)

    @staticmethod
    def _only_child(p, tag: str):
        kids = list(p)
        if len(kids) == 1 and kids[0].tag == tag and not (p.text or "").strip() and not (kids[0].tail or "").strip():
            return kids[0]
        return None

    def _figures(self, root):
        # 整段斜体 = 图题/表题
        for p in root.iter("p"):
            if self._only_child(p, "em") is not None:
                p.set("class", "caption")
        # 只含图片的段落 → <figure>，紧随其后的图题并入 <figcaption>
        for p in list(root.iter("p")):
            imgs = [c for c in p if c.tag == "img"]
            others = [c for c in p if c.tag not in ("img", "br")]
            text = (p.text or "") + "".join((c.tail or "") for c in p)
            if not imgs or others or text.strip():
                continue
            fig = etree.Element("figure")
            for im in imgs:
                im.tail = None
                fig.append(im)
            nxt = p.getnext()
            if nxt is not None and nxt.tag == "p" and nxt.get("class") == "caption":
                cap = etree.SubElement(fig, "figcaption")
                cap.text = nxt.text
                for c in list(nxt):
                    cap.append(c)
                nxt.getparent().remove(nxt)
            else:
                alt = (imgs[0].get("alt") or "").strip()
                if len(alt) > 3 and not alt.lower().startswith(("image", "img", "图片")):
                    etree.SubElement(fig, "figcaption").text = alt
            fig.tail = p.tail
            p.getparent().replace(p, fig)

    @staticmethod
    def _tables(root):
        for t in list(root.iter("table")):
            parent = t.getparent()
            if parent is not None and parent.get("class") == "table-wrap":
                continue
            wrap = etree.Element("div")
            wrap.set("class", "table-wrap")
            wrap.tail = t.tail
            t.tail = None
            parent.replace(t, wrap)
            wrap.append(t)

    @staticmethod
    def _footnotes(root):
        for sup in root.iter("sup"):
            if "footnote-ref" in (sup.get("class") or ""):
                for a in sup.iter("a"):
                    a.set("data-epub-type", "noteref")
                    if a.text:
                        a.text = a.text.strip("[]")
        for sec in root.iter("section"):
            if "footnotes" in (sec.get("class") or ""):
                sec.set("data-epub-type", "footnotes")
                for li in sec.iter("li"):
                    if "footnote-item" in (li.get("class") or ""):
                        li.set("data-epub-type", "footnote")


def _plain_text(inline_token) -> str:
    out = []
    for c in inline_token.children or []:
        if c.type in ("text", "code_inline"):
            out.append(c.content)
        elif c.type in ("math_inline", "math_inline_double"):
            out.append(c.content)
        elif c.type == "softbreak":
            out.append(" ")
    text = "".join(out) or inline_token.content
    return re.sub(r"\s+", " ", PAGE_MARK_RE.sub("", text)).strip()


# ---------------------------------------------------------------- 打包

def _page(title: str, body: str, lang: str, body_class: str = "", css: str = "../styles/book.css") -> str:
    cls = f' class="{body_class}"' if body_class else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="{XHTML_NS}" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}">\n'
        f'<head>\n<meta charset="utf-8"/>\n<title>{html.escape(title)}</title>\n'
        f'<link rel="stylesheet" type="text/css" href="{css}"/>\n</head>\n'
        f"<body{cls}>\n{body}\n</body>\n</html>\n"
    )


def _nest(flat: list[TocItem], max_depth: int = 3) -> list[TocItem]:
    if not flat:
        return []
    base = min(t.level for t in flat)
    root: list[TocItem] = []
    stack: list[TocItem] = []
    for t in flat:
        depth = min(t.level - base, max_depth - 1)
        while len(stack) > depth:
            stack.pop()
        item = TocItem(depth, t.text, t.href)
        (stack[-1].children if stack else root).append(item)
        stack.append(item)
    return root


def _nav_ol(items: list[TocItem], prefix: str) -> str:
    if not items:
        return ""
    rows = []
    for it in items:
        rows.append(f'<li><a href="{prefix}{it.href}">{html.escape(it.text)}</a>{_nav_ol(it.children, prefix)}</li>')
    return "<ol>\n" + "\n".join(rows) + "\n</ol>"


def _ncx_points(items: list[TocItem], counter: list[int]) -> str:
    out = []
    for it in items:
        counter[0] += 1
        out.append(
            f'<navPoint id="np{counter[0]}" playOrder="{counter[0]}"><navLabel><text>{html.escape(it.text)}</text></navLabel>'
            f'<content src="{it.href}"/>{_ncx_points(it.children, counter)}</navPoint>'
        )
    return "\n".join(out)


_MEDIA = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
          ".svg": "image/svg+xml", ".webp": "image/webp"}


def build_epub(md_text: str, image_dir: Path, out_path: Path, meta: BookMeta, *, cover: Path | None = None,
               math_format: str = "mathml", log=None) -> dict:
    """生成 EPUB，返回统计信息。"""
    log = log or (lambda s: None)
    lang = meta.language or "zh-CN"
    cjk = lang.lower().startswith(("zh", "ja", "ko"))
    body_class = "cjk" if cjk else ""
    r = Renderer(image_dir, lang)

    sections = [(t, s) for t, s in split_sections(md_text) if s.strip()]
    files: list[dict] = []
    flat_toc: list[TocItem] = []
    for n, (title, sec_md) in enumerate(sections, 1):
        name = f"text/sec{n:04d}.xhtml"
        body, heads = r.render(sec_md, name)
        if not body.strip():
            continue
        files.append({"name": name, "title": title, "body": body})
        if not heads and n == 1:
            flat_toc.append(TocItem(1, title, name))
        for level, text, hid in heads:
            if level <= 4:
                flat_toc.append(TocItem(level, text, f"{name}#{hid}"))

    # 公式统一转换，再回填占位符
    results = convert_math([{"tex": m["tex"], "display": m["display"]} for m in r.math], math_format, log)
    math_files: dict[str, str] = {}
    failed = 0
    rendered: list[str] = []
    for i, (m, res) in enumerate(zip(r.math, results)):
        tex_attr = html.escape(m["tex"], quote=True)
        eqno = f'<span class="eqno">({html.escape(m["eqno"])})</span>' if m["eqno"] else ""
        if not res.get("ok"):
            failed += 1
            src = f'<code class="math-src">{html.escape(m["tex"])}</code>'
            rendered.append(f'<div class="math-block">{eqno}{src}</div>' if m["display"] else src)
            continue
        if math_format == "svg" and res.get("svg"):
            fname = f"math/eq{i + 1:05d}.svg"
            math_files[fname] = res["svg"]
            style = f'width:{res["width"]};height:{res["height"]};vertical-align:{res["valign"]}'
            if m["display"]:
                rendered.append(f'<div class="math-block">{eqno}<img class="math-display" src="../{fname}" alt="{tex_attr}" style="{style}"/></div>')
            else:
                rendered.append(f'<img class="math-inline" src="../{fname}" alt="{tex_attr}" style="{style}"/>')
        else:
            mml = re.sub(r'\s+data-[\w-]+="[^"]*"', "", res["mathml"])     # 去掉 MathJax 的内部标记
            mml = portable_mathml(re.sub(r">\s+<", "><", mml).strip())
            if "alttext=" not in mml[:200]:
                mml = mml.replace("<math", f'<math alttext="{tex_attr}"', 1)
            rendered.append(f'<div class="math-block">{eqno}{mml}</div>' if m["display"] else mml)

    ph = re.compile(r'<(span|div) data-m="(\d+)"\s*(?:/>|></\1>)')
    for f in files:
        f["body"] = ph.sub(lambda mo: rendered[int(mo.group(2))], f["body"])
        f["mathml"] = "<math" in f["body"]

    book_id = f"urn:uuid:{uuid.uuid4()}"
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    toc = _nest(flat_toc)

    manifest: list[str] = []
    spine: list[str] = []
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)

        def put(name: str, data: str | bytes):
            z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)

        put("META-INF/container.xml",
            '<?xml version="1.0" encoding="utf-8"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        put("OEBPS/styles/book.css", BOOK_CSS)
        manifest.append('<item id="css" href="styles/book.css" media-type="text/css"/>')

        cover_meta = ""
        if cover and cover.exists():
            ext = cover.suffix.lower()
            put(f"OEBPS/images/cover{ext}", cover.read_bytes())
            manifest.append(f'<item id="cover-img" href="images/cover{ext}" media-type="{_MEDIA.get(ext, "image/jpeg")}" properties="cover-image"/>')
            put("OEBPS/text/cover.xhtml", _page("封面", f'<div><img src="../images/cover{ext}" alt="封面"/></div>', lang, "cover"))
            manifest.append('<item id="cover" href="text/cover.xhtml" media-type="application/xhtml+xml"/>')
            spine.append('<itemref idref="cover" linear="yes"/>')
            cover_meta = '<meta name="cover" content="cover-img"/>'

        for n, f in enumerate(files, 1):
            put(f"OEBPS/{f['name']}", _page(f["title"], f["body"], lang, body_class))
            props = ' properties="mathml"' if f["mathml"] else ""
            manifest.append(f'<item id="sec{n}" href="{f["name"]}" media-type="application/xhtml+xml"{props}/>')
            spine.append(f'<itemref idref="sec{n}"/>')

        for n, (name, path) in enumerate(sorted(r.images.items()), 1):
            ext = path.suffix.lower()
            put(f"OEBPS/images/{name}", path.read_bytes())
            manifest.append(f'<item id="img{n}" href="images/{html.escape(name, quote=True)}" media-type="{_MEDIA.get(ext, "image/jpeg")}"/>')
        for n, (name, svg) in enumerate(sorted(math_files.items()), 1):
            put(f"OEBPS/{name}", svg)
            manifest.append(f'<item id="eq{n}" href="{name}" media-type="image/svg+xml"/>')

        nav_body = f'<nav epub:type="toc" id="toc" role="doc-toc">\n<h1>目录</h1>\n{_nav_ol(toc, "")}\n</nav>'
        if not toc:
            nav_body = f'<nav epub:type="toc" id="toc"><h1>目录</h1><ol><li><a href="{files[0]["name"] if files else "nav.xhtml"}">正文</a></li></ol></nav>'
        pages = sorted(r.page_anchors.items())
        if pages:      # 原书页码表：阅读器用它显示“原书第 N 页”，并和原 PDF 对照翻页
            rows = "\n".join(f'<li><a href="{href}">{n}</a></li>' for n, href in pages)
            nav_body += f'\n<nav epub:type="page-list" id="page-list" hidden="hidden">\n<h2>原书页码</h2>\n<ol>\n{rows}\n</ol>\n</nav>'
        put("OEBPS/nav.xhtml", _page("目录", nav_body, lang, body_class, css="styles/book.css"))
        manifest.append('<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>')

        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            f'<head><meta name="dtb:uid" content="{book_id}"/><meta name="dtb:depth" content="3"/>'
            '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>\n'
            f"<docTitle><text>{html.escape(meta.title)}</text></docTitle>\n<navMap>\n{_ncx_points(toc, [0])}\n</navMap>\n</ncx>\n"
        )
        put("OEBPS/toc.ncx", ncx)
        manifest.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')

        dc = [f'<dc:identifier id="bookid">{book_id}</dc:identifier>',
              f"<dc:title>{html.escape(meta.title)}</dc:title>",
              f"<dc:language>{html.escape(lang)}</dc:language>"]
        if meta.author:
            dc.append(f'<dc:creator id="creator">{html.escape(meta.author)}</dc:creator>')
        if meta.publisher:
            dc.append(f"<dc:publisher>{html.escape(meta.publisher)}</dc:publisher>")
        if meta.description:
            dc.append(f"<dc:description>{html.escape(meta.description)}</dc:description>")
        opf = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="' + html.escape(lang) + '">\n'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n' + "\n".join(dc) +
            f'\n<meta property="dcterms:modified">{now}</meta>\n{cover_meta}\n</metadata>\n'
            "<manifest>\n" + "\n".join(manifest) + "\n</manifest>\n"
            '<spine toc="ncx">\n' + "\n".join(spine) + "\n</spine>\n</package>\n"
        )
        put("OEBPS/content.opf", opf)

    return {
        "sections": len(files),
        "toc_entries": len(flat_toc),
        "images": len(r.images),
        "missing_images": r.missing_images,
        "formulas": len(r.math),
        "formula_failures": failed,
        "pages": len(r.page_anchors),
    }


def validate_epub(path: Path) -> list[str]:
    """自检：每个 XHTML 都必须是合法 XML，清单里引用的文件都必须存在。"""
    problems: list[str] = []
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if z.namelist()[0] != "mimetype":
            problems.append("mimetype 不是第一个文件")
        for n in names:
            if n.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                try:
                    etree.fromstring(z.read(n))
                except etree.XMLSyntaxError as e:
                    problems.append(f"{n}: {e}")
        opf = etree.fromstring(z.read("OEBPS/content.opf"))
        for item in opf.iter("{http://www.idpf.org/2007/opf}item"):
            if f"OEBPS/{item.get('href')}" not in names:
                problems.append(f"清单引用了不存在的文件：{item.get('href')}")
        for n in names:
            if n.endswith(".xhtml"):
                doc = etree.fromstring(z.read(n))
                base = n.rsplit("/", 1)[0]
                for el in doc.iter(f"{{{XHTML_NS}}}img"):
                    src = el.get("src", "")
                    parts = (base + "/" + src).split("/")
                    stack: list[str] = []
                    for p in parts:
                        if p == "..":
                            stack.pop()
                        elif p != ".":
                            stack.append(p)
                    if "/".join(stack) not in names:
                        problems.append(f"{n} 引用了不存在的图片：{src}")
    return problems
