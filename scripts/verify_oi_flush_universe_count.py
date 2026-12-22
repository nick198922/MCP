"""Power count for a wider universe of the OI-confirmed liquidation flush card (profit-search item 2, redo-3).

``docs/ideas/IDEA-20261024-oi-confirmed-liquidation-flush.md`` failed its power gate on the registered top-50
universe (MDE(A) 0.82 > 0.80 pp, MDE(A - B) 1.42 > 1.20 pp, 596 A-days). This script asks, before any new
registration, whether a top-N universe (same event rule, same archive) could add enough day clusters.

Counts only: events, event days, the A/B day counts of the registered top-50 table, and how many event days
the top-N universe adds. It prints no return, no mean and no SD of returns. The projection of A-days assumes the
per-half-year A share of top-50 events holds for the new events and that baskets are independent within a day
(optimistic: A labels cluster on cascade days), calibrated on the top-50 table.

    uv run python scripts/verify_oi_flush_universe_count.py --top-n 100 --top-n 150 \
        --log ~/.cache/tradedesk-agents/oi_flush_universe/count.log
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_liquidation_flush as vlf  # noqa: E402
import verify_oi_liquidation_flush as vol  # noqa: E402  (sets vlf.START / END / DERIVED for 2021-12 .. 2026-09)
from common_helpers import rss_mb  # noqa: E402

from tradedesk.analytics.liquidation_flush import monthly_universe  # noqa: E402
from tradedesk.server import build_server  # noqa: E402

OI_CACHE = Path("~/.cache/tradedesk-agents/oi_liquidation_flush").expanduser()
REGISTERED = {"mde_a": 0.0082, "mde_diff": 0.0142}  # measured on top-50 (card verdict 2026-10-24)


def expected_days_with(events: list[dict[str, Any]], share: dict[str, float]) -> float:
    """E[#days with >= 1 labelled event] if each event is labelled independently with its half-year share."""
    miss: dict[str, float] = defaultdict(lambda: 1.0)
    for e in events:
        miss[e["day"]] *= 1.0 - share.get(vol.half_year(e["ts"]), 0.0)
    return sum(1.0 - m for m in miss.values())


def table_shares(rows: list[dict[str, Any]], label: str) -> dict[str, float]:
    n, k = Counter(), Counter()
    for r in rows:
        n[r["hy"]] += 1  # all events of the half-year (missing / units rows count as not labelled)
        k[r["hy"]] += r["basket"] == label
    return {h: k[h] / n[h] for h in n}


async def run(kc: Path, top_ns: list[int]) -> None:
    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        fx = vlf.Fetcher(rt, kc)
        symbols, info = await vlf.stage_meta(rt, kc)
        cands = vlf.candidate_symbols(symbols, info)
        await vlf.stage_daily(fx, kc, cands)
        base_uni = vlf.build_universe(kc, cands)
        ev50 = vlf.detect_cached(kc, base_uni)
        rows = json.loads((OI_CACHE / vol.TABLE).read_text())
        keys50 = {(e["symbol"], e["ts"]) for e in ev50}
        days50 = {e["day"] for e in ev50}
        a_days = {r["day"] for r in rows if r["basket"] == "A"}
        b_days = {r["day"] for r in rows if r["basket"] == "B"}
        share_a, share_b = table_shares(rows, "A"), table_shares(rows, "B")
        cal_a = len(a_days) / expected_days_with(ev50, share_a)
        cal_b = len(b_days) / expected_days_with(ev50, share_b)
        print(
            f"top-50: events {len(ev50)} (table {len(rows)}), event days {len(days50)}, A-days {len(a_days)}, "
            f"B-days {len(b_days)}, A&B days {len(a_days & b_days)}; independence calibration A {cal_a:.3f} B {cal_b:.3f}",
            flush=True,
        )
        for n in top_ns:
            vlf.DERIVED = f"oi1top{n}"
            vlf.monthly_universe = functools.partial(monthly_universe, top_n=n)
            uni = vlf.build_universe(kc, cands)
            members = {s for v in uni.values() for s in v}
            print(f"top-{n}: months {len(uni)}, members {len(members)}; fetching 5m; rss {rss_mb():.0f} MB", flush=True)
            await vlf.stage_5m(fx, kc, uni)
            ev = vlf.detect_cached(kc, uni)
            new = [e for e in ev if (e["symbol"], e["ts"]) not in keys50]
            lost = len(keys50 - {(e["symbol"], e["ts"]) for e in ev})
            days = {e["day"] for e in ev}
            exp_a = cal_a * expected_days_with(ev, share_a)
            exp_b = cal_b * expected_days_with(ev, share_b)
            f_a = math.sqrt(len(a_days) / exp_a)
            f_b = math.sqrt(len(b_days) / exp_b)
            print(
                f"top-{n}: events {len(ev)} (new {len(new)}, top-50 events missing {lost}), event days {len(days)} "
                f"(new {len(days - days50)}), new events on top-50 A-days {sum(e['day'] in a_days for e in new)}; "
                f"projected A-days {exp_a:.0f}, B-days {exp_b:.0f}; MDE scale at equal per-day SD: "
                f"A {REGISTERED['mde_a'] * f_a * 100:.2f} pp, A-B >= {REGISTERED['mde_diff'] * max(f_a, f_b) * 100:.2f} pp; "
                f"rss {rss_mb():.0f} MB",
                flush=True,
            )
            by_year = Counter(vol.half_year(e["ts"])[:4] for e in new)
            print(f"top-{n}: new events by year {dict(sorted(by_year.items()))}", flush=True)
        print("COUNT COMPLETE", flush=True)
    finally:
        await rt.aclose()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kline-cache", default=str(vol.KLINE_CACHE))
    ap.add_argument("--top-n", type=int, action="append", required=True)
    ap.add_argument("--log", default="")
    a = ap.parse_args()
    if a.log:
        Path(a.log).expanduser().parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = open(Path(a.log).expanduser(), "a", buffering=1)  # noqa: SIM115
    asyncio.run(run(Path(a.kline_cache).expanduser(), sorted(set(a.top_n))))


if __name__ == "__main__":
    main()
