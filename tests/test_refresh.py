"""Automatic refresh of pages translated before the analysis finished. The model is faked."""
import pymupdf
import pytest

from app import context, llm, pdf, store, translate
from app.engine import Engine


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    for n in range(8):
        page = doc.new_page()
        page.insert_text((72, 100), f"First paragraph on page {n} goes here.")
        page.insert_text((72, 200), f"Second paragraph on page {n} goes here.")
    meta = pdf.open_book(doc.tobytes(), "book.pdf")
    book = meta["id"]
    # The term appears on every page and "старый" lacks it, so seeded pages truly need new text.
    context.save(book, {
        "profile": {"title": "T"}, "chunks": [], "next_page": 8,
        "glossary": {"paragraph": {"en": "paragraph", "ru": "абзац", "kind": "term", "gender": "n/a", "note": ""}},
        "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION,
    })
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "новый перевод")
    monkeypatch.setattr(translate, "align", lambda *a, **k: [[[0], [0]]])
    monkeypatch.setattr(translate, "edit_terms", lambda *a, **k: None)
    engine = Engine()
    engine.touch()
    return engine, book


def seed(book, page, complete=False):
    layout = pdf.get_layout(book, page)
    paragraphs = {
        str(p["id"]): {"text": "старый", "tokens": translate.tokenize("старый"), "links": [],
                       "analysis_complete": complete}
        for p in layout["paragraphs"]
    }
    store.write_json(store.translation_path(book, "m", page), {"paragraphs": paragraphs})


def texts(engine, book, page):
    entries = engine.load_translation(book, "m", page)["paragraphs"].values()
    return {e["text"] for e in entries}


def run_until_idle(engine, limit=200, before_step=None):
    for _ in range(limit):
        step = engine._next_step()
        if step is None:
            return
        if before_step:
            before_step()
        step()
    raise AssertionError("engine did not go idle")


def seed_window(book, reading):
    """Current and prefetched pages are already done, as the scheduler would leave them."""
    for page in range(reading, min(reading + 3, 8)):
        if not store.translation_path(book, "m", page).exists():
            seed(book, page, complete=True)


def test_stale_page_gets_new_translation(setup):
    engine, book = setup
    seed(book, 5)
    seed_window(book, 0)
    engine.focus(book, 0)
    run_until_idle(engine)
    assert texts(engine, book, 5) == {"новый перевод"}
    entries = engine.load_translation(book, "m", 5)["paragraphs"].values()
    assert all(e["analysis_complete"] and "links" not in e for e in entries)  # made on hover
    assert not store.refresh_path(book, "m", 5).exists()


def test_page_with_full_context_is_left_alone(setup):
    engine, book = setup
    seed(book, 5, complete=True)
    seed_window(book, 0)
    engine.focus(book, 0)
    run_until_idle(engine)
    assert texts(engine, book, 5) == {"старый"}


def test_page_being_read_does_not_change_until_reader_leaves(setup):
    engine, book = setup
    seed(book, 1)
    seed_window(book, 1)
    engine.focus(book, 1)
    run_until_idle(engine)
    assert texts(engine, book, 1) == {"старый"}
    seed_window(book, 5)
    engine.focus(book, 5)
    run_until_idle(engine)
    assert texts(engine, book, 1) == {"новый перевод"}


def test_old_text_stays_whole_until_new_is_complete(setup):
    engine, book = setup
    seed(book, 5)
    seed_window(book, 0)
    engine.focus(book, 0)
    seen = []
    run_until_idle(engine, before_step=lambda: seen.append(frozenset(texts(engine, book, 5))))
    assert set(seen) == {frozenset({"старый"})}  # never a mix, right up to the last step
    assert texts(engine, book, 5) == {"новый перевод"}


def test_reader_returning_before_the_swap_keeps_old_text(setup):
    engine, book = setup
    seed(book, 5)
    seed_window(book, 0)
    engine.focus(book, 0)
    for _ in range(2):  # two paragraphs translated: the new page is ready
        engine._next_step()()
    assert len(engine._load_refresh(book, "m", 5)["paragraphs"]) == 2
    seed_window(book, 5)
    engine.focus(book, 5)
    engine._commit_refresh(book, "m", 5)  # the swap was already scheduled when the reader arrived
    assert texts(engine, book, 5) == {"старый"}
    assert store.refresh_path(book, "m", 5).exists()
    seed_window(book, 0)
    engine.focus(book, 0)
    run_until_idle(engine)
    assert texts(engine, book, 5) == {"новый перевод"}


def test_failed_refresh_keeps_old_translation(setup, monkeypatch):
    engine, book = setup
    seed(book, 5)
    seed_window(book, 0)

    def fail(*a, **k):
        raise llm.OllamaError("сбой")

    monkeypatch.setattr(translate, "translate_paragraph", fail)
    engine.focus(book, 0)
    run_until_idle(engine)
    assert texts(engine, book, 5) == {"старый"}
    assert not store.refresh_path(book, "m", 5).exists()


def test_no_refresh_before_analysis_finishes(setup, monkeypatch):
    engine, book = setup
    ctx = context.load(book)
    ctx["synthesis"] = None
    context.save(book, ctx)
    monkeypatch.setattr(context, "analyze_next", lambda *a, **k: None)
    seed(book, 5)
    seed_window(book, 0)
    engine.focus(book, 0)
    for _ in range(5):
        engine._next_step()()
    assert texts(engine, book, 5) == {"старый"}
    assert not store.refresh_path(book, "m", 5).exists()


def test_manual_retranslate_removes_page_from_refresh(setup):
    engine, book = setup
    seed(book, 5)
    seed_window(book, 0)
    engine.focus(book, 0)
    assert engine._stale_pages(book, "m") == {5}
    engine.reset_page(book, "m", 5)
    assert engine._stale_pages(book, "m") == set()


def test_refresh_resumes_after_restart(setup):
    engine, book = setup
    seed(book, 5)
    seed_window(book, 0)
    engine.focus(book, 0)
    engine._next_step()()  # one paragraph done, then the app closes
    assert len(engine._load_refresh(book, "m", 5)["paragraphs"]) == 1

    restarted = Engine()
    restarted.touch()
    restarted.focus(book, 0)
    calls = []
    original = translate.translate_paragraph
    translate.translate_paragraph = lambda *a, **k: calls.append(1) or original(*a, **k)
    try:
        run_until_idle(restarted)
    finally:
        translate.translate_paragraph = original
    assert len(calls) == 1  # only the paragraph not done before the restart
    assert texts(restarted, book, 5) == {"новый перевод"}
