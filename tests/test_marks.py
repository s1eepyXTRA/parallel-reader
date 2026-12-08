"""Marks over the original and the exported PDF. No model is involved."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import main, marks, notes, pdf, store

RED = "#ff0000"


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "First page.")
    second = doc.new_page(width=400, height=600)
    second.set_rotation(90)
    return pdf.open_book(doc.tobytes(), "book.pdf")["id"]


def mark(tool="rect", points=((0.2, 0.2), (0.4, 0.4)), page=0, **extra):
    return {"page": page, "tool": tool, "color": RED, "points": [list(p) for p in points], "text": "", "size": 14, **extra}


def exported(book_id):
    return pymupdf.open(stream=marks.export_pdf(book_id), filetype="pdf")


def pixel(page, x, y):
    """The colour at this fraction of the page as it is seen."""
    pix = page.get_pixmap(alpha=False)
    return pix.pixel(int(x * pix.width), int(y * pix.height))


def test_marks_are_kept_replaced_and_removed(book):
    http = TestClient(main.app)
    url = f"/api/books/{book}/marks"
    assert http.put(f"{url}/abcdef12", json=mark()).status_code == 200
    assert http.put(f"{url}/abcdef12", json=mark("ellipse")).status_code == 200
    saved = http.get(url).json()
    assert [(m["id"], m["tool"]) for m in saved] == [("abcdef12", "ellipse")]
    assert http.delete(f"{url}/abcdef12").status_code == 200
    assert http.get(url).json() == []
    assert http.delete(f"{url}/abcdef12").status_code == 404


@pytest.mark.parametrize("bad", [
    mark("unknown"), mark(page=9), mark(color="red"), mark(points=((0.1, 0.1),)), mark(points=((0.1, 0.1), (2, 0.1))),
    mark("text", points=((0.1, 0.1),), text="  "), mark("highlight", points=((0.1, 0.1), (0.2, 0.2), (0.3, 0.3))),
])
def test_bad_marks_are_refused(book, bad):
    assert TestClient(main.app).put(f"/api/books/{book}/marks/abcdef12", json=bad).status_code == 400


def test_every_kind_is_drawn_with_cyrillic_text_and_notes_become_comments(book):
    for n, item in enumerate([
        mark("highlight", ((0.1, 0.1), (0.3, 0.12))),
        mark("underline", ((0.1, 0.2), (0.3, 0.22))),
        mark("arrow", ((0.1, 0.3), (0.4, 0.35))),
        mark("rect", ((0.5, 0.1), (0.7, 0.2))),
        mark("ellipse", ((0.5, 0.3), (0.7, 0.4))),
        mark("pen", ((0.1, 0.5), (0.2, 0.55), (0.3, 0.5))),
        mark("text", ((0.1, 0.7),), text="Важно!\nВторая строка"),
    ]):
        marks.put(book, f"mark{n:04d}", item)
    notes.add(book, 0, "note", "моя заметка", "цитата")
    notes.add(book, 0, "bookmark")
    with exported(book) as doc:
        page = doc[0]
        text = page.get_text().replace("\xa0", " ")
        assert "Важно!" in text and "Вторая строка" in text
        assert pixel(page, 0.6, 0.1) == (255, 0, 0)  # the rectangle's outline
        comments = [a for a in page.annots() if a.type[0] == pymupdf.PDF_ANNOT_TEXT]
        assert len(comments) == 1 and "моя заметка" in comments[0].info["content"]
        assert "цитата" in comments[0].info["content"]
        assert doc[1].get_text() == ""  # other pages are as they were


def test_marks_land_where_they_were_seen_on_a_turned_page(book):
    marks.put(book, "mark0001", mark("highlight", ((0.7, 0.1), (0.9, 0.3)), page=1))
    with exported(book) as doc:
        page = doc[1]
        assert page.rotation == 90
        assert pixel(page, 0.8, 0.2) != (255, 255, 255)
        assert pixel(page, 0.2, 0.8) == (255, 255, 255)


def test_highlighted_text_stays_dark(tmp_path, book):
    marks.put(book, "mark0001", mark("highlight", ((0.0, 0.0), (1.0, 0.3))))
    with exported(book) as doc:
        pix = doc[0].get_pixmap(alpha=False)
        darkest = min(sum(pix.pixel(x, y)) for x in range(70, 140) for y in range(88, 104))
        assert darkest < 150  # the words under the highlight
        assert pixel(doc[0], 0.8, 0.2) != (255, 255, 255)


def test_export_without_marks_is_the_book(book):
    with exported(book) as doc:
        assert doc.page_count == 2 and "First page." in doc[0].get_text()
