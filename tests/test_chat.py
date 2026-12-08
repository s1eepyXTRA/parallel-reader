"""Questions as a chat: the last five exchanges are kept and sent with each new question."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import chat, context, llm, main, pdf, store
from app.engine import Engine


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "The prior describes what we believe before seeing data.")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book, {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 1,
                        "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION})
    calls = []

    def fake_chat(model, system, user, on_text=None, history=None, **kwargs):
        calls.append({"user": user, "history": history or []})
        return f"Ответ {len(calls)}"

    monkeypatch.setattr(llm, "chat", fake_chat)
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    monkeypatch.setattr(main, "engine", engine)
    return engine, book, calls


def ask(engine, book, question):
    answer_id = engine.ask(book, 0, question, "")
    engine._do_ask()
    return engine.answers[answer_id]


def test_follow_up_sees_the_conversation(setup):
    engine, book, calls = setup
    ask(engine, book, "Что такое prior?")
    ask(engine, book, "А подробнее?")
    assert calls[0]["history"] == []
    history = calls[1]["history"]
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert "Что такое prior?" in history[0]["content"] and history[1]["content"] == "Ответ 1"
    assert "А подробнее?" in calls[1]["user"]


def test_only_the_last_five_are_kept(setup):
    engine, book, calls = setup
    for n in range(7):
        ask(engine, book, f"вопрос {n}")
    kept = chat.turns(book)
    assert [t["question"] for t in kept] == [f"вопрос {n}" for n in range(2, 7)]
    assert len(calls[-1]["history"]) == 2 * chat.KEEP  # the five before it, not more


def test_failed_answer_is_not_remembered(setup, monkeypatch):
    engine, book, _ = setup
    monkeypatch.setattr(llm, "chat", lambda *a, **k: (_ for _ in ()).throw(llm.OllamaError("сбой")))
    assert ask(engine, book, "вопрос")["status"] == "failed"
    assert chat.turns(book) == []


def test_chat_endpoint_lists_and_clears(setup):
    engine, book, _ = setup
    ask(engine, book, "Что такое prior?")
    waiting = engine.ask(book, 0, "Ещё не отвечен", "фрагмент")
    http = TestClient(main.app)
    turns = http.get(f"/api/books/{book}/chat").json()["turns"]
    assert [(t["question"], t["status"]) for t in turns] == [("Что такое prior?", "done"), ("Ещё не отвечен", "waiting")]
    assert turns[1]["id"] == waiting and turns[1]["selection"] == "фрагмент"
    assert http.delete(f"/api/books/{book}/chat").json() == {"ok": True}
    assert [t["question"] for t in http.get(f"/api/books/{book}/chat").json()["turns"]] == ["Ещё не отвечен"]


def test_a_question_sees_the_pages_around_the_one_being_read(tmp_path, monkeypatch):
    from app import engine as engine_module
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    for n in range(12):
        doc.new_page().insert_text((72, 100), f"Page marker {n} talks about the model in detail.")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book, {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 12,
                        "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION})
    prompts = []
    monkeypatch.setattr(llm, "chat", lambda model, system, user, **k: prompts.append(user) or "ответ")
    engine = Engine()
    engine.touch()
    engine.focus(book, 6)
    answer_id = engine.ask(book, 6, "О чём здесь?", "")
    engine._do_ask()
    assert engine.answers[answer_id]["status"] == "done"
    shown = {n for n in range(12) if f"Page marker {n} " in prompts[0]}
    first = 6 - engine_module.ASK_PAGES_BEFORE
    assert shown == set(range(first, 6 + engine_module.ASK_PAGES_AFTER + 1))
    assert "(стр. 7, которую читают)" in prompts[0]


def test_the_chat_survives_a_restart_and_goes_with_the_book(setup):
    engine, book, _ = setup
    ask(engine, book, "Что такое prior?")
    assert chat.turns(book)[0]["answer"] == "Ответ 1"  # on disk, not in the worker's memory
    TestClient(main.app).delete(f"/api/books/{book}")
    assert not store.book_dir(book).exists()
