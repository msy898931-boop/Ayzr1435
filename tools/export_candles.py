"""Export the full candle history the desk can actually read.

The bot never stores candles: `bars()` pulls them from the live feed on every
read, and the feed caps each request at ~169 bars per timeframe. This script
walks every symbol x timeframe the desk trades, pulls the maximum the feed will
give, and writes one JSON per symbol so the archive carries real tape and not
just the code that reads it.

    python3 tools/export_candles.py [outdir]
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BIQUOTE = "https://biquote.io"
UA = "Mozilla/5.0 (AyzrDesk/1.0)"
FRAMES = ("1d", "4h", "1h", "30m", "15m", "5m")
SYMBOLS = ("XAUUSD", "XAGUSD", "BTCUSD")
LIMITS = (5000, 1000, 300, 200)


def _get(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _max_bars(sym: str, tf: str) -> list[dict]:
    """Ask for more than the feed will give; keep whatever comes back."""
    for lim in LIMITS:
        try:
            d = _get(f"{BIQUOTE}/api/{sym}/ohlc?interval={tf}&limit={lim}")
            got = d.get("bars") or []
            if got:
                return sorted(got, key=lambda x: x["openTime"])
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
            time.sleep(1.0)
    return []


def main(outdir: str = "candle_data") -> int:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"source": BIQUOTE, "frames": list(FRAMES), "symbols": {}}
    total = 0
    for sym in SYMBOLS:
        sym_data: dict[str, list[dict]] = {}
        try:
            quote = _get(f"{BIQUOTE}/api/{sym}")
        except Exception:  # noqa: BLE001 - a dead quote must not kill the export
            quote = {}
        for tf in FRAMES:
            b = _max_bars(sym, tf)
            sym_data[tf] = b
            total += len(b)
            print(f"  {sym:8} {tf:4} {len(b):4} bars", flush=True)
        span = {}
        for tf, b in sym_data.items():
            if b:
                span[tf] = {"first": b[0]["openTime"], "last": b[-1]["openTime"]}
        manifest["symbols"][sym] = {
            "bars": {tf: len(b) for tf, b in sym_data.items()},
            "span": span,
        }
        (out / f"{sym}.json").write_text(json.dumps(
            {"symbol": sym, "quote": quote, "frames": sym_data},
            separators=(",", ":")), encoding="utf-8")
        print(f"  -> {sym}.json written", flush=True)
    (out / "MANIFEST.json").write_text(json.dumps(manifest, indent=2),
                                       encoding="utf-8")
    print(f"\ntotal bars: {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
