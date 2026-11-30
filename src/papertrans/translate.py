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

BOOK_RULES = """
This is a book. Match its genre: scholarly prose stays precise; narrative non-fiction and fiction keep the author's voice, pace and humour, and dialogue must sound like people talking. Transliterate the names of people and places into {tgt} as the glossary gives them (use the established {tgt} name where one exists), instead of leaving them in {src}. Keep titles of works recognisable."""

SYSTEM_PROMPT = """You are a professional translator of books and academic papers.
Translate from {src} into {tgt}.

Rules:
- Translate faithfully and completely. Never summarize, never drop a sentence, never add commentary.
- Keep unchanged: mathematical symbols and variables, LaTeX, numbers and units, citation marks such as [12] or (Smith, 2020), URLs, emails, code, and names of models, datasets and software.
- Keep people's names in the original script unless a glossary entry says otherwise.
- Follow the glossary exactly whenever a source term appears.
- The source may contain OCR or PDF-extraction noise (broken hyphenation, stray characters). Repair obvious line-break hyphenation, translate what is legible and do not invent content for unreadable fragments.
- An item may start or end mid-sentence because of a page break; translate it as is.
- Match the register of the item type: headings are short, captions and footnotes are concise.
- Items of type "note" are endnotes that mostly cite sources. Leave every bibliographic reference exactly as it is in the source, untranslated: authors, titles of books, articles, periodicals, broadcasts and documents, publishers, places, dates, volume and page numbers, archive names and URLs. Translate only the author's own commentary and the connecting words around a reference ("See", "quoted in", "For more on ..."). The glossary applies to that commentary only, never inside a reference. A note that is nothing but a reference is returned unchanged, including its leading number.
- Tokens such as {{m1}} or {{s2}} stand for math expressions and footnote markers that were lifted out of the text. Copy every token exactly once into the translation, at the grammatically right place. Never translate, drop, duplicate, renumber or reformat a token.
- Use the target language's own punctuation. For quotations inside a translation use typographic quotes (“ ” or 「 」), never the ASCII double quote character, which would break the JSON reply.

Input is a JSON object whose "items" maps ids to {{"type", "text"}}. "context" is the preceding paragraph, for reference only: do not translate it.
Reply with one JSON object that maps every id to its translation string, and nothing else."""

GLOSSARY_BOOK = """
This is a book: give every person and place that appears a {tgt} name (the established one where it exists, otherwise a standard transliteration), so the same character is always called the same thing."""

GLOSSARY_PROMPT = """Extract a translation glossary from the excerpt of a document below.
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
        self.usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_prompt_tokens": 0}
        self._usage_lock = threading.Lock()

    def _count(self, data: dict) -> None:
        """Add one response's token usage, so a job can report what it actually cost."""
        u = data.get("usage") or {}
        cached = u.get("prompt_cache_hit_tokens") or (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        with self._usage_lock:
            self.usage["requests"] += 1
            self.usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
            self.usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
            self.usage["cached_prompt_tokens"] += int(cached)

    def chat_text(self, system: str, user: str) -> str:
        """Plain-text completion, used when a segment keeps breaking JSON mode."""
        body = {"model": self.model, "temperature": 0.2, "max_tokens": 8000,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = self._client.post("/chat/completions", json=body)
                r.raise_for_status()
                data = r.json()
                self._count(data)
                text = (data["choices"][0]["message"]["content"] or "").strip()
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
                data = r.json()
                self._count(data)
                choice = data["choices"][0]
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
                   max_chunks: int = 12, workers: int = 4, book: bool = False) -> dict[str, str]:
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
    if book:
        system += GLOSSARY_BOOK.format(tgt=LANG_NAMES.get(tgt, tgt))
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

_HAN_KANA_HANGUL = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def _came_back_untranslated(text: str, out: str, tgt: str) -> bool:
    """A sentence of prose returned without one character of the target script was not translated.
    (Only checkable when the target script differs from Latin.)"""
    return (tgt.split("-")[0] in ("zh", "ja", "ko") and len(text) >= 60 and not _HAN_KANA_HANGUL.search(out)
            and len(re.findall(r"[A-Za-z]{3,}", text)) >= 8)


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
    book: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """Translate segments, returning ({id: translation}, [ids that failed])."""
    glossary = glossary or {}
    system = SYSTEM_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
    if book:
        system = system.replace("- Keep people's names in the original script unless a glossary entry says otherwise.\n", "")
        system += BOOK_RULES.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
    plain = PLAIN_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt), glossary="{glossary}")
    out: dict[str, str] = {}
    pending: list[dict] = []
    for s in segments:
        g = glossary_for(s["text"], glossary)
        s["_g"] = g
        s["_k"] = Cache.key(translator.name, src, tgt, s["type"], json.dumps(g, sort_keys=True, ensure_ascii=False), s["text"])
        hit = cache.get(s["_k"])
        if hit is not None and s["type"] != "note" and _came_back_untranslated(s["text"], hit, tgt):
            second = cache.get(Cache.key("retry", s["_k"]))  # asked again once already? then that answer stands
            if second is None:
                s["_retry"] = True
                hit = None
            else:
                hit = second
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
            if res.get(s["id"]) and s["type"] != "note" and _came_back_untranslated(s["text"], res[s["id"]], tgt):
                s["_retry"] = True
                kept, res[s["id"]] = res[s["id"]], ""  # returned as it was sent: ask once more in plain text
            else:
                kept = ""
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
                if s.get("_retry"):
                    res[s["id"]] = res.get(s["id"]) or kept or s["text"]  # a second refusal is accepted as final
                    cache.put(Cache.key("retry", s["_k"]), res[s["id"]])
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


# ---------------------------------------------------------------- proofreading pass

REVIEW_PROMPT = """You are a senior editor preparing a {tgt} translation of a scholarly book or paper for publication.
The user sends JSON: {{"glossary": {{...}}, "items": {{"1": {{"source": "...", "draft": "..."}}, ...}}}}. "source" is the {src} original, "draft" a first translation.
For every item return the final {tgt} text:
- Correct mistranslations, omissions, additions, and missing or doubled characters by checking the draft against the source sentence by sentence.
- Rewrite stiff, word-for-word phrasing into natural, idiomatic, publishable {tgt}. Stay faithful: do not summarise, embellish or drop anything.
- Follow the glossary exactly. Give people and places their established {tgt} names; where none exists, transliterate the name instead of leaving it in {src}.
- Keep every number, date and unit. Bare numbers that follow punctuation (for example "。12") are note markers: keep each one as a bare number, attached to the same sentence. Never wrap a note number in braces or brackets.
- Keep placeholders such as {{m1}} or {{s2}} exactly once each. Use typographic quotation marks, never straight double quotes.
- Then read your {tgt} text on its own, as a reader who cannot see the source: every sentence must be grammatical and complete. Drafts often drop a single character or particle; restore it.
Work item by item. For each one, first write "issues": a brief list of the concrete problems you found in the draft (or "none"), then "final": the corrected text. Do not answer "none" without having compared every sentence.
Reply with one JSON object: {{"1": {{"issues": "...", "final": "..."}}, "2": {{...}}}}. No other commentary."""

REVIEW_PLAIN = """You are a senior editor preparing a {tgt} translation of a scholarly book or paper for publication.
The user sends the {src} SOURCE and a DRAFT translation. Check the draft against the source sentence by sentence: correct mistranslations, omissions and missing or doubled characters, and rewrite stiff phrasing into natural {tgt}, staying faithful. Give people and places their established {tgt} names, or transliterate them. Keep every number and note marker, and placeholders such as {{m1}} exactly once. Use typographic quotation marks. Glossary to follow: __GLOSSARY__
Reply with the final {tgt} text only: no quotes around it, no notes."""

# Third pass, for style only. Written in Chinese because it describes Chinese syntax; used when the target is Chinese.
POLISH_PROMPT_ZH = """你是资深的中文图书编辑。用户发来 JSON：{{"glossary": {{...}}, "items": {{"1": {{"source": "英文原文", "draft": "中文初译"}}, ...}}}}。
初译意思基本准确，但句子结构照搬了英文，读起来生硬。请逐条重写成地道、流畅、可以直接出版的中文。文体跟着原书走：学术著作要严谨准确；纪实和小说要保留作者的叙事语气和节奏，人物对话要像真人说话，不要书面腔。做法是：先读懂原文在说什么，再按中文的表达习惯重新组织，而不是在初译上逐词修补。
具体要求：
1. 语序：把原因、条件、时间、让步等状语提到主句前面；英文句末的补充说明，中文要放到它修饰的内容之前，或者另起一句。
2. 长句：英文一句话套多层从句的，拆成几个短句，按事情的先后或因果顺序排列，多用流水句。“的”字定语不要一连串叠加，长定语改成独立的分句。
3. 词性：英文的名词化结构改回动词或形容词（“对……的使用”改“使用……”，“……的可能性”改“可能……”）。
4. 虚词和套话：少用“被”字句，少用“其”“该”“之”“进行”“作为”“一个”“一种”“对于”“关于”“在……方面”“使得”；能省的主语和代词就省。
5. 忠实：不增加、不删减、不概括任何信息；语气和立场不变；引语必须仍是引语，用“”和‘’。
6. 原样保留：所有数字、年份；紧跟在标点后面的注号数字（如“。12”）要留在原来所依附的那句话后面，就写成裸数字，不要加花括号或方括号；{{m1}}、{{s2}} 这类占位符各出现一次；术语表里的译法；人名地名的现有译法。
7. 标题、人名清单、书目信息这类没有句子可改的条目，原样返回。
示例：
初译：由于他在担任副总统期间所获得的对于外交事务的广泛经验，他被认为是一个能够对苏联的行为进行有效遏制的候选人。
改写：他当副总统时积累了丰富的外交经验，人们因此认为，这位候选人能有效遏制苏联。
初译：这一决定的作出是在没有与其盟友进行任何协商的情况下进行的，这使得该国在国际上的信誉受到了严重的损害。
改写：这项决定事先没有同任何盟友商量，该国的国际信誉因此严重受损。
只输出一个 JSON 对象，键与输入相同，值为改写后的中文：{{"1": "...", "2": "..."}}。不要输出任何说明。"""

POLISH_PLAIN_ZH = """你是资深的中文图书编辑。用户发来英文 SOURCE 和中文 DRAFT。初译意思基本准确，但句子结构照搬英文。请先读懂原文，再按中文表达习惯重写：状语前置，长句拆成短句，名词化结构改回动词，少用“被”“其”“该”“进行”“作为”。不增不减信息；数字、标点后的注号数字、{{m1}} 这类占位符、人名和术语译法全部保留；引号用“”。术语表：__GLOSSARY__
只输出改写后的中文，不要引号，不要说明。"""

_DIGITS = re.compile(r"\d+")


def _review_ok(draft: str, final: str) -> bool:
    """An edit may reword, but must keep placeholders and numbers and stay about the same length."""
    if not final.strip() or not _tokens_ok(draft, final):
        return False
    if sorted(_DIGITS.findall(draft)) != sorted(_DIGITS.findall(final)):
        return False
    return 0.6 <= len(final) / max(1, len(draft)) <= 1.6


def review_segments(translator, items: list[dict], src: str, tgt: str, cache: "Cache", glossary: dict[str, str],
                    workers: int = 8, batch_chars: int = 1800, on_progress=None,
                    mode: str = "proofread") -> tuple[dict[str, str], dict]:
    """Second pass over finished translations. `items`: {"id", "text", "draft"}. Returns changed texts and counts."""
    stats = {"reviewed": 0, "changed": 0, "rejected": 0, "errors": 0}
    if isinstance(translator, MockTranslator) or not items:
        return {}, stats
    if mode == "polish":
        if not tgt.startswith("zh"):
            return {}, stats  # the style rules are language-specific; only Chinese is written so far
        system, plain, tag = POLISH_PROMPT_ZH.format(), POLISH_PLAIN_ZH.format(), "polish-1"
    else:
        system = REVIEW_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
        plain = REVIEW_PLAIN.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
        tag = "review-2"
    out: dict[str, str] = {}
    pending = []
    for it in items:
        it["_g"] = glossary_for(it["text"], glossary)
        it["_k"] = Cache.key(tag, translator.name, src, tgt, json.dumps(it["_g"], sort_keys=True, ensure_ascii=False),
                             it["text"], it["draft"])
        hit = cache.get(it["_k"])
        if hit is not None:
            out[it["id"]] = hit
        else:
            pending.append(it)
    batches, cur, size = [], [], 0
    for it in pending:
        if cur and size + len(it["text"]) > batch_chars:
            batches.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += len(it["text"])
    if cur:
        batches.append(cur)
    lock = threading.Lock()
    done = len(out)
    if on_progress:
        on_progress(done, len(items))

    def ask(batch: list[dict]) -> dict:
        g: dict[str, str] = {}
        for it in batch:
            g.update(it["_g"])
        payload = {"glossary": g, "items": {str(i + 1): {"source": it["text"], "draft": it["draft"]}
                                            for i, it in enumerate(batch)}}
        res = translator.chat_json(system, json.dumps(payload, ensure_ascii=False))
        return {it["id"]: res.get(str(i + 1)) for i, it in enumerate(batch)}

    def run(batch: list[dict]) -> dict[str, str]:
        got: dict = {}
        try:
            got = ask(batch)
        except TranslationError as e:
            if _is_fatal(e):
                raise
            for it in batch if len(batch) > 1 else []:  # one bad item must not cost the whole batch
                try:
                    got.update(ask([it]))
                except TranslationError as e2:
                    if _is_fatal(e2):
                        raise
        res = {}
        for it in batch:
            v = got.get(it["id"])
            if isinstance(v, dict):
                v = v.get("final") or v.get("text")
            if not isinstance(v, str):  # JSON mode keeps failing on some texts: ask for plain text instead
                try:
                    v = translator.chat_text(
                        plain.replace("__GLOSSARY__", json.dumps(it["_g"], ensure_ascii=False) if it["_g"] else "(none)"),
                        f"SOURCE:\n{it['text']}\n\nDRAFT:\n{it['draft']}")
                except TranslationError:
                    v = None
            if not isinstance(v, str):
                with lock:
                    stats["errors"] += 1
                continue
            v = v.strip()
            if _review_ok(it["draft"], v):
                res[it["id"]] = v
                cache.put(it["_k"], v)
            else:
                with lock:
                    stats["rejected"] += 1
                cache.put(it["_k"], it["draft"])  # checked and declined: keep the draft, do not ask again
                res[it["id"]] = it["draft"]
        return res

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(run, b) for b in batches]):
            res = fut.result()
            out.update(res)
            done += len(res)
            if on_progress:
                on_progress(min(done, len(items)), len(items))
    drafts = {it["id"]: it["draft"] for it in items}
    stats["reviewed"] = len(out)
    changed = {k: v for k, v in out.items() if v != drafts[k]}
    stats["changed"] = len(changed)
    return changed, stats


# ---------------------------------------------------------------- endnotes

NOTE_PROMPT = """You prepare the endnotes of a scholarly book for a {tgt} edition. The user sends JSON {{"items": {{"1": "note text", ...}}}}.
Endnotes mostly cite sources. A reader must be able to look the sources up, so every bibliographic reference stays EXACTLY as printed, in {src}: author names, titles (books, articles, periodicals, films, broadcasts, documents), publishers, places, dates, volume/issue/page numbers, archive and collection names, URLs, and abbreviations such as Ibid. Do not translate, transliterate, reorder or re-punctuate any part of a reference.
Translate into {tgt} only (a) the author's own commentary sentences and (b) short connecting words around a reference such as "See", "See also", "quoted in", "cited in", "For more on X, see".
Keep the note's leading number. If a note contains nothing but references, return it unchanged, character for character.
Examples ({src} to Simplified Chinese):
"12 John Smith, The Long Peace (London: Harbour Press, 1999), 45-47." -> "12 John Smith, The Long Peace (London: Harbour Press, 1999), 45-47."
"13 See Mary Jones, 'Signals and Noise', Journal of Strategy, 4:2 (1988), 10." -> "13 参见 Mary Jones, 'Signals and Noise', Journal of Strategy, 4:2 (1988), 10."
"14 The minister later denied this. See Smith, The Long Peace, 50." -> "14 这位部长后来否认了这一点。参见 Smith, The Long Peace, 50."
Reply with one JSON object mapping each key to the resulting note text, and nothing else."""

_NOTE_PAREN = re.compile(r"\(([^()]*\d{4}[^()]*)\)")
_NOTE_TITLE = re.compile(r"'([^']{12,}?)'(?=[,.;:\s)]|$)")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]{3,}")


def _note_ok(src: str, out: str) -> bool:
    """Accept a note only if its references survived verbatim; otherwise the caller keeps the source."""
    lead = re.match(r"\s*(\d{1,3})", src)
    if lead and not out.lstrip().startswith(lead.group(1)):
        return False
    for m in _NOTE_PAREN.findall(src) + _NOTE_TITLE.findall(src):
        if m not in out:
            return False
    words = _LATIN_WORD.findall(src)
    kept = sum(1 for w in words if w in out)
    return not words or kept >= 0.55 * len(words)  # a note is mostly references: most Latin words must remain


def translate_notes(translator, items: list[dict], src: str, tgt: str, cache: "Cache", workers: int = 8,
                    batch_chars: int = 2400, on_progress=None) -> tuple[dict[str, str], dict]:
    """Endnotes: citations stay in the source language, only commentary is translated. `items`: {"id", "text"}."""
    stats = {"notes": len(items), "kept_source": 0, "translated": 0}
    out: dict[str, str] = {}
    if isinstance(translator, MockTranslator) or not items:
        return {it["id"]: it["text"] for it in items}, stats
    system = NOTE_PROMPT.format(src=LANG_NAMES.get(src, src), tgt=LANG_NAMES.get(tgt, tgt))
    pending = []
    for it in items:
        it["_k"] = Cache.key("note-2", translator.name, src, tgt, it["text"])
        hit = cache.get(it["_k"])
        if hit is not None:
            out[it["id"]] = hit
        else:
            pending.append(it)
    batches, cur, size = [], [], 0
    for it in pending:
        if cur and (size + len(it["text"]) > batch_chars or len(cur) >= 12):
            batches.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += len(it["text"])
    if cur:
        batches.append(cur)

    def run(batch: list[dict]) -> dict[str, str]:
        try:
            res = translator.chat_json(system, json.dumps({"items": {str(i + 1): it["text"] for i, it in enumerate(batch)}},
                                                          ensure_ascii=False))
        except TranslationError as e:
            if _is_fatal(e):
                raise
            res = {}
        got = {}
        for i, it in enumerate(batch):
            v = res.get(str(i + 1))
            v = v.strip() if isinstance(v, str) else ""
            got[it["id"]] = v if v and _note_ok(it["text"], v) else it["text"]
            cache.put(it["_k"], got[it["id"]])
        return got

    done = len(out)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(run, b) for b in batches]):
            res = fut.result()
            out.update(res)
            done += len(res)
            if on_progress:
                on_progress(done, len(items))
    src_of = {it["id"]: it["text"] for it in items}
    stats["kept_source"] = sum(1 for k, v in out.items() if v == src_of[k])
    stats["translated"] = len(out) - stats["kept_source"]
    return out, stats
