"""Word links are made only for the paragraph under the mouse. The model is faked."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import context, llm, pdf, store, translate
from app.engine import Engine, MAX_ALIGN_REQUESTS


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    for n in range(4):
        page = doc.new_page()
        for k in range(4):
            page.insert_text((72, 100 + k * 60), f"Paragraph {k} on page {n} goes here.")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book, {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 4,
                        "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION})
    calls = []
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "перевод")

    def fake_align(words, tokens, model):
        calls.append(words[0]["t"])
        return [[[words[0]["i"]], [0]]]

    monkeypatch.setattr(translate, "align", fake_align)
    engine = Engine()
    engine.touch()
    return engine, book, calls


def run_until_idle(engine, limit=100):
    for _ in range(limit):
        step = engine._next_step()
        if step is None:
            return
        step()
    raise AssertionError("engine did not go idle")


def links(engine, book, page):
    return {pid: e.get("links") for pid, e in engine.load_translation(book, "m", page)["paragraphs"].items()}


def test_no_links_are_made_without_hover(setup):
    engine, book, calls = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    assert calls == []
    assert all(v is None for v in links(engine, book, 0).values())
    assert len(links(engine, book, 0)) == 4


def test_hover_makes_links_for_that_paragraph_only(setup):
    engine, book, calls = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    assert engine.request_align(book, "m", 0, 2) is True
    run_until_idle(engine)
    result = links(engine, book, 0)
    assert result["2"] and result["0"] is None and result["1"] is None and result["3"] is None
    assert len(calls) == 1


def test_second_hover_on_the_same_paragraph_costs_nothing(setup):
    engine, book, calls = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    engine.request_align(book, "m", 0, 1)
    run_until_idle(engine)
    assert engine.request_align(book, "m", 0, 1) is False
    run_until_idle(engine)
    assert len(calls) == 1


def test_hover_before_translation_asks_for_nothing(setup):
    engine, book, _ = setup
    engine.focus(book, 0)
    assert engine.request_align(book, "m", 0, 0) is False


def test_newest_hover_goes_first_and_old_ones_are_dropped(setup):
    engine, book, calls = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    for pid in range(4):
        engine.request_align(book, "m", 0, pid)
    assert len(engine._align_requests) == MAX_ALIGN_REQUESTS
    engine._next_step()()
    assert links(engine, book, 0)["3"]  # the mouse is there now
    run_until_idle(engine)
    assert len(calls) == MAX_ALIGN_REQUESTS


def test_request_for_a_page_the_reader_left_is_dropped(setup):
    engine, book, calls = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    engine.request_align(book, "m", 0, 1)
    engine.focus(book, 1)
    run_until_idle(engine)
    assert calls == []


def test_hover_takes_priority_over_translation_of_the_next_pages(setup):
    engine, book, calls = setup
    engine.focus(book, 0)
    for _ in range(4):
        engine._next_step()()  # page 1 translated, next pages still to do
    engine.request_align(book, "m", 0, 0)
    engine._next_step()()
    assert calls


def test_background_work_gives_way_to_hover_at_once(setup):
    from app.engine import Preempted
    engine, book, _ = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    check = engine._preempt_check(book, "m", None)
    check("текст")  # nothing requested yet: carries on
    engine.request_align(book, "m", 0, 0)
    with pytest.raises(Preempted):
        check("текст")


def test_failed_links_are_retried_then_given_up(setup, monkeypatch):
    engine, book, _ = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    attempts = []

    def fail(*a, **k):
        attempts.append(1)
        raise llm.OllamaError("сбой")

    monkeypatch.setattr(translate, "align", fail)
    engine.request_align(book, "m", 0, 0)
    run_until_idle(engine)
    assert len(attempts) == 2
    assert links(engine, book, 0)["0"] == []  # the reader's tip does not spin for ever
    assert engine.request_align(book, "m", 0, 0) is False


def test_ollama_down_keeps_the_request_for_later(setup, monkeypatch):
    engine, book, calls = setup
    engine.focus(book, 0)
    run_until_idle(engine)

    def down(*a, **k):
        raise llm.OllamaUnavailable("нет связи")

    original = translate.align
    monkeypatch.setattr(translate, "align", down)
    engine.request_align(book, "m", 0, 0)
    with pytest.raises(llm.OllamaUnavailable):
        engine._next_step()()
    monkeypatch.setattr(translate, "align", original)
    run_until_idle(engine)
    assert links(engine, book, 0)["0"]


def test_no_work_for_a_closed_browser(setup, monkeypatch):
    engine, book, _ = setup
    engine.focus(book, 0)
    run_until_idle(engine)
    engine.request_align(book, "m", 0, 0)
    engine._last_seen = float("-inf")
    assert engine._next_step() is None


def test_existing_links_are_kept_and_shown(setup):
    engine, book, calls = setup
    store.write_json(store.translation_path(book, "m", 0), {"paragraphs": {
        str(p["id"]): {"text": "старый", "tokens": translate.tokenize("старый"), "links": [[[p["words"][0]], [0]]],
                       "analysis_complete": True}
        for p in pdf.get_layout(book, 0)["paragraphs"]}})
    engine.focus(book, 0)
    run_until_idle(engine)
    assert calls == []
    assert engine.request_align(book, "m", 0, 0) is False


def test_refresh_drops_links_and_they_come_back_on_hover(setup, monkeypatch):
    engine, book, calls = setup
    context.update(book, lambda c: c["glossary"].update(paragraph={"en": "Paragraph", "ru": "абзац", "kind": "term", "gender": "n/a", "note": ""}))
    monkeypatch.setattr(translate, "edit_terms", lambda *a, **k: None)
    store.write_json(store.translation_path(book, "m", 3), {"paragraphs": {
        str(p["id"]): {"text": "старый", "tokens": translate.tokenize("старый"), "links": [[[p["words"][0]], [0]]],
                       "analysis_complete": False}
        for p in pdf.get_layout(book, 3)["paragraphs"]}})
    engine.focus(book, 0)
    run_until_idle(engine)
    assert all(v is None for v in links(engine, book, 3).values())  # old links pointed at the old text
    engine.focus(book, 3)
    run_until_idle(engine)
    assert engine.request_align(book, "m", 3, 0) is True


def test_refresh_without_changes_in_the_text_keeps_links(setup):
    engine, book, calls = setup
    store.write_json(store.translation_path(book, "m", 3), {"paragraphs": {
        str(p["id"]): {"text": "старый", "tokens": translate.tokenize("старый"), "links": [[[p["words"][0]], [0]]],
                       "analysis_complete": False}
        for p in pdf.get_layout(book, 3)["paragraphs"]}})
    engine.focus(book, 0)
    run_until_idle(engine)
    assert all(v for v in links(engine, book, 3).values())


def test_api_endpoint(setup, monkeypatch):
    from app import main
    engine, book, _ = setup
    monkeypatch.setattr(main, "engine", engine)
    engine.focus(book, 0)
    run_until_idle(engine)
    http = TestClient(main.app)
    assert http.post(f"/api/books/{book}/pages/0/paragraphs/1/align").json() == {"pending": True}
    assert http.post(f"/api/books/{book}/pages/99/paragraphs/1/align").status_code == 404
    assert http.post(f"/api/books/{book}/pages/0/paragraphs/99/align").json() == {"pending": False}
