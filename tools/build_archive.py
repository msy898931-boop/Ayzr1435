"""Pack the whole project into one downloadable zip.

What goes in, and why it is more than `git archive`:

  * every tracked file (source, tests, docs, html, render.yaml, ...)
  * `.git/` itself, so the full commit history travels with the archive
  * `data/` -- the journal and the sticky-level pool, which .gitignore keeps
    out of the repo precisely because they are runtime state
  * `candle_data/` -- the live feed's history for XAUUSD/XAGUSD/BTCUSD
  * `backtest/duka_2026*.json` -- a full year of gold minute bars, gitignored
    as "large regenerable", which is exactly what makes it expensive to lose

What stays out: caches (__pycache__, .mypy_cache, .ruff_cache) and anything
matching the secret patterns in .gitignore (.tg_token, token.txt, *.log).
The archive is meant to be handed over, so a credential must never ride along.

    python3 tools/build_archive.py [out.zip]
"""
from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {"__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
SKIP_FILES = {".tg_token", "token.txt", "render-backup.json"}
SKIP_SUFFIXES = (".pyc", ".log")

# These are gitignored but belong in a handover: they are the data the code
# needs and cannot cheaply rebuild.
FORCE_INCLUDE_DIRS = {"data", "candle_data"}


def _skip(rel: Path) -> bool:
    parts = set(rel.parts)
    if parts & SKIP_DIRS:
        return True
    if rel.name in SKIP_FILES:
        return True
    return rel.name.endswith(SKIP_SUFFIXES)


def collect() -> list[Path]:
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        d = Path(dirpath)
        rel_dir = d.relative_to(ROOT)
        # Prune caches in place so os.walk never descends into them.
        dirnames[:] = [x for x in dirnames if x not in SKIP_DIRS]
        for name in filenames:
            rel = rel_dir / name if rel_dir.parts else Path(name)
            if _skip(rel):
                continue
            out.append(rel)
    return sorted(out)


def main(dest: str = "") -> int:
    if not dest:
        dest = str(ROOT.parent / "Ayzr1435-full.zip")
    files = collect()
    total_bytes = sum((ROOT / f).stat().st_size for f in files
                      if (ROOT / f).is_file())
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for rel in files:
            p = ROOT / rel
            if not p.is_file():
                continue
            z.write(p, arcname=str(Path("Ayzr1435") / rel))
    size = os.path.getsize(dest)
    print(f"files : {len(files)}")
    print(f"raw   : {total_bytes / 1e6:.1f} MB")
    print(f"zip   : {size / 1e6:.1f} MB  ->  {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
