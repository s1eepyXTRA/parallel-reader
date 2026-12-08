"""Choosing the model keeps what is translated. The models are faked."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import context, llm, main, pdf, store, translate
from app.engine import Engine, Preempted

BIG, SMALL = main.BEST_MODEL, "gemma4:12b"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": BIG, "model_chosen": True})
    doc = pymupdf.open()
    for n in range(5):
        page = doc.new_page()
        for k in range(3):
            page.insert_text((72, 100 + k * 60), f"Paragraph {k} on page {n} goes here.")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book, {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 5,
                        "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION})
    translated = []

    def fake_translate(source, ctx, meta, page, previous, model, on_text=None, **k):
        translated.append((page, model))
        return "перевод"

    monkeypatch.setattr(translate, "translate_paragraph", fake_translate)
    engine = Engine()
    engine.touch()
    return engine, book, translated


def run_until_idle(engine, limit=100):
    for _ in range(limit):
        step = engine._next_step()
        if step is None:
            return
        step()
    raise AssertionError("engine did not go idle")


def entry(text="старый"):
    return {"text": text, "tokens": translate.tokenize(text), "links": [], "analysis_complete": True}


def test_translation_ahead_gives_way_to_hover(setup):
    engine, book, _ = setup
    engine.focus(book, 0)
    for _ in range(3):
        engine._next_step()()
    check = engine._preempt_check(book, BIG, 1)  # translating the next page
    check("текст")
    engine.request_align(book, BIG, 0, 0)
    with pytest.raises(Preempted):
        check("текст")


def test_the_page_being_read_is_not_interrupted_by_hover(setup):
    engine, book, _ = setup
    engine.focus(book, 0)
    engine._next_step()()
    check = engine._preempt_check(book, BIG, 0)
    engine.request_align(book, BIG, 0, 0)
    check("текст")


def test_carry_over_keeps_existing_translations(setup):
    engine, book, translated = setup
    store.write_json(store.translation_path(book, SMALL, 0), {"paragraphs": {"0": entry(), "1": entry(), "2": entry()}})
    store.write_json(store.translation_path(book, BIG, 1), {"paragraphs": {"0": entry("новый")}})
    store.write_json(store.translation_path(book, SMALL, 1), {"paragraphs": {"0": entry(), "1": entry()}})
    store.update_meta(book, lambda m: m.update(last_page=1))
    engine.carry_over(SMALL, BIG)
    assert engine.load_translation(book, BIG, 0)["paragraphs"]["1"]["text"] == "старый"
    second = engine.load_translation(book, BIG, 1)["paragraphs"]
    assert second["0"]["text"] == "новый" and second["1"]["text"] == "старый"
    assert engine.load_translation(book, SMALL, 0)["paragraphs"]["0"]["text"] == "старый"  # the original stays
    engine.focus(book, 0)
    run_until_idle(engine)
    assert all(page != 0 for page, _ in translated)  # the old text is not translated again


def test_pages_ahead_of_the_reader_go_to_the_new_model(setup):
    engine, book, translated = setup
    store.write_json(store.translation_path(book, SMALL, 0), {"paragraphs": {"0": entry(), "1": entry(), "2": entry()}})
    store.write_json(store.translation_path(book, SMALL, 1), {"paragraphs": {"0": entry(), "1": entry(), "2": entry()}})
    engine.carry_over(SMALL, BIG)  # the reader is on the first page
    assert engine.load_translation(book, BIG, 0)["paragraphs"]["0"]["text"] == "старый"
    assert engine.load_translation(book, BIG, 1)["paragraphs"] == {}
    assert engine.load_translation(book, SMALL, 1)["paragraphs"]["0"]["text"] == "старый"  # still there


def test_retranslating_a_page_replaces_the_kept_text(setup):
    engine, book, translated = setup
    store.write_json(store.translation_path(book, SMALL, 0), {"paragraphs": {"0": entry(), "1": entry(), "2": entry()}})
    engine.carry_over(SMALL, BIG)
    engine.reset_page(book, BIG, 0)
    engine.focus(book, 0)
    run_until_idle(engine)
    assert engine.load_translation(book, BIG, 0)["paragraphs"]["0"]["text"] == "перевод"
    assert (0, BIG) in translated


@pytest.fixture
def http(setup, monkeypatch):
    engine, _, _ = setup
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(llm, "list_models", lambda: [BIG, SMALL])
    return TestClient(main.app)


def test_moves_to_the_best_model_once_and_keeps_translations(setup, http):
    engine, book, _ = setup
    store.write_json(store.translation_path(book, SMALL, 0), {"paragraphs": {"0": entry()}})
    store.save_settings({"model": SMALL})
    assert http.get("/api/status").json()["model"] == BIG
    assert engine.load_translation(book, BIG, 0)["paragraphs"]["0"]["text"] == "старый"


def test_the_readers_choice_is_not_overridden(setup, http):
    assert http.post("/api/settings", json={"model": SMALL}).json() == {"model": SMALL}
    assert http.get("/api/status").json()["model"] == SMALL


def test_a_choice_made_before_the_best_model_appeared_does_not_block_it(setup, http, monkeypatch):
    store.save_settings({"model": SMALL})
    monkeypatch.setattr(llm, "list_models", lambda: [SMALL])
    assert http.get("/api/status").json()["model"] == SMALL
    monkeypatch.setattr(llm, "list_models", lambda: [BIG, SMALL])
    assert http.get("/api/status").json()["model"] == BIG


def test_falls_back_when_the_chosen_model_is_gone(setup, http, monkeypatch):
    monkeypatch.setattr(llm, "list_models", lambda: [SMALL])
    assert http.get("/api/status").json()["model"] == SMALL


def test_unknown_model_is_refused(setup, http):
    assert http.post("/api/settings", json={"model": "нет такой"}).status_code == 400
