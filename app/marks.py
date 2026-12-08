"""Marks drawn over the original pages, and the book exported as a PDF with them on its pages.

Points are fractions of the page, so marks do not depend on zoom. Highlights and underlines keep
pairs of corners, one pair per line of text.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pymupdf as fitz

from . import notes, pdf, store

SHAPES = {"arrow", "rect", "ellipse"}
TEXT_MARKS = {"highlight", "underline"}
TOOLS = SHAPES | TEXT_MARKS | {"pen", "text"}
MAX_POINTS = 20000
LINE_WIDTH = 2.0
UNDERLINE_WIDTH = 1.5
HIGHLIGHT_OPACITY = 0.5
ARROW_LENGTH = 9.0  # the page's own points; app.js draws the same head
ARROW_HALF_WIDTH = 4.0
LINE_SPACING = 1.2


def _path(book_id: str) -> Path:
    return store.book_dir(book_id) / "marks.json"


def all_marks(book_id: str) -> list[dict]:
    return store.read_json(_path(book_id)) or []


def problem(mark: dict, page_count: int) -> str | None:
    """Why this mark cannot be kept, if so. Export draws whatever is stored, so it is checked here."""
    points = mark["points"]
    tool = mark["tool"]
    if tool not in TOOLS:
        return "Неизвестный инструмент"
    if not 0 <= mark["page"] < page_count:
        return "Нет такой страницы"
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", mark["color"]):
        return "Неверный цвет"
    if not 4 <= mark["size"] <= 72:
        return "Неверный размер"
    if len(points) > MAX_POINTS or any(not (0 <= c <= 1) for point in points for c in point):
        return "Неверные координаты"
    fits = {
        "text": len(points) == 1 and bool(mark["text"].strip()),
        "pen": len(points) >= 2,
    }.get(tool, len(points) == 2 if tool in SHAPES else len(points) >= 2 and len(points) % 2 == 0)
    return None if fits else "Неполная пометка"


def put(book_id: str, mark_id: str, mark: dict) -> dict:
    """Adds the mark or replaces the one with this id. The browser picks ids, so undoing a deletion
    brings back the same mark."""
    saved = {**mark, "id": mark_id, "points": [[round(x, 5), round(y, 5)] for x, y in mark["points"]]}
    with store.lock:
        marks = [m for m in all_marks(book_id) if m["id"] != mark_id]
        marks.append(saved)
        store.write_json(_path(book_id), marks)
    return saved


def remove(book_id: str, mark_id: str) -> bool:
    with store.lock:
        marks = all_marks(book_id)
        left = [m for m in marks if m["id"] != mark_id]
        if len(left) == len(marks):
            return False
        store.write_json(_path(book_id), left)
    return True


# --- export ---------------------------------------------------------------------

def _font_file() -> str | None:
    """The PDF's built-in fonts have no Cyrillic letters."""
    path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    return str(path) if path.exists() else None


def _rgb(color: str) -> tuple[float, float, float]:
    return tuple(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))


def _draw(page: fitz.Page, shape: fitz.Shape, mark: dict, font: str | None) -> None:
    width, height = page.rect.width, page.rect.height
    turn = page.derotation_matrix  # marks are as seen on screen, drawing is on the unturned page
    color = _rgb(mark["color"])
    seen = [fitz.Point(x * width, y * height) for x, y in mark["points"]]
    points = [p * turn for p in seen]
    tool = mark["tool"]
    if tool == "highlight":
        for a, b in zip(points[::2], points[1::2]):
            # A real PDF highlight: viewers tint the letters' background instead of painting over them.
            annot = page.add_highlight_annot(fitz.Rect(a, b).normalize())
            annot.set_colors(stroke=color)
            annot.update(opacity=HIGHLIGHT_OPACITY)
    elif tool == "underline":
        for a, b in zip(seen[::2], seen[1::2]):
            bottom = max(a.y, b.y)
            shape.draw_line(fitz.Point(min(a.x, b.x), bottom) * turn, fitz.Point(max(a.x, b.x), bottom) * turn)
            shape.finish(color=color, width=UNDERLINE_WIDTH)
    elif tool == "rect":
        shape.draw_rect(fitz.Rect(points[0], points[1]).normalize())
        shape.finish(color=color, width=LINE_WIDTH)
    elif tool == "ellipse":
        shape.draw_oval(fitz.Rect(points[0], points[1]).normalize())
        shape.finish(color=color, width=LINE_WIDTH)
    elif tool == "pen":
        shape.draw_polyline(points)
        shape.finish(color=color, width=LINE_WIDTH, lineCap=1, lineJoin=1, closePath=False)
    elif tool == "arrow":
        _draw_arrow(shape, seen[0], seen[1], turn, color)
    elif tool == "text":
        size = mark["size"]
        for n, line in enumerate(mark["text"].split("\n")):
            at = fitz.Point(seen[0].x, seen[0].y + size + n * size * LINE_SPACING) * turn
            if font:
                shape.insert_text(at, line, fontname="arial", fontfile=font, fontsize=size, color=color, rotate=page.rotation)
            else:
                shape.insert_text(at, line, fontname="helv", fontsize=size, color=color, rotate=page.rotation)


def _draw_arrow(shape: fitz.Shape, start: fitz.Point, end: fitz.Point, turn: fitz.Matrix, color: tuple) -> None:
    length = abs(end - start) or 1.0
    along = (end - start) / length
    across = fitz.Point(-along.y, along.x)
    head = min(ARROW_LENGTH, length)
    base = end - along * head
    shape.draw_line(start * turn, base * turn)
    shape.finish(color=color, width=LINE_WIDTH, lineCap=1)
    corners = [end, base + across * ARROW_HALF_WIDTH, base - across * ARROW_HALF_WIDTH, end]
    shape.draw_polyline([p * turn for p in corners])
    shape.finish(color=color, fill=color, width=0.5, closePath=True)


def export_pdf(book_id: str) -> bytes:
    by_page: dict[int, list[dict]] = {}
    for mark in all_marks(book_id):
        by_page.setdefault(mark["page"], []).append(mark)
    notes_by_page: dict[int, list[dict]] = {}
    for note in notes.all_notes(book_id):
        if note["kind"] == "note":
            notes_by_page.setdefault(note["page"], []).append(note)
    font = _font_file()
    with pdf._fitz_lock, fitz.open(pdf._pdf_path(book_id)) as doc:
        for number in sorted(by_page.keys() | notes_by_page.keys()):
            if not 0 <= number < doc.page_count:
                continue
            page = doc[number]
            if not page.is_wrapped:  # so that a page's own drawing state cannot shift the marks
                page.wrap_contents()
            shape = page.new_shape()
            for mark in by_page.get(number, []):
                _draw(page, shape, mark, font)
            shape.commit(overlay=True)
            for n, note in enumerate(notes_by_page.get(number, [])):
                body = "\n\n".join(part for part in (note["quote"], note["text"]) if part)
                at = fitz.Point(page.rect.width - 26, 8 + n * 24) * page.derotation_matrix
                page.add_text_annot(at, body, icon="Note")
        return doc.tobytes(garbage=3, deflate=True)
