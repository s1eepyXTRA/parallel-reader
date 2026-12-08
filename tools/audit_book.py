"""Check a whole book with the real model: translate everything, audit every page, try the features.

    uv run --python 3.12 python tools/audit_book.py path/to/book.pdf [--links] [--port 8799]

Works in its own temporary folder and on its own port, so the library and a running app are left alone.
It takes about as long as translating the book. --links also makes word links for one paragraph per page.
--term "prior=априорное распределение" edits a term as a reader would and measures what changed.
--show 8,35 prints those pages. --walk FOLDER opens every page in Edge (needs: uv run --group ui)
and saves pictures of the pages listed in --show there.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics as st
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)


class Api:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}/api"

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=300) as response:
            raw = response.read()
        return json.loads(raw) if raw[:1] in b"[{" else raw.decode("utf-8", "replace")

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, {} if body is None else body)

    def upload(self, pdf: Path) -> dict:
        boundary = "auditboundary"
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{pdf.name}"\r\n'
                "Content-Type: application/pdf\r\n\r\n").encode() + pdf.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(self.base + "/books", data=body, method="POST",
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(request, timeout=300) as response:
            return json.load(response)


def keep_tab_open(api: Api) -> None:
    """The app works only while a tab is open, and an open tab asks for status all the time."""
    def run():
        while True:
            try:
                api.get("/status")
            except OSError:
                pass
            time.sleep(1.5)
    threading.Thread(target=run, daemon=True).start()


def translate_book(api: Api, book: str) -> float:
    print("\n=== Перевод всей книги")
    api.post(f"/books/{book}/focus", {"page": 0})
    api.post(f"/books/{book}/translate-all", {"on": True})
    started = last_print = time.time()
    last_done, last_change = -1, time.time()
    errors: Counter = Counter()
    while True:
        status = api.get(f"/status?book={book}")
        if status["error"]:
            errors[status["error"][:90]] += 1
        done, total = status["translated"]["done"], status["translated"]["total"]
        if done != last_done:
            last_done, last_change = done, time.time()
        if time.time() - last_print > 120:
            last_print = time.time()
            print(f"  {(time.time() - started) / 60:5.1f} мин: {done}/{total}, {status['activity']}")
        idle = not status["activity"] and status["analysis"]["complete"]
        if idle and done >= total:
            break
        if (idle and time.time() - last_change > 120) or time.time() - last_change > 1800:
            print(f"  ОСТАНОВКА: нет прогресса, переведено {done} из {total}")
            break
        time.sleep(2)
    api.post(f"/books/{book}/translate-all", {"on": False})
    print(f"переведено {done} из {total} за {(time.time() - started) / 60:.1f} мин; ошибки: {dict(errors)}")
    return time.time() - started


def audit_pages(data_dir: Path, book: str, page_count: int) -> dict:
    from app import translate
    print("\n=== Проверка каждой страницы")
    folder = data_dir / book
    model_dir = next((folder / "translations").iterdir())
    ctx = json.loads((folder / "context.json").read_text("utf-8"))
    kinds: Counter = Counter()
    stats: Counter = Counter()
    ratios: list[float] = []
    problems: dict[str, list] = {name: [] for name in (
        "нет перевода", "метка осталась", "служебная фраза", "LaTeX", "разметка", "нет кириллицы", "слишком длинно",
        "слишком коротко", "оборвано", "повтор фразы", "код потерян", "заметка глоссария в тексте", "имя потеряно",
        "комментарий изменил код", "комментарий не переведён", "рисунок вне страницы")}
    latin: Counter = Counter()
    terms_text = " ".join(e["en"] for e in ctx["glossary"].values()).lower()
    from app import pdf
    vocabulary = pdf.book_vocabulary(book)
    for n in range(page_count):
        layout = json.loads((folder / "layout" / f"{n:05d}.json").read_text("utf-8"))
        path = model_dir / f"{n:05d}.json"
        saved = json.loads(path.read_text("utf-8"))["paragraphs"] if path.exists() else {}
        for para in layout["paragraphs"]:
            kinds[para["kind"]] += 1
            entry = saved.get(str(para["id"]))
            where = (n + 1, para["id"])
            if para["kind"] == "figure":
                x0, y0, x1, y1 = para["box"]
                if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
                    problems["рисунок вне страницы"].append(where)
            elif para["kind"] == "code" and translate.find_comments(para["text"]):
                stats["блоки с комментариями"] += 1
                strip = lambda c: [line[:line.index("#")] if "#" in line else line for line in c.split("\n")]
                if not entry or "code_text" not in entry or translate.find_comments(entry["code_text"]):
                    problems["комментарий не переведён"].append(where)
                elif strip(para["text"]) != strip(entry["code_text"]):
                    problems["комментарий изменил код"].append(where)
            elif para["kind"] == "text":
                stats["абзацы"] += 1
                source = pdf.translation_source(book, n, para)[0]  # with what a sentence carries over
                _audit_paragraph(para, source, entry, where, problems, stats, ratios, latin, ctx, terms_text, vocabulary)
    print("типы:", dict(kinds))
    print("счётчики:", dict(stats))
    if ratios:
        ordered = sorted(ratios)
        print(f"длина к оригиналу: медиана {st.median(ratios):.2f}, 5–95% {ordered[len(ordered) // 20]:.2f}–{ordered[len(ordered) * 19 // 20]:.2f}")
    for name, found in problems.items():
        print(f"{name}: {len(found)}")
        for item in found[:8]:
            print("    ", item)
    print("латиница с большой буквы:", sum(latin.values()), latin.most_common(40))
    return problems


def _audit_paragraph(para, src, entry, where, problems, stats, ratios, latin, ctx, terms_text, vocabulary) -> None:
    from app import translate
    if not entry or not entry.get("text"):
        problems["нет перевода"].append(where)
        return
    if entry.get("joined"):
        stats["только окончание предложения"] += 1
        return
    if entry.get("continued"):
        stats["начало в другом абзаце"] += 1
    ru = entry["text"]
    low = ru.lower()
    if "⟦" in ru or "⟧" in ru:
        problems["метка осталась"].append((where, ru[:80]))
    if re.search(r"предыдущ\w+ попытк|допущена ошибка|earlier attempt|содержала ошибку", low):
        problems["служебная фраза"].append((where, ru[-90:]))
    if re.search(r"\$\\|\\[a-zA-Z]+\{|\\(alpha|beta|theta|mu|sigma)\b", ru):
        problems["LaTeX"].append((where, ru[:90]))
    if re.search(r"(?<![\w)])\*\*(?=\S)[^*\n=(),]+?(?<=\S)\*\*(?![\w(])", ru) or re.search(r"^#{1,6} ", ru, re.M):
        problems["разметка"].append((where, ru[:80]))
    if len(re.findall(r"[A-Za-z]{3,}", src)) >= 5 and not re.search(r"[А-Яа-я]{3}", ru):
        problems["нет кириллицы"].append((where, src[:60]))
    if len(src) >= 30:
        ratio = len(ru) / len(src)
        ratios.append(ratio)
        if ratio > 2.0:
            problems["слишком длинно"].append((where, src[:60], ru[:90]))
        if ratio < 0.45 and not entry.get("continued"):
            problems["слишком коротко"].append((where, src[:80], ru[:80]))
    if len(src) > 60 and src.rstrip()[-1:] in ".!?" and not re.search(r"[.!?…:;»\"”)\]]\s*$", ru):
        problems["оборвано"].append((where, ru[-60:]))
    if re.search(r"(.{25,}?)\1\1", ru):
        problems["повтор фразы"].append((where, ru[:80]))
    for word in para.get("code_words", []):
        clean = word.strip(translate._TRIM_CODE)
        if len(clean) >= 3 and re.search(r"[A-Za-z]", clean) and clean not in ru and not entry.get("continued"):
            problems["код потерян"].append((where, clean))
            break
    for term in ctx["glossary"].values():
        note = (term.get("note") or "").lower()
        # In brackets, as an insertion looks; the same words without them are usually just the translation.
        if len(note) >= 10 and re.search(r"\(\s*" + re.escape(note[:14]), low) and note[:14] not in src.lower():
            problems["заметка глоссария в тексте"].append((where, term["en"], note[:40]))
            break
    lost = translate.lost_names(src, ru, ctx["glossary"], vocabulary)
    if lost:
        problems["имя потеряно"].append((where, list(lost)))
    if re.search(r"[А-Яа-я]{3}", ru):
        code = {w.strip(translate._TRIM_CODE) for w in para.get("code_words", [])}
        for word in re.findall(r"(?<![\w.])[A-Z][a-z]{3,}(?![\w.(])", ru):
            if word not in code and word.lower() not in terms_text and word in src:
                latin[word] += 1


def check_links(api: Api, book: str, page_count: int) -> None:
    print("\n=== Подсветка: самый длинный абзац каждой страницы")
    waits, coverage, bad, failed = [], [], 0, 0
    for n in range(page_count):
        data = api.get(f"/books/{book}/pages/{n}")
        prose = [p for p in data["paragraphs"] if p["kind"] == "text" and p.get("tokens") and not p.get("joined")]
        if not prose:
            continue
        target = max(prose, key=lambda p: len(p["words"]))
        if target.get("links") is not None:
            continue
        api.post(f"/books/{book}/focus", {"page": n})
        started = time.time()
        if not api.post(f"/books/{book}/pages/{n}/paragraphs/{target['id']}/align").get("pending"):
            continue
        while time.time() - started < 120:
            now = next(p for p in api.get(f"/books/{book}/pages/{n}")["paragraphs"] if p["id"] == target["id"])
            if now.get("links") is not None:
                break
            time.sleep(0.15)
        else:
            failed += 1
            continue
        waits.append(time.time() - started)
        words = set(target["words"])
        tokens = {t["i"] for t in now["tokens"] if "i" in t}
        bad += sum(1 for src, tgt in now["links"] if not set(src) <= words or not set(tgt) <= tokens)
        coverage.append(len({s for src, _ in now["links"] for s in src}) / max(len(words), 1))
    if waits:
        ordered = sorted(waits)
        print(f"абзацев {len(waits)}: медиана {st.median(waits):.1f} с, 95% до {ordered[int(len(ordered) * .95)]:.1f} с, максимум {ordered[-1]:.1f} с; не дождались {failed}")
        print(f"покрытие: медиана {st.median(coverage):.0%}, ниже 50%: {sum(c < .5 for c in coverage)}; неверных связей: {bad}")


def _all_translations(data_dir: Path, book: str) -> dict:
    model_dir = next((data_dir / book / "translations").iterdir())
    result = {}
    for path in model_dir.glob("?????.json"):
        for pid, entry in json.loads(path.read_text("utf-8"))["paragraphs"].items():
            if entry.get("text"):
                result[(int(path.stem), pid)] = entry["text"]
    return result


def check_term_edit(api: Api, data_dir: Path, book: str, page_count: int, en: str, ru: str) -> None:
    from app import translate
    print(f"\n=== Правка термина: {en} = {ru}")
    before = _all_translations(data_dir, book)
    # A page without the term, so that every paragraph with it can be updated at once.
    source = {}
    for n in range(page_count):
        layout = json.loads((data_dir / book / "layout" / f"{n:05d}.json").read_text("utf-8"))
        for para in layout["paragraphs"]:
            if para["kind"] == "text":
                source[(n, str(para["id"]))] = para["text"]
    pattern = re.compile(r"(?<!\w)" + re.escape(en) + r"(?:s|es)?(?!\w)", re.I)
    uses = {key for key, text in source.items() if pattern.search(text)}
    resting = next(n for n in range(page_count) if not any(k[0] == n for k in uses))
    api.post(f"/books/{book}/focus", {"page": resting})
    started = time.time()
    pages = api.call("PUT", f"/books/{book}/glossary", {"en": en, "ru": ru})["pages"]
    print(f"абзацев с термином {len(uses)}, страниц по ответу приложения: {pages}")
    quiet_since = None
    while time.time() - started < 3600:
        busy = api.get(f"/status?book={book}")["activity"]
        quiet_since = None if busy else (quiet_since or time.time())
        if quiet_since and time.time() - quiet_since > 8:
            break
        time.sleep(1)
    after = _all_translations(data_dir, book)
    changed = {key for key in before if after.get(key) != before[key]}
    outside = {key for key in changed if key not in uses}
    with_wording = sum(1 for key in uses if key in after and translate.wording_present(after[key], ru))
    print(f"заняло {(time.time() - started) / 60:.1f} мин; изменилось абзацев: {len(changed)} из {len(before)}")
    print(f"изменилось без этого термина: {len(outside)}", [(k[0] + 1, k[1]) for k in list(outside)[:8]])
    print(f"абзацев с термином, где есть новый вариант: {with_wording} из {len(uses)}")
    ratio = []
    for key in changed:
        a, b = before[key].split(), after.get(key, "").split()
        ratio.append(translate._changed_words(before[key], after.get(key, "")) / max(len(a), 1))
    if ratio:
        print(f"доля изменённых слов в таких абзацах: медиана {st.median(ratio):.0%}, максимум {max(ratio):.0%}")
    for key in list(changed)[:6]:
        print(f"  стр.{key[0] + 1} БЫЛО : {before[key][:150]}\n        СТАЛО: {after[key][:150]}")
    print("ни разу не встретился новый вариант:", [(k[0] + 1, after.get(k, "")[:90]) for k in uses if k in after and not translate.wording_present(after[k], ru)][:6])


def show_pages(api: Api, book: str, pages: list[int]) -> None:
    for n in pages:
        data = api.get(f"/books/{book}/pages/{n - 1}")
        print(f"\n--- стр. {n} (reference={data['reference']})")
        for para in data["paragraphs"]:
            kind = para["kind"]
            words = " ".join(data["words"][i]["t"] for i in para["words"])[:110]
            ru = "".join(t["t"] for t in para.get("tokens", []))[:190] or (para.get("text") or "")[:110]
            print(f"  [{kind}] {words}\n     -> {ru}")


def walk_in_browser(port: int, book: str, page_count: int, folder: Path, shots: list[int]) -> None:
    from playwright.sync_api import sync_playwright
    print("\n=== Обход всех страниц в Edge")
    folder.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as play:
        browser = play.chromium.launch(channel="msedge", headless=True)
        tab = browser.new_page(viewport={"width": 1400, "height": 900})
        errors: list[str] = []
        tab.on("pageerror", lambda e: errors.append(str(e)))
        tab.goto(f"http://127.0.0.1:{port}/#{book}/1")
        tab.wait_for_function(f"state.book?.id === '{book}' && state.views.size > 0", timeout=60000)
        problems, crops = [], 0
        started = time.time()
        for n in range(page_count):
            tab.evaluate(f"goTo({n})")
            tab.wait_for_function(f"state.views.get({n})?.data", timeout=60000)
            result = tab.evaluate(f"""async () => {{
                const v = state.views.get({n});
                const images = [...v.translation.querySelectorAll('.crop img'), v.leftCell.querySelector('img')];
                await Promise.all(images.map(i => i.decode().catch(() => null)));
                return {{
                    expected: v.data.paragraphs.length,
                    shown: v.translation.querySelectorAll('[data-para]').length,
                    pending: v.translation.querySelectorAll('.pending,.failed').length,
                    marker: v.translation.textContent.includes('⟦'),
                    badCrops: [...v.translation.querySelectorAll('.crop')].filter(c => {{
                        const r = c.getBoundingClientRect(), i = c.querySelector('img');
                        return r.width < 10 || r.height < 4 || !i.naturalWidth; }}).length,
                    crops: v.translation.querySelectorAll('.crop').length,
                    overflow: v.translation.scrollWidth > v.translation.clientWidth + 2,
                    mounted: state.views.size,
                    page: state.page,
                }};
            }}""")
            crops += result["crops"]
            if result["expected"] and result["shown"] != result["expected"]:
                problems.append((n + 1, "абзацы", result["shown"], result["expected"]))
            for key in ("pending", "marker", "badCrops", "overflow"):
                if result[key]:
                    problems.append((n + 1, key, result[key]))
            if result["page"] != n:
                problems.append((n + 1, "текущая страница", result["page"] + 1))
            if n + 1 in shots:
                tab.wait_for_timeout(300)
                tab.screenshot(path=str(folder / f"page-{n + 1}.png"))
        print(f"страниц {page_count} за {time.time() - started:.0f} с, вырезок {crops}; проблем {len(problems)}: {problems[:25]}")
        print("ошибки скриптов:", errors[:5])
        browser.close()


def check_features(api: Api, book: str, page_count: int) -> None:
    print("\n=== Функции")
    toc = api.get(f"/books/{book}/toc")
    print("оглавление:", len(toc), "пунктов; вне книги:", sum(not 0 <= i["page"] < page_count for i in toc))
    first = api.post(f"/books/{book}/notes", {"page": 0, "kind": "bookmark"})
    last = api.post(f"/books/{book}/notes", {"page": page_count - 1, "kind": "note", "text": "конец", "quote": "цитата"})
    print("заметки:", [(n["page"] + 1, n["kind"]) for n in api.get(f"/books/{book}/notes")])
    api.call("DELETE", f"/books/{book}/notes/{first['id']}")
    api.call("DELETE", f"/books/{book}/notes/{last['id']}")
    for page, question in ((page_count // 3, "О чём эта часть книги?"), (page_count // 2, "Какие термины здесь главные?")):
        started = time.time()
        answer_id = api.post(f"/books/{book}/ask", {"page": page, "question": question})["id"]
        while time.time() - started < 180:
            answer = api.get(f"/books/{book}/ask/{answer_id}")
            if answer["status"] in ("done", "failed"):
                break
            time.sleep(0.5)
        print(f"вопрос стр.{page + 1} ({time.time() - started:.0f} с, {answer['status']}): {answer['answer'][:200]!r}")
    made = api.post("/backups")
    print(f"копия: {made['size'] / 1048576:.1f} МБ")
    log = api.get("/log").splitlines()
    print("журнал: ошибок", sum(" ERROR " in l or "Traceback" in l for l in log), "предупреждений", sum(" WARNING " in l for l in log))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--links", action="store_true")
    parser.add_argument("--term", action="append", default=[])
    parser.add_argument("--show", default="")
    parser.add_argument("--walk", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="parallel-audit-") as folder:
        data_dir = Path(folder) / "data"
        os.environ["PARALLEL_DATA"] = str(data_dir)
        env = {**os.environ, "PARALLEL_PORT": str(args.port), "PARALLEL_DATA": str(data_dir),
               "PARALLEL_BACKUPS": str(Path(folder) / "backups"), "PARALLEL_NO_BROWSER": "1"}
        server = subprocess.Popen([sys.executable, "-m", "app"], cwd=ROOT, env=env)
        try:
            api = Api(args.port)
            for _ in range(100):
                try:
                    api.get("/books")
                    break
                except OSError:
                    time.sleep(0.3)
            meta = api.upload(args.pdf)
            print("книга:", meta["title"], "страниц:", meta["page_count"])
            keep_tab_open(api)
            translate_book(api, meta["id"])
            audit_pages(data_dir, meta["id"], meta["page_count"])
            shown = [int(n) for n in args.show.split(",") if n]
            show_pages(api, meta["id"], shown)
            if args.links:
                check_links(api, meta["id"], meta["page_count"])
            check_features(api, meta["id"], meta["page_count"])
            if args.walk:
                walk_in_browser(args.port, meta["id"], meta["page_count"], args.walk, shown)
            for pair in args.term:
                en, ru = pair.split("=", 1)
                check_term_edit(api, data_dir, meta["id"], meta["page_count"], en, ru)
        finally:
            server.terminate()
            server.wait(timeout=20)


if __name__ == "__main__":
    main()
