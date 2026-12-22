"""OI-confirmed liquidation flush on a monthly top-100 universe (redo of the card's power gate, 2026-12-22).

Registration: ``docs/ideas/IDEA-20261024-oi-confirmed-liquidation-flush.md``, section «Попередня реєстрація
(redo, top-100, 2026-12-22)». Everything is the registered top-50 test of
``scripts/verify_oi_liquidation_flush.py`` (same event rule, ΔOI baskets, entry T + 5 min, 2 h hold, 0.30 % round
trip, gate thresholds, H1-H3, controls); the only change is the universe: monthly top-100 USDT-M perps by 30-day
quote volume instead of top-50. Period unchanged (2021-12 .. 2026-09).

Stages:
  plan    counts only (universe, events, files still to fetch); prints no return
  fetch   5m / metrics / 1m files (shared kline cache of the rejected card; metrics in this card's cache)
  stage0  coverage, baskets, measured SE and MDE (no means); writes stage0.json with the gate decision
  report  H1-H3 and controls; refuses unless stage0 passed the gate (the original script's ``report``)

    uv run python scripts/verify_oi_flush_top100.py --stage plan
    uv run python scripts/verify_oi_flush_top100.py --stage fetch --log ~/.cache/tradedesk-agents/oi_flush_top100/fetch.log
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_liquidation_flush as vlf  # noqa: E402
import verify_oi_liquidation_flush as vol  # noqa: E402  (sets vlf.START / END for 2021-12 .. 2026-09)
from common_helpers import rss_mb  # noqa: E402

from tradedesk.analytics.liquidation_flush import monthly_universe  # noqa: E402
from tradedesk.analytics.oi_flush import observation_times  # noqa: E402
from tradedesk.server import build_server  # noqa: E402

TOP_N = 100
CACHE = Path("~/.cache/tradedesk-agents/oi_flush_top100").expanduser()


def configure(top_n: int = TOP_N) -> None:
    """Point the shared stages at the top-N universe; kline files stay shared, derived files get their own names."""
    vlf.DERIVED = f"oi1top{top_n}"
    vlf.monthly_universe = functools.partial(monthly_universe, top_n=top_n)
    # Binance republished the daily `metrics` archive between the top-50 fetch (2026-10) and this one (2026-12): rows
    # from 2024-03-04 on are re-stamped 5 min later (99.7 % of rows equal the old row stamped 5 min earlier), so every
    # row is now a snapshot AT `create_time`. `archive_obs_times` (old two-regime archive) would shift them twice and
    # measure ΔOI over [T-15, T-5], before the event bar. The stage-0 semantics table checks this on all events.
    vol.archive_obs_times = functools.partial(observation_times, lag_ms=0)
    vol.TABLE = f"events_oi_top{top_n}_obs0.json"


CASCADE_DAY = "2025-10-10"
TRIM = 0.30


def descriptive(kc: Path, cache: Path) -> str:
    """Registered descriptive rows (not for the verdict): rank 1-50 vs 51-100, cost stress, without 2025-10-10,
    returns clipped at ±30 %. Same baskets, entry, exit and day-clustered bootstrap as the main cell."""
    up = kc / f"universe_{vlf.DERIVED}.json"
    uni = {int(k): v for k, v in vlf.read_json(up).items()}  # ranked by 30-day quote volume, rank 1 first
    ok = [r for r in vol.build_table(kc, cache) if r["status"] == "ok" and r["g"]["prim"] is not None]

    def rank(r: dict) -> int:
        mem = uni.get(vol.month_start(r["ts"]), [])
        return mem.index(r["symbol"]) + 1 if r["symbol"] in mem else 0

    def cell(label: str, bk: str, filt=lambda r: True, cost: float = vol.COST, clip: float | None = None) -> str:
        rr = [r for r in ok if r["basket"] == bk and filt(r)]
        vals = [r["g"]["prim"] - cost for r in rr]
        if clip is not None:
            vals = [max(-clip, min(clip, v)) for v in vals]
        return vol.row(label, vals, [r["day"] for r in rr])[0]

    def diff(label: str, filt) -> str:
        a = [r for r in ok if r["basket"] == "A" and filt(r)]
        b = [r for r in ok if r["basket"] == "B" and filt(r)]
        va, vb = [r["g"]["prim"] - vol.COST for r in a], [r["g"]["prim"] - vol.COST for r in b]
        boot = vol.cluster_bootstrap_diff(va, [r["day"] for r in a], vb, [r["day"] for r in b], n_boot=vol.NBOOT, seed=vol.SEED)
        m = sum(va) / len(va) - sum(vb) / len(vb)
        lo, hi = float(vol.np.quantile(boot, 0.025)), float(vol.np.quantile(boot, 0.975))
        return f"- {label}: {vol.pct(m)} [{vol.pct(lo)}; {vol.pct(hi)}]"

    ranks = Counter(rank(r) == 0 for r in ok)
    top50, rest = (lambda r: 1 <= rank(r) <= 50), (lambda r: rank(r) > 50)
    no_day = lambda r: r["day"] != CASCADE_DAY  # noqa: E731
    out = ["", "## Описові рядки реєстрації топ-100 (не на вердикт)", "", vol.HDR]
    out += [
        cell("A, ранги 1–50", "A", top50),
        cell("A, ранги 51–100", "A", rest),
        cell("B, ранги 1–50", "B", top50),
        cell("B, ранги 51–100", "B", rest),
        cell("A, витрати 0.50 %", "A", cost=0.005),
        cell("A, витрати 0.80 %", "A", cost=0.008),
        cell("B, витрати 0.50 %", "B", cost=0.005),
        cell("B, витрати 0.80 %", "B", cost=0.008),
        cell(f"A без {CASCADE_DAY}", "A", no_day),
        cell(f"B без {CASCADE_DAY}", "B", no_day),
        cell(f"A, обрізано ±{TRIM:.0%}", "A", clip=TRIM),
        cell(f"B, обрізано ±{TRIM:.0%}", "B", clip=TRIM),
    ]
    out += [
        "",
        "A − B (нетто 0.30 %, спільний bootstrap днів):",
        diff("ранги 1–50", top50),
        diff("ранги 51–100", rest),
        diff(f"без {CASCADE_DAY}", no_day),
        f"\nПодій без рангу у всесвіті місяця (мусить бути 0): {ranks.get(True, 0)}",
    ]
    return "\n".join(out)


async def plan(kc: Path, cache: Path) -> None:
    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        symbols, info = await vlf.stage_meta(rt, kc)
        cands = vlf.candidate_symbols(symbols, info)
        uni = vlf.build_universe(kc, cands)
        events = vlf.detect_cached(kc, uni)
        m_need = {(e["symbol"], d) for e in events for d in vol.metric_days(e)}
        m_todo = sum(not (cache / "metrics" / s / f"{d}.json").exists() for s, d in m_need)
        controls = vlf.control_plan(events)
        k_need = vlf.needed_1m(events, controls) | vol.control_days(controls, events)
        k_todo = sum(not (kc / "k1m" / s / f"{d}.json").exists() for s, d in k_need)
        print(
            f"top-{TOP_N}: members {len({s for v in uni.values() for s in v})}, events {len(events)} on "
            f"{len({e['day'] for e in events})} days; metrics files {len(m_need)} (to fetch {m_todo}); "
            f"1m files {len(k_need)} (to fetch {k_todo}); at ~20 files/s ~ {(m_todo + k_todo) / 20 / 60:.0f} min; "
            f"rss {rss_mb():.0f} MB",
            flush=True,
        )
    finally:
        await rt.aclose()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cache-dir", default=str(CACHE))
    ap.add_argument("--kline-cache", default=str(vol.KLINE_CACHE))
    ap.add_argument("--stage", choices=("plan", "fetch", "stage0", "report"), default="plan")
    ap.add_argument("--log", default="")
    a = ap.parse_args()
    if a.log:
        Path(a.log).expanduser().parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = open(Path(a.log).expanduser(), "a", buffering=1)  # noqa: SIM115
    configure()
    cache, kc = Path(a.cache_dir).expanduser(), Path(a.kline_cache).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    if a.stage == "plan":
        asyncio.run(plan(kc, cache))
    elif a.stage == "fetch":
        asyncio.run(vol.fetch(kc, cache))
    elif a.stage == "stage0":
        print(vol.stage0(kc, cache)["text"])
    else:
        text = vol.report(kc, cache)
        if json.loads((cache / "stage0.json").read_text())["gate"]:
            text += "\n" + descriptive(kc, cache)
        (cache / "report.md").write_text(text)
        print(text)


if __name__ == "__main__":
    main()
