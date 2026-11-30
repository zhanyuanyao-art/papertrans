"""Reading-comfort pass for long documents, run on the translated block dicts just before rendering.

Nothing here calls the translator, so it can be re-run on a finished job for free:

- heading levels from the font size in the PDF (layout parsers report every heading as level 1);
- a bare chapter number ("3") joined to the chapter title that follows it;
- endnote markers in the running text linked to the notes at the back of the book.
"""

from __future__ import annotations

import re
from pathlib import Path

_NOTES_HEAD = re.compile(r"^\s*(end)?notes\s*$", re.I)
_CHAPTER_NO = re.compile(r"^\s*(\d{1,2}|[IVXLC]{1,6})\s*$")
_NOTE_ITEM = re.compile(r"^\s*(\d{1,3})(?=[\s.　]|[^\d\s])")
# A marker sits right after closing punctuation; years, quantities and decimals are excluded.
_MARKER = re.compile(r"(?<=[。，；：！？”’）》」』.!?,;:\"')\]])[  ]?(\d{1,3})"
                     r"(?![\d%％.,:：年月日号个人次名位页章节条世纪点度万亿美元])")


def _norm(title: str) -> str:
    """Chapter title without its number and punctuation, for matching across the book."""
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"^\s*(chapter\s+)?\d{1,2}[.:\s]+", "", title.lower()))


def _median(v: list[float]) -> float:
    v = sorted(v)
    return v[len(v) // 2] if v else 0.0


def heading_levels(blocks: list[dict], pdf_path: Path) -> None:
    """Two levels from type size: clearly larger than body text is a chapter, the rest are sections."""
    heads = [b for b in blocks if b["kind"] == "heading" and b.get("bbox")]
    if len(heads) < 4:
        return
    try:
        import pypdfium2 as pdfium

        from . import pdftext
        pdf = pdfium.PdfDocument(str(pdf_path))
    except Exception:
        return
    cache: dict[int, list] = {}

    def size_of(b: dict) -> float:
        p = b["page"]
        if p not in cache:
            cache[p] = pdftext.page_chars(pdf[p - 1]) if 0 < p <= len(pdf) else []
        hs = sorted(c.b - c.t for c in pdftext.chars_in(cache[p], b["bbox"]) if c.ch.isalnum())
        return hs[int(len(hs) * 0.9)] if hs else 0.0  # tall glyphs: capitals and ascenders

    sample = [b for b in blocks if b["kind"] == "text" and b.get("bbox") and len(b.get("text") or "") > 200]
    body = _median([s for s in (size_of(b) for b in sample[:: max(1, len(sample) // 40)]) if s])
    if not body:
        return
    for b in heads:
        s = size_of(b)
        if s:
            b["level"] = 1 if s >= body * 1.25 else 2


def join_chapter_numbers(blocks: list[dict]) -> None:
    for a, b in zip(blocks, blocks[1:]):
        if (a["kind"] == "heading" and b["kind"] == "heading" and a["page"] == b["page"]
                and _CHAPTER_NO.match(a.get("text") or "") and not _CHAPTER_NO.match(b.get("text") or "")):
            a["hidden"] = True
            b["num"] = a["text"].strip()
            b["level"] = 1


def note_ids(blocks) -> set[str]:
    """Ids of the blocks inside the endnotes section (works on Block objects before translation)."""
    ids: set[str] = set()
    inside = False
    for b in blocks:
        kind, text = getattr(b, "kind", None), getattr(b, "text", "") or ""
        if kind == "heading":
            if _NOTES_HEAD.match(text):
                inside = True
            elif re.match(r"^\s*(bibliography|references|index|works cited)\s*$", text, re.I):
                inside = False
            continue
        if inside and kind in ("list_item", "text", "footnote"):
            ids.add(b.id)
    return ids


def link_notes(blocks: list[dict]) -> dict:
    """Find the notes section, then walk the body accepting markers only in running order.

    Requiring each marker to be the next expected number is what keeps ordinary numbers in the
    text from being mistaken for note references.
    """
    start = next((i for i, b in enumerate(blocks) if b["kind"] == "heading" and _NOTES_HEAD.match(b.get("text") or "")), None)
    if start is None:
        return {"notes": 0, "linked": 0}
    groups: list[dict[int, dict]] = []
    titles: list[str] = []
    numbers: dict[str, str] = {}
    last, head = 0, ""
    title_blocks: dict[str, dict] = {}
    section = blocks[start + 1:]
    for i, b in enumerate(section):
        if b["kind"] == "heading":
            if re.match(r"^\s*(bibliography|references|index|works cited)\s*$", b.get("text") or "", re.I):
                break
            head = _norm(b.get("text") or "")
            m = re.match(r"^\s*(\d{1,2})[.:\s]", b.get("text") or "")
            if m:
                numbers[head] = m.group(1)
            continue
        if b["kind"] not in ("list_item", "text", "footnote"):
            continue
        text = b.get("text") or ""
        m = _NOTE_ITEM.match(text)
        # A short line just before a note numbered 1 names the chapter the next notes belong to,
        # whether it is set as a heading or not ("3: Strong Man Good", "Epilogue: Trump World").
        nxt = next((x for x in section[i + 1: i + 3] if x["kind"] in ("list_item", "text", "footnote")), None)
        nm = _NOTE_ITEM.match(nxt.get("text") or "") if nxt else None
        if len(text) <= 90 and nm and int(nm.group(1)) == 1 and (not m or re.match(r"^\s*\d{1,2}\s*[:：]", text)):
            head = _norm(text)
            tm = re.match(r"^\s*(\d{1,2})\s*[:：.]", text)
            if tm:
                numbers[head] = tm.group(1)
            title_blocks[head] = b
            continue
        if not m:
            continue
        n = int(m.group(1))
        if not groups or n < last:
            if n > 2:  # not a plausible start of a new chapter's notes
                continue
            groups.append({})
            titles.append(head)
            head = ""
        if n in groups[-1]:
            continue
        groups[-1][n] = b
        last = n
    total = sum(len(g) for g in groups)
    if total < 5:
        return {"notes": total, "linked": 0}

    g, expect, linked = 0, 1, 0
    used: set[tuple[int, int]] = set()
    by_title = {t: i for i, t in enumerate(titles) if t}
    for b in blocks[:start]:
        if b["kind"] == "heading" and _norm(b.get("text") or "") in by_title:
            g, expect = by_title[_norm(b["text"])], 1  # the notes are grouped under this chapter's title
            b["level"] = 1
            tb = title_blocks.get(_norm(b["text"]))
            if tb is not None:  # show the group title as a sub-heading, in the words the chapter itself uses
                label = (b.get("translation") or b["text"]).strip()
                num = b.get("num") or numbers.get(_norm(b["text"]), "")
                tb.update(kind="heading", level=2, skip=False, translation=f"{num}　{label}" if num else label)
            if not b.get("num") and numbers.get(_norm(b["text"])):
                b["num"] = numbers[_norm(b["text"])]  # the chapter number was typeset apart and lost
            continue
        if b["kind"] not in ("text", "list_item") or b.get("skip") and not b.get("translation"):
            continue
        text = b.get("translation") or b.get("text") or ""
        refs = []
        for m in _MARKER.finditer(text):
            n = int(m.group(1))
            if n == 1 and expect > 1 and g + 1 < len(groups) and expect > len(groups[g]) - 2:
                g, expect = g + 1, 1
            if not (expect <= n <= expect + 8) or n not in groups[g] or (g, n) in used:
                continue
            refs.append([m.start(), m.end(), g, n])
            used.add((g, n))
            expect = n + 1
        if refs:
            b["note_refs"] = refs
            linked += len(refs)
    for gi, grp in enumerate(groups):
        for n, nb in grp.items():
            nb["note"] = {"g": gi, "n": n, "linked": (gi, n) in used}
    return {"notes": total, "linked": linked, "groups": len(groups)}


_CONTENTS = re.compile(r"^\s*(table of )?contents\s*$", re.I)


def keep_front_pages(doc: dict, pdf_path: Path, job_dir: Path) -> None:
    """Keep the original cover and contents pages as page images: they are design, not running text."""
    blocks = doc["blocks"]
    first = doc["pages"][0]
    if doc.get("scanned") or doc["pages"][1] - first + 1 < 40:
        return
    chars: dict[int, int] = {}
    for b in blocks:
        chars[b["page"]] = chars.get(b["page"], 0) + len(b.get("text") or "")
    want: dict[str, list[int]] = {"cover": [], "contents": []}
    if chars.get(first, 0) < 80:  # a first page with next to no text layer is a cover
        want["cover"] = [first]
    heads = [b for b in blocks if b["kind"] == "heading"]
    for i, b in enumerate(heads):
        if _CONTENTS.match(b.get("text") or ""):
            nxt = next((h["page"] for h in heads[i + 1:] if h["page"] > b["page"]), b["page"] + 1)
            want["contents"] = list(range(b["page"], min(nxt, b["page"] + 6)))
            break
    if not any(want.values()):
        return
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(pdf_path))
    except Exception:
        return
    out: dict[str, list[str]] = {}
    (job_dir / "assets").mkdir(exist_ok=True)
    for key, pages in want.items():
        for p in pages:
            if not 0 < p <= len(pdf):
                continue
            rel = f"assets/front-p{p}.jpg" if key == "cover" else f"assets/front-p{p}.png"
            if not (job_dir / rel).exists():
                img = pdf[p - 1].render(scale=2.5).to_pil().convert("RGB")
                img.save(job_dir / rel, quality=88) if key == "cover" else img.save(job_dir / rel, optimize=True)
            out.setdefault(key, []).append(rel)
    doc["front"] = out


_ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
_NUM_LEAD = re.compile(r"^(\d{1,4}|[ivxlc]{1,7})\s+\D")
_NUM_TAIL = re.compile(r"\D\s+(\d{1,4}|[ivxlc]{1,7})$")
_NUM_ONLY = re.compile(r"^(\d{1,4}|[ivxlc]{1,7})$")


def _from_roman(s: str) -> int:
    total, prev = 0, 0
    for ch in reversed(s):
        v = _ROMAN[ch]
        total += -v if v < prev else v
        prev = max(prev, v)
    return total


def _to_roman(n: int) -> str:
    out = ""
    for v, r in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
                 (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= v:
            out, n = out + r, n - v
    return out


def page_labels(pdf_path: Path, first: int, last: int) -> dict[str, str]:
    """Printed page numbers of the source (the ones a citation uses), read from running heads and feet.

    Chapter openers usually carry no number, so the labels come from the offset between PDF page
    and printed number that most pages agree on: one offset for roman front matter, one for the body.
    """
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(pdf_path))
    except Exception:
        return {}
    arabic: dict[int, int] = {}
    roman: dict[int, int] = {}
    for p in range(first, min(last, len(pdf)) + 1):
        lines = [l.strip() for l in pdf[p - 1].get_textpage().get_text_range().splitlines() if l.strip()]
        lines = [l for l in lines if not re.search(r"\d{4}-\d{2}-\d{2}|\[\d+\.\d+\.\d+\.\d+\]", l)]  # download stamps
        for l in lines[:2] + lines[-2:]:
            m = _NUM_ONLY.match(l) or _NUM_LEAD.match(l) or _NUM_TAIL.search(l)
            if not m:
                continue
            tok = m.group(1)
            if tok.isdigit():
                arabic.setdefault(p, p - int(tok))
            else:
                roman.setdefault(p, p - _from_roman(tok))
            break

    def majority(d: dict[int, int], need: int) -> int | None:
        if len(d) < need:
            return None
        vals = list(d.values())
        best = max(set(vals), key=vals.count)
        return best if vals.count(best) >= max(need, len(vals) * 0.6) else None

    off_a, off_r = majority(arabic, 5), majority(roman, 2)
    labels: dict[str, str] = {}
    for p in range(first, last + 1):
        if off_a is not None and p - off_a >= 1:
            labels[str(p)] = str(p - off_a)
        elif off_r is not None and p - off_r >= 1:
            labels[str(p)] = _to_roman(p - off_r)
    return labels


def chapter_ranges(doc: dict) -> None:
    """Give every chapter-level heading the span of printed source pages it covers."""
    labels = doc.get("page_labels") or {}
    if not labels:
        return
    heads = [b for b in doc["blocks"] if b["kind"] == "heading" and (b.get("level") or 1) == 1 and not b.get("hidden")]
    for i, b in enumerate(heads):
        nxt = next((h["page"] for h in heads[i + 1:] if h["page"] > b["page"]), doc["pages"][1] + 1)
        a, z = labels.get(str(b["page"])), labels.get(str(nxt - 1))
        if a and z:
            b["orig_pages"] = a if a == z else f"{a}–{z}"


_BRACED_NO = re.compile(r"\{(\d{1,3})\}")


_ZH_DIGITS = "零一二三四五六七八九"
_ZH_CHAPTER = re.compile(r"^第\s*(\d{1,2})\s*([章节回部卷篇])$")


def _zh_number(n: int) -> str:
    if n < 10:
        return _ZH_DIGITS[n]
    tens, ones = divmod(n, 10)
    return ("" if tens == 1 else _ZH_DIGITS[tens]) + "十" + (_ZH_DIGITS[ones] if ones else "")


def unify_chapter_numerals(blocks: list[dict]) -> None:
    """Chapter headings are translated one by one, so one may come back as 第3章 among 第一章 ...:
    write the stragglers the way the majority is written."""
    heads = [b for b in blocks if b["kind"] == "heading" and b.get("translation")]
    arabic = [b for b in heads if _ZH_CHAPTER.match(b["translation"].strip())]
    chinese = [b for b in heads if re.match(r"^第[一二三四五六七八九十百]+[章节回部卷篇]$", b["translation"].strip())]
    if arabic and len(chinese) > len(arabic):
        for b in arabic:
            m = _ZH_CHAPTER.match(b["translation"].strip())
            b["translation"] = f"第{_zh_number(int(m.group(1)))}{m.group(2)}"


def tidy_text(blocks: list[dict]) -> None:
    """Repair two things models do to translated text: wrap note numbers in braces as if they were
    placeholders ("{36}"), and leave straight double quotes in text that uses curly ones."""
    for b in blocks:
        t = b.get("translation")
        if not t:
            continue
        new = _BRACED_NO.sub(r"\1", t)
        if '"' in new and re.search(r"[\u3400-\u9fff]", new) and new.count('"') % 2 == 0:
            parts = new.split('"')
            new = "".join(p + ("“" if i % 2 == 0 else "”") for i, p in enumerate(parts[:-1])) + parts[-1]
        if new != t:
            b["translation"] = new


_TOC_LINE = re.compile(r"^\s*(\d{1,2})[.\s]+(\S.*?)\s*(?:[.\s]{3,}\S+|\s+\d{1,4})?\s*$")


def find_chapters(blocks: list, pdf_path: Path) -> list:
    """Use the source's own contents page to pin down the chapter openers. Runs before translation,
    on Block objects, and returns the list (it may insert titles that layout analysis dropped).

    Each numbered contents entry ("3. Growing Up") is looked up among the short lines of the body.
    A match becomes a chapter heading carrying that number. An entry with no matching block is
    searched for in the page text between its neighbours and, when a line there equals the title,
    put back as a heading.
    """
    from .parse import Block

    head = next((b for b in blocks if b.kind == "heading" and _CONTENTS.match(b.text or "")), None)
    if head is None:
        return blocks
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(pdf_path))
    except Exception:
        return blocks
    later = [b.page for b in blocks if b.kind == "heading" and b.page > head.page]
    last = min(later[0] if later else head.page + 1, head.page + 6)
    entries: list[tuple[str, str]] = []
    for p in range(head.page, last + 1):
        if not 0 < p <= len(pdf):
            continue
        for line in pdf[p - 1].get_textpage().get_text_range().splitlines():
            m = _TOC_LINE.match(line)
            if m and (not entries or int(m.group(1)) == int(entries[-1][0]) + 1):
                entries.append((m.group(1), m.group(2)))
    if len(entries) < 3:
        return blocks
    strip_no = lambda t: re.sub(r"^\s*\d{1,2}[.:\s]+", "", t or "")
    key = lambda t: re.sub(r"[^a-z0-9]+", "", strip_no(t).lower())
    found: dict[str, object] = {}
    start = 0
    body = [b for b in blocks if b.page >= last and b.kind in ("heading", "text", "title") and 0 < len(b.text or "") <= 70]
    for num, title in entries:
        full, short = key(title), key(title.split(":")[0])
        for pos in range(start, len(body)):
            b = body[pos]
            k = key(b.text)
            if k and k in (full, short):
                b.kind, b.level, b.num, b.text = "heading", 1, num, strip_no(b.text) or b.text
                found[num] = b
                start = pos + 1
                break
    # entries that have no block: read the title off the page text
    out = list(blocks)
    for i, (num, title) in enumerate(entries):
        if num in found:
            continue
        lo = max([found[n].page for n, _ in entries[:i] if n in found] or [last])
        hi = min([found[n].page for n, _ in entries[i + 1:] if n in found] or [len(pdf)])
        short = key(title.split(":")[0])
        for p in range(lo, hi + 1):
            if not 0 < p <= len(pdf):
                continue
            lines = pdf[p - 1].get_textpage().get_text_range().splitlines()
            if any(key(l) == short and len(l.strip()) <= 70 for l in lines):
                nb = Block(id=f"ch{num}", kind="heading", page=p, text=title.split(":")[0].strip(), level=1, num=num)
                at = next((j for j, b in enumerate(out) if b.page >= p), len(out))
                out.insert(at, nb)
                found[num] = nb
                break
    for i, b in enumerate(out):  # a bare chapter number or drop-cap letter left next to a chapter title
        if b.num:
            for nb in out[max(0, i - 2): i] + out[i + 1: i + 3]:
                if nb.page == b.page and nb.kind in ("heading", "text") and re.fullmatch(r"\s*(\d{1,2}|[A-Z])\s*", nb.text or ""):
                    nb.hidden = nb.skip = True
    return out


_DROP_CAP = re.compile(r"^([A-Z]) ([A-Z]+)\b")


def fix_drop_caps(blocks: list) -> None:
    """A drop cap is extracted apart from its word ("T HE MOST ..."). Put it back, except where the
    letter is a word of its own ("I HAD ...", "A LOT ...")."""
    for b in blocks:
        if b.kind != "text" or not b.text:
            continue
        m = _DROP_CAP.match(b.text)
        if m and (m.group(1) not in "AI" or len(m.group(2)) == 1):
            b.text = m.group(1) + b.text[2:]


def polish(doc: dict, pdf_path: Path, job_dir: Path | None = None) -> dict:
    if job_dir is not None:
        keep_front_pages(doc, pdf_path, job_dir)
    try:
        import pypdfium2 as pdfium
        author = (pdfium.PdfDocument(str(pdf_path)).get_metadata_dict().get("Author") or "").strip()
        if author:
            doc.setdefault("meta", {}).setdefault("author", author)
    except Exception:
        pass
    blocks = doc["blocks"]
    tidy_text(blocks)
    unify_chapter_numerals(blocks)
    if doc.get("format") == "epub":  # no pages, no PDF geometry: only the text-level repairs apply
        return link_notes(blocks)
    if not doc.get("scanned"):
        heading_levels(blocks, pdf_path)
    join_chapter_numbers(blocks)
    if not doc.get("scanned") and doc["pages"][1] - doc["pages"][0] + 1 >= 40:
        doc["page_labels"] = page_labels(pdf_path, doc["pages"][0], doc["pages"][1])
        chapter_ranges(doc)
    return link_notes(blocks)
