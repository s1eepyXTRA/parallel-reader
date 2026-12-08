"""Measure word alignment against hand-labelled pairs.

    uv run python tools/eval_alignment.py gemma4:12b qwen3:14b

precision: of labelled English words the model linked, how many point at the right Russian word.
coverage:  how many labelled English words got any link. A wrong highlight is worse than none.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

from app import translate  # noqa: E402

CASES = [
    {
        "en": "Morgan Vale had kept the light at Harrow Point for eleven years, and in all that time the sea had "
              "never once asked her permission for anything. She climbed the iron stairs each evening with a can "
              "of oil and a head full of arithmetic, because a Keeper who lost count of the Tide did not remain a "
              "Keeper for long.",
        "ru": "Морган Вейл уже одиннадцать лет охраняла свет на Харроу-Пойнт, и за всё это время море ни разу не "
              "спрашивало у неё разрешения. Каждый вечер она поднималась по железной лестнице с банкой масла и "
              "головой, полной расчётов, ведь Смотритель, который терял счёт Приливу, не мог долго оставаться на посту.",
        "gold": {"Morgan": "Морган", "Vale": "Вейл", "light": "свет", "eleven": "одиннадцать", "years": "лет",
                 "kept": "охраняла", "sea": "море", "permission": "разрешения", "climbed": "поднималась",
                 "iron": "железной", "stairs": "лестнице", "evening": "вечер", "can": "банкой", "oil": "масла",
                 "head": "головой", "arithmetic": "расчётов", "Tide": "Приливу"},
    },
    {
        "en": "The village below called her the Keeper, as if the title were a name, and they left bread on the "
              "bottom step without ever knocking. She preferred it that way. On the morning the survey boat came, "
              "she was down on the bank of the Ash, mending a net, when the stranger waded across with his boots "
              "held over his head.",
        "ru": "Деревня внизу называла её Смотрителем, будто этот титул был именем, и они оставляли хлеб на нижней "
              "ступеньке, ни разу не постучав. Ей это нравилось. В то утро, когда прибыла измерительная лодка, она "
              "находилась на берегу Эша и чинила сеть, когда незнакомец перебрался через воду, держа сапоги над головой.",
        "gold": {"village": "Деревня", "Keeper": "Смотрителем", "title": "титул", "name": "именем", "bread": "хлеб",
                 "bottom": "нижней", "step": "ступеньке", "knocking": "постучав", "morning": "утро", "boat": "лодка",
                 "bank": "берегу", "Ash": "Эша", "mending": "чинила", "net": "сеть", "stranger": "незнакомец",
                 "boots": "сапоги", "head": "головой"},
    },
    {
        "en": "Wren had come on behalf of the bank in Carrow, which held the note on the harbour and wanted to know "
              "whether the harbour would still exist in twenty years. The directors had seen a draft of the coastal "
              "report. They had not liked it, and they had sent him to prove it wrong.",
        "ru": "Рен прибыл от имени банка в Карроу, который владел правами на гавань и хотел узнать, сохранится ли "
              "она через двадцать лет. Директора ознакомились с черновиком прибрежного отчета. Он им не понравился, "
              "и они отправили его, чтобы он опроверг эти выводы.",
        "gold": {"Wren": "Рен", "bank": "банка", "Carrow": "Карроу", "twenty": "двадцать", "years": "лет",
                 "directors": "Директора", "draft": "черновиком", "coastal": "прибрежного", "report": "отчета",
                 "exist": "сохранится", "sent": "отправили", "liked": "понравился"},
    },
]


def evaluate(model: str) -> None:
    right = wrong = missing = 0
    started = time.perf_counter()
    for case in CASES:
        words = [{"i": i, "t": t} for i, t in enumerate(case["en"].split())]
        tokens = translate.tokenize(case["ru"])
        links = translate.align(words, tokens, model)
        by_token = {t["i"]: t["t"] for t in tokens if "i" in t}
        mapped: dict[str, list[str]] = {}
        for src, tgt in links:
            for s in src:
                key = translate._word_tokens(words[s]["t"])[0]
                mapped.setdefault(key, []).extend(by_token[t].lower() for t in tgt)
        for en, ru in case["gold"].items():
            got = mapped.get(en.lower())
            if got is None:
                missing += 1
                print(f"   нет связи: {en}")
            elif ru.lower() in got:
                right += 1
            else:
                wrong += 1
                print(f"   ОШИБКА: {en} → {got}, ожидалось {ru}")
    elapsed = time.perf_counter() - started
    total = right + wrong + missing
    print(f"{model}: точность {right / max(right + wrong, 1):.1%}, покрытие {(right + wrong) / total:.1%}, "
          f"верно {right}, ошибок {wrong}, без связи {missing}, {elapsed:.1f} с")


if __name__ == "__main__":
    for name in sys.argv[1:]:
        evaluate(name)
