"""The conversation about a book: its last questions and answers, in chat.json in its folder.

Only the last KEEP exchanges are kept. They go to the model with each new question, so it can
follow up on what was said; older ones are dropped, which keeps the request small and quick.
"""
from __future__ import annotations

import time

from . import store

KEEP = 5
# A long answer is cut when it is repeated to the model: the gist is enough to follow up on it.
ANSWER_CHARS_IN_CONTEXT = 1500


def _path(book_id: str):
    return store.book_dir(book_id) / "chat.json"


def turns(book_id: str) -> list[dict]:
    return store.read_json(_path(book_id)) or []


def add(book_id: str, turn: dict) -> None:
    with store.lock:
        kept = [t for t in turns(book_id) if t["id"] != turn["id"]]
        kept.append({**turn, "created": time.time()})
        store.write_json(_path(book_id), kept[-KEEP:])


def clear(book_id: str) -> None:
    with store.lock:
        _path(book_id).unlink(missing_ok=True)


def as_messages(history: list[dict]) -> list[dict]:
    """Earlier exchanges as chat messages, oldest first."""
    messages = []
    for turn in history:
        asked = f"(стр. {turn['page'] + 1}) "
        if turn.get("selection"):
            asked += f"Fragment: {turn['selection'][:600]}\n"
        messages.append({"role": "user", "content": asked + turn["question"]})
        messages.append({"role": "assistant", "content": turn["answer"][:ANSWER_CHARS_IN_CONTEXT]})
    return messages
