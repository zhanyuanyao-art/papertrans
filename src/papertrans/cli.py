"""Command line interface.

Designed to be driven by scripts and coding agents as well as people: `--json` prints exactly one
JSON object on stdout (progress goes to stderr), exit codes are stable, and `papertrans doctor`
reports what is configured without printing any secret.

Exit codes: 0 success, 1 configuration or translation error, 2 bad usage or missing file,
3 finished but some segments could not be translated (they are kept in the source language).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import warnings
from pathlib import Path


def _pages(s: str | None) -> tuple[int, int] | None:
    if not s:
        return None
    a, _, b = s.partition("-")
    return (int(a), int(b or a))


def _quiet() -> None:
    """Parsing libraries are chatty; keep stderr for our own progress lines."""
    import logging

    warnings.filterwarnings("ignore")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    for name in ("docling", "docling_core", "transformers", "httpx", "RapidOCR", "torch"):
        logging.getLogger(name).setLevel(logging.ERROR)


def _load_env() -> None:
    from . import translate

    translate.load_env()  # ./.env
    translate.load_env(Path.home() / ".config" / "papertrans" / ".env")


def build_parser() -> argparse.ArgumentParser:
    from . import __version__

    ap = argparse.ArgumentParser(
        prog="papertrans",
        description="Translate academic PDFs and scanned books into a bilingual document.",
        epilog="Set DEEPSEEK_API_KEY (environment, ./.env or ~/.config/papertrans/.env). "
               "Run `papertrans doctor` to check the setup.")
    ap.add_argument("--version", action="version", version=f"papertrans {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("translate", help="translate one PDF or EPUB")
    t.add_argument("pdf", type=Path)
    t.add_argument("-o", "--out", type=Path, help="output directory (default: <pdf name>.papertrans next to the PDF)")
    t.add_argument("--from", dest="src", default="en", help="source language code (default: en)")
    t.add_argument("--to", dest="tgt", default="zh", help="target language code (default: zh)")
    t.add_argument("--engine", default="deepseek",
                   help="deepseek | openai | mock (offline dry run) | any name with PAPERTRANS_BASE_URL set")
    t.add_argument("--model", help="model name override")
    t.add_argument("--pages", help="page range, e.g. 1-20")
    t.add_argument("--parser", choices=["auto", "layout", "vlm"], default="auto",
                   help="vlm = local vision model, best for scans (needs papertrans[vlm]); auto uses it for scans")
    t.add_argument("--ocr", choices=["auto", "on", "off"], default="auto", help="treat the PDF as scanned")
    t.add_argument("--latex-formulas", action="store_true",
                   help="recognise display formulas to LaTeX (slower); default keeps the original as an image")
    t.add_argument("--references", action="store_true", help="also translate the reference list")
    t.add_argument("--no-tables", action="store_true", help="leave table cells untranslated")
    t.add_argument("--no-figure-text", action="store_true", help="skip the translated legend of text inside figures")
    t.add_argument("--no-glossary", action="store_true", help="skip the document-wide glossary pass")
    t.add_argument("--glossary", type=Path, help="CSV with source,target columns; overrides the automatic glossary")
    t.add_argument("--title", help="title of the work, when the PDF's first heading is not the title")
    t.add_argument("--author", help="author line for the title page and e-book metadata")
    t.add_argument("--proofread", action="store_true",
                   help="second pass: check every translation against its source and polish it (about doubles the cost)")
    t.add_argument("--polish", action="store_true",
                   help="third pass: rewrite stiff sentences into natural target-language syntax (Chinese only for now)")
    t.add_argument("--mono", action="store_true", help="make the translation-only layout the default HTML")
    t.add_argument("--pdf", dest="to_pdf", action="store_true", help="also write PDFs (needs Chrome, Chromium or Edge)")
    t.add_argument("--workers", type=int, default=8, help="parallel translation requests (default: 8)")
    t.add_argument("--json", dest="as_json", action="store_true", help="print one JSON result object on stdout")

    d = sub.add_parser("doctor", help="check the installation and configuration")
    d.add_argument("--json", dest="as_json", action="store_true")

    s = sub.add_parser("serve", help="run the HTTP API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--data", type=Path, default=Path("papertrans-jobs"))
    return ap


def doctor(as_json: bool) -> int:
    from . import __version__, parse, render, translate

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"check": name, "ok": bool(ok), "required": required, "detail": detail})

    add("python", sys.version_info >= (3, 11), platform.python_version())
    try:
        import docling  # noqa: F401
        add("parser (docling)", True, "installed")
    except Exception as e:
        add("parser (docling)", False, f"import failed: {e}")
    keys = [k for k in ("DEEPSEEK_API_KEY", "PAPERTRANS_API_KEY", "OPENAI_API_KEY") if os.environ.get(k)]
    add("translation API key", bool(keys), f"found {', '.join(keys)}" if keys else
        "none set: export DEEPSEEK_API_KEY=... or put it in ./.env or ~/.config/papertrans/.env")
    if platform.system() == "Darwin":
        try:
            import ocrmac  # noqa: F401
            add("OCR for scans", True, "Apple Vision (ocrmac)", required=False)
        except Exception:
            add("OCR for scans", False, "ocrmac missing", required=False)
    else:
        add("OCR for scans", True, "Docling default OCR engine", required=False)
    add("vision parser for scans", parse.vlm_available(),
        f"{parse.VLM_PRESET} via MLX" if parse.vlm_available() else
        "optional: install papertrans[vlm] on Apple Silicon for better tables and matrices on scans", required=False)
    chrome = render.find_chrome()
    add("PDF output", bool(chrome), chrome or "optional: install Chrome/Chromium/Edge to use --pdf", required=False)
    ok = all(c["ok"] for c in checks if c["required"])
    if as_json:
        print(json.dumps({"ok": ok, "version": __version__, "checks": checks}, ensure_ascii=False))
    else:
        print(f"papertrans {__version__}")
        for c in checks:
            mark = "ok  " if c["ok"] else ("FAIL" if c["required"] else "--  ")
            print(f"  [{mark}] {c['check']}: {c['detail']}")
        print("ready" if ok else "not ready: fix the FAIL lines above")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    _quiet()
    _load_env()

    if a.cmd == "doctor":
        return doctor(a.as_json)

    if a.cmd == "serve":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(a.data), host=a.host, port=a.port)
        return 0

    from . import translate
    from .pipeline import Options, run_job

    def fail(code: int, msg: str) -> int:
        if a.as_json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return code

    if not a.pdf.is_file():
        return fail(2, f"file not found: {a.pdf}")
    job_dir = a.out or a.pdf.with_suffix(".papertrans")
    opt = Options(src=a.src, tgt=a.tgt, engine=a.engine, model=a.model, pages=_pages(a.pages),
                  latex_formulas=a.latex_formulas, force_ocr={"auto": None, "on": True, "off": False}[a.ocr],
                  parser=a.parser, translate_references=a.references, translate_tables=not a.no_tables,
                  figure_text=not a.no_figure_text, use_glossary=not a.no_glossary, glossary_file=a.glossary,
                  title=a.title, author=a.author, proofread=a.proofread, polish=a.polish, dual=not a.mono, pdf=a.to_pdf, workers=a.workers)
    last = {"stage": "", "pct": -1}
    tty = sys.stderr.isatty()

    def prog(stage: str, done: int, total: int) -> None:
        pct = int(100 * done / total) if total else 0
        if tty:
            if stage != last["stage"] and last["stage"]:
                print(file=sys.stderr)
            print(f"\r[{stage}] {done}/{total}", end="", file=sys.stderr, flush=True)
        elif stage != last["stage"] or pct >= last["pct"] + 25:
            print(f"[{stage}] {done}/{total}", file=sys.stderr, flush=True)
            last["pct"] = pct if stage == last["stage"] else 0
        last["stage"] = stage

    try:
        doc = run_job(a.pdf, job_dir, opt, prog)
    except translate.TranslationError as e:
        if tty:
            print(file=sys.stderr)
        return fail(1, str(e))
    except RuntimeError as e:
        return fail(1, str(e))
    if tty:
        print(file=sys.stderr)
    st = doc["stats"]
    if a.as_json:
        print(json.dumps({"ok": st["failed"] == 0, "job_dir": str(job_dir), "outputs": doc["outputs"],
                          "scanned": doc["scanned"], "parser": doc.get("parser"), "pages": doc["pages"],
                          "stats": {k: v for k, v in st.items() if k != "failed_ids"}}, ensure_ascii=False))
    else:
        print(f"done: {st['translated']}/{st['segments']} segments translated, {st['failed']} failed; "
              f"parse {st['parse_seconds']}s, translate {st['translate_seconds']}s"
              f"{' (scanned)' if doc['scanned'] else ''}")
        for k, v in doc["outputs"].items():
            print(f"  {k}: {v}")
    return 0 if not st["failed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
