"""OCR for scanned pages. RapidOCR yields boxes per line, so word boxes are estimated
proportionally to character counts. Hover on scans is therefore less precise."""
from __future__ import annotations

import threading

import numpy as np

_engine = None
_lock = threading.Lock()


def _get_engine():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        # Tuned against a text layer as ground truth (tools/make_samples.py). The defaults
        # silently lost whole lines: 94.6% word recall against 99.1% with these values.
        _engine = RapidOCR(det_unclip_ratio=2.0, det_thresh=0.1, det_box_thresh=0.1, text_score=0.1)
    return _engine


def split_line_into_words(text: str, x0: float, y0: float, x1: float, y1: float):
    """Divide a line box between its words in proportion to their lengths."""
    tokens = text.split()
    if not tokens:
        return []
    total = sum(len(t) for t in tokens) + len(tokens) - 1
    per_char = (x1 - x0) / max(total, 1)
    words = []
    cursor = x0
    for token in tokens:
        end = cursor + per_char * len(token)
        words.append((token, (cursor, y0, end, y1)))
        cursor = end + per_char
    return words


def merge_fragments(lines: list[tuple]) -> list[tuple]:
    """OCR sometimes cuts one printed line into several boxes; glue neighbours back together.
    The gap limit keeps two columns apart."""
    merged: list[tuple] = []
    for line in sorted(lines, key=lambda l: (l[0])):
        x0, y0, x1, y1, words = line
        h = y1 - y0
        for i, other in enumerate(merged):
            ox0, oy0, ox1, oy1, owords = other
            overlap = min(y1, oy1) - max(y0, oy0)
            if overlap > 0.5 * min(h, oy1 - oy0) and -h < x0 - ox1 < 1.5 * h:
                merged[i] = (ox0, min(y0, oy0), max(x1, ox1), max(y1, oy1), owords + words)
                break
        else:
            merged.append(line)
    return merged


def reading_order(lines: list[tuple], page_width: float) -> list[tuple]:
    """Top-to-bottom, except that a central vertical gutter means two columns: each run of
    column text is read left then right, with full-width lines (titles) as separators."""
    lines = sorted(lines, key=lambda l: l[1])
    gutter = _find_gutter(lines, page_width)
    if gutter is None:
        return lines
    ordered: list[tuple] = []
    left: list[tuple] = []
    right: list[tuple] = []
    for line in lines:
        if line[0] < gutter < line[2]:
            ordered += left + right + [line]
            left, right = [], []
        elif line[2] <= gutter:
            left.append(line)
        else:
            right.append(line)
    return ordered + left + right


def _find_gutter(lines: list[tuple], page_width: float) -> float | None:
    """Centre of the widest empty vertical strip in the middle of the page, if column text
    stands on both sides of it. Lines wider than most of the page are ignored."""
    body = [l for l in lines if l[2] - l[0] < page_width * 0.6]
    if len(body) < 8:
        return None
    bins = 200
    covered = [False] * bins
    for line in body:
        first = max(int(line[0] / page_width * bins), 0)
        last = min(int(line[2] / page_width * bins), bins - 1)
        for b in range(first, last + 1):
            covered[b] = True
    best_start, best_len, start = 0, 0, None
    for b in range(int(bins * 0.3), int(bins * 0.7) + 1):
        if not covered[b]:
            start = b if start is None else start
            if b - start + 1 > best_len:
                best_start, best_len = start, b - start + 1
        else:
            start = None
    if best_len < 2:
        return None
    centre = (best_start + best_len / 2) / bins * page_width
    left = sum(1 for l in body if l[2] <= centre)
    right = sum(1 for l in body if l[0] >= centre)
    return centre if min(left, right) >= 3 else None


def recognize(samples: bytes, width: int, height: int, to_points: float) -> list[tuple]:
    """Return tuples (x0, y0, x1, y1, words) in page points, in reading order."""
    image = np.frombuffer(samples, dtype=np.uint8).reshape(height, width, 3)[:, :, ::-1]
    with _lock:
        result, _ = _get_engine()(image)
    lines = []
    for box, text, _score in result or []:
        xs = [p[0] * to_points for p in box]
        ys = [p[1] * to_points for p in box]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        words = split_line_into_words(text, x0, y0, x1, y1)
        if words:
            lines.append((x0, y0, x1, y1, words))
    return reading_order(merge_fragments(lines), width * to_points)
