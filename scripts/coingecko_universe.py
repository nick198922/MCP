"""CoinGecko history loader for the quant: top-N universe, BTC/ETH dominance and one coin's supply on a date.

    uv run python scripts/coingecko_universe.py --date 2024-01-01 [--top 20] [--coin ID] [--daily]
        [--dir ~/private/data/coingecko] [--db /var/lib/tradedesk-mcp/tradedesk.sqlite]

Reads (all read-only, no network):
- ``<dir>/weekly.csv`` (``id,date,mcap_usd,price_usd,volume_usd``, Monday 00:00 UTC points, ``_global`` = total market
  cap) or, with ``--daily``, ``<dir>/daily.csv`` (``id,date,mcap_usd,price_usd``, perp universe only, since 2019);
- ``<dir>/perp_universe.csv`` (``base,cg_id,venue,mapping``; only ``price_ok*`` mappings are kept);
- the collector's ``supply_snapshot`` / ``global_snapshot`` (``--db``, opened with ``mode=ro``), which continue the
  pull: their ``market_cap`` / ``price`` / ``total_market_cap`` extend the ranking, ``circulating_supply`` the supply
  series, ``btc_dominance`` / ``eth_dominance`` the dominance. A snapshot taken during UTC day D (usually 22:20-23:20)
  is the point of D+1 (known by 00:00 D+1, like a history point dated D+1), so rows of days 2026-11-01 .. date-1 are
  read and the snapshot of 2026-11-01 is the point of ``SNAPSHOT_FROM`` (2026-11-02); today's partial row never counts
  for today. With ``--daily`` the collector adds only coins present in ``daily.csv`` (the perp coins), so the universe
  does not change composition at the seam.

The logic, the seam included, is in ``tradedesk.analytics.coingecko_universe`` (``merge_series``; pure, tested on
synthetic series); this script only parses and prints.

FORMAT UNVERIFIED AGAINST REAL FILES: the column layout is taken from ``~/private/data/coingecko/README.md``
(2026-11-02); the CSV files themselves were not opened when this was written (licensed data, agents do not read it).
Assumed: a header row with those names, ``date`` as ``YYYY-MM-DD`` (a longer ISO timestamp is cut to its first 10
characters), plain decimal numbers in USD with an empty cell for a missing value. The README also says values are stored
as log steps of 0.01 % and decoded by ``dt_store.py build`` / ``daily_store.py build``; this reader assumes the CSVs are
the decoded output. Rows that do not parse are counted and reported, not fatal. Check the first run's counts.

Caveats (README): survivorship outside the perp coins (the top-1000 list is the one of 2026-11-02); CoinGecko revises
supply retroactively, so ``mcap / price`` supply before 2026-11-02 is lookahead-prone, and so is the ranking itself
(historical mcap = price x that supply); a point at D 00:00 UTC is about the exchange close of D-1. Stablecoins and
wrapped / liquid-staking tokens are ranked like any coin (``universe_at(exclude=...)`` drops given ids).
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import date, timedelta
from pathlib import Path

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)

from tradedesk.analytics import coingecko_universe as cu

DEFAULT_DIR = Path.home() / "private" / "data" / "coingecko"
DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"


def _num(s: str | None) -> float | None:
    s = (s or "").strip()
    if not s:
        return None
    return float(s)


def read_points(path: Path) -> tuple[list[cu.CapPoint], int]:
    """CapPoints of weekly.csv / daily.csv and the number of rows that did not parse."""
    out, bad = [], 0
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            try:
                out.append(
                    cu.CapPoint(row["id"], date.fromisoformat(row["date"][:10]), _num(row.get("mcap_usd")), _num(row.get("price_usd")))
                )
            except (KeyError, TypeError, ValueError):
                bad += 1
    return out, bad


def read_perp_map(path: Path) -> tuple[list[cu.PerpMapRow], int]:
    """perp_universe.csv rows and the number of rows that did not parse (a short row, an empty base / id / mapping)."""
    out, bad = [], 0
    with path.open(newline="") as f:
        for r in csv.DictReader(f):
            row = cu.PerpMapRow(r.get("base"), r.get("cg_id"), r.get("venue"), r.get("mapping"))
            if not row.base or not row.cg_id or not row.mapping:
                bad += 1
                continue
            out.append(row)
    return out, bad


def read_snapshots(db: str, on: date) -> tuple[list[cu.CollectorRow], str | None]:
    """Collector rows (``supply_snapshot`` and ``global_snapshot``) of UTC days SNAPSHOT_FROM-1 .. on-1, i.e. the ones
    whose point day (``snapshot_point_day``) can fall in SNAPSHOT_FROM .. on. Returns a reason instead of raising when
    the store is missing or unreadable."""
    con, why = cmn.open_ro(Path(db))
    if con is None:
        return [], why
    lo, hi = (cu.SNAPSHOT_FROM - timedelta(days=1)).isoformat(), (on - timedelta(days=1)).isoformat()
    try:
        rows: list[cu.CollectorRow] = []
        if cmn.has_table(con, "supply_snapshot"):
            q = "SELECT coin_id, ts, market_cap, price, circulating_supply FROM supply_snapshot WHERE day >= ? AND day <= ?"
            for cid, ts, mcap, price, circ in con.execute(q, (lo, hi)):
                rows.append(cu.CollectorRow(cid, int(ts), mcap, price, circulating_supply=circ))
        if cmn.has_table(con, "global_snapshot"):
            q = "SELECT ts, total_market_cap, btc_dominance, eth_dominance FROM global_snapshot WHERE day >= ? AND day <= ?"
            for ts, total, btc, eth in con.execute(q, (lo, hi)):
                rows.append(cu.CollectorRow(cu.GLOBAL_ID, int(ts), total, total, btc_dominance=btc, eth_dominance=eth))
        return rows, None
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", required=True, help="UTC day YYYY-MM-DD; only data with day <= it is used")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--coin", help="CoinGecko id: print its supply on the date and the last points before it")
    ap.add_argument("--daily", action="store_true", help="rank on daily.csv (perp universe only) instead of weekly.csv")
    ap.add_argument("--max-age-days", type=int, default=None, help="staleness limit (default 7 weekly, 2 daily)")
    ap.add_argument("--dir", default=str(DEFAULT_DIR))
    ap.add_argument("--db", default=DEFAULT_DB)
    a = ap.parse_args()
    on = date.fromisoformat(a.date)
    if a.top < 1:
        ap.error("--top must be >= 1")
    max_age = a.max_age_days if a.max_age_days is not None else (2 if a.daily else 7)
    root = Path(a.dir).expanduser()

    hist_path = root / ("daily.csv" if a.daily else "weekly.csv")
    hist, bad = read_points(hist_path)
    print(f"{hist_path.name}: {len(hist)} rows, {bad} unparsed")
    snap_rows, why = read_snapshots(a.db, on)
    if why:
        print(f"collector store {a.db}: {why} (no continuation after {cu.SNAPSHOT_FROM})")
    # History before the cutover, the collector (by point day = snapshot day + 1) from it on; --daily: daily.csv coins only.
    merged = cu.merge_series(hist, snap_rows, only_ids={p.coin_id for p in hist} if a.daily else None)
    series, snap_glob = merged.series, merged.global_snaps
    if not why:
        n_caps = sum(len(v) for v in merged.supply.values())
        print(
            f"collector points {cu.SNAPSHOT_FROM}..{on}: {len(snap_rows)} rows read, {n_caps} coin points kept, {len(snap_glob)} global days"
        )

    perp_path = root / "perp_universe.csv"
    if perp_path.exists():
        perp_rows, perp_bad = read_perp_map(perp_path)
        print(f"perp map: {len(cu.perp_id_map(perp_rows))} price-checked bases, {perp_bad} unparsed rows")

    print(f"\ntop {a.top} by market cap on {on} (max age {max_age} d):")
    for r in cu.universe_at(series, on, a.top, max_age_days=max_age):
        print(f"{r.rank:>4}  {r.coin_id:<32} {r.day}  mcap {r.mcap_usd:>18,.0f}  price {r.price_usd:.6g}")

    dom = cu.dominance_at(series, snap_glob, on, max_age_days=max_age)
    if dom is None:
        print("\ndominance: no data within the age limit")
    else:
        fmt = lambda x: "n/a" if x is None else f"{x:.4f}"  # noqa: E731
        print(f"\ndominance on {dom.day} ({dom.source}): BTC {fmt(dom.btc)}  ETH {fmt(dom.eth)}")

    if a.coin:
        sup = cu.supply_series(series.get(a.coin, ()), merged.supply.get(a.coin, ()))
        upto = [p for p in sup if p.day <= on]
        at = cu.supply_at(sup, on, max_age_days=max_age)
        print(
            f"\nsupply of {a.coin}: {len(upto)} points up to {on}; on the date: {'n/a' if at is None else f'{at.supply:,.0f} ({at.day}, {at.source})'}"
        )
        for p in upto[-5:]:
            print(f"  {p.day}  {p.supply:>22,.0f}  {p.source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
