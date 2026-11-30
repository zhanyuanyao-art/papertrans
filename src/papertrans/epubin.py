"""Read an EPUB into the same block structure the PDF parser produces.

An e-book already says what is a heading, a paragraph, a list item or an image, so nothing has to
be recognised: the spine is walked in reading order and every block-level element becomes a block.
There are no pages; a block's `page` is the number of the spine file it came from.
"""

from __future__ import annotations

import posixpath
import re
import warnings
import zipfile
from pathlib import Path
from urllib.parse import unquote

_HEAD = re.compile(r"^h([1-6])$")
_LEAF = {"p": "text", "li": "list_item", "dt": "text", "dd": "text", "figcaption": "caption",
         "blockquote": "text", "pre": "code", "td": "text", "th": "text"}
_BLOCKY = {"p", "div", "section", "article", "ul", "ol", "li", "blockquote", "table", "tr", "td", "th", "figure",
           "figcaption", "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "pre", "header", "footer", "aside",
           "main", "nav", "body"}
_CHAPTER_NUM = re.compile(r"^(\d{1,2})[.\s]+(\S.*)$")


def _text(el) -> str:
    return " ".join(el.get_text(" ", strip=True).split())


def parse_epub(path: Path, job_dir: Path) -> dict:
    from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

    warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
    job_dir.mkdir(parents=True, exist_ok=True)
    assets = job_dir / "assets"
    assets.mkdir(exist_ok=True)
    z = zipfile.ZipFile(path)
    names = set(z.namelist())
    container = BeautifulSoup(z.read("META-INF/container.xml"), "xml")
    opf_path = container.find("rootfile")["full-path"]
    opf = BeautifulSoup(z.read(opf_path), "xml")
    base = posixpath.dirname(opf_path)
    resolve = lambda href, frm=base: posixpath.normpath(posixpath.join(frm, unquote(href.split("#")[0])))
    manifest = {it["id"]: it for it in opf.find_all("item") if it.get("id") and it.get("href")}

    def meta(tag: str) -> str:
        el = opf.find(tag)
        return " ".join(el.get_text().split()) if el else ""

    title = re.sub(r"\s*\((?:97[89])?\d{9,13}[\dXx]?\)\s*$", "", meta("title")).replace(" : ", ": ").strip()
    author = meta("creator")

    saved: dict[str, str] = {}

    def save_image(src: str, key: str) -> str:
        if src in saved:
            return saved[src]
        if src not in names:
            return ""
        ext = posixpath.splitext(src)[1].lower() or ".png"
        rel = f"assets/{key}{ext}"
        (job_dir / rel).write_bytes(z.read(src))
        saved[src] = rel
        return rel

    cover = ""
    cov = next((m.get("content") for m in opf.find_all("meta") if m.get("name") == "cover"), None)
    cov_item = manifest.get(cov) if cov else next((it for it in manifest.values() if "cover-image" in (it.get("properties") or "")), None)
    if cov_item is not None and (cov_item.get("media-type") or "").startswith("image"):
        cover = save_image(resolve(cov_item["href"]), "front-cover")

    blocks: list[dict] = []
    file_no = 0
    for ref in opf.find_all("itemref"):
        item = manifest.get(ref.get("idref"))
        if item is None or "nav" in (item.get("properties") or ""):
            continue
        src = resolve(item["href"])
        if src not in names:
            continue
        soup = BeautifulSoup(z.read(src), "lxml")
        body = soup.body
        if body is None or body.find("nav", attrs={"epub:type": "toc"}):
            continue
        found: list[dict] = []
        counter = [0]

        def add(kind: str, **kw) -> None:
            counter[0] += 1
            found.append({"id": f"e{file_no + 1:03d}-{counter[0]:04d}", "kind": kind, "page": file_no + 1, **kw})

        def walk(el) -> None:
            for child in el.children:
                name = getattr(child, "name", None)
                if name is None:
                    continue
                m = _HEAD.match(name)
                if m:
                    t = _text(child)
                    if t:
                        add("heading", text=t, level=int(m.group(1)))
                    continue
                if name in ("img", "image"):
                    href = child.get("src") or child.get("xlink:href") or child.get("href")
                    rel = save_image(resolve(href, posixpath.dirname(src)), f"e{file_no + 1:03d}-img{counter[0] + 1}") if href else ""
                    if rel and rel != cover:
                        add("picture", image=rel)
                    continue
                if name in ("script", "style", "head"):
                    continue
                has_block_child = any(getattr(c, "name", None) in _BLOCKY for c in child.descendants)
                if name in _LEAF and not has_block_child or (name in ("div", "section", "span", "a") and not has_block_child):
                    for img in child.find_all(["img", "image"]):
                        href = img.get("src") or img.get("xlink:href") or img.get("href")
                        rel = save_image(resolve(href, posixpath.dirname(src)), f"e{file_no + 1:03d}-img{counter[0] + 1}") if href else ""
                        if rel and rel != cover:
                            add("picture", image=rel)
                    t = _text(child)
                    if t:
                        add(_LEAF.get(name, "text"), text=t)
                    continue
                walk(child)

        walk(body)
        if not found:
            continue
        file_no += 1
        blocks.extend(found)

    levels = sorted({b["level"] for b in blocks if b["kind"] == "heading"})
    rank = {lv: i + 1 for i, lv in enumerate(levels)}  # the shallowest heading used in the book is the chapter level
    for b in blocks:
        if b["kind"] == "heading":
            b["level"] = min(rank[b["level"]], 3)
            m = _CHAPTER_NUM.match(b["text"])
            if m and b["level"] == 1:
                b["num"], b["text"] = m.group(1), m.group(2)
    doc = {"source": path.name, "format": "epub", "pages": [1, max(file_no, 1)], "total_pages": max(file_no, 1),
           "scanned": False, "parser": "epub", "page_images": {}, "page_sizes": {}, "blocks": blocks,
           "meta": {k: v for k, v in (("title", title), ("author", author)) if v}}
    if cover:
        doc["front"] = {"cover": [cover]}
    return doc
