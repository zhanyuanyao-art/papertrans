"""Translation layer: OpenAI-compatible chat API (DeepSeek by default), with an on-disk cache,
batched requests, a document-wide glossary and retry. Everything is resumable: a re-run only
pays for segments that are not in the cache yet.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

import httpx

LANG_NAMES = {"zh": "Simplified Chinese", "zh-TW": "Traditional Chinese", "en": "English",
              "ja": "Japanese", "ko": "Korean", "de": "German", "fr": "French", "es": "Spanish",
              "ru": "Russian"}

PRESETS = {
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-chat", "key_env": "DEEPSEEK_API_KEY"},
    "openai": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini", "key_env": "OPENAI_API_KEY"},
}

SYSTEM_PROMPT = """You are a professional translator of academic papers and scholarly books.
Translate from {src} into {tgt}.

Rules:
- Translate faithfully and completely. Never summarize, never drop a sentence, never add commentary.
- Keep unchanged: mathematical symbols and variables, LaTeX, numbers and units, citation marks such as [12] or (Smith, 2020), URLs, emails, code, and names of models, datasets and software.
- Keep people's names in the original script unless a glossary entry says otherwise.
- Follow the glossary exactly whenever a source term appears.
- The source may contain OCR or PDF-extraction noise (broken hyphenation, stray characters). Repair obvious line-break hyphenation, translate what is legible and do not invent content for unreadable fragments.
- An item may start or end mid-sentence because of a page break; translate it as is.
- Match the register of the item type: headings are short, captions and footnotes are concise.
- Tokens such as {{m1}} or {{s2}} stand for math expressions and footnote markers that were lifted out of the text. Copy every token exactly once into the translation, at the grammatically right place. Never translate, drop, duplicate, renumber or reformat a token.
- Use the target language's own punctuation. For quotations inside a translation use typographic quotes (“ ” or 「 」), never the ASCII double quote character, which would break the JSON reply.

Input is a JSON object whose "items" maps ids to {{"type", "text"}}. "context" is the preceding paragraph, for reference only: do not translate it.
Reply with one JSON object that maps every id to its translation string, and nothing else."""

GLOSSARY_PROMPT = """Extract a translation glossary from the excerpt of a scholarly document below.
Source language: {src}. Target language: {tgt}.
Pick recurring technical terms, key concepts and proper nouns whose translation must stay consistent across the whole document. Skip everyday words. At most 40 entries.
Words of one family must share one root translation (for example, if "blackmail" is 讹诈 then "blackmailer" is 讹诈者, not a different word).
For names of models, datasets, software and people that should stay untranslated, map the term to itself.
Reply with one JSON object mapping source term to target term, and nothing else."""


def load_env(path: Path | None = None) -> None:
    """Minimal .env loader (no dependency); existing environment variables win."""
    p = path or Path.cwd() / ".env"
    if not p.exists():
        return
    for line in p.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class Cache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("create table if not exists t (k text primary key, v text)")
        self._lock = threading.Lock()

    @staticmethod
    def key(*parts: str) -> str:
        return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()

    def get(self, k: str) -> str | None:
        with self._lock:
            row = self._db.execute("select v from t where k=?", (k,)).fetchone()
        return row[0] if row else None

    def put(self, k: str, v: str) -> None:
        with self._lock:
            self._db.execute("insert or replace into t values (?,?)", (k, v))
            self._db.commit()


class TranslationError(RuntimeError):
    pass


class MockTranslator:
    """Offline stand-in used to exercise the pipeline without an API key."""

    name = "mock"

    def chat_json(self, system: str, user: str) -> dict:
        data = json.loads(user)
        if "items" not in data:
            return {}
        return {k: "〔译〕" + v["text"] for k, v in data["items"].items()}

    def chat_text(self, system: str, user: str) -> str:
        return "〔译〕" + user


PLAIN_PROMPT = """You are a professional translator of academic papers and scholarly books.
Translate the user's text from {src} into {tgt}, faithfully and completely.
Keep math, numbers, citation marks, URLs and code unchanged. Tokens such as {{m1}} or {{s2}} are placeholders: copy each exactly once, unchanged, at the right place. The text may contain OCR noise: translate what is legible and do not invent content.
Glossary to follow: {glossary}
Reply with the translation only: no quotes around it, no notes, no explanations."""


class OpenAICompatTranslator:
    def __init__(self, base_url: str, model: str, api_key: str, timeout: float = 120.0, retries: int = 5):
        self.name = model
        self.model = model
        self.retries = retries
        self._client = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout,
                                    headers={"Authorization": f"Bearer {api_key}"})

    def chat_text(self, system: str, user: str) -> str:
        """Plain-text completion, used when a segment keeps breaking JSON mode."""
        body = {"model": self.model, "temperature": 0.2, "max_tokens": 8000,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = self._client.post("/chat/completions", json=body)
                r.raise_for_status()
                text = (r.json()["choices"][0]["message"]["content"] or "").strip()
                if text:
                    return text
                last = ValueError("empty response")
            except Exception as e:
                last = e
                time.sleep(2 ** attempt)
        raise TranslationError(f"plain-text translation failed: {last}")

    def chat_json(self, system: str, user: str) -> dict:
        body = {"model": self.model, "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "max_tokens": 8000,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                r = self._client.post("/chat/completions", json=body)
                if r.status_code in (401, 403):
                    raise TranslationError(f"API key rejected ({r.status_code}): {r.text[:200]}")
                if r.status_code == 402:
                    raise TranslationError(f"Insufficient balance (402): {r.text[:200]}")
                r.raise_for_status()
                choice = r.json()["choices"][0]
                content = choice["message"]["content"] or ""
                if not content.strip():
                    raise ValueError("empty response")
                if choice.get("finish_reason") == "length":
                    raise ValueError("response truncated (output token limit)")
                return json.loads(_strip_fence(content))
            except TranslationError:
                raise
            except (json.JSONDecodeError, ValueError) as e:  # malformed or empty reply: retrying rarely helps
                last = e
                if attempt >= 1:
                    break
            except Exception as e:  # network errors, 429/5xx
                last = e
                time.sleep(min(30, 2 ** attempt))
        raise TranslationError(f"translation request failed: {last}")


def _strip_fence(s: str) -> str:
    s = s.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.S)
    return m.group(1) if m else s


def make_translator(engine: str = "deepseek", model: str | None = None, base_url: str | None = None,
                    api_key: str | None = None):
    if engine == "mock":
        return MockTranslator()
    preset = PRESETS.get(engine, {})
    base_url = base_url or os.environ.get("PAPERTRANS_BASE_URL") or preset.get("base_url")
    model = model or os.environ.get("PAPERTRANS_MODEL") or preset.get("model")
    api_key = api_key or os.environ.get("PAPERTRANS_API_KEY") or os.environ.get(preset.get("key_env", ""), "")
    if not (base_url and model):
        raise TranslationError(f"unknown engine '{engine}': set PAPERTRANS_BASE_URL and PAPERTRANS_MODEL")
    if not api_key:
        raise TranslationError(
            f"no API key: put {preset.get('key_env', 'PAPERTRANS_API_KEY')}=... in a .env file or the environment")
    return OpenAICompatTranslator(base_url, model, api_key)


# ---------------------------------------------------------------- glossary

def build_glossary(translator, texts: list[str], src: str, tgt: str, max_chars: int = 6000,
                   max_chunks: int = 12, workers: int = 4) -> dict[str, str]:
    """Scan the document (sampled evenly when it is long) and merge the per-chunk glossaries."""
    if isinstance(translator, MockTranslator):
        return {}
    chunks, cur, size = [], [], 0
    for t in texts:
        if size + len(t) > max_chars and cur:
            chunks.append("\n".join(cur))
            cur, size = [], 0
        cur.append(t)
        size += len(t)
    if cur:
        chunks.append("\n".join(cur))
    if len(chunks) > max_chunks:
        step = len(chunks) / max_chunks
        chunks = [chunks[int(i * step)] for i in range(max_chunks)]
    system = GLOSSARY_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
    votes: dict[str, dict[str, int]] = {}
    order: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda c: _safe(lambda: translator.chat_json(system, c), {}), chunks))
    for res in results:
        for k, v in (res or {}).items():
            if not isinstance(k, str) or not isinstance(v, str) or not k.strip() or not v.strip():
                continue
            k = k.strip()
            if k not in votes:
                votes[k] = {}
                order.append(k)
            votes[k][v.strip()] = votes[k].get(v.strip(), 0) + 1
    merged = {k: max(votes[k].items(), key=lambda kv: kv[1])[0] for k in order}
    return _harmonise(translator, merged, src, tgt)


HARMONISE_PROMPT = """Below is a translation glossary ({src} to {tgt}) that was collected piecewise from one document, so related entries may disagree.
Make it consistent: words of one family (singular/plural, verb/noun/agent forms, a phrase and its head word) must use the same root translation; pick the choice used by most entries. Keep every source term, change only target terms that are inconsistent, and do not add entries.
Reply with one JSON object mapping source term to target term, and nothing else."""


def _harmonise(translator, glossary: dict[str, str], src: str, tgt: str) -> dict[str, str]:
    if len(glossary) < 2 or len(glossary) > 400:
        return glossary
    system = HARMONISE_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
    fixed = _safe(lambda: translator.chat_json(system, json.dumps(glossary, ensure_ascii=False)), {})
    out = dict(glossary)
    for k, v in (fixed or {}).items():
        if k in out and isinstance(v, str) and v.strip():
            out[k] = v.strip()
    return out


def _safe(fn, default):
    try:
        return fn()
    except TranslationError as e:
        if "key" in str(e).lower() or "balance" in str(e).lower():
            raise
        return default


def glossary_for(text: str, glossary: dict[str, str]) -> dict[str, str]:
    low = text.lower()
    return {k: v for k, v in glossary.items() if k.lower() in low}


# ---------------------------------------------------------------- batch translation

def translate_segments(
    translator,
    segments: list[dict],  # {"id", "type", "text", "context"?}
    src: str,
    tgt: str,
    cache: Cache,
    glossary: dict[str, str] | None = None,
    batch_chars: int = 2500,
    workers: int = 8,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Translate segments, returning ({id: translation}, [ids that failed])."""
    glossary = glossary or {}
    system = SYSTEM_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
    plain = PLAIN_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt), glossary="{glossary}")
    out: dict[str, str] = {}
    pending: list[dict] = []
    for s in segments:
        g = glossary_for(s["text"], glossary)
        s["_g"] = g
        s["_k"] = Cache.key(translator.name, src, tgt, s["type"], json.dumps(g, sort_keys=True, ensure_ascii=False), s["text"])
        hit = cache.get(s["_k"])
        if hit is not None:
            out[s["id"]] = hit
        else:
            pending.append(s)

    batches, cur, size = [], [], 0
    for s in pending:
        if cur and size + len(s["text"]) > batch_chars:
            batches.append(cur)
            cur, size = [], 0
        cur.append(s)
        size += len(s["text"])
    if cur:
        batches.append(cur)

    total = len(segments)
    done = len(out)
    failed: list[str] = []
    lock = threading.Lock()
    if on_progress:
        on_progress(done, total)

    errors: list[str] = []

    def run(batch: list[dict]) -> dict[str, str]:
        try:
            res = _translate_batch(translator, system, batch)
        except TranslationError as e:
            if _is_fatal(e):
                raise
            errors.append(str(e))
            res = {}
        missing = [s for s in batch if not res.get(s["id"])]
        if missing and len(batch) > 1:  # a bad batch must not take its neighbours down: retry one by one
            for s in missing:
                try:
                    res.update(_translate_batch(translator, system, [s]))
                except TranslationError as e:
                    if _is_fatal(e):
                        raise
                    errors.append(str(e))
        for s in batch:  # last resort: some texts keep breaking JSON mode, ask for plain text instead
            if not res.get(s["id"]):
                try:
                    cand = translator.chat_text(plain.replace(
                        "{glossary}", json.dumps(s["_g"], ensure_ascii=False) if s["_g"] else "(none)"), s["text"])
                    if _tokens_ok(s["text"], cand):
                        res[s["id"]] = cand
                    else:
                        errors.append(f"{s['id']}: placeholders not preserved")
                except TranslationError as e:
                    errors.append(str(e))
        return res

    fatal: TranslationError | None = None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(run, b): b for b in batches}
        for fut in as_completed(futures):
            batch = futures[fut]
            try:
                res = fut.result()
            except TranslationError as e:
                res = {}
                errors.append(str(e))
                if _is_fatal(e):
                    fatal = e
            with lock:
                for s in batch:
                    tr = res.get(s["id"])
                    if tr:
                        out[s["id"]] = tr
                        cache.put(s["_k"], tr)
                    else:
                        failed.append(s["id"])
                done += len(batch)
                if on_progress:
                    on_progress(done, total)
            if fatal:
                for f in futures:
                    f.cancel()
                break
    if fatal:
        raise fatal
    translate_segments.last_errors = errors[:20]
    return out, failed


def _is_fatal(e: Exception) -> bool:
    return any(w in str(e) for w in ("API key", "balance"))


def _translate_batch(translator, system: str, batch: list[dict]) -> dict[str, str]:
    local = {str(i + 1): s for i, s in enumerate(batch)}
    g: dict[str, str] = {}
    for s in batch:
        g.update(s["_g"])
    payload = {"glossary": g, "context": batch[0].get("context", ""),
               "items": {k: {"type": s["type"], "text": s["text"]} for k, s in local.items()}}
    res = translator.chat_json(system, json.dumps(payload, ensure_ascii=False))
    out = {}
    for k, s in local.items():
        v = res.get(k)
        if isinstance(v, dict):
            v = v.get("text") or v.get("translation")
        if isinstance(v, str) and v.strip() and _tokens_ok(s["text"], v):
            out[s["id"]] = v.strip()
    return out


_TOKEN = re.compile(r"\{[ms]\d+\}")


def _tokens_ok(src: str, tr: str) -> bool:
    """A translation is only accepted when it carries exactly the placeholders of its source."""
    return sorted(_TOKEN.findall(src)) == sorted(_TOKEN.findall(tr))
