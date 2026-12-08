"""Every book is opened either for translation or as the original only.

The choice is made once, right after the file is picked, and kept with the book: an
original-only book is never translated, studied or linked in the background. Its chat still
works, from the nearest five pages before and after the one being read.
"""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import llm, pdf, store
from app.engine import Engine
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    return TestClient(app)


def make_pdf(pages: int, marker: str) -> bytes:
    doc = pymupdf.open()
    for n in range(pages):
        doc.new_page().insert_text((72, 100), f"{marker} page {n} has some ordinary words in it.")
    return doc.tobytes()


def upload(client, data, mode=None, name="book.pdf"):
    files = {"file": (name, data, "application/pdf")}
    if mode is not None:
        files["mode"] = (None, mode)
    resp = client.post("/api/books", files=files)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_upload_without_a_mode_is_translated(client):
    assert upload(client, make_pdf(3, "alpha"))["mode"] == "translate"


def test_original_mode_is_kept_and_shown_everywhere(client):
    book = upload(client, make_pdf(3, "alpha"), "original")
    assert book["mode"] == "original"
    assert client.get(f"/api/books/{book['id']}").json()["mode"] == "original"
    assert client.get("/api/books").json()[0]["mode"] == "original"


def test_the_mode_is_final_when_the_same_file_is_opened_again(client):
    data = make_pdf(3, "alpha")
    first = upload(client, data, "original")
    again = upload(client, data, "translate", "renamed.pdf")
    assert again["id"] == first["id"] and again["mode"] == "original"


def test_books_from_before_the_choice_are_translated(client):
    book = upload(client, make_pdf(3, "alpha"))
    store.update_meta(book["id"], lambda m: m.pop("mode", None))
    assert client.get(f"/api/books/{book['id']}").json()["mode"] == "translate"


def test_unknown_mode_is_refused(client):
    resp = client.post("/api/books", files={
        "file": ("book.pdf", make_pdf(2, "alpha"), "application/pdf"), "mode": (None, "both")})
    assert resp.status_code == 400


def test_status_of_an_original_book_has_no_translation_progress(client):
    book = upload(client, make_pdf(3, "alpha"), "original")
    status = client.get(f"/api/status?book={book['id']}").json()
    assert status["mode"] == "original"
    assert "analysis" not in status and "translated" not in status and "translate_all" not in status


def test_translation_actions_are_refused_for_an_original_book(client):
    book = upload(client, make_pdf(3, "alpha"), "original")
    book_id = book["id"]
    assert client.post(f"/api/books/{book_id}/translate-all", json={"on": True}).status_code == 400
    assert client.post(f"/api/books/{book_id}/pages/0/retranslate").status_code == 400
    assert client.post(f"/api/books/{book_id}/export-parallel.pdf", json={}).status_code == 400


def test_hover_asks_for_no_word_links(client):
    book = upload(client, make_pdf(3, "alpha"), "original")
    resp = client.post(f"/api/books/{book['id']}/pages/0/paragraphs/0/align")
    assert resp.json() == {"pending": False}


def test_the_worker_does_nothing_for_an_original_book(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    book = pdf.open_book(make_pdf(3, "alpha"), "book.pdf", "original")["id"]
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    assert engine._next_step() is None
    # The chat still gets its turn.
    engine.ask(book, 0, "вопрос", "")
    assert engine._next_step() == engine._do_ask


def test_a_question_in_original_mode_sees_five_pages_each_way(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    for n in range(20):
        doc.new_page().insert_text((72, 100), f"Page marker {n} talks about the model in detail.")
    book = pdf.open_book(doc.tobytes(), "book.pdf", "original")["id"]
    prompts = []
    monkeypatch.setattr(llm, "chat", lambda model, system, user, **k: prompts.append(user) or "ответ")
    engine = Engine()
    engine.touch()
    engine.focus(book, 10)
    answer_id = engine.ask(book, 10, "О чём здесь?", "")
    engine._do_ask()
    assert engine.answers[answer_id]["status"] == "done"
    shown = {n for n in range(20) if f"Page marker {n} " in prompts[0]}
    assert shown == set(range(5, 16))
    assert "Other excerpts" not in prompts[0]
