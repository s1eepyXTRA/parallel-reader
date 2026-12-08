"""The book as a PDF of spreads: each original page on the left, its translation on the right.

The left half is the page itself, with the reader's marks. The right half is laid out from the
translation the way the reader sees it: prose, code with translated comments, and formulas and
figures cut out of the page. It keeps the book's own margins, mirrored, and the reader's paragraph
settings: font, first-line indent, space between paragraphs, alignment and line spacing. A long
translation is set smaller so that it fits its page.
"""
from __future__ import annotations

import html
import os
import re
import statistics
from pathlib import Path
from typing import Callable

import pymupdf as fitz

from . import classify, marks, pdf, store

MARGIN = 36.0               # when the book's own margins cannot be measured
MARGIN_SAMPLE = 60          # pages measured for them
CROP_SCALE = 2.0
CROP_QUALITY = 85
HEADING_WORDS = 10
_FONT_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
# Fonts with Cyrillic letters: the ones built into PDF readers have none.
# The reader's choices in "Вид" (app.js FONTS): regular, bold and italic files of each.
_FAMILIES = {
    "serif": ("georgia.ttf", "georgiab.ttf", "georgiai.ttf"),
    "sans": ("segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf"),
    "wide": ("verdana.ttf", "verdanab.ttf", "verdanai.ttf"),
}
_MONO = "consola.ttf"
DEFAULT_VIEW = {"indent": 0.0, "gap": 1.0, "align": "justify", "family": "serif", "line_height": 1.45}
BODY_SIZE = 10.5
_CSS = """
* { font-family: body, serif; font-size: %(size)spt; line-height: %(line_height)s; }
p { margin: 0 0 %(gap)sem 0; text-align: %(align)s; text-indent: %(indent)sem; }
p.heading { font-weight: bold; text-align: left; text-indent: 0; margin-top: 4pt; }
p.muted, p.plain { text-indent: 0; }
p.muted { color: #777777; font-style: italic; }
p.plain { color: #777777; font-size: 9pt; text-align: left; }
pre { font-family: mono, monospace; font-size: 8.5pt; line-height: 1.3; margin: 0 0 6pt 0; white-space: pre-wrap; }
div.crop { text-align: center; margin: 2pt 0 8pt 0; }

"""
_END = re.compile(r'[.!?:;…»"”)}=]$')

Loader = Callable[[int], dict]


def _css(view: dict) -> str:
    view = {**DEFAULT_VIEW, **{k: v for k, v in (view or {}).items() if v is not None}}
    regular, bold, italic = _FAMILIES.get(view["family"], _FAMILIES["serif"])
    rules = []
    for family, weight, style, name in [("body", "normal", "normal", regular), ("body", "bold", "normal", bold),
                                        ("body", "normal", "italic", italic), ("mono", "normal", "normal", _MONO)]:
        if (_FONT_DIR / name).exists():
            rules.append(f"@font-face {{ font-family: {family}; font-weight: {weight}; font-style: {style}; src: url({name}); }}")
    values = {
        "size": BODY_SIZE,
        "line_height": min(max(float(view["line_height"]), 1.0), 2.5),
        "gap": min(max(float(view["gap"]), 0.0), 3.0),
        "indent": min(max(float(view["indent"]), 0.0), 4.0),
        "align": "justify" if view["align"] == "justify" else "left",
    }
    return "\n".join(rules) + _CSS % values


def _text_area(book_id: str) -> tuple[float, float, float, float] | None:
    """Where the book's text sits on its pages, as fractions: the typical edges of the words on
    the pages read so far. The translation keeps the same margins."""
    edges = []
    for path in sorted((store.book_dir(book_id) / "layout").glob("?????.json"))[:MARGIN_SAMPLE]:
        layout = store.read_json(path) or {}
        boxes = [box for para in layout.get("paragraphs", []) if para.get("kind", classify.TEXT) == classify.TEXT
                 for i in para.get("words", []) for box in layout["words"][i]["boxes"]]
        if len(boxes) >= 20:
            edges.append((min(b[0] for b in boxes), min(b[1] for b in boxes),
                          max(b[2] for b in boxes), max(b[3] for b in boxes)))
    if len(edges) < 3:
        return None
    left, top, right, bottom = (statistics.median(e[n] for e in edges) for n in range(4))
    if right - left < 0.3 or bottom - top < 0.3:
        return None
    return left, top, right, bottom


def _translation_box(width: float, height: float, area) -> fitz.Rect:
    if area is None:
        return fitz.Rect(width + MARGIN, MARGIN, width * 2 - MARGIN, height - MARGIN)
    left, top, right, bottom = area
    # The bottom margin can give a little: translations run longer than the original.
    return fitz.Rect(width + left * width, top * height, width + right * width,
                     max(bottom * height, height - top * height))


def _is_heading(entry: dict, text: str) -> bool:
    """The same rule as the reader's view (app.js): a short line that does not end a sentence."""
    words = sum(1 for t in entry.get("tokens", []) if "i" in t)
    return words <= HEADING_WORDS and not _END.search(text.strip()) and "=" not in text


def _labelled_pixmap(page: fitz.Page, clip: fitz.Rect, labels: list[tuple[list, str, int]]) -> fitz.Pixmap:
    """The figure with each translated label written over its English original, as in the reader."""
    sheet = fitz.open()
    try:
        canvas = sheet.new_page(width=clip.width, height=clip.height)
        canvas.show_pdf_page(canvas.rect, page.parent, page.number, clip=clip)
        font = str(_FONT_DIR / "arial.ttf") if (_FONT_DIR / "arial.ttf").exists() else None
        width, height = page.rect.width, page.rect.height
        for box, text, lines in labels:
            area = fitz.Rect(box[0] * width - clip.x0, box[1] * height - clip.y0,
                             box[2] * width - clip.x0, box[3] * height - clip.y0)
            size = area.height / lines / 1.18
            area.x1 = min(max(area.x1, area.x0 + area.width * 1.6), canvas.rect.x1)  # Russian runs longer
            for _ in range(8):  # smaller until it fits
                trial = fitz.Rect(area.x0, area.y0, area.x1, canvas.rect.y1)
                spare = canvas.insert_textbox(trial, text, fontsize=size, fontname="arial" if font else "helv",
                                              fontfile=font, render_mode=3)  # invisible: only measures
                used = trial.height - spare
                if spare >= 0 and used <= max(area.height * 1.6, size * 1.3):
                    break
                size *= 0.88
            cover = fitz.Rect(area.x0 - 1, area.y0, area.x1, max(area.y1, area.y0 + used + 1))
            canvas.draw_rect(cover, color=None, fill=(1, 1, 1))
            canvas.insert_textbox(fitz.Rect(area.x0, area.y0, area.x1, canvas.rect.y1), text, fontsize=size,
                                  fontname="arial" if font else "helv", fontfile=font, color=(0.12, 0.12, 0.12))
        return canvas.get_pixmap(matrix=fitz.Matrix(CROP_SCALE, CROP_SCALE), alpha=False)
    finally:
        sheet.close()


def _crop(page: fitz.Page, boxes: list, archive: fitz.Archive, name: str, column: float, labels=()) -> str:
    width, height = page.rect.width, page.rect.height
    pad = 0.004
    clip = fitz.Rect(max(min(b[0] for b in boxes) - pad, 0) * width, max(min(b[1] for b in boxes) - pad, 0) * height,
                     min(max(b[2] for b in boxes) + pad, 1) * width, min(max(b[3] for b in boxes) + pad, 1) * height)
    if clip.is_empty:
        return ""
    if labels:
        pix = _labelled_pixmap(page, clip, list(labels))
    else:
        pix = page.get_pixmap(matrix=fitz.Matrix(CROP_SCALE, CROP_SCALE), clip=clip, alpha=False)
    archive.add(pix.tobytes("jpeg", jpg_quality=CROP_QUALITY), name)  # PNG made a 400-page book 200 MB
    return f'<div class="crop"><img src="{name}" width="{min(clip.width, column):.0f}"/></div>'


def _page_html(book_id: str, number: int, page: fitz.Page, saved: dict, archive: fitz.Archive, column: float) -> str:
    layout_file = store.book_dir(book_id) / "layout" / f"{number:05d}.json"
    if not layout_file.exists():  # never opened or translated: reading it now could mean OCR
        return '<p class="muted">Эта страница ещё не переведена.</p>'
    layout = pdf.get_layout(book_id, number)
    parts = []
    for para in pdf.in_reading_order(layout):
        kind = para.get("kind", classify.TEXT)
        entry = saved.get(str(para["id"])) or {}
        name = f"p{number}-{para['id']}.jpg"
        if kind == classify.FIGURE:
            russian = entry.get("labels") or []
            labels = [(label["box"], russian[n], label["lines"]) for n, label in enumerate(para.get("labels", []))
                      if n < len(russian) and russian[n] and russian[n] != label["text"]]
            parts.append(_crop(page, [para["box"]], archive, name, column, labels))
        elif kind in (classify.MATH, classify.TABLE):
            boxes = [box for i in para["words"] for box in layout["words"][i]["boxes"]]
            parts.append(_crop(page, boxes, archive, name, column) if boxes else "")
        elif kind == classify.CODE:
            parts.append(f"<pre>{html.escape(entry.get('code_text') or para['text'])}</pre>")
        elif kind != classify.TEXT:
            parts.append(f'<p class="plain">{html.escape(para["text"])}</p>')
        elif entry.get("joined"):
            continue  # its words are in the translation of the sentence before it
        elif entry.get("text"):
            text = entry["text"]
            css = ' class="heading"' if _is_heading(entry, text) else ""
            parts.append(f"<p{css}>{html.escape(text)}</p>")
        else:
            parts.append(f'<p class="muted">{html.escape(para["text"])}</p>')  # not translated yet
    return "\n".join(parts) or '<p class="muted">На этой странице нет текста для перевода.</p>'


def export(book_id: str, load: Loader, view: dict | None = None) -> bytes:
    """load(page) gives that page's saved translation paragraphs; view is the reader's settings."""
    css = _css(view)
    area = _text_area(book_id)
    with pdf._fitz_lock:
        source = fitz.open(stream=marks.export_pdf(book_id), filetype="pdf")
        if hasattr(source, "bake"):
            source.bake()  # highlights and note icons are annotations; the copied page needs them as drawing
        out = fitz.open()
        try:
            for number in range(source.page_count):
                page = source[number]
                width, height = page.rect.width, page.rect.height
                spread = out.new_page(width=width * 2, height=height)
                spread.show_pdf_page(fitz.Rect(0, 0, width, height), source, number)
                spread.draw_line(fitz.Point(width, 0), fitz.Point(width, height), color=(0.8, 0.8, 0.8), width=0.6)
                archive = fitz.Archive(str(_FONT_DIR)) if _FONT_DIR.exists() else fitz.Archive()
                box = _translation_box(width, height, area)
                body = _page_html(book_id, number, page, load(number), archive, box.width)
                spread.insert_htmlbox(box, body, css=css, archive=archive, scale_low=0)
            # Each page embeds its fonts again; one shared subset of each keeps the file near the book's size.
            out.subset_fonts()
            return out.tobytes(garbage=4, deflate=True)
        finally:
            out.close()
            source.close()
