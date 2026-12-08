"""PDF text extraction: words with boxes, grouped into reading-order paragraphs.

The layout builder works on abstract lines, so text-layer pages and OCR pages share it.
Boxes are stored as fractions of page size, so the UI can scale them freely.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import median

import pymupdf as fitz

from . import classify, ocr, store

# Bump when the way pages are split or classified changes; cached layouts are then rebuilt.
LAYOUT_VERSION = 9

# MuPDF is not thread-safe across documents without care; serialize access.
_fitz_lock = threading.RLock()

_WORD_FLAGS = fitz.TEXTFLAGS_WORDS & ~fitz.TEXT_PRESERVE_LIGATURES
_MARGIN = 0.09
FIGURE_MERGE_GAP = 14.0  # points; panels of one figure stand this close
LABEL_GAP = 18.0         # points; a callout this close to a figure's drawing belongs to the figure
LABEL_MAX_WORDS = 10     # a longer line is running text, not a callout
MAX_CARRIED_WORDS = 60
_ROMAN = re.compile(r"^[ivxlcdm]+$", re.I)
_SENTENCE_END = ('.', '!', '?', ':', ';', '"', '”', '»', ')', '…')


# Characters of the Symbol font that some PDFs store in the private use area (U+F0xx):
# the reader would see an empty box or a stray letter instead of the Greek letter.
_SYMBOL = dict(zip("abgdezhqiklmnxprstufcywjvJ", "αβγδεζηθικλμνξπρστυφχψωϕϖϑ"))
_SYMBOL.update(zip("ABGDEZHQIKLMNXPRSTUFCYW", "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΠΡΣΤΥΦΧΨΩ"))
_SYMBOL.update({"\xb4": "×", "\xa3": "≤", "\xb3": "≥", "\xb9": "≠", "\xbb": "≈", "\xae": "→", "\xb1": "±",
                "\xd7": "·", "\xa5": "∞", "\xb6": "∂", "\xd6": "√", "\xe5": "∑", "\xf2": "∫", "\xce": "∈"})


def _symbol_chars(text: str) -> str:
    if not any("\uf020" <= ch <= "\uf0ff" for ch in text):
        return text
    return "".join(_SYMBOL.get(chr(ord(ch) - 0xF000), ch) if "\uf020" <= ch <= "\uf0ff" else ch for ch in text)


@dataclass
class Line:
    x0: float
    y0: float
    x1: float
    y1: float
    words: list[tuple[str, tuple[float, float, float, float]]]
    mono: float = 0.0
    math: float = 0.0
    fonts_known: bool = False
    kind: str = classify.TEXT
    inline: bool = False  # a code word filling a wrapped line in the middle of a sentence
    mono_words: frozenset[int] = frozenset()  # positions of words set in a monospaced font

    @property
    def text(self) -> str:
        return " ".join(w for w, _ in self.words)

    @property
    def height(self) -> float:
        return max(self.y1 - self.y0, 1.0)


def _pdf_path(book_id: str) -> Path:
    return store.book_dir(book_id) / "book.pdf"


def _text_lines(page: fitz.Page) -> list[Line]:
    raw = page.get_text("words", flags=_WORD_FLAGS, sort=False)
    grouped: dict[tuple[int, int], list] = {}
    for x0, y0, x1, y1, word, block, line, _ in raw:
        grouped.setdefault((block, line), []).append((_symbol_chars(word), (x0, y0, x1, y1)))
    shares, mono_spans = _line_fonts(page)
    lines = []
    for key, words in grouped.items():
        boxes = [b for _, b in words]
        mono, math = shares.get(key, (0.0, 0.0))
        spans = mono_spans.get(key, [])
        lines.append(Line(
            min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes), words,
            mono=mono, math=math, fonts_known=True,
            mono_words=frozenset(i for i, (_, b) in enumerate(words)
                                 if any(s[0] <= (b[0] + b[2]) / 2 <= s[2] for s in spans)),
        ))
    return lines


def _line_fonts(page: fitz.Page) -> tuple[dict, dict]:
    """For each (block, line), numbered as in get_text('words'): shares of mono and math
    characters, and the boxes of its mono spans."""
    shares = {}
    mono_spans: dict[tuple[int, int], list] = {}
    for block in page.get_text("dict", flags=_WORD_FLAGS)["blocks"]:
        for line_no, line in enumerate(block.get("lines", [])):
            key = (block["number"], line_no)
            spans = [(s["font"], s["flags"], s["text"]) for s in line["spans"]]
            shares[key] = classify.font_shares(spans)
            mono_spans[key] = [s["bbox"] for s in line["spans"] if classify.is_mono_font(s["font"], s["flags"])]
    return shares, mono_spans


def _figure_boxes(page: fitz.Page) -> list[tuple[float, float, float, float]]:
    """Pictures and vector drawings big enough to be figures, with nearby parts of one figure merged."""
    w, h = page.rect.width, page.rect.height
    boxes = [tuple(info["bbox"]) for info in page.get_image_info()]
    try:
        boxes += [tuple(r) for r in page.cluster_drawings()]
    except (ValueError, RuntimeError):  # a malformed drawing should not cost the page its text
        pass
    merged: list[list[float]] = []
    for box in sorted(boxes, key=lambda b: (b[1], b[0])):
        for other in merged:
            if (box[0] - FIGURE_MERGE_GAP < other[2] and other[0] - FIGURE_MERGE_GAP < box[2]
                    and box[1] - FIGURE_MERGE_GAP < other[3] and other[1] - FIGURE_MERGE_GAP < box[3]):
                other[:] = [min(box[0], other[0]), min(box[1], other[1]), max(box[2], other[2]), max(box[3], other[3])]
                break
        else:
            merged.append(list(box))
    found = []
    for x0, y0, x1, y1 in merged:
        bw, bh = x1 - x0, y1 - y0
        if bw < w * 0.2 or bh < h * 0.08 or (bw > w * 0.9 and bh > h * 0.9):
            continue  # a rule, an icon, or a page-sized background
        found.append((x0, y0, x1, y1))
    return found


# Capitalised: "… shown in figure 6.14. The only …" can start a line of running text.
_FIGURE_CAPTION = re.compile(r"^(Figure|Fig\.)\s*[A-Z]?\.?\d")
_LISTING_CAPTION = re.compile(r"^Listing\s*[A-Z]?\.?\d")
CAPTION_REACH = 60.0  # points between a figure and its caption below it


def _overlaps_x(line: Line, box) -> bool:
    return min(line.x1, box[2]) - max(line.x0, box[0]) > 0


def _captions(line: Line, box) -> bool:
    """A caption's "Figure 4.18" often starts at the margin, left of a narrower figure."""
    return line.x0 < box[2] and line.x1 > box[0] - 160


def _caption_below(box, lines: list[Line]) -> bool:
    """A "Figure N" caption under the box, or beside it on the right (some figures have it there)."""
    return any(_FIGURE_CAPTION.match(line.text) and (
        (box[3] - 5 <= line.y0 <= box[3] + CAPTION_REACH and _captions(line, box))
        or (box[2] - 10 <= line.x0 <= box[2] + 60 and box[1] - 20 <= line.y0 <= box[3]))
        for line in lines)


def _body_line_numbers(lines: list[Line]) -> set[int]:
    """Lines of the book's running text: as wide as the column, or ending a paragraph of such lines
    (a short last line, even one that is all code, like "InstructionDataset.")."""
    wide = [line.x1 - line.x0 for line in lines if len(line.words) >= 8]
    body = median(wide) if wide else 0.0
    found: set[int] = set()
    for n, line in enumerate(lines):
        if body and line.x1 - line.x0 >= body * 0.8 and line.mono < 0.6:
            found.add(n)
        elif n - 1 in found:
            prev = lines[n - 1]
            if abs(line.x0 - prev.x0) < 4 and 0 <= line.y0 - prev.y1 < prev.height * 0.8:
                found.add(n)
    return found


def _listing_above(box, lines: list[Line]) -> bool:
    return any(_LISTING_CAPTION.match(line.text) and box[1] - 50 <= line.y1 <= box[1] + 5
               and _overlaps_x(line, box) for line in lines)


def _caption_figure_boxes(page: fitz.Page, lines: list[Line], found: list[tuple]) -> list[tuple]:
    """A diagram of small boxes and arrows set apart from each other is no single drawing big enough
    to be seen as a figure, or only part of it is. Above a "Figure N" caption, everything drawn
    between the caption and the text above it is one figure, with the text that belongs to it. Where
    part of it was found already, the two overlap and become one."""
    w, h = page.rect.width, page.rect.height
    numbers = _body_line_numbers(lines)
    body_lines = [line for n, line in enumerate(lines) if n in numbers and not classify.is_caption(line.text)]
    try:
        parts = [tuple(r) for r in page.cluster_drawings()]
    except (ValueError, RuntimeError):
        parts = []
    parts += [tuple(info["bbox"]) for info in page.get_image_info()]
    parts = [r for r in parts if not (r[3] - r[1] < 4 and r[2] - r[0] > w * 0.5)  # rules, not drawings
             and r[1] > h * _MARGIN * 0.8]
    boxes = []
    for caption in lines:
        if not _FIGURE_CAPTION.match(caption.text):
            continue
        top = max((line.y1 for line in body_lines if line.y1 <= caption.y0 - 1), default=h * _MARGIN)
        inside = [r for r in parts if r[1] >= top - 2 and r[3] <= caption.y0 + 2]
        if not inside:
            continue
        # The figure's own text between the drawings and the caption, or beside them: row names,
        # values, words set sideways. Lines of the book's text are not in this band by its choice.
        band = [(line.x0, line.y0, line.x1, line.y1) for line in lines
                if line.y0 >= top - 1 and line.y1 <= caption.y0 + 1 and line not in body_lines
                and not classify.is_caption(line.text) and line.y0 > h * _MARGIN]
        everything = inside + band
        box = (min(r[0] for r in everything), min(r[1] for r in everything),
               max(r[2] for r in everything), max(r[3] for r in everything))
        if box[2] - box[0] >= w * 0.15 and box[3] - box[1] >= h * 0.04:
            boxes.append(box)
    return boxes


def _inside(line: Line, box: tuple) -> bool:
    cx, cy = (line.x0 + line.x1) / 2, (line.y0 + line.y1) / 2
    return box[0] <= cx <= box[2] and box[1] <= cy <= box[3]


def _reads_as_text(lines: list[Line]) -> bool:
    """Lines of prose, as in a framed note or a chapter's "This chapter covers" box, rather than the
    short labels of a diagram."""
    words = sum(len(line.words) for line in lines)
    return words >= 30 and words / max(len(lines), 1) >= 5.5


def _real_figures(lines: list[Line], boxes: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    """A shaded code listing or a framed note is a drawing with text to read, not a figure.
    Returns the figures and those frames of text."""
    figures, frames = [], []
    for box in boxes:
        inside = [line for line in lines if _inside(line, box)]
        # The caption decides when there is one: "Figure 7.9" under it, or "Listing 2.3" over it.
        if _caption_below(box, lines) and not _listing_above(box, lines):
            figures.append(box)
            continue
        sentences = sum(1 for line in inside if len(line.words) >= 8)
        # A listing: lines of code, often with their explanations set beside them in the frame.
        mono = sum(line.mono >= 0.6 for line in inside)
        code = mono >= 3 or (mono and mono * 2 >= len(inside))
        # A diagram can hold a sample sentence or two among its short labels (figure 1.5 of the LLM
        # book): only a box mostly of long lines is a note to read.
        if code or (sentences >= 2 and sentences * 2 >= len(inside)) or _reads_as_text(inside):
            frames.append(box)
        else:
            figures.append(box)
    return figures, frames


def _near(line: Line, box: list[float], gap: float) -> bool:
    return (line.x0 < box[2] + gap and box[0] - gap < line.x1
            and line.y0 < box[3] + gap and box[1] - gap < line.y1)


def _caption_lines(lines: list[Line]) -> set[int]:
    """A caption is "Figure 3.8" and the text after it, which runs on beside and below it."""
    marked: set[int] = set()
    for n, line in enumerate(lines):
        if not classify.is_caption(line.text):
            continue
        marked.add(n)
        last = line
        for m in sorted(range(len(lines)), key=lambda k: (lines[k].y0, lines[k].x0)):
            other = lines[m]
            if m in marked:
                continue
            same_row = other.x0 >= line.x1 - 2 and min(other.y1, line.y1) - max(other.y0, line.y0) > 0
            below = 0 <= other.y0 - last.y1 < last.height * 0.8 and other.x0 >= line.x0 - 4
            if same_row or below:
                marked.add(m)
                if other.y1 > last.y1:
                    last = other
    return marked


def _grow_figures(lines: list[Line], figures: list[tuple],
                  frames: list[tuple] = ()) -> tuple[list[list[float]], list[list[Line]]]:
    """A drawn figure's labels, callouts and numbers are text, often set beside its frames and
    arrows rather than on them. They join the figure, and figures that then touch become one.
    Returns the grown boxes and, for each, its lines of text. What stays out: body text (as wide
    as the column, or ending a paragraph of such lines, or longer than a callout), headings (set
    larger than the text), captions, code, and text in frames of its own."""
    wide = [line for line in lines if len(line.words) >= 8]
    body_height = median(line.height for line in wide) if wide else 0.0
    captions = _caption_lines(lines)
    is_body = _body_line_numbers(lines)
    candidates = [n for n, line in enumerate(lines)
                  if n not in is_body and n not in captions and line.mono < 0.6
                  and len(line.words) <= LABEL_MAX_WORDS
                  and not (body_height and line.height > body_height * 1.1)
                  and not any(_inside(line, frame) for frame in frames)]
    boxes = [list(f) for f in figures]
    members: list[set[int]] = [set() for _ in boxes]
    changed = True
    while changed:
        changed = False
        for n in candidates:
            if any(n in m for m in members):
                continue
            for box, member in zip(boxes, members):
                if box and _near(lines[n], box, LABEL_GAP):
                    member.add(n)
                    line = lines[n]
                    box[:] = [min(box[0], line.x0), min(box[1], line.y0), max(box[2], line.x1), max(box[3], line.y1)]
                    changed = True
                    break
        # Two parts of one figure that have grown into each other.
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a and b and a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    a[:] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    members[i] |= members[j]
                    boxes[j], members[j] = [], set()
                    changed = True
    grown = [(box, member) for box, member in zip(boxes, members) if box]
    return [box for box, _ in grown], [[lines[n] for n in sorted(member)] for _, member in grown]


def _figure_labels(lines: list[Line], page_w: float, page_h: float) -> list[dict]:
    """Lines of a figure's text grouped into labels: a callout of several lines is one label, so
    it is translated as one sentence. Numbers, symbols and formula letters stay as drawn."""
    labels: list[dict] = []
    for line in sorted(lines, key=lambda l: (round(l.y0), l.x0)):
        # The label this line continues: right above it and in the same column. Lines of labels
        # side by side alternate in this order, so it is not always the last one.
        # A bulleted line starts a label of its own: the items of a list are translated one by one.
        last = None if line.text[:1] in "•■▪●-–*" else next(
            (label for label in reversed(labels)
             if -label["height"] * 0.5 <= line.y0 - label["y1"] < label["height"] * 0.7
             and min(line.x1, label["x1"]) - max(line.x0, label["x0"]) > -4), None)
        if last:
            text = line.text
            if last["text"].endswith("-") and text[:1].islower():
                last["text"] = last["text"][:-1] + text
            else:
                last["text"] += " " + text
            last.update(x0=min(last["x0"], line.x0), x1=max(last["x1"], line.x1), y1=line.y1, lines=last["lines"] + 1)
        else:
            labels.append({"text": line.text, "x0": line.x0, "y0": line.y0, "x1": line.x1, "y1": line.y1,
                           "height": line.height, "lines": 1})
    return [{"text": label["text"], "lines": label["lines"],
             "box": [round(label["x0"] / page_w, 5), round(label["y0"] / page_h, 5),
                     round(label["x1"] / page_w, 5), round(label["y1"] / page_h, 5)]}
            for label in labels if re.search(r"[A-Za-z]{3,}", label["text"])]


def _furniture_key(line: Line, page_h: float) -> str | None:
    """Normalized text if a line sits in the top/bottom margin (header, footer, page number)."""
    if _MARGIN * page_h < line.y1 and line.y0 < (1 - _MARGIN) * page_h:
        return None
    return re.sub(r"\d+", "#", line.text.lower()).strip()


def _is_page_number(text: str) -> bool:
    return text.isdigit() or bool(_ROMAN.match(text)) or bool(re.fullmatch(r"[-–—]?\s*\d+\s*[-–—]?", text))


def build_layout(lines: list[Line], page_w: float, page_h: float,
                 furniture: set[str] | frozenset[str] = frozenset(),
                 figure_boxes: list[tuple] = ()) -> tuple[list[dict], list[dict]]:
    """Return (words, paragraphs). Lines must already be in reading order."""
    kept: list[Line] = []
    for line in lines:
        key = _furniture_key(line, page_h)
        if key is not None and (key in furniture or _is_page_number(line.text.strip())):
            continue
        kept.append(line)
    figures, figure_lines = _grow_figures(kept, *_real_figures(kept, list(figure_boxes)))
    # Labels, callouts and tick numbers belong to the picture, which is shown whole.
    taken = {id(line) for member in figure_lines for line in member}
    for box, member in zip(figures, figure_lines):
        # Code-like text inside a figure (token IDs, tensors) is part of the picture too; a code
        # listing in a frame is not a figure at all (_real_figures).
        member.extend(line for line in kept if id(line) not in taken and not classify.is_caption(line.text)
                      and _inside(line, box))
        taken.update(id(line) for line in member)
    kept = [line for line in kept if id(line) not in taken]
    kept = classify.classify_lines(kept)

    # Typical line width stands in for column width. A heading is a paragraph's first line,
    # so measuring it against its own run would never make it look short.
    prose = [line.x1 - line.x0 for line in kept if line.kind == classify.TEXT]
    column = median(prose) if prose else 0.0
    groups: list[list[Line]] = []
    run_left, run_right = 0.0, 0.0
    for line in kept:
        prev = groups[-1][-1] if groups else None
        if prev is None or _starts_paragraph(prev, line, run_left, run_right, column):
            groups.append([line])
            run_left, run_right = line.x0, line.x1
        else:
            groups[-1].append(line)
            run_left, run_right = min(run_left, line.x0), max(run_right, line.x1)

    words: list[dict] = []
    paragraphs: list[dict] = []
    for group in groups:
        kind = group[0].kind
        ids: list[int] = []
        for line_no, line in enumerate(group):
            for word_no, (text, box) in enumerate(line.words):
                norm = [round(box[0] / page_w, 5), round(box[1] / page_h, 5),
                        round(box[2] / page_w, 5), round(box[3] / page_h, 5)]
                # Rejoin a word hyphenated across a line break into one logical word.
                if kind == classify.TEXT and word_no == 0 and line_no > 0 and ids and text[:1].islower():
                    last = words[ids[-1]]
                    if last["t"].endswith(("-", "­")):
                        last["t"] = last["t"][:-1] + text
                        last["boxes"].append(norm)
                        continue
                words.append({"i": len(words), "t": text.replace("­", ""), "boxes": [norm]})
                if word_no in line.mono_words:
                    words[-1]["mono"] = True
                ids.append(words[-1]["i"])
        if ids:
            paragraphs.append({
                "id": len(paragraphs),
                "words": ids,
                "text": classify.code_text(group) if kind == classify.CODE
                else " ".join(words[i]["t"] for i in ids),
                "kind": kind,
            })
    classify.apply_paragraph_kinds(paragraphs)
    paragraphs = _captions_in_place(paragraphs, words)
    for para in paragraphs:
        if para["kind"] == classify.TEXT:
            code = _code_phrases([words[i] for i in para["words"]])
            if code:
                para["code_words"] = code
    # Numbered after the text, so paragraph numbers do not depend on figures.
    for box, member in zip(figures, figure_lines):
        figure = {
            "id": len(paragraphs), "words": [], "text": "", "kind": classify.FIGURE,
            "box": [round(box[0] / page_w, 5), round(box[1] / page_h, 5),
                    round(box[2] / page_w, 5), round(box[3] / page_h, 5)],
        }
        labels = _figure_labels(member, page_w, page_h)
        if labels:
            figure["labels"] = labels
        paragraphs.append(figure)
    return words, paragraphs


def _captions_in_place(paragraphs: list[dict], words: list[dict]) -> list[dict]:
    """Some books store a figure's caption after all the text of its page. Read in that order, the
    caption lands at the bottom and cuts off a sentence that runs on to the next page. A caption
    ("Figure 1.8" and the text beside it) moves to where it stands on the page: before the first
    paragraph of its column below it. Paragraphs are numbered again in the new order."""
    def top(para):
        return words[para["words"][0]]["boxes"][0][1]

    def span(group):
        boxes = [b for para in group for i in para["words"] for b in words[i]["boxes"]]
        return min(b[0] for b in boxes), max(b[2] for b in boxes)

    rest = list(paragraphs)
    groups = []
    n = 0
    while n < len(rest):
        para = rest[n]
        if not classify.is_caption(para["text"]):
            n += 1
            continue
        row = words[para["words"][0]]["boxes"][0]
        end = n + 1
        while end < len(rest) and row[1] - 0.01 <= top(rest[end]) <= row[3] + 0.004:
            end += 1  # the caption's text, set on the same line as "Figure 1.8"
        groups.append(rest[n:end])
        del rest[n:end]
    for group in groups:
        x0, x1 = span(group)
        at = next((k for k, para in enumerate(rest)
                   if top(para) > top(group[0]) and min(x1, span([para])[1]) - max(x0, span([para])[0]) > 0), len(rest))
        rest[at:at] = group
    for number, para in enumerate(rest):
        para["id"] = number
    return rest


def _code_phrases(para_words: list[dict]) -> list[str]:
    """Code inside a sentence, whole. A formula letter next to code is part of it, as in
    "𝛽= pm.Normal("𝛽1", mu=0)", though it is set in a math font and not a monospaced one."""
    def has_math(word: dict) -> bool:
        return any(classify.is_math_char(ch) for ch in word["t"])

    phrases: list[str] = []
    run: list[str] = []
    for i, word in enumerate(para_words):
        beside_code = (i + 1 < len(para_words) and para_words[i + 1].get("mono")) or (run and has_math(word))
        if word.get("mono") or (has_math(word) and beside_code):
            run.append(word["t"])
        elif run:
            phrases.append(" ".join(run))
            run = []
    if run:
        phrases.append(" ".join(run))
    return phrases


def translatable(layout: dict) -> list[dict]:
    """Paragraphs that go to the model; code, formulas and page references do not."""
    return [p for p in layout["paragraphs"] if p.get("kind", classify.TEXT) == classify.TEXT]


def in_reading_order(layout: dict) -> list[dict]:
    """Paragraphs with each figure placed by its height on the page."""
    ordered = [p for p in layout["paragraphs"] if p.get("kind") != classify.FIGURE]
    top = lambda p: layout["words"][p["words"][0]]["boxes"][0][1] if p["words"] else 0.0
    for figure in (p for p in layout["paragraphs"] if p.get("kind") == classify.FIGURE):
        at = next((i for i, p in enumerate(ordered)
                   if p.get("kind") != classify.FIGURE and top(p) >= figure["box"][1]), len(ordered))
        ordered.insert(at, figure)
    return ordered


_vocabularies: dict[tuple[str, int], frozenset] = {}


def forget_book(book_id: str) -> None:
    for key in [k for k in _vocabularies if k[0] == book_id]:
        del _vocabularies[key]


def book_vocabulary(book_id: str) -> frozenset:
    """Words the book writes in lower case. A capitalised word found here (Create, Highest) is an
    ordinary word at the start of something, not a name. Grows as more pages are read."""
    files = sorted((store.book_dir(book_id) / "layout").glob("?????.json"))
    key = (book_id, len(files))
    if key not in _vocabularies:
        found: set[str] = set()
        for path in files:
            for para in (store.read_json(path) or {}).get("paragraphs", []):
                if para.get("kind") == classify.TEXT:
                    found.update(re.findall(r"(?<![A-Za-z])[a-z]{3,}(?![A-Za-z])", para["text"]))
        for stale in [k for k in _vocabularies if k[0] == book_id]:
            del _vocabularies[stale]
        _vocabularies[key] = frozenset(found)
    return _vocabularies[key]


_SENTENCE_STOP = re.compile(r"[.!?…:;][\"”»')\]]*$")


def _sentence_head(layout: dict, para: dict) -> list[int]:
    """Word positions, within para, up to the end of its first sentence."""
    words = [layout["words"][i] for i in para["words"]]
    for position, word in enumerate(words):
        # A colon inside code ("kwargs=x:") does not end a sentence.
        if _SENTENCE_STOP.search(word["t"]) and not (word.get("mono") and word["t"][-1] in ":;"):
            return list(range(position + 1))
    return list(range(len(words)))


def _reading_neighbours(layout: dict) -> list[dict]:
    """Paragraphs a sentence could run across: figures and tables do not interrupt it."""
    return [p for p in layout["paragraphs"] if p.get("kind") not in (classify.FIGURE, classify.TABLE)]


def _continues(tail: dict, first: dict) -> bool:
    if tail.get("kind") != classify.TEXT or first.get("kind") != classify.TEXT:
        return False
    if len(tail["words"]) < 4 or tail["text"].rstrip().endswith(_SENTENCE_END):
        return False
    if classify.is_caption(tail["text"]) or classify.is_caption(first["text"]):
        return False
    return first["text"].lstrip()[:1].islower()  # a capital or a number is most likely a heading


def _continuation_after(book_id: str, page: int, para: dict) -> tuple[dict, dict, list[int]] | None:
    """If a sentence runs out of para into the next paragraph, on this page or the next:
    (that layout, that paragraph, positions of its words that finish the sentence)."""
    layout = get_layout(book_id, page)
    order = _reading_neighbours(layout)
    position = next((i for i, p in enumerate(order) if p["id"] == para["id"]), None)
    if position is None:
        return None
    if position + 1 < len(order):
        target_layout, target = layout, order[position + 1]
    else:
        if page + 1 >= store.get_meta(book_id)["page_count"]:
            return None
        target_layout = get_layout(book_id, page + 1)
        following = _reading_neighbours(target_layout)
        if not following:
            return None
        target = following[0]
    if not _continues(para, target):
        return None
    head = _sentence_head(target_layout, target)
    return (target_layout, target, head) if len(head) <= MAX_CARRIED_WORDS else None


def _previous_in_reading(book_id: str, page: int, para: dict) -> tuple[int, dict] | None:
    order = _reading_neighbours(get_layout(book_id, page))
    position = next((i for i, p in enumerate(order) if p["id"] == para["id"]), None)
    if position:
        return page, order[position - 1]
    if position == 0 and page > 0:
        earlier = _reading_neighbours(get_layout(book_id, page - 1))
        if earlier:
            return page - 1, earlier[-1]
    return None


def translation_source(book_id: str, page: int, para: dict) -> tuple[str, list[int]]:
    """What to translate for a paragraph, so a sentence cut by a page break or a figure is translated
    whole where it starts. Returns the text and the para's word ids that this text covers."""
    layout = get_layout(book_id, page)
    text_words = [layout["words"][i]["t"] for i in para["words"]]
    kept = list(range(len(text_words)))
    before = _previous_in_reading(book_id, page, para)
    if before:
        carried = _continuation_after(book_id, before[0], before[1])
        if carried and carried[1]["id"] == para["id"] and carried[0]["page"] == page:
            dropped = set(carried[2])
            kept = [i for i in kept if i not in dropped]
    suffix = ""
    following = _continuation_after(book_id, page, para)
    if following:
        suffix = " " + " ".join(following[0]["words"][following[1]["words"][i]]["t"] for i in following[2])
    if len(kept) == len(text_words) and not suffix:
        return para["text"], list(para["words"])
    body = " ".join(text_words[i] for i in kept)
    return (body + suffix).strip() if kept else "", [para["words"][i] for i in kept]


def _starts_paragraph(prev: Line, line: Line, left: float, right: float, column: float) -> bool:
    h = prev.height
    if prev.kind != line.kind:
        return True
    if line.kind == classify.CODE:
        return line.y0 < prev.y0 or line.y0 - prev.y1 > h * 2.5
    if line.kind == classify.TABLE:  # often read column by column, so it runs up and down
        return line.y0 - prev.y1 > h * 3
    if line.kind == classify.MATH:
        # Parts of a fraction are out of order vertically, so only a real jump ends a formula.
        return line.y0 - prev.y1 > h * 1.5 or prev.y0 - line.y1 > h * 3
    if (prev.inline or line.inline) and line.y0 - prev.y1 <= h * 0.7:
        return False
    gap = line.y0 - prev.y1
    moved_back_up = line.y0 < prev.y0 - h * 0.5
    ends_sentence = prev.text.rstrip().endswith(_SENTENCE_END)

    if moved_back_up:
        # Column or block jump: a sentence left unfinished continues there.
        return ends_sentence or line.x0 <= prev.x0
    if gap > h * 0.7:
        return True
    if line.x0 > left + h * 0.8 and line.x0 > prev.x0 + h * 0.8:
        return True  # first-line indent
    width = max(right - left, column, 1.0)
    fill = (prev.x1 - left) / width
    if width > h * 8:  # the run is wide enough for fill ratios to mean anything
        if fill < 0.7:
            return True
        if fill < 0.92 and ends_sentence:
            return True
    return False


def open_book(data: bytes, filename: str, mode: str = "translate") -> dict:
    """mode: 'translate' reads the book in two halves with a translation on the right,
    'original' only shows the original. It is set when the book is first opened and kept."""
    book_id = hashlib.sha256(data).hexdigest()[:16]
    if store.get_meta(book_id):  # known book: keeps its reading position and translations
        return store.update_meta(book_id, lambda m: m.update(opened=time.time()))

    store.revive_book(book_id)
    folder = store.book_dir(book_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "book.pdf"
    path.write_bytes(data)
    try:
        with _fitz_lock, fitz.open(path) as doc:
            if doc.needs_pass:
                raise ValueError("PDF защищён паролем")
            if doc.page_count == 0:
                raise ValueError("В PDF нет страниц")
            doc_meta = doc.metadata or {}
            toc = [[lvl, title, page] for lvl, title, page in doc.get_toc()][:300]
            furniture = _detect_furniture(doc)
            scanned = _count_scanned(doc)
            meta = {
                "id": book_id,
                "filename": filename,
                "title": (doc_meta.get("title") or "").strip() or Path(filename).stem,
                "author": (doc_meta.get("author") or "").strip(),
                "page_count": doc.page_count,
                "toc": toc,
                "furniture": sorted(furniture),
                "furniture_version": LAYOUT_VERSION,
                "scanned_pages": scanned,
                "last_page": 0,
                "shelf": "reading",
                "mode": mode,
                "opened": time.time(),
            }
    except Exception as exc:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"Не удалось прочитать PDF: {exc}") from exc
    store.save_meta(meta)
    return meta


def _detect_furniture(doc: fitz.Document) -> set[str]:
    counts: Counter[str] = Counter()
    for page in doc:
        seen = set()
        for line in _text_lines(page):
            key = _furniture_key(line, page.rect.height)
            if key and len(key) > 1:
                seen.add(key)
        counts.update(seen)
    # A fixed count, not a share of the book: a chapter's running header appears only in that chapter.
    threshold = 4 if doc.page_count >= 20 else 3
    return {key for key, n in counts.items() if n >= threshold}


def _upgrade_furniture(book_id: str, meta: dict) -> dict:
    """Books opened before LAYOUT_VERSION was raised keep their old list of running headers."""
    if meta.get("furniture_version") == LAYOUT_VERSION:
        return meta
    with _fitz_lock, fitz.open(_pdf_path(book_id)) as doc:
        found = _detect_furniture(doc)
    return store.update_meta(book_id, lambda m: m.update(
        furniture=sorted(set(m.get("furniture", [])) | found), furniture_version=LAYOUT_VERSION))


def _count_scanned(doc: fitz.Document) -> int:
    return sum(1 for page in doc if _needs_ocr(page))


def _needs_ocr(page: fitz.Page) -> bool:
    return len(page.get_text("words", flags=_WORD_FLAGS)) < 5 and bool(page.get_images())


def _learn_scan_furniture(book_id: str, lines: list[Line], page_h: float) -> dict:
    """Scans have no text until OCR runs, so running headers are learned page by page:
    a margin line seen on two scanned pages counts as furniture. The very first page
    with a header keeps it, since nothing is known yet at that point."""
    def learn(meta: dict) -> None:
        counts = meta.setdefault("scan_margins", {})
        furniture = set(meta.get("furniture", []))
        for line in lines:
            key = _furniture_key(line, page_h)
            if key and len(key) > 1:
                counts[key] = counts.get(key, 0) + 1
                if counts[key] >= 2:
                    furniture.add(key)
        meta["furniture"] = sorted(furniture)

    return store.update_meta(book_id, learn)


def get_layout(book_id: str, page_no: int) -> dict:
    """Layout for one page, cached on disk. May run OCR, which takes a few seconds."""
    path = store.layout_path(book_id, page_no)
    cached = store.read_json(path)
    if cached and cached.get("version") == LAYOUT_VERSION:
        return cached
    if cached and cached["source"] == "ocr":
        return _upgrade_scanned_layout(path, cached)
    meta = store.get_meta(book_id)
    if meta is None or not 0 <= page_no < meta["page_count"]:
        raise IndexError(page_no)
    meta = _upgrade_furniture(book_id, meta)
    figure_boxes: list[tuple] = []

    with _fitz_lock, fitz.open(_pdf_path(book_id)) as doc:
        page = doc[page_no]
        w, h = page.rect.width, page.rect.height
        if _needs_ocr(page):
            source = "ocr"
            zoom = 220 / 72
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False)
            samples, pw, ph = bytes(pix.samples), pix.width, pix.height
            lines = None
        else:
            source = "text"
            lines = _text_lines(page)
            figure_boxes = _figure_boxes(page)
            figure_boxes += _caption_figure_boxes(page, lines, figure_boxes)

    if lines is None:
        lines = [Line(*line) for line in ocr.recognize(samples, pw, ph, 1 / zoom)]
        meta = _learn_scan_furniture(book_id, lines, h)
    words, paragraphs = build_layout(lines, w, h, set(meta.get("furniture", [])), figure_boxes)
    layout = {
        "version": LAYOUT_VERSION,
        "page": page_no,
        "width": w,
        "height": h,
        "source": source if words else "empty",
        "words": words,
        "paragraphs": paragraphs,
        "reference": classify.is_reference_page(paragraphs),
    }
    before = [p["text"] for p in cached["paragraphs"] if p.get("kind") != classify.FIGURE] if cached else None
    if before is not None and before != [p["text"] for p in paragraphs if p["kind"] != classify.FIGURE]:
        _carry_translations(book_id, page_no, cached, layout)
    store.write_json(path, layout)
    return layout


def _upgrade_scanned_layout(path: Path, cached: dict) -> dict:
    """Keep the paragraphs of a scan as they are: repeating OCR would be slow for nothing."""
    for para in cached["paragraphs"]:
        para.setdefault("kind", classify.TEXT)
    cached["reference"] = classify.apply_paragraph_kinds(cached["paragraphs"])
    cached["version"] = LAYOUT_VERSION
    store.write_json(path, cached)
    return cached


def _prose_neighbours(layout: dict) -> dict[str, tuple[str | None, str | None]]:
    """For each paragraph sent to the model, the texts of those before and after it: a translation
    joins a sentence across them, so it holds only while they stay the same."""
    prose = [p for p in layout["paragraphs"] if p.get("kind", classify.TEXT) == classify.TEXT]
    return {p["text"]: (prose[n - 1]["text"] if n else None, prose[n + 1]["text"] if n + 1 < len(prose) else None)
            for n, p in enumerate(prose)}


def _carry_translations(book_id: str, page_no: int, old: dict, new: dict) -> None:
    """The page was split anew, so paragraph and word numbers may have moved. A paragraph whose text
    and neighbours are unchanged keeps its translation and its word links under its new numbers; the
    others go and are translated again. A refresh in progress for the page starts over. When the
    page now ends differently, the start of the next page may continue its last sentence, so that
    paragraph is translated again too."""
    old_paragraphs = {str(p["id"]): p for p in old["paragraphs"]}
    old_around, new_around = _prose_neighbours(old), _prose_neighbours(new)
    new_by_text: dict[tuple[str, str], dict] = {}
    for para in new["paragraphs"]:
        if para["kind"] != classify.FIGURE:
            new_by_text.setdefault((para["kind"], para["text"]), para)
    new_word = {(w["t"], tuple(w["boxes"][0])): w["i"] for w in new["words"]}
    word_moves = {w["i"]: new_word.get((w["t"], tuple(w["boxes"][0]))) for w in old["words"]}
    folder = store.book_dir(book_id) / "translations"
    for path in folder.glob(f"*/{page_no:05d}.refresh.json"):
        path.unlink(missing_ok=True)
    for path in folder.glob(f"*/{page_no:05d}.json"):
        saved = (store.read_json(path) or {}).get("paragraphs", {})
        moved = {}
        for pid, entry in saved.items():
            para = old_paragraphs.get(pid)
            target = para and new_by_text.get((para.get("kind", classify.TEXT), para["text"]))
            if not target:
                continue
            # Only a translation that joins a sentence across paragraphs depends on its neighbours.
            before, after = old_around.get(para["text"], (None, None)), new_around.get(para["text"], (None, None))
            open_end = not para["text"].rstrip().endswith(_SENTENCE_END)
            runs_on = open_end and any(nxt and nxt[:1].islower() for nxt in (before[1], after[1]))
            joins = entry.get("continued") or entry.get("joined") or runs_on
            if target["kind"] == classify.TEXT and joins and before != after:
                continue
            entry = dict(entry)
            if "links" in entry:
                links = [[[word_moves.get(i) for i in src], tgt] for src, tgt in entry["links"]]
                if all(i is not None for src, _ in links for i in src):
                    entry["links"] = links
                else:
                    del entry["links"]  # made again when the reader points at it
            moved[str(target["id"])] = entry
        store.write_json(path, {**(store.read_json(path) or {}), "paragraphs": moved})
    last = lambda layout: next((p["text"] for p in reversed(layout["paragraphs"])
                                if p.get("kind", classify.TEXT) == classify.TEXT), None)
    following = store.read_json(store.layout_path(book_id, page_no + 1))
    tail = last(new)
    if last(old) != tail and tail and not tail.rstrip().endswith(_SENTENCE_END) and following:
        first = next((p for p in following["paragraphs"] if p.get("kind", classify.TEXT) == classify.TEXT), None)
        for path in folder.glob(f"*/{page_no + 1:05d}.json") if first else ():
            data = store.read_json(path) or {}
            if data.get("paragraphs", {}).pop(str(first["id"]), None) is not None:
                store.write_json(path, data)


def render_page(book_id: str, page_no: int, scale: float) -> bytes:
    scale = min(max(scale, 0.5), 4.0)
    with _fitz_lock, fitz.open(_pdf_path(book_id)) as doc:
        if not 0 <= page_no < doc.page_count:
            raise IndexError(page_no)
        pix = doc[page_no].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        return pix.tobytes("png")


def first_pages_text(book_id: str, count: int = 6, max_words: int = 1800) -> str:
    """Opening text for the quick profile. Uses text-layer pages and OCR as needed."""
    meta = store.get_meta(book_id)
    parts: list[str] = []
    total = 0
    for n in range(min(count, meta["page_count"])):
        for para in translatable(get_layout(book_id, n)):
            parts.append(para["text"])
            total += len(para["words"])
            if total >= max_words:
                return "\n".join(parts)
    return "\n".join(parts)
