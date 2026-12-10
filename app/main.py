"""HTTP API and static UI. Binds to localhost only."""
from __future__ import annotations

import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import chat, context, llm, maintenance, marks, notes, parallel_pdf, pdf, store, tracker
from . import engine as engine_module
from .engine import engine

BEST_MODEL = "gemma4:26b-a4b-it-qat"
PREFERRED_MODELS = (BEST_MODEL, "gemma4:12b", "qwen3:14b")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    store.DATA_DIR.mkdir(parents=True, exist_ok=True)
    maintenance.setup_logging()
    maintenance.start_auto_backup()
    engine.start()
    yield


app = FastAPI(title="Параллель", lifespan=_lifespan)
# Blocks DNS-rebinding: a web page cannot reach this API through its own hostname.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])


@app.middleware("http")
async def _fresh_interface(request, call_next):
    """After an update a browser kept the old style.css with the new page and showed it unstyled.
    The interface files are small and local: the browser asks each time whether they changed."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def _require_book(book_id: str) -> dict:
    try:
        meta = store.get_meta(book_id)
    except ValueError:
        meta = None
    if meta is None:
        raise HTTPException(404, "Книга не найдена")
    return meta


def book_mode(meta: dict) -> str:
    """Books opened before there was a choice were all made for translation."""
    return meta.get("mode", "translate")


def _require_translation(book_id: str) -> dict:
    meta = _require_book(book_id)
    if book_mode(meta) == "original":
        raise HTTPException(400, "Эта книга открыта без перевода")
    return meta


def _ensure_model(available: list[str]) -> str | None:
    """The model to use, among those Ollama has. The best one is taken once, when it first becomes
    available; after that the reader's choice stands."""
    settings = store.get_settings()
    current = settings.get("model")
    choice = current
    if BEST_MODEL in available and not settings.get("model_chosen"):
        choice = BEST_MODEL
        settings["model_chosen"] = True
    elif current not in available:
        choice = next((m for m in PREFERRED_MODELS if m in available), available[0] if available else None)
    if choice and current and choice != current:
        engine.carry_over(current, choice)  # before the switch: the worker writes only to the old one
    if choice:
        settings["model"] = choice
        store.save_settings(settings)
    return choice


class Focus(BaseModel):
    page: int


SHELVES = ("reading", "want", "paused", "readed")


class BookChange(BaseModel):
    shelf: str


class PageRead(BaseModel):
    book: str
    page: int


class SpreadView(BaseModel):
    indent: float = 0
    gap: float = 1
    align: str = "justify"
    family: str = "serif"
    line_height: float = 1.45


class SettingsIn(BaseModel):
    model: str


class TermIn(BaseModel):
    en: str
    ru: str


class TranslateAll(BaseModel):
    on: bool


class NoteIn(BaseModel):
    page: int
    kind: str = "note"
    text: str = ""
    quote: str = ""


class NoteChange(BaseModel):
    text: str


class MarkIn(BaseModel):
    page: int
    tool: str
    color: str
    points: list[tuple[float, float]]
    text: str = ""
    size: float = 14


class Question(BaseModel):
    page: int
    question: str
    selection: str = ""


@app.get("/api/status")
def status(book: str | None = None) -> dict:
    engine.touch()
    ollama_ok = True
    models: list[str] = []
    try:
        models = llm.list_models()
    except llm.OllamaUnavailable:
        ollama_ok = False
    model = _ensure_model(models) if ollama_ok else store.get_settings().get("model")
    result = {
        "ollama": ollama_ok,
        "models": models,
        "model": model,
        "activity": engine.activity,
        "error": engine.error,
    }
    if book:
        meta = _require_book(book)
        result["mode"] = book_mode(meta)
        if book_mode(meta) != "original":
            ctx = context.load(book)
            result["analysis"] = {
                "pages_done": min(ctx["next_page"], meta["page_count"]),
                "page_count": meta["page_count"],
                "complete": context.analysis_done(ctx, meta["page_count"]),
                "has_profile": ctx["profile"] is not None,
            }
            result["translate_all"] = engine_module.translate_ahead(meta)
            if model:
                result["translated"] = engine.translated_pages(book, model, meta)
    return result


@app.post("/api/settings")
def set_settings(body: SettingsIn) -> dict:
    try:
        available = llm.list_models()
    except llm.OllamaUnavailable as exc:
        raise HTTPException(503, "Ollama недоступна") from exc
    if body.model not in available:
        raise HTTPException(400, "Такой модели нет в Ollama")
    settings = store.get_settings()
    if settings.get("model") and settings["model"] != body.model:
        engine.carry_over(settings["model"], body.model)
    settings.update(model=body.model, model_chosen=True)
    store.save_settings(settings)
    engine.wake()
    return {"model": body.model}


@app.get("/api/books")
def books() -> list[dict]:
    return [_public_meta(m) for m in store.list_books()]


def _public_meta(meta: dict) -> dict:
    public = {k: meta[k] for k in ("id", "title", "author", "filename", "page_count", "last_page", "scanned_pages")}
    public["shelf"] = meta.get("shelf", "reading")
    public["mode"] = book_mode(meta)
    return public


@app.post("/api/books")
def upload(file: UploadFile = File(...), mode: str = Form("translate")) -> dict:
    if mode not in ("translate", "original"):
        raise HTTPException(400, "Неизвестный режим книги")
    data = file.file.read()
    if not data.startswith(b"%PDF"):
        raise HTTPException(400, "Это не PDF-файл")
    try:
        meta = pdf.open_book(data, Path(file.filename or "book.pdf").name, mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _public_meta(meta)


@app.get("/api/books/{book_id}")
def book(book_id: str) -> dict:
    return _public_meta(_require_book(book_id))


@app.patch("/api/books/{book_id}")
def change_book(book_id: str, body: BookChange) -> dict:
    _require_book(book_id)
    if body.shelf not in SHELVES:
        raise HTTPException(400, "Нет такой полки")
    return _public_meta(store.update_meta(book_id, lambda m: m.update(shelf=body.shelf)))


@app.delete("/api/books/{book_id}")
def delete_book(book_id: str) -> dict:
    _require_book(book_id)
    engine.forget(book_id)
    with pdf._fitz_lock:  # no page of it is being drawn while its file goes
        store.delete_book(book_id)
    pdf.forget_book(book_id)
    tracker.forget_book(book_id)
    if store.book_dir(book_id).exists():
        raise HTTPException(500, "Не все файлы книги удалось удалить: закройте программы, где она открыта, и повторите")
    return {"ok": True}


@app.get("/api/reading")
def reading() -> dict:
    return tracker.summary()


@app.post("/api/reading")
def page_read(body: PageRead) -> dict:
    meta = _require_book(body.book)
    if not 0 <= body.page < meta["page_count"]:
        raise HTTPException(400, "Нет такой страницы")
    tracker.record(body.book, body.page, meta["title"])
    if meta.get("shelf", "reading") != "reading":  # being read again: back on the shelf it belongs
        store.update_meta(body.book, lambda m: m.update(shelf="reading"))
    return tracker.summary()


@app.post("/api/books/{book_id}/focus")
def focus(book_id: str, body: Focus) -> dict:
    meta = _require_book(book_id)
    page = min(max(body.page, 0), meta["page_count"] - 1)
    store.update_meta(book_id, lambda m: m.update(last_page=page, opened=time.time()))
    engine.focus(book_id, page)
    return {"page": page}


@app.get("/api/books/{book_id}/context")
def book_context(book_id: str) -> dict:
    _require_book(book_id)
    ctx = context.load(book_id)
    # Most used first: checking the top of this list covers most of the book.
    glossary = sorted(ctx["glossary"].values(), key=lambda e: (-e.get("count", 0), e["en"].lower()))
    return {"profile": ctx["profile"], "synthesis": ctx["synthesis"], "glossary": glossary,
            "chunks": ctx["chunks"], "cleaned": bool(ctx.get("cleaned"))}


@app.put("/api/books/{book_id}/glossary")
def put_term(book_id: str, term: TermIn) -> dict:
    _require_book(book_id)
    en, ru = term.en.strip(), term.ru.strip()
    if len(en) < 2 or not ru:
        raise HTTPException(400, "Укажите термин и его перевод")
    ctx = context.update(book_id, lambda c: context.set_term(c, en, ru))
    return {"pages": engine.term_changed(book_id, ctx["glossary"][en.lower()])}


@app.delete("/api/books/{book_id}/glossary")
def delete_term(book_id: str, en: str) -> dict:
    _require_book(book_id)
    removed: list[dict] = []

    def apply(ctx: dict) -> None:
        entry = context.remove_term(ctx, en)
        if entry:
            removed.append(entry)

    context.update(book_id, apply)
    if not removed:
        raise HTTPException(404, "Такого термина нет")
    return {"pages": engine.term_changed(book_id, removed[0])}


@app.get("/api/books/{book_id}/toc")
def table_of_contents(book_id: str) -> list[dict]:
    """The PDF's own bookmarks; empty if it has none."""
    meta = _require_book(book_id)
    return [{"level": level, "title": title, "page": page - 1} for level, title, page in meta.get("toc", [])
            if 1 <= page <= meta["page_count"]]


@app.post("/api/books/{book_id}/translate-all")
def translate_all(book_id: str, body: TranslateAll) -> dict:
    _require_translation(book_id)
    engine.set_translate_all(book_id, body.on)
    return {"on": body.on}


@app.get("/api/books/{book_id}/notes")
def list_notes(book_id: str) -> list[dict]:
    _require_book(book_id)
    return notes.all_notes(book_id)


@app.post("/api/books/{book_id}/notes")
def add_note(book_id: str, body: NoteIn) -> dict:
    meta = _require_book(book_id)
    if not 0 <= body.page < meta["page_count"] or body.kind not in ("note", "bookmark"):
        raise HTTPException(400, "Неверная закладка или заметка")
    return notes.add(book_id, body.page, body.kind, body.text.strip(), body.quote.strip())


@app.patch("/api/books/{book_id}/notes/{note_id}")
def change_note(book_id: str, note_id: str, body: NoteChange) -> dict:
    _require_book(book_id)
    note = notes.change(book_id, note_id, body.text.strip())
    if note is None:
        raise HTTPException(404, "Заметка не найдена")
    return note


@app.delete("/api/books/{book_id}/notes/{note_id}")
def delete_note(book_id: str, note_id: str) -> dict:
    _require_book(book_id)
    if not notes.remove(book_id, note_id):
        raise HTTPException(404, "Заметка не найдена")
    return {"ok": True}


@app.get("/api/books/{book_id}/marks")
def list_marks(book_id: str) -> list[dict]:
    _require_book(book_id)
    return marks.all_marks(book_id)


@app.put("/api/books/{book_id}/marks/{mark_id}")
def put_mark(book_id: str, mark_id: str, body: MarkIn) -> dict:
    meta = _require_book(book_id)
    mark = body.model_dump()
    problem = marks.problem(mark, meta["page_count"])
    if problem or not re.fullmatch(r"[0-9a-zA-Z-]{8,64}", mark_id):
        raise HTTPException(400, problem or "Неверный номер пометки")
    return marks.put(book_id, mark_id, mark)


@app.delete("/api/books/{book_id}/marks/{mark_id}")
def delete_mark(book_id: str, mark_id: str) -> dict:
    _require_book(book_id)
    if not marks.remove(book_id, mark_id):
        raise HTTPException(404, "Пометка не найдена")
    return {"ok": True}


@app.get("/api/books/{book_id}/export.pdf")
def export_pdf(book_id: str) -> Response:
    """The original pages with the reader's marks drawn on them and notes as PDF comments."""
    _require_book(book_id)
    return Response(marks.export_pdf(book_id), media_type="application/pdf")


@app.post("/api/books/{book_id}/export-parallel.pdf")
def export_parallel(book_id: str, view: SpreadView) -> Response:
    """Spreads: the original page on the left, its translation on the right, set the way the
    reader has the translation set on screen."""
    _require_translation(book_id)
    model = store.get_settings().get("model")
    load = (lambda page: engine.load_translation(book_id, model, page)["paragraphs"]) if model else (lambda page: {})
    return Response(parallel_pdf.export(book_id, load, view.model_dump()), media_type="application/pdf")


@app.post("/api/books/{book_id}/ask")
def ask(book_id: str, body: Question) -> dict:
    engine.touch()
    meta = _require_book(book_id)
    question = body.question.strip()
    if not question or not 0 <= body.page < meta["page_count"]:
        raise HTTPException(400, "Напишите вопрос")
    if not store.get_settings().get("model"):
        raise HTTPException(400, "Модель не выбрана")
    return {"id": engine.ask(book_id, body.page, question, body.selection.strip())}


@app.get("/api/books/{book_id}/chat")
def chat_turns(book_id: str) -> dict:
    """The kept exchanges and the questions still being answered, oldest first."""
    _require_book(book_id)
    kept = chat.turns(book_id)
    known = {t["id"] for t in kept}
    pending = [{k: item.get(k) for k in ("id", "question", "selection", "page", "answer", "status")}
               for item in list(engine.answers.values())
               if item.get("book") == book_id and item.get("id") not in known and item["status"] in ("waiting", "writing")]
    return {"turns": [{**t, "status": "done"} for t in kept] + pending, "keep": chat.KEEP}


@app.delete("/api/books/{book_id}/chat")
def clear_chat(book_id: str) -> dict:
    _require_book(book_id)
    chat.clear(book_id)
    return {"ok": True}


@app.get("/api/books/{book_id}/ask/{answer_id}")
def answer(book_id: str, answer_id: str) -> dict:
    item = engine.answers.get(answer_id)
    if item is None or item["book"] != book_id:
        raise HTTPException(404, "Ответ не найден")
    return {k: item.get(k) for k in ("status", "answer", "error")}


@app.get("/api/maintenance")
def maintenance_info() -> dict:
    return {"log_path": str(maintenance.log_path()), "backup_dir": str(maintenance.backup_dir()),
            "backups": maintenance.list_backups()}


@app.get("/api/log")
def read_log() -> Response:
    return Response(maintenance.tail_log(), media_type="text/plain; charset=utf-8")


@app.post("/api/backups")
def make_backup() -> dict:
    try:
        return maintenance.make_backup()
    except OSError as exc:
        raise HTTPException(500, f"Не удалось сделать копию: {exc}") from exc


def _page_or_404(book_id: str, page: int) -> dict:
    try:
        return pdf.get_layout(book_id, page)
    except IndexError as exc:
        raise HTTPException(404, "Нет такой страницы") from exc


@app.get("/api/books/{book_id}/pages/{page}")
def page_state(book_id: str, page: int) -> dict:
    _require_book(book_id)
    layout = _page_or_404(book_id, page)
    model = store.get_settings().get("model")
    done = engine.load_translation(book_id, model, page)["paragraphs"] if model else {}
    ctx = context.load(book_id)
    analysed = context.analysis_done(ctx, _require_book(book_id)["page_count"])
    paragraphs = []
    for para in pdf.in_reading_order(layout):
        entry = done.get(str(para["id"]))
        kind = para.get("kind", "text")
        item = {"id": para["id"], "words": para["words"], "kind": kind}
        if kind == "figure":
            item["box"] = para["box"]
            russian = (entry or {}).get("labels") or []
            item["labels"] = [{"box": label["box"], "lines": label["lines"], "text": label["text"],
                               "ru": russian[n] if n < len(russian) else None}
                              for n, label in enumerate(para.get("labels", []))]
        elif kind != "text":
            item["text"] = (entry or {}).get("code_text") or para["text"]
        elif entry and entry.get("text"):
            item.update(tokens=entry["tokens"], links=entry.get("links"),
                        stale=analysed and engine.is_stale(entry, para, ctx["glossary"]),
                        continued=entry.get("continued", False), joined=entry.get("joined", False))
        else:
            partial = engine.partial.get((book_id, model, page, para["id"]))
            if partial:
                item["partial"] = partial
            if model and engine.failed(book_id, model, page, para["id"]):
                item["failed"] = True
        paragraphs.append(item)
    return {"page": page, "width": layout["width"], "height": layout["height"], "source": layout["source"],
            "words": layout["words"], "paragraphs": paragraphs, "model": model,
            "reference": layout.get("reference", False)}


@app.get("/api/books/{book_id}/pages/{page}/image")
def page_image(book_id: str, page: int, scale: float = 2.0) -> Response:
    _require_book(book_id)
    try:
        png = pdf.render_page(book_id, page, scale)
    except IndexError as exc:
        raise HTTPException(404, "Нет такой страницы") from exc
    return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=86400"})


@app.post("/api/books/{book_id}/pages/{page}/paragraphs/{pid}/align")
def align_paragraph(book_id: str, page: int, pid: int) -> dict:
    """The mouse is on this paragraph: make its word links now."""
    engine.touch()  # a reader pointing at the text is as sure a sign of an open tab as any
    meta = _require_book(book_id)
    _page_or_404(book_id, page)
    if book_mode(meta) == "original":
        return {"pending": False}  # nothing to line the words up with
    model = store.get_settings().get("model")
    return {"pending": bool(model) and engine.request_align(book_id, model, page, pid)}


@app.post("/api/books/{book_id}/pages/{page}/retranslate")
def retranslate(book_id: str, page: int) -> dict:
    _require_translation(book_id)
    _page_or_404(book_id, page)
    model = store.get_settings().get("model")
    if not model:
        raise HTTPException(400, "Модель не выбрана")
    engine.reset_page(book_id, model, page)
    return {"ok": True}


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
