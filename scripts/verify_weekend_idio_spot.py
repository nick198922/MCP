"""Weekend idio-reversal card: can Binance spot history (USDT + BUSD + BTC quotes) before 2021-11 lift its power gate?

Counts only: universe sizes per Saturday and the projected MDE_Holm3 of the weekly rank IC. No returns, no IC values.
Idea card: docs/ideas/IDEA-20261029-weekend-idio-reversal-alt-perps.md; profit-search item 2, batch 17 (2026-12-09).

Data: data.binance.vision spot 1d klines through ``rt.binance_vision`` (core.http.Http). USDT pairs are read from the
cache of ``scripts/verify_xs_anchor_spot.py`` (``--usdt-cache``, read-only); BTC- and BUSD-quoted pairs are fetched
into ``--cache-dir``. Perp weeks come from the card's ``universe.json`` (``--perp-cache``, read-only).

Stages:
    symbols  list spot BTC / BUSD pairs and their monthly 1d files up to 2021-10 (symbols.json; --limit N for timing)
    fetch    the monthly 1d files (k1d/<SYM>/<YYYY-MM>.json, JSON list or null)
    count    universe sizes 2018-01..2021-10 and the projected gate (summary.json)

    uv run python scripts/verify_weekend_idio_spot.py <stage>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import statistics
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn

from tradedesk.analytics.funding_crowding import Bars
from tradedesk.analytics.weekend_spot_power import (
    Z_HOLM3_80,
    calibrate_common,
    extra_weeks_needed,
    member_turnover,
    pair_base,
    projected_mde,
    usd_turnover,
)
from tradedesk.analytics.xs_anchor_spot import run_starts

FIRST_SAT = int(datetime(2018, 1, 6, tzinfo=UTC).timestamp()) // 86400
PERP_FIRST_SAT = int(datetime(2021, 11, 6, tzinfo=UTC).timestamp()) // 86400  # first week of the perp panel
LAST_MONTH = "2021-10"
EXTRA_PERP_WEEKS = 11  # weekends 2026-09-26 .. 2026-12-05 not in universe.json (assumed at the median perp size)
SD_STEP0 = 0.1454  # SD of the weekly IC, perp panel step 0 (2026-10-29); means never computed
SE_NW_STEP0 = 0.0089
N_STEP0 = 255
MEDIAN_N_STEP0 = 186
GATE = 0.025
MIN_N = 50
MIN_COVER = 120
_MONTH = re.compile(r"-1d-(\d{4})-(\d{2})\.zip$")
HOME = Path("/home/tradedesk/.cache/tradedesk-agents")


def rss() -> str:
    return f"peak RSS {cmn.rss_mb():.0f} MB"


def month_cached(p: Path) -> bool:
    try:
        v = json.loads(p.read_text())
    except (OSError, ValueError):
        return False
    return v is None or isinstance(v, list)


async def stage_symbols(cache: Path, usdt_cache: Path, limit: int | None) -> None:
    from tradedesk.providers.binance_vision import SPOT
    from tradedesk.server import build_server

    known = set(cmn.read_json(usdt_cache / "symbols.json")["usdt_bases"])
    _, rt = build_server()
    t0 = time.time()
    out: dict[str, list[str]] = {}
    try:
        syms = (await rt.binance_vision.spot_symbols()).data
        elig = [s for s in syms if pair_base(s, known, ("BTC", "BUSD")) is not None]
        print(f"spot symbols {len(syms)}; eligible BTC/BUSD pairs {len(elig)} ({time.time() - t0:.0f}s)", flush=True)
        if limit:
            elig = elig[:limit]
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
    cmn.write_json(cache / "symbols.json", {"months": out})
    print(f"symbols.json: {len(out)} pairs, {sum(len(v) for v in out.values())} monthly files <= {LAST_MONTH}", flush=True)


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
    print(f"fetch done: {done} written, {len(failed)} failed {failed[:5]} ({time.time() - t0:.0f}s; {rss()})", flush=True)


def load(d: Path) -> Bars:
    rows: list[list[float]] = []
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        if p.stem > LAST_MONTH:
            continue
        r = cmn.read_json(p)
        if r:
            rows += r
    return Bars.from_rows(rows)


def stage_count(cache: Path, usdt_cache: Path, perp_cache: Path) -> None:
    t0 = time.time()
    known = set(cmn.read_json(usdt_cache / "symbols.json")["usdt_bases"])
    pairs: list[tuple[str, Path]] = [(s, usdt_cache / "k1d" / s) for s in sorted(p.name for p in (usdt_cache / "k1d").iterdir())]
    pairs += [(s, cache / "k1d" / s) for s in sorted(cmn.read_json(cache / "symbols.json")["months"])]
    btc = load(usdt_cache / "k1d" / "BTCUSDT")
    sats = list(range(FIRST_SAT, PERP_FIRST_SAT, 7))
    # base -> per-Saturday list of member turnovers; also per quote for the breakdown
    by_week: list[dict[str, list[float]]] = [defaultdict(list) for _ in sats]
    by_quote: dict[str, list[set[str]]] = {q: [set() for _ in sats] for q in ("USDT", "BUSD", "BTC")}
    n_pairs = 0
    for s, d in pairs:
        pb = pair_base(s, known)
        if pb is None:
            continue
        base, q = pb
        b = load(d)
        if not b.close:
            continue
        n_pairs += 1
        st = run_starts(b)
        qv = usd_turnover(b, btc.close if q == "BTC" else None)
        for i, sat in enumerate(sats):
            m = member_turnover(b, st, qv, sat)
            if m is not None:
                by_week[i][base].append(m)
                by_quote[q][i].add(base)
    spot_sizes = [len(w) for w in by_week]
    print(
        f"spot pairs with bars {n_pairs}; Saturdays {len(sats)} {cmn.ymd_day(sats[0])}..{cmn.ymd_day(sats[-1])} ({time.time() - t0:.0f}s; {rss()})"
    )
    print("year  weeks  N>=50  N>=120  median N  median N USDT-only  median N BTC-only")
    years: dict[str, list[int]] = defaultdict(list)
    for i, sat in enumerate(sats):
        years[cmn.ymd_day(sat)[:4]].append(i)
    for y, ix in sorted(years.items()):
        ns = [spot_sizes[i] for i in ix]
        print(
            f"{y}  {len(ix):5d}  {sum(n >= MIN_N for n in ns):5d}  {sum(n >= MIN_COVER for n in ns):6d}  {statistics.median(ns):8.0f}"
            f"  {statistics.median(len(by_quote['USDT'][i]) for i in ix):18.0f}  {statistics.median(len(by_quote['BTC'][i]) for i in ix):17.0f}"
        )
    first50 = next((cmn.ymd_day(sats[i]) for i, n in enumerate(spot_sizes) if n >= MIN_N), None)
    print(f"first Saturday with N >= {MIN_N}: {first50}")

    uni = cmn.read_json(perp_cache / "universe.json")["weeks"]
    perp = [len(w["rows"]) for w in uni if len(w["rows"]) >= MIN_N]
    perp_all = perp + [MEDIAN_N_STEP0] * EXTRA_PERP_WEEKS
    a = calibrate_common(SD_STEP0, MEDIAN_N_STEP0)
    nw = SE_NW_STEP0 / (SD_STEP0 / N_STEP0**0.5)
    print(
        f"perp weeks N>={MIN_N}: {len(perp)} (median N {statistics.median(perp):.0f}) + {EXTRA_PERP_WEEKS} assumed; a = {a:.5f}; NW ratio {nw:.3f}"
    )
    spot_use = [n for n in spot_sizes if n >= MIN_N]
    spot_late = [n for sat, n in zip(sats, spot_sizes, strict=True) if n >= MIN_N and sat >= FIRST_SAT and cmn.ymd_day(sat) >= "2020-09-01"]
    variants = {
        "A perp only (step 0)": perp,
        "B perp + weekends to 2026-12-05": perp_all,
        "C B + spot weeks 2020-09..2021-10": spot_late + perp_all,
        "D B + all spot weeks 2018-01..2021-10": spot_use + perp_all,
    }
    summary: dict[str, Any] = {"spot_sizes": dict(zip((cmn.ymd_day(s) for s in sats), spot_sizes, strict=True)), "a": a, "nw": nw}
    print(f"variant                                   weeks  median N  MDE_Holm3  gate <= {GATE} and median N >= {MIN_COVER}")
    for k, sz in variants.items():
        mde = projected_mde(sz, a, nw_ratio=nw)
        med = statistics.median(sz)
        ok = mde <= GATE and med >= MIN_COVER
        summary[k] = {"weeks": len(sz), "median_n": med, "mde": mde, "pass": ok}
        print(f"{k:40s}  {len(sz):5d}  {med:8.0f}  {mde:9.4f}  {'PASS' if ok else 'fail'}")
    for n in (50, 80, 120, 186):
        k = extra_weeks_needed(perp_all, n, a, GATE, nw_ratio=nw)
        print(f"weeks of size {n} needed on top of B: {k}")
    # Review 09.12: dates depend on unmeasured 2020 perp weeks and on the size of future weekends (recent N 121-158).
    late2020 = spot_use + perp_all + [60] * 17  # hypothetical: 17 perp weeks 2020-09..12 with ~60 liquid coins (not measured)
    print(f"D + 17 hypothetical perp weeks of 60 (2020-09..12, unmeasured): MDE {projected_mde(late2020, a, nw_ratio=nw):.4f}")
    for n in (140, 186):
        for name, sz in (("B", perp_all), ("D", spot_use + perp_all), ("D+17x60", late2020)):
            print(f"future weekends of size {n} needed on top of {name}: {extra_weeks_needed(sz, n, a, GATE, nw_ratio=nw)}")
    for mult in (1.5, 2.0):  # common IC variance on spot weeks unknown (a is calibrated on perps): optimistic bound check
        var = sum(a * mult + 1.0 / (n - 1.0) for n in spot_use) + sum(a + 1.0 / (n - 1.0) for n in perp_all)
        n_w = len(spot_use) + len(perp_all)
        print(f"D with a x{mult} on spot weeks: MDE {Z_HOLM3_80 * nw * var**0.5 / n_w:.4f}")
    cmn.write_json(cache / "summary.json", summary)
    print(f"summary.json written ({time.time() - t0:.0f}s; {rss()})")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["symbols", "fetch", "count"])
    ap.add_argument("--cache-dir", type=Path, default=HOME / "weekend_idio_spot")
    ap.add_argument("--usdt-cache", type=Path, default=HOME / "xs_anchor_spot")
    ap.add_argument("--perp-cache", type=Path, default=HOME / "weekend_idio_reversal")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    if a.stage == "symbols":
        asyncio.run(stage_symbols(a.cache_dir, a.usdt_cache, a.limit))
    elif a.stage == "fetch":
        asyncio.run(stage_fetch(a.cache_dir, a.workers))
    else:
        stage_count(a.cache_dir, a.usdt_cache, a.perp_cache)


if __name__ == "__main__":
    main()
