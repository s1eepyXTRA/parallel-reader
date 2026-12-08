"""What the app learns about a book before and while it is read.

1. profile   - a quick pass over metadata, table of contents and opening pages.
2. chunks    - the whole book in ~3000-word pieces; each yields a section summary and
               glossary entries. Runs in the background and resumes after a restart.
3. synthesis - chunk summaries merged into an overall summary and style description.
4. cleaning  - the glossary is tidied and rare entries dropped, without the model. A review of
               terms by the model was tried on a real book and dropped: left free it introduced
               errors ('sequential' became 'partial'), held back it fixed nothing that mattered,
               and a wrong term spreads across the whole book. Terms are the reader's to correct.

The glossary is what keeps translations consistent: names and terms keep one rendering,
and characters' genders are recorded because Russian grammar needs them.
"""
from __future__ import annotations

import re

from functools import lru_cache

from . import llm, pdf, store

CLEAN_VERSION = 2  # raise when the cleaning rules change: existing glossaries are cleaned again
CHUNK_WORDS = 3000
MAX_GLOSSARY_IN_PROMPT = 40

_MAX_TERM_WORDS = 7
_ARTICLE = re.compile(r"^(the|a|an)\s+", re.I)
_WITH_ABBREVIATION = re.compile(r"(.+?)\s*\(([A-Za-z]{2,6})\)")
_IN_BRACKETS = re.compile(r"\s*\([^)]*\)")

_ENTRY = {
    "type": "object",
    "properties": {
        "en": {"type": "string"},
        "ru": {"type": "string"},
        "kind": {"type": "string", "enum": ["person", "place", "term"]},
        "gender": {"type": "string", "enum": ["male", "female", "plural", "unknown", "n/a"]},
        "note": {"type": "string"},
    },
    "required": ["en", "ru", "kind", "gender", "note"],
}

_PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "author": {"type": "string"},
        "genre": {"type": "string"},
        "topic": {"type": "string"},
        "style": {"type": "string"},
        "glossary": {"type": "array", "items": _ENTRY},
    },
    "required": ["title", "author", "genre", "topic", "style", "glossary"],
}

_CHUNK_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "glossary": {"type": "array", "items": _ENTRY},
    },
    "required": ["summary", "glossary"],
}

_SYNTHESIS_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}, "style": {"type": "string"}},
    "required": ["summary", "style"],
}

_GLOSSARY_RULES = (
    "Glossary rules: include proper names (people, places, organizations) and specialised terms or "
    "words used in an unusual sense in this text. Skip ordinary vocabulary. 'en' is the form in the "
    "text, 'ru' is the Russian rendering in nominative case (transliterate names by Russian "
    "conventions). For people set gender from pronouns in the text, or 'unknown' if not clear; for "
    "non-people use 'n/a'. 'note' is at most 8 Russian words. Quality over quantity: at most 15 entries."
)


def load(book_id: str) -> dict:
    return store.read_json(store.context_path(book_id)) or {
        "profile": None,
        "glossary": {},
        "chunks": [],
        "next_page": 0,
        "synthesis": None,
    }


def save(book_id: str, ctx: dict) -> None:
    store.write_json(store.context_path(book_id), ctx)


def update(book_id: str, change) -> dict:
    """Read, change and write as one step. A model call takes long, and the reader may edit the
    glossary meanwhile: results are applied to fresh data so that edit is not overwritten."""
    with store.lock:
        ctx = load(book_id)
        change(ctx)
        save(book_id, ctx)
        return ctx


def _looks_like_person(en: str, gender: str | None) -> bool:
    words = en.split()
    if not all(w[:1].isupper() for w in words):
        return False
    return gender in ("male", "female") or len(words) >= 2


def normalize_entry(entry: dict) -> list[dict]:
    """Tidy an entry from the model. 'probability mass function (pmf)' becomes two entries,
    the short one following the long one, so one concept cannot end up with two renderings."""
    en = (entry.get("en") or "").strip()
    ru = (entry.get("ru") or "").strip()
    kind = entry.get("kind", "term")
    if not ru or "$" in en or "\\" in en:
        return []
    if kind == "person" and not _looks_like_person(en, entry.get("gender")):
        kind = "term"  # the model labels plenty of plain terms ('variance') as people
    if kind != "person":
        en = _ARTICLE.sub("", en)
    if len(en) < 2 or len(en.split()) > _MAX_TERM_WORDS:
        return []
    base = {"kind": kind, "gender": entry.get("gender", "unknown"), "note": (entry.get("note") or "").strip()}
    if entry.get("alias_of"):
        base["alias_of"] = entry["alias_of"]
    match = _WITH_ABBREVIATION.fullmatch(en)
    if not match:
        return [{**base, "en": en, "ru": ru}]
    long_form, short_form = match.group(1).strip(), match.group(2)
    ru = _IN_BRACKETS.sub("", ru).strip()
    return [{**base, "en": long_form, "ru": ru},
            {**base, "en": short_form, "ru": ru, "alias_of": long_form.lower()}]


def merge_glossary(glossary: dict, entries: list[dict], removed: list[str] = ()) -> None:
    """The first rendering of a term wins, so a term stays stable across the book.
    A known gender may replace an
    unknown one. A term the reader deleted does not come back."""
    for raw in entries:
        for entry in normalize_entry(raw):
            key = entry["en"].lower()
            if key in removed:
                continue
            current = glossary.get(key)
            if current is None:
                glossary[key] = entry
                continue
            if entry.get("alias_of") and not current.get("locked"):
                current["alias_of"] = entry["alias_of"]
            if current.get("gender") == "unknown" and entry.get("gender") in ("male", "female", "plural"):
                current["gender"] = entry["gender"]


def set_term(ctx: dict, en: str, ru: str) -> None:
    """The reader's own rendering. Locked: the analysis never changes it."""
    key = en.strip().lower()
    current = ctx["glossary"].get(key) or {"en": en.strip(), "kind": "term", "gender": "n/a", "note": ""}
    current.update(ru=ru.strip(), locked=True)
    current.pop("alias_of", None)
    ctx["glossary"][key] = current
    ctx.setdefault("removed", [])
    if key in ctx["removed"]:
        ctx["removed"].remove(key)


def remove_term(ctx: dict, en: str) -> dict | None:
    key = en.strip().lower()
    entry = ctx["glossary"].pop(key, None)
    if entry is not None:
        ctx.setdefault("removed", []).append(key)
    return entry


@lru_cache(maxsize=None)
def _term_pattern(key: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(key) + r"(?:'s|’s|s|es|ed|ing)?(?!\w)", re.I)


def _matches(key: str, entry: dict, text: str) -> list:
    found = _term_pattern(key).findall(text)
    if entry.get("kind") == "person":
        # Counted by the name part seen most often, since each full name also contains its parts.
        for part in entry["en"].split():
            if len(part) >= 3 and part[0].isupper():
                by_part = re.findall(r"(?<!\w)" + re.escape(part) + r"(?!\w)", text)
                if len(by_part) > len(found):
                    found = by_part
    return found


def _not_worth_keeping(entry: dict, count: int, text: str) -> bool:
    """What a glossary cannot help with. Rare entries, such as a copyright page's editors. Names
    from code (bill_length): they are not translated at all. A single capitalised word the book also
    uses in lower case (Strong, Extreme): the entry would force one sense on every use of the word."""
    en = entry["en"]
    if count < 2 or "_" in en:
        return True
    return (entry.get("kind") == "term" and " " not in en and en[:1].isupper() and en[1:].islower()
            and bool(re.search(r"(?<![A-Za-z])" + re.escape(en.lower()) + r"(?![A-Za-z])", text)))


def clean_glossary(glossary: dict, text: str) -> dict:
    """Without the model: tidy every entry, drop what does not help, count how often each occurs."""
    cleaned: dict = {}
    for key, entry in glossary.items():
        if entry.get("locked"):
            cleaned[key] = entry
    merge_glossary(cleaned, [e for e in glossary.values() if not e.get("locked")])
    kept = {}
    for key, entry in cleaned.items():
        count = len(_matches(key, entry, text))
        if entry.get("locked") or not _not_worth_keeping(entry, count, text):
            entry["count"] = count
            if not entry.get("locked"):
                # The reader sees BART, so that stays; what it stands for is kept as a note.
                if re.fullmatch(r"[A-Z][A-Z0-9-]{1,7}", entry["en"]) and re.search(r"[А-Яа-я]", entry["ru"]):
                    entry["note"] = entry["ru"] if not entry.get("note") else entry["note"]
                    entry["ru"] = entry["en"]
                entry["ru"] = _IN_BRACKETS.sub("", entry["ru"]).strip() or entry["ru"]
            kept[key] = entry
    return kept


def term_map(glossary: dict, text: str) -> dict:
    """The glossary as it applies to a paragraph: its fingerprint. A paragraph needs attention
    only when this changes, however much the rest of the glossary does."""
    return {entry["en"].lower(): [entry["ru"], entry.get("gender", "unknown")]
            for entry in relevant_glossary(glossary, text)}


def relevant_glossary(glossary: dict, text: str, limit: int = MAX_GLOSSARY_IN_PROMPT) -> list[dict]:
    """Entries whose English form occurs in the text, allowing short English endings
    (Keepers, Morgan's). A person also matches by part of the name: 'Tobias Wren' is
    usually just 'Wren' in running text. Name parts are matched case-sensitively, so
    a surname like 'Wren' or 'Bank' does not fire on the ordinary word."""
    hits = [entry for key, entry in glossary.items() if _matches(key, entry, text)]
    hits.sort(key=lambda e: -len(e["en"]))
    return hits[:limit]


def format_glossary(entries: list[dict], with_notes: bool = True) -> str:
    """with_notes=False is for translating: the model copied explanatory notes into the text."""
    lines = []
    for entry in entries:
        line = f'- {entry["en"]} = {entry["ru"]}'
        extras = []
        if entry.get("gender") in ("male", "female", "plural"):
            extras.append({"male": "муж. род", "female": "жен. род", "plural": "мн. число"}[entry["gender"]])
        if with_notes and entry.get("note"):
            extras.append(entry["note"])
        if extras:
            line += f' ({"; ".join(extras)})'
        lines.append(line)
    return "\n".join(lines)


def build_profile(book_id: str, model: str, on_text=None) -> None:
    meta = store.get_meta(book_id)
    toc = "\n".join(f'{"  " * (lvl - 1)}{title}' for lvl, title, _ in meta.get("toc", [])[:60])
    opening = pdf.first_pages_text(book_id)
    user = (
        f"File name: {meta['filename']}\nMetadata title: {meta['title']}\n"
        f"Metadata author: {meta['author'] or 'unknown'}\nPages: {meta['page_count']}\n\n"
        f"Table of contents:\n{toc or '(none)'}\n\nOpening text:\n{opening or '(no text found)'}"
    )
    system = (
        "You prepare a brief for a translator who will translate this text from English into Russian. "
        "From the material, determine the real title and author (keep metadata if the text gives nothing "
        "better; do not invent facts), the genre, in 1-2 Russian sentences what the text is about ('topic'), "
        "and in 1 Russian sentence the style and register a translator should keep ('style'). "
        + _GLOSSARY_RULES
    )
    result = llm.chat_json(model, system, user, _PROFILE_SCHEMA, max_tokens=1500, on_text=on_text)

    def apply(ctx: dict) -> None:
        merge_glossary(ctx["glossary"], result.pop("glossary", []), ctx.get("removed", []))
        ctx["profile"] = result

    update(book_id, apply)


def analysis_done(ctx: dict, page_count: int) -> bool:
    return ctx["next_page"] >= page_count and ctx["synthesis"] is not None and ctx.get("cleaned") == CLEAN_VERSION


def analyze_next(book_id: str, model: str, on_text=None) -> None:
    """Advance the background analysis by one step."""
    ctx = load(book_id)
    meta = store.get_meta(book_id)
    if ctx["next_page"] < meta["page_count"]:
        _analyze_chunk(book_id, model, ctx, meta, on_text)
    elif ctx["synthesis"] is None:
        _synthesize(book_id, model, ctx, on_text)
    elif ctx.get("cleaned") != CLEAN_VERSION:
        _clean(book_id, meta)


def _book_text(book_id: str, meta: dict) -> str:
    return "\n".join(p["text"] for n in range(meta["page_count"])
                     for p in pdf.translatable(pdf.get_layout(book_id, n)))


def _clean(book_id: str, meta: dict) -> None:
    text = _book_text(book_id, meta)

    def apply(ctx: dict) -> None:
        glossary = clean_glossary(ctx["glossary"], text)
        for entry in glossary.values():  # an abbreviation follows its long form
            parent = glossary.get(entry.get("alias_of", ""))
            if parent and not entry.get("locked"):
                entry["ru"] = parent["ru"]
        ctx["glossary"] = glossary
        ctx["cleaned"] = CLEAN_VERSION

    update(book_id, apply)


def _analyze_chunk(book_id: str, model: str, ctx: dict, meta: dict, on_text) -> None:
    start = ctx["next_page"]
    end = start
    parts: list[str] = []
    words = 0
    while end < meta["page_count"] and words < CHUNK_WORDS:
        for para in pdf.translatable(pdf.get_layout(book_id, end)):
            parts.append(para["text"])
            words += len(para["words"])
        end += 1
    text = "\n".join(parts)

    if words >= 20:
        profile = ctx["profile"] or {}
        known = relevant_glossary(ctx["glossary"], text)
        system = (
            "You help a translator prepare to translate a book from English into Russian. "
            f"Book: {profile.get('title', meta['title'])}. {profile.get('topic', '')}\n"
            "Read this fragment. Write 'summary': 2-3 Russian sentences on what happens or what is argued, "
            "naming who is who. Then add to 'glossary' only new entries or entries that refine a person's gender. "
            + _GLOSSARY_RULES
        )
        user = f"Already known terms (reuse these renderings):\n{format_glossary(known) or '(none)'}\n\nFragment:\n{text}"
        result = llm.chat_json(model, system, user, _CHUNK_SCHEMA, max_tokens=1200, on_text=on_text)
    else:
        result = None

    def apply(fresh: dict) -> None:
        if result is not None:
            merge_glossary(fresh["glossary"], result.get("glossary", []), fresh.get("removed", []))
            fresh["chunks"].append({"start": start, "end": end - 1, "summary": result.get("summary", "")})
        fresh["next_page"] = end

    update(book_id, apply)


def _synthesize(book_id: str, model: str, ctx: dict, on_text) -> None:
    summaries = [c["summary"] for c in ctx["chunks"] if c["summary"]]
    if not summaries:
        update(book_id, lambda fresh: fresh.update(synthesis={"summary": "", "style": ""}))
        return
    # Keep the prompt inside the context window on very long books by sampling evenly.
    budget = 60
    if len(summaries) > budget:
        step = len(summaries) / budget
        summaries = [summaries[int(i * step)] for i in range(budget)]
    profile = ctx["profile"] or {}
    system = (
        "You help a translator. From section summaries of a book, write 'summary': a Russian overview "
        "in 4-6 sentences covering the main thread and key figures, and 'style': one Russian sentence "
        f"on tone and register. Book: {profile.get('title', '')}."
    )
    result = llm.chat_json(model, system, "\n".join(f"- {s}" for s in summaries), _SYNTHESIS_SCHEMA,
                           max_tokens=800, on_text=on_text)
    update(book_id, lambda fresh: fresh.update(synthesis=result))


def section_summary(ctx: dict, page: int) -> str:
    """The summary covering this page, or the closest earlier one."""
    best = ""
    for chunk in ctx["chunks"]:
        if chunk["start"] <= page:
            best = chunk["summary"] or best
        else:
            break
    return best
