"""What goes to the model and what is shown as it is."""
import pymupdf
import pytest

from app import classify, pdf, store
from app.engine import Engine
from app.pdf import Line, build_layout


def line(text, y, mono=0.0, math=0.0, x0=50, x1=450, known=True):
    tokens = text.split()
    step = (x1 - x0) / max(len(tokens), 1)
    words = [(t, (x0 + i * step, y, x0 + (i + 1) * step * 0.95, y + 10)) for i, t in enumerate(tokens)]
    return Line(x0, y, x1, y + 10, words, mono=mono, math=math, fonts_known=known)


def kinds(lines):
    _, paragraphs = build_layout(lines, 500, 800)
    return [(p["kind"], p["text"]) for p in paragraphs]


def test_code_block_merged_without_line_numbers():
    result = kinds([
        line("Here is the model we use:", 100),
        line("1", 120, x1=60),
        line("with pm.Model() as model:", 120, mono=1, x0=70),
        line("2", 134, x1=60),
        line("x = pm.Normal('x', 0, 1)", 134, mono=1, x0=90),
        line("3", 148, x1=60),
        line("Then we look at the result.", 170),
    ])
    assert [k for k, _ in result] == ["text", "code", "text"]
    assert result[1][1].splitlines()[0] == "with pm.Model() as model:"
    assert "1" not in result[1][1].split()


def test_code_keeps_indentation():
    _, paragraphs = build_layout([
        line("def f(x):", 100, mono=1, x0=50, x1=140),
        line("return x + 1", 114, mono=1, x0=90, x1=210),
    ], 500, 800)
    first, second = paragraphs[0]["text"].splitlines()
    assert first == "def f(x):"
    assert second.startswith("    return")


def test_mono_word_wrapped_inside_a_sentence_stays_prose():
    result = kinds([
        line("we pass the argument", 100),
        line("idata_kwargs=True", 114, mono=1),
        line("to the sampler and carry on reading.", 128),
    ])
    assert all(k == "text" for k, _ in result)


def test_prose_in_a_typewriter_font_is_still_translated():
    result = kinds([line("This whole report was typed on a machine", 100 + i * 14, mono=1) for i in range(5)])
    assert all(k == "text" for k, _ in result)


def test_formula_with_parts_out_of_vertical_order_stays_one_block():
    result = kinds([
        line("We define it as follows.", 100),
        line("p(θ) =", 140, math=1, x1=100),
        line("Γ(α+β)", 128, math=1, x0=110, x1=160),
        line("Γ(α)Γ(β)", 152, math=1, x0=110, x1=160),
        line("This gives the normalizing term for the rest.", 190),
    ])
    assert [k for k, _ in result] == ["text", "math", "text"]


def test_fraction_made_of_words_stays_one_formula():
    result = kinds([
        line("We can use probabilities as a measure of how likely these events are, assuming all of them.", 100, x0=50, x1=450),
        line("P(A) =", 134, math=1, x0=150, x1=190),
        line("number of outcomes in A", 128, x0=195, x1=320),
        line("total number of outcomes in S", 142, x0=195, x1=330),
        line("In this case there is only one outcome in A and there are eight outcomes in all of S here.", 175, x0=50, x1=450),
    ])
    assert [k for k, _ in result] == ["text", "math", "text"]


def test_short_centred_heading_far_from_any_formula_stays_prose():
    result = kinds([
        line("Some long sentence of body text that runs across the whole width of the column here.", 100, x0=50, x1=450),
        line("A Centred Heading", 150, x0=180, x1=320),
        line("Another long sentence of body text that runs across the whole width of the column.", 200, x0=50, x1=450),
    ])
    assert [k for k, _ in result] == ["text", "text", "text"]


def test_phrase_beside_a_formula_is_translated():
    result = kinds([line("4. Create the following dataset 𝑌= 10 sin(𝜋𝑋0𝑋1) + 20(𝑋2 −0.5)2 + 𝜖", 100, math=0.6)])
    assert result[0][0] == "text"


def test_sentence_with_some_math_stays_prose():
    result = kinds([line("where θ is the bias of the coin and α is a prior parameter here.", 100, math=0.05)])
    assert result[0][0] == "text"


def test_short_annotation_with_math_joins_formula():
    result = kinds([
        line("Γ(α) + Γ(β)", 100, math=1),
        line("normalizing constant θα−1", 114, math=0.3),
    ])
    assert [k for k, _ in result] == ["math"]


@pytest.mark.parametrize("text", ["28", "xix", "...........", "https://packt.link/bayesian", "12, 15"])
def test_plain_paragraphs(text):
    assert classify.is_plain(text)


@pytest.mark.parametrize("text", ["Introduction", "I", "mix", "Who this book is for", "2 of them left."])
def test_not_plain(text):
    assert not classify.is_plain(text)


def toc_rows():
    return [{"kind": "text", "text": t, "words": list(range(len(t.split())))} for t in
            ["Who this book is for ......", "Choosing the prior • 31", "Getting the posterior • 33",
             "The coin problem", "Model notation • 41", "28", "Summary ......", "Exercises", "29",
             "Conditional probability", "Likelihood • 30", "Posterior • 37"]]


def test_contents_page_is_a_reference_page():
    rows = toc_rows()
    assert classify.apply_paragraph_kinds(rows) is True
    assert all(r["kind"] == "plain" for r in rows)


def test_page_of_short_lines_without_page_numbers_is_translated():
    rows = [{"kind": "text", "text": f"A short line of verse {w}", "words": [1, 2, 3, 4, 5]}
            for w in "one two three four five six seven eight nine ten twelve eleven".split()]
    assert classify.apply_paragraph_kinds(rows) is False
    assert all(r["kind"] == "text" for r in rows)


def test_page_with_a_real_paragraph_is_not_a_reference_page():
    rows = toc_rows()
    rows.append({"kind": "text", "text": "long", "words": list(range(60))})
    assert classify.is_reference_page(rows) is False


def row(text, kind="text"):
    return {"kind": kind, "text": text, "words": list(range(len(text.split())))}


def test_table_with_a_sentence_is_translated():
    """Book page 103: numbers from a table looked like page numbers, and prose stayed untranslated."""
    rows = [row("Now, print the summary of model_t. You should get something like Table 2.4 here.")]
    rows += [row(c) for c in "mean sd hdi_3% hdi_97% 0.5 1.2 3.4 5.6 7.8 9.0 1.1 2.2 3.3".split()]
    assert classify.apply_paragraph_kinds(rows) is False
    assert rows[0]["kind"] == "text"


def test_page_with_code_is_not_a_reference_page():
    rows = [row(c) for c in "1 2 3 4 5 6 7 8 9 10 11 12 13".split()] + [row("x = 1", "code")]
    assert classify.is_reference_page(rows) is False


def test_index_rows_starting_with_page_numbers():
    """Book page 391."""
    rows = [row(t) for t in ["Index", "generalizing", "120, 121 linear regression", "usage scenarios",
                             "112 log space", "175 logistic regression", "126 coefficients", "131 logistic model",
                             "126–129 used", "92 posterior", "39 robust", "71 inferences"]]
    assert classify.is_reference_page(rows) is True


def test_end_of_contents_with_dot_leaders():
    """Book page 19: only a few rows are left on the last contents page."""
    rows = [row("Summary ........ 339"), row("........ 340", "plain"), row("Chapter 11: Where to Go Next"),
            row("343", "plain"), row("Other Books You May Enjoy"), row("354", "plain")]
    assert classify.is_reference_page(rows) is True


def test_contents_row_with_several_entries_merged():
    rows = [row("Summary ...... 339 Exercises ...... 340 Chapter 11 Where to Go Next ...... 343 Other Books You May Enjoy ...... 354"),
            row("Models ...... 12"), row("Priors"), row("Posterior"), row("Sampling"), row("Checks"), row("Plots")]
    assert classify.is_reference_page(rows) is True


def test_code_keeps_blank_lines():
    _, paragraphs = build_layout([
        line("x = f(1)", 100, mono=1, x1=120),
        line("y = g(x)", 135, mono=1, x1=120),
    ], 500, 800)
    assert paragraphs[0]["text"] == "x = f(1)\n\ny = g(x)"


@pytest.mark.parametrize("model_output, expected", [
    (r"Здесь $\Gamma$ — буква гамма", "Здесь Γ — буква гамма"),
    (r"параметры $\alpha$ и $\beta$", "параметры α и β"),
    ("стоит $5 и ещё $10", "стоит $5 и ещё $10"),
    (r"значение $x$ велико", "значение x велико"),
    (r"где $\hat{R}$ важна", r"где R̂ важна"),
    (r"тогда $Y \sim \mathcal{N}(\mu, \sigma)$ верно", "тогда Y ∼ N(μ, σ) верно"),
    (r"и $X_{0:9} \sim \mathcal{U}(0, 1)$.", "и X_0:9 ∼ U(0, 1)."),
    ("обычный текст", "обычный текст"),
])
def test_latex_from_the_model_becomes_symbols(model_output, expected):
    from app import translate
    assert translate.clean_math(model_output) == expected


def test_figure_caption_naming_a_function_is_translated():
    result = kinds([line("Figure 1.3: The output of pz.BetaBinomial(alpha=10, beta=10,", 100, mono=0.7)])
    assert result[0][0] == "text"


def test_label_inside_formula_keeps_it_whole():
    result = kinds([
        line("Γ(α) + Γ(β)", 100, math=1),
        line("normalizing constant", 114),
        line("θα−1(1−θ)β−1", 128, math=1),
    ])
    assert [k for k, _ in result] == ["math"]


def test_inline_code_does_not_cut_the_sentence():
    result = kinds([
        line("we pass the argument", 100),
        line("idata_kwargs=True", 112, mono=1, x1=200),
        line("to the sampler and carry on reading.", 124),
    ])
    assert len(result) == 1


def test_chapter_running_header_is_furniture_though_rare_in_the_book(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    doc = pymupdf.open()
    for n in range(100):
        page = doc.new_page()
        if n < 5:
            page.insert_text((72, 40), "Thinking Probabilistically")
        page.insert_text((72, 300), f"Body text number {n} sits here in the middle of the page.")
    meta = pdf.open_book(doc.tobytes(), "book.pdf")
    assert "thinking probabilistically" in meta["furniture"]
    assert [p["text"].split()[0] for p in pdf.get_layout(meta["id"], 0)["paragraphs"]] == ["Body"]


def test_scanned_code_needs_a_run_and_ordinary_text_stays_prose():
    single = kinds([line("x = 3", 100, known=False), line("is the value we choose for it in this example.", 114, known=False)])
    assert all(k == "text" for k, _ in single)
    run = kinds([line("import numpy as np", 100, known=False), line("x = np.zeros(3)", 114, known=False)])
    assert [k for k, _ in run] == ["code"]


# --- with real PDF pages -------------------------------------------------------

@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    store.save_settings({"model": "m"})
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "The model is written in the following way below.", fontname="tiro", fontsize=11)
    page.insert_text((72, 130), "with pm.Model() as model:", fontname="cour", fontsize=10)
    page.insert_text((90, 145), "x = pm.Normal('x', mu=0)", fontname="cour", fontsize=10)
    page.insert_text((72, 180), "After that we look at the sampled values closely.", fontname="tiro", fontsize=11)
    meta = pdf.open_book(doc.tobytes(), "book.pdf")
    return meta["id"]


def test_font_detection_on_a_real_page(book):
    layout = pdf.get_layout(book, 0)
    assert [p["kind"] for p in layout["paragraphs"]] == ["text", "code", "text"]
    # 18 pt of indent at 6 pt per Courier character.
    assert layout["paragraphs"][1]["text"] == "with pm.Model() as model:\n   x = pm.Normal('x', mu=0)"


def test_engine_translates_only_prose_and_keeps_continuity_across_code(book, monkeypatch):
    from app import translate
    calls = []

    def fake(text, ctx, meta, page, previous, model, on_text=None, **kwargs):
        calls.append((text, previous))
        return "перевод"

    monkeypatch.setattr(translate, "translate_paragraph", fake)
    monkeypatch.setattr(translate, "align", lambda *a, **k: [])
    from app import context
    context.save(book, {"profile": {"title": "T"}, "glossary": {}, "chunks": [], "next_page": 1,
                        "synthesis": {"summary": "", "style": ""}, "cleaned": context.CLEAN_VERSION})
    engine = Engine()
    engine.touch()
    engine.focus(book, 0)
    for _ in range(2):
        engine._next_step()()
    assert engine._next_step() is None
    assert [c[0].split()[0] for c in calls] == ["The", "After"]
    assert calls[1][1] == ("The model is written in the following way below.", "перевод")


def test_old_layout_is_upgraded_and_only_stale_translations_dropped(book):
    layout = pdf.get_layout(book, 0)
    path = store.layout_path(book, 0)
    translation = store.translation_path(book, "m", 0)

    store.write_json(translation, {"paragraphs": {"0": {"text": "сохранён"}}})
    old = dict(layout)
    old.pop("version")
    store.write_json(path, old)
    pdf.get_layout(book, 0)
    assert translation.exists()  # same paragraphs: the translation is still good

    old["paragraphs"] = [dict(layout["paragraphs"][0], text="split differently before")]
    store.write_json(path, old)
    upgraded = pdf.get_layout(book, 0)
    assert upgraded["version"] == pdf.LAYOUT_VERSION
    assert store.read_json(translation)["paragraphs"] == {}  # its paragraph no longer exists
