"""Compare models on the same PDF: brief, translation, alignment, and how long each takes.

    uv run python tools/compare_models.py samples/keeper.pdf gemma4:12b qwen3:14b

Uses a temporary data folder, so the app's library is left alone.
Writes a Markdown report next to the PDF (<name>.compare.md).
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["PARALLEL_DATA"] = tempfile.mkdtemp(prefix="parallel-compare-")

from app import context, pdf, store, translate  # noqa: E402

MAX_PARAGRAPHS = 8


def run(book_id: str, model: str) -> list[str]:
    meta = store.get_meta(book_id)
    store.context_path(book_id).unlink(missing_ok=True)
    out = [f"## {model}", ""]

    started = time.perf_counter()
    context.build_profile(book_id, model)
    out.append(f"Профиль: {time.perf_counter() - started:.1f} с")
    started = time.perf_counter()
    while not context.analysis_done(context.load(book_id), meta["page_count"]):
        context.analyze_next(book_id, model)
    out.append(f"Анализ всей книги ({meta['page_count']} стр.): {time.perf_counter() - started:.1f} с")
    ctx = context.load(book_id)
    out += ["", "Глоссарий:", "", context.format_glossary(list(ctx["glossary"].values())), ""]

    translate_time = align_time = 0.0
    words_total = 0
    links_total = 0
    tokens_total = 0
    previous = None
    done = 0
    for page in range(meta["page_count"]):
        layout = pdf.get_layout(book_id, page)
        for para in layout["paragraphs"]:
            if done >= MAX_PARAGRAPHS:
                break
            started = time.perf_counter()
            text = translate.translate_paragraph(para["text"], ctx, meta, page, previous, model)
            translate_time += time.perf_counter() - started
            tokens = translate.tokenize(text)
            started = time.perf_counter()
            links = translate.align([layout["words"][i] for i in para["words"]], tokens, model)
            align_time += time.perf_counter() - started
            words_total += len(para["words"])
            links_total += sum(len(src) for src, _ in links)
            tokens_total += sum(1 for t in tokens if "i" in t)
            out += [f"> {para['text']}", "", text, "",
                    "Связи: " + "; ".join(
                        " ".join(layout["words"][s]["t"] for s in src) + " → " +
                        " ".join(t["t"] for t in tokens if t.get("i") in tgt)
                        for src, tgt in links[:12]), ""]
            previous = (para["text"], text)
            done += 1
    out.insert(3, f"Перевод: {translate_time:.1f} с на {words_total} слов "
                  f"({words_total / max(translate_time, .01) * 60:.0f} слов/мин)")
    out.insert(4, f"Сопоставление: {align_time:.1f} с, покрыто {links_total} из {words_total} слов оригинала")
    return out


def main() -> None:
    pdf_path = Path(sys.argv[1])
    models = sys.argv[2:]
    meta = pdf.open_book(pdf_path.read_bytes(), pdf_path.name)
    report = [f"# Сравнение моделей: {pdf_path.name}", ""]
    for model in models:
        print("Модель:", model, flush=True)
        report += run(meta["id"], model) + [""]
    target = pdf_path.with_suffix(".compare.md")
    target.write_text("\n".join(report), "utf-8")
    print("Отчёт:", target)


if __name__ == "__main__":
    main()
