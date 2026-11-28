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
.h,.pagemark{break-after:avoid}.full,.notes,table.t{break-inside:avoid}.p{orphans:2;widows:2}}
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
.scanpage{break-after:page}.scanpage img.scan{position:static;max-height:150mm;width:auto;max-width:100%}}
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


def _inline(text: str, b: dict, assets: "_Assets") -> str:
    """Escape text and put lifted-out math crops and footnote markers back in place."""
    spans = {s["id"]: s for s in b.get("spans") or []}
    out = _esc(text)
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
    tr = b.get("translation") or ""
    src = b.get("text") or ""
    shown = _inline(tr or src, b, assets)
    cls = {"title": "title", "caption": "caption", "footnote": "footnote", "text": "p", "list_item": "li"}.get(kind, "")
    if not tr and not b.get("skip"):
        cls += " missing"
    if kind == "heading":
        tag = f"h{min(4, 1 + max(1, b.get('level') or 1))}"
        right = f'<{tag} class="h {cls}">{shown}</{tag}>'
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
    stats = doc.get("stats", {})
    meta = [f'源文件：{_esc(doc["source"])}', f'原文第 {doc["pages"][0]}–{doc["pages"][1]} 页']
    if scanned:
        meta.append("扫描件，经文字识别后翻译")
    meta.append("机器翻译，未经人工校对")
    warn = f'<br><b>有 {stats["failed"]} 段未能译出，已用红色标出并保留原文。</b>' if stats.get("failed") else ""
    parts = [f'<header class="doc"><h1>{_esc(title)}</h1>'
             + (f'<p class="orig">{_esc(orig_title)}</p>' if orig_title else "")
             + f'<p class="meta">{" ｜ ".join(meta)}{warn}</p></header>']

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
        parts.append(f'<div class="pagemark">原文第 {page} 页 / 共 {total} 页</div>')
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
    page_html = (f'<!doctype html><html lang="zh"><head><meta charset="utf-8">'
                 f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                 f'<title>{_esc(title)}</title><style>{css}</style>{MATHJAX}</head>'
                 f'<body><main class="{"dual" if dual else "mono"}">{"".join(parts)}</main></body></html>')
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
