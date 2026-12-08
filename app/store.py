"""Plain JSON-on-disk storage. Everything about a book lives in data/<book_id>/."""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PARALLEL_DATA", ROOT / "data"))

_lock = threading.RLock()
lock = _lock  # for read-change-write steps of other modules
_ID_RE = re.compile(r"^[0-9a-f]{16}$")
# Books deleted while this process runs. A step already under way for one of them must not bring
# its folder back by writing a file into it.
_deleted: set[str] = set()


def book_dir(book_id: str) -> Path:
    if not _ID_RE.match(book_id):
        raise ValueError("bad book id")
    return DATA_DIR / book_id


def read_json(path: Path, default: Any = None) -> Any:
    with _lock:
        try:
            return json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return default


def _of_deleted_book(path: Path) -> bool:
    try:
        return path.resolve().relative_to(DATA_DIR.resolve()).parts[0] in _deleted
    except (ValueError, IndexError):
        return False


def write_json(path: Path, value: Any) -> None:
    with _lock:
        if _deleted and _of_deleted_book(path):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False), "utf-8")
        os.replace(tmp, path)


def meta_path(book_id: str) -> Path:
    return book_dir(book_id) / "meta.json"


def get_meta(book_id: str) -> dict | None:
    return read_json(meta_path(book_id))


def save_meta(meta: dict) -> None:
    write_json(meta_path(meta["id"]), meta)


def update_meta(book_id: str, change) -> dict:
    """Read, change and write meta as one step. The request threads and the background
    worker both write meta, and a separate read and save could lose the reading position."""
    with _lock:
        meta = get_meta(book_id)
        change(meta)
        save_meta(meta)
        return meta


def list_books() -> list[dict]:
    if not DATA_DIR.exists():
        return []
    books = []
    for child in DATA_DIR.iterdir():
        if child.is_dir() and _ID_RE.match(child.name):
            meta = get_meta(child.name)
            if meta:
                books.append(meta)
    books.sort(key=lambda m: m.get("opened", 0), reverse=True)
    return books


def delete_book(book_id: str) -> None:
    """Everything the app keeps about the book: its copy of the PDF, layouts, translations,
    glossary, notes and marks. Backups made earlier are left as they are."""
    folder = book_dir(book_id)
    with _lock:
        _deleted.add(book_id)
        for attempt in range(5):  # a file another thread just opened can hold the folder briefly
            shutil.rmtree(folder, ignore_errors=attempt < 4)
            if not folder.exists():
                break
            time.sleep(0.2)


def revive_book(book_id: str) -> None:
    """The same PDF is opened again after it was deleted."""
    with _lock:
        _deleted.discard(book_id)


def layout_path(book_id: str, page: int) -> Path:
    return book_dir(book_id) / "layout" / f"{page:05d}.json"


def _model_dirname(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", model)


def translation_path(book_id: str, model: str, page: int) -> Path:
    return book_dir(book_id) / "translations" / _model_dirname(model) / f"{page:05d}.json"


def refresh_path(book_id: str, model: str, page: int) -> Path:
    """A page's new translation while it is being built; it replaces the old one only when complete."""
    return translation_path(book_id, model, page).with_suffix(".refresh.json")


def context_path(book_id: str) -> Path:
    return book_dir(book_id) / "context.json"


def settings_path() -> Path:
    return DATA_DIR / "settings.json"


def get_settings() -> dict:
    return read_json(settings_path(), {}) or {}


def save_settings(settings: dict) -> None:
    write_json(settings_path(), settings)
