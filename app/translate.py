"""Context-aware paragraph translation and word alignment."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from . import chat, context, llm

_TOKEN_RE = re.compile(r"\w+(?:[-'’]\w+)*|\s+|[^\w\s]")
_WORD_RE = re.compile(r"\w")

PREVIOUS_CONTEXT_CHARS = 700
ANSWER_PAGE_CHARS = 18000  # the page being read and the pages around it (engine.ASK_PAGES_*)
ANSWER_EXCERPT_CHARS = 1000
ANSWER_SELECTION_CHARS = 2000

_LATEX_SPAN = re.compile(r"\$([^$\n]{1,80})\$")
_LATEX_INNER = re.compile(r"[A-Za-z\\{}^_()+\-=,.:\s\d|]*[A-Za-z\\][A-Za-z\\{}^_()+\-=,.:\s\d|]*")
_LATEX_HAT = re.compile(r"\\hat\{(\w)\}")
_LATEX_NAME = re.compile(r"\\([A-Za-z]+)")
_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π",
    "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ", "phi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω", "sim": "∼", "mid": "∣", "approx": "≈", "propto": "∝",
    "sum": "∑", "int": "∫", "infty": "∞", "cdot": "·", "times": "×", "leq": "≤", "geq": "≥",
    "mathcal": "", "mathbf": "", "mathrm": "", "text": "",
}


def tokenize(text: str) -> list[dict]:
    """Split into display tokens. Word tokens get a running index 'i'; others do not."""
    tokens = []
    index = 0
    for piece in _TOKEN_RE.findall(text):
        if _WORD_RE.search(piece):
            tokens.append({"t": piece, "i": index})
            index += 1
        else:
            tokens.append({"t": piece})
    return tokens


def _book_brief(ctx: dict, meta: dict, page: int) -> str:
    profile = ctx.get("profile") or {}
    synthesis = ctx.get("synthesis") or {}
    lines = [f"Book: {profile.get('title') or meta['title']}"]
    if profile.get("author"):
        lines.append(f"Author: {profile['author']}")
    if profile.get("genre"):
        lines.append(f"Genre: {profile['genre']}")
    about = synthesis.get("summary") or profile.get("topic")
    if about:
        lines.append(f"About: {about}")
    style = synthesis.get("style") or profile.get("style")
    if style:
        lines.append(f"Style to keep: {style}")
    section = context.section_summary(ctx, page)
    if section:
        lines.append(f"This part of the book: {section}")
    return "\n".join(lines)


_CODE_TOKEN = re.compile(r"(?<![\w.])(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*(?:\(\))?|(?<![\w.])[A-Za-z]\w*_\w*(?:\(\))?|(?<![\w.])[A-Za-z_]\w*\(\)")
_TRIM_CODE = ".,;:!?\"“”«»'’"
_PLACEHOLDER = "⟦{}⟧"
_PLACEHOLDER_RE = re.compile(r"⟦\s*(\d+)\s*⟧")


def mask_code(text: str, code_words=()) -> tuple[str, list[str]]:
    """Replace code inside a sentence with placeholders the model has no reason to touch."""
    found = {w.strip(_TRIM_CODE) for w in code_words}
    found.update(m.group(0) for m in _CODE_TOKEN.finditer(text))
    found = sorted((w for w in found if len(w) >= 2 and re.search(r"[A-Za-z]", w)), key=len, reverse=True)
    kept: list[str] = []
    for word in found:
        pattern = r"(?<![\w.])" + re.escape(word) + r"(?![\w])"
        if re.search(pattern, text):
            text = re.sub(pattern, lambda _m, n=len(kept): _PLACEHOLDER.format(n), text)
            kept.append(word)
    return text, kept


def _stem(word: str) -> str:
    word = word.lower().replace("ё", "е")
    return word[:max(4, len(word) - 3)]


def wording_present(text: str, wording: str) -> bool:
    """Whether a term's wording appears in a text, in any Russian case."""
    low = text.lower().replace("ё", "е")
    return all(_stem(w) in low for w in re.findall(r"[\w-]{4,}", wording)) if re.search(r"[\w-]{4,}", wording) else wording.lower() in low


def _changed_words(before: str, after: str) -> int:
    a, b = before.split(), after.split()
    same = sum(block.size for block in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    return max(len(a), len(b)) - same


def edit_terms(text: str, changes: list[tuple[str, str | None, str]], model: str) -> str | None:
    """Change only the wording of terms in a finished translation, so the rest of it stays as it was.
    changes: (English term, wording now in the text or None, wording wanted). Returns None if the
    result does not hold up: the term is missing, or more than the term has changed."""
    lines = "\n".join(f"- {en}: " + (f"«{old}» заменить на «{new}»" if old else f"использовать «{new}»")
                      for en, old, new in changes)
    system = (
        "You edit a Russian text. Change only the wording of the listed terms, declining them as Russian grammar "
        "requires and agreeing the words right next to them. Keep every other word, the word order and the "
        "punctuation exactly as they are. Do not rephrase, explain or add anything. Output only the text."
    )
    output = _strip_markup(llm.chat(model, system, f"Terms:\n{lines}\n\nText:\n{text}",
                                    max_tokens=len(text) // 2 + 150, temperature=0.0)).strip()
    if not output or not all(wording_present(output, new) for _, _, new in changes):
        return None
    allowed = sum(len(new.split()) + len((old or "").split()) + 2 for _, old, new in changes) + 2
    return output if _changed_words(text, output) <= allowed else None


def update_terms(text: str, old_map: dict | None, new_map: dict, model: str) -> str | None:
    """Bring a translation in line with the glossary at the least cost: nothing if the wording is
    already there, a small edit if not. None means it needs translating anew."""
    old_map = old_map or {}
    for key, (_, gender) in new_map.items():
        # A person's gender runs through verbs all over the sentence: no small edit can fix that.
        if gender in ("male", "female") and old_map.get(key, [None, None])[1] != gender:
            return None
    changes = []
    for key, (wording, _) in new_map.items():
        before = old_map.get(key, [None])[0]
        if before == wording or wording_present(text, wording):
            continue
        changes.append((key, before, wording))
    return edit_terms(text, changes, model) if changes else text


def enforce_terms(text: str, source: str, glossary: dict, model: str) -> str:
    """The reader's own terms are not a suggestion. On failure the translation is kept and the
    paragraph shows up in the next check, rather than being lost."""
    changes = [(e["en"], None, e["ru"]) for e in context.relevant_glossary(glossary, source)
               if e.get("locked") and not wording_present(text, e["ru"])]
    return (edit_terms(text, changes, model) or text) if changes else text


def unmask_code(text: str, kept: list[str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: kept[int(m.group(1))] if int(m.group(1)) < len(kept) else "", text)


_TRANSLIT = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и", "j": "дж",
    "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т",
    "u": "у", "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з",
}
_NAME_WORD = re.compile(r"(?<![\w.])[A-Z][a-z]{3,}(?![\w])")
_RU_WORD = re.compile(r"[\w-]+")
_RU_VOWELS = set("аеёиоуыэюяйьъ")
_DIGRAPHS = (("sch", "ш"), ("ch", "ч"), ("sh", "ш"), ("ph", "ф"), ("th", "т"), ("ck", "к"))
# Capitalised in running text without being names; each would cost a pointless second translation.
_NOT_NAMES = {
    "figure", "figures", "table", "tables", "chapter", "chapters", "section", "sections", "code", "equation",
    "part", "page", "pages", "appendix", "example", "note", "python", "english", "american", "european",
    "january", "february", "march", "april", "june", "july", "august", "september", "october", "november",
    "december", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
}
# Adjectives and plurals from names translate into other words: Euclidean, Bayesian, Gaussians.
_NOT_NAME_ENDING = re.compile(r"(ian|ean|ians|eans|ist|ists|ic|ical|al|ous|ive|ing|ed|s)$")
MAX_LENGTH_RATIO = 3  # Russian runs longer, but this much longer means a retelling, not a translation


def _consonants(word: str) -> str:
    return "".join(ch for ch in word if ch not in _RU_VOWELS)


def _is_subsequence(short: str, long: str) -> bool:
    letters = iter(long)
    return all(ch in letters for ch in short)


def _sounds_present(name: str, words: list[str]) -> bool:
    """By consonants, which survive both spelling and Russian endings: Romina is рмн, and "Родину"
    is рдн however close it looks by letters, while Cohen кхн and "Коэна" кн are the same name."""
    latin = name.lower()
    sounds = latin
    for letters, sound in _DIGRAPHS:
        sounds = sounds.replace(letters, sound)
    spoken = _consonants("".join(_TRANSLIT.get(ch, ch) for ch in sounds))
    for word in words:
        if word == latin:
            return True
        heard = _consonants(word)
        short, long = sorted((spoken, heard), key=len)
        if len(short) >= 2 and len(long) - len(short) <= 3 and short[0] == long[0] and _is_subsequence(short, long):
            return True
    return False


def lost_names(source: str, result: str, glossary: dict, vocabulary=frozenset()) -> dict[str, str]:
    """Names from the source that seem missing from the translation (Romina became "Родину"), each
    with the form to use if the model cannot be persuaded. Sentence starts are skipped, as a capital
    there says nothing."""
    words = [w.lower() for w in _RU_WORD.findall(result)]
    known = {part.lower() for entry in glossary.values() if entry.get("kind") != "person" for part in entry["en"].split()}
    lost: dict[str, str] = {}
    expected = {}
    for entry in context.relevant_glossary(glossary, source):
        if entry.get("kind") == "person" and len(entry["en"].split()) == len(entry["ru"].split()):
            expected.update(zip(entry["en"].split(), entry["ru"].split()))
    for en, ru in expected.items():
        if en in source and not any(w.startswith(ru.lower()[:max(3, len(ru) - 2)]) for w in words):
            lost[en] = ru
    for match in _NAME_WORD.finditer(source):
        name = match.group(0)
        before = source[:match.start()].rstrip()
        sentence_start = not before or before[-1] in ".!?:;\"“”—•"
        after = source[match.end():].lstrip()
        in_title = after[:1].isupper()  # Highest Density Interval; of a person's two names the last is checked
        if (sentence_start or in_title or name.lower() in known or name.lower() in _NOT_NAMES or name in expected
                or name.lower() in vocabulary or _NOT_NAME_ENDING.search(name)
                or name.lower() in source.replace(name, "")):
            continue
        if not _sounds_present(name, words):
            lost[name] = name  # kept as written: the model turned it into an ordinary word
    return lost


def _retelling(source: str, output: str) -> bool:
    """On a short fragment the model may write about the book instead of translating."""
    return len(output) > max(160, len(source) * MAX_LENGTH_RATIO)


def translate_paragraph(text: str, ctx: dict, meta: dict, page: int, previous: tuple[str, str] | None,
                        model: str, on_text=None, code_words=(), vocabulary=frozenset()) -> str:
    masked, kept = mask_code(text, code_words)
    show = (lambda t: on_text(unmask_code(t, kept))) if on_text else None
    glossary = ctx.get("glossary", {})
    output = _translate_once(masked, ctx, meta, page, previous, model, show, kept)
    name_markers: dict[int, str] = {}
    missing = [n for n in range(len(kept)) if _PLACEHOLDER.format(n) not in output]
    lost = lost_names(masked, unmask_code(output, kept), glossary, vocabulary)
    retold = _retelling(masked, output)
    if missing or lost or retold:
        notes = []
        if retold:
            notes.append("Translate only the given words, even if they are a fragment. Do not explain or add anything.")
        if missing and not lost:
            notes.append("Keep these markers exactly as written: " + " ".join(_PLACEHOLDER.format(n) for n in missing))
        # Asking does not help: the model wrote "Родину" for Romina even when told not to.
        # A marker cannot be turned into another word.
        for name, form in lost.items():
            pattern = r"(?<!\w)" + re.escape(name) + r"(?!\w)"
            masked = re.sub(pattern, lambda _m, n=len(kept): _PLACEHOLDER.format(n), masked)
            name_markers[len(kept)] = _spoken(name) if form == name else form
            kept.append(form)
        if lost:
            missing = [n for n in range(len(kept)) if _PLACEHOLDER.format(n) not in output]
            notes.append("Keep these markers exactly as written: " + " ".join(_PLACEHOLDER.format(n) for n in missing))
        output = _translate_once(masked, ctx, meta, page, previous, model, show, kept, retry_note=" ".join(notes))
        if name_markers:
            output = _fill_names(output, name_markers, model)
    return unmask_code(output, kept)


def _spoken(name: str) -> str:
    sounds = name.lower()
    for letters, sound in _DIGRAPHS:
        sounds = sounds.replace(letters, sound)
    return "".join(_TRANSLIT.get(ch, ch) for ch in sounds).capitalize()


def _fill_names(text: str, markers: dict[int, str], model: str) -> str:
    """Put protected names into the sentence in Russian and in the right case. The marker cannot
    become an ordinary word, as "Родину" did for Romina. If this fails, the original spelling stays."""
    wanted = {n: name for n, name in markers.items() if _PLACEHOLDER.format(n) in text}
    if not wanted:
        return text
    lines = "\n".join(f"{_PLACEHOLDER.format(n)} = {name}" for n, name in wanted.items())
    system = (
        "You complete a Russian text. Replace each listed marker with the given name, declined as Russian grammar "
        "requires in that place. Other markers like ⟦0⟧ stay exactly as they are. Change nothing else. "
        "Output only the text."
    )
    output = llm.chat(model, system, f"Names:\n{lines}\n\nText:\n{text}", max_tokens=len(text) // 2 + 100, temperature=0.0).strip()
    if any(_PLACEHOLDER.format(n) in output for n in wanted):
        return text
    words = [w.lower() for w in _RU_WORD.findall(output)]
    if not all(any(w.startswith(name.lower()[:3]) for w in words) for name in wanted.values()):
        return text
    return output if _changed_words(text, output) <= len(wanted) * 3 + 2 else text


def _translate_once(text: str, ctx: dict, meta: dict, page: int, previous, model: str, on_text, kept: list[str],
                    retry_note: str = "") -> str:
    system = (
        "You are a professional literary and technical translator from English into Russian. "
        "Render the meaning naturally, as a skilled Russian translator would, not word for word. "
        "Use the book context to resolve ambiguous words and pronouns and the correct gender of verbs. "
        "Follow the glossary exactly, declining the terms as Russian grammar requires, unless a word "
        "is clearly used in another sense here (a glossary 'bank' as a company does not apply to a river bank). "
        "The paragraph may start or end mid-sentence because of a page break: translate only what is "
        "given and do not complete it. The glossary gives wordings only: add no explanations or brackets "
        "that are not in the paragraph. Leave code, formulas and reference numbers unchanged. "
        "Keep math symbols such as θ or α exactly as written, never as LaTeX or with $ signs. "
        "Markers like ⟦0⟧ stand for code: keep each one exactly once, untranslated, where it belongs in the sentence. "
        "Output only the Russian translation, with no notes.\n\n" + _book_brief(ctx, meta, page)
    )
    if retry_note:  # not next to the text: the model translated this sentence into the result
        system += f"\n\nImportant for this paragraph: {retry_note}"
    glossary = context.relevant_glossary(ctx.get("glossary", {}), text)
    parts = []
    if glossary:
        parts.append("Glossary:\n" + context.format_glossary(glossary, with_notes=False))
    if previous:
        parts.append(
            f"Previous paragraph, for continuity only (do not translate):\n"
            f"{previous[0][-PREVIOUS_CONTEXT_CHARS:]}\n"
            f"Its translation:\n{previous[1][-PREVIOUS_CONTEXT_CHARS:]}"
        )
    parts.append(f"Translate this paragraph:\n{text}")
    # Russian runs longer than English; leave generous room without allowing runaway output.
    max_tokens = max(200, len(text) // 2 + 150)
    return _strip_markup(clean_math(llm.chat(model, system, "\n\n".join(parts), max_tokens=max_tokens, on_text=on_text).strip()))


def clean_math(text: str) -> str:
    """The model still sometimes writes symbols as LaTeX ($\\alpha$); the reader sees plain text."""
    def convert(match: re.Match) -> str:
        inner = match.group(1)
        if not _LATEX_INNER.fullmatch(inner) or (" " in inner and "\\" not in inner):
            return match.group(0)  # an ordinary price or two dollar signs in one sentence
        inner = _LATEX_HAT.sub(lambda m: m.group(1) + "̂", inner)
        inner = _LATEX_NAME.sub(lambda m: _GREEK.get(m.group(1), m.group(1)), inner)
        return inner.replace("{", "").replace("}", "")

    return _LATEX_SPAN.sub(convert, text)


def _norm(token: str) -> str:
    return token.lower().replace("’", "'").replace("ё", "е")


def _word_tokens(text: str) -> list[str]:
    return [_norm(t) for t in _TOKEN_RE.findall(text) if _WORD_RE.search(t)]


def _locate(token: str, words: list[str], used: set[int], cursor: int, forward: bool) -> int | None:
    """Position of an unused occurrence of token. Repeated words are told apart by position:
    forward prefers the next occurrence (English lines come in text order), otherwise the
    closest one to the cursor (Russian word order differs)."""
    exact = [i for i, w in enumerate(words) if w == token and i not in used]
    # The model may inflect a Russian word slightly differently; accept one clear stem match.
    if not exact and len(token) >= 5:
        stem = [i for i, w in enumerate(words) if i not in used and w[:4] == token[:4]]
        exact = stem if len(stem) == 1 else []
    if not exact:
        return None
    if forward:
        ahead = [i for i in exact if i >= cursor]
        return ahead[0] if ahead else exact[0]
    return min(exact, key=lambda i: abs(i - cursor))


def parse_pairs(output: str, src_words: list[str], tgt_words: list[str]) -> list[list[list[int]]]:
    """Turn 'english => russian' lines into index links. A phrase the text does not contain
    produces nothing, so an invented line cannot create a false highlight."""
    links = []
    used_src: set[int] = set()
    used_tgt: set[int] = set()
    src_cursor = tgt_cursor = 0
    for line in output.splitlines():
        if "=>" not in line:
            continue
        left, right = line.split("=>", 1)
        saved_cursors = src_cursor, tgt_cursor
        src: list[int] = []
        for token in _word_tokens(left):
            pos = _locate(token, src_words, used_src, src_cursor, True)
            if pos is not None:
                src.append(pos)
                used_src.add(pos)
                src_cursor = pos + 1
        tgt: list[int] = []
        for token in _word_tokens(right):
            pos = _locate(token, tgt_words, used_tgt, tgt_cursor, False)
            if pos is not None:
                tgt.append(pos)
                used_tgt.add(pos)
                tgt_cursor = pos + 1
        if src and tgt:
            links.append([src, tgt])
        else:  # half a pair is useless; free its words for later lines
            used_src.difference_update(src)
            used_tgt.difference_update(tgt)
            src_cursor, tgt_cursor = saved_cursors
    return links


_ALIGN_SYSTEM = """You align an English text with its Russian translation for a language learner.
Go through the English text from start to end and output one pair per line:
english words => russian words
Copy words exactly as they appear in each text, without changing their form.
Pair the smallest units that correspond in meaning. Use several words on a side only for a set phrase.
Skip words with no counterpart, such as English articles. Keep the Russian words of each pair from
the part of the translation that really expresses that meaning, even when word order differs.
Output only the pairs.

Example:
English: She took off the old hat because the sun was gone.
Russian: Солнце скрылось, поэтому она сняла старую шляпу.
Output:
She => она
took off => сняла
old => старую
hat => шляпу
because => поэтому
sun => Солнце
was gone => скрылось"""


def align(paragraph_words: list[dict], translation_tokens: list[dict], model: str) -> list[list[list[int]]]:
    """Return links as [[source word ids], [target token indices]]."""
    source_ids: list[int] = []
    source_tokens: list[str] = []
    for word in paragraph_words:
        for token in _word_tokens(word["t"]):
            source_ids.append(word["i"])
            source_tokens.append(token)
    target = [tok["t"] for tok in translation_tokens if "i" in tok]
    if not source_tokens or not target:
        return []
    source_text = " ".join(word["t"] for word in paragraph_words)
    user = f"English: {source_text}\nRussian: {''.join(t['t'] for t in translation_tokens)}\nOutput:"
    output = llm.chat(model, _ALIGN_SYSTEM, user, max_tokens=len(source_tokens) * 14 + 80, temperature=0.0)
    links = parse_pairs(output, source_tokens, [_norm(t) for t in target])
    return [[sorted({source_ids[s] for s in src}), tgt] for src, tgt in links]


# --- comments in code ------------------------------------------------------------

def find_comments(code: str) -> list[tuple[int, int]]:
    """(line number, column of '#') for comments with words to translate; a # inside quotes is not one."""
    found = []
    for number, line in enumerate(code.split("\n")):
        quote = None
        for column, ch in enumerate(line):
            if quote:
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch == "#":
                comment = line[column + 1:]
                if re.search(r"[A-Za-z]{2}", comment) and not re.search(r"[А-Яа-я]", comment):
                    found.append((number, column))
                break
    return found


_COMMENT_LINE = re.compile(r"^\s*(\d+)\s*[:.)]\s*(.+?)\s*$")


def translate_comments(code: str, model: str) -> str:
    """The same code with its comments in Russian. The code itself never goes through the model's
    output: only comment text is replaced, so a bad answer cannot damage it."""
    places = find_comments(code)
    if not places:
        return code
    lines = code.split("\n")
    request = "\n".join(f"{i}: {lines[n][c + 1:].strip()}" for i, (n, c) in enumerate(places))
    system = (
        "You translate comments from program code from English into Russian. Keep variable names, function "
        "names and numbers unchanged. Each input line is 'number: comment'. Output the same numbers, "
        "one per line, as 'number: translation', and nothing else."
    )
    output = llm.chat(model, system, request, max_tokens=len(request) + 100, temperature=0.1)
    for raw in output.splitlines():
        match = _COMMENT_LINE.match(raw)
        if match and int(match.group(1)) < len(places):
            number, column = places[int(match.group(1))]
            lines[number] = f"{lines[number][:column]}# {match.group(2)}"
    return "\n".join(lines)


def translate_labels(labels: list[str], ctx: dict, meta: dict, page: int, model: str) -> list[str]:
    """The text labels of one figure, in one request, so that they agree with each other. A label
    the answer leaves out stays in English."""
    request = "\n".join(f"{i}: {text}" for i, text in enumerate(labels))
    glossary = context.relevant_glossary(ctx.get("glossary", {}), " ".join(labels))
    system = (
        "You translate the text labels of a figure in a book from English into Russian. Labels are short: "
        "keep them short. Keep code, variable names, formulas, numbers and product names unchanged. Each input "
        "line is 'number: label'. Output the same numbers, one per line, as 'number: translation', and nothing else.\n\n"
        + _book_brief(ctx, meta, page)
        + ("\n\nTerms used in this book:\n" + context.format_glossary(glossary, with_notes=False) if glossary else "")
    )
    output = llm.chat(model, system, request, max_tokens=len(request) * 2 + 100, temperature=0.1)
    result = list(labels)
    for raw in output.splitlines():
        match = _COMMENT_LINE.match(raw)
        if match and int(match.group(1)) < len(labels):
            result[int(match.group(1))] = match.group(2)
    return result


# --- questions about the book -----------------------------------------------------

def answer_question(question: str, selection: str, page_text: str, excerpts: list[tuple[int, str]],
                    ctx: dict, meta: dict, page: int, model: str, on_text=None, history: list[dict] = ()) -> str:
    """history: the conversation so far (app/chat.py), so that a follow-up question makes sense."""
    system = (
        "You help a Russian-speaking reader understand an English book they are reading. Answer in Russian, "
        "clearly and to the point. Rely on the material given. If it does not contain the answer, say so plainly "
        "and then give what you know in general, marking it as general knowledge. When you use an excerpt, "
        "mention its page as (стр. N). Keep code and formulas as they are. Write plain text without Markdown. "
        "Earlier messages are your conversation with this reader: a question may refer to them.\n\n"
        + _book_brief(ctx, meta, page)
    )
    parts = [f"The reader is on page {page + 1}. Text of this page and the pages around it, each marked with its "
             f"number:\n{page_text[:ANSWER_PAGE_CHARS]}"]
    if excerpts:
        parts.append("Other excerpts from the book:\n" + "\n\n".join(f"(стр. {n + 1}) {t[:ANSWER_EXCERPT_CHARS]}" for n, t in excerpts))
    glossary = context.relevant_glossary(ctx.get("glossary", {}), f"{selection} {page_text[:ANSWER_PAGE_CHARS]}")
    if glossary:
        parts.append("Terms used in the translation of this book:\n" + context.format_glossary(glossary[:20]))
    if selection:
        parts.append(f"The reader selected this fragment:\n{selection[:ANSWER_SELECTION_CHARS]}")
    parts.append(f"Question: {question}")
    plain = (lambda text: on_text(_strip_markup(text))) if on_text else None
    return clean_math(_strip_markup(llm.chat(model, system, "\n\n".join(parts), max_tokens=1200, temperature=0.3,
                                             on_text=plain, history=chat.as_messages(list(history)))))


def _strip_markup(text: str) -> str:
    """The model writes **bold** even when told not to, and the reader sees plain text."""
    # Inner text is words only, so ** as an operator in x**2 and y**3 stays.
    bold = r"(?<![\w)])\*\*(?=\S)([^*\n=]+?)(?<=\S)\*\*(?![\w(])"  # brackets inside: **Дообучение (fine-tuning)**
    text = re.sub(r"^#{1,6}\s+", "", re.sub(bold, r"\1", text), flags=re.M)
    return re.sub(r"^(\s*)[*\-]\s+(?=\S)", r"\1• ", text, flags=re.M)  # list items as bullets, not asterisks
