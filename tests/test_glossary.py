"""Cleaning and manual editing of the glossary. The model is faked."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import context, llm, pdf, store, translate
from app.engine import Engine


def term(en, ru, kind="term", **extra):
    return {"en": en, "ru": ru, "kind": kind, "gender": "n/a", "note": "", **extra}


# --- tidying without the model -------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("the Keeper", "Keeper"), ("a prior", "prior"), ("an axiom", "axiom"),
])
def test_articles_removed_from_terms(raw, expected):
    assert context.normalize_entry(term(raw, "x"))[0]["en"] == expected


def test_article_kept_in_a_persons_name():
    assert context.normalize_entry(term("A Test", "x", "person"))[0]["en"] == "A Test"


def test_abbreviation_split_and_linked():
    long_form, short_form = context.normalize_entry(term("probability mass function (pmf)", "функция массы (pmf)"))
    assert (long_form["en"], long_form["ru"]) == ("probability mass function", "функция массы")
    assert (short_form["en"], short_form["ru"]) == ("pmf", "функция массы")
    assert short_form["alias_of"] == "probability mass function"


@pytest.mark.parametrize("en", [r"$\hat{R}$", "x", "this is a whole sentence that the model wrote down here"])
def test_junk_rejected(en):
    assert context.normalize_entry(term(en, "что-то")) == []


@pytest.mark.parametrize("en, gender, kind", [
    ("variance", "n/a", "term"), ("conditional probability", "unknown", "term"), ("Zero-Inflated", "n/a", "term"),
    ("Thomas Wiecki", "male", "person"), ("Hesper", "female", "person"), ("Tobias Wren", "unknown", "person"),
])
def test_terms_labelled_as_people_are_corrected(en, gender, kind):
    assert context.normalize_entry({"en": en, "ru": "x", "kind": "person", "gender": gender})[0]["kind"] == kind


def test_existing_abbreviation_gets_linked_to_its_long_form():
    glossary = {}
    context.merge_glossary(glossary, [term("pmf", "функция вероятности")])
    context.merge_glossary(glossary, [term("probability mass function (pmf)", "функция массы")])
    assert glossary["pmf"]["alias_of"] == "probability mass function"


def test_rare_entries_dropped_but_reader_terms_kept():
    glossary = {
        "tushar gupta": term("Tushar Gupta", "Тушар Гупта", "person"),
        "osvaldo martin": term("Osvaldo Martin", "Освальдо Мартин", "person"),
        "prior": term("prior", "априорное распределение"),
        "rootogram": term("rootogram", "рутограмма"),
        "mine": term("mine", "моё", locked=True),
    }
    text = "Manager: Tushar Gupta. Osvaldo Martin wrote it. Martin says the prior matters, and priors differ. A rootogram."
    assert set(context.clean_glossary(glossary, text)) == {"osvaldo martin", "prior", "mine"}


# --- with a book ---------------------------------------------------------------

@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    for n in range(3):
        page = doc.new_page()
        page.insert_text((72, 100), f"The prior on page {n} matters. The likelihood and the prior meet.")
        page.insert_text((72, 200), f"Second paragraph {n}: the pmf is the probability mass function.")
    book_id = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book_id, {
        "profile": {"title": "T", "topic": "t"}, "chunks": [], "next_page": 3,
        "synthesis": {"summary": "s", "style": "s"},
        "glossary": {
            "prior": term("prior", "априорная вероятность"),
            "likelihood": term("likelihood", "правдоподобие"),
            "pmf": term("pmf", "функция вероятности", alias_of="probability mass function"),
            "probability mass function": term("probability mass function", "функция вероятности массы"),
        },
    })
    return book_id


def run_analysis(book_id):
    for _ in range(50):
        ctx = context.load(book_id)
        if context.analysis_done(ctx, 3):
            return ctx
        context.analyze_next(book_id, "m")
    raise AssertionError("analysis did not finish")


def test_cleaning_unifies_abbreviation_with_long_form(book):
    assert run_analysis(book)["glossary"]["pmf"]["ru"] == "функция вероятности массы"


def test_analysis_finishes_only_after_cleaning(book):
    assert not context.analysis_done(context.load(book), 3)
    assert context.analysis_done(run_analysis(book), 3)


def test_cleaning_uses_no_model(book, monkeypatch):
    def fail(*a, **k):
        raise AssertionError("the model must not be called")
    monkeypatch.setattr(llm, "chat_json", fail)
    monkeypatch.setattr(llm, "chat", fail)
    run_analysis(book)


def test_reader_edit_during_a_model_call_is_not_overwritten(book, monkeypatch):
    ctx = context.load(book)
    ctx.update(next_page=0, synthesis=None, chunks=[])
    context.save(book, ctx)
    monkeypatch.setattr(store, "get_meta", lambda _id, original=store.get_meta: {**original(_id), "page_count": 3})

    def chat_json(model, system, user, schema, **kwargs):
        context.update(book, lambda c: context.set_term(c, "prior", "мой вариант"))
        return {"summary": "s", "glossary": [term("prior", "вариант модели"), term("likelihood", "другой")]}

    monkeypatch.setattr(llm, "chat_json", chat_json)
    context.analyze_next(book, "m")
    glossary = context.load(book)["glossary"]
    assert glossary["prior"]["ru"] == "мой вариант"


def test_locked_term_survives_cleaning_with_no_occurrences(book):
    context.update(book, lambda c: context.set_term(c, "never in the text", "мой вариант"))
    assert run_analysis(book)["glossary"]["never in the text"]["ru"] == "мой вариант"


def test_deleted_term_does_not_come_back(book):
    ctx = context.update(book, lambda c: context.remove_term(c, "prior"))
    context.merge_glossary(ctx["glossary"], [term("prior", "снова")], ctx["removed"])
    assert "prior" not in ctx["glossary"]


# --- editing through the API, and pages following the change ----------------------

def seed_translation(book_id, page, complete=True):
    layout = pdf.get_layout(book_id, page)
    store.write_json(store.translation_path(book_id, "m", page), {"paragraphs": {
        str(p["id"]): {"text": "старый", "tokens": translate.tokenize("старый"), "links": [], "analysis_complete": complete}
        for p in layout["paragraphs"]
    }})


@pytest.fixture
def client(book, monkeypatch):
    from app import main
    engine = Engine()
    engine.touch()
    monkeypatch.setattr(main, "engine", engine)
    run_analysis(book)
    return TestClient(main.app), engine


def test_changing_a_term_refreshes_only_pages_using_it(book, client, monkeypatch):
    http, engine = client
    context.update(book, lambda c: c["glossary"].update(rare=term("rare", "редкий")))
    doc_pages = {0, 1, 2}
    for page in doc_pages:
        seed_translation(book, page)
    # 'prior' is on all pages; a term only on page 1 shows the targeting.
    response = http.put(f"/api/books/{book}/glossary", json={"en": "page 1", "ru": "страница один"})
    assert response.json()["pages"] == 1
    assert engine._stale_pages(book, "m") == {1}


def test_change_reaches_the_new_translation(book, client, monkeypatch):
    http, engine = client
    seed_translation(book, 1)
    seed_translation(book, 0)
    seed_translation(book, 2)
    prompts = []

    def fake_chat(model, system, user, **kwargs):
        prompts.append(user)
        return "новый"

    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(translate, "align", lambda *a, **k: [])
    assert http.put(f"/api/books/{book}/glossary", json={"en": "prior", "ru": "мой приор"}).json()["pages"] == 3
    engine.focus(book, 0)
    for _ in range(20):
        step = engine._next_step()
        if step is None:
            break
        step()
    assert any("prior = мой приор" in p for p in prompts)
    page_two = engine.load_translation(book, "m", 1)["paragraphs"]
    assert page_two["0"]["text"] == "новый"  # the paragraph with the term
    assert page_two["1"]["text"] == "старый"  # the one without it is left alone
    # The open page waits for the reader to leave.
    assert {e["text"] for e in engine.load_translation(book, "m", 0)["paragraphs"].values()} == {"старый"}


def test_api_validation_and_delete(book, client):
    http, _ = client
    assert http.put(f"/api/books/{book}/glossary", json={"en": " ", "ru": "x"}).status_code == 400
    assert http.put(f"/api/books/{book}/glossary", json={"en": "term", "ru": "  "}).status_code == 400
    assert http.delete(f"/api/books/{book}/glossary", params={"en": "nothing"}).status_code == 404
    assert http.delete(f"/api/books/{book}/glossary", params={"en": "prior"}).status_code == 200
    assert "prior" not in {e["en"] for e in http.get(f"/api/books/{book}/context").json()["glossary"]}


def test_book_analysed_before_cleaning_existed_gets_cleaned(book):
    ctx = context.load(book)
    assert "cleaned" not in ctx
    assert not context.analysis_done(ctx, 3)
