"""Render a translated document to HTML, Markdown and PDF.

Two layouts are produced:

- mono: a clean, book-like translation (portrait A4 when printed), with a small marker wherever a
  new source page begins so any passage can be traced back to the original.
- dual: source and translation side by side. Born-digital papers are aligned block by block;
  scanned documents show the original page image on the left (landscape A4 when printed).
"""

from __future__ import annotations

import base64
import html
import mimetypes
import re
import shutil
import subprocess
from pathlib import Path

CSS_COMMON = """
:root{--fg:#1c1f23;--muted:#6b7280;--line:#e2e5ea;--bg:#fff;--soft:#f5f6f8;--accent:#1f3a5f;
--sans:-apple-system,"PingFang SC","Noto Sans SC","Microsoft YaHei","Helvetica Neue",Arial,sans-serif;
--serif:"Songti SC","Source Han Serif SC","Noto Serif CJK SC","SimSun",Georgia,serif}
@media screen and (prefers-color-scheme:dark){:root:not([data-theme=light]){--fg:#e6e8eb;--muted:#9aa3af;--line:#2c3138;--bg:#15171a;--soft:#1d2025;--accent:#8fb4e3}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.8 var(--sans);line-break:strict;-webkit-print-color-adjust:exact;print-color-adjust:exact}
header.doc{border-left:5px solid var(--accent);padding:2px 0 2px 16px;margin-bottom:26px}
header.doc h1{margin:0;font:700 26px/1.35 var(--sans)}
header.doc .orig{margin:4px 0 0;color:var(--muted);font:15px/1.4 Georgia,serif}
header.doc .meta{margin:8px 0 0;color:var(--muted);font:12.5px/1.6 var(--sans)}
.row>div{min-width:0;overflow-wrap:anywhere}
.full{margin:18px 0;text-align:center}
.full img{max-width:100%;height:auto;background:#fff;border-radius:3px}
.full img.fig{max-height:70vh;width:auto;object-fit:contain}
.frontpage{text-align:center;margin:0 0 28px}.frontpage img{max-width:100%;max-height:92vh;height:auto;box-shadow:0 1px 8px rgba(0,0,0,.18)}
@media print{.frontpage{break-after:page;margin:0;height:250mm;display:flex;align-items:center;justify-content:center}
.frontpage img{max-height:250mm;max-width:100%;box-shadow:none}}
.q{font-family:"STFangsong","FangSong","Source Han Serif SC","Noto Serif CJK SC","SimSun",serif}
.q.qo.qt{margin-left:-.5em}.q.qc.qt{margin-right:-.5em}
sup.nr{font:600 .68em/0 var(--sans);margin:0 1px}sup.nr a,.note>a.nn,.toc a{color:var(--accent);text-decoration:none}
.note{font-size:.9em}.note>a.nn{font:600 .92em var(--sans);margin-right:.5em}
.toc{margin:8px 0 34px;font-family:var(--sans)}.toc b{display:block;font-size:20px;margin-bottom:10px}
.toc a{display:block;padding:3px 0;color:var(--fg);line-height:1.5}.toc a.l1{font-weight:600;margin-top:7px}
.toc a.l2{padding-left:2em;font-size:.9em;color:var(--muted)}.toc .n{display:inline-block;min-width:1.9em;color:var(--accent)}
h2.h.l1{font-size:25px;margin:2.2em 0 .9em;padding-bottom:.35em;border-bottom:2px solid var(--accent)}
h2.h.l1 .n{color:var(--accent);margin-right:.5em}
.h{font-family:var(--sans);font-weight:700;line-height:1.4;margin:1.3em 0 .5em}
h2.h{font-size:20px}h3.h{font-size:17.5px}h4.h{font-size:16px}
.title{font:700 22px/1.4 var(--sans);margin:.4em 0}
.caption{font:13.5px/1.6 var(--sans);color:var(--muted);text-align:center}
.footnote{font:13px/1.65 var(--sans);color:var(--muted);border-top:1px solid var(--line);padding-top:5px;margin-top:10px}
.missing{background:rgba(220,80,60,.12);border-left:3px solid #dc503c;padding-left:8px}
.formula{overflow-x:auto;padding:2px 0}
table.t{border-collapse:collapse;margin:0 auto;font:13px/1.45 var(--sans)}
table.t td,table.t th{border:1px solid var(--line);padding:4px 9px;text-align:center}
table.t th{background:var(--soft)}
.tablewrap{overflow-x:auto}
details{margin-top:6px;font-size:12px;color:var(--muted)}
pre{background:var(--soft);padding:12px;border-radius:6px;overflow-x:auto;font-size:13px;text-align:left}
img.im{display:inline-block;width:auto;max-width:100%;background:transparent;border-radius:0;mix-blend-mode:multiply}
img.eq{max-height:none;mix-blend-mode:multiply}
.full img.eq,.full img.fig{max-width:100%}
.full img.tbl{max-width:100%}
details.labels{font:12.5px/1.6 var(--sans);text-align:left;max-width:560px;margin:6px auto 0}
details.labels ul{margin:4px 0 0;padding-left:18px;columns:2;column-gap:24px}
details.labels li span{color:var(--muted)}
@media screen and (prefers-color-scheme:dark){:root:not([data-theme=light]) img.im,:root:not([data-theme=light]) img.eq{filter:invert(1) hue-rotate(180deg);mix-blend-mode:screen}}
@media print{details.labels{display:none}}
.notes{margin:16px 0 4px;padding:9px 12px;background:var(--soft);border-radius:5px;font:12.5px/1.6 var(--sans);color:var(--muted)}
.notes b{font-weight:600;color:var(--fg)}
.notes .thumbs{display:flex;flex-wrap:wrap;gap:8px;margin-top:6px}
.notes .thumbs img{height:54px;width:auto;max-width:220px;background:#fff;border:1px solid var(--line);border-radius:3px}
"""

CSS_MONO = """
main{max-width:760px;margin:0 auto;padding:40px 20px 90px;font-family:var(--serif);font-size:16.5px}
.row{margin:0}
.p{text-indent:2em;text-align:justify;margin:0 0 .75em}
.li{padding-left:2em;text-indent:-1em;margin:0 0 .4em;text-align:justify}
.pagemark{display:flex;align-items:center;gap:10px;margin:26px 0 12px;color:var(--muted);font:11.5px/1 var(--sans);letter-spacing:.04em}
.pagemark::after{content:"";flex:1;border-top:1px solid var(--line)}
@page{size:A4;margin:22mm 22mm 20mm;@bottom-center{content:counter(page);font:9pt sans-serif;color:#8a8f98}}
@media print{main{max-width:none;padding:0;font-size:11.5pt}body{line-height:1.75}
.h,.pagemark{break-after:avoid}h2.h.l1{break-before:page;margin-top:0}.toc{break-after:page}.full img.fig{max-height:130mm}.full,.notes,table.t{break-inside:avoid}.p{orphans:2;widows:2}}
"""

# Long born-digital documents are typeset as a book: trade-book page, title page, chapter openers,
# contents with page numbers, close-set paragraphs.
CSS_BOOK = """
.titlepage{text-align:center;padding:14vh 0 10vh}
.titlepage h1{font:700 34px/1.4 var(--serif);margin:0 0 .5em;letter-spacing:.06em}
.titlepage .orig{font:italic 17px/1.5 Georgia,serif;color:var(--muted);margin:0 0 3.2em}
.titlepage .au{font:18px/1.6 var(--serif);margin:0;letter-spacing:.08em}
.titlepage .meta{font:12px/1.7 var(--sans);color:var(--muted);margin-top:16vh}
main.book .p{margin:0;line-height:1.85}
main.book h2.h.l1{border:0;text-align:center;font:700 27px/1.45 var(--serif);margin:2.6em 0 2em;letter-spacing:.05em}
main.book h2.h.l1 .n{display:block;margin:0 0 .5em;font:400 46px/1 Georgia,serif;color:var(--muted)}
main.book h3.h,main.book h2.h:not(.l1){font:700 17.5px/1.5 var(--sans);margin:1.9em 0 .7em}
main.book .note{font-size:.86em;line-height:1.65;text-indent:0;padding-left:2.6em;position:relative;margin:0 0 .35em}
main.book .note>a.nn{position:absolute;left:0;width:2.1em;text-align:right;margin:0}
main.book .pmw{position:relative;height:0}
main.book .pm{position:absolute;left:-3.4em;top:.45em;width:2.8em;text-align:right;font:11px/1 Georgia,serif;color:#9aa0a8}
@media screen and (max-width:900px){main.book .pm{display:none}}
main.book .chrange{text-align:center;font:12.5px/1 var(--sans);color:var(--muted);letter-spacing:.08em;margin:-1.4em 0 2.6em}
main.book .toc{font-family:var(--serif)}
main.book .toc b{font:700 24px/1.4 var(--serif);text-align:center;margin:0 0 1.4em;letter-spacing:.3em}
main.book .toc a{display:flex;align-items:baseline;gap:.5em;padding:2px 0}
main.book .toc a.l1{margin-top:.75em;font-weight:700}
main.book .toc a.l2{padding-left:2.4em;font-size:.92em;color:var(--fg)}
main.book .toc .t{flex:0 1 auto}
main.book .toc .dots{flex:1;border-bottom:.6px dotted #b5b9c0;transform:translateY(-.3em);min-width:1.5em}
main.book sup.nr{font-weight:400;font-family:Georgia,serif}main.book sup.nr a{color:#555}
main.book .toc a.l1 .t{letter-spacing:.03em}
main.book .toc .pg{flex:none;min-width:1.8em;text-align:right;font:400 .95em Georgia,serif;color:var(--fg)}
@page{size:170mm 240mm;margin:22mm 20mm 21mm 8mm;
 @top-center{content:"__RUNHEAD__";font:8pt "Songti SC","Source Han Serif SC",serif;color:#8a8f98;letter-spacing:.12em}
 @bottom-center{content:counter(page);font:9pt Georgia,serif;color:#555}}
@page:first{margin:0;@top-center{content:none}@bottom-center{content:none}}
@media print{main.book{font-size:10.6pt;padding-left:12mm}
.frontpage.cover{margin-left:-12mm}
.frontpage{height:196mm}.frontpage img{max-height:196mm}
.frontpage.cover{height:240mm;margin:0}.frontpage.cover img{max-height:240mm;max-width:170mm}
.titlepage{break-after:page;padding:42mm 0 0}.titlepage .meta{margin-top:70mm}
main.book h2.h.l1{break-before:page;margin:26mm 0 16mm}
main.book .pmw{break-after:avoid}main.book .pm{left:-12mm;width:9.5mm;font-size:7.5pt}
main.book .chrange{margin:-11mm 0 14mm;font-size:8.5pt;break-after:avoid}
main.book .full img.fig{max-height:90mm}}
"""

CSS_DUAL = """
main{max-width:1200px;margin:0 auto;padding:32px 16px 80px}
.row{display:grid;grid-template-columns:1fr 1fr;gap:28px;margin:0 0 12px}
.src{color:var(--muted);font:14px/1.6 Georgia,"Times New Roman",serif}
.h{margin:.3em 0}
.pagemark{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:12px;margin:30px 0 14px}
.pagemark::before,.pagemark::after{content:"";flex:1;border-top:1px solid var(--line)}
.scanpage{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:28px;align-items:start;margin-bottom:8px}
.scanpage .row{display:block;margin:0}
.scanpage .p{text-indent:2em;text-align:justify;margin:0 0 .7em}
.scanpage img.scan{width:100%;height:auto;border:1px solid var(--line);border-radius:3px;position:sticky;top:12px}
@media screen and (max-width:760px){.row,.scanpage{grid-template-columns:1fr}.scanpage img.scan{position:static}}
@page{size:A4 landscape;margin:12mm;@bottom-center{content:counter(page);font:8pt sans-serif;color:#8a8f98}}
@media print{body{font-size:11.5px;line-height:1.7}.src{font-size:10.5px}main{max-width:none;padding:0}
header.doc{margin-bottom:6px}header.doc h1{font-size:18px}
.row{gap:18px;break-inside:avoid}.full,.notes{break-inside:avoid}.pagemark{break-after:avoid;margin:6px 0}
.scanpage{break-after:page}.scanpage img.scan{position:static;max-height:150mm;width:auto;max-width:100%}
.frontpage{height:180mm}.frontpage img{max-height:180mm}}
"""

MATHJAX = """
<script>
window.MathJax={tex:{inlineMath:[['\\\\(','\\\\)']],displayMath:[['\\\\[','\\\\]']]},
startup:{pageReady:()=>MathJax.startup.defaultPageReady().then(()=>{
document.querySelectorAll('.formula').forEach(el=>{
 if(el.querySelector('mjx-merror')&&el.dataset.img){el.innerHTML='<img src="'+el.dataset.img+'">';}});
document.body.dataset.mathReady='1';})}};
</script>
<script async src="https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/es5/tex-chtml.min.js"></script>
"""


def _esc(s: str) -> str:
    return html.escape(s or "", quote=False)


class _Assets:
    def __init__(self, job_dir: Path, embed: bool):
        self.job_dir, self.embed = job_dir, embed

    def url(self, rel: str) -> str:
        if not rel:
            return ""
        if not self.embed:
            return rel
        p = self.job_dir / rel
        if not p.exists():
            return ""
        mime = mimetypes.guess_type(p.name)[0] or "image/png"
        return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"


_TOKEN = re.compile(r"\{([ms]\d+)\}")
_CONTENTS = re.compile(r"^\s*(table of )?contents\s*$|^\s*目\s*录\s*$", re.I)


_CJK = re.compile(r"[\u3400-\u9fff]")
_QUOTE = re.compile(r"[“”‘’]")
_CJK_PUNCT = "，。；：、！？）》」』…—"
_OPEN_BEFORE = "，。；：、！？（《「『“‘"


def _cjk_quotes(out: str) -> str:
    """Draw curly quotes with full-width CJK glyphs.

    Most Chinese text faces (Songti, Kaiti, PingFang) ship Western-width quote glyphs, which look
    foreign between Han characters. The quote is given a face with full-width quotes, and the blank
    half of that glyph is pulled in where it meets other punctuation.
    """
    if len(_CJK.findall(out)) < 0.15 * len(out):
        return out  # a source-language line, such as a citation: leave its quotes alone

    def sub(m):
        ch, i, j = m.group(0), m.start(), m.end()
        prev, nxt = out[i - 1] if i else "", out[j] if j < len(out) else ""
        if ch == "’" and prev.isascii() and prev.isalnum() and nxt.isascii() and nxt.isalnum():
            return ch  # an apostrophe inside a Latin word
        if ch in "“‘":
            cls = "q qo" + (" qt" if prev in _OPEN_BEFORE else "")
        else:
            cls = "q qc" + (" qt" if nxt in _CJK_PUNCT or nxt in "”’" else "")
        return f'<span class="{cls}">{ch}</span>'

    return _QUOTE.sub(sub, out)


def _inline(text: str, b: dict, assets: "_Assets") -> str:
    """Escape text and put lifted-out math crops and footnote markers back in place."""
    spans = {s["id"]: s for s in b.get("spans") or []}
    out = _cjk_quotes(_esc(text))
    if not spans:
        return out

    def sub(m):
        s = spans.get(m.group(1))
        if s is None:
            return m.group(0)
        if s["kind"] == "sup":
            return f'<sup>{_esc(s["text"])}</sup>'
        if s["kind"] == "sub":
            return f'<sub>{_esc(s["text"])}</sub>'
        u = assets.url(s.get("image", ""))
        if not u:
            return _esc(s["text"])
        alt = html.escape(s["text"], quote=True)
        return (f'<img class="im" src="{u}" alt="{alt}" title="{alt}" '
                f'style="height:{s.get("h", 1)}em;vertical-align:{s.get("va", 0)}em">')

    return _TOKEN.sub(sub, out)


def _table_html(b: dict, translated: bool, assets: "_Assets | None" = None) -> str:
    cells = b.get("cells") or []
    if not cells:
        return ""
    rows: dict[int, list[dict]] = {}
    for c in cells:
        rows.setdefault(c["row"], []).append(c)
    out = ['<table class="t">']
    for r in sorted(rows):
        out.append("<tr>")
        for c in sorted(rows[r], key=lambda c: c["col"]):
            tag = "th" if c.get("header") else "td"
            span = (f' rowspan="{c["rowspan"]}"' if c["rowspan"] > 1 else "") + \
                   (f' colspan="{c["colspan"]}"' if c["colspan"] > 1 else "")
            txt = (c.get("translation") or c["text"]) if translated else c["text"]
            body = _inline(txt, c, assets) if assets is not None else _esc(_TOKEN.sub(
                lambda m: next((s["text"] for s in c.get("spans") or [] if s["id"] == m.group(1)), ""), txt))
            out.append(f"<{tag}{span}>{body}</{tag}>")
        out.append("</tr>")
    out.append("</table>")
    return "".join(out)


def _text_block(b: dict, side_by_side: bool, assets: "_Assets") -> str:
    kind = b["kind"]
    if b.get("hidden"):
        return ""
    tr = b.get("translation") or ""
    src = b.get("text") or ""
    refs = b.get("note_refs") if tr else None
    if refs:  # endnote markers become superscript links to the note
        out, pos = [], 0
        for st, en, g, n in refs:
            out.append(_inline(tr[pos:st].rstrip(" \u00a0"), b, assets))
            out.append(f'<sup class="nr"><a id="r{g}-{n}" href="#n{g}-{n}">{n}</a></sup>')
            pos = en
        out.append(_inline(tr[pos:], b, assets))
        shown = "".join(out)
    else:
        shown = _inline(tr or src, b, assets)
    cls = {"title": "title", "caption": "caption", "footnote": "footnote", "text": "p", "list_item": "li"}.get(kind, "")
    if not tr and not b.get("skip"):
        cls += " missing"
    if kind == "heading":
        tag = f"h{min(4, 1 + max(1, b.get('level') or 1))}"
        if b.get("num"):
            shown = f'<span class="n">{_esc(b["num"])}</span>{shown}'
            cls += " l1" if b.get("chapter") else ""
        elif b.get("chapter"):
            cls += " l1"
        right = f'<{tag} class="h {cls}" id="h-{_esc(str(b.get("id", "")))}">{shown}</{tag}>'
        if b.get("chapter") and b.get("orig_pages"):
            right += f'<div class="chrange">原书第 {_esc(b["orig_pages"])} 页</div>'
    elif b.get("note"):
        nt = b["note"]
        body = re.sub(r"^\s*\d{1,3}[.\s\u3000]*", "", shown, count=1)
        back = f' href="#r{nt["g"]}-{nt["n"]}"' if nt.get("linked") else ""
        right = f'<div class="li note {cls}" id="n{nt["g"]}-{nt["n"]}"><a class="nn"{back}>{nt["n"]}</a>{body}</div>'
    elif kind == "list_item":
        right = f'<div class="{cls}">• {re.sub(r"^[•·∙◦▪–-]\s*", "", shown)}</div>'
    else:
        right = f'<div class="{cls}">{shown}</div>'
    if not side_by_side:
        return f'<div class="row">{right}</div>'
    left = f'<div class="src">{_inline(src, b, assets)}</div>' if tr else "<div></div>"
    return f'<div class="row">{left}{right}</div>'


def _labels_html(b: dict) -> str:
    labs = [l for l in b.get("labels") or [] if l.get("translation") and l["translation"] != l["text"]]
    if not labs:
        return ""
    items = "".join(f'<li><span>{_esc(l["text"])}</span> {_esc(l["translation"])}</li>' for l in labs)
    return f'<details class="labels"><summary>图中文字对照（{len(labs)}）</summary><ul>{items}</ul></details>'


def _w(b: dict) -> str:
    """Inline style that keeps a crop at its original size relative to the body text."""
    return f' style="width:{b["em_w"]}em"' if b.get("em_w") else ""


def _block_html(b: dict, assets: _Assets, side_by_side: bool) -> str:
    kind = b["kind"]
    if kind == "picture":
        u = assets.url(b.get("image", ""))
        return f'<div class="full"><img class="fig" src="{u}" alt=""{_w(b)}>{_labels_html(b)}</div>' if u else ""
    if kind == "formula":
        u = assets.url(b.get("image", ""))
        if b.get("latex"):
            return f'<div class="full formula" data-img="{u}">\\[{_esc(b["latex"])}\\]</div>'
        return f'<div class="full"><img class="eq" src="{u}" alt="{html.escape(b.get("text", ""), quote=True)}"{_w(b)}></div>' if u else ""
    if kind == "table":
        u = assets.url(b.get("image", ""))
        t = "" if b.get("fallback") else _table_html(b, translated=True, assets=assets)
        if not t:  # structure did not pass its self-check: the original is the only safe rendering
            return f'<div class="full"><img class="tbl" src="{u}" alt="表格（原图）"{_w(b)}></div>' if u else ""
        orig = f'<details><summary>原表</summary><img class="tbl" src="{u}" alt=""></details>' if u else ""
        return f'<div class="full"><div class="tablewrap">{t}</div>{orig}</div>'
    if kind == "code":
        return f'<pre>{_esc(b.get("text", ""))}</pre>'
    return _text_block(b, side_by_side, assets)


def _notes_html(notes: list[dict], assets: _Assets) -> str:
    """Compact box for marginal notes and handwriting found on a scanned page."""
    if not notes:
        return ""
    texts, thumbs = [], []
    for b in notes:
        if b["kind"] == "picture" or (b.get("skip") and b.get("image")):
            u = assets.url(b.get("image", ""))
            if u:
                thumbs.append(f'<img src="{u}" alt="手写批注">')
        elif b.get("text") and not b.get("skip"):
            tr = b.get("translation") or ""
            texts.append(f'“{_esc(b["text"])}”' + (f'（{_esc(tr)}）' if tr and tr != b["text"] else ""))
    parts = ["<b>页边批注</b>"]
    if texts:
        parts.append(" 可辨认的文字：" + "；".join(texts) + "。")
    if thumbs:
        parts.append(f" 另有手写标记 {len(thumbs)} 处，未作辨读：")
        parts.append(f'<div class="thumbs">{"".join(thumbs)}</div>')
    return f'<div class="notes">{"".join(parts)}</div>'


def render_html(doc: dict, job_dir: Path, out_path: Path, dual: bool = True, embed: bool = True) -> Path:
    assets = _Assets(job_dir, embed)
    blocks = doc["blocks"]
    scanned = bool(doc.get("scanned"))
    head = next((b for b in blocks if b["kind"] in ("title", "heading") and not b.get("margin")), None)
    strip = lambda t: _TOKEN.sub("", t).strip()
    title = strip(head.get("translation") or head["text"]) if head else doc["source"]
    orig_title = strip(head["text"]) if head and head.get("translation") else ""
    given = (doc.get("meta") or {}).get("title")
    if given:  # the caller named the work: the first heading is then ordinary content
        title, orig_title, head = (doc["meta"].get("title_tr") or given), given, None
    stats = doc.get("stats", {})
    meta = [f'源文件：{_esc(doc["source"])}', f'原文第 {doc["pages"][0]}–{doc["pages"][1]} 页']
    if scanned:
        meta.append("扫描件，经文字识别后翻译")
    meta.append("机器翻译，未经人工校对")
    warn = f'<br><b>有 {stats["failed"]} 段未能译出，已用红色标出并保留原文。</b>' if stats.get("failed") else ""
    cover = "".join(f'<div class="frontpage cover"><img src="{assets.url(r)}" alt="原书封面"></div>'
                    for r in (doc.get("front") or {}).get("cover", []))
    span = doc["pages"][1] - doc["pages"][0] + 1
    is_epub = doc.get("format") == "epub"
    is_book = (span >= 40 or is_epub) and not scanned  # contents and chapter breaks suit books, not papers
    book = is_book and not dual
    if book:
        author = _esc((doc.get("meta") or {}).get("author", ""))
        parts = [f'<section class="titlepage"><h1>{_esc(title)}</h1>'
                 + (f'<p class="orig">{_esc(orig_title)}</p>' if orig_title else "")
                 + (f'<p class="au">{author}</p>' if author else "")
                 + (f'<p class="meta">{warn[4:]}</p>' if warn else "") + '</section>']  # a title page carries no tool notes
    else:
        parts = [f'<header class="doc"><h1>{_esc(title)}</h1>'
                 + (f'<p class="orig">{_esc(orig_title)}</p>' if orig_title else "")
                 + f'<p class="meta">{" ｜ ".join(meta)}{warn}</p></header>']

    toc_items = [b for b in blocks if b["kind"] == "heading" and not b.get("hidden") and not b.get("margin")
                 and b is not head and (b.get("level") or 1) <= 2 and (b.get("translation") or b.get("text"))]
    contents_page = next((b["page"] for b in blocks if b["kind"] == "heading" and _CONTENTS.match(b.get("text") or "")), 0)
    toc_items = [b for b in toc_items if b["page"] >= contents_page]  # blurbs and half-titles before it are not chapters
    head_text = (head.get("text") or "").strip().lower() if head else ""
    keep, seen_last, back = [], "", False
    for b in toc_items:  # no repeats of the book title, no doubled running heads, no sub-entries in the back matter
        t = (b.get("text") or "").strip().lower()
        lvl1 = (b.get("level") or 1) == 1
        if lvl1:
            back = bool(re.match(r"^(end)?notes$|^bibliography$|^references$|^index$", t))
        if t == head_text or t == seen_last or (back and not lvl1):
            continue
        seen_last = t
        keep.append(b)
    toc_items = keep
    has_levels = any((b.get("level") or 1) > 1 for b in toc_items)
    for b in toc_items:
        b["chapter"] = is_book and (has_levels or is_epub) and (b.get("level") or 1) == 1
    toc = ""
    if not dual and is_book and len(toc_items) >= 8:
        rows = "".join(
            f'<a class="l{1 if (b.get("level") or 1) == 1 or not has_levels else 2}" href="#h-{_esc(str(b.get("id", "")))}">'
            + (f'<span class="n">{_esc(b["num"])}</span>' if b.get("num") else "")
            + f'<span class="t">{_esc(strip(b.get("translation") or b["text"]))}</span>'
            + '<span class="dots"></span><span class="pg" data-toc="1"></span></a>' for b in toc_items
            if not _CONTENTS.match(b.get("text") or ""))
        orig = "".join(f'<div class="frontpage"><img src="{assets.url(r)}" alt="原书目录"></div>'
                       for r in (doc.get("front") or {}).get("contents", []))
        toc = f'<nav class="toc"><b>目录</b>{rows}</nav>'
        parts.insert(0, cover + orig)  # original cover and contents first, then our title block
        parts.append(toc)
        cover = ""
        drop, on = set(), False  # the source contents page is replaced by the generated one
        for b in blocks:
            if b["kind"] == "heading":
                on = bool(_CONTENTS.match(b.get("text") or ""))
            if on:
                drop.add(id(b))
        blocks = [b for b in blocks if id(b) not in drop]

    if cover:
        parts.insert(0, cover)

    labels = doc.get("page_labels") or {}
    by_page: dict[int, list[dict]] = {}
    for b in blocks:
        by_page.setdefault(b["page"], []).append(b)
    total = doc.get("total_pages") or doc["pages"][1]
    for page in sorted(by_page):
        items = by_page[page]
        main_b = [b for b in items if not b.get("margin")]
        notes = [b for b in items if b.get("margin")]
        if not dual:  # the first heading is already shown in the document header
            main_b = [b for b in main_b if b is not head]
        if dual or scanned:
            lab = labels.get(str(page))
            parts.append(f'<div class="pagemark">' + (f'原书第 {page} 部分 / 共 {total} 部分' if doc.get("format") == "epub"
                                                      else f'原文第 {page} 页 / 共 {total} 页')
                         + (f'（原书页码 {_esc(lab)}）' if lab else "") + '</div>')
        else:  # a reading copy: no page rule, only the source page number in the margin for citing
            lab = labels.get(str(page))
            parts.append(f'<div class="pmw" id="p{page}"><span class="pm" title="原书页码">{_esc(lab)}</span></div>'
                         if lab and book else f'<a id="p{page}"></a>')
        if scanned:
            body = "".join(_block_html(b, assets, False) for b in main_b) + _notes_html(notes, assets)
            if dual:
                u = assets.url(doc.get("page_images", {}).get(str(page), ""))
                img = f'<img class="scan" src="{u}" alt="原文第 {page} 页">' if u else "<div></div>"
                parts.append(f'<section class="scanpage">{img}<div>{body}</div></section>')
            else:
                parts.append(body)
        else:
            parts.extend(_block_html(b, assets, dual) for b in main_b)

    css = CSS_COMMON + (CSS_DUAL if dual else CSS_MONO)
    if book:
        css += CSS_BOOK.replace("__RUNHEAD__", title.replace("\\", "").replace('"', ""))
    page_html = (f'<!doctype html><html lang="zh"><head><meta charset="utf-8">'
                 f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                 f'<title>{_esc(title)}</title><style>{css}</style>{MATHJAX}</head>'
                 f'<body><main class="{"dual" if dual else ("mono book" if book else "mono")}">{"".join(parts)}</main></body></html>')
    out_path.write_text(page_html, "utf-8")
    return out_path


def render_markdown(doc: dict, out_path: Path, dual: bool = False) -> Path:
    lines: list[str] = []
    page = None
    for b in doc["blocks"]:
        if b.get("margin") and b["kind"] == "picture":
            continue
        if b["page"] != page:
            page = b["page"]
            lines.append(f"\n<!-- 原文第 {page} 页 -->\n")
        k, tr, src = b["kind"], b.get("translation") or "", b.get("text") or ""
        sp = {s["id"]: s for s in b.get("spans") or []}
        md = lambda t: _TOKEN.sub(lambda m: (f"${sp[m.group(1)]['text']}$" if sp[m.group(1)]["kind"] == "math"
                                             else f"^{sp[m.group(1)]['text']}^") if m.group(1) in sp else m.group(0), t)
        tr, src = md(tr), md(src)
        txt = tr or src
        if k == "title":
            lines.append(f"# {txt}\n")
        elif k == "heading":
            lines.append(f"{'#' * min(6, 1 + max(1, b.get('level') or 1))} {txt}\n")
        elif k == "list_item":
            lines.append(f"- {txt}")
        elif k == "caption":
            lines.append(f"*{txt}*\n")
        elif k == "footnote":
            lines.append(f"> {txt}\n")
        elif k == "formula":
            lines.append(f"$$\n{b['latex']}\n$$\n" if b.get("latex") else f"![formula]({b.get('image', '')})\n")
        elif k == "picture":
            lines.append(f"![]({b.get('image', '')})\n")
        elif k == "code":
            lines.append(f"```\n{src}\n```\n")
        elif k == "table":
            lines.append((f"![table]({b.get('image', '')})" if b.get("fallback") else _table_html(b, translated=True)) + "\n")
        else:
            if dual and tr:
                lines.append(f"{src}\n")
            lines.append(f"{txt}\n")
    out_path.write_text("\n".join(lines), "utf-8")
    return out_path


def toc_targets(pdf_path: Path, count: int) -> list[int] | None:
    """1-based target pages of the first `count` internal links, i.e. of the contents entries."""
    try:
        import ctypes

        import pypdfium2 as pdfium
        import pypdfium2.raw as c
        pdf = pdfium.PdfDocument(str(pdf_path))
        out: list[int] = []
        for i in range(min(len(pdf), 40)):
            page = pdf[i]
            pos, link, found = ctypes.c_int(0), c.FPDF_LINK(), []
            while c.FPDFLink_Enumerate(page.raw, ctypes.byref(pos), ctypes.byref(link)):
                dest = c.FPDFLink_GetDest(pdf.raw, link)
                if not dest:
                    act = c.FPDFLink_GetAction(link)
                    dest = c.FPDFAction_GetDest(pdf.raw, act) if act else None
                if not dest:
                    continue
                rect = c.FS_RECTF()
                c.FPDFLink_GetAnnotRect(link, ctypes.byref(rect))
                found.append((-rect.top, c.FPDFDest_GetDestPageIndex(pdf.raw, dest) + 1))
            out.extend(t for _, t in sorted(found))
            if len(out) >= count:
                return out[:count]
    except Exception:
        return None
    return None


def fill_toc_pages(html_path: Path, pdf_path: Path) -> bool:
    """Second pass: write page numbers into the contents once the first PDF shows where things landed."""
    text = html_path.read_text("utf-8")
    marker = '<span class="pg" data-toc="1"></span>'
    n = text.count(marker)
    targets = toc_targets(pdf_path, n) if n else None
    if not targets or any(b < a for a, b in zip(targets, targets[1:])):
        return False
    it = iter(targets)
    html_path.write_text(text.replace(marker, lambda: "") if False else
                         re.sub(re.escape(marker), lambda m: f'<span class="pg">{next(it)}</span>', text), "utf-8")
    return True


CSS_EPUB = """
body{line-height:1.8;margin:0 4%;text-align:justify}
h1,h2,h3,h4{line-height:1.4;text-align:left;font-weight:700}
h2.l1{text-align:center;font-size:1.5em;margin:2.2em 0 1.2em}
h2.l1 .n{display:block;font-size:1.5em;font-weight:400;color:#777;margin-bottom:.4em}
.chrange{text-align:center;font-size:.75em;color:#777;margin:-.6em 0 2em}
.p{text-indent:2em;margin:0}
.li{margin:0 0 .4em;padding-left:1.2em;text-indent:-1.2em}
.note{font-size:.85em;line-height:1.6;text-indent:0;padding-left:0;margin:0 0 .5em}
.note a.nn{font-weight:700;margin-right:.5em;text-decoration:none}
sup.nr{font-size:.7em;line-height:0}sup.nr a{text-decoration:none}
.pgno{text-align:right;font-size:.7em;color:#999;margin:.3em 0;text-indent:0}
.full{text-align:center;margin:1em 0}.full img,.frontpage img{max-width:100%;height:auto}
.frontpage{text-align:center;margin:0}
.titlepage{text-align:center;margin-top:20%}.titlepage h1{text-align:center;font-size:1.9em}
.titlepage .orig{font-style:italic;color:#777}.titlepage .au{margin-top:2.5em}
.caption{text-align:center;font-size:.85em;color:#666}
table.t{border-collapse:collapse;margin:0 auto;font-size:.85em}table.t td,table.t th{border:1px solid #ccc;padding:3px 7px}
pre{white-space:pre-wrap;font-size:.85em;text-align:left}
.missing{border-left:3px solid #dc503c;padding-left:8px}
"""

_XHTML = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
          '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
          'xml:lang="{lang}" lang="{lang}"><head><meta charset="utf-8"/><title>{title}</title>'
          '<link rel="stylesheet" type="text/css" href="style.css"/></head><body{attrs}>{body}</body></html>')


def _to_xhtml(fragment: str) -> str:
    """The HTML this module writes is loose HTML5; an EPUB needs well-formed XML."""
    fragment = re.sub(r'<span class="q[^"]*">(.)</span>', r"\1", fragment)  # e-readers bring their own CJK quotes
    fragment = re.sub(r"<(img|br|hr)\b([^>]*?)\s*/?>", r"<\1\2/>", fragment)
    return fragment


def render_epub(doc: dict, job_dir: Path, out_path: Path) -> Path:
    """Reflowable EPUB 3: one file per chapter, linked endnotes, a navigation document, and the
    source's printed page numbers as a page list so passages can be cited against the original."""
    import uuid
    import zipfile
    from datetime import datetime, timezone

    assets = _Assets(job_dir, embed=False)
    blocks = [b for b in doc["blocks"] if not b.get("margin")]
    strip = lambda t: _TOKEN.sub("", t or "").strip()
    head = next((b for b in blocks if b["kind"] in ("title", "heading")), None)
    title = strip(head.get("translation") or head["text"]) if head else Path(doc["source"]).stem
    orig_title = strip(head["text"]) if head and head.get("translation") else ""
    given = (doc.get("meta") or {}).get("title")
    if given:
        title, orig_title, head = (doc["meta"].get("title_tr") or given), given, None
    author = (doc.get("meta") or {}).get("author", "")
    lang = "zh-CN"
    labels = doc.get("page_labels") or {}
    front = doc.get("front") or {}

    drop, on = set(), False  # the source contents page is replaced by the navigation document
    for b in blocks:
        if b["kind"] == "heading":
            on = bool(_CONTENTS.match(b.get("text") or ""))
        if on:
            drop.add(id(b))
    head_text = (head.get("text") or "").strip().lower() if head else ""
    blocks = [b for b in blocks if id(b) not in drop and b is not head and not b.get("hidden")
              and not (b["kind"] == "heading" and (b.get("text") or "").strip().lower() == head_text)]
    levelled = any((b.get("level") or 1) > 1 for b in blocks if b["kind"] == "heading") or doc.get("format") == "epub"
    is_chapter = lambda b: b["kind"] == "heading" and (b.get("level") or 1) == 1 and levelled
    for b in blocks:
        if b["kind"] == "heading":
            b["chapter"] = is_chapter(b)

    sections: list[list[dict]] = [[]]
    for b in blocks:
        if is_chapter(b) and sections[-1]:
            sections.append([])
        sections[-1].append(b)
    sections = [sec for sec in sections if sec]

    files: list[tuple[str, str, str]] = []  # name, title, body
    toc: list[tuple[int, str, str]] = []  # level, text, href
    pages: list[tuple[str, str]] = []  # label, href
    if front.get("cover"):
        files.append(("cover.xhtml", "封面", f'<div class="frontpage"><img src="{front["cover"][0]}" alt="封面"/></div>'))
    tp = (f'<div class="titlepage"><h1>{_esc(title)}</h1>'
          + (f'<p class="orig">{_esc(orig_title)}</p>' if orig_title else "")
          + (f'<p class="au">{_esc(author)}</p>' if author else "") + "</div>")
    tp += "".join(f'<div class="frontpage"><img src="{r}" alt="原书目录"/></div>' for r in front.get("contents", []))
    files.append(("title.xhtml", title, tp))

    back = False
    for si, sec in enumerate(sections):
        name = f"s{si + 1:03d}.xhtml"
        parts, page = [], None
        for b in sec:
            if b["page"] != page:
                page = b["page"]
                lab = labels.get(str(page))
                if lab:
                    pid = f"pg{page}"
                    parts.append(f'<p class="pgno"><span epub:type="pagebreak" role="doc-pagebreak" id="{pid}" '
                                 f'aria-label="{_esc(lab)}"></span>〔原书第 {_esc(lab)} 页〕</p>')
                    pages.append((lab, f"{name}#{pid}"))
            html_b = _block_html(b, assets, False)
            if b["kind"] == "heading" and (b.get("translation") or b.get("text")):
                lvl1 = is_chapter(b) or not levelled
                if lvl1:
                    back = bool(re.match(r"^(end)?notes$|^bibliography$|^references$|^index$", (b.get("text") or "").strip().lower()))
                if lvl1 or ((b.get("level") or 1) == 2 and not back):
                    label = (f'{b["num"]}　' if b.get("num") else "") + strip(b.get("translation") or b["text"])
                    toc.append((1 if lvl1 else 2, label, f'{name}#h-{b.get("id", "")}'))
            parts.append(html_b)
        first = next((b for b in sec if b["kind"] == "heading"), None)
        files.append((name, strip((first or {}).get("translation") or (first or {}).get("text") or title), "".join(parts)))

    # links written as "#id" must name the file the id lives in
    where: dict[str, str] = {}
    for name, _, body in files:
        for m in re.finditer(r'\bid="([^"]+)"', body):
            where.setdefault(m.group(1), name)
    fix = lambda body, name: re.sub(
        r'href="#([^"]+)"', lambda m: f'href="{"" if where.get(m.group(1), name) == name else where[m.group(1)]}#{m.group(1)}"', body)

    used: set[str] = set()
    out_files: dict[str, str] = {}
    for name, ttl, body in files:
        body = fix(_to_xhtml(body), name)
        used.update(re.findall(r'src="(assets/[^"]+)"', body))
        out_files[name] = _XHTML.format(lang=lang, title=_esc(ttl), attrs="", body=body)

    def nav_list(items: list[tuple[int, str, str]]) -> str:
        out, open_sub = ["<ol>"], False
        for i, (lvl, text, href) in enumerate(items):
            if lvl == 1:
                if open_sub:
                    out.append("</ol>")
                    open_sub = False
                if i:
                    out.append("</li>")
                out.append(f'<li><a href="{href}">{_esc(text)}</a>')
            else:
                if not open_sub:
                    if not i:
                        out.append("<li><span>正文</span>")
                    out.append("<ol>")
                    open_sub = True
                out.append(f'<li><a href="{href}">{_esc(text)}</a></li>')
        if open_sub:
            out.append("</ol>")
        if items:
            out.append("</li>")
        out.append("</ol>")
        return "".join(out)

    if not toc:
        toc = [(1, title, files[-1][0])]
    nav = (f'<nav epub:type="toc" id="toc"><h1>目录</h1>{nav_list(toc)}</nav>'
           + (f'<nav epub:type="page-list" id="pages" hidden="hidden"><h2>原书页码</h2><ol>'
              + "".join(f'<li><a href="{h}">{_esc(l)}</a></li>' for l, h in pages) + "</ol></nav>" if pages else ""))
    out_files["nav.xhtml"] = _XHTML.format(lang=lang, title="目录", attrs="", body=nav)

    mime = lambda n: {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
                      "svg": "image/svg+xml", "webp": "image/webp"}.get(n.rsplit(".", 1)[-1].lower(), "application/octet-stream")
    images = sorted(r for r in used if (job_dir / r).exists())
    cover_img = front.get("cover", [None])[0]
    book_id = uuid.uuid5(uuid.NAMESPACE_URL, f"papertrans:{doc['source']}:{title}")
    order = [n for n, _, _ in files]
    order.insert(2 if front.get("cover") else 1, "nav.xhtml")
    manifest = ['<item id="css" href="style.css" media-type="text/css"/>']
    for n in order:
        prop = ' properties="nav"' if n == "nav.xhtml" else ""
        manifest.append(f'<item id="{n.split(".")[0]}" href="{n}" media-type="application/xhtml+xml"{prop}/>')
    for i, r in enumerate(images):
        prop = ' properties="cover-image"' if r == cover_img else ""
        manifest.append(f'<item id="img{i}" href="{r}" media-type="{mime(r)}"{prop}/>')
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="zh-CN">'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           f'<dc:identifier id="bookid">urn:uuid:{book_id}</dc:identifier><dc:title>{_esc(title)}</dc:title>'
           f'<dc:language>{lang}</dc:language>' + (f'<dc:creator>{_esc(author)}</dc:creator>' if author else "")
           + f'<meta property="dcterms:modified">{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}</meta>'
           + ('<meta name="cover" content="img%d"/>' % images.index(cover_img) if cover_img in images else "")
           + "</metadata><manifest>" + "".join(manifest) + "</manifest><spine>"
           + "".join(f'<itemref idref="{n.split(".")[0]}"/>' for n in order) + "</spine></package>")
    container = ('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                 "</rootfiles></container>")
    with zipfile.ZipFile(out_path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/style.css", CSS_EPUB, compress_type=zipfile.ZIP_DEFLATED)
        for n, text in out_files.items():
            z.writestr(f"OEBPS/{n}", text, compress_type=zipfile.ZIP_DEFLATED)
        for r in images:
            z.write(job_dir / r, f"OEBPS/{r}", compress_type=zipfile.ZIP_STORED)
    return out_path


def find_chrome() -> str | None:
    for c in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              "/Applications/Chromium.app/Contents/MacOS/Chromium",
              "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"):
        if Path(c).exists():
            return c
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


def html_to_pdf(html_path: Path, pdf_path: Path, timeout: int = 300) -> Path | None:
    """Print the HTML to PDF with a headless Chromium-family browser, if one is installed."""
    chrome = find_chrome()
    if not chrome:
        return None
    cmd = [chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
           "--virtual-time-budget=20000", f"--print-to-pdf={pdf_path}", html_path.resolve().as_uri()]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)
    except Exception:
        return None
    return pdf_path if pdf_path.exists() else None
