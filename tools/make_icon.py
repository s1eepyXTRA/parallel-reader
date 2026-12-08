"""Draw the app icon: two facing pages, with a highlighted word linked across them.
Writes app/static/icon.svg and app/static/icon.ico (PNG frames, as Windows Vista and later accept).
An optional argument saves a PNG preview of all sizes side by side."""
from __future__ import annotations

import struct
import sys
from pathlib import Path

import pymupdf

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
SIZES = [256, 128, 64, 48, 32, 24, 16]

SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">
  <rect x="8" y="8" width="240" height="240" rx="48" fill="#2f6f62"/>
  <rect x="36" y="48" width="86" height="160" rx="10" fill="#ffffff"/>
  <rect x="134" y="48" width="86" height="160" rx="10" fill="#f3efe2"/>
  <g fill="#9fb3ad">
    <rect x="50" y="70" width="58" height="12" rx="4"/>
    <rect x="50" y="146" width="58" height="12" rx="4"/>
    <rect x="50" y="174" width="40" height="12" rx="4"/>
    <rect x="148" y="70" width="58" height="12" rx="4"/>
    <rect x="148" y="146" width="58" height="12" rx="4"/>
    <rect x="148" y="174" width="40" height="12" rx="4"/>
  </g>
  <rect x="44" y="102" width="72" height="28" rx="6" fill="#ffc62e"/>
  <rect x="142" y="102" width="72" height="28" rx="6" fill="#ffc62e"/>
</svg>
"""


def render(size: int) -> pymupdf.Pixmap:
    with pymupdf.open(stream=SVG.encode(), filetype="svg") as doc:
        zoom = size / doc[0].rect.width
        return doc[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=True)


def build_ico(frames: list[tuple[int, bytes]]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = len(header) + 16 * len(frames)
    entries = b""
    for size, png in frames:
        dimension = 0 if size >= 256 else size  # 0 means 256 in the ICO format
        entries += struct.pack("<BBBBHHII", dimension, dimension, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    return header + entries + b"".join(png for _, png in frames)


def main() -> None:
    (STATIC / "icon.svg").write_text(SVG, "utf-8")
    pixmaps = [(size, render(size)) for size in SIZES]
    (STATIC / "icon.ico").write_bytes(build_ico([(s, p.tobytes("png")) for s, p in pixmaps]))
    print("Icon written to", STATIC / "icon.ico")
    if len(sys.argv) > 1:
        width = sum(SIZES) + 20 * (len(SIZES) + 1)
        sheet = pymupdf.Document()
        page = sheet.new_page(width=width, height=296)
        x = 20
        for size, pix in pixmaps:
            page.insert_image(pymupdf.Rect(x, 20, x + size, 20 + size), pixmap=pix)
            x += size + 20
        page.get_pixmap().save(sys.argv[1])


if __name__ == "__main__":
    main()
