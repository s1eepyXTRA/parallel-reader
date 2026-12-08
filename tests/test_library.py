"""Library behaviour through the HTTP API. The engine thread is not started here."""
import threading

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import store
from app.main import app


def make_pdf(pages: int, marker: str) -> bytes:
    doc = pymupdf.open()
    for n in range(pages):
        doc.new_page().insert_text((72, 100), f"{marker} page {n} has some ordinary words in it.")
    return doc.tobytes()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    return TestClient(app)


def upload(client, data, name="book.pdf"):
    resp = client.post("/api/books", files={"file": (name, data, "application/pdf")})
    assert resp.status_code == 200
    return resp.json()


def focus(client, book_id, page):
    assert client.post(f"/api/books/{book_id}/focus", json={"page": page}).status_code == 200


def test_reopening_a_known_file_returns_to_last_page(client):
    data = make_pdf(10, "alpha")
    book = upload(client, data)
    assert book["last_page"] == 0
    focus(client, book["id"], 7)
    assert upload(client, data, "renamed.pdf")["last_page"] == 7


def test_two_books_keep_separate_positions(client):
    first = upload(client, make_pdf(10, "alpha"))
    second = upload(client, make_pdf(20, "beta"))
    focus(client, first["id"], 3)
    focus(client, second["id"], 15)
    pages = {b["id"]: b["last_page"] for b in client.get("/api/books").json()}
    assert pages == {first["id"]: 3, second["id"]: 15}


def test_list_shows_most_recently_read_first(client):
    first = upload(client, make_pdf(3, "alpha"))
    second = upload(client, make_pdf(3, "beta"))
    focus(client, second["id"], 1)
    focus(client, first["id"], 1)
    assert [b["id"] for b in client.get("/api/books").json()] == [first["id"], second["id"]]


def test_position_is_clamped_to_the_book(client):
    book = upload(client, make_pdf(3, "alpha"))
    focus(client, book["id"], 99)
    assert client.get(f"/api/books/{book['id']}").json()["last_page"] == 2


def test_concurrent_meta_updates_lose_nothing(client):
    """The reader's position and the worker's scan learning write the same file."""
    book = upload(client, make_pdf(3, "alpha"))
    book_id = book["id"]

    def bump(field):
        for _ in range(200):
            store.update_meta(book_id, lambda m: m.update({field: m.get(field, 0) + 1}))

    threads = [threading.Thread(target=bump, args=(f,)) for f in ("a", "b", "a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    meta = store.get_meta(book_id)
    assert (meta["a"], meta["b"]) == (400, 400)
