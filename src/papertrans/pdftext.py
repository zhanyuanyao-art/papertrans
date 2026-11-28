"""Character-level access to born-digital PDFs.

A born-digital PDF already contains every formula as exact glyphs, so recognising formulas with a
model can only lose information. Instead we read the characters with their font and baseline, find
the runs that are mathematics (math fonts, sub/superscripts), lift each run out of the sentence as
a placeholder such as ``{m1}`` and keep a high-resolution crop of the original glyphs. The
translator only ever sees the placeholder; the renderer puts the crop back.
"""

from __future__ import annotations

import ctypes
import re
from dataclasses import dataclass

MATH_FONT = re.compile(
    r"(CMMI|CMSY|CMEX|CMBSY|CMMIB|MSAM|MSBM|EUFM|EUSM|EURM|EUEX|rsfs|RSFS|Math|MTMI|MTSY|MTEX|"
    r"Symbol|txmi|txsy|txex|pxmi|pxsy|pxex|NewTXMI|NewPXMI|ntxmi|ntxsy|zptmcm|zplmr|"
    r"STIX\w*(Math|Size|Gen|Int)|Euclid|MnSymbol|esint|bbm|BBold|dsrom|wasy|stmary|MT-?Extra|"
    r"LucidaNewMath|Fourier-Math|fourier-m|eufm|eusm|cmmi|cmsy|cmex|msbm|msam)")
CONNECT = set("0123456789=+-−–—()[]{}.,:;/|<>×·∗*'′  ≤≥≈≠∈→←↔∑∏√∞±")
PLACEHOLDER = re.compile(r"\{([ms])(\d+)\}")


@dataclass
class Char:
    ch: str
    size: float
    font: str
    x: float
    y: float  # baseline, top-left origin
    l: float
    t: float
    r: float
    b: float
    gen: bool
    idx: int


def page_chars(page) -> list[Char]:
    """All characters of a pypdfium2 page with font, size, baseline and box (top-left origin)."""
    import pypdfium2.raw as c

    height = page.get_height()
    tp = page.get_textpage()
    raw = tp.raw
    n = tp.count_chars()
    buf = ctypes.create_string_buffer(256)
    flags = ctypes.c_int()
    x, y = ctypes.c_double(), ctypes.c_double()
    l, r, b, t = (ctypes.c_double() for _ in range(4))
    out: list[Char] = []
    for i in range(n):
        u = c.FPDFText_GetUnicode(raw, i)
        if u == 0xFFFE or u == 0:
            continue
        c.FPDFText_GetFontInfo(raw, i, buf, 256, ctypes.byref(flags))
        c.FPDFText_GetCharOrigin(raw, i, ctypes.byref(x), ctypes.byref(y))
        c.FPDFText_GetCharBox(raw, i, ctypes.byref(l), ctypes.byref(r), ctypes.byref(b), ctypes.byref(t))
        out.append(Char(chr(u), float(c.FPDFText_GetFontSize(raw, i)), buf.value.decode("utf-8", "replace"),
                        x.value, height - y.value, l.value, height - t.value, r.value, height - b.value,
                        bool(c.FPDFText_IsGenerated(raw, i)), i))
    tp.close()
    return out


def chars_in(chars: list[Char], bbox: list[float], pad: float = 1.5) -> list[Char]:
    """Characters whose centre lies inside bbox, plus the generated spaces/breaks between them."""
    L, T, R, B = bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad
    out: list[Char] = []
    prev_in = False
    for ch in chars:
        if ch.gen:
            if prev_in:
                out.append(ch)
            continue
        cx, cy = (ch.l + ch.r) / 2, (ch.t + ch.b) / 2
        prev_in = L <= cx <= R and T <= cy <= B
        if prev_in:
            out.append(ch)
    while out and out[-1].gen:
        out.pop()
    return out


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    return s[len(s) // 2] if s else 0.0


def _lines(chars: list[Char], body: float) -> list[list[Char]]:
    """Split into text lines. PDFium also breaks at stacked math (a numerator above a radical), so a
    break only counts when the baseline really moves by about a line."""
    lines: list[list[Char]] = [[]]
    pending = False
    for ch in chars:
        if ch.ch in "\r\n":
            pending = bool(lines[-1])
            continue
        if pending and not ch.gen:
            ref = [c.y for c in lines[-1] if not c.gen and abs(c.size - body) < 0.08 * body] \
                or [c.y for c in lines[-1] if not c.gen]
            if ref and abs(ch.y - ref[-1]) < 0.8 * body and ch.l > lines[-1][0].l - body:
                lines[-1].append(Char(" ", body, "", ch.x, ch.y, ch.l, ch.t, ch.l, ch.b, True, -1))
            else:
                lines.append([])
            pending = False
        elif not ch.gen and lines[-1]:
            # PDFium does not always emit a break: a jump back to the left on a new baseline is one too
            ref = [c for c in lines[-1] if not c.gen]
            if ref and abs(ch.y - ref[-1].y) > 0.8 * body and ch.l < ref[-1].l - body:
                lines.append([])
        lines[-1].append(ch)
    return [ln for ln in lines if any(not c.gen for c in ln)]


def _span_tex(chars: list[Char], base_y: float, body: float) -> str:
    """Best-effort readable form of a math run (used as alt text and in Markdown), e.g. d_{k}."""
    out, mode = [], ""
    for c in chars:
        if c.gen and c.ch == " ":
            if mode:
                out.append("}")
                mode = ""
            out.append(" ")
            continue
        m = ""
        if c.size < 0.85 * body:
            m = "_" if c.y - base_y > 0.08 * body else ("^" if base_y - c.y > 0.12 * body else "")
        if m != mode:
            if mode:
                out.append("}")
            if m:
                out.append(m + "{")
            mode = m
        out.append(c.ch)
    if mode:
        out.append("}")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def rebuild(chars: list[Char]) -> tuple[str, list[dict]] | None:
    """Rebuild a block's text from its characters, replacing math runs and footnote markers by
    placeholders. Returns (text, spans) or None when there is nothing to work with.

    Each span: {"id": "m1", "kind": "math"|"sup"|"sub", "text": readable form, "bbox": [l,t,r,b],
    "base": baseline y, "size": body font size}.
    """
    real = [c for c in chars if not c.gen and c.ch.strip()]
    if not real:
        return None
    body = _median([c.size for c in real])
    parts: list[str] = []
    spans: list[dict] = []
    counters = {"m": 0, "s": 0}

    for line in _lines(chars, body):
        base_y = _median([c.y for c in line if not c.gen and abs(c.size - body) < 0.08 * body]) \
            or _median([c.y for c in line if not c.gen])
        flag: list[str] = []
        for c in line:
            if c.gen or not c.ch.strip():
                flag.append(" ")
            elif MATH_FONT.search(c.font):
                flag.append("M")
            elif c.size < 0.85 * body and abs(c.y - base_y) > 0.08 * body:
                flag.append("S")  # sub/superscript set in a text font
            else:
                flag.append("N")
        i, n = 0, len(line)
        buf: list[str] = []
        while i < n:
            if flag[i] not in "MS":
                buf.append(line[i].ch)
                i += 1
                continue
            j = i  # extend over math chars and the connectors (digits, operators) that sit between them
            last = i
            while j < n:
                if flag[j] in "MS":
                    last = j
                    j += 1
                elif flag[j] == " " or line[j].ch in CONNECT:
                    k = j
                    while k < n and (flag[k] == " " or (flag[k] == "N" and line[k].ch in CONNECT)):
                        k += 1
                    if k < n and flag[k] in "MS" and k - j <= 6:
                        j = k
                    else:
                        break
                else:
                    break
            run = line[i:last + 1]
            glyphs = [c for c in run if not c.gen and c.ch.strip()]
            only_script = all(f == "S" for f, c in zip(flag[i:last + 1], run) if not c.gen and c.ch.strip())
            text = "".join(c.ch for c in run).strip()
            if only_script and len(text) <= 4:
                raised = _median([c.y for c in glyphs]) < base_y
                kind, key = ("sup" if raised else "sub"), "s"
            else:
                kind, key = "math", "m"
                text = _span_tex(run, base_y, body)
            counters[key] += 1
            sid = f"{key}{counters[key]}"
            pad_top = 2.2 if any(c.ch in "√∑∏∫" for c in glyphs) else 1.0
            spans.append({"id": sid, "kind": kind, "text": text,
                          "bbox": [min(c.l for c in glyphs) - 0.8, min(c.t for c in glyphs) - pad_top,
                                   max(c.r for c in glyphs) + 0.8, max(c.b for c in glyphs) + 1.0],
                          "base": base_y, "size": body})
            buf.append("{" + sid + "}")
            i = last + 1
        line_text = "".join(buf)
        if parts and parts[-1].endswith("-") and line_text[:1].islower() and len(parts[-1]) > 1 \
                and parts[-1][-2].isalpha():
            parts[-1] = parts[-1][:-1] + line_text  # undo line-break hyphenation
        else:
            parts.append(line_text)
    text = re.sub(r"[\x02\u00ad]\s*", "", " ".join(parts))  # soft hyphens left by the PDF
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+(\{s\d+\})", r"\1", text)  # footnote markers hug the preceding word
    by_id = {s["id"]: s for s in spans}
    while True:  # two math runs with nothing but a space between them are one expression
        m = re.search(r"\{(m\d+)\}\s*\{(m\d+)\}", text)
        if not m:
            break
        a, b = by_id[m.group(1)], by_id[m.group(2)]
        if abs(a["base"] - b["base"]) > 1.2 * (a["size"] or 10):
            text = text[:m.start()] + "{" + a["id"] + "}\x00{" + b["id"] + "}" + text[m.end():]
            continue
        a["bbox"] = [min(a["bbox"][0], b["bbox"][0]), min(a["bbox"][1], b["bbox"][1]),
                     max(a["bbox"][2], b["bbox"][2]), max(a["bbox"][3], b["bbox"][3])]
        a["base"] = max(a["base"], b["base"]) if a["size"] else b["base"]
        a["text"] = (a["text"] + " " + b["text"]).strip()
        spans.remove(b)
        text = text[:m.start()] + "{" + a["id"] + "}" + text[m.end():]
    return text.replace("\x00", " "), spans


def placeholders(text: str) -> list[str]:
    return sorted(m.group(0) for m in PLACEHOLDER.finditer(text))


def numeric_tokens(text: str) -> list[str]:
    return sorted(re.findall(r"\d+(?:[.,]\d+)*", text))
