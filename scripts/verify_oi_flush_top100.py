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
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_liquidation_flush as vlf  # noqa: E402
import verify_oi_liquidation_flush as vol  # noqa: E402  (sets vlf.START / END for 2021-12 .. 2026-09)
from common_helpers import rss_mb  # noqa: E402

from tradedesk.analytics.liquidation_flush import monthly_universe  # noqa: E402
from tradedesk.server import build_server  # noqa: E402

TOP_N = 100
CACHE = Path("~/.cache/tradedesk-agents/oi_flush_top100").expanduser()


def configure(top_n: int = TOP_N) -> None:
    """Point the shared stages at the top-N universe; kline files stay shared, derived files get their own names."""
    vlf.DERIVED = f"oi1top{top_n}"
    vlf.monthly_universe = functools.partial(monthly_universe, top_n=top_n)
    vol.TABLE = f"events_oi_top{top_n}.json"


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
        (cache / "report.md").write_text(text)
        print(text)


if __name__ == "__main__":
    main()
