"""Inline code, names, comments, sentences across pages, figures, whole-book translation, notes,
questions, log and backups. The model is faked."""
import json
import logging
import zipfile

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import context, llm, maintenance, notes, pdf, store, translate
from app.engine import JOINED_NOTE, Engine
from app.pdf import Line, build_layout

CTX = {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 0,
       "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION}
META = {"title": "T", "page_count": 3}


# --- code inside sentences -----------------------------------------------------

def test_code_tokens_are_masked_and_restored():
    masked, kept = translate.mask_code("Use pm.sample() with idata_kwargs, then az.plot_trace(idata) now.")
    assert "pm.sample" not in masked and "idata_kwargs" not in masked and "az.plot_trace" not in masked
    assert translate.unmask_code(masked, kept) == "Use pm.sample() with idata_kwargs, then az.plot_trace(idata) now."


def test_font_marked_code_word_is_masked():
    masked, kept = translate.mask_code("The InferenceData object holds it.", ["InferenceData"])
    assert kept == ["InferenceData"] and "InferenceData" not in masked


def test_ordinary_words_and_abbreviations_are_not_masked():
    text = "For example, e.g. this works in the U.S. and it is fine."
    masked, kept = translate.mask_code(text.replace("e.g. ", "").replace("U.S. ", "USA "))
    assert kept == []


def test_lost_placeholder_triggers_one_retry(monkeypatch):
    prompts = []

    def fake_chat(model, system, user, **kwargs):
        prompts.append(system)
        return "Вызовите функцию" if len(prompts) == 1 else "Вызовите ⟦0⟧ сейчас"

    monkeypatch.setattr(llm, "chat", fake_chat)
    result = translate.translate_paragraph("Call pm.sample() now.", CTX, META, 0, None, "m")
    assert result == "Вызовите pm.sample() сейчас"
    assert len(prompts) == 2


def test_second_failure_is_accepted_without_endless_retries(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "chat", lambda *a, **k: calls.append(1) or "Вызовите функцию")
    assert translate.translate_paragraph("Call pm.sample() now.", CTX, META, 0, None, "m") == "Вызовите функцию"
    assert len(calls) == 2


def test_streamed_text_shows_code_not_markers(monkeypatch):
    seen = []

    def fake_chat(model, system, user, on_text=None, **kwargs):
        on_text("Вызовите ⟦0⟧")
        return "Вызовите ⟦0⟧ сейчас"

    monkeypatch.setattr(llm, "chat", fake_chat)
    translate.translate_paragraph("Call pm.sample() now.", CTX, META, 0, None, "m", seen.append)
    assert seen == ["Вызовите pm.sample()"]


def test_mono_words_recorded_in_layout():
    words = [("We", (0, 0, 1, 1)), ("call", (1, 0, 2, 1)), ("pm.sample", (2, 0, 3, 1))]
    line = Line(0, 0, 300, 10, words, fonts_known=True, mono=0.3, mono_words=frozenset({2}))
    _, paragraphs = build_layout([line], 500, 800)
    assert paragraphs[0]["code_words"] == ["pm.sample"]


# --- names ---------------------------------------------------------------------

def test_replaced_name_is_noticed():
    lost = translate.lost_names("I would like to thank Romina for it.", "Я хотел бы поблагодарить Родину за это.", {})
    assert lost == {"Romina": "Romina"}


@pytest.mark.parametrize("source, result", [
    ("I would like to thank Romina for it.", "Я хотел бы поблагодарить Ромину за это."),
    ("We thank Thomas Wiecki here.", "Мы благодарим Томаса Вики здесь."),
    ("It runs on Python well.", "Это хорошо работает на Python."),
    ("Then Cohen said it again.", "Затем Коэн сказал это снова."),
    ("We read Martin here.", "Мы читаем Мартином здесь."),
    ("We read Richard here.", "Мы читаем Ричарда здесь."),
])
def test_correct_name_passes(source, result):
    assert not translate.lost_names(source, result, {})


def test_word_the_book_also_writes_in_lower_case_is_not_a_name():
    source = "To finish, then Create your own model here."
    assert translate.lost_names(source, "В конце Создайте свою модель.", {}, frozenset({"create"})) == {}
    assert translate.lost_names(source, "В конце сделайте свою модель.", {}) != {}


def test_bullet_and_title_words_are_not_names():
    assert translate.lost_names("• Create a model here.", "• Постройте модель.", {}) == {}
    assert translate.lost_names("use the Highest Density Interval here.", "используйте интервал.", {}) == {}


def test_glossary_notes_do_not_reach_the_translator(monkeypatch):
    prompts = []
    monkeypatch.setattr(llm, "chat", lambda m, s, u, **k: prompts.append(u) or "Перевод модели.")
    ctx = {**CTX, "glossary": {"negativebinomial": {"en": "NegativeBinomial", "ru": "отрицательное биномиальное",
                                                    "kind": "term", "note": "для данных счета с избыточной дисперсией"}}}
    translate.translate_paragraph("The NegativeBinomial family is here.", ctx, META, 0, None, "m")
    assert "отрицательное биномиальное" in prompts[0] and "избыточной" not in prompts[0]


def test_retry_note_goes_to_instructions_not_next_to_the_text(monkeypatch):
    calls = []

    def fake_chat(model, system, user, **kwargs):
        calls.append((system, user))
        return "Без метки" if len(calls) == 1 else "С ⟦0⟧ меткой"

    monkeypatch.setattr(llm, "chat", fake_chat)
    translate.translate_paragraph("Call pm.sample() now.", CTX, META, 0, None, "m")
    assert "Important for this paragraph" in calls[1][0] and "attempt" not in calls[1][1]


@pytest.mark.parametrize("raw, clean", [
    ("**Жирный шрифт**: это важно.", "Жирный шрифт: это важно."),
    ("x**2 и y**3 в формуле", "x**2 и y**3 в формуле"),
    ("оператор ** особый", "оператор ** особый"),
])
def test_markup_removed_but_power_operator_kept(raw, clean):
    assert translate._strip_markup(raw) == clean


def test_common_capitalised_words_are_not_names():
    assert translate.lost_names("As shown in Figure 2 and Table 3 here.", "Как показано на рисунке 2 и в таблице 3.", {}) == {}


@pytest.mark.parametrize("word", ["Euclidean", "Bayesian", "Gaussians", "Martian"])
def test_words_formed_from_names_are_not_names(word):
    assert translate.lost_names(f"We use the {word} here.", "Мы используем это здесь.", {}) == {}


def test_retelling_instead_of_translation_triggers_retry(monkeypatch):
    prompts = []

    def fake_chat(model, system, user, **kwargs):
        prompts.append(system)
        return "Автор объясняет методы диагностики качества и подробно рассказывает обо всём, что важно. " * 3 if len(prompts) == 1 else "как на рисунке"

    monkeypatch.setattr(llm, "chat", fake_chat)
    assert translate.translate_paragraph("as in the figure", CTX, META, 0, None, "m") == "как на рисунке"
    assert "fragment" in prompts[1]


def test_sentence_start_says_nothing():
    assert translate.lost_names("Models are good. Bayesian thinking helps.", "Модели хороши. Такое мышление помогает.", {}) == {}


def test_glossary_name_must_appear_in_declined_form():
    glossary = {"tobias wren": {"en": "Tobias Wren", "ru": "Тобиас Рен", "kind": "person"}}
    assert translate.lost_names("They saw Wren there.", "Они увидели Рена там.", glossary) == {}
    assert translate.lost_names("They saw Wren there.", "Они увидели Врена там.", glossary) == {"Wren": "Рен"}


def test_lost_name_cannot_be_lost_twice(monkeypatch):
    prompts = []

    def fake_chat(model, system, user, **kwargs):
        prompts.append(user)
        return "Поблагодарить Родину." if len(prompts) == 1 else "Поблагодарить ⟦0⟧."

    monkeypatch.setattr(llm, "chat", fake_chat)
    assert translate.translate_paragraph("Yes, thank Romina now.", CTX, META, 0, None, "m") == "Поблагодарить Romina."
    assert "Romina" not in prompts[1].split("Translate this paragraph:")[1]


def test_lost_name_with_code_in_the_same_sentence(monkeypatch):
    calls = []

    def fake_chat(model, system, user, **kwargs):
        calls.append(user)
        return "Родина вызвала ⟦0⟧." if len(calls) == 1 else "⟦1⟧ вызвала ⟦0⟧."

    monkeypatch.setattr(llm, "chat", fake_chat)
    result = translate.translate_paragraph("Then Romina called pm.sample() once.", CTX, META, 0, None, "m")
    assert result == "Romina вызвала pm.sample()."


# --- comments in code ----------------------------------------------------------

def test_comments_found_but_not_hashes_in_strings():
    code = "x = 1  # radius in km\ns = '# not this'\n# a full line\ny = 2 #\nz = 3 # уже"
    assert translate.find_comments(code) == [(0, 7), (2, 0)]


def test_only_comment_text_changes_whatever_the_model_answers(monkeypatch):
    code = "r = 6371  # earth radius in km\n# compute it\nd = r * 2"
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "0: радиус Земли в км\nчто-то лишнее\n1: вычисляем\n7: выдумка")
    assert translate.translate_comments(code, "m") == "r = 6371  # радиус Земли в км\n# вычисляем\nd = r * 2"


def test_code_without_comments_costs_nothing(monkeypatch):
    def fail(*a, **k):
        raise AssertionError("no call expected")
    monkeypatch.setattr(llm, "chat", fail)
    assert translate.translate_comments("x = 1", "m") == "x = 1"


# --- real PDF fixtures ---------------------------------------------------------

@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setenv("PARALLEL_BACKUPS", str(tmp_path.parent / (tmp_path.name + "-backups")))
    store.save_settings({"model": "m"})
    return tmp_path


def make_book(pages: list[list[str]]) -> str:
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        y = 100
        for text in lines:
            page.insert_text((72, y), text, fontname="tiro", fontsize=11)
            y += 60
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    context.save(book, {**CTX, "next_page": len(pages)})
    return book


def run(engine, limit=100):
    for _ in range(limit):
        step = engine._next_step()
        if step is None:
            return
        step()
    raise AssertionError("engine did not go idle")


# --- a sentence across pages -----------------------------------------------------

def test_sentence_finished_on_the_next_page_is_translated_whole(data):
    book = make_book([["The first sentence ends here. And this one runs on over the"], ["page break until here. Then a new one starts."]])
    tail = pdf.get_layout(book, 0)["paragraphs"][-1]
    head = pdf.get_layout(book, 1)["paragraphs"][0]
    text, covered = pdf.translation_source(book, 0, tail)
    assert text.endswith("over the page break until here.")
    assert covered == tail["words"]
    text, covered = pdf.translation_source(book, 1, head)
    assert text == "Then a new one starts."
    assert len(covered) == 5


def test_colon_inside_code_does_not_end_the_carried_sentence():
    layout = {"words": [{"t": "kwargs=x:", "mono": True}, {"t": "True"}, {"t": "to"}, {"t": "sample."}, {"t": "Next"}]}
    assert pdf._sentence_head(layout, {"words": [0, 1, 2, 3, 4]}) == [0, 1, 2, 3]


def test_counting_translated_pages_is_not_repeated_on_every_request(data, monkeypatch):
    book = make_book([["One finished sentence here."]])
    pdf.get_layout(book, 0)
    engine = Engine()
    meta = store.get_meta(book)
    first = engine.translated_pages(book, "m", meta)
    monkeypatch.setattr(store, "read_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("read again")))
    assert engine.translated_pages(book, "m", meta) == first


def test_number_at_the_top_of_a_page_is_a_heading_not_a_continuation(data):
    book = make_book([["Get your free copy sent to your email directly"], ["1 Thinking Probabilistically"]])
    tail = pdf.get_layout(book, 0)["paragraphs"][-1]
    assert pdf.translation_source(book, 0, tail)[0] == tail["text"]


def test_finished_sentence_or_capital_start_is_not_joined(data):
    book = make_book([["This sentence is finished and done."], ["and yet this starts low."]])
    tail = pdf.get_layout(book, 0)["paragraphs"][-1]
    assert pdf.translation_source(book, 0, tail)[0] == tail["text"]
    book = make_book([["This one has no end at all but"], ["Chapter Two Starts Here"]])
    tail = pdf.get_layout(book, 0)["paragraphs"][-1]
    assert pdf.translation_source(book, 0, tail)[0] == tail["text"]


def test_paragraph_that_is_only_the_end_of_a_sentence_costs_no_call(data, monkeypatch):
    book = make_book([["This one runs on over the"], ["page break and stops."], ["Something else entirely here."]])
    calls = []
    monkeypatch.setattr(translate, "translate_paragraph", lambda text, *a, **k: calls.append(text) or "перевод")
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    run(engine)
    assert calls[0] == "This one runs on over the page break and stops."
    entry = engine.load_translation(book, "m", 1)["paragraphs"]["0"]
    assert entry["text"] == JOINED_NOTE and entry["links"] == []


def test_links_use_only_words_this_translation_covers(data, monkeypatch):
    book = make_book([["This one runs on over the"], ["page break here. Then more follows now."]])
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "перевод")
    seen = []
    monkeypatch.setattr(translate, "align", lambda words, tokens, model: seen.append([w["t"] for w in words]) or [])
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    run(engine)
    assert engine.load_translation(book, "m", 1)["paragraphs"]["0"]["continued"] is True
    engine.focus(book, 1)
    engine.request_align(book, "m", 1, 0)
    run(engine)
    assert seen == [["Then", "more", "follows", "now."]]


# --- figures ---------------------------------------------------------------------

def figure_book(tmp_path_factory=None):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), "Text above the figure stays here to be read.", fontname="tiro", fontsize=11)
    shape = page.new_shape()
    shape.draw_rect(pymupdf.Rect(100, 120, 400, 300))
    shape.draw_line((120, 280), (380, 140))
    shape.finish(color=(0, 0, 0))
    shape.commit()
    page.insert_text((110, 290), "0.25", fontname="tiro", fontsize=8)
    page.insert_text((300, 290), "0.75", fontname="tiro", fontsize=8)
    page.insert_text((72, 330), "Figure 1.1: A simple plot of the line", fontname="tiro", fontsize=11)
    page.insert_text((72, 400), "Text below the figure follows it on the page.", fontname="tiro", fontsize=11)
    return pdf.open_book(doc.tobytes(), "book.pdf")["id"]


def test_figure_found_and_axis_labels_not_translated(data):
    layout = pdf.get_layout(figure_book(), 0)
    kinds = [p["kind"] for p in layout["paragraphs"]]
    assert kinds.count("figure") == 1
    texts = " ".join(p["text"] for p in pdf.translatable(layout))
    assert "0.25" not in texts and "Figure 1.1" in texts


def test_figure_placed_by_its_position(data):
    book = figure_book()
    ordered = pdf.in_reading_order(pdf.get_layout(book, 0))
    kinds = [p["kind"] for p in ordered]
    assert kinds.index("figure") == 1
    assert ordered[0]["text"].startswith("Text above")


def test_shaded_code_listing_is_not_a_figure(data):
    doc = pymupdf.open()
    page = doc.new_page()
    shape = page.new_shape()
    shape.draw_rect(pymupdf.Rect(60, 100, 500, 300))
    shape.finish(fill=(.95, .95, .95))
    shape.commit()
    for i in range(6):
        page.insert_text((72, 120 + i * 16), f"x{i} = pm.Normal('x', mu={i})", fontname="cour", fontsize=10)
    layout = pdf.get_layout(pdf.open_book(doc.tobytes(), "book.pdf")["id"], 0)
    assert [p["kind"] for p in layout["paragraphs"]] == ["code"]


# --- whole book ------------------------------------------------------------------

def test_whole_book_translated_unless_turned_off(data, monkeypatch):
    book = make_book([[f"Page number {n} has a finished sentence."] for n in range(8)])
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "перевод")
    engine = Engine()
    engine.touch()
    engine.set_translate_all(book, False)
    engine.focus(book, 0)
    run(engine)
    meta = store.get_meta(book)
    assert engine.translated_pages(book, "m", meta)["done"] == 3  # current page and two ahead
    monkeypatch.setattr(translate, "align", lambda words, tokens, model: [])
    engine.set_translate_all(book, True)
    run(engine)
    for n in range(8):
        pdf.get_layout(book, n)
    engine._translated_cache.clear()  # the count is reused for some seconds
    assert engine.translated_pages(book, "m", store.get_meta(book)) == {"done": 8, "total": 8}


def test_each_page_is_translated_then_linked_from_the_first(data, monkeypatch):
    book = make_book([[f"Page number {n} has a finished sentence."] for n in range(4)])
    order = []
    monkeypatch.setattr(translate, "translate_paragraph", lambda text, *a, **k: order.append(f"t{text.split()[2]}") or "перевод")

    def align(words, tokens, model):
        order.append(f"a{words[2]['t']}")
        return [[[words[0]["i"]], [0]]]

    monkeypatch.setattr(translate, "align", align)
    engine = Engine()
    engine.touch()
    engine.set_translate_all(book, True)
    engine.focus(book, 0)
    run(engine)
    # The page being read and the two after it first, then its links, then page by page.
    assert order == ["t0", "t1", "t2", "a0", "a1", "a2", "t3", "a3"]
    assert all(engine.load_translation(book, "m", n)["paragraphs"]["0"]["links"] for n in range(4))


def test_a_new_book_works_ahead_by_default(data, monkeypatch):
    from app import engine as engine_module
    monkeypatch.setattr(engine_module, "TRANSLATE_AHEAD_DEFAULT", True)
    book = make_book([[f"Page number {n} has a finished sentence."] for n in range(5)])
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "перевод")
    monkeypatch.setattr(translate, "align", lambda words, tokens, model: [[[words[0]["i"]], [0]]])
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    run(engine)
    assert all(engine.load_translation(book, "m", n)["paragraphs"]["0"].get("links") for n in range(5))


def test_reading_goes_before_translating_ahead(data, monkeypatch):
    book = make_book([[f"Page number {n} has a finished sentence."] for n in range(9)])
    order = []
    monkeypatch.setattr(translate, "translate_paragraph", lambda text, *a, **k: order.append(int(text.split()[2])) or "x")
    monkeypatch.setattr(translate, "align", lambda words, tokens, model: [])
    engine = Engine()
    engine.touch()
    engine.set_translate_all(book, True)
    engine.focus(book, 0)
    for _ in range(4):  # three pages, then the links of the first
        engine._next_step()()
    engine.focus(book, 7)
    engine._next_step()()
    assert order == [0, 1, 2, 7]


# --- notes -----------------------------------------------------------------------

def test_notes_keep_page_order_and_survive_edit_and_delete(data):
    book = make_book([["One."], ["Two."], ["Three."]])
    late = notes.add(book, 2, "note", "позже")
    early = notes.add(book, 0, "bookmark")
    assert [n["id"] for n in notes.all_notes(book)] == [early["id"], late["id"]]
    assert notes.change(book, late["id"], "новый")["text"] == "новый"
    assert notes.change(book, "nope", "x") is None
    assert notes.remove(book, early["id"]) is True
    assert notes.remove(book, early["id"]) is False
    assert [n["text"] for n in notes.all_notes(book)] == ["новый"]


def client_for(engine, monkeypatch):
    from app import main
    monkeypatch.setattr(main, "engine", engine)
    return TestClient(main.app)


def test_notes_api_validates(data, monkeypatch):
    book = make_book([["One."]])
    http = client_for(Engine(), monkeypatch)
    assert http.post(f"/api/books/{book}/notes", json={"page": 5}).status_code == 400
    assert http.post(f"/api/books/{book}/notes", json={"page": 0, "kind": "x"}).status_code == 400
    note = http.post(f"/api/books/{book}/notes", json={"page": 0, "text": " мысль ", "quote": " цитата "}).json()
    assert (note["text"], note["quote"]) == ("мысль", "цитата")
    assert http.patch(f"/api/books/{book}/notes/nope", json={"text": "x"}).status_code == 404
    assert http.delete(f"/api/books/{book}/notes/{note['id']}").status_code == 200
    assert http.get(f"/api/books/{book}/notes").json() == []


# --- questions -------------------------------------------------------------------

def test_question_goes_first_and_gets_page_and_selection(data, monkeypatch):
    book = make_book([["The prior describes what we believe."], ["Another page about the posterior and prior belief distribution here."]])
    prompts = []

    def fake_chat(model, system, user, on_text=None, **kwargs):
        prompts.append(user)
        if on_text:
            on_text("Априор")
        return "Априор — это ..."

    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "x")
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    run(engine)
    answer_id = engine.ask(book, 0, "Что такое prior?", "what we believe")
    engine._next_step()()
    item = engine.answers[answer_id]
    assert item["status"] == "done" and item["answer"] == "Априор — это ..."
    assert "what we believe" in prompts[0] and "The prior describes" in prompts[0] and "Что такое prior?" in prompts[0]


def test_ollama_down_keeps_question_queued(data, monkeypatch):
    book = make_book([["One sentence here."]])
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    answer_id = engine.ask(book, 0, "вопрос", "")

    def down(*a, **k):
        raise llm.OllamaUnavailable("нет")

    monkeypatch.setattr(llm, "chat", down)
    with pytest.raises(llm.OllamaUnavailable):
        engine._next_step()()
    assert answer_id in engine._ask_queue


def test_failed_question_reports_and_leaves_the_queue(data, monkeypatch):
    book = make_book([["One sentence here."]])
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    answer_id = engine.ask(book, 0, "вопрос", "")

    def bad(*a, **k):
        raise llm.OllamaError("сбой")

    monkeypatch.setattr(llm, "chat", bad)
    engine._next_step()()
    assert engine.answers[answer_id]["status"] == "failed" and engine._ask_queue == []


def test_russian_question_finds_excerpts_through_the_translation(data):
    book = make_book([["Short first page here."], ["The chains mix well once the sampler has converged over many steps in this long example."]])
    pdf.get_layout(book, 1)
    pdf.get_layout(book, 0)
    para = pdf.translatable(pdf.get_layout(book, 1))[0]
    store.write_json(store.translation_path(book, "m", 1), {"paragraphs": {str(para["id"]): {
        "text": "Цепочки хорошо перемешиваются, когда сэмплер достиг сходимости."}}})
    found = Engine()._find_excerpts(book, 0, "Как проверить сходимость цепочек?", {"glossary": {}})
    assert found and found[0][0] == 1


def test_background_gives_way_to_question(data):
    from app.engine import Preempted
    book = make_book([["One sentence here."]])
    engine = Engine()
    engine.touch()
    check = engine._preempt_check(book, "m", None)
    check("x")
    engine.ask(book, 0, "вопрос", "")
    with pytest.raises(Preempted):
        check("x")


def test_excerpts_found_through_the_glossary_for_a_russian_question(data):
    book = make_book([["Short first page here."], ["The shrinkage effect pulls group estimates toward the shared mean of the shrinkage group estimates in a model."]])
    pdf.get_layout(book, 1)
    pdf.get_layout(book, 0)
    ctx = {"glossary": {"shrinkage": {"en": "shrinkage", "ru": "стягивание"}, "group": {"en": "group estimates", "ru": "групповые оценки"}}}
    found = Engine()._find_excerpts(book, 0, "что такое стягивание и групповые оценки", ctx)
    assert found and found[0][0] == 1


# --- log and backups -------------------------------------------------------------

def test_backup_keeps_data_without_pdf_or_layout_and_old_copies_are_pruned(data, monkeypatch):
    book = make_book([["One sentence here."]])
    pdf.get_layout(book, 0)
    store.write_json(store.translation_path(book, "m", 0), {"paragraphs": {"0": {"text": "перевод"}}})
    notes.add(book, 0, "note", "мысль")
    saved = maintenance.make_backup()
    with zipfile.ZipFile(maintenance.backup_dir() / saved["name"]) as archive:
        names = archive.namelist()
        assert not [n for n in names if n.endswith("book.pdf") or "layout" in n]
        assert any(n.endswith("notes.json") for n in names) and any(n.endswith("settings.json") for n in names)
        translation = [n for n in names if "translations" in n][0]
        assert json.loads(archive.read(translation))["paragraphs"]["0"]["text"] == "перевод"
    folder = maintenance.backup_dir()
    for day in range(10):
        (folder / f"parallel-2020010{day}-000000.zip").write_bytes(b"x")
    maintenance.make_backup()
    assert len(list(folder.glob("parallel-*.zip"))) == maintenance.KEEP_BACKUPS
    assert saved["name"] in [b["name"] for b in maintenance.list_backups()]


def test_restored_backup_reconnects_when_the_same_pdf_is_opened_again(data):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "One sentence here.")
    raw = doc.tobytes()
    book = pdf.open_book(raw, "book.pdf")["id"]
    context.save(book, CTX)
    store.update_meta(book, lambda m: m.update(last_page=0))
    notes.add(book, 0, "note", "мысль")
    saved = maintenance.make_backup()
    import shutil
    shutil.rmtree(store.book_dir(book))
    with zipfile.ZipFile(maintenance.backup_dir() / saved["name"]) as archive:
        archive.extractall(store.DATA_DIR)
    (store.book_dir(book) / "book.pdf").write_bytes(raw)
    assert pdf.open_book(raw, "other.pdf")["id"] == book
    assert notes.all_notes(book)[0]["text"] == "мысль"


def test_daily_backup_only_when_due_and_only_with_books(data):
    assert maintenance.backup_if_due() is None
    make_book([["One sentence here."]])
    assert maintenance.backup_if_due() is not None
    assert maintenance.backup_if_due() is None


def test_log_file_records_engine_problems(data):
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        maintenance.setup_logging()
        logging.getLogger("parallel.engine").warning("проверка журнала")
        for handler in root.handlers:
            handler.flush()
        assert "проверка журнала" in maintenance.tail_log()
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
            logging.getLogger("uvicorn.error").removeHandler(handler)
            handler.close()


def test_toc_endpoint_skips_broken_entries(data, monkeypatch):
    doc = pymupdf.open()
    for _ in range(3):
        doc.new_page()
    doc.set_toc([[1, "Chapter 1", 1], [2, "Part", 3]])
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    store.update_meta(book, lambda m: m["toc"].append([1, "Broken", 99]))
    http = client_for(Engine(), monkeypatch)
    assert http.get(f"/api/books/{book}/toc").json() == [
        {"level": 1, "title": "Chapter 1", "page": 0}, {"level": 2, "title": "Part", "page": 2}]
