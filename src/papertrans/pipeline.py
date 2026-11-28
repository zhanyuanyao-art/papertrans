"""End-to-end job: parse -> glossary -> translate -> render. Every stage writes to the job
directory, so re-running the same job resumes where it stopped."""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import parse, render, translate


@dataclass
class Options:
    src: str = "en"
    tgt: str = "zh"
    engine: str = "deepseek"
    model: str | None = None
    pages: tuple[int, int] | None = None
    latex_formulas: bool = False  # recognise display formulas to LaTeX instead of keeping the original crop
    figure_text: bool = True
    force_ocr: bool | None = None
    parser: str = "auto"  # auto | layout | vlm (vision model; default for scans when installed)
    translate_references: bool = False
    translate_tables: bool = True
    use_glossary: bool = True
    glossary_file: Path | None = None
    dual: bool = True
    pdf: bool = False
    workers: int = 8
    chunk_pages: int = 10


Progress = Callable[[str, int, int], None]


def _write_status(job_dir: Path, **kw) -> None:
    p = job_dir / "status.json"
    cur = json.loads(p.read_text("utf-8")) if p.exists() else {}
    cur.update(kw, updated=time.time())
    p.write_text(json.dumps(cur, ensure_ascii=False), "utf-8")


def _load_glossary_csv(path: Path) -> dict[str, str]:
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if len(row) >= 2 and row[0].strip() and row[1].strip() and row[0].lower() != "source":
                out[row[0].strip()] = row[1].strip()
    return out


def run_job(pdf_path: Path, job_dir: Path, opt: Options, on_progress: Progress | None = None) -> dict:
    pdf_path, job_dir = Path(pdf_path), Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)

    def prog(stage: str, done: int, total: int) -> None:
        _write_status(job_dir, state="running", stage=stage, done=done, total=total)
        if on_progress:
            on_progress(stage, done, total)

    try:
        return _run(pdf_path, job_dir, opt, prog)
    except Exception as e:
        _write_status(job_dir, state="failed", error=f"{type(e).__name__}: {e}")
        raise


def _run(pdf_path: Path, job_dir: Path, opt: Options, prog: Progress) -> dict:
    t0 = time.time()
    # 1. parse (chunked, resumable)
    prog("parse", 0, 1)
    doc = parse.parse_pdf(pdf_path, job_dir, pages=opt.pages, latex_formulas=opt.latex_formulas, src_lang=opt.src,
                          force_ocr=opt.force_ocr, parser=opt.parser, chunk_pages=opt.chunk_pages,
                          on_progress=lambda d, t: prog("parse", d, t))
    blocks = parse.load_blocks(doc)
    if doc["scanned"]:
        blocks = parse.mark_marginalia(blocks, doc.get("page_sizes", {}))
        parse.crop_notes(blocks, doc, job_dir)
    blocks = parse.merge_fragments(blocks, doc.get("page_sizes", {}))
    parse.mark_skips(blocks, opt.translate_references)
    t_parse = time.time() - t0

    # 2. glossary
    translator = translate.make_translator(opt.engine, opt.model)
    todo = list(parse.iter_translatable(blocks))
    glossary: dict[str, str] = {}
    gfile = job_dir / "glossary.json"
    if gfile.exists():
        glossary = json.loads(gfile.read_text("utf-8"))
    elif opt.use_glossary:
        prog("glossary", 0, 1)
        glossary = translate.build_glossary(translator, [b.text for b in todo], opt.src, opt.tgt)
        if opt.engine != "mock":  # a dry run must not pin an empty glossary for the real run
            gfile.write_text(json.dumps(glossary, ensure_ascii=False, indent=1), "utf-8")
    if opt.glossary_file:
        glossary.update(_load_glossary_csv(opt.glossary_file))

    # 3. translate (cached, resumable)
    segments, prev = [], ""
    for b in todo:
        segments.append({"id": b.id, "type": b.kind, "text": b.text, "context": prev[-300:]})
        prev = b.text
    if opt.translate_tables:
        for b in blocks:
            if b.kind == "table" and not b.fallback:  # a table shown as its original image needs no cell text
                for i, c in enumerate(b.cells):
                    if not c.get("skip"):
                        segments.append({"id": f"{b.id}#c{i}", "type": "table_cell", "text": c["text"], "context": ""})
    if opt.figure_text:
        for b in blocks:
            for i, lab in enumerate(b.labels):
                segments.append({"id": f"{b.id}#l{i}", "type": "figure_label", "text": lab["text"], "context": ""})
    cache = translate.Cache(job_dir / "cache.sqlite")
    t1 = time.time()
    results, failed = translate.translate_segments(
        translator, segments, opt.src, opt.tgt, cache, glossary, workers=opt.workers,
        on_progress=lambda d, t: prog("translate", d, t))
    t_translate = time.time() - t1

    for b in blocks:
        if b.kind in parse.TRANSLATABLE:
            b.translation = results.get(b.id, "")
        elif b.kind == "table":
            for i, c in enumerate(b.cells):
                c["translation"] = results.get(f"{b.id}#c{i}", "")
        for i, lab in enumerate(b.labels):
            lab["translation"] = results.get(f"{b.id}#l{i}", "")

    doc["blocks"] = [b.to_dict() for b in blocks]
    doc["glossary"] = glossary
    doc["stats"] = {
        "blocks": len(blocks), "segments": len(segments), "translated": len(results), "failed": len(failed),
        "failed_ids": failed,
        "errors": getattr(translate.translate_segments, "last_errors", []), "source_chars": sum(len(s["text"]) for s in segments),
        "target_chars": sum(len(v) for v in results.values()),
        "parse_seconds": round(t_parse, 1), "translate_seconds": round(t_translate, 1),
        "engine": translator.name, "parser": doc.get("parser", "layout"),
        "inline_math": sum(1 for b in blocks for sp in b.spans if sp["kind"] == "math"),
        "tables": sum(1 for b in blocks if b.kind == "table"),
        "tables_as_image": sum(1 for b in blocks if b.kind == "table" and b.fallback),
        "formulas": sum(1 for b in blocks if b.kind == "formula"),
    }

    # 4. render
    prog("render", 0, 1)
    stem = pdf_path.stem
    n_pages = doc["pages"][1] - doc["pages"][0] + 1
    embed = n_pages <= 60
    outputs = {"json": str(job_dir / f"{stem}.{opt.tgt}.json")}
    Path(outputs["json"]).write_text(json.dumps(doc, ensure_ascii=False), "utf-8")
    # "html" is the default deliverable in the layout the caller asked for; both layouts are always written.
    dual_html = render.render_html(doc, job_dir, job_dir / f"{stem}.{opt.tgt}.dual.html", dual=True, embed=embed)
    mono_html = render.render_html(doc, job_dir, job_dir / f"{stem}.{opt.tgt}.html", dual=False, embed=embed)
    outputs["html"] = str(dual_html if opt.dual else mono_html)
    outputs["dual_html"], outputs["mono_html"] = str(dual_html), str(mono_html)
    outputs["md"] = str(render.render_markdown(doc, job_dir / f"{stem}.{opt.tgt}.md"))
    if opt.pdf:
        for key, src in (("pdf", mono_html), ("dual_pdf", dual_html)):
            pdf = render.html_to_pdf(src, src.with_suffix(".pdf"))
            if pdf:
                outputs[key] = str(pdf)
    doc["outputs"] = outputs
    _write_status(job_dir, state="done", stage="done", done=1, total=1, stats=doc["stats"], outputs=outputs)
    return doc
