"""Shelves, deleting a book and the reading tracker (docs/reading-tracker.md). No model is involved."""
import datetime as dt

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import main, marks, notes, pdf, store, tracker
from app.engine import Engine

DAY = dt.date(2026, 11, 14)


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    engine = Engine()
    monkeypatch.setattr(main, "engine", engine)
    return TestClient(main.app), engine


def make_book(text="A page of the book.", pages=3):
    doc = pymupdf.open()
    for n in range(pages):
        doc.new_page().insert_text((72, 100), f"{text} {n}")
    return doc.tobytes()


def upload(http, data, name="book.pdf"):
    return http.post("/api/books", files={"file": (name, data, "application/pdf")}).json()


def read(book, pages, day):
    for page in pages:
        tracker.record(book, page, "Книга", day)


# --- shelves ---------------------------------------------------------------------

def test_new_book_is_being_read_and_moves_between_shelves(library):
    http, _ = library
    book = upload(http, make_book())
    assert book["shelf"] == "reading"
    assert http.patch(f"/api/books/{book['id']}", json={"shelf": "want"}).json()["shelf"] == "want"
    assert http.get("/api/books").json()[0]["shelf"] == "want"
    assert http.patch(f"/api/books/{book['id']}", json={"shelf": "прочее"}).status_code == 400


def test_reading_a_book_from_another_shelf_brings_it_back(library):
    http, _ = library
    book = upload(http, make_book())
    http.patch(f"/api/books/{book['id']}", json={"shelf": "paused"})
    http.post("/api/reading", json={"book": book["id"], "page": 1})
    assert http.get(f"/api/books/{book['id']}").json()["shelf"] == "reading"


# --- deleting --------------------------------------------------------------------

def test_delete_takes_everything_about_the_book(library):
    http, engine = library
    keep = upload(http, make_book("Another book."), "keep.pdf")
    book = upload(http, make_book())
    book_id = book["id"]
    pdf.get_layout(book_id, 0)
    store.write_json(store.translation_path(book_id, "m", 0), {"paragraphs": {"0": {"text": "перевод"}}})
    notes.add(book_id, 0, "note", "заметка")
    marks.put(book_id, "mark0001", {"page": 0, "tool": "rect", "color": "#ff0000", "points": [[0.1, 0.1], [0.2, 0.2]], "text": "", "size": 14})
    http.post("/api/reading", json={"book": book_id, "page": 0})
    engine.focus(book_id, 0)

    assert http.delete(f"/api/books/{book_id}").json() == {"ok": True}
    assert not store.book_dir(book_id).exists()
    assert [b["id"] for b in http.get("/api/books").json()] == [keep["id"]]
    assert http.get(f"/api/books/{book_id}").status_code == 404
    assert engine._book is None  # the worker stopped working on it
    # A step that was already under way cannot bring the folder back.
    store.write_json(store.translation_path(book_id, "m", 1), {"paragraphs": {}})
    assert not store.book_dir(book_id).exists()
    # Its pages stay in the calendar, its name does not.
    history = http.get("/api/reading").json()["history"]
    assert history[0]["pages"] == 1 and history[0]["books"][0]["title"] is None
    assert http.delete(f"/api/books/{book_id}").status_code == 404


def test_the_same_pdf_can_be_added_again_after_deleting(library):
    http, _ = library
    data = make_book()
    book = upload(http, data)
    http.delete(f"/api/books/{book['id']}")
    again = upload(http, data)
    assert again["id"] == book["id"] and again["last_page"] == 0
    store.write_json(store.translation_path(again["id"], "m", 0), {"paragraphs": {}})
    assert store.translation_path(again["id"], "m", 0).exists()


# --- tracker ---------------------------------------------------------------------

def test_a_page_counts_once_a_day(library):
    read("b", [1, 1, 2], DAY)
    read("b", [1], DAY + dt.timedelta(days=1))
    days = tracker.summary(DAY + dt.timedelta(days=1))["days"]
    assert days[DAY.isoformat()] == 2 and days[(DAY + dt.timedelta(days=1)).isoformat()] == 1


def test_pages_of_different_books_add_up(library):
    read("a", [0, 1, 2], DAY)
    read("b", [0, 1], DAY)
    s = tracker.summary(DAY)
    assert s["today"] == 5 and s["streak"] == 1


def test_streak_needs_five_pages_a_day_and_survives_until_today_is_read(library):
    for back, pages in [(3, 5), (2, 7), (1, 30)]:
        read("b", range(pages), DAY - dt.timedelta(days=back))
    s = tracker.summary(DAY)
    assert s["today"] == 0 and s["streak"] == 3  # not broken in the morning
    read("b", range(4), DAY)
    assert tracker.summary(DAY)["streak"] == 3  # four pages are not a day yet
    read("b", [10], DAY)
    assert tracker.summary(DAY)["streak"] == 4
    assert tracker.summary(DAY + dt.timedelta(days=2))["streak"] == 0  # a missed day breaks it


def test_best_streak_is_kept(library):
    for back in (10, 9, 8, 7, 3):
        read("b", range(5), DAY - dt.timedelta(days=back))
    s = tracker.summary(DAY)
    assert s["best"] == 4 and s["streak"] == 0 and s["active_days"] == 5


def test_calendar_covers_a_year_and_history_the_last_reading_days(library):
    read("b", range(6), DAY - dt.timedelta(days=400))
    read("b", range(2), DAY - dt.timedelta(days=1))
    s = tracker.summary(DAY)
    assert list(s["days"]) == [(DAY - dt.timedelta(days=1)).isoformat()]
    assert s["levels"] == [5, 15, 30, 50] and s["goal"] == 5
    assert [h["date"] for h in s["history"]][0] == (DAY - dt.timedelta(days=1)).isoformat()


def test_the_reading_day_ends_at_five_in_the_morning():
    assert tracker.reading_day(dt.datetime(2026, 11, 16, 0, 30)) == dt.date(2026, 11, 15)  # still the evening
    assert tracker.reading_day(dt.datetime(2026, 11, 16, 4, 59)) == dt.date(2026, 11, 15)
    assert tracker.reading_day(dt.datetime(2026, 11, 16, 5, 0)) == dt.date(2026, 11, 16)
    assert tracker.reading_day(dt.datetime(2026, 11, 16, 23, 59)) == dt.date(2026, 11, 16)


def test_pages_after_midnight_count_for_the_evening_before(library, monkeypatch):
    monkeypatch.setattr(tracker, "reading_day", lambda now=None: dt.date(2026, 11, 15))  # 00:30 on the 16th
    read("b", range(5), None)
    assert tracker.summary()["today"] == 5 and tracker.summary()["date"] == "2026-11-15"


def test_reading_endpoint_checks_the_page(library):
    http, _ = library
    book = upload(http, make_book())
    assert http.post("/api/reading", json={"book": book["id"], "page": 99}).status_code == 400
    s = http.post("/api/reading", json={"book": book["id"], "page": 0}).json()
    assert s["today"] == 1 and s["history"][0]["books"][0]["title"] == book["title"]
