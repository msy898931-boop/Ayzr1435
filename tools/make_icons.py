"""Render the app icons once, with no image library.

The free plan installs nothing extra, so the icons are plain RGBA pixels
written into a PNG by hand: zlib for the pixel stream, struct for the chunks.
Run this only when the mark changes; the PNGs it writes are committed.
"""
from __future__ import annotations

import pathlib
import struct
import zlib

BG = (0x0B, 0x0F, 0x14)
GOLD = (0xE3, 0xB3, 0x41)
UP = (0x3F, 0xB9, 0x50)
DOWN = (0xF8, 0x51, 0x49)
GRID = (0x1F, 0x2A, 0x36)


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def write_png(path: pathlib.Path, px: list[list[tuple[int, int, int, int]]]) -> None:
    h, w = len(px), len(px[0])
    raw = bytearray()
    for row in px:
        raw.append(0)                       # filter: none
        for r, g, b, a in row:
            raw += bytes((r, g, b, a))
    png = (b"\x89PNG\r\n\x1a\n"
           + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
           + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
           + _chunk(b"IEND", b""))
    path.write_bytes(png)


def _blend(dst, src, cov):
    if cov <= 0:
        return dst
    if cov >= 1:
        return src
    return tuple(int(dst[i] * (1 - cov) + src[i] * cov) for i in range(3)) + (255,)


def draw(size: int, maskable: bool) -> list[list[tuple[int, int, int, int]]]:
    """A dark tile with a rising gold chart line and two candles.

    Maskable icons are cropped to a circle by the launcher, so the mark is
    kept inside the middle 80% and the tile fills the whole square.
    """
    px = [[BG + (255,) for _ in range(size)] for _ in range(size)]
    s = size / 512.0
    pad = size * 0.10 if maskable else 0.0
    radius = 0 if maskable else size * 0.22
    inset = pad

    def inside(x, y, r):
        if r <= 0:
            return 0 <= x < size and 0 <= y < size
        cx = min(max(x, r), size - r)
        cy = min(max(y, r), size - r)
        d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
        return max(0.0, min(1.0, r - d + 0.5))

    # faint grid, so the tile reads as a chart even at 48 px
    step = max(8, int(48 * s))
    for gx in range(step, size, step):
        for y in range(size):
            cov = inside(gx, y, radius)
            px[y][gx] = _blend(px[y][gx], GRID + (255,), cov * 0.55)
    for gy in range(step, size, step):
        for x in range(size):
            px[gy][x] = _blend(px[gy][x], GRID + (255,), inside(x, gy, radius) * 0.55)

    # candles: (x fraction, body top, body bottom, colour, wick top, wick bottom)
    candles = [
        (0.30, 0.62, 0.78, DOWN, 0.58, 0.83),
        (0.44, 0.50, 0.66, UP, 0.46, 0.72),
        (0.58, 0.38, 0.55, UP, 0.34, 0.60),
        (0.72, 0.24, 0.42, UP, 0.19, 0.47),
    ]
    body_w = max(3, int(26 * s))
    wick_w = max(1, int(7 * s))
    for fx, t0, t1, col, w0, w1 in candles:
        cx = inset + fx * (size - 2 * inset)
        for y in range(int(inset + w0 * (size - 2 * inset)),
                       int(inset + w1 * (size - 2 * inset))):
            for dx in range(-wick_w // 2, wick_w // 2 + 1):
                x = int(cx) + dx
                if 0 <= x < size:
                    px[y][x] = _blend(px[y][x], col + (255,), inside(x, y, radius))
        for y in range(int(inset + t0 * (size - 2 * inset)),
                       int(inset + t1 * (size - 2 * inset))):
            for dx in range(-body_w // 2, body_w // 2 + 1):
                x = int(cx) + dx
                if 0 <= x < size:
                    px[y][x] = _blend(px[y][x], col + (255,), inside(x, y, radius))

    # the rising trend line over the candles
    pts = [(0.20, 0.72), (0.36, 0.60), (0.50, 0.50), (0.64, 0.36), (0.80, 0.22)]
    thick = max(2, int(9 * s))
    prev = None
    for fx, fy in pts:
        cur = (inset + fx * (size - 2 * inset), inset + fy * (size - 2 * inset))
        if prev:
            steps = int(max(abs(cur[0] - prev[0]), abs(cur[1] - prev[1])) * 2) + 1
            for i in range(steps + 1):
                t = i / steps
                x = prev[0] + (cur[0] - prev[0]) * t
                y = prev[1] + (cur[1] - prev[1]) * t
                for dy in range(-thick // 2, thick // 2 + 1):
                    for dx in range(-thick // 2, thick // 2 + 1):
                        if dx * dx + dy * dy > (thick / 2) ** 2:
                            continue
                        xx, yy = int(x) + dx, int(y) + dy
                        if 0 <= xx < size and 0 <= yy < size:
                            px[yy][xx] = _blend(px[yy][xx], GOLD + (255,),
                                                inside(xx, yy, radius))
        prev = cur

    # transparent outside the rounded tile
    if radius > 0:
        for y in range(size):
            for x in range(size):
                cov = inside(x, y, radius)
                if cov < 1:
                    r, g, b, _ = px[y][x]
                    px[y][x] = (r, g, b, int(255 * cov))
    return px


def main() -> None:
    out = pathlib.Path(__file__).resolve().parent.parent / "icons"
    out.mkdir(exist_ok=True)
    for size, maskable, name in ((192, False, "icon-192.png"),
                                 (512, False, "icon-512.png"),
                                 (512, True, "icon-maskable-512.png"),
                                 (180, False, "apple-touch-icon.png")):
        write_png(out / name, draw(size, maskable))
        print(f"{name}: {(out / name).stat().st_size} bytes")


if __name__ == "__main__":
    main()
