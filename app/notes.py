"""Bookmarks and notes of a book, in notes.json inside its folder."""
from __future__ import annotations

import time
import uuid

from . import store


def _path(book_id: str):
    return store.book_dir(book_id) / "notes.json"


def all_notes(book_id: str) -> list[dict]:
    notes = store.read_json(_path(book_id)) or []
    return sorted(notes, key=lambda n: (n["page"], n["created"]))


def add(book_id: str, page: int, kind: str, text: str = "", quote: str = "") -> dict:
    note = {"id": uuid.uuid4().hex, "page": page, "kind": kind, "text": text, "quote": quote, "created": time.time()}
    with store.lock:
        notes = store.read_json(_path(book_id)) or []
        notes.append(note)
        store.write_json(_path(book_id), notes)
    return note


def change(book_id: str, note_id: str, text: str) -> dict | None:
    with store.lock:
        notes = store.read_json(_path(book_id)) or []
        for note in notes:
            if note["id"] == note_id:
                note["text"] = text
                store.write_json(_path(book_id), notes)
                return note
    return None


def remove(book_id: str, note_id: str) -> bool:
    with store.lock:
        notes = store.read_json(_path(book_id)) or []
        left = [n for n in notes if n["id"] != note_id]
        if len(left) == len(notes):
            return False
        store.write_json(_path(book_id), left)
    return True
