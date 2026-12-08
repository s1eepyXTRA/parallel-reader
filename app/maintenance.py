"""Error log in a file and backups of what cannot be rebuilt.

A backup holds translations, glossaries, positions, notes and settings. PDFs and page layouts are
left out: layouts are rebuilt from the PDF, and opening the same PDF again finds its data, because
a book's folder is named after the file's content.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import threading
import time
import zipfile
from pathlib import Path

from . import store

log = logging.getLogger("parallel")

KEEP_BACKUPS = 7
AUTO_BACKUP_EVERY = 24 * 3600
_SKIP_NAMES = {"book.pdf"}
_SKIP_DIRS = {"layout"}
_backup_lock = threading.Lock()


def log_path() -> Path:
    return store.DATA_DIR / "app.log"


def setup_logging() -> None:
    root = logging.getLogger()
    if any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        return
    store.DATA_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(log_path(), maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "httpcore"):  # one line per request to Ollama drowns everything else
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").addHandler(handler)
    log.info("started, data in %s", store.DATA_DIR)


def tail_log(lines: int = 300) -> str:
    try:
        return "\n".join(log_path().read_text("utf-8", errors="replace").splitlines()[-lines:])
    except FileNotFoundError:
        return ""


def backup_dir() -> Path:
    return Path(os.environ.get("PARALLEL_BACKUPS", store.DATA_DIR.parent / "backups"))


def list_backups() -> list[dict]:
    folder = backup_dir()
    if not folder.exists():
        return []
    found = sorted(folder.glob("parallel-*.zip"), key=lambda p: p.name, reverse=True)
    return [{"name": p.name, "size": p.stat().st_size, "time": p.stat().st_mtime} for p in found]


def _files_to_save() -> list[Path]:
    files = []
    for path in store.DATA_DIR.rglob("*"):
        if not path.is_file() or path.name in _SKIP_NAMES or path.name.startswith("app.log"):
            continue
        if path.suffix == ".tmp" or _SKIP_DIRS & set(path.relative_to(store.DATA_DIR).parts):
            continue
        files.append(path)
    return files


def make_backup() -> dict:
    with _backup_lock:
        folder = backup_dir()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"parallel-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        partial = target.with_suffix(".part")
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in _files_to_save():
                try:
                    archive.write(path, path.relative_to(store.DATA_DIR))
                except FileNotFoundError:  # replaced at this very moment: the next backup has it
                    continue
        os.replace(partial, target)
        for old in sorted(folder.glob("parallel-*.zip"), key=lambda p: p.name, reverse=True)[KEEP_BACKUPS:]:
            old.unlink(missing_ok=True)
        log.info("backup written: %s", target)
        return {"name": target.name, "size": target.stat().st_size, "time": target.stat().st_mtime}


def backup_if_due() -> dict | None:
    """Daily, at start. Nothing to save before the first book is opened."""
    if not any(p.name == "meta.json" for p in store.DATA_DIR.glob("*/meta.json")):
        return None
    existing = list_backups()
    if existing and time.time() - existing[0]["time"] < AUTO_BACKUP_EVERY:
        return None
    return make_backup()


def start_auto_backup() -> None:
    def run() -> None:
        try:
            backup_if_due()
        except OSError:
            log.exception("automatic backup failed")

    threading.Thread(target=run, daemon=True, name="backup").start()
