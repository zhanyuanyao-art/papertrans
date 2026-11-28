# papertrans

Translate academic PDFs and scanned books into a bilingual document, from one command.

```bash
uv tool install --python 3.12 "papertrans[vlm] @ git+https://github.com/zhanyuanyao-art/papertrans"
export DEEPSEEK_API_KEY=sk-...
papertrans translate paper.pdf --pdf
```

(`[vlm]` adds the local vision parser for scans; it needs Apple Silicon. Leave it out elsewhere.)

## What it does differently

The hard part of translating a paper is not the translation, it is reading the page without
breaking formulas, tables and notes. papertrans follows three rules:

1. **What the PDF already holds exactly is preserved, not re-recognised.** In a born-digital PDF
   every formula is exact glyphs. Inline math and footnote markers are located from the PDF's own
   fonts and baselines, lifted out of the sentence as placeholders (`{m1}`), and put back as crops
   of the original glyphs. The translator never sees or touches them, and a translation is rejected
   if a placeholder is missing or duplicated.
2. **When a page must be read from pixels, a document vision model reads it whole.** Scans go
   through MinerU2.5-Pro, run locally via Docling, which keeps small tables and matrices that a
   layout pipeline drops.
3. **Recognised structure is checked, and the original image is the fallback.** A table is rebuilt
   as translated HTML only if its cells tile a clean grid and every number printed in the table
   area appears in them; otherwise the original table is shown. Handwriting is shown as a crop of
   the page, never guessed at.

Also: headings, captions, footnotes and table cells are translated; the reference list is left
alone; text inside vector figures gets a translated legend; paragraphs split across lines or pages
are rejoined before translation; a document-wide glossary keeps terminology consistent; parsing and
translation are cached on disk, so re-running a job resumes it and only pays for what is missing.

## Output

Each job directory gets:

| File | Content |
|---|---|
| `NAME.zh.html` / `.pdf` | clean translation, portrait, with a marker at every source page |
| `NAME.zh.dual.html` / `.pdf` | source and translation side by side (page image on the left for scans) |
| `NAME.zh.md` | Markdown |
| `NAME.zh.json` | every block with source, translation, bounding box and statistics |

The layout is re-typeset. The translation is not written back into the original page.

## For agents and scripts

```bash
papertrans doctor --json                     # is it installed and configured? prints no secrets
papertrans translate FILE.pdf --pdf --json   # one JSON object on stdout, progress on stderr
papertrans translate FILE.pdf --engine mock  # offline dry run, no API key, no cost
```

`--json` returns `{"ok", "job_dir", "outputs": {...paths}, "scanned", "parser", "stats"}`.
Exit codes: `0` success, `1` configuration or translation error, `2` bad usage or missing file,
`3` finished but some segments stayed untranslated (listed in `stats`, kept in the source language).

The API key is read from `DEEPSEEK_API_KEY` in the environment, `./.env`, or
`~/.config/papertrans/.env`. Any OpenAI-compatible service works through `PAPERTRANS_BASE_URL`,
`PAPERTRANS_MODEL` and `PAPERTRANS_API_KEY`.

Useful options: `--pages 1-20`, `--to ja`, `--references`, `--latex-formulas`, `--glossary terms.csv`,
`--parser layout|vlm`, `--workers 8`. See `papertrans translate --help`.

## HTTP API

```bash
papertrans serve --port 8000
curl -F file=@paper.pdf http://127.0.0.1:8000/v1/jobs          # -> {"id": ...}
curl http://127.0.0.1:8000/v1/jobs/<id>                        # status and progress
curl -o out.html "http://127.0.0.1:8000/v1/jobs/<id>/result?format=html"
```

Set `PAPERTRANS_API_TOKEN` to require a bearer token.

## Requirements and cost

- Python 3.11+. The first run downloads layout models (about 0.5 GB); the vision parser adds 2.3 GB.
- Born-digital papers parse at roughly 1.5 s per page on an M-series Mac; scans at about 10 s per
  page with the vision parser.
- `--pdf` needs Chrome, Chromium or Edge.
- Text is sent to the translation service you configure. Parsing is local.

## Known limits

- Inline math is kept as an image of the original, so it is not selectable text.
- Tables with matrices or nested structure inside cells are shown as the original image, untranslated.
- Paragraphs that are almost entirely math can still come through as flattened text.
- Handwriting is not transcribed; a vision model's reading of overstruck typewriter words can be wrong.
- Text inside raster figures is not translated.
- Tested on a handful of documents, English to Chinese. There is no automated test suite yet.

## Licence

MIT. Parsing uses Docling (MIT); the optional vision parser loads MinerU2.5-Pro weights (Apache-2.0).
