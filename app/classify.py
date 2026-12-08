"""Decide what is prose worth translating and what should be shown as it is.

Fonts are the reliable signal: code is set in a monospaced font and formulas in a math font.
Scanned pages have no fonts, so there the text itself is used, more cautiously.
A mistake here costs little in one direction (text sent to the model anyway) and more in the
other (prose left untranslated), so doubtful lines stay prose.
"""
from __future__ import annotations

import re
from statistics import median

TEXT, CODE, MATH, PLAIN, FIGURE, TABLE = "text", "code", "math", "plain", "figure", "table"

_MONO_FONT = re.compile(r"mono|courier|consol|menlo|typewriter|cmtt|lmtt|inconsolata", re.I)
_MATH_FONT = re.compile(r"math|cmmi|cmsy|cmex|msam|msbm|stix|symbol", re.I)
_SENTENCE_END = ('.', '!', '?', ':', ';', '"', '”', '»', ')', '…')
_CODE_MARKS = set("=()[]{}#_")
_DIGITS_ONLY = re.compile(r"^\d{1,4}(\s\d{1,4})*$")
_CODE_START = re.compile(
    r"^(def |class |import |from \S+ import |with \S.*:$|for \S.*:$|if \S.*:$|return\b|#|>>> |"
    r"[A-Za-z_][\w.\[\]]*\s*=\s*\S)"
)
_ROMAN = re.compile(r"^m{0,3}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$")
_CONTENTS_POINTER = re.compile(r"\.{3,}|•\s*\d")
_ONLY_REFERENCE = re.compile(r"^[\s.·•…\d,–-]+$")
_ROW_WITH_PAGE = re.compile(r"(\.{3,}\s*\S*|•\s*\d+|\s\d{1,4})$")
TABLE_MIN_ROWS = 6
_CAPTION = re.compile(r"^(Figure|Fig\.|Table|Listing)\s*[A-Z]?\.?\d", re.I)  # "Figure A.2" in appendices
_ROW_STARTS_WITH_PAGE =re.compile(r"^\d{1,4}([,–-]\s*\d{1,4})*\s+\S")  # index: "120, 121 linear models"
_LINK = re.compile(r"^(https?://|www\.)\S+$|^\S+@\S+\.\S+$", re.I)


def is_math_char(ch: str) -> bool:
    code = ord(ch)
    return (0x1D400 <= code <= 0x1D7FF or 0x2200 <= code <= 0x22FF or 0x23B0 <= code <= 0x23FF
            or 0x0370 <= code <= 0x03FF)


def is_mono_font(font: str, flags: int) -> bool:
    return bool(_MONO_FONT.search(font)) or bool(flags & 8)


def font_shares(spans: list[tuple[str, int, str]]) -> tuple[float, float]:
    """Shares of a line's characters set in mono and math. Spans are (font, flags, text);
    bit 3 of the flags is PDF's own 'monospaced' mark."""
    mono = math = total = 0
    for font, flags, text in spans:
        count = sum(1 for ch in text if not ch.isspace())
        total += count
        if is_mono_font(font, flags):
            mono += count
        elif _MATH_FONT.search(font):
            math += count
        else:
            math += sum(1 for ch in text if is_math_char(ch))
    return (mono / total, math / total) if total else (0.0, 0.0)


def is_caption(text: str) -> bool:
    return bool(_CAPTION.match(text.strip()))


def _text_math_share(text: str) -> float:
    chars = [ch for ch in text if not ch.isspace()]
    return sum(is_math_char(ch) for ch in chars) / len(chars) if chars else 0.0


def _base_kind(line) -> str:
    text = line.text.strip()
    words = len(text.split())
    ends_sentence = text.endswith(_SENTENCE_END)
    if _CAPTION.match(text):  # may name a function in mono, but it is a sentence to translate
        return TEXT
    if line.fonts_known:
        if line.mono >= 0.6:
            return CODE
        math = line.math
    else:
        if _CODE_START.match(text):
            return CODE
        math = _text_math_share(text)
    if re.search(r"[A-Za-z]{3,} [a-z]{3,} [a-z]{3,}", text):  # a phrase to translate, whatever else is in the line
        return TEXT
    if math >= 0.5 or (math >= 0.25 and words <= 6 and not ends_sentence):
        return MATH
    return TEXT


def classify_lines(lines: list) -> list:
    """Set line.kind on each line and return them without code line numbers."""
    digits = [bool(_DIGITS_ONLY.match(line.text.strip())) for line in lines]
    for line, is_digits in zip(lines, digits):
        line.kind = TEXT if is_digits else _base_kind(line)

    # Formula letters inside a code line can pull it below the mono share.
    real = [i for i, is_digits in enumerate(digits) if not is_digits]
    for before, here, after in zip(real, real[1:], real[2:]):
        if (lines[here].kind == MATH and lines[before].kind == CODE and lines[after].kind == CODE
                and set(lines[here].text) & _CODE_MARKS):
            lines[here].kind = CODE
        # A short label inside a formula, such as "normalizing constant" under a brace.
        if (lines[here].kind == TEXT and lines[before].kind == MATH and lines[after].kind == MATH
                and len(lines[here].words) <= 4 and not lines[here].text.rstrip().endswith(_SENTENCE_END)):
            lines[here].kind = MATH

    _demote_false_code(lines, real)
    _absorb_formula_words(lines, real)
    _mark_tables(lines)

    kept = []
    for i, line in enumerate(lines):
        if digits[i] and _next_to_code(lines, digits, i):
            continue
        kept.append(line)
    return kept


def _absorb_formula_words(lines: list, real: list[int]) -> None:
    """A fraction made of words (number of outcomes / total outcomes) is a formula too: short lines
    centred on the page, touching a formula line, with no sentence ending."""
    prose = [lines[i] for i in real if lines[i].kind == TEXT]
    if not prose:
        return
    left, right = min(line.x0 for line in prose), max(line.x1 for line in prose)
    margin = (right - left) * 0.1

    def centred_words(line) -> bool:
        return (line.kind == TEXT and len(line.words) <= 8 and not line.text.rstrip().endswith(_SENTENCE_END)
                and line.x0 > left + margin and line.x1 < right - margin and not _CAPTION.match(line.text.strip()))

    changed = True
    while changed:
        changed = False
        for position, index in enumerate(real):
            line = lines[index]
            if not centred_words(line):
                continue
            neighbours = [real[p] for p in (position - 1, position + 1) if 0 <= p < len(real)]
            near = [lines[i] for i in neighbours if lines[i].kind == MATH
                    and min(abs(line.y0 - lines[i].y1), abs(lines[i].y0 - line.y1)) < line.height * 1.5]
            if near:
                line.kind = MATH
                changed = True


_NUMBER = re.compile(r"^[-–−]?\d[\d.,]*%?$")
_DECIMAL = re.compile(r"^[-–−]?\d*[.,]\d+%?$|^\d+%$")


def _mark_tables(lines: list) -> None:
    """A run of short lines with numbers is a table, whose cells mean nothing one by one.
    Contents and index pages look alike, but their numbers are whole page numbers."""
    rows = [line.text.strip() for line in lines]
    if not rows:
        return
    pointing = sum(1 for r in rows if _CONTENTS_POINTER.search(r) or _ROW_STARTS_WITH_PAGE.match(r))
    if pointing >= len(rows) * 0.25:
        return
    has_caption = any(re.match(r"^Table\s*\d", r, re.I) for r in rows)
    start = 0
    while start < len(lines):
        end = start
        while end < len(lines) and _table_row(lines[end]):
            end += 1
        run = lines[start:end]
        if len(run) >= TABLE_MIN_ROWS:
            words = [w for line in run for w in line.text.split()]
            numbers = sum(1 for line in run if any(_NUMBER.match(w) for w in line.text.split()))
            decimals = sum(1 for w in words if _DECIMAL.match(w))
            if numbers >= len(run) * 0.35 and (decimals >= 2 or has_caption):
                for line in run:
                    line.kind = TABLE
        start = max(end, start + 1)


def _table_row(line) -> bool:
    return (line.kind == TEXT and len(line.words) <= 5 and not is_caption(line.text)
            and not line.text.rstrip().endswith((".", "!", "?", ":", ";")) or _NUMBER.match(line.text.strip()) is not None)


def _demote_false_code(lines: list, real: list[int]) -> None:
    """Typewriter-set prose is mono too, and a code word inside a sentence can fill a wrapped line."""
    position = 0
    while position < len(real):
        if lines[real[position]].kind != CODE:
            position += 1
            continue
        end = position
        while end + 1 < len(real) and lines[real[end + 1]].kind == CODE:
            end += 1
        run = [lines[i] for i in real[position:end + 1]]
        marked = sum(1 for line in run if set(line.text) & _CODE_MARKS)
        before = lines[real[position - 1]] if position else None
        inside_sentence = (
            len(run) == 1 and before is not None and before.kind == TEXT
            and not before.text.rstrip().endswith(_SENTENCE_END)
        )
        scanned_single = len(run) == 1 and not run[0].fonts_known
        if marked < max(1, len(run) * 0.2) or inside_sentence or scanned_single:
            for line in run:
                line.kind = TEXT
                line.inline = inside_sentence
        position = end + 1


def _next_to_code(lines: list, digits: list[bool], index: int) -> bool:
    for step in (-1, 1):
        i = index + step
        while 0 <= i < len(lines) and digits[i]:
            i += step
        if 0 <= i < len(lines) and lines[i].kind == CODE:
            return True
    return False


def code_text(group: list) -> str:
    """Code lines with their indentation restored from positions on the page."""
    left = min(line.x0 for line in group)
    longest = max(group, key=lambda line: len(line.text))
    char_width = (longest.x1 - longest.x0) / max(len(longest.text), 1)
    rows: list[str] = []
    previous = None
    for line in group:
        if previous is not None and line.y0 - previous.y1 > previous.height * 0.8:
            rows.append("")  # a blank line in the code keeps its logical blocks apart
        rows.append(" " * round((line.x0 - left) / char_width) + line.text if char_width else line.text)
        previous = line
    return "\n".join(rows)


def is_plain(text: str) -> bool:
    """Nothing to translate: page numbers, dot leaders, roman numerals, bare links."""
    text = text.strip()
    if _ONLY_REFERENCE.match(text) or _LINK.match(text):
        return True
    return len(text) <= 7 and bool(_ROMAN.match(text.lower())) and text.lower() not in ("i", "mix", "mild", "civil", "dim")


def is_reference_page(paragraphs: list[dict]) -> bool:
    """Contents and index pages: many short rows that mostly point at page numbers.
    Sending each row to the model separately is slow, and the left pane already shows them."""
    rows = [p for p in paragraphs if p["kind"] in (TEXT, PLAIN)]
    if len(rows) < 6 or len(rows) != len(paragraphs):  # code or formulas: this is a page to read
        return False
    # Tables also have many short rows and numbers; a line of real prose rules the page out.
    # Rows with dot leaders do not count: several contents lines can land in one such row.
    plain_rows = [p for p in rows if not _CONTENTS_POINTER.search(p["text"])]
    if plain_rows and max(len(p["words"]) for p in plain_rows) > 12:
        return False
    leaders = len(rows) - len(plain_rows)
    if leaders >= 2:
        return True
    if median(len(p["words"]) for p in rows) > 6:
        return False
    if len(rows) < 12:
        return False
    pointing = sum(1 for p in rows if p["kind"] == PLAIN or _ROW_WITH_PAGE.search(p["text"])
                   or _ROW_STARTS_WITH_PAGE.match(p["text"]))
    return pointing >= len(rows) * 0.3


def apply_paragraph_kinds(paragraphs: list[dict]) -> bool:
    """Mark plain paragraphs and whole reference pages. Returns True for a reference page."""
    for para in paragraphs:
        if para["kind"] == TEXT and is_plain(para["text"]):
            para["kind"] = PLAIN
    reference = is_reference_page(paragraphs)
    if reference:
        for para in paragraphs:
            if para["kind"] == TEXT:
                para["kind"] = PLAIN
    return reference
