"""The book as spreads: original on the left, translation on the right. No model is involved."""
import pymupdf
from fastapi.testclient import TestClient

from app import main, pdf, store, translate


def test_spreads_hold_the_page_and_its_translation(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "The first page has one sentence.")
    doc.new_page().insert_text((72, 100), "The second page is not translated yet.")
    book = pdf.open_book(doc.tobytes(), "book.pdf")["id"]
    para = pdf.translatable(pdf.get_layout(book, 0))[0]
    text = "На первой странице одно предложение."
    store.write_json(store.translation_path(book, "m", 0),
                     {"paragraphs": {str(para["id"]): {"text": text, "tokens": translate.tokenize(text)}}})
    pdf.get_layout(book, 1)
    response = TestClient(main.app).post(f"/api/books/{book}/export-parallel.pdf", json={"indent": 1.5, "gap": 0.5, "align": "left", "family": "sans", "line_height": 1.6})
    assert response.status_code == 200
    with pymupdf.open(stream=response.content, filetype="pdf") as spreads:
        assert spreads.page_count == 2
        first = spreads[0]
        half = first.rect.width / 2
        assert half == doc[0].rect.width
        left = first.get_text(clip=pymupdf.Rect(0, 0, half, first.rect.height))
        right = first.get_text(clip=pymupdf.Rect(half, 0, first.rect.width, first.rect.height)).replace("\xa0", " ")
        assert "The first page" in left and "На первой странице" in " ".join(right.split())
        # Not translated yet: the original stays on the right, so nothing is silently missing.
        second = spreads[1].get_text(clip=pymupdf.Rect(half, 0, first.rect.width, first.rect.height))
        assert "not translated yet" in " ".join(second.split())
