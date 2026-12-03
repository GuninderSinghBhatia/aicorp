"""Draw AI Corp's app icon (an original pixel-art office building, office palette) and write
app.ico with 16, 32, 48 and 256 px PNG images. Standard library only.

    uv run python packaging/launcher/icon/make_icon.py
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

# 16x16 grid. Colours from src/aicorp/ui/styles.css.
PALETTE = {
    ".": None,  # transparent
    "k": (0x1D, 0x1B, 0x2F),  # ink
    "w": (0x4F, 0x57, 0x88),  # wall
    "W": (0x45, 0x4C, 0x78),  # wall shade
    "y": (0xFF, 0xD8, 0x4A),  # lit window
    "d": (0x2B, 0x2F, 0x4D),  # dark window
    "o": (0xC0, 0x85, 0x52),  # oak door
    "g": (0x2F, 0x9A, 0x5A),  # green sign
}
GRID = [
    "................",
    "......kkkk......",
    "......kggk......",
    "..kkkkkkkkkkkk..",
    "..kwwwwwwwwwWk..",
    "..kwykwykwydWk..",
    "..kwkkwkkwkkWk..",
    "..kwwwwwwwwwWk..",
    "..kwdkwykwykWk..",
    "..kwkkwkkwkkWk..",
    "..kwwwwwwwwwWk..",
    "..kwykwookwdWk..",
    "..kwkkwookwkWk..",
    "..kwwwwookwwWk..",
    ".kkkkkkkkkkkkkk.",
    "................",
]


def pixels(size: int) -> list[list[tuple[int, int, int, int]]]:
    n = len(GRID)
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            c = PALETTE[GRID[y * n // size][x * n // size]]
            row.append((0, 0, 0, 0) if c is None else (*c, 255))
        rows.append(row)
    return rows


def png(size: int) -> bytes:
    raw = b"".join(b"\x00" + b"".join(bytes(p) for p in row) for row in pixels(size))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def ico(sizes: list[int]) -> bytes:
    images = [png(s) for s in sizes]
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for s, data in zip(sizes, images):
        dim = 0 if s >= 256 else s
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return head + entries + b"".join(images)


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "app.ico"
    out.write_bytes(ico([16, 32, 48, 256]))
    (Path(__file__).resolve().parent / "icon-256.png").write_bytes(png(256))
    print(out)
