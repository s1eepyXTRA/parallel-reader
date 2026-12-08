"""Generate test PDFs: a small novel, a two-column paper and a scan-only copy of the novel.
The story is written for testing: 'Morgan' is a woman whose gender shows only through
pronouns, and 'bank', 'Keeper', 'draft' and 'the Tide' need context to translate well."""
from __future__ import annotations

import io
from pathlib import Path

import pymupdf as fitz

OUT = Path(__file__).resolve().parent.parent / "samples"

STORY = [
    "Chapter One: The Lamp at Harrow Point",
    "Morgan Vale had kept the light at Harrow Point for eleven years, and in all that time the sea had never once "
    "asked her permission for anything. She climbed the iron stairs each evening with a can of oil and a head full "
    "of arithmetic, because a Keeper who lost count of the Tide did not remain a Keeper for long.",
    "The village below called her the Keeper, as if the title were a name, and they left bread on the bottom step "
    "without ever knocking. She preferred it that way. On the morning the survey boat came, she was down on the "
    "bank of the Ash, mending a net, when the stranger waded across with his boots held over his head.",
    "\"You are the one who writes the tables,\" he said. He did not offer his hand. His name was Tobias Wren, and he "
    "had the pale, careful look of a man who had spent more of his life with paper than with weather.",
    "\"I write down what the water does,\" Morgan said. \"It does not read them.\" She bit off the twine and looked at "
    "him properly. The draft of his boat was far too deep for the channel, and she told him so. He wrote that down, "
    "which annoyed her more than an argument would have.",
    "Wren had come on behalf of the bank in Carrow, which held the note on the harbour and wanted to know whether "
    "the harbour would still exist in twenty years. The directors had seen a draft of the coastal report. They had "
    "not liked it, and they had sent him to prove it wrong.",
    "Chapter Two: The Tide Tables",
    "She showed him the ledgers because refusing would have taken longer. There were forty years of them, the first "
    "ten in old Hesper's cramped hand, and the rest in her own. Every high water and every low, every storm, every "
    "morning the fog came in so thick that the lamp burned until noon.",
    "He read for three days without saying anything useful. On the fourth he came up the stairs at dusk, out of "
    "breath, and laid a page on the table under the lamp. \"Your numbers drift,\" he said. \"Not by much. A finger's "
    "width every winter, and always the same way.\"",
    "\"I know,\" she said, and went on trimming the wick. Hesper had known too, and had told no one, and had died "
    "with the knowledge in a house that now stood two hundred yards closer to the water than the day it was built.",
    "Wren stared at her. The light began its slow turn above them, sweeping out across the Ash and the drowned "
    "fields beyond it, and for a moment neither of them spoke. Somewhere below, the Tide was coming in, patient as "
    "a creditor, exactly when the tables said it would.",
    "\"The bank will close the harbour,\" he said at last. \"If I show them this, they will call in the note before "
    "spring. Three hundred people live on that note, whether they know it or not.\"",
    "\"Then you had better decide what your paper is for,\" said Morgan. She handed him the oil can. It was heavier "
    "than it looked, and he nearly dropped it, and she almost smiled.",
    "Chapter Three: What the Water Keeps",
    "The storm of the second of November took the sea wall in a single night. By morning the lower street was a "
    "tidal pool with chairs floating in it, and the villagers stood on the bank in silence and looked up at the "
    "lamp, which had not gone out.",
    "Wren stayed. No one had asked him to. He carried sandbags badly and kept records well, and by the end of the "
    "month the children had started calling him the Clerk, which was as close to affection as Harrow Point allowed. "
    "He sent the directors a short letter and did not enclose the tables.",
    "In December Morgan took him to the old mark on the sea cliff, where Hesper had cut a line in the rock the year "
    "she arrived. The water now stood well above it at every spring tide. She put her palm flat against the stone "
    "and kept it there for some time, as one might with a horse that had carried one a long way and could not be "
    "asked to go much further.",
    "\"How long?\" he asked. She told him. It was longer than the bank had feared and shorter than the village "
    "hoped, and for the first time in eleven years she said the number aloud to another person. It did not make the "
    "water any lower, but she found she slept that night.",
]

PAPER = [
    "Attention Decay in Recurrent Reading Models",
    "Abstract. We study how a recurrent reading model loses track of earlier entities as a document grows. Our "
    "main finding is that attention decay depends less on length than on the density of coreference chains.",
    "1. Introduction",
    "Readers resolve pronouns effortlessly, yet machine reading models frequently fail once an entity has not been "
    "mentioned for several paragraphs. Earlier work attributes this failure to limited memory capacity. We argue "
    "that the capacity explanation is incomplete, since models with a larger hidden state show the same pattern on "
    "documents with sparse coreference.",
    "We make two contributions. First, we define a decay measure that can be computed without labelled data. "
    "Second, we show on three corpora that this measure predicts the error rate of pronoun resolution better than "
    "document length does.",
    "2. Method",
    "Let a document be a sequence of tokens, and let each entity have a set of mentions. For every mention we compute "
    "the attention weight assigned to the previous mention of the same entity. The decay of a model is the slope of "
    "these weights regressed on the distance between mentions, averaged over entities.",
    "Models were trained for twenty epochs with the learning rate reduced on plateau. The hidden state size varied "
    "from 256 to 2048 units. All other hyperparameters were held fixed to keep the comparison simple.",
    "3. Results",
    "Across all corpora decay was strongly correlated with the rate of pronoun errors. Doubling the hidden state "
    "reduced decay only on the densest corpus. Length alone explained very little of the variance once chain "
    "density was included in the model.",
    "4. Conclusion",
    "Capacity is not the whole story. Future reading models should spend their resources on maintaining entity "
    "representations rather than on simply enlarging memory.",
]


def make_book(path: Path) -> None:
    doc = fitz.open()
    doc.set_metadata({"title": "The Keeper of Harrow Point", "author": "A. Test"})
    width, height = 432, 648
    margin = 54
    font, size, leading = "tiro", 11.5, 16
    page = None
    y = 0.0
    number = 0

    def new_page():
        nonlocal page, y, number
        page = doc.new_page(width=width, height=height)
        number += 1
        page.insert_text((margin, 34), "THE KEEPER OF HARROW POINT", fontname="tiro", fontsize=8)
        page.insert_text((width / 2 - 5, height - 26), str(number), fontname="tiro", fontsize=9)
        y = margin + 12

    def wrap(text: str, first_indent: float, font_size: float, name: str):
        lines, current, indent = [], "", first_indent
        limit = width - 2 * margin
        for word in text.split():
            candidate = f"{current} {word}".strip()
            if fitz.get_text_length(candidate, fontname=name, fontsize=font_size) + indent > limit:
                lines.append((current, indent))
                current, indent = word, 0.0
            else:
                current = candidate
        lines.append((current, indent))
        return lines

    new_page()
    for block in STORY:
        heading = block.startswith("Chapter")
        name = "tibo" if heading else font
        fsize = 15 if heading else size
        if heading and number >= 1 and y > margin + 12:
            y += leading * 1.5
        for text, indent in wrap(block, 0 if heading else 16, fsize, name):
            if y + leading > height - margin:
                new_page()
            page.insert_text((margin + indent, y), text, fontname=name, fontsize=fsize)
            y += leading * (1.4 if heading else 1)
        if heading:
            y += leading * 0.6
    doc.save(path)
    doc.close()


def make_paper(path: Path) -> None:
    doc = fitz.open()
    doc.set_metadata({"title": "Attention Decay in Recurrent Reading Models"})
    width, height = 612, 792
    margin, gutter = 54, 22
    col_w = (width - 2 * margin - gutter) / 2
    page = doc.new_page(width=width, height=height)
    page.insert_textbox(fitz.Rect(margin, 50, width - margin, 90), PAPER[0], fontname="tibo", fontsize=17, align=1)
    columns = [fitz.Rect(margin, 100, margin + col_w, height - 54),
               fitz.Rect(margin + col_w + gutter, 100, width - margin, height - 54)]
    html = "".join(
        f"<h3>{b}</h3>" if b[0].isdigit() and len(b) < 30 else f"<p>{b}</p>" for b in PAPER[1:]
    )
    story = fitz.Story(html=f"<body style='font-size:10.5pt;font-family:serif'>{html}</body>")
    buffer = io.BytesIO()
    writer = fitz.DocumentWriter(buffer)
    # Lay the two columns out through Story so block order matches real typeset papers.
    index = 0
    more = 1
    while more:
        device = writer.begin_page(fitz.Rect(0, 0, width, height))
        for rect in columns:
            if not more:
                break
            more, _ = story.place(rect)
            story.draw(device)
            index += 1
        writer.end_page()
    writer.close()
    laid_out = fitz.open(stream=buffer.getvalue(), filetype="pdf")
    page.show_pdf_page(page.rect, laid_out, 0)
    for extra in range(1, laid_out.page_count):
        next_page = doc.new_page(width=width, height=height)
        next_page.show_pdf_page(next_page.rect, laid_out, extra)
    doc.save(path)
    doc.close()
    laid_out.close()


def make_scan(source: Path, path: Path) -> None:
    """Image-only copy: no text layer at all, as with a real scanned book."""
    out = fitz.open()
    with fitz.open(source) as doc:
        for page in doc:
            pix = page.get_pixmap(dpi=200, colorspace=fitz.csGRAY)
            new = out.new_page(width=page.rect.width, height=page.rect.height)
            new.insert_image(new.rect, pixmap=pix)
    out.save(path)
    out.close()


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    make_book(OUT / "keeper.pdf")
    make_paper(OUT / "paper-two-columns.pdf")
    make_scan(OUT / "keeper.pdf", OUT / "keeper-scan.pdf")
    print("Samples written to", OUT)
