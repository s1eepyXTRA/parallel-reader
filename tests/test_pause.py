"""The worker runs only while a browser tab is open."""
import threading
import time

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import engine as engine_module, pdf, store
from app.engine import VIEWER_TIMEOUT, Engine
from app.main import app


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "A paragraph of ordinary words.")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    return Engine(), book


def test_no_work_before_any_tab_opens(setup):
    engine, book = setup
    engine.focus(book, 0)
    assert engine._next_step() is None


def test_work_runs_while_a_tab_is_open(setup):
    engine, book = setup
    engine.focus(book, 0)
    engine.touch()
    assert engine._next_step() is not None


def test_work_pauses_after_tabs_are_gone_and_resumes(setup, monkeypatch):
    engine, book = setup
    engine.focus(book, 0)
    engine.touch()
    now = time.monotonic()
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: now + VIEWER_TIMEOUT + 1)
    assert engine._next_step() is None
    engine.touch()
    assert engine._next_step() is not None


def test_slowed_background_tab_does_not_pause_work(setup, monkeypatch):
    """Browsers throttle hidden tabs to about one request a minute."""
    engine, book = setup
    engine.focus(book, 0)
    engine.touch()
    now = time.monotonic()
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: now + 65)
    assert engine._next_step() is not None


def test_returning_tab_wakes_the_sleeping_worker_at_once(setup):
    engine, _ = setup
    woke = threading.Event()

    def sleeper():
        with engine._cond:
            engine._cond.wait(timeout=5)
        woke.set()

    thread = threading.Thread(target=sleeper)
    thread.start()
    time.sleep(0.1)
    engine.touch()
    assert woke.wait(1)
    thread.join()


def test_pointing_at_text_counts_as_an_open_tab(setup, monkeypatch):
    engine, book = setup
    monkeypatch.setattr("app.main.engine", engine)
    assert not engine._has_viewer()
    TestClient(app).post(f"/api/books/{book}/pages/0/paragraphs/0/align")
    assert engine._has_viewer()


def test_asking_counts_as_an_open_tab(setup, monkeypatch):
    engine, book = setup
    monkeypatch.setattr("app.main.engine", engine)
    assert not engine._has_viewer()
    TestClient(app).post(f"/api/books/{book}/ask", json={"page": 0, "question": "вопрос"})
    assert engine._has_viewer()


def test_status_request_counts_as_an_open_tab(setup, monkeypatch):
    engine, _ = setup
    monkeypatch.setattr("app.main.engine", engine)
    assert not engine._has_viewer()
    TestClient(app).get("/api/status")
    assert engine._has_viewer()
