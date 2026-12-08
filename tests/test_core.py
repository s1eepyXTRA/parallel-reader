from app import context, ocr, translate
from app.pdf import Line, build_layout


def line(text, x0, y0, x1, h=10):
    words = []
    cursor = x0
    tokens = text.split()
    step = (x1 - x0) / max(len(tokens), 1)
    for token in tokens:
        words.append((token, (cursor, y0, cursor + step * 0.9, y0 + h)))
        cursor += step
    return Line(x0, y0, x1, y0 + h, words)


def layout_texts(lines, furniture=frozenset()):
    _, paragraphs = build_layout(lines, 500, 800, furniture)
    return [p["text"] for p in paragraphs]


def test_hyphenated_word_rejoined_with_both_boxes():
    words, paragraphs = build_layout(
        [line("the trans-", 50, 100, 450), line("lation works.", 50, 112, 300)], 500, 800)
    assert paragraphs[0]["text"] == "the translation works."
    joined = next(w for w in words if w["t"] == "translation")
    assert len(joined["boxes"]) == 2


def test_capitalised_hyphen_is_not_joined():
    _, paragraphs = build_layout([line("Anglo-", 50, 100, 450), line("Saxon times.", 50, 112, 300)], 500, 800)
    assert paragraphs[0]["text"] == "Anglo- Saxon times."


def test_page_number_and_running_header_removed():
    texts = layout_texts(
        [line("MY BOOK 12", 50, 20, 200), line("Body text here.", 50, 200, 450), line("12", 240, 770, 260)],
        furniture={"my book #"})
    assert texts == ["Body text here."]


def test_digit_in_body_is_kept():
    assert layout_texts([line("42", 50, 400, 70)]) == ["42"]


def test_first_line_indent_starts_paragraph():
    texts = layout_texts([
        line("first paragraph runs along the whole width", 50, 100, 450),
        line("and finishes here at the end of the column.", 50, 112, 450),
        line("second paragraph starts with an indent and", 66, 124, 450),
        line("carries on below it as you would expect.", 50, 136, 450),
    ])
    assert len(texts) == 2
    assert texts[1].startswith("second")


def test_heading_without_gap_is_separate_from_body():
    texts = layout_texts([
        line("1. Introduction", 50, 100, 150),
        line("Readers resolve pronouns effortlessly but models", 50, 112, 450),
        line("frequently fail once an entity has gone unmentioned", 50, 124, 450),
        line("for several paragraphs of the running text here.", 50, 136, 400),
    ])
    assert texts[0] == "1. Introduction"
    assert len(texts) == 2


def test_big_gap_starts_paragraph():
    assert len(layout_texts([line("One line.", 50, 100, 450), line("Next.", 50, 140, 450)])) == 2


def test_unfinished_sentence_continues_across_columns():
    texts = layout_texts([
        line("this sentence reaches the bottom of the", 50, 700, 240),
        line("next column where it ends properly.", 270, 100, 460),
    ])
    assert len(texts) == 1


def test_finished_sentence_breaks_across_columns():
    texts = layout_texts([
        line("this sentence ends in the first column.", 50, 700, 240),
        line("And this one belongs to the next.", 270, 100, 460),
    ])
    assert len(texts) == 2


def test_tokenize_indexes_only_words_and_preserves_text():
    tokens = translate.tokenize("Он — кто-то, 2 раза!")
    assert "".join(t["t"] for t in tokens) == "Он — кто-то, 2 раза!"
    assert [t["t"] for t in tokens if "i" in t] == ["Он", "кто-то", "2", "раза"]
    assert [t["i"] for t in tokens if "i" in t] == [0, 1, 2, 3]


SRC = "she took off the hat and she left".split()
TGT = "она сняла шляпу и она ушла".split()


def test_parse_pairs_handles_phrases_and_word_order():
    output = "She => она\ntook off => сняла\nhat => шляпу\nand => и\nshe => она\nleft => ушла"
    assert translate.parse_pairs(output, SRC, TGT) == [
        [[0], [0]], [[1, 2], [1]], [[4], [2]], [[5], [3]], [[6], [4]], [[7], [5]]]


def test_parse_pairs_ignores_invented_words_and_noise():
    output = "Sure, here are the pairs:\nhat => шапку-невидимку\nzebra => она\nhat => шляпу"
    assert translate.parse_pairs(output, SRC, TGT) == [[[4], [2]]]


def test_parse_pairs_failed_line_does_not_consume_words():
    assert translate.parse_pairs("she => зебра\nshe => она", SRC, TGT) == [[[0], [0]]]


def test_parse_pairs_accepts_one_clear_inflected_stem():
    assert translate.parse_pairs("ledgers => гроссбухов", ["ledgers"], ["гроссбухи"]) == [[[0], [0]]]


def test_align_maps_back_to_page_word_ids(monkeypatch):
    monkeypatch.setattr(translate.llm, "chat", lambda *a, **k: "Hello => Привет\nworld => мир")
    words = [{"i": 40, "t": "“Hello,"}, {"i": 41, "t": "—"}, {"i": 42, "t": "world”"}]
    assert translate.align(words, translate.tokenize("Привет, мир"), "m") == [[[40], [0]], [[42], [1]]]


def test_hyphen_split_token_maps_to_one_page_word(monkeypatch):
    monkeypatch.setattr(translate.llm, "chat", lambda *a, **k: "word => слово\nother => другое")
    words = [{"i": 7, "t": "word—other"}]
    links = translate.align(words, translate.tokenize("слово другое"), "m")
    assert links == [[[7], [0]], [[7], [1]]]


def test_glossary_first_rendering_wins_and_gender_refines():
    glossary = {}
    context.merge_glossary(glossary, [{"en": "Morgan", "ru": "Морган", "kind": "person", "gender": "unknown"}])
    context.merge_glossary(glossary, [{"en": "morgan", "ru": "Морганa", "kind": "person", "gender": "female"}])
    assert glossary["morgan"]["ru"] == "Морган"
    assert glossary["morgan"]["gender"] == "female"


def test_glossary_matches_endings_but_not_inside_words():
    glossary = {"keeper": {"en": "Keeper", "ru": "Смотритель"}, "ash": {"en": "Ash", "ru": "Эш"}}
    found = context.relevant_glossary(glossary, "The Keepers washed up.")
    assert [e["en"] for e in found] == ["Keeper"]


def test_person_found_by_part_of_name_but_not_by_common_word():
    glossary = {"tobias wren": {"en": "Tobias Wren", "ru": "Тобиас Рен", "kind": "person"}}
    assert context.relevant_glossary(glossary, "Wren stayed.")
    assert not context.relevant_glossary(glossary, "A wren sang.")


def test_section_summary_uses_closest_earlier_chunk():
    ctx = {"chunks": [{"start": 0, "end": 9, "summary": "a"}, {"start": 10, "end": 19, "summary": "b"}]}
    assert context.section_summary(ctx, 15) == "b"
    assert context.section_summary(ctx, 25) == "b"
    assert context.section_summary({"chunks": []}, 3) == ""


def ocr_line(text, x0, y0, x1):
    return (x0, y0, x1, y0 + 12, ocr.split_line_into_words(text, x0, y0, x1, y0 + 12))


def test_ocr_fragments_of_one_line_are_glued():
    merged = ocr.merge_fragments([ocr_line("right part", 200, 100, 400), ocr_line("left part", 50, 101, 190)])
    assert len(merged) == 1
    assert " ".join(w for w, _ in merged[0][4]) == "left part right part"


def test_ocr_columns_are_not_glued():
    assert len(ocr.merge_fragments([ocr_line("left", 50, 100, 280), ocr_line("right", 310, 100, 540)])) == 2


def test_ocr_two_columns_read_left_then_right_with_title_first():
    lines = [ocr_line("Title across the page", 50, 20, 540)]
    for i in range(6):
        lines.append(ocr_line(f"left{i}", 50, 60 + i * 14, 280))
        lines.append(ocr_line(f"right{i}", 310, 60 + i * 14, 540))
    order = [l[4][0][0] for l in ocr.reading_order(lines, 600)]
    assert order == ["Title"] + [f"left{i}" for i in range(6)] + [f"right{i}" for i in range(6)]


def test_ocr_single_column_stays_top_to_bottom():
    lines = [ocr_line(f"line{i}", 50, 300 - i * 14, 550) for i in range(10)]
    order = [l[4][0][0] for l in ocr.reading_order(lines, 600)]
    assert order == [f"line{i}" for i in range(9, -1, -1)]


def test_ocr_words_split_proportionally_inside_line_box():
    words = ocr.split_line_into_words("aa bbbb", 0, 5, 70, 15)
    assert [w for w, _ in words] == ["aa", "bbbb"]
    assert words[0][1][0] == 0
    assert abs(words[1][1][2] - 70) < 1e-6
    assert words[0][1][2] < words[1][1][0]
