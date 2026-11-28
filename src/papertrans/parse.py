"""PDF -> ordered list of typed blocks.

Docling (MIT) provides layout, reading order, table structure and OCR. On top of it this module
applies one rule: whatever the PDF already holds exactly is preserved, not re-recognised. For
born-digital files the text of every block is rebuilt from the PDF's own characters, so inline
math and footnote markers are lifted out as placeholders with a crop of the original glyphs
(see pdftext.py); display formulas, tables and figures are cropped at high resolution; and
recognised structure (tables) is checked against the page before it is trusted.

Parsing runs in page chunks and each chunk is written to disk, so a long book can be interrupted
and resumed without re-parsing finished pages.
"""

from __future__ import annotations

import json
import platform
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from . import pdftext

TRANSLATABLE = {"title", "heading", "text", "list_item", "caption", "footnote"}
PARSE_VERSION = 11  # bump to invalidate parsed/*.json written by older code


@dataclass
class Block:
    id: str
    kind: str  # title heading text list_item caption footnote formula table picture code
    page: int
    text: str = ""
    level: int = 0
    bbox: list[float] | None = None  # l, t, r, b in page points, top-left origin
    latex: str = ""
    image: str = ""  # path relative to the job dir
    cells: list[dict] = field(default_factory=list)  # table cells: row, col, rowspan, colspan, header, text
    spans: list[dict] = field(default_factory=list)  # inline math / markers lifted out as {m1}, {s1}
    labels: list[dict] = field(default_factory=list)  # text found inside a figure: {text, translation}
    translation: str = ""
    skip: bool = False  # never sent to the translator (references, pure numbers, ...)
    margin: bool = False  # marginal note on a scanned page (handwriting, annotations)
    fallback: bool = False  # structure failed its self-check: show the original crop instead
    em_w: float = 0.0  # width of the original in units of the body font size (keeps crops in proportion)
    indent: bool | None = None  # first line indented (a paragraph starts here) / flush (it may continue one)
    num: str = ""  # chapter number, kept apart from the title
    hidden: bool = False  # kept for the record but not rendered (a bare chapter number, ...)

    def to_dict(self) -> dict:
        return asdict(self)


def page_count(pdf_path: Path) -> int:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        return len(pdf)
    finally:
        pdf.close()


def is_scanned(pdf_path: Path, sample: int = 8) -> bool:
    """A PDF is treated as scanned when its pages carry (almost) no embedded text."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        n = len(pdf)
        step = max(1, n // sample)
        idx = list(range(0, n, step))[:sample]
        chars = 0
        for i in idx:
            tp = pdf[i].get_textpage()
            chars += tp.count_chars()
            tp.close()
        return chars / max(1, len(idx)) < 50
    finally:
        pdf.close()


def _ocr_options(src_lang: str):
    from docling.datamodel import pipeline_options as po

    if platform.system() == "Darwin":
        try:
            import ocrmac  # noqa: F401

            langs = {"en": ["en-US"], "zh": ["zh-Hans", "en-US"], "ja": ["ja-JP", "en-US"],
                     "de": ["de-DE", "en-US"], "fr": ["fr-FR", "en-US"]}.get(src_lang)
            kw = {"force_full_page_ocr": True}
            if langs:
                kw["lang"] = langs
            return po.OcrMacOptions(**kw)
        except Exception:
            pass
    try:
        return po.OcrAutoOptions(force_full_page_ocr=True)
    except Exception:
        return po.EasyOcrOptions(force_full_page_ocr=True)


VLM_PRESET = "mineru2_pro"  # MinerU2.5-Pro (Apache-2.0 weights), run locally through Docling's VLM pipeline


def vlm_available() -> bool:
    """The vision parser needs the optional `vlm` extra and, for now, Apple Silicon (MLX)."""
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    try:
        import mlx_vlm  # noqa: F401
        from docling.pipeline.vlm_pipeline import VlmPipeline  # noqa: F401
        return True
    except Exception:
        return False


def _build_converter(scanned: bool, latex_formulas: bool, src_lang: str, vlm: bool = False):
    from docling.datamodel.base_models import InputFormat
    from docling.document_converter import DocumentConverter, PdfFormatOption

    if vlm:
        # A document VLM reads the whole page image and emits text, tables and formulas in one pass.
        # Measured on our scans it recovers small matrices and tables the layout pipeline loses.
        from docling.datamodel.pipeline_options import VlmConvertOptions, VlmPipelineOptions
        from docling.datamodel.vlm_engine_options import MlxVlmEngineOptions
        from docling.pipeline.vlm_pipeline import VlmPipeline

        vo = VlmConvertOptions.from_preset(VLM_PRESET, engine_options=MlxVlmEngineOptions())
        po = VlmPipelineOptions(vlm_options=vo)
        po.generate_page_images = True
        po.images_scale = 2.0
        return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(
            pipeline_cls=VlmPipeline, pipeline_options=po)})

    from docling.datamodel.pipeline_options import PdfPipelineOptions

    o = PdfPipelineOptions()
    o.do_ocr = scanned
    if scanned:
        o.ocr_options = _ocr_options(src_lang)
    o.do_table_structure = True
    o.do_formula_enrichment = latex_formulas
    o.generate_page_images = True
    o.generate_parsed_pages = scanned  # keeps the raw OCR lines, used to recover content layout analysis dropped
    o.generate_picture_images = True
    o.images_scale = 2.0
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=o)})


_NUMERIC = re.compile(r"^[\s\d.,:;%±+\-–—×x/()\[\]<>=~≈$€£°]*$")
_REF_HEAD = re.compile(r"^\s*(\d+[.\s]*)?(references|bibliography|works cited|index|参考文献|索引)\s*$", re.I)


def needs_translation(text: str) -> bool:
    t = pdftext.PLACEHOLDER.sub("", text).strip()
    if len(t) < 2 or _NUMERIC.match(t):
        return False
    return bool(re.search(r"[^\W\d_]{2,}", t))


def _label(item) -> str:
    lab = getattr(item, "label", "")
    return str(getattr(lab, "value", lab))


def _bbox_topleft(prov, page) -> list[float] | None:
    try:
        b = prov.bbox.to_top_left_origin(page.size.height)
        return [round(b.l, 1), round(b.t, 1), round(b.r, 1), round(b.b, 1)]
    except Exception:
        return None


class _Pages:
    """Page images for cropping: rendered from the PDF at high resolution when it is born-digital
    (vector glyphs stay sharp), otherwise the page image Docling already produced."""

    def __init__(self, doc, pdf, scale: float = 4.0):
        self.doc, self.pdf, self.scale = doc, pdf, scale
        self._img: dict[int, tuple] = {}
        self._chars: dict[int, list] = {}

    def image(self, no: int):
        if no not in self._img:
            page = self.doc.pages.get(no)
            if self.pdf is not None:
                img = self.pdf[no - 1].render(scale=self.scale).to_pil().convert("RGB")
                self._img[no] = (img, self.scale)
            else:
                img = getattr(getattr(page, "image", None), "pil_image", None)
                self._img[no] = (img, (img.width / page.size.width) if img is not None else 1.0)
            for k in [k for k in self._img if k < no - 1]:
                del self._img[k]  # keep memory flat on long documents
        return self._img[no]

    def chars(self, no: int) -> list:
        if self.pdf is None:
            return []
        if no not in self._chars:
            self._chars[no] = pdftext.page_chars(self.pdf[no - 1])
            for k in [k for k in self._chars if k < no - 1]:
                del self._chars[k]
        return self._chars[no]

    def crop(self, no: int, bbox: list[float] | None, pad: float = 3.0):
        if not bbox:
            return None
        img, s = self.image(no)
        if img is None:
            return None
        l, t, r, b = bbox
        box = (max(0, int((l - pad) * s)), max(0, int((t - pad) * s)),
               min(img.width, int((r + pad) * s)), min(img.height, int((b + pad) * s)))
        if box[2] - box[0] < 3 or box[3] - box[1] < 3:
            return None
        return img.crop(box)


def clean_latex(s: str) -> str:
    """Docling's formula model emits space-separated tokens; tidy the common cases."""
    s = s.strip()
    s = re.sub(r"(?<![\\A-Za-z])((?:[A-Za-z] ){3,}[A-Za-z])(?![A-Za-z])",
               lambda m: r"\mathrm{" + m.group(1).replace(" ", "") + "}", s)
    s = re.sub(r"\s+", " ", s)
    if "&" in s and r"\begin{" not in s:
        s = r"\begin{aligned}" + s + r"\end{aligned}"
    return s


def _table_cells(item, page=None) -> list[dict]:
    cells = []
    for c in getattr(item.data, "table_cells", []) or []:
        box = None
        try:
            bb = c.bbox.to_top_left_origin(page.size.height)
            box = [bb.l, bb.t, bb.r, bb.b]
        except Exception:
            pass
        cells.append({"bbox": box, "spans": [],
            "row": c.start_row_offset_idx, "col": c.start_col_offset_idx,
            "rowspan": max(1, c.row_span), "colspan": max(1, c.col_span),
            "header": bool(c.column_header or c.row_header),
            "text": (c.text or "").strip(), "translation": "",
        })
    cells.sort(key=lambda c: (c["row"], c["col"]))
    return cells


def _grid_ok(cells: list[dict]) -> bool:
    """The cells must tile a rectangle: every row covers the same columns, nothing overlaps."""
    n_rows = max(c["row"] + c["rowspan"] for c in cells)
    n_cols = max(c["col"] + c["colspan"] for c in cells)
    seen = [[0] * n_cols for _ in range(n_rows)]
    for c in cells:
        for r in range(c["row"], c["row"] + c["rowspan"]):
            for k in range(c["col"], c["col"] + c["colspan"]):
                seen[r][k] += 1
    flat = [v for row in seen for v in row]
    return all(v <= 1 for v in flat) and sum(flat) >= 0.97 * len(flat)


def _math_heavy(cells: list[dict]) -> bool:
    """Cells holding stacked or bracketed math (matrices inside a table) cannot be re-set as plain
    HTML cells; such a table is kept as the original image."""
    maths = [sum(1 for s in c.get("spans") or [] if s["kind"] == "math") for c in cells]
    tall = sum(1 for c in cells for s in c.get("spans") or []
               if s["kind"] == "math" and (s["bbox"][3] - s["bbox"][1]) > 1.9 * (s["size"] or 10))
    return max(maths, default=0) >= 3 or tall >= 2


def _table_ok(cells: list[dict], page_chars: list, bbox: list[float] | None, scanned: bool) -> bool:
    """Self-check for a recognised table: every number printed in the table area must show up in
    the cells. A table that lost or merged numbers is not trusted and is shown as an image."""
    if len(cells) < 4 or not _grid_ok(cells):
        return False
    if scanned or not page_chars or not bbox:
        filled = sum(1 for c in cells if c["text"])
        return filled >= 0.5 * len(cells)
    inside = pdftext.chars_in(page_chars, bbox, pad=1.0)
    truth = pdftext.numeric_tokens("".join(c.ch for c in inside))
    got = pdftext.numeric_tokens(" ".join(c["text"] for c in cells))
    if not truth:
        return True
    pool = list(got)
    hit = 0
    for t in truth:
        if t in pool:
            pool.remove(t)
            hit += 1
    return hit >= 0.92 * len(truth)


def _figure_labels(page_chars: list, bbox: list[float] | None, limit: int = 40) -> list[dict]:
    """Text drawn inside a vector figure (axis titles, box labels), for a translated legend."""
    if not page_chars or not bbox:
        return []
    inside = pdftext.chars_in(page_chars, bbox, pad=0)
    lines, cur = [], []
    for c in inside:
        if c.ch in "\r\n":
            lines.append("".join(cur))
            cur = []
        else:
            cur.append(c.ch)
    lines.append("".join(cur))
    seen, out = set(), []
    for ln in lines:
        t = re.sub(r"\s+", " ", ln).strip()
        if t.lower() in seen or not (2 < len(t) <= 80) or not needs_translation(t):
            continue
        seen.add(t.lower())
        out.append({"text": t, "translation": ""})
        if len(out) >= limit:
            break
    return out


def _apply_pdf_text(b, pages: _Pages, job_dir: Path, page_no: int | None = None, key: str | None = None) -> None:
    """Replace Docling's flattened text with text rebuilt from the PDF's characters, lifting inline
    math and footnote markers out as placeholders backed by crops of the original glyphs.
    `b` is a Block, or a table-cell dict when page_no/key are given."""
    cell = isinstance(b, dict)
    bbox, old = (b.get("bbox"), b["text"]) if cell else (b.bbox, b.text)
    page_no = page_no if cell else b.page
    key = key if cell else b.id
    if not bbox or not old:
        return
    chars = pdftext.chars_in(pages.chars(page_no), bbox, pad=0.5 if cell else 1.5)
    built = pdftext.rebuild(chars)
    if not built:
        return
    text, spans = built
    plain = pdftext.PLACEHOLDER.sub("", text)
    # self-check: the rebuilt text must roughly agree with what layout analysis read for the block
    if not spans or not (0.5 * len(old) <= len(plain) + 6 * len(spans) <= 1.6 * len(old) + 20):
        return
    for s in spans:
        if s["kind"] == "math":
            crop = pages.crop(page_no, s["bbox"], pad=0)
            if crop is None:
                return  # cannot back the placeholder with an image: keep the plain text
            s["image"] = f"assets/{key}-{s['id']}.png"
            crop.save(job_dir / s["image"])
            size = s["size"] or 10.0
            s["h"] = round((s["bbox"][3] - s["bbox"][1]) / size, 3)
            s["va"] = round(-(s["bbox"][3] - s["base"]) / size, 3)
    if cell:
        b["text"], b["spans"] = text, spans
    else:
        b.text, b.spans = text, spans


def _split_paragraphs(b: Block, pages: _Pages) -> list[Block]:
    """Split a text block wherever a line starts with a first-line indent.

    Books set without space between paragraphs mark them only by that indent, and layout analysis
    then returns a whole page as one block. The block's own text is kept and cut at the words
    that open each indented line, so nothing is re-read from the PDF.
    """
    if not b.bbox or len(b.text) < 40:
        return [b]
    chars = [c for c in pdftext.chars_in(pages.chars(b.page), b.bbox) if not c.gen and c.ch.strip()]
    if len(chars) < 40:
        return [b]
    body = _body_size(chars) or 10.0
    heights = sorted(c.b - c.t for c in chars)
    lh = max(heights[len(heights) // 2], 1.0)  # glyph height: reliable even when font size is not
    lines: list[list] = []
    for c in chars:
        if lines and abs(c.y - lines[-1][-1].y) < 0.6 * lh and c.l >= lines[-1][0].l - lh:
            lines[-1].append(c)
        else:
            lines.append([c])
    lines = [ln for ln in lines if len(ln) >= 2]
    if len(lines) < 2:
        return [b]
    lefts = [min(c.l for c in ln) for ln in lines]
    rounded = [round(x) for x in lefts]
    base = max(set(rounded), key=rounded.count)
    if rounded.count(base) + sum(1 for x in rounded if abs(x - base) == 1) < 0.5 * len(lines) and len(lines) > 3:
        return [b]  # centred or ragged text: no stable left edge to measure an indent from
    em = max(lh * 1.3, 6.0)
    is_start = [0.7 * em < x - base < 5 * em for x in lefts]
    b.indent = is_start[0] if abs(lefts[0] - base) < 5 * em else None
    starts = [i for i in range(1, len(lines)) if is_start[i]]
    if not starts:
        return [b]
    # Compare on letters and digits only: ligatures, quote styles and hyphenation differ between the
    # layout text and the PDF's characters, and one such difference must not block the whole split.
    flat_chars, idx = [], []
    for i, ch in enumerate(b.text):
        for n in unicodedata.normalize("NFKC", ch):
            if n.isalnum():
                flat_chars.append(n.lower())
                idx.append(i)
    flat = "".join(flat_chars)
    key_of = lambda ln: "".join(n.lower() for c in ln for n in unicodedata.normalize("NFKC", c.ch) if n.isalnum())[:16]
    cuts, kept, pos = [], [], 0
    for i in starts:
        key = key_of(lines[i])
        at = flat.find(key, pos) if len(key) >= 5 else -1
        if at <= 0:
            continue  # this paragraph start cannot be located in the text: leave it joined to the previous one
        cuts.append(at)
        kept.append(i)
        pos = at + 1
    if not cuts:
        return [b]
    bounds = []
    for at in cuts:
        j = idx[at]
        while j > 0 and not b.text[j - 1].isspace():
            j -= 1  # keep an opening quote or bracket with its paragraph
        bounds.append(j)
    out = []
    for k, (a0, z0) in enumerate(zip([0] + bounds, bounds + [len(b.text)])):
        seg = b.text[a0:z0].strip()
        if not seg:
            continue
        grp = lines[([0] + kept)[k]: (kept + [len(lines)])[k]]
        cs = [c for ln in grp for c in ln] or chars
        nb = Block(id=f"{b.id}.{k}", kind=b.kind, page=b.page, text=seg,
                   bbox=[min(c.l for c in cs), min(c.t for c in cs), max(c.r for c in cs), max(c.b for c in cs)])
        nb.indent = b.indent if k == 0 else True
        out.append(nb)
    return out if len(out) > 1 else [b]


def _body_size(chars: list) -> float:
    sizes = sorted(round(c.size, 1) for c in chars if not c.gen and c.ch.strip())
    return sizes[len(sizes) // 2] if sizes else 0.0


def _recover_orphans(blocks: list[Block], conv_pages, pages: _Pages, job_dir: Path, prefix: str) -> list[Block]:
    """Scanned pages only. Layout analysis sometimes drops lines it cannot classify (a row of a
    small matrix, an isolated line). Every OCR line must be covered by some block; uncovered lines
    are put back where they belong. Lines without real words (matrix rows) come back as a crop of
    the original, and neighbouring formula fragments are fused into one crop so a matrix stays whole.
    """
    by_page: dict[int, list[Block]] = {}
    for b in blocks:
        by_page.setdefault(b.page, []).append(b)
    n = 0
    for cp in conv_pages or []:
        no = getattr(cp, "page_no", None)  # Docling numbers these pages like the document's (1-based)
        h = getattr(getattr(cp, "size", None), "height", None)
        if no is None or not h:
            continue
        items = by_page.setdefault(no, [])
        lines = []
        for cell in getattr(cp, "cells", None) or []:
            try:
                r = cell.rect.to_bounding_box().to_top_left_origin(h)
            except Exception:
                continue
            text = (cell.text or "").strip()
            if text:
                lines.append(([r.l, r.t, r.r, r.b], text))
        orphans = []
        for box, text in lines:
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            if not any(b.bbox and b.bbox[0] - 2 <= cx <= b.bbox[2] + 2 and b.bbox[1] - 2 <= cy <= b.bbox[3] + 2
                       for b in items):
                orphans.append((box, text))
        orphans.sort(key=lambda o: o[0][1])
        groups: list[list] = []
        for box, text in orphans:
            if groups and box[1] - groups[-1][-1][0][3] < 1.6 * (box[3] - box[1]):
                groups[-1].append((box, text))
            else:
                groups.append([(box, text)])
        for g in groups:
            box = [min(o[0][0] for o in g), min(o[0][1] for o in g), max(o[0][2] for o in g), max(o[0][3] for o in g)]
            text = " ".join(o[1] for o in g)
            n += 1
            nb = Block(id=f"{prefix}-r{n:03d}", kind="text" if needs_translation(text) and len(text) > 12 else "formula",
                       page=no, bbox=[round(v, 1) for v in box], text=text)
            pos = max((i for i, b in enumerate(items) if b.bbox and b.bbox[1] <= box[1]), default=-1)
            items.insert(pos + 1, nb)
        # fuse formula fragments that sit directly under one another, then (re)crop them
        fused: list[Block] = []
        for b in items:
            prev = fused[-1] if fused else None
            if (prev is not None and b.kind == "formula" and prev.kind == "formula" and b.bbox and prev.bbox
                    and -4 < b.bbox[1] - prev.bbox[3] < 2.2 * (b.bbox[3] - b.bbox[1])):
                prev.bbox = [min(prev.bbox[0], b.bbox[0]), min(prev.bbox[1], b.bbox[1]),
                             max(prev.bbox[2], b.bbox[2]), max(prev.bbox[3], b.bbox[3])]
                prev.text = (prev.text + " / " + b.text).strip(" /")
                prev.latex, prev.image = "", ""
                continue
            fused.append(b)
        for b in fused:
            if b.kind == "formula" and not b.image:
                crop = pages.crop(b.page, b.bbox, pad=5.0)
                if crop is not None:
                    b.image = f"assets/{b.id}.png"
                    crop.save(job_dir / b.image)
        by_page[no] = [b for b in fused if b.kind != "formula" or b.image]
    return [b for no in sorted(by_page) for b in by_page[no]]


def _blocks_from_doc(doc, job_dir: Path, prefix: str, pdf=None, scanned: bool = False, conv_pages=None):
    assets = job_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    pages = _Pages(doc, None if scanned else pdf)
    blocks: list[Block] = []
    page_images: dict[int, str] = {}
    page_sizes: dict[int, list[float]] = {}
    for no, page in doc.pages.items():
        page_sizes[no] = [page.size.width, page.size.height]
        img = getattr(getattr(page, "image", None), "pil_image", None)
        if img is not None:
            rel = f"assets/page-{no:04d}.jpg"
            img.convert("RGB").save(job_dir / rel, quality=80)
            page_images[no] = rel

    kind_map = {"title": "title", "section_header": "heading", "text": "text", "paragraph": "text",
                "list_item": "list_item", "caption": "caption", "footnote": "footnote",
                "formula": "formula", "table": "table", "picture": "picture", "chart": "picture",
                "code": "code"}
    for i, (item, _level) in enumerate(doc.iterate_items()):
        kind = kind_map.get(_label(item))
        if not kind:
            continue
        prov = item.prov[0] if getattr(item, "prov", None) else None
        if prov is None:
            continue
        page = doc.pages.get(prov.page_no)
        if page is None:
            continue
        bbox = _bbox_topleft(prov, page)
        b = Block(id=f"{prefix}-{i:04d}", kind=kind, page=prov.page_no, bbox=bbox,
                  text=(getattr(item, "text", "") or "").strip())
        if kind == "heading":
            b.level = int(getattr(item, "level", 1) or 1)
        if kind in ("formula", "picture", "table") and bbox and pages.pdf is not None:
            body = _body_size(pages.chars(b.page))
            if body:
                b.em_w = round((bbox[2] - bbox[0]) / body, 2)
        if kind == "formula":
            latex = b.text
            b.text = (getattr(item, "orig", "") or "").strip()
            b.latex = clean_latex(latex) if latex and latex != b.text else ""
            crop = pages.crop(b.page, bbox)
            if crop is not None:
                b.image = f"assets/{b.id}.png"
                crop.save(job_dir / b.image)
            if not b.image and not b.latex:
                continue
        elif kind == "picture":
            img = pages.crop(b.page, bbox, pad=1.0)
            if img is None:
                try:
                    img = item.get_image(doc)
                except Exception:
                    img = None
            if img is None:
                continue
            b.image = f"assets/{b.id}.png"
            img.save(job_dir / b.image)
            b.labels = _figure_labels(pages.chars(b.page), bbox)
        elif kind == "table":
            b.cells = _table_cells(item, page)
            ok = _table_ok(b.cells, pages.chars(b.page), bbox, scanned)  # checked on the raw cell text
            if ok and pages.pdf is not None:
                for ci, cell in enumerate(b.cells):
                    _apply_pdf_text(cell, pages, job_dir, page_no=b.page, key=f"{b.id}-c{ci}")
            crop = pages.crop(b.page, bbox)
            if crop is not None:
                b.image = f"assets/{b.id}.png"
                crop.save(job_dir / b.image)
            if not b.cells and not b.image:
                continue
            b.fallback = bool(b.image) and (not ok or _math_heavy(b.cells))
        elif not b.text:
            continue
        elif kind in TRANSLATABLE and pages.pdf is not None and bbox:
            whole = [b]
            provs = list(getattr(item, "prov", None) or [])
            if kind == "text" and len(provs) > 1:
                # one item running over several pages: one block per page, cut at the recorded offsets
                per_page = []
                for j, pv in enumerate(provs):
                    pg = doc.pages.get(pv.page_no)
                    span = getattr(pv, "charspan", None)
                    if pg is None or not span:
                        per_page = []
                        break
                    seg = b.text[span[0]:span[1]].strip()
                    if seg:
                        per_page.append(Block(id=b.id if j == 0 else f"{b.id}p{j}", kind=kind, page=pv.page_no,
                                              bbox=_bbox_topleft(pv, pg), text=seg))
                if per_page and sum(len(x.text) for x in per_page) >= 0.9 * len(b.text):
                    whole = per_page
            for w in whole:
                parts = _split_paragraphs(w, pages) if kind == "text" else [w]
                for part in parts:
                    _apply_pdf_text(part, pages, job_dir)
                blocks.extend(parts)
            continue
        blocks.append(b)
    if scanned and conv_pages:
        blocks = _recover_orphans(blocks, conv_pages, pages, job_dir, prefix)
    return blocks, page_images, page_sizes


def mark_skips(blocks: list[Block], translate_references: bool = False) -> None:
    """Flag blocks that should not be sent to the translator."""
    in_refs = False
    for b in blocks:
        if b.kind in ("heading", "title"):
            in_refs = bool(_REF_HEAD.match(b.text))
            b.skip = not needs_translation(b.text)
            continue
        if b.kind in TRANSLATABLE:
            b.skip = b.skip or (in_refs and not translate_references) or not needs_translation(b.text)
        elif b.kind == "table":
            for c in b.cells:
                c["skip"] = not needs_translation(c["text"])


def parse_pdf(
    pdf_path: Path,
    job_dir: Path,
    pages: tuple[int, int] | None = None,
    latex_formulas: bool = False,
    src_lang: str = "en",
    force_ocr: bool | None = None,
    parser: str = "auto",  # auto | layout | vlm
    chunk_pages: int = 10,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    """Parse `pdf_path` into job_dir/parsed/*.json and return the merged document dict."""
    import pypdfium2 as pdfium

    job_dir.mkdir(parents=True, exist_ok=True)
    parsed_dir = job_dir / "parsed"
    parsed_dir.mkdir(exist_ok=True)
    total = page_count(pdf_path)
    first, last = pages or (1, total)
    first, last = max(1, first), min(total, last)
    scanned = is_scanned(pdf_path) if force_ocr is None else force_ocr
    if parser == "vlm" and not vlm_available():
        raise RuntimeError("parser 'vlm' needs the vlm extra on Apple Silicon: install papertrans[vlm]")
    use_vlm = parser == "vlm" or (parser == "auto" and scanned and vlm_available())
    tag = f"v{PARSE_VERSION}{'L' if latex_formulas else ''}{'S' if scanned else ''}{'V' if use_vlm else ''}"

    converter = None
    pdf = None
    blocks: list[dict] = []
    page_images: dict[str, str] = {}
    page_sizes: dict[str, list[float]] = {}
    start = first
    try:
        while start <= last:
            end = min(last, start + chunk_pages - 1)
            chunk_file = parsed_dir / f"{start:05d}-{end:05d}.{tag}.json"
            if chunk_file.exists():
                data = json.loads(chunk_file.read_text("utf-8"))
            else:
                if converter is None:
                    converter = _build_converter(scanned, latex_formulas, src_lang, vlm=use_vlm)
                    pdf = None if (scanned or use_vlm) else pdfium.PdfDocument(str(pdf_path))
                res = converter.convert(str(pdf_path), page_range=(start, end), raises_on_error=False)
                bl, imgs, sizes = _blocks_from_doc(res.document, job_dir, f"p{start:05d}", pdf, scanned,
                                                    getattr(res, "pages", None))
                data = {"blocks": [b.to_dict() for b in bl], "page_images": {str(k): v for k, v in imgs.items()},
                        "page_sizes": {str(k): v for k, v in sizes.items()}}
                chunk_file.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
            blocks.extend(data["blocks"])
            page_images.update(data["page_images"])
            page_sizes.update(data.get("page_sizes", {}))
            if on_progress:
                on_progress(end - first + 1, last - first + 1)
            start = end + 1
    finally:
        if pdf is not None:
            pdf.close()

    return {"source": pdf_path.name, "pages": [first, last], "total_pages": total,
            "scanned": scanned, "parser": "vlm" if use_vlm else "layout", "page_images": page_images, "page_sizes": page_sizes, "blocks": blocks}


_TERMINAL = re.compile(r"""[.!?:;。！？：；"”’')\]]\s*$""")


def _renumber(b: Block, taken: list[dict]) -> None:
    """Make b's placeholder ids distinct from the ones already used by the block it joins."""
    used = {s["id"] for s in taken}
    mapping = {}
    for s in b.spans:
        if s["id"] in used:
            key, n = s["id"][0], int(s["id"][1:])
            while f"{key}{n}" in used:
                n += 1
            mapping[s["id"]] = f"{key}{n}"
            s["id"] = f"{key}{n}"
        used.add(s["id"])
    if mapping:
        b.text = pdftext.PLACEHOLDER.sub(lambda m: "{" + mapping.get(m.group(0)[1:-1], m.group(0)[1:-1]) + "}", b.text)


def merge_fragments(blocks: list[Block], page_sizes: dict[str, list[float]]) -> list[Block]:
    """Join paragraph pieces that layout analysis split apart.

    Typical on scans: the last line of a paragraph becomes its own block, and a paragraph that
    runs over a page break is cut in two. A text block that does not end in terminal punctuation
    is joined with the next text block when that one sits right below it (same page) or opens the
    next page in lower case.
    """
    out: list[Block] = []
    for b in blocks:
        prev = next((x for x in reversed(out) if not x.margin), None)  # marginal notes do not break a paragraph
        if (prev is not None and b.kind == "text" and prev.kind == "text" and not b.margin
                and prev.text and b.text and not _TERMINAL.search(prev.text)):
            same_page = b.page == prev.page
            join = False
            if same_page and prev.bbox and b.bbox:
                gap = b.bbox[1] - prev.bbox[3]
                h = (page_sizes.get(str(b.page)) or [0, 800])[1]
                overlap = min(prev.bbox[2], b.bbox[2]) - max(prev.bbox[0], b.bbox[0])
                join = -0.03 * h < gap < 0.04 * h and overlap > 0
            elif b.page == prev.page + 1:
                # the next page opens mid-sentence: lower case, or a first line that is not indented
                join = b.text[:1].islower() or (b.indent is False and prev.indent is not None)
            if join:
                _renumber(b, prev.spans)
                sep = "" if prev.text.endswith("-") and b.text[:1].islower() else " "
                prev.text = (prev.text[:-1] if sep == "" else prev.text) + sep + b.text
                prev.spans = prev.spans + b.spans
                if same_page and prev.bbox and b.bbox:
                    prev.bbox = [min(prev.bbox[0], b.bbox[0]), min(prev.bbox[1], b.bbox[1]),
                                 max(prev.bbox[2], b.bbox[2]), max(prev.bbox[3], b.bbox[3])]
                continue
        out.append(b)
    return out


_CLEAN_NOTE = re.compile(r"[A-Z0-9][A-Z0-9 .,'?!&-]{1,30}")  # e.g. WRONG, STET, 1964


def crop_notes(blocks: list[Block], doc: dict, job_dir: Path) -> None:
    """Give every marginal note that will not be translated a crop of the page, so the reader sees
    the handwriting itself instead of a guess at what it says."""
    from PIL import Image

    cache: dict[int, object] = {}
    for b in blocks:
        if not (b.margin and b.kind != "picture" and b.skip and b.bbox and not b.image):
            continue
        rel = doc.get("page_images", {}).get(str(b.page))
        size = doc.get("page_sizes", {}).get(str(b.page))
        if not rel or not size or not (job_dir / rel).exists():
            continue
        if b.page not in cache:
            cache.clear()
            cache[b.page] = Image.open(job_dir / rel)
        img = cache[b.page]
        k = img.width / size[0]
        box = (max(0, int((b.bbox[0] - 3) * k)), max(0, int((b.bbox[1] - 3) * k)),
               min(img.width, int((b.bbox[2] + 3) * k)), min(img.height, int((b.bbox[3] + 3) * k)))
        if box[2] - box[0] > 6 and box[3] - box[1] > 6:
            b.image = f"assets/{b.id}-note.png"
            img.crop(box).save(job_dir / b.image)


def mark_marginalia(blocks: list[Block], page_sizes: dict[str, list[float]]) -> list[Block]:
    """On scanned pages, pull annotations out of the body text and list them after it.

    The main column is taken from the wide text blocks of the page. Narrow items whose centre lies
    outside it are marginal notes. Small pictures on a scanned page are almost always handwriting
    or stamps (the page image is shown anyway), so they are treated as annotations as well; large
    pictures stay in the flow as figures.
    """
    by_page: dict[int, list[Block]] = {}
    for b in blocks:
        by_page.setdefault(b.page, []).append(b)
    out: list[Block] = []
    for page in sorted(by_page):
        items = by_page[page]
        w, h = (page_sizes.get(str(page)) or [0, 0])[:2]
        wide = [b for b in items if b.bbox and w and (b.bbox[2] - b.bbox[0]) > 0.45 * w and b.kind != "picture"]
        left = right = None
        if len(wide) >= 2:
            left = sorted(b.bbox[0] for b in wide)[len(wide) // 2]
            right = sorted(b.bbox[2] for b in wide)[len(wide) // 2]
        for b in items:
            if not b.bbox or not w or not h or b in wide:
                continue
            bw, bh = b.bbox[2] - b.bbox[0], b.bbox[3] - b.bbox[1]
            if b.kind == "picture":
                b.margin = (bw * bh) < 0.08 * w * h
            elif b.kind not in ("formula", "table") and bw < 0.42 * w:
                cx = (b.bbox[0] + b.bbox[2]) / 2
                outside = left is not None and bw < 0.3 * w and (cx < left or cx > right)
                # a narrow multi-line scrap inside the column is handwriting a vision model tried to read
                scribble = "\n" in b.text.strip() and b.kind == "text"
                b.margin = outside or scribble
        for b in items:
            b.text = re.sub(r"\s+", " ", b.text).strip() if b.kind != "code" else b.text
            if b.margin and b.kind != "picture" and not _CLEAN_NOTE.fullmatch(b.text):
                b.skip = True  # unreliable reading: shown as a crop of the page, never translated
        out.extend(b for b in items if not b.margin)
        out.extend(b for b in items if b.margin)
    return out


def load_blocks(doc: dict) -> list[Block]:
    return [Block(**b) for b in doc["blocks"]]


def iter_translatable(blocks: Iterable[Block]):
    for b in blocks:
        if b.kind in TRANSLATABLE and not b.skip:
            yield b
