"""The charts, drawn -- the owner's three pictures, without a plotting library.

The owner reads the desk as three images: the hour's zones, the 15m zoom that
shows the box and the break, and the plan itself. He asked for them again
("متل هاد") and the code that made the first set was never committed, so they
were one `rm` from being unrecoverable.

Every NUMBER on these images comes from `bot`: `_levels`, `_zones`,
`_liquidity`, `box_read`, `plan_check`, `_target_ladder`. This module only knows
how to draw. That is the same rule the map page follows -- a view, never a
second engine -- and it is why nothing here recomputes a level.

No third-party dependency, on purpose: the repo has no requirements.txt and the
Render service installs nothing, so a matplotlib chart could never be produced
by the live bot. This writes a PNG with zlib and a hand-built pixel buffer, so
the same code that draws the chart locally can send it from the server.

Labels are English. The owner's own note explains it: the server has no Arabic
font, and matplotlib renders Arabic as disconnected letters. Numbers and level
names are the payload; the Arabic reading travels in the Telegram caption.
"""

from __future__ import annotations

import struct
import zlib
from datetime import UTC, datetime

# The desk's palette, the same values app.html uses.
BG = (14, 17, 23)
CARD = (22, 27, 34)
LINE = (48, 54, 61)
TXT = (230, 237, 243)
MUT = (139, 148, 158)
GOLD = (227, 179, 65)
UP = (63, 185, 80)
DN = (248, 81, 73)
TEAL = (38, 166, 154)
RED_SOFT = (76, 35, 38)
GREEN_SOFT = (20, 58, 59)

# A 5x7 bitmap font. Six rows would be unreadable at chart size and a real font
# would mean shipping a file; this is enough for "SELL C 3655-3662".
_GLYPHS: dict[str, tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11111", "00010", "00100", "00010", "00001", "10001", "01110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ",": ("00000", "00000", "00000", "00000", "01100", "00100", "01000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "%": ("11001", "11010", "00010", "00100", "01000", "01011", "10011"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "$": ("00100", "01111", "10100", "01110", "00101", "11110", "00100"),
    "=": ("00000", "00000", "11111", "00000", "11111", "00000", "00000"),
    "#": ("01010", "01010", "11111", "01010", "11111", "01010", "01010"),
    "!": ("00100", "00100", "00100", "00100", "00100", "00000", "00100"),
    "?": ("01110", "10001", "00001", "00110", "00100", "00000", "00100"),
    " ": ("00000",) * 7,
}


class Canvas:
    """An RGB pixel buffer with the few primitives a chart needs.

    Rows are bytearray slices, so a horizontal line is one slice assignment
    instead of a Python loop per pixel -- which is what makes a 2,000px chart
    take milliseconds rather than seconds.
    """

    def __init__(self, w: int, h: int, bg: tuple[int, int, int] = BG):
        self.w, self.h = w, h
        row = bytes(bg) * w
        self.px = [bytearray(row) for _ in range(h)]

    def px_set(self, x: int, y: int, c: tuple[int, int, int]) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            self.px[y][x * 3:x * 3 + 3] = bytes(c)

    def rect(self, x0: int, y0: int, x1: int, y1: int,
             c: tuple[int, int, int]) -> None:
        x0, x1 = max(0, min(x0, x1)), min(self.w - 1, max(x0, x1))
        y0, y1 = max(0, min(y0, y1)), min(self.h - 1, max(y0, y1))
        if x0 > x1 or y0 > y1:
            return
        band = bytes(c) * (x1 - x0 + 1)
        for y in range(y0, y1 + 1):
            self.px[y][x0 * 3:(x1 + 1) * 3] = band

    def frame(self, x0: int, y0: int, x1: int, y1: int,
              c: tuple[int, int, int]) -> None:
        self.rect(x0, y0, x1, y0, c)
        self.rect(x0, y1, x1, y1, c)
        self.rect(x0, y0, x0, y1, c)
        self.rect(x1, y0, x1, y1, c)

    def vline(self, x: int, y0: int, y1: int, c: tuple[int, int, int],
              dash: int = 0) -> None:
        for y in range(max(0, min(y0, y1)), min(self.h, max(y0, y1) + 1)):
            if dash and (y // dash) % 2:
                continue
            self.px_set(x, y, c)

    def hline(self, y: int, x0: int, x1: int, c: tuple[int, int, int],
              dash: int = 0) -> None:
        if not dash:
            self.rect(x0, y, x1, y, c)
            return
        for x in range(max(0, min(x0, x1)), min(self.w, max(x0, x1) + 1)):
            if (x // dash) % 2:
                continue
            self.px_set(x, y, c)

    def text(self, x: int, y: int, s: str, c: tuple[int, int, int] = TXT,
             scale: int = 2) -> int:
        """Draw `s` and return the x where the next glyph would start."""
        cx = x
        for ch in s.upper():
            g = _GLYPHS.get(ch, _GLYPHS["?"])
            for ry, bits in enumerate(g):
                for rx, bit in enumerate(bits):
                    if bit == "1":
                        self.rect(cx + rx * scale, y + ry * scale,
                                  cx + rx * scale + scale - 1,
                                  y + ry * scale + scale - 1, c)
            cx += 6 * scale
        return cx

    def text_w(self, s: str, scale: int = 2) -> int:
        return len(s) * 6 * scale

    def text_c(self, x0: int, x1: int, y: int, s: str,
               c: tuple[int, int, int] = TXT, scale: int = 2) -> None:
        """Centre `s` inside [x0, x1]."""
        self.text(x0 + max(0, ((x1 - x0) - self.text_w(s, scale)) // 2), y, s,
                  c, scale)

    def png(self) -> bytes:
        raw = bytearray()
        for row in self.px:
            raw.append(0)          # filter type 0 (None) per scanline
            raw += row

        def chunk(tag: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + tag + data +
                    struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        return (b"\x89PNG\r\n\x1a\n" +
                chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h,
                                           8, 2, 0, 0, 0)) +
                chunk(b"IDAT", zlib.compress(bytes(raw), 6)) +
                chunk(b"IEND", b""))


# ========================================================================
# the three pictures
# ========================================================================
PAD_L, PAD_R, PAD_T, PAD_B = 104, 232, 96, 76


def _price_bounds(lo: float, hi: float, pad: float = 0.04) -> tuple[float, float]:
    if hi <= lo:
        hi = lo + 1.0
    span = hi - lo
    return lo - span * pad, hi + span * pad


def _candles(cv: Canvas, bars: list[dict], x0: int, y0: int, x1: int, y1: int,
             lo: float, hi: float, slot: int = 0) -> tuple[int, int, float]:
    """Draw the bars and return (bar width, gap, price->y helper's span)."""
    n = len(bars)
    if not n:
        return 0, 0, 1.0
    span = hi - lo or 1.0
    inner = x1 - x0
    gap = max(1, slot // 5) if slot else max(1, inner // n // 5)
    bw = max(1, (inner // n) - gap)
    step = inner / n

    def py(p: float) -> float:
        return y1 - (p - lo) / span * (y1 - y0)

    for i, b in enumerate(bars):
        cx = x0 + int(i * step) + step / 2
        up = b["close"] >= b["open"]
        col = UP if up else DN
        cv.vline(int(cx), int(py(b["high"])), int(py(b["low"])), col)
        top, bot = py(max(b["open"], b["close"])), py(min(b["open"], b["close"]))
        cv.rect(int(cx - bw / 2), int(top), int(cx + bw / 2),
                max(int(bot), int(top) + 1), col)
    return bw, gap, span


def _axis(cv: Canvas, lo: float, hi: float, y0: int, y1: int,
          steps: int = 6) -> None:
    span = hi - lo or 1.0
    for i in range(steps + 1):
        p = lo + span * i / steps
        y = int(y1 - (p - lo) / span * (y1 - y0))
        cv.hline(y, PAD_L, cv.w - PAD_R, LINE, dash=6)
        cv.text(12, y - 7, f"{p:,.1f}", MUT, 2)


def _band(cv: Canvas, lo_p: float, hi_p: float, lo: float, hi: float,
          y0: int, y1: int, col: tuple[int, int, int],
          label: str = "", lcol: tuple[int, int, int] = TXT) -> None:
    span = hi - lo or 1.0

    def py(p: float) -> int:
        return int(y1 - (p - lo) / span * (y1 - y0))

    yt, yb = py(hi_p), py(lo_p)
    cv.rect(PAD_L, min(yt, yb), cv.w - PAD_R, max(yt, yb), col)
    if label:
        cv.text(PAD_L + 8, min(yt, yb) + 3, label, lcol, 2)


def _level_line(cv: Canvas, price: float, lo: float, hi: float, y0: int,
                y1: int, col: tuple[int, int, int], label: str = "") -> None:
    span = hi - lo or 1.0
    y = int(y1 - (price - lo) / span * (y1 - y0))
    if not (y0 <= y <= y1):
        return
    cv.hline(y, PAD_L, cv.w - PAD_R, col, dash=4)
    if label:
        cv.text(PAD_L + 8, y - 15, label, col, 2)


def _stack_labels(cv: Canvas, items: list[tuple[int, str, tuple[int, int, int]]],
                  x: int, y0: int, y1: int, step: int = 16) -> None:
    """Draw right-gutter labels without letting two of them overlap.

    Two levels four points apart land four pixels apart, and 14px-tall text then
    prints one label on top of the other -- unreadable exactly when the tape is
    tight, which is when the levels matter. Sorted top-down and pushed apart.
    """
    last = y0 - step
    for y, label, col in sorted(items, key=lambda it: it[0]):
        yy = min(max(y, last + step), y1 - 14)
        cv.text(x, yy, label, col, 2)
        last = yy


def _header(cv: Canvas, title: str, sub: str, right: str = "") -> None:
    cv.rect(0, 0, cv.w, PAD_T - 26, CARD)
    cv.text(PAD_L, 22, title, TXT, 3)
    cv.text(PAD_L, 54, sub, MUT, 2)
    if right:
        cv.text(cv.w - PAD_R - cv.text_w(right, 2), 54, right, GOLD, 2)


def _footer(cv: Canvas, lines: list[str]) -> None:
    y = cv.h - PAD_B + 14
    cv.rect(0, y - 12, cv.w, cv.h, CARD)
    for ln in lines[:2]:
        cv.text(PAD_L, y, ln, MUT, 2)
        y += 22


W, H = 1600, 1000


def _fmt(p: float) -> str:
    return f"{p:,.2f}"


def _zone_name(side: str, i: int) -> str:
    """The owner's own naming: SELL C is the nearest, then B, then A."""
    if side == "sell":
        return ["C", "B", "A"][i] if i < 3 else f"S{i + 1}"
    return str(i + 1)


def zones_chart(g: dict) -> bytes:
    """Picture 1 -- the hour's sell and buy zones, the nearest named first."""
    live = g["live"]
    res, sup = g["res"], g["sup"]
    sell, buy = g["sell"], g["buy"]
    liq_hi, liq_lo = g["liq_hi"], g["liq_lo"]
    m = g
    cv = Canvas(W, H)
    _header(cv, "1H ZONES - BUY / SELL", f"XAUUSD  {_fmt(live)}",
            m.get("clock", ""))

    marks = [live] + list(res) + list(sup) + [p for p, _ in sell] + \
            [p for p, _ in buy] + list(liq_hi) + list(liq_lo)
    lo, hi = _price_bounds(min(marks), max(marks))
    y0, y1 = PAD_T, H - PAD_B
    _axis(cv, lo, hi, y0, y1)
    half = zone_half(g["atr1h"])
    for p, touches in sell[:3]:
        _band(cv, p - half, p + half, lo, hi, y0, y1, RED_SOFT)
    for p, touches in buy[:3]:
        _band(cv, p - half, p + half, lo, hi, y0, y1, GREEN_SOFT)
    _candles(cv, g["b1h"], PAD_L, y0, cv.w - PAD_R, y1, lo, hi)
    for p, touches in sell[:3]:
        _level_line(cv, p, lo, hi, y0, y1, DN)
    for p, touches in buy[:3]:
        _level_line(cv, p, lo, hi, y0, y1, UP)

    # The names live in a column on the right, clear of the candles, so a label
    # can never hide the bar it describes.
    lx = cv.w - PAD_R + 6
    rows: list[tuple[float, str, tuple[int, int, int]]] = []
    for i, (p, touches) in enumerate(sell[:3]):
        rows.append((p, f"SELL {_zone_name('sell', i)} {_fmt(p)}", DN))
    for i, (p, touches) in enumerate(buy[:3]):
        rows.append((p, f"BUY {_zone_name('buy', i)} {_fmt(p)}", UP))
    span = hi - lo or 1.0
    _stack_labels(cv, [(int(y1 - (p - lo) / span * (y1 - y0)) - 7, label, col)
                       for p, label, col in rows], lx, y0, y1)

    # The live print is already in the header; here it only needs a line, so no
    # label sits on top of the candles it is supposed to be read against.
    _level_line(cv, live, lo, hi, y0, y1, GOLD)
    _footer(cv, [
        f"SELL {len(sell)}  BUY {len(buy)}  RES {len(res)}  SUP {len(sup)}",
        "levels from the desk engine - 1h pivots, clustered",
    ])
    return cv.png()


def zoom_chart(g: dict) -> bytes:
    """Picture 2 -- the 15m tape, the box, the break and the bounce."""
    live, b15, box = g["live"], g["b15"], g["box"]
    m = g
    cv = Canvas(W, H)
    _header(cv, "15M ZOOM - THE BOX AND THE BREAK", f"XAUUSD  {_fmt(live)}",
            m.get("clock", ""))

    view = b15[-64:] if len(b15) > 64 else b15
    marks = [live]
    for b in view:
        marks += [b["high"], b["low"]]
    if box:
        marks += [box["hi"], box["lo"]]
        if box.get("extreme"):
            marks.append(box["extreme"])
    lo, hi = _price_bounds(min(marks), max(marks))
    y0, y1 = PAD_T, H - PAD_B
    _axis(cv, lo, hi, y0, y1)
    _candles(cv, view, PAD_L, y0, cv.w - PAD_R, y1, lo, hi)

    if box:
        # The box is drawn on the SAME slice the candles came from, so its
        # edges line up with the bars that formed it.
        off = len(b15) - len(view)
        xs = max(0, box["start"] - off)
        xe = max(0, box["end"] - off)
        step = (cv.w - PAD_R - PAD_L) / max(1, len(view))
        bx0 = int(PAD_L + xs * step)
        bx1 = int(PAD_L + (xe + 1) * step)
        span = hi - lo or 1.0
        yt = int(y1 - (box["hi"] - lo) / span * (y1 - y0))
        yb = int(y1 - (box["lo"] - lo) / span * (y1 - y0))
        cv.frame(bx0, yt, bx1, yb, MUT)
        cv.text(bx0 + 6, yt + 6,
                f"BOX {box['bars']} BARS {box['width']:.1f} PTS", MUT, 2)
        brk = box.get("break")
        if brk:
            bi = max(0, brk["index"] - off)
            bxc = int(PAD_L + bi * step)
            col = DN if brk["dir"] == "down" else UP
            cv.vline(bxc, y0, y1, col, dash=3)
            x_vol = f"BREAK {brk['dir'].upper()}"
            if brk.get("volume_x"):
                x_vol += f" {brk['volume_x']:.1f}X VOL"
            cv.text(bxc + 6, y0 + 6, x_vol, col, 2)
        if box.get("extreme"):
            _level_line(cv, box["extreme"], lo, hi, y0, y1, GOLD,
                        f"EXTREME {_fmt(box['extreme'])}")

    # The two averages the owner quotes when he reads this frame.
    closes = [x["close"] for x in b15]
    for n, col in ((20, TEAL), (50, GOLD)):
        e = _ema(closes, n)
        if e is not None:
            _level_line(cv, e, lo, hi, y0, y1, col, f"EMA{n} {_fmt(e)}")

    _level_line(cv, live, lo, hi, y0, y1, GOLD, f"LIVE {_fmt(live)}")
    lines = ["15m candles, the tightest recent range, and the bar that left it"]
    if box and box.get("break") and box["break"].get("volume_x"):
        lines.insert(0, f"BOX {box['width']:.1f} PTS / {box['minutes']} MIN   "
                        f"BREAK {box['break']['volume_x']:.1f}X VOLUME")
    _footer(cv, lines)
    return cv.png()


def _ema(vals: list[float], n: int) -> float | None:
    if len(vals) < n:
        return None
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def plan_chart(g: dict) -> bytes:
    """Picture 3 -- the plan: entry, stop, and every rung of the ladder."""
    live, b15, p = g["live"], g["b15"], g["plan"]
    account = g["account"]
    m = g
    entry, stop = p["entry"], p["stop"]
    ladder = p.get("ladder") or [{"level": p["target"], "gain_usd": p["gain_usd"],
                                  "first": True, "why": "target"}]
    cv = Canvas(W, H)
    direction = "SHORT" if p["direction"] == "short" else "LONG"
    _header(cv, f"TRADE PLAN - {direction}", f"XAUUSD  {_fmt(live)}",
            m.get("clock", ""))

    view = b15[-56:] if len(b15) > 56 else b15
    marks = [live, entry, stop] + [r["level"] for r in ladder]
    for b in view:
        marks += [b["high"], b["low"]]
    lo, hi = _price_bounds(min(marks), max(marks), pad=0.06)
    y0, y1 = PAD_T, H - PAD_B
    _axis(cv, lo, hi, y0, y1)
    span = hi - lo or 1.0

    def py(price: float) -> int:
        return int(y1 - (price - lo) / span * (y1 - y0))

    cv.rect(PAD_L, py(max(entry, stop)), cv.w - PAD_R,
            py(min(entry, stop)), RED_SOFT)
    last = ladder[-1]["level"]
    if (last - entry) * (1 if p["direction"] == "long" else -1) > 0:
        cv.rect(PAD_L, py(max(entry, last)), cv.w - PAD_R,
                py(min(entry, last)), GREEN_SOFT)

    _candles(cv, view, PAD_L, y0, cv.w - PAD_R, y1, lo, hi)
    _level_line(cv, entry, lo, hi, y0, y1, GOLD, f"ENTRY {_fmt(entry)}")
    _level_line(cv, stop, lo, hi, y0, y1, DN, f"STOP {_fmt(stop)}")

    lx = cv.w - PAD_R + 6
    rung_rows: list[tuple[int, str, tuple[int, int, int]]] = []
    for i, r in enumerate(ladder):
        col = GOLD if r.get("first") else UP
        _level_line(cv, r["level"], lo, hi, y0, y1, col)
        tag = "T1" if r.get("first") else f"T{i + 1}"
        rung_rows.append((py(r["level"]) - 7, f"{tag} {_fmt(r['level'])}", col))
    _stack_labels(cv, rung_rows, lx, y0, y1)

    risk = p["risk_usd"]
    _footer(cv, [
        (f"RISK {_fmt(risk)} USD  {risk / account * 100:.2f}%   "
         f"STOP {p['risk_pts']:.2f} PTS   RR {p['rr']:.2f}"),
        (f"REWARD {_fmt(p['gain_usd'])} USD   "
         f"LADDER {len(ladder)} RUNGS"),
    ])
    return cv.png()


# ========================================================================
# the read the pictures are drawn from -- one gather, three views
# ========================================================================
def gather(m: dict | None = None) -> dict:
    """Everything the three pictures need, read ONCE through the engine.

    Every level comes from `bot`'s own functions, so a picture cannot disagree
    with a card: `_levels` for the pivots, `_zones` for the clusters,
    `_liquidity` for the stop pools, `box_read` for the range, `plan_check` for
    the trade. This function adds no rule of its own.
    """
    import bot

    m = m or bot.read_market()
    live = m["live"]
    res, sup = bot._levels(live) if live > 0 else ([], [])
    sell, buy = bot._zones(live) if live > 0 else ([], [])
    liq_hi, liq_lo = bot._liquidity(live) if live > 0 else ([], [])

    b15 = bot.bars("15m", 300)
    b1h = bot.bars("1h", 300)
    atr15 = bot.atr(b15, 14)
    box = bot.box_read(b15, atr15)

    pc = bot.plan_check(m)
    return {
        "m": m,
        "live": live,
        "res": res, "sup": sup,
        "sell": sell, "buy": buy,
        "liq_hi": liq_hi, "liq_lo": liq_lo,
        "b15": b15, "b1h": b1h,
        "box": box,
        "atr1h": bot.atr(b1h, 14),
        "plan": pc.get("plan"),
        "no_trade": (pc.get("detail") or "") if not pc.get("plan") else "",
        "clock": bot._clock(datetime.now(UTC)),
        "account": bot.ACCOUNT_USD,
    }


def build(g: dict) -> list[dict]:
    """The three pictures, in the owner's order, each with its caption.

    The captions are Arabic -- that is what he reads -- and they carry the same
    numbers the picture shows, so a phone that scales the image down still
    reads the plan.
    """
    out: list[dict] = [{
        "name": "1_zones_1h.png",
        "png": zones_chart(g),
        "caption": _cap_zones(g),
    }, {
        "name": "2_zoom_15m.png",
        "png": zoom_chart(g),
        "caption": _cap_zoom(g),
    }]
    if g["plan"]:
        out.append({
            "name": "3_trade_plan.png",
            "png": plan_chart(g),
            "caption": _cap_plan(g, g["plan"]),
        })
    return out


def zone_half(atr1h: float | None) -> float:
    """Half the drawn height of a zone band -- one number for picture and caption."""
    return max(2.0, (atr1h or 4.0) * 0.35)


def _cap_zones(g: dict) -> str:
    half = zone_half(g["atr1h"])
    lines = ["1️⃣ <b>شارت الساعة — مناطق البيع والشراء</b>", ""]
    for i, (price, touches) in enumerate(g["sell"][:3]):
        lines.append(f"🔴 <b>SELL {_zone_name('sell', i)}</b> "
                     f"{price - half:,.0f}-{price + half:,.0f} · {touches} لمسة")
    if g["sell"]:
        lines.append("")
    for i, (price, touches) in enumerate(g["buy"][:3]):
        lines.append(f"🟢 <b>BUY {_zone_name('buy', i)}</b> "
                     f"{price - half:,.0f}-{price + half:,.0f} · {touches} لمسة")
    lines += ["", f"السعر هلّق <b>{g['live']:,.2f}</b> · {g['clock']}"]
    return "\n".join(lines)


def _cap_zoom(g: dict) -> str:
    box = g["box"]
    lines = ["2️⃣ <b>زوم ١٥ دقيقة — الصندوق والكسر</b>", ""]
    if not box:
        lines.append("ما في صندوق واضح على الفريم هلق — السوق مفتوح الحركة.")
    else:
        lines.append(f"⭐ السعر كان محصور {box['minutes'] // 60} ساعة "
                     f"و{box['minutes'] % 60} دقيقة بصندوق "
                     f"<b>{box['width']:.2f} نقطة</b>")
        brk = box.get("break")
        if brk:
            side = "لتحت" if brk["dir"] == "down" else "لفوق"
            vol = f" بحجم <b>{brk['volume_x']:.0f} أضعاف</b>" if brk.get("volume_x") else ""
            lines.append(f"⭐ كسر {side}{vol}")
            if box.get("extreme"):
                lines.append(f"⭐ وصل لـ<b>{box['extreme']:,.2f}</b> "
                             f"وارتد <b>{box['bounce']:.0f} نقطة</b>")
        else:
            lines.append("⭐ الصندوق لسا ما انكسر")
    return "\n".join(lines)


def _cap_plan(g: dict, p: dict) -> str:
    side = "بيع" if p["direction"] == "short" else "شراء"
    lines = ["3️⃣ <b>خطة الصفقة الكاملة</b>", "",
             (f"{'🔴' if p['direction'] == 'short' else '🟢'} "
              f"<b>{side} من {p['entry']:,.2f}</b>"),
             f"🛑 وقف <b>{p['stop']:,.2f}</b> ({p['risk_pts']:.2f} نقطة)",
             (f"💰 مخاطرة <b>{p['risk_usd']:.2f}$</b> = "
              f"{p['risk_usd'] / g['account'] * 100:.2f}% من الحساب"), "",
             "<b>الأهداف:</b>"]
    for i, r in enumerate(p.get("ladder") or [], 1):
        mark = " ⭐" if r.get("first") else ""
        lines.append(f"T{i} · {r['level']:,.2f} · +{r['gain_usd']:.2f}${mark}")
    return "\n".join(lines)
