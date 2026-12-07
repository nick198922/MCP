"""Anchoring factor on Binance spot USDT pairs 2018-2026: can spot history lift the xs-anchor card over its power gate?

Idea card: docs/ideas/IDEA-20261025-xs-anchor-nearness-high-short.md (progress line of 2026-12-07); profit-search item 2.
The perp panel (2022-08..2026-09, 217 weeks) failed the step-0 power gate (needs >= 356 weeks at SD 0.202). This script
only counts eligible weeks (gate G0, no returns, no IC). Result 2026-12-07: 240 weeks -> FAIL, so no registration and
no test were written; the panel files keep the layout of verify_xs_anchor_nearness for a later card. Runs break on
gaps > 7 days and on redenominations (close-to-close jump > 5x, panel rebuilt 2026-12-07 after the review). panel.json
already stores the weekly returns r / r_lag1 (never aggregated): a registration on it must say so. Only <BASE>USDT
pairs are counted; BTC / BUSD quoted pairs were not.

Network only through the runtime providers (Binance Vision archive), no keys, no orders. Cache (one JSON per
symbol-month, resumable) in --cache-dir (default ~/.cache/tradedesk-agents/xs_anchor_spot).

Stages:
    symbols  list spot USDT pairs and their monthly 1d files (symbols.json)
    fetch    download the monthly 1d klines (k1d/<SYM>/<YYYY-MM>.json; null = not in the archive)
    panel    build the Monday panel in the layout of verify_xs_anchor_nearness (panel.json, features.json,
             exchange_info.json); prints counts and gate G0 only (no returns, no IC)

    uv run python scripts/verify_xs_anchor_spot.py <stage> [--out FILE] [--limit N]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn

sys.path.insert(0, str(Path(__file__).resolve().parent))

import verify_xs_anchor_nearness as xs  # noqa: E402  (Tee; scripts/ is not a package)

from tradedesk.analytics.funding_crowding import Bars, leg_week  # noqa: E402
from tradedesk.analytics.xs_anchor import FEATURES  # noqa: E402
from tradedesk.analytics.xs_anchor_spot import (  # noqa: E402
    PANEL_COLS,
    QUOTE,
    count_weeks,
    projected_mde,
    run_starts,
    scale_jumps,
    spot_base,
    week_rows,
    weeks_needed,
)

BTC = "BTCUSDT"
FIRST = int(datetime(2018, 1, 1, tzinfo=UTC).timestamp()) // 86400  # Monday
LAST = int(datetime(2026, 11, 23, tzinfo=UTC).timestamp()) // 86400  # Monday; the week ends 2026-11-29
LAST_MONTH = "2026-11"
PERP_START = int(datetime(2022, 8, 1, tzinfo=UTC).timestamp()) // 86400  # first week of the perp panel (step 0)
SD_STEP0 = 0.202  # SD of the weekly H1 IC on the perp panel (step 0, 2026-10-25); means never computed
GATE = 0.03
MIN_N = 50
_MONTH = re.compile(r"-1d-(\d{4})-(\d{2})\.zip$")


class Tee(xs.Tee):
    pass


def rss() -> str:
    return f"peak RSS {cmn.rss_mb():.0f} MB"


# ---------------------------------------------------------------- network stages


async def stage_symbols(cache: Path, limit: int | None) -> None:
    from tradedesk.providers.binance_vision import SPOT
    from tradedesk.server import build_server

    _, rt = build_server()
    t0 = time.time()
    try:
        syms = (await rt.binance_vision.spot_symbols()).data
        usdt = [s for s in syms if s.endswith(QUOTE)]
        known = {s[: -len(QUOTE)] for s in usdt}
        elig = [s for s in usdt if spot_base(s, known) is not None or s == BTC]
        print(f"spot symbols {len(syms)}; USDT pairs {len(usdt)}; eligible {len(elig)} ({time.time() - t0:.0f}s)", flush=True)
        if limit:
            elig = sorted(set(elig[:limit]) | {BTC})
        out: dict[str, list[str]] = {}
        sem = asyncio.Semaphore(8)

        async def one(s: str) -> None:
            async with sem:
                f = await rt.binance_vision.list_dir(f"{SPOT}/monthly/klines/{s}/1d/", max_pages=5)
            ms = sorted({f"{m.group(1)}-{m.group(2)}" for k in f.data["keys"] if (m := _MONTH.search(k))})
            out[s] = [m for m in ms if m <= LAST_MONTH]

        for i in range(0, len(elig), 40):
            await asyncio.gather(*(one(s) for s in elig[i : i + 40]))
            print(f"  listed {min(i + 40, len(elig))}/{len(elig)} ({time.time() - t0:.0f}s; {rss()})", flush=True)
    finally:
        await rt.aclose()
    n_files = sum(len(v) for v in out.values())
    cmn.write_json(cache / "symbols.json", {"usdt_bases": sorted(known), "months": out})
    print(f"symbols.json: {len(out)} symbols, {n_files} monthly files, {sum(1 for v in out.values() if not v)} without 1d files")


def month_cached(p: Path) -> bool:
    """True when ``p`` holds a whole answer for one symbol-month: a JSON list of klines or ``null`` (not in the
    archive). Missing, empty, damaged or non-list files (e.g. an error dict) are fetched again. Local check:
    ``cmn.needs_fetch`` treats only JSON objects as whole, and these files are lists."""
    try:
        v = json.loads(p.read_text())
    except (OSError, ValueError):
        return False
    return v is None or isinstance(v, list)


async def stage_fetch(cache: Path, workers: int) -> None:
    from tradedesk.core.errors import ProviderError
    from tradedesk.server import build_server

    meta = cmn.read_json(cache / "symbols.json")
    jobs = [(s, m, cache / "k1d" / s / f"{m}.json") for s, ms in meta["months"].items() for m in ms]
    todo = [j for j in jobs if not month_cached(j[2])]
    print(f"monthly 1d files {len(jobs)}, to fetch {len(todo)}", flush=True)
    _, rt = build_server()
    t0 = time.time()
    done = 0
    failed: list[str] = []
    sem = asyncio.Semaphore(workers)

    async def one(s: str, m: str, p: Path) -> None:
        nonlocal done
        y, mo = map(int, m.split("-"))
        rows: Any = None
        async with sem:
            for k in range(4):
                try:
                    rows = (await rt.binance_vision.spot_klines_monthly(s, "1d", y, mo)).data
                    break
                except ProviderError as e:
                    if e.reason == "data_unavailable":
                        break
                    if k == 3:
                        failed.append(f"{s} {m}: {e.reason}")
                        return
                    await asyncio.sleep(5 * (k + 1))
        p.parent.mkdir(parents=True, exist_ok=True)
        cmn.write_json(p, rows)
        done += 1
        if done % 500 == 0:
            el = time.time() - t0
            print(f"  {done}/{len(todo)} {el:.0f}s ETA {el / done * (len(todo) - done):.0f}s; {rss()}", flush=True)

    try:
        for i in range(0, len(todo), 400):
            await asyncio.gather(*(one(*j) for j in todo[i : i + 400]))
    finally:
        await rt.aclose()
    print(f"fetch done: {done} written, {len(failed)} failed {failed[:5]} ({time.time() - t0:.0f}s; {rss()})")


# ---------------------------------------------------------------- panel (counts only)


def load_bars(cache: Path, syms: list[str]) -> dict[str, Bars]:
    out = {}
    for s in syms:
        rows: list[list[float]] = []
        d = cache / "k1d" / s
        for p in sorted(d.glob("*.json")) if d.exists() else []:
            r = cmn.read_json(p)
            if r:
                rows += r
        b = Bars.from_rows(rows)
        if b.close:
            out[s] = b
    return out


def stage_panel(cache: Path) -> None:
    t0 = time.time()
    meta = cmn.read_json(cache / "symbols.json")
    known = set(meta["usdt_bases"])
    data = load_bars(cache, sorted(meta["months"]))
    print(f"loaded {len(data)} symbols with bars ({time.time() - t0:.0f}s; {rss()})", flush=True)
    btc = data[BTC]
    d1231 = int(datetime(2024, 12, 31, tzinfo=UTC).timestamp()) // 86400
    print(f"check BTCUSDT spot close 2024-12-31 = {btc.close.get(d1231)} (perp 93,548.9 in the listing-drift report)")
    starts = {s: run_starts(b) for s, b in data.items()}
    jumps = sorted(((s, d, x) for s, b in data.items() for d, x in scale_jumps(b)), key=lambda z: -abs(z[2] - 1))
    print(f"close-to-close jumps > 5x or < 1/5: {len(jumps)}; first 15: {[(s, cmn.ymd_day(d), round(x, 3)) for s, d, x in jumps[:15]]}")
    weeks, feats = [], []
    reasons: Counter[str] = Counter()
    sizes = []
    for day in range(FIRST, LAST + 1, 7):
        rows, why = week_rows(data, starts, btc, day, known_bases=known)
        reasons.update(why)
        weeks.append({"day": day, "rows": [r[: len(PANEL_COLS)] for r in rows]})
        lg = leg_week(BTC, btc, [], day)
        feats.append(
            {
                "day": day,
                "f": {r[0]: r[len(PANEL_COLS) :] for r in rows},
                "r_btc": lg.r if lg else None,
                "f_btc": 0.0 if lg else None,
            }
        )
        sizes.append(sum(r[len(PANEL_COLS)] is not None for r in rows))
        if len(weeks) % 100 == 0:
            print(
                f"  week {len(weeks)} {cmn.ymd_day(day)} N={len(rows)} NEAR365={sizes[-1]} ({time.time() - t0:.0f}s; {rss()})", flush=True
            )
    cmn.write_json(cache / "panel.json", {"weeks": weeks, "reasons": dict(reasons), "cols": list(PANEL_COLS)})
    cmn.write_json(cache / "features.json", {"weeks": feats, "cols": list(FEATURES)})
    last_day = max(max(b.close) for b in data.values())
    info = {s: {"status": "TRADING" if max(b.close) >= last_day - 7 else "BREAK"} for s, b in data.items()}
    cmn.write_json(cache / "exchange_info.json", {"info": info, "note": "status from the last bar (spot proxy)"})
    print(f"panel: {len(weeks)} Mondays; reasons {dict(reasons)}; {time.time() - t0:.0f}s; {rss()}")
    gate_report(weeks, sizes)


def gate_report(weeks: list[dict[str, Any]], sizes: list[int]) -> None:
    ok = [(w["day"], n) for w, n in zip(weeks, sizes, strict=True) if n >= MIN_N]
    n = count_weeks(sizes, min_n=MIN_N)
    print(f"weeks with >= {MIN_N} rows with NEAR365: {n}; first {cmn.ymd_day(ok[0][0]) if ok else '-'}")
    by_year: dict[str, list[int]] = {}
    for d, k in zip((w["day"] for w in weeks), sizes, strict=True):
        by_year.setdefault(cmn.ymd_day(d)[:4], []).append(k)
    for y, ks in sorted(by_year.items()):
        print(f"  {y}: Mondays {len(ks)}, weeks >= {MIN_N}: {sum(k >= MIN_N for k in ks)}, median N(NEAR365) {statistics.median(ks):.0f}")
    pre = sum(1 for d, _ in ok if d < PERP_START)
    print(f"  of them before the perp panel ({cmn.ymd_day(PERP_START)}): {pre}; from it: {n - pre}")
    need = weeks_needed(SD_STEP0, GATE)
    mde = projected_mde(SD_STEP0, n) if n else float("inf")
    print(
        f"G0 (count gate, SD {SD_STEP0} of step 0, VIF 1): need >= {need} weeks; projected MDE80 {mde:.4f} -> {'PASS' if n >= need else 'FAIL'}"
    )


# ---------------------------------------------------------------- main


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["symbols", "fetch", "panel"])
    ap.add_argument("--cache-dir", type=Path, default=Path.home() / ".cache/tradedesk-agents/xs_anchor_spot")
    ap.add_argument("--out", type=Path, default=None, help="also write the printed output to this text file")
    ap.add_argument("--limit", type=int, default=None, help="symbols stage: only the first N eligible pairs (smoke)")
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    fh = a.out.open("a") if a.out else None
    if fh:
        sys.stdout = Tee(sys.__stdout__, fh)  # type: ignore[assignment]
    print(f"# {a.stage} {datetime.now(UTC).isoformat(timespec='seconds')}")
    try:
        if a.stage == "symbols":
            asyncio.run(stage_symbols(a.cache_dir, a.limit))
        elif a.stage == "fetch":
            asyncio.run(stage_fetch(a.cache_dir, a.workers))
        else:
            stage_panel(a.cache_dir)
    finally:
        if fh:
            sys.stdout = sys.__stdout__
            fh.close()


if __name__ == "__main__":
    main()
