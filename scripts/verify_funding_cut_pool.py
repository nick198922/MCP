"""Funding-interval cuts pooled over Binance + Bybit: power check (profit-search item 2, redo-4, 26.12).

Idea card: docs/ideas/IDEA-20261025-funding-interval-cut-stress.md (step 0 on Binance alone: MDE 9.03 pp > 3.5, so
``inconclusive``; means were never computed). This script adds Bybit USDT linear perps (live and delisted) and counts
events BEFORE any price is read:

    fetch   Bybit v5 funding history per symbol -> <cache>/bybit_funding/<SYM>.json {"rows": [[t_ms, rate], ...]}
            (symbol list = public.bybit.com/trading/ folders, delisted included; TradFi tokens dropped)
    count   events with the card's detector (interval inferred from settlement gaps), dedup and listing filter,
            groups H1/H2/H3a/H3b, overlap with the Binance step-0 events (same asset within 3 days = one episode),
            and the projected MDE of the registered gate from the event count only. No prices, no returns.

    uv run python scripts/verify_funding_cut_pool.py fetch --cache-dir ~/.cache/tradedesk-agents/funding_cut_pool
    uv run python scripts/verify_funding_cut_pool.py count --cache-dir ~/.cache/tradedesk-agents/funding_cut_pool
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import common_helpers as cmn  # noqa: E402

from tradedesk.analytics.funding_interval_cut import (  # noqa: E402
    DAY_MS,
    HOUR_MS,
    STANDARD_INTERVALS_H,
    classify,
    cross_venue_duplicate,
    dedup_changes,
    detect_interval_changes,
    infer_interval_rows,
    iso_week,
)
from tradedesk.analytics.funding_spread import normalize_asset  # noqa: E402
from tradedesk.analytics.post_listing_midage import is_tradfi_base  # noqa: E402
from tradedesk.core.errors import ProviderError  # noqa: E402

START_MS = int(datetime(2021, 10, 1, tzinfo=UTC).timestamp() * 1000)  # same window start as the Binance step 0
END_MS = int(datetime(2026, 12, 25, tzinfo=UTC).timestamp() * 1000)  # fixed data end of this redo
BIN_END_MS = int(datetime(2026, 10, 1, tzinfo=UTC).timestamp() * 1000)  # end of the Binance step-0 archive window
PAGE = 200
PERMANENT = {"data_unavailable", "bad_request", "not_found", "config", "bad_symbol"}
STEP0 = Path("~/.cache/tradedesk-agents/funding_interval_cut/step0.json")
# Gate inputs taken from the Binance step 0 (step0.json, groups.H1): SD of the registered difference d and the share of
# H1 events with >= 3 drawdown-matched controls; the week design effect. Used only for the projection.
SD_D72, CTRL_SHARE, DEFF_WEEK, GATE_PP = 0.298162, 87 / 208, 1.0177, 0.035
SD_NOCTRL = 0.406017  # step 0 sensitivity "all H1, trade vs zero"


def ymd(t_ms: int) -> str:
    return datetime.fromtimestamp(t_ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def write_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


async def fetch_symbol(rt: Any, sym: str) -> dict[str, Any]:
    """All funding settlements of ``sym`` in [START_MS, END_MS), walking backward from END_MS (Bybit returns the newest
    ``limit`` rows of the window); stops on an empty page."""
    rows: dict[int, float] = {}
    end, pages = END_MS - 1, 0
    while end > START_MS:
        f = await rt.exchanges.public_get(
            "bybit",
            "publicGetV5MarketFundingHistory",
            {"category": "linear", "symbol": sym, "startTime": START_MS, "endTime": end, "limit": PAGE},
        )
        pages += 1
        lst = ((f.data or {}).get("result") or {}).get("list") or []
        ts = [int(r["fundingRateTimestamp"]) for r in lst]
        for r in lst:
            rows[int(r["fundingRateTimestamp"])] = float(r["fundingRate"])
        if not ts or min(ts) >= end + 1:
            break
        end = min(ts) - 1
        if pages > 400:
            raise RuntimeError(f"{sym}: more than 400 pages")
    return {"rows": sorted([t, r] for t, r in rows.items()), "pages": pages}


async def stage_fetch(rt: Any, cache: Path, sample: int | None, workers: int) -> None:
    lst_path = cache / "bybit_symbols.json"
    if lst_path.exists():
        syms = json.loads(lst_path.read_text())
    else:
        syms = (await rt.bybit_public.trading_symbols()).data
        write_atomic(lst_path, syms)
    syms = [s for s in syms if not is_tradfi_base(s[: -len("USDT")])]
    if sample:
        syms = syms[:sample]
    todo = [s for s in syms if not (cache / "bybit_funding" / f"{s}.json").exists()]
    print(f"symbols {len(syms)} (TradFi dropped), to fetch {len(todo)}", flush=True)
    t0, done, fails, pages = time.time(), 0, Counter(), 0
    sem = asyncio.Semaphore(workers)

    async def one(s: str) -> None:
        nonlocal done, pages
        async with sem:
            try:
                rec = await fetch_symbol(rt, s)
            except ProviderError as e:
                if e.reason in PERMANENT:
                    rec = {"rows": [], "error": e.reason}
                else:
                    fails[e.reason] += 1
                    return
            except RuntimeError as e:  # page cap: record it on the symbol instead of failing the whole gather
                rec = {"rows": [], "error": str(e)}
            write_atomic(cache / "bybit_funding" / f"{s}.json", rec)
            done += 1
            pages += rec.get("pages", 0)
            if done % 50 == 0:
                el = time.time() - t0
                eta = el / done * (len(todo) - done)
                print(f"  {done}/{len(todo)} symbols, {pages} pages, {el:.0f}s, eta {eta:.0f}s, rss {cmn.rss_mb():.0f} MB", flush=True)

    await asyncio.gather(*(one(s) for s in todo))
    print(f"fetch done: {done} written, failures {dict(fails)}, {time.time() - t0:.0f}s, rss {cmn.rss_mb():.0f} MB", flush=True)


def bybit_events(cache: Path) -> tuple[list[dict], Counter, Counter]:
    events: list[dict] = []
    stats: Counter = Counter()
    trans: Counter = Counter()
    d = cache / "bybit_funding"
    for f in sorted(os.listdir(d)):
        if not f.endswith(".json"):
            continue
        rec = json.loads((d / f).read_text())
        rows = rec.get("rows") or []
        stats["symbols"] += 1
        if rec.get("error"):
            stats[f"error {rec['error']}"] += 1
        if not rows:
            stats["empty"] += 1
            continue
        stats["rows"] += len(rows)
        inf = infer_interval_rows(rows)
        stats["gap rows (interval 0)"] += sum(1 for r in inf[1:] if r[1] == 0.0)
        stats["odd short gap rows (non-standard gap < 8.25 h)"] += sum(
            1
            for a, b in zip(rows, rows[1:], strict=False)
            if int(b[0]) != int(a[0])
            and not any(abs((b[0] - a[0]) / HOUR_MS - h) <= 0.25 for h in STANDARD_INTERVALS_H)
            and (b[0] - a[0]) / HOUR_MS < max(STANDARD_INTERVALS_H) + 0.25
        )
        ch = detect_interval_changes(inf)
        for c in ch:
            stats[f"raw {c.kind}"] += 1
            if c.kind == "cut":
                trans[(c.h_prev, c.h_new)] += 1
        first = int(rows[0][0])
        listing = None if first < START_MS + DAY_MS else first
        sym = f[:-5]
        asset = normalize_asset(sym[: -len("USDT")], "bybit")[0]
        for c in dedup_changes(ch, first_row_ms=listing):
            events.append(
                {"venue": "bybit", "sym": sym, "asset": asset, "group": classify(c), "t_known": c.t_known, "rate": c.trigger_rate}
            )
    return events, stats, trans


def stage_count(cache: Path, step0: Path) -> None:
    t0 = time.time()
    ev, stats, trans = bybit_events(cache)
    print(f"bybit: {dict(stats)}; {time.time() - t0:.0f}s, rss {cmn.rss_mb():.0f} MB")
    print(f"bybit raw cut transitions: {dict(sorted(trans.items()))}")
    print(f"bybit after dedup/listing: {dict(sorted(Counter(e['group'] for e in ev).items()))}")
    b0 = json.loads(step0.expanduser().read_text())["events"]
    bin_h1 = [e for e in b0 if e["group"] == "H1"]
    bin_by_asset: dict[str, list[int]] = defaultdict(list)
    for e in bin_h1:
        bin_by_asset[normalize_asset(e["sym"][: -len("USDT")], "binance")[0]].append(int(e["t_known"]))
    bin_assets = {normalize_asset(e["sym"][: -len("USDT")], "binance")[0] for e in b0}
    h1 = [e for e in ev if e["group"] == "H1"]
    dup = [e for e in h1 if cross_venue_duplicate(e["t_known"], e["asset"], bin_by_asset)]
    new = [e for e in h1 if not cross_venue_duplicate(e["t_known"], e["asset"], bin_by_asset)]
    print(f"bybit H1 {len(h1)}: same asset within 3 d of a Binance H1 {len(dup)}, new episodes {len(new)}")
    print(
        "  new episodes on assets with at least one Binance step-0 event (not the whole Binance universe): "
        f"{sum(1 for e in new if e['asset'] in bin_assets)}"
    )
    print(f"  new episodes inside the Binance step-0 window (< 2026-10-01): {sum(1 for e in new if e['t_known'] < BIN_END_MS)}")
    full = 2.8 * SD_D72 * math.sqrt(DEFF_WEEK / (len(bin_h1) + len(new)))
    print(f"  upper bound: even if EVERY pooled H1 event had >= 3 controls, MDE ~ {full * 100:.2f} pp")
    by_year = Counter(ymd(e["t_known"])[:4] for e in new)
    print("  bybit new H1 by year: " + ", ".join(f"{y} {n}" for y, n in sorted(by_year.items())))
    ar = sorted(abs(e["rate"]) for e in new)
    if ar:
        q = [ar[int(p * (len(ar) - 1))] for p in (0.1, 0.5, 0.9)]
        print("  |trigger rate| p10/50/90: " + " ".join(f"{x:.4%}" for x in q))
    pooled = len(bin_h1) + len(new)
    weeks = Counter(iso_week(e["t_known"]) for e in new) + Counter(iso_week(int(e["t_known"])) for e in bin_h1)
    days = {e["t_known"] // DAY_MS for e in new} | {int(e["t_known"]) // DAY_MS for e in bin_h1}
    print(
        f"pooled H1 (Binance {len(bin_h1)} + Bybit new {len(new)}) = {pooled}; ISO weeks {len(weeks)}, days {len(days)}, max per week {max(weeks.values())}"
    )
    n_ctrl = pooled * CTRL_SHARE
    mde_c = 2.8 * SD_D72 * math.sqrt(DEFF_WEEK / n_ctrl)
    mde_n = 2.8 * SD_NOCTRL / math.sqrt(pooled)
    print(
        f"projection (step-0 SD and control share, no new SD): n_ctrl ~ {n_ctrl:.0f}, MDE(registered, with control) ~ {mde_c * 100:.2f} pp"
    )
    print(
        f"  trade vs zero (no control) ~ {mde_n * 100:.2f} pp; gate {GATE_PP * 100:.1f} pp; need n_ctrl >= {(2.8 * SD_D72 / GATE_PP) ** 2 * DEFF_WEEK:.0f}"
    )
    out = cache / "count.json"
    write_atomic(out, {"bybit_stats": dict(stats), "bybit_events": ev, "pooled_h1": pooled, "mde_proj": mde_c})
    print(f"wrote {out} (timestamps and trigger rates only)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=("fetch", "count"))
    ap.add_argument("--cache-dir", type=Path, default=Path("~/.cache/tradedesk-agents/funding_cut_pool"))
    ap.add_argument("--step0", type=Path, default=STEP0)
    ap.add_argument("--sample", type=int, default=None)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    cache = a.cache_dir.expanduser()
    if a.stage == "count":
        stage_count(cache, a.step0)
        return
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from tradedesk.server import build_server

    _, rt = build_server()
    asyncio.run(stage_fetch(rt, cache, a.sample, a.workers))


if __name__ == "__main__":
    main()
