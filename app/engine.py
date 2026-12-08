"""Single background worker: one model call at a time, always the most useful one.

Priority on each step: book profile > current page > next pages > background analysis >
refreshing pages translated before the analysis finished.
Background work is aborted mid-stream when the reader moves to a page that needs translating,
so turning a page never waits for a long analysis call.

A refreshed page is built in its own file and replaces the old translation only when complete,
and never while that page is the one being read, so text does not change in front of the reader.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid

from . import chat, context, llm, pdf, store, translate

log = logging.getLogger("parallel.engine")

PREFETCH_PAGES = 2
MAX_FAILURES = 2
# Open tabs ask for status every 1.5 s, but browsers slow background tabs down to about once
# a minute, so anything shorter would pause a book that is merely in another tab.
VIEWER_TIMEOUT = 90.0
# Sweeping the mouse across a page should not line up work for every paragraph it crossed.
MAX_ALIGN_REQUESTS = 2
MAX_KEPT_ANSWERS = 30
TRANSLATED_CACHE_SECONDS = 15.0
MAX_EXCERPTS = 3
# A question sees the page being read with the pages around it: more of those already read, as
# questions are mostly about them. Seven pages fit the model's memory with the chat history.
ASK_PAGES_BEFORE = 4
ASK_PAGES_AFTER = 2
ASK_PAGE_CHARS = 5000        # the page being read
ASK_NEIGHBOUR_CHARS = 2000   # each page around it
# A book opened without translation has no glossary or summaries to search: the question sees
# the nearest five pages before and after the one being read.
ORIGINAL_ASK_PAGES = 5
# Once a book is studied, every page is translated and linked in order, unless the reader turns it off.
TRANSLATE_AHEAD_DEFAULT = True
JOINED_NOTE = "↑ Это окончание предложения, его перевод выше."


_COMMON_WORDS = {
    "that", "this", "with", "from", "have", "will", "what", "when", "which", "there", "their", "than", "then",
    "they", "them", "these", "those", "were", "been", "being", "would", "could", "should", "about", "into",
    "also", "such", "some", "more", "most", "very", "only", "other", "here", "just", "like", "because",
}


_COMMON_STEMS = {"котор", "можно", "нужно", "этого", "этому", "такое", "какой", "какие", "почем", "зачем", "книги", "главе", "глава", "стран"}


def translate_ahead(meta: dict) -> bool:
    return bool(meta.get("translate_all", TRANSLATE_AHEAD_DEFAULT))


class Preempted(Exception):
    pass


class Engine:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._book: str | None = None
        self._page = 0
        self._focus_gen = 0
        self._failures: dict[tuple, int] = {}
        self._profile_failed: set[tuple[str, str]] = set()
        self._analysis_paused_until = 0.0
        self._stale: dict[tuple[str, str], set[int]] = {}
        self._align_requests: list[tuple[str, str, int, int]] = []
        self._ask_queue: list[str] = []
        self._translated_cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self.answers: dict[str, dict] = {}
        self._all_cursor: dict[tuple[str, str], int] = {}
        self._last_seen = float("-inf")
        self.partial: dict[tuple[str, str, int, int], str] = {}
        self.activity = ""
        self.error = ""
        self._thread = threading.Thread(target=self._run, daemon=True, name="engine")

    def start(self) -> None:
        self._thread.start()

    @property
    def model(self) -> str | None:
        return store.get_settings().get("model")

    def focus(self, book_id: str, page: int) -> None:
        with self._cond:
            if self._book != book_id or self._page != page:
                self._book, self._page = book_id, page
                self._focus_gen += 1
            self._cond.notify_all()

    def forget(self, book_id: str) -> None:
        """The book is being deleted: stop working on it and drop what is kept about it in memory."""
        with self._cond:
            if self._book == book_id:
                self._book = None
                self._focus_gen += 1  # a step under way stops at its next piece of text
            self._align_requests = [r for r in self._align_requests if r[0] != book_id]
            self._ask_queue = [a for a in self._ask_queue if self.answers.get(a, {}).get("book") != book_id]
            for name in ("_translated_cache", "_stale", "_all_cursor"):
                setattr(self, name, {k: v for k, v in getattr(self, name).items() if k[0] != book_id})
            self._failures = {k: v for k, v in self._failures.items() if k[0] != book_id}
            self._profile_failed = {k for k in self._profile_failed if k[0] != book_id}
            self.partial = {k: v for k, v in self.partial.items() if k[0] != book_id}
            self.answers = {k: v for k, v in self.answers.items() if v.get("book") != book_id}
            self._cond.notify_all()

    def touch(self) -> None:
        """A browser tab is open. Without one the worker pauses, so the GPU is left alone
        when nobody is reading; work continues from the same place when a tab returns."""
        was_paused = not self._has_viewer()
        self._last_seen = time.monotonic()
        if was_paused:
            with self._cond:
                self._cond.notify_all()

    def _has_viewer(self) -> bool:
        return time.monotonic() - self._last_seen < VIEWER_TIMEOUT

    def wake(self) -> None:
        with self._cond:
            self._failures.clear()
            self._cond.notify_all()

    # --- translations on disk -------------------------------------------------

    def load_translation(self, book_id: str, model: str, page: int) -> dict:
        return store.read_json(store.translation_path(book_id, model, page)) or {"paragraphs": {}}

    def reset_page(self, book_id: str, model: str, page: int) -> None:
        store.write_json(store.translation_path(book_id, model, page), {"paragraphs": {}})
        store.refresh_path(book_id, model, page).unlink(missing_ok=True)
        with self._cond:
            self._stale.get((book_id, model), set()).discard(page)
            self._all_cursor.pop((book_id, model), None)
            for key in [k for k in self._failures if k[:3] == (book_id, model, page)]:
                del self._failures[key]
            self._cond.notify_all()

    def term_changed(self, book_id: str, entry: dict) -> int:
        """The reader changed a term: paragraphs using it are due for attention, by the same refresh
        as after the analysis. Returns how many pages have such paragraphs."""
        key = entry["en"].lower()
        affected = 0
        root = store.book_dir(book_id) / "translations"
        for path in root.glob("*/?????.json"):
            data = store.read_json(path) or {"paragraphs": {}}
            layout = pdf.get_layout(book_id, int(path.stem))
            texts = {str(p["id"]): p["text"] for p in pdf.translatable(layout)}
            hit = False
            for pid, saved in data["paragraphs"].items():
                if pid in texts and context.relevant_glossary({key: entry}, texts[pid]):
                    if "terms" not in saved:  # translated before fingerprints existed
                        saved["analysis_complete"] = False
                    hit = True
            if hit:
                store.write_json(path, data)
                path.with_suffix(".refresh.json").unlink(missing_ok=True)  # built with the old term
                affected += 1
        with self._cond:
            self._stale = {k: v for k, v in self._stale.items() if k[0] != book_id}
            self._cond.notify_all()
        return affected

    def _save_paragraph(self, book_id: str, model: str, page: int, pid: int, entry: dict) -> None:
        data = self.load_translation(book_id, model, page)
        data["paragraphs"][str(pid)] = entry
        store.write_json(store.translation_path(book_id, model, page), data)

    def carry_over(self, old: str, new: str) -> None:
        """Pages already read keep their text when the model changes, so what the reader has seen
        does not change or vanish. Pages ahead are left to the new model: it was chosen for them.
        What the new model has is left alone."""
        for meta in store.list_books():
            book = meta["id"]
            for path in store.translation_path(book, old, 0).parent.glob("?????.json"):
                page = int(path.stem)
                if page > meta.get("last_page", 0):
                    continue
                theirs = (store.read_json(path) or {}).get("paragraphs", {})
                mine = self.load_translation(book, new, page)
                missing = {pid: entry for pid, entry in theirs.items() if pid not in mine["paragraphs"]}
                if missing:
                    mine["paragraphs"].update(missing)
                    store.write_json(store.translation_path(book, new, page), mine)
            self._translated_cache.pop((book, new), None)
            with self._cond:
                self._stale.pop((book, new), None)
                self._all_cursor.pop((book, new), None)

    # --- scheduling -----------------------------------------------------------

    def _run(self) -> None:
        while True:
            try:
                step = self._next_step()
            except Exception:
                log.exception("scheduling failed")
                step = None
            if step is None:
                self.activity = ""
                with self._cond:
                    self._cond.wait(timeout=2)
                continue
            self.error = ""
            try:
                step()
            except Preempted:
                pass
            except llm.OllamaUnavailable as exc:
                self.error = "Ollama недоступна. Запустите Ollama, перевод продолжится сам."
                log.warning("ollama unavailable: %s", exc)
                time.sleep(3)
            except Exception as exc:  # keep the worker alive whatever a step does
                self.error = str(exc)
                log.exception("step failed")
                time.sleep(1)

    def _next_step(self):
        with self._cond:
            book, page = self._book, self._page
        model = self.model
        if not book or not model or not self._has_viewer():
            return None
        meta = store.get_meta(book)
        if meta is None:
            return None

        if self._ask_queue:  # first: the reader is waiting for these
            return self._do_ask
        if meta.get("mode", "translate") == "original":
            return None  # nothing is translated, studied or linked in this book
        step = self._align_step(book, model, page)
        if step:
            return step

        ctx = context.load(book)
        if ctx["profile"] is None and (book, model) not in self._profile_failed:
            return lambda: self._do_profile(book, model)

        for target in range(page, min(page + PREFETCH_PAGES + 1, meta["page_count"])):
            step = self._page_step(book, model, target)
            if step:
                return step

        if not context.analysis_done(ctx, meta["page_count"]):
            if time.time() >= self._analysis_paused_until:
                return lambda: self._do_analysis(book, model)
            return None
        return self._refresh_step(book, model, page) or self._whole_book_step(book, model, meta, page)

    def _whole_book_step(self, book: str, model: str, meta: dict, reading: int):
        """Least urgent of all, once the book is studied: word links for the page being read, then
        every page from the first, its translation and then its links, so that nothing waits for
        the reader. Unless the reader turned it off."""
        if not translate_ahead(meta):
            return None
        step = self._links_step(book, model, reading)
        if step:
            return step
        cursor = self._all_cursor.get((book, model), 0)
        while cursor < meta["page_count"]:
            step = self._page_step(book, model, cursor) or self._links_step(book, model, cursor)
            if step:
                self._all_cursor[(book, model)] = cursor
                return step
            cursor += 1
        self._all_cursor[(book, model)] = cursor
        return None

    def _links_step(self, book: str, model: str, page: int):
        layout = pdf.get_layout(book, page)
        done = self.load_translation(book, model, page)["paragraphs"]
        for para in pdf.translatable(layout):
            entry = done.get(str(para["id"]))
            if self._usable(entry) and "links" not in entry and self._may_try(book, model, page, para["id"], "a"):
                return lambda p=para: self._do_align(book, model, page, layout, p)
        return None

    def translated_pages(self, book: str, model: str, meta: dict) -> dict:
        """Pages with prose and pages with all of it translated. Reads only cached layouts:
        a status request must not trigger OCR. Reading every page takes a while and a tab asks
        all the time, so the answer is reused for some seconds."""
        cached = self._translated_cache.get((book, model))
        if cached and time.monotonic() - cached[0] < TRANSLATED_CACHE_SECONDS:
            return cached[1]
        total = done = 0
        for path in (store.book_dir(book) / "layout").glob("?????.json"):
            layout = store.read_json(path) or {}
            ids = [str(p["id"]) for p in layout.get("paragraphs", []) if p.get("kind", "text") == "text"]
            if ids:
                total += 1
                saved = self.load_translation(book, model, int(path.stem))["paragraphs"]
                done += all(self._usable(saved.get(i)) for i in ids)
        result = {"done": done, "total": total or meta["page_count"]}
        self._translated_cache[(book, model)] = (time.monotonic(), result)
        return result

    def set_translate_all(self, book: str, on: bool) -> None:
        store.update_meta(book, lambda m: m.update(translate_all=on))
        with self._cond:
            self._all_cursor = {k: v for k, v in self._all_cursor.items() if k[0] != book}
            self._cond.notify_all()

    # --- questions from the reader ------------------------------------------------

    def ask(self, book: str, page: int, question: str, selection: str) -> str:
        answer_id = uuid.uuid4().hex
        self.answers[answer_id] = {"id": answer_id, "status": "waiting", "answer": "", "book": book, "page": page,
                                   "question": question, "selection": selection}
        for old in list(self.answers)[:-MAX_KEPT_ANSWERS]:
            self.answers.pop(old, None)
        with self._cond:
            self._ask_queue.append(answer_id)
            self._cond.notify_all()
        return answer_id

    def _do_ask(self) -> None:
        with self._cond:
            answer_id = self._ask_queue[0]
        item = self.answers.get(answer_id)
        try:
            if item:
                self.activity = "Отвечаю на вопрос"
                item["status"] = "writing"
                self._answer(item)
                item["status"] = "done"
                chat.add(item["book"], {k: item[k] for k in ("id", "question", "selection", "page", "answer")})
        except llm.OllamaUnavailable:
            raise  # stays queued: answered once Ollama is back
        except llm.OllamaError as exc:
            log.warning("question failed: %s", exc)
            item["status"], item["error"] = "failed", str(exc)
        with self._cond:
            if answer_id in self._ask_queue:
                self._ask_queue.remove(answer_id)

    def _answer(self, item: dict) -> None:
        book, page = item["book"], item["page"]
        meta = store.get_meta(book)
        original_only = meta.get("mode", "translate") == "original"
        before = ORIGINAL_ASK_PAGES if original_only else ASK_PAGES_BEFORE
        after = ORIGINAL_ASK_PAGES if original_only else ASK_PAGES_AFTER
        window = range(max(page - before, 0), min(page + after + 1, meta["page_count"]))
        parts = []
        for number in window:
            layout = pdf.get_layout(book, number)
            text = "\n".join(p["text"] for p in layout["paragraphs"] if p.get("kind") != "figure").strip()
            if text:
                limit = ASK_PAGE_CHARS if number == page else ASK_NEIGHBOUR_CHARS
                mark = f"(стр. {number + 1}{', которую читают' if number == page else ''})"
                parts.append(f"{mark}\n{text[:limit]}")
        page_text = "\n\n".join(parts)
        ctx = context.load(book)
        # Without a studied book there is no glossary or summary to search it by; the pages
        # around the reader are all the answer should be built from.
        excerpts = [] if original_only else self._find_excerpts(
            book, page, f'{item["selection"]} {item["question"]}', ctx, skip=set(window))

        def on_text(text: str) -> None:
            item["answer"] = text

        earlier = [t for t in chat.turns(book) if t["id"] != item["id"]]
        item["answer"] = translate.answer_question(
            item["question"], item["selection"], page_text, excerpts, ctx, store.get_meta(book), page, self.model, on_text,
            history=earlier)

    def _find_excerpts(self, book: str, page: int, query: str, ctx: dict, skip: set[int] = frozenset()) -> list[tuple[int, str]]:
        """Paragraphs elsewhere in the book that share the most words with the question. A Russian
        question is matched through the glossary, by the English of any term it mentions."""
        lowered = query.lower()
        for entry in ctx.get("glossary", {}).values():
            if entry["ru"].lower()[:-2] and entry["ru"].lower()[:-2] in lowered:
                lowered += " " + entry["en"].lower()
        terms = {w for w in re.findall(r"[a-z]{4,}", lowered)} - _COMMON_WORDS
        stems = {w[:5] for w in re.findall(r"[а-яё]{5,}", lowered)} - _COMMON_STEMS
        if not terms and not stems:
            return []
        model = self.model
        scored = []
        for path in (store.book_dir(book) / "layout").glob("?????.json"):
            number = int(path.stem)
            if number == page or number in skip:  # already given whole
                continue
            saved = self.load_translation(book, model, number)["paragraphs"] if stems else {}
            for para in pdf.translatable(store.read_json(path) or {"paragraphs": []}):
                if len(para["words"]) < 12:
                    continue
                score = len(terms & set(re.findall(r"[a-z]{4,}", para["text"].lower())))
                russian = (saved.get(str(para["id"])) or {}).get("text", "").lower()
                if russian:
                    score += len(stems & {w[:5] for w in re.findall(r"[а-яё]{5,}", russian)})
                if score >= 2:
                    scored.append((score, number, para["text"]))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [(number, text) for _, number, text in scored[:MAX_EXCERPTS]]

    @staticmethod
    def is_stale(entry: dict | None, para: dict, glossary: dict) -> bool:
        """A paragraph needs attention only if the glossary as it applies to this paragraph changed
        since it was translated. Others are left exactly as they are, word for word."""
        if not entry or not entry.get("text") or entry.get("joined"):
            return False
        if "terms" in entry:
            return entry["terms"] != context.term_map(glossary, para["text"])
        return not entry.get("analysis_complete")  # translated before fingerprints existed

    def _stale_pages(self, book: str, model: str) -> set[int]:
        """Pages with such paragraphs. Scanned once, and again after a term is edited."""
        with self._cond:
            pages = self._stale.get((book, model))
        if pages is not None:
            return pages
        pages = set()
        glossary = context.load(book)["glossary"]
        folder = store.translation_path(book, model, 0).parent
        for path in folder.glob("?????.json"):
            saved = (store.read_json(path) or {}).get("paragraphs", {})
            layout = pdf.get_layout(book, int(path.stem))
            if any(self.is_stale(saved.get(str(p["id"])), p, glossary) for p in pdf.translatable(layout)):
                pages.add(int(path.stem))
        with self._cond:
            return self._stale.setdefault((book, model), pages)

    def _refresh_step(self, book: str, model: str, reading: int):
        candidates = [p for p in self._stale_pages(book, model) if p != reading]
        if not candidates:
            return None
        page = min(candidates, key=lambda p: abs(p - reading))  # nearest is likeliest to be read next
        layout = pdf.get_layout(book, page)
        done = self._load_refresh(book, model, page)["paragraphs"]
        saved = self.load_translation(book, model, page)["paragraphs"]
        glossary = context.load(book)["glossary"]
        for para in pdf.translatable(layout):
            if self.is_stale(saved.get(str(para["id"])), para, glossary) and not self._usable(done.get(str(para["id"]))):
                if self._may_try(book, model, page, para["id"], "rt"):
                    return lambda p=para: self._do_refresh_translate(book, model, page, layout, p)
                return lambda: self._abandon_refresh(book, model, page)
        return lambda: self._commit_refresh(book, model, page)

    def _page_step(self, book: str, model: str, page: int):
        layout = pdf.get_layout(book, page)
        done = self.load_translation(book, model, page)["paragraphs"]
        paragraphs = pdf.translatable(layout)
        for para in paragraphs:
            if not self._usable(done.get(str(para["id"]))) and self._may_try(book, model, page, para["id"], "t"):
                return lambda p=para: self._do_translate(book, model, page, layout, p)
        for para in layout["paragraphs"]:
            if para.get("kind") == "code" and "#" in para["text"] and str(para["id"]) not in done:
                return lambda p=para: self._do_comments(book, model, page, p)
            if (para.get("kind") == "figure" and para.get("labels") and str(para["id"]) not in done
                    and self._may_try(book, model, page, para["id"], "l")):
                return lambda p=para: self._do_labels(book, model, page, p)
        return None

    # --- word links, made only for paragraphs the reader points at ---------------

    def request_align(self, book: str, model: str, page: int, pid: int) -> bool:
        """The reader's mouse is on this paragraph. Returns False if there is nothing to wait for."""
        entry = self.load_translation(book, model, page)["paragraphs"].get(str(pid))
        if not self._usable(entry) or "links" in entry or not self._may_try(book, model, page, pid, "a"):
            return False
        request = (book, model, page, pid)
        with self._cond:
            if request in self._align_requests:
                self._align_requests.remove(request)
            self._align_requests.append(request)  # the newest is what the mouse is on now
            del self._align_requests[:-MAX_ALIGN_REQUESTS]
            self._cond.notify_all()
        return True

    def _align_step(self, book: str, model: str, reading: int):
        with self._cond:
            # A request for a page the reader has left is no longer needed.
            self._align_requests = [r for r in self._align_requests if r[:3] == (book, model, reading)]
            if not self._align_requests:
                return None
            request = self._align_requests[-1]
        pid = request[3]
        layout = pdf.get_layout(book, reading)
        para = next((p for p in layout["paragraphs"] if p["id"] == pid), None)
        if para is None:
            self._forget_request(request)
            return None
        return lambda: self._do_requested_align(request, layout, para)

    def _do_requested_align(self, request: tuple, layout: dict, para: dict) -> None:
        book, model, page, pid = request
        self._do_align(book, model, page, layout, para)
        entry = self.load_translation(book, model, page)["paragraphs"].get(str(pid))
        if not self._usable(entry) or "links" in entry:  # otherwise a failed try is repeated
            self._forget_request(request)

    def _forget_request(self, request: tuple) -> None:
        with self._cond:
            if request in self._align_requests:
                self._align_requests.remove(request)

    @staticmethod
    def _usable(entry: dict | None) -> bool:
        return bool(entry and entry.get("text"))

    def _may_try(self, book, model, page, pid, kind) -> bool:
        return self._failures.get((book, model, page, pid, kind), 0) < MAX_FAILURES

    def _note_failure(self, book, model, page, pid, kind) -> None:
        key = (book, model, page, pid, kind)
        self._failures[key] = self._failures.get(key, 0) + 1

    def failed(self, book, model, page, pid) -> bool:
        return not self._may_try(book, model, page, pid, "t")

    def _preempt_check(self, book: str, model: str, own_page: int | None):
        """Build an on_text callback that aborts when the reader's page needs work first."""
        gen = self._focus_gen

        def check(_text: str) -> None:
            nonlocal gen
            if own_page != self._page and (self._align_requests or self._ask_queue):
                raise Preempted  # work ahead of the reader gives way to what they are waiting for
            if self._focus_gen == gen:
                return
            gen = self._focus_gen
            if self._book != book:
                raise Preempted
            if self._page != own_page and self._page_step(book, model, self._page) is not None:
                raise Preempted

        return check

    # --- steps ----------------------------------------------------------------

    def _do_profile(self, book: str, model: str) -> None:
        self.activity = "Знакомлюсь с книгой"
        try:
            context.build_profile(book, model, on_text=self._preempt_check(book, model, None))
        except llm.OllamaUnavailable:
            raise
        except llm.OllamaError as exc:
            # Reading must still work without a profile; the full analysis follows anyway.
            log.warning("profile failed: %s", exc)
            self._profile_failed.add((book, model))

    def _do_translate(self, book: str, model: str, page: int, layout: dict, para: dict) -> None:
        key = (book, model, page, para["id"])
        self.activity = f"Перевожу страницу {page + 1}"
        ctx = context.load(book)
        meta = store.get_meta(book)
        previous = self._previous_pair(book, model, page, layout, para["id"])
        check = self._preempt_check(book, model, page)
        source, covered = pdf.translation_source(book, page, para)
        if not source:
            self._save_paragraph(book, model, page, para["id"], self._joined_entry())
            return
        extra = {"vocabulary": pdf.book_vocabulary(book)}
        if para.get("code_words"):
            extra["code_words"] = para["code_words"]

        def on_text(text: str) -> None:
            self.partial[key] = text
            check(text)

        try:
            text = translate.translate_paragraph(source, ctx, meta, page, previous, model, on_text, **extra)
            if not text:
                raise llm.OllamaError("пустой ответ модели")
        except (Preempted, llm.OllamaUnavailable):
            raise
        except llm.OllamaError as exc:
            self._note_failure(book, model, page, para["id"], "t")
            self.error = f"Не удалось перевести абзац: {exc}"
            return
        finally:
            self.partial.pop(key, None)
        entry = self._translated_entry(text, source, covered, para, ctx, model, context.analysis_done(ctx, meta["page_count"]))
        self._save_paragraph(book, model, page, para["id"], entry)

    @staticmethod
    def _joined_entry() -> dict:
        """The whole paragraph is the end of a sentence translated before it."""
        return {"text": JOINED_NOTE, "tokens": translate.tokenize(JOINED_NOTE), "links": [],
                "analysis_complete": True, "joined": True}

    def _translated_entry(self, text: str, source: str, covered: list, para: dict, ctx: dict, model: str, done: bool) -> dict:
        text = translate.enforce_terms(text, source, ctx.get("glossary", {}), model)
        entry = {"text": text, "tokens": translate.tokenize(text), "analysis_complete": done,
                 "terms": context.term_map(ctx.get("glossary", {}), para["text"])}
        if len(covered) < len(para["words"]):
            entry["continued"] = True
        return entry

    def _do_comments(self, book: str, model: str, page: int, para: dict) -> None:
        self.activity = f"Перевожу комментарии в коде: стр. {page + 1}"
        try:
            text = translate.translate_comments(para["text"], model)
        except llm.OllamaUnavailable:
            raise
        except llm.OllamaError as exc:
            log.warning("comments failed: %s", exc)
            self._note_failure(book, model, page, para["id"], "c")
            if self._may_try(book, model, page, para["id"], "c"):
                return
            text = para["text"]  # the original comments are better than asking for ever
        self._save_paragraph(book, model, page, para["id"], {"code_text": text})

    def _do_labels(self, book: str, model: str, page: int, para: dict) -> None:
        self.activity = f"Перевожу подписи на рисунке: стр. {page + 1}"
        texts = [label["text"] for label in para["labels"]]
        try:
            russian = translate.translate_labels(texts, context.load(book), store.get_meta(book), page, model)
        except llm.OllamaUnavailable:
            raise
        except llm.OllamaError as exc:
            log.warning("figure labels failed: %s", exc)
            self._note_failure(book, model, page, para["id"], "l")
            if self._may_try(book, model, page, para["id"], "l"):
                return
            russian = texts  # the English labels are better than asking for ever
        self._save_paragraph(book, model, page, para["id"], {"labels": russian})

    def _previous_pair(self, book, model, page, layout, pid, source: dict | None = None) -> tuple[str, str] | None:
        """The prose just before this paragraph, stepping over code and formulas between them.
        source replaces this page's translations (a refresh continues from its own new text)."""
        earlier = [p for p in pdf.translatable(layout) if p["id"] < pid]
        if earlier:
            done = source if source is not None else self.load_translation(book, model, page)["paragraphs"]
            entry = done.get(str(earlier[-1]["id"]))
            return (earlier[-1]["text"], entry["text"]) if self._usable(entry) else None
        if page > 0:
            prose = pdf.translatable(pdf.get_layout(book, page - 1))
            if prose:
                entry = self.load_translation(book, model, page - 1)["paragraphs"].get(str(prose[-1]["id"]))
                if self._usable(entry):
                    return prose[-1]["text"], entry["text"]
        return None

    def _do_align(self, book: str, model: str, page: int, layout: dict, para: dict) -> None:
        self.activity = "Сопоставляю слова для подсветки"
        data = self.load_translation(book, model, page)["paragraphs"]
        entry = data[str(para["id"])]
        # Only what this translation covers: the rest of the sentence may be on another page.
        _, covered = pdf.translation_source(book, page, para)
        words = [layout["words"][i] for i in covered]
        try:
            entry["links"] = translate.align(words, entry["tokens"], model)
        except llm.OllamaUnavailable:
            raise
        except llm.OllamaError as exc:
            log.warning("alignment failed: %s", exc)
            self._note_failure(book, model, page, para["id"], "a")
            if self._may_try(book, model, page, para["id"], "a"):
                return
            entry["links"] = []
        self._save_paragraph(book, model, page, para["id"], entry)

    def _do_analysis(self, book: str, model: str) -> None:
        ctx = context.load(book)
        meta = store.get_meta(book)
        if ctx["next_page"] < meta["page_count"]:
            self.activity = f"Изучаю книгу: стр. {ctx['next_page'] + 1} из {meta['page_count']}"
        elif ctx["synthesis"] is None:
            self.activity = "Составляю сводку книги"
        else:
            self.activity = "Привожу в порядок глоссарий"
        try:
            context.analyze_next(book, model, on_text=self._preempt_check(book, model, None))
        except (Preempted, llm.OllamaUnavailable):
            raise
        except llm.OllamaError as exc:
            log.warning("analysis failed: %s", exc)
            self.error = f"Сбой анализа, повторю через минуту: {exc}"
            self._analysis_paused_until = time.time() + 60

    # --- refreshing pages translated before the analysis finished --------------

    def _load_refresh(self, book: str, model: str, page: int) -> dict:
        return store.read_json(store.refresh_path(book, model, page)) or {"paragraphs": {}}

    def _save_refresh(self, book: str, model: str, page: int, pid: int, entry: dict) -> None:
        data = self._load_refresh(book, model, page)
        data["paragraphs"][str(pid)] = entry
        store.write_json(store.refresh_path(book, model, page), data)

    def _do_refresh_translate(self, book: str, model: str, page: int, layout: dict, para: dict) -> None:
        self.activity = f"Обновляю перевод: стр. {page + 1}"
        ctx = context.load(book)
        meta = store.get_meta(book)
        pid = para["id"]
        old = self.load_translation(book, model, page)["paragraphs"].get(str(pid), {})
        terms = context.term_map(ctx["glossary"], para["text"])
        try:
            updated = translate.update_terms(old.get("text", ""), old.get("terms"), terms, model)
        except llm.OllamaUnavailable:
            raise
        except llm.OllamaError as exc:
            log.warning("term edit failed: %s", exc)
            updated = None
        if updated is not None:
            entry = {**old, "terms": terms, "analysis_complete": True}
            if updated != old.get("text"):  # links pointed at the words as they were
                entry.update(text=updated, tokens=translate.tokenize(updated))
                entry.pop("links", None)
            self._save_refresh(book, model, page, pid, entry)
            return
        # Continuity with the new text, not with the translation being replaced.
        previous = self._previous_pair(book, model, page, layout, pid,
                                       source=self._load_refresh(book, model, page)["paragraphs"])
        source, covered = pdf.translation_source(book, page, para)
        if not source:
            self._save_refresh(book, model, page, pid, self._joined_entry())
            return
        extra = {"vocabulary": pdf.book_vocabulary(book)}
        if para.get("code_words"):
            extra["code_words"] = para["code_words"]
        try:
            text = translate.translate_paragraph(source, ctx, meta, page, previous, model,
                                                 self._preempt_check(book, model, None), **extra)
            if not text:
                raise llm.OllamaError("пустой ответ модели")
        except (Preempted, llm.OllamaUnavailable):
            raise
        except llm.OllamaError as exc:
            log.warning("refresh failed: %s", exc)
            self._note_failure(book, model, page, pid, "rt")
            return
        self._save_refresh(book, model, page, pid, self._translated_entry(text, source, covered, para, ctx, model, True))

    def _commit_refresh(self, book: str, model: str, page: int) -> None:
        with self._cond:
            if self._book == book and self._page == page:
                return  # the reader came back to it: swap after they leave
            # Only what changed is replaced; every other paragraph stays as it was, links included.
            data = self.load_translation(book, model, page)
            data["paragraphs"].update(self._load_refresh(book, model, page)["paragraphs"])
            store.write_json(store.translation_path(book, model, page), data)
            store.refresh_path(book, model, page).unlink(missing_ok=True)
            self._stale[(book, model)].discard(page)
            self._all_cursor.pop((book, model), None)  # its changed paragraphs need links again

    def _abandon_refresh(self, book: str, model: str, page: int) -> None:
        """The old translation is better than none. The page is retried on the next launch."""
        store.refresh_path(book, model, page).unlink(missing_ok=True)
        with self._cond:
            self._stale[(book, model)].discard(page)


engine = Engine()
