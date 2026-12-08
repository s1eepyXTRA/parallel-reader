"""Paragraph-level updates, term edits, enforced terms, declined names, tables, broken sentences."""
import pymupdf
import pytest

from app import classify, context, llm, pdf, store, translate
from app.engine import Engine
from app.pdf import Line, build_layout

CTX = {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 0,
       "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION}
META = {"title": "T", "page_count": 3}


def term(en, ru, kind="term", **extra):
    return {"en": en, "ru": ru, "kind": kind, "gender": "n/a", "note": "", **extra}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    return tmp_path


def make_book(pages, glossary=None):
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        y = 100
        for text in lines:
            page.insert_text((72, y), text, fontname="tiro", fontsize=11)
            y += 60
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book, {**CTX, "next_page": len(pages), "glossary": glossary or {}})
    return book


def run(engine, limit=100):
    for _ in range(limit):
        step = engine._next_step()
        if step is None:
            return
        step()
    raise AssertionError("engine did not go idle")


def seed(book, page, texts, glossary):
    layout = pdf.get_layout(book, page)
    store.write_json(store.translation_path(book, "m", page), {"paragraphs": {
        str(p["id"]): {"text": t, "tokens": translate.tokenize(t), "links": [[[p["words"][0]], [0]]],
                       "analysis_complete": True, "terms": context.term_map(glossary, p["text"])}
        for p, t in zip(layout["paragraphs"], texts)}})


def texts(engine, book, page):
    return {pid: e["text"] for pid, e in engine.load_translation(book, "m", page)["paragraphs"].items()}


# --- only what changed -----------------------------------------------------------

def test_editing_a_term_leaves_other_paragraphs_untouched(data, monkeypatch):
    glossary = {"prior": term("prior", "априорная вероятность")}
    book = make_book([["Filler page with ordinary words."],
                      ["The prior matters here.", "Another sentence about the data."],
                      ["Filler page with ordinary words too."], ["Filler page again, for the reader."]], glossary)
    for n, t in enumerate([["заполнитель"], ["Априорная вероятность важна.", "Другое предложение о данных."],
                           ["заполнитель"], ["заполнитель"]]):
        seed(book, n, t, glossary)
    calls = []

    def fake_chat(model, system, user, **kwargs):
        calls.append(user)
        return "Априорное распределение важно."

    monkeypatch.setattr(llm, "chat", fake_chat)
    engine = Engine()
    engine.touch()
    engine.focus(book, 3)
    run(engine)
    assert calls == []  # nothing changed yet: no work at all
    context.update(book, lambda c: context.set_term(c, "prior", "априорное распределение"))
    engine.term_changed(book, context.load(book)["glossary"]["prior"])
    run(engine)
    result = engine.load_translation(book, "m", 1)["paragraphs"]
    assert result["0"]["text"] == "Априорное распределение важно."
    assert "links" not in result["0"]  # the words changed
    assert result["1"]["text"] == "Другое предложение о данных." and result["1"]["links"]  # not touched
    assert len(calls) == 1


def test_wording_already_present_costs_no_call(data, monkeypatch):
    glossary = {}
    book = make_book([["Filler sentence here."], ["The prior matters here."], ["Filler."], ["Filler too."]], glossary)
    seed(book, 1, ["Априорное распределение важно."], glossary)
    for n in (0, 2, 3):
        seed(book, n, ["заполнитель"], glossary)

    def fail(*a, **k):
        raise AssertionError("no call expected")

    monkeypatch.setattr(llm, "chat", fail)
    context.update(book, lambda c: c["glossary"].update(prior=term("prior", "априорное распределение")))
    engine = Engine()
    engine.touch()
    engine.focus(book, 3)
    run(engine)
    entry = engine.load_translation(book, "m", 1)["paragraphs"]["0"]
    assert entry["text"] == "Априорное распределение важно." and entry["links"]
    assert entry["terms"]["prior"][0] == "априорное распределение"


def test_person_gender_change_means_full_translation(data, monkeypatch):
    glossary = {"tobias wren": term("Tobias Wren", "Тобиас Рен", "person", gender="unknown")}
    book = make_book([["Filler sentence here."], ["Tobias Wren stayed here."], ["Filler."], ["Filler too."]], glossary)
    seed(book, 1, ["Тобиас Рен осталась."], glossary)
    for n in (0, 2, 3):
        seed(book, n, ["заполнитель"], glossary)
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "Тобиас Рен остался.")

    def fail(*a, **k):
        raise AssertionError("not by small edit")

    monkeypatch.setattr(translate, "edit_terms", fail)
    context.update(book, lambda c: c["glossary"]["tobias wren"].update(gender="male"))
    engine = Engine()
    engine.touch()
    engine.focus(book, 3)
    run(engine)
    assert texts(engine, book, 1)["0"] == "Тобиас Рен остался."


def test_failed_edit_falls_back_to_translation(data, monkeypatch):
    glossary = {"prior": term("prior", "априорная вероятность")}
    book = make_book([["Filler here."], ["The prior matters here."], ["Filler."], ["Filler too."]], glossary)
    seed(book, 1, ["Априорная вероятность важна."], glossary)
    for n in (0, 2, 3):
        seed(book, n, ["заполнитель"], glossary)
    monkeypatch.setattr(translate, "edit_terms", lambda *a, **k: None)
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "Полный новый перевод.")
    context.update(book, lambda c: context.set_term(c, "prior", "априорное распределение"))
    engine = Engine()
    engine.touch()
    engine.focus(book, 3)
    run(engine)
    assert texts(engine, book, 1)["0"] == "Полный новый перевод."


# --- edit checks -----------------------------------------------------------------

@pytest.mark.parametrize("answer, ok", [
    ("Априорное распределение важно здесь для всех.", True),
    ("Совсем другие слова получились у этой модели, и априорное распределение тоже тут было указано.", False),
    ("Априорная вероятность важна здесь для всех.", False),
])
def test_edit_is_checked(monkeypatch, answer, ok):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: answer)
    result = translate.edit_terms("Априорная вероятность важна здесь для всех.",
                                  [("prior", "априорная вероятность", "априорное распределение")], "m")
    assert (result == answer) is ok and (result is None) is not ok


@pytest.mark.parametrize("text, wording, present", [
    ("Априорного распределения нет.", "априорное распределение", True),
    ("Априорная вероятность.", "априорное распределение", False),
    ("Модель BART здесь.", "BART", True),
    ("Трава зелёная.", "зеленая", True),
])
def test_wording_found_in_any_case(text, wording, present):
    assert translate.wording_present(text, wording) is present


def test_readers_term_is_enforced_after_translation(data, monkeypatch):
    glossary = {"prior": term("prior", "априорное распределение", locked=True)}
    book = make_book([["The prior matters here."]], glossary)
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "Априорная вероятность важна.")
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "Априорное распределение важно.")
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    run(engine)
    assert texts(engine, book, 0)["0"] == "Априорное распределение важно."


def test_models_own_terms_are_not_enforced(monkeypatch):
    def fail(*a, **k):
        raise AssertionError("no call expected")

    monkeypatch.setattr(llm, "chat", fail)
    glossary = {"prior": term("prior", "априорное распределение")}
    assert translate.enforce_terms("Что-то иное.", "The prior.", glossary, "m") == "Что-то иное."


# --- cleaning --------------------------------------------------------------------

def test_cleaning_drops_what_a_glossary_cannot_help_with():
    glossary = {
        "bill_length": term("bill_length", "длина клюва"),
        "strong": term("Strong", "сильные доказательства"),
        "bart": term("BART", "байесовские деревья"),
        "prior": term("prior", "априорное распределение (prior)"),
    }
    text = "bill_length bill_length. Strong and strong and Strong. BART and BART. The prior and a prior."
    cleaned = context.clean_glossary(glossary, text)
    assert set(cleaned) == {"bart", "prior"}
    assert cleaned["bart"]["ru"] == "BART" and cleaned["bart"]["note"] == "байесовские деревья"
    assert cleaned["prior"]["ru"] == "априорное распределение"
    assert cleaned["prior"]["count"] == 2


def test_older_cleaning_is_repeated(data):
    book = make_book([["The prior and the prior again."]])
    context.update(book, lambda c: c.update(cleaned=True))
    assert not context.analysis_done(context.load(book), 1)
    context.analyze_next(book, "m")
    assert context.analysis_done(context.load(book), 1)


# --- names -----------------------------------------------------------------------

def test_protected_name_is_declined_in_russian(monkeypatch):
    answers = iter(["Поблагодарить Родину.", "Поблагодарить ⟦0⟧.", "Поблагодарить Ромину."])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(answers))
    assert translate.translate_paragraph("Yes, thank Romina now.", CTX, META, 0, None, "m") == "Поблагодарить Ромину."


@pytest.mark.parametrize("fill", ["Поблагодарить Родину.", "Поблагодарить ⟦0⟧.", "Совсем иначе получилось написать это всё целиком заново здесь."])
def test_bad_fill_leaves_original_spelling(monkeypatch, fill):
    answers = iter(["Поблагодарить Родину.", "Поблагодарить ⟦0⟧.", fill])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(answers))
    assert translate.translate_paragraph("Yes, thank Romina now.", CTX, META, 0, None, "m") == "Поблагодарить Romina."


# --- code with formula letters -----------------------------------------------------

def test_formula_letters_inside_code_stay_with_it():
    words = [{"t": "write"}, {"t": "𝛽=", "mono": False}, {"t": "pm.Normal(“𝛽1”,", "mono": True},
             {"t": "mu=0)", "mono": True}, {"t": "and"}, {"t": "𝜃"}, {"t": "here"}]
    assert pdf._code_phrases(words) == ["𝛽= pm.Normal(“𝛽1”, mu=0)"]


def test_phrase_is_masked_whole():
    masked, kept = translate.mask_code("We could write 𝛽= pm.Normal(“𝛽1”, mu=0) here.", ["𝛽= pm.Normal(“𝛽1”, mu=0)"])
    assert kept == ["𝛽= pm.Normal(“𝛽1”, mu=0)"] and "pm.Normal" not in masked


# --- tables ------------------------------------------------------------------------

def line(text, y, x0=50, x1=450):
    tokens = text.split()
    step = (x1 - x0) / max(len(tokens), 1)
    words = [(t, (x0 + i * step, y, x0 + (i + 1) * step * 0.95, y + 10)) for i, t in enumerate(tokens)]
    return Line(x0, y, x1, y + 10, words, fonts_known=True)


def kinds(lines):
    _, paragraphs = build_layout(lines, 500, 800)
    return [p["kind"] for p in paragraphs]


def test_cells_with_decimals_are_a_table():
    rows = ["mean", "sd", "hdi_3%", "0.05", "1.25", "0.57", "2.81", "1.09", "0.33"]
    result = kinds([line("A long sentence of body text before the table, running over the whole width.", 100)]
                   + [line(r, 130 + i * 14, x1=120) for i, r in enumerate(rows)]
                   + [line("A long sentence of body text after the table, running over the whole width.", 300)])
    assert result == ["text", "table", "text"]


def test_index_rows_are_not_a_table():
    rows = ["Gaussians", "64", "inferences", "120", "grid method", "309", "group comparison", "78", "Cohen's d", "83"]
    assert "table" not in kinds([line(r, 100 + i * 14, x1=200) for i, r in enumerate(rows)])


def test_short_list_without_numbers_is_not_a_table():
    rows = ["First item", "Second item", "Third item", "Fourth item", "Fifth item", "Sixth item"]
    assert "table" not in kinds([line(r, 100 + i * 14, x1=200) for i, r in enumerate(rows)])


# --- sentences broken inside a page --------------------------------------------------

def test_sentence_broken_by_a_figure_is_joined(data):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), "This sentence runs on past the picture and", fontname="tiro", fontsize=11)
    shape = page.new_shape()
    shape.draw_rect(pymupdf.Rect(100, 120, 400, 300))
    shape.draw_line((120, 280), (380, 140))
    shape.finish(color=(0, 0, 0))
    shape.commit()
    page.insert_text((72, 340), "ends only here. A new sentence then follows on.", fontname="tiro", fontsize=11)
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    layout = pdf.get_layout(book, 0)
    first, second = pdf.translatable(layout)
    assert pdf.translation_source(book, 0, first)[0].endswith("and ends only here.")
    assert pdf.translation_source(book, 0, second)[0] == "A new sentence then follows on."


def test_sentence_broken_by_a_formula_is_not_joined(data):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), "The probability that we want to compute is", fontname="tiro", fontsize=11)
    page.insert_text((200, 130), "𝑝(𝜃) = 𝛼𝛽", fontname="helv", fontsize=11)
    page.insert_text((72, 180), "where the letters stand for the parameters here.", fontname="tiro", fontsize=11)
    layout_book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    layout = pdf.get_layout(layout_book, 0)
    prose = pdf.translatable(layout)
    if len(layout["paragraphs"]) == 3:  # the formula stands between them: reading across it would be wrong
        assert pdf.translation_source(layout_book, 0, prose[0])[0] == prose[0]["text"]
