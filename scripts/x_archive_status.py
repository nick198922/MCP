"""Print sha256 and month coverage of the local X archives (local files only, no network).

Usage: uv run python scripts/x_archive_status.py ~/private/library/courses [handle ...]
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

HANDLES = ("Trader_XO", "KillaXBT", "btc_charlie", "docXBT")


def file_line(path: Path) -> str:
    try:
        raw = path.read_bytes()
        return f"{path.name} sha {hashlib.sha256(raw).hexdigest()[:12]} mtime {path.stat().st_mtime:.0f}"
    except OSError as e:
        return f"{path.name} ERR {e}"


def month_counts(items: object) -> Counter:
    """Tweets per YYYY-MM from a list (or dict of values) of tweet dicts."""
    if isinstance(items, dict):
        items = list(items.values())
    months: Counter = Counter()
    for t in items if isinstance(items, list) else []:
        if isinstance(t, dict):
            months[str(t.get("created_at") or t.get("date") or "")[:7]] += 1
    return months


def report(base: Path, handle: str) -> list[str]:
    d = base / f"x-{handle}"
    lines = [" | ".join([handle, file_line(d / "tweets.json"), file_line(d / "state.json")])]
    try:
        state = json.loads((d / "state.json").read_text())
        done = state.get("done_months") or []
        lines.append(f"  done_months: {len(done)} {sorted(done)[-3:] if done else None}")
    except (OSError, ValueError, AttributeError) as e:
        lines.append(f"  state ERR {e}")
    try:
        items = json.loads((d / "tweets.json").read_text())
        n = len(items) if isinstance(items, (list, dict)) else 0
        lines.append(f"  tweets: {n} last months: {sorted(month_counts(items).items())[-4:]}")
    except (OSError, ValueError) as e:
        lines.append(f"  tweets ERR {e}")
    return lines


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("base", type=Path, help="directory holding x-<handle>/ archives")
    ap.add_argument("handles", nargs="*", default=list(HANDLES))
    args = ap.parse_args()
    for h in args.handles:
        print("\n".join(report(args.base, h)))


if __name__ == "__main__":
    main()
