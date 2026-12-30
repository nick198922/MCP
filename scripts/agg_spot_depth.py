"""Our own aggregated spot depth, per UTC minute: bids minus asks within +-0.5 / 1 / 2 % of the mid in USD, summed over
the spot venues of ``book_depth_minute`` (IDEA-20261219-savage-system item 17; in place of CoinGlass after 08.01.2027).

    uv run python scripts/agg_spot_depth.py [--base BTC] [--start 2026-12-30T00:00] [--end ...] [--venues binance,...]
        [--cut narrow|drop|visible] [--db /var/lib/tradedesk-mcp/tradedesk.sqlite] --out /tmp/agg_btc.csv

Reads the store READ-ONLY (``mode=ro``: no migration, no write, no network). Default window: the last 24 h. ``--out``
ending in ``.json`` writes a JSON list, anything else CSV (venue lists joined by '+'). The numbers and their limits
(USD = coins x mid, bands cut where a venue's book does not reach them, ``--cut``) are described in
analytics/agg_spot_depth.py;
the CSV keeps ``cut_*`` so a reader can see which venues were only partly visible in each minute.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common_helpers import connect_ro  # noqa: E402

from tradedesk.analytics import agg_spot_depth as asd  # noqa: E402

DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
COLS = ("venue", "symbol", "ts", "mid", "bid_05", "bid_1", "bid_2", "ask_05", "ask_1", "ask_2", "bid_view", "ask_view")


def parse_ts(s: str) -> int:
    """ISO time (UTC when no zone) -> unix s."""
    d = datetime.fromisoformat(s)
    return int((d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp())


def load_rows(con: Any, start: int, end: int, venues: list[str]) -> list[dict[str, Any]]:
    """``book_depth_minute`` rows of ``venues`` with ts in [start, end), every symbol (the base is filtered later)."""
    marks = ",".join("?" * len(venues))
    q = f"SELECT {', '.join(COLS)} FROM book_depth_minute WHERE venue IN ({marks}) AND ts >= ? AND ts < ? ORDER BY ts"  # noqa: S608
    return [dict(zip(COLS, r, strict=True)) for r in con.execute(q, (*venues, start, end))]


def series(db: str, base: str, start: int, end: int, venues: list[str], *, cut: str, now: int) -> list[dict[str, Any]]:
    con = connect_ro(db, timeout=30)
    try:
        rows = load_rows(con, start, end, venues)
    finally:
        con.close()
    return asd.aggregate(rows, now=now, base=base, venues=venues, cut=cut)


def write(out: Path, data: list[dict[str, Any]]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix == ".json":
        out.write_text(json.dumps(data, separators=(",", ":")) + "\n")
        return
    keys = list(data[0]) if data else ["ts"]
    with out.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(keys)
        for row in data:
            w.writerow(["+".join(v) if isinstance(v, list) else ("" if v is None else v) for v in (row.get(k) for k in keys)])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--base", default="BTC")
    p.add_argument("--start", help="ISO, UTC by default (default: --end minus 24 h)")
    p.add_argument("--end", help="ISO, UTC by default (default: now)")
    p.add_argument("--venues", default=",".join(asd.SPOT_VENUES), help="stored venue ids (binance = spot)")
    p.add_argument(
        "--cut",
        choices=asd.CUT_MODES,
        default="narrow",
        help="a venue whose book does not reach a band: narrow = its widest band both sides reach (default), drop = left out,"
        " visible = what each side shows (skews the delta)",
    )
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args(argv)
    now = int(time.time())
    end = parse_ts(a.end) if a.end else now
    start = parse_ts(a.start) if a.start else end - 86_400
    venues = [v.strip() for v in a.venues.split(",") if v.strip()]
    data = series(a.db, a.base, start, end, venues, cut=a.cut, now=now)
    write(a.out, data)
    seen = sorted({v for r in data for v in r["venues"]})
    print(f"{len(data)} minutes of {a.base}, venues seen: {', '.join(seen) or 'none'} -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
