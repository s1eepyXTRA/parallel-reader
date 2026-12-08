"""Drawn figures with their labels, Symbol-font letters, and translations kept when a page is
split anew. No model is involved."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import classify, context, main, pdf, store, translate
from app.engine import Engine

BODY = ("The first step in creating a model is to train it on a large corpus of text data, sometimes "
        "referred to as raw text that was collected from many places over many years.")


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    return tmp_path


def figure_page() -> bytes:
    """Body text, a drawn diagram whose callouts sit beside its boxes, a caption, more body text."""
    doc = pymupdf.open()
    page = doc.new_page()
    y = 80
    for _ in range(4):
        page.insert_textbox(pymupdf.Rect(72, y, 523, y + 60), BODY, fontsize=10, fontname="tiro")
        y += 62
    shape = page.new_shape()
    for x in (150, 300):
        shape.draw_rect(pymupdf.Rect(x, 360, x + 110, 430))
    shape.draw_line(pymupdf.Point(260, 395), pymupdf.Point(300, 395))
    shape.finish(color=(0, 0, 0), width=1)
    shape.commit()
    page.insert_text((165, 400), "Raw text", fontsize=9, fontname="helv")
    page.insert_text((150, 350), "An LLM is pretrained", fontsize=8, fontname="hebo")   # above the boxes
    page.insert_text((150, 359), "on unlabeled data.", fontsize=8, fontname="hebo")
    page.insert_text((300, 444), "x(2)", fontsize=8, fontname="helv")                  # a formula letter
    page.insert_text((415, 400), "Fine-tuned", fontsize=8, fontname="hebo")           # beside them
    page.insert_text((72, 470), "Figure 1.3 Pretraining an LLM involves next-word prediction.", fontsize=9, fontname="hebo")
    y = 490
    for _ in range(2):
        page.insert_textbox(pymupdf.Rect(72, y, 523, y + 60), BODY, fontsize=10, fontname="tiro")
        y += 62
    return doc.tobytes()


def test_labels_beside_a_drawing_belong_to_the_figure(data):
    book = pdf.open_book(figure_page(), "book.pdf")["id"]
    layout = pdf.get_layout(book, 0)
    figures = [p for p in layout["paragraphs"] if p["kind"] == classify.FIGURE]
    assert len(figures) == 1
    labels = [label["text"] for label in figures[0]["labels"]]
    assert "An LLM is pretrained on unlabeled data." in labels  # two lines, one label
    assert "Raw text" in labels and "Fine-tuned" in labels
    assert "x(2)" not in labels  # formula letters stay as drawn
    texts = [p["text"] for p in layout["paragraphs"] if p["kind"] != classify.FIGURE]
    assert not any(t in ("Raw text", "Fine-tuned", "x(2)") or "pretrained" in t for t in texts)
    assert any(t.startswith("Figure 1.3") for t in texts)  # the caption is read as text
    assert sum(t.startswith("The first step") for t in texts) == 6  # body text untouched
    top = figures[0]["box"][1] * layout["height"]
    assert top < 345  # the box now holds the callout above the drawing


def test_figure_labels_are_translated_together_and_shown(data, monkeypatch):
    book = pdf.open_book(figure_page(), "book.pdf")["id"]
    context.save(book, {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 1,
                        "synthesis": {"summary": "s", "style": "s"}, "cleaned": context.CLEAN_VERSION})
    asked = []

    def labels(texts, ctx, meta, page, model):
        asked.append(texts)
        return [f"ru:{t}" for t in texts]

    monkeypatch.setattr(translate, "translate_paragraph", lambda *a, **k: "перевод")
    monkeypatch.setattr(translate, "translate_labels", labels)
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    for _ in range(30):
        step = engine._next_step()
        if step is None:
            break
        step()
    assert len(asked) == 1  # one request for the whole figure
    monkeypatch.setattr(main, "engine", engine)
    state = TestClient(main.app).get(f"/api/books/{book}/pages/0").json()
    figure = next(p for p in state["paragraphs"] if p["kind"] == "figure")
    assert {label["ru"] for label in figure["labels"]} == {f"ru:{t}" for t in asked[0]}


def test_a_caption_stored_last_takes_its_place_and_the_sentence_runs_on(data):
    """Some PDFs keep the caption after all the text: read so, it cut the page's last sentence."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(72, 80, 523, 140), BODY, fontsize=10, fontname="tiro")
    shape = page.new_shape()
    shape.draw_rect(pymupdf.Rect(150, 160, 450, 300))
    shape.finish(color=(0, 0, 0), width=1)
    shape.commit()
    page.insert_textbox(pymupdf.Rect(72, 340, 523, 400), BODY, fontsize=10, fontname="tiro")
    page.insert_textbox(pymupdf.Rect(72, 400, 523, 460), "Although the model was designed for translation, GPT models despite their larger yet",
                        fontsize=10, fontname="tiro")
    page.insert_text((72, 315), "Figure 1.8", fontsize=9, fontname="hebo")  # stored after the text
    page.insert_text((130, 315), "The architecture uses only the decoder.", fontsize=9, fontname="hebo")
    doc.new_page().insert_textbox(pymupdf.Rect(72, 80, 523, 140), "simpler architecture, are remarkably good at it.", fontsize=10, fontname="tiro")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    layout = pdf.get_layout(book, 0)
    texts = [p["text"] for p in pdf.in_reading_order(layout) if p["kind"] != classify.FIGURE]
    assert texts[1] == "Figure 1.8" and texts[2] == "The architecture uses only the decoder."
    assert texts[-1].startswith("Although")
    assert [p["id"] for p in layout["paragraphs"]] == list(range(len(layout["paragraphs"])))
    last = pdf.translatable(layout)[-1]
    source, _ = pdf.translation_source(book, 0, last)
    assert source.endswith("remarkably good at it.")  # the sentence continues on the next page


def test_symbol_font_letters_become_greek():
    assert pdf._symbol_chars("scores  and ") == "scores ω and α"
    assert pdf._symbol_chars("plain text") == "plain text"


def test_translations_follow_their_paragraphs_when_the_page_is_split_anew(data):
    book = pdf.open_book(figure_page(), "book.pdf")["id"]
    layout = pdf.get_layout(book, 0)
    caption = next(p for p in layout["paragraphs"] if p["text"].startswith("Figure 1.3"))
    first = layout["paragraphs"][0]
    store.write_json(store.translation_path(book, "m", 0), {"paragraphs": {
        str(caption["id"]): {"text": "подпись", "links": [[[caption["words"][0]], [0]]]},
        str(first["id"]): {"text": "первый", "links": [[[first["words"][1]], [0]]]},
    }})
    # The same page as an older version split it: a stray label paragraph before everything else.
    old = {**layout, "version": 5, "words": [{"i": 0, "t": "Stray", "boxes": [[0.1, 0.1, 0.2, 0.12]]}]
           + [{**w, "i": w["i"] + 1} for w in layout["words"]],
           "paragraphs": [{"id": 0, "words": [0], "text": "Stray", "kind": "text"}]
           + [{**p, "id": p["id"] + 1, "words": [i + 1 for i in p["words"]]} for p in layout["paragraphs"]]}
    store.write_json(store.translation_path(book, "m", 0), {"paragraphs": {
        str(caption["id"] + 1): {"text": "подпись", "links": [[[caption["words"][0] + 1], [0]]]},
        str(first["id"] + 1): {"text": "первый", "links": [[[first["words"][1] + 1], [0]]]},
        "0": {"text": "лишний"},
    }})
    store.write_json(store.layout_path(book, 0), old)
    new = pdf.get_layout(book, 0)
    saved = store.read_json(store.translation_path(book, "m", 0))["paragraphs"]
    assert saved[str(caption["id"])] == {"text": "подпись", "links": [[[caption["words"][0]], [0]]]}
    assert saved[str(first["id"])]["links"] == [[[first["words"][1]], [0]]]
    assert "лишний" not in [e["text"] for e in saved.values()]
    assert new["version"] == pdf.LAYOUT_VERSION
