"""Weekend idio-reversal card: how many weekends does the Binance USDT-M perp archive before 2021-11 add to the gate?

Counts only: the card's point-in-time universe (``week_candidate`` + one symbol per asset + beta / turnover, the same
code as ``scripts/verify_weekend_idio_reversal.py`` stage ``universe``) at every Saturday 2020-01-04 .. 2021-10-30, and
the projected MDE_Holm3 of the weekly rank IC. No returns, no IC values.
Idea card: docs/ideas/IDEA-20261029-weekend-idio-reversal-alt-perps.md; profit-search item 2, batch 18 (2026-12-09).

Data: data.binance.vision monthly 1d klines and fundingRate (``rt.binance_vision`` through ``core.http.Http``) for
2020-01 .. 2021-11, fetched into ``--cache-dir`` by the loader of ``scripts/verify_funding_crowding.py``. Symbol list,
exchange info and per-symbol archive months are copied from its cache (``--meta-from``, read-only). Perp weeks
2021-11 .. 2026-09 come from the card's ``universe.json`` (``--perp-cache``, read-only); spot sizes from
``scripts/verify_weekend_idio_spot.py`` (``--spot-cache``, read-only).

Stages:
    fetch     copy metadata, fetch the monthly 1d + funding files (``--sample N`` for timing)
    universe  weekly universe 2020-01-04 .. 2021-10-30 (universe.json in --cache-dir)
    count     sizes per year and the projected gate (summary.json)

    uv run python scripts/verify_weekend_idio_perp2020.py <stage>
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import statistics
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn
import verify_funding_crowding as fc
import verify_weekend_idio_reversal as vwr
import verify_weekend_idio_spot as vws

from tradedesk.analytics.weekend_spot_power import calibrate_common, extra_weeks_needed, projected_mde

FIRST_MONTH, LAST_MONTH = "2020-01", "2021-11"  # 2021-11 only for the beta / funding of the last weekend (Tue)
FIRST_SAT = int(datetime(2020, 1, 4, tzinfo=UTC).timestamp()) // 86400
LAST_SAT = int(datetime(2021, 10, 30, tzinfo=UTC).timestamp()) // 86400
HOME = Path("/home/tradedesk/.cache/tradedesk-agents")


def configure() -> None:
    """Point the reused loaders at 2020-01 .. 2021-11 (module globals read at call time)."""
    fc.FIRST_MONTH, fc.LAST_MONTH = FIRST_MONTH, LAST_MONTH
    vwr.FIRST_SAT, vwr.LAST_SAT = FIRST_SAT, LAST_SAT
    check_configured()


def check_configured() -> None:
    """Catch a silently ineffective configure(): the reused calendar must span FIRST_SAT .. LAST_SAT."""
    sats = vwr.saturdays()
    assert sats[0] == FIRST_SAT and sats[-1] == LAST_SAT, (
        f"vwr calendar {cmn.ymd_day(sats[0])}..{cmn.ymd_day(sats[-1])} != {cmn.ymd_day(FIRST_SAT)}..{cmn.ymd_day(LAST_SAT)}"
    )


async def stage_fetch(cache: Path, meta_from: Path, sample: int) -> None:
    await fc.stage_meta(cache, meta_from)
    await fc.stage_fetch(cache, sample)
    print(f"fetch done; {vws.rss()}", flush=True)


def is_saturday(day: int) -> bool:
    """``day`` is a UTC day number (unix seconds // 86400)."""
    return datetime.fromtimestamp(day * 86400, tz=UTC).weekday() == 5


def check_calendar(weeks: list[dict[str, Any]]) -> None:
    """Catch a shifted calendar: FIRST_SAT is a Saturday and no early week starts before it."""
    assert is_saturday(FIRST_SAT), f"FIRST_SAT {cmn.ymd_day(FIRST_SAT)} is not a Saturday"
    assert weeks, "early universe.json has no weeks"
    first = min(w["sat"] for w in weeks)
    assert is_saturday(first), f"first early week {cmn.ymd_day(first)} is not a Saturday"
    assert first >= FIRST_SAT, f"first early Saturday {cmn.ymd_day(first)} is before FIRST_SAT {cmn.ymd_day(FIRST_SAT)}"


def stage_count(cache: Path, perp_cache: Path, spot_cache: Path) -> None:
    early = cmn.read_json(cache / "universe.json")
    check_calendar(early["weeks"])  # configure() has run in main()
    sizes = {w["sat"]: len(w["rows"]) for w in early["weeks"]}
    print(f"early perp Saturdays {len(sizes)} {cmn.ymd_day(min(sizes))}..{cmn.ymd_day(max(sizes))}; reasons {early['reasons']}")
    by_year: dict[str, list[int]] = defaultdict(list)
    for sat, n in sorted(sizes.items()):
        by_year[cmn.ymd_day(sat)[:4] + ("H1" if cmn.ymd_day(sat)[5:7] <= "06" else "H2")].append(n)
    print("half   weeks  N>=50  N>=120  median N  max N")
    for y, ns in sorted(by_year.items()):
        print(
            f"{y}  {len(ns):5d}  {sum(n >= vws.MIN_N for n in ns):5d}  {sum(n >= vws.MIN_COVER for n in ns):6d}  {statistics.median(ns):8.0f}  {max(ns):5d}"
        )
    first50 = next((cmn.ymd_day(s) for s, n in sorted(sizes.items()) if n >= vws.MIN_N), None)
    print(f"first Saturday with N >= {vws.MIN_N}: {first50}")

    uni = cmn.read_json(perp_cache / "universe.json")["weeks"]
    perp = [len(w["rows"]) for w in uni if len(w["rows"]) >= vws.MIN_N]
    early_use = [n for n in sizes.values() if n >= vws.MIN_N]
    spot = {
        int(datetime.strptime(k, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()) // 86400: n
        for k, n in cmn.read_json(spot_cache / "summary.json")["spot_sizes"].items()
    }
    # hybrid (exploratory, a separate registration): spot only on Saturdays where the perp universe is < 50
    spot_fill = [n for s, n in spot.items() if n >= vws.MIN_N and sizes.get(s, 0) < vws.MIN_N]
    a = calibrate_common(vws.SD_STEP0, vws.MEDIAN_N_STEP0)
    nw = vws.SE_NW_STEP0 / (vws.SD_STEP0 / vws.N_STEP0**0.5)
    summary: dict[str, Any] = {"early_sizes": {cmn.ymd_day(s): n for s, n in sorted(sizes.items())}, "a": a, "nw": nw}
    print(
        f"perp 2021-11..2026-09 weeks N>={vws.MIN_N}: {len(perp)}; early perp weeks N>={vws.MIN_N}: {len(early_use)} (median N {statistics.median(early_use) if early_use else 0:.0f}); spot-only fill weeks {len(spot_fill)}"
    )
    print(f"a = {a:.5f}; NW ratio {nw:.3f}; gate MDE_Holm3 <= {vws.GATE} and median N >= {vws.MIN_COVER}")
    print("variant                                              weeks  median N  MDE_Holm3")
    for extra_n in (186, 140):
        tail = [extra_n] * vws.EXTRA_PERP_WEEKS
        variants = {
            f"B perp 2021-11+ + 11 weekends at {extra_n}": perp + tail,
            f"E B + perp 2020-01..2021-10 (measured), {extra_n}": early_use + perp + tail,
            f"F E + spot-only weeks (hybrid, expl.), {extra_n}": spot_fill + early_use + perp + tail,
        }
        for k, sz in variants.items():
            mde = projected_mde(sz, a, nw_ratio=nw)
            med = statistics.median(sz)
            ok = mde <= vws.GATE and med >= vws.MIN_COVER
            summary[k] = {"weeks": len(sz), "median_n": med, "mde": mde, "pass": ok}
            print(f"{k:51s}  {len(sz):5d}  {med:8.0f}  {mde:9.4f}  {'PASS' if ok else 'fail'}")
            for n in (140, 186):
                print(f"    future weekends of size {n} needed: {extra_weeks_needed(sz, n, a, vws.GATE, nw_ratio=nw)}")
    for mult in (1.5, 2.0):  # common IC variance on early weeks unknown (a calibrated on 2021-11+): optimistic bound check
        sz_e, sz_p = early_use, perp + [140] * vws.EXTRA_PERP_WEEKS
        var = sum(a * mult + 1.0 / (n - 1.0) for n in sz_e) + sum(a + 1.0 / (n - 1.0) for n in sz_p)
        print(f"E(140) with a x{mult} on early weeks: MDE {vws.Z_HOLM3_80 * nw * var**0.5 / (len(sz_e) + len(sz_p)):.4f}")
    cmn.write_json(cache / "summary.json", summary)
    print(f"summary.json written; {vws.rss()}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["fetch", "universe", "count"])
    ap.add_argument("--cache-dir", type=Path, default=HOME / "weekend_idio_perp2020")
    ap.add_argument("--meta-from", type=Path, default=HOME / "funding_crowding")
    ap.add_argument("--perp-cache", type=Path, default=HOME / "weekend_idio_reversal")
    ap.add_argument("--spot-cache", type=Path, default=HOME / "weekend_idio_spot")
    ap.add_argument("--sample", type=int, default=0)
    a = ap.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    configure()
    t0 = time.time()
    if a.stage == "fetch":
        asyncio.run(stage_fetch(a.cache_dir, a.meta_from, a.sample))
    elif a.stage == "universe":
        vwr.stage_universe(a.cache_dir, a.cache_dir)
    else:
        stage_count(a.cache_dir, a.perp_cache, a.spot_cache)
    print(f"stage {a.stage} done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
