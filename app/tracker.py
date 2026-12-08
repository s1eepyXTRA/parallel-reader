"""Pages read per day, the streak and the calendar. The rules are in docs/reading-tracker.md."""
from __future__ import annotations

import datetime as dt

from . import store

GOAL = 5                    # pages for a day to count
LEVELS = (5, 15, 30, 50)    # calendar shades
CALENDAR_DAYS = 371         # 53 weeks
HISTORY_DAYS = 30
# A reading day runs from 5 in the morning to 5 the next morning: pages read after midnight, before
# going to bed, belong to the evening they were read in. 5 is safely between going to bed (about 2)
# and getting up (about 10).
DAY_STARTS_AT = 5


def reading_day(now: dt.datetime | None = None) -> dt.date:
    return ((now or dt.datetime.now()) - dt.timedelta(hours=DAY_STARTS_AT)).date()


def _path():
    return store.DATA_DIR / "reading.json"


def _load() -> dict:
    data = store.read_json(_path(), {}) or {}
    data.setdefault("days", {})
    data.setdefault("titles", {})
    return data


def record(book_id: str, page: int, title: str, today: dt.date | None = None) -> bool:
    """Marks the page read today. Returns True if it was not counted yet today."""
    day = (today or reading_day()).isoformat()
    with store.lock:
        data = _load()
        pages = data["days"].setdefault(day, {}).setdefault(book_id, [])
        data["titles"][book_id] = title
        if page in pages:
            store.write_json(_path(), data)
            return False
        pages.append(page)
        store.write_json(_path(), data)
    return True


def forget_book(book_id: str) -> None:
    """The book is deleted: its name goes, its pages stay so that the streak and calendar hold."""
    with store.lock:
        data = _load()
        if data["titles"].pop(book_id, None) is not None:
            store.write_json(_path(), data)


def _counts(data: dict) -> dict[str, int]:
    return {day: sum(len(pages) for pages in books.values()) for day, books in data["days"].items()}


def _streak_ending(counts: dict[str, int], last: dt.date) -> int:
    streak = 0
    while counts.get(last.isoformat(), 0) >= GOAL:
        streak += 1
        last -= dt.timedelta(days=1)
    return streak


def _best(counts: dict[str, int]) -> int:
    best = run = 0
    previous = None
    for day in sorted(d for d, n in counts.items() if n >= GOAL):
        date = dt.date.fromisoformat(day)
        run = run + 1 if previous and date - previous == dt.timedelta(days=1) else 1
        best = max(best, run)
        previous = date
    return best


def summary(today: dt.date | None = None) -> dict:
    today = today or reading_day()
    data = _load()
    counts = _counts(data)
    done_today = counts.get(today.isoformat(), 0)
    # A day not reached yet does not break the streak: it is counted up to yesterday until then.
    streak = _streak_ending(counts, today if done_today >= GOAL else today - dt.timedelta(days=1))
    first = (today - dt.timedelta(days=CALENDAR_DAYS - 1)).isoformat()
    year = {day: n for day, n in counts.items() if first <= day <= today.isoformat()}
    history = []
    for day in sorted((d for d in data["days"] if counts[d] > 0), reverse=True)[:HISTORY_DAYS]:
        books = [{"id": book_id, "title": data["titles"].get(book_id), "pages": len(pages)}
                 for book_id, pages in data["days"][day].items() if pages]
        books.sort(key=lambda b: -b["pages"])
        history.append({"date": day, "pages": counts[day], "books": books})
    return {
        "today": done_today, "goal": GOAL, "levels": list(LEVELS), "date": today.isoformat(),
        "streak": streak, "best": max(_best(counts), streak),
        "active_days": sum(1 for n in year.values() if n >= GOAL), "total_pages": sum(year.values()),
        "days": year, "history": history,
    }
