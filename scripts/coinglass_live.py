"""Minute snapshots of CoinGlass series that update inside the open 4h bar (Hobbyist plan), until the plan ends.

    uv run python scripts/coinglass_live.py [--out ~/private/data/coinglass/live] [--once]

Live check 2026-12-11: the unfinished 4h bar of the aggregated order-book depth (spot and futures, sum of venues),
aggregated taker volume and aggregated liquidations changes every one to two minutes, so polling it once a minute gives
minute-level series that the plan does not sell as history (Hobbyist history is 4h at best): depth = the latest
snapshot, taker and liquidations = running totals since the bar open (differences give per-minute flow; they reset at
00/04/08/12/16/20 UTC). Heatmaps, large limit orders and footprint are refused on this plan ("Upgrade plan").

One line per request to ``<out>/<YYYY-MM-DD>.jsonl`` (UTC day of the poll): ``{"t": poll ms, "k": series, "rows": the
last two bars}`` or ``{"t", "k", "err": reason}``. About 20 requests a minute, under the 30 a minute of the plan. Exits 0
when the key is refused (plan over) and leaves ``<out>/.plan_over``. Run by the user timer
``deploy/user-units/tradedesk-coinglass-live.timer`` with ``--once`` every minute (one round takes about 45 s). Key and HTTP client: ``coinglass_pull`` (key only in the header, never printed).
Personal research only: the data stays outside git.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import coinglass_pull as cgp

from tradedesk.core.errors import ProviderError

OUT = cgp.OUT_DIR / "live"
PLAN_OVER = ".plan_over"  # written when the key is refused; the user unit does not start while it exists
SPOT, PERP = cgp.SPOT_VENUES, cgp.PERP_VENUES
DEPTH = "/api/{}/orderbook/aggregated-ask-bids-history"


def series() -> list[tuple[str, str, dict[str, str]]]:
    """(name, path, params) polled every minute, BTC first and widest."""
    out: list[tuple[str, str, dict[str, str]]] = []
    for coin, ranges in (("BTC", ("0.5", "1", "2")), ("ETH", ("1",)), ("SOL", ("1",))):
        for rng in ranges:
            out.append((f"depth_spot_all_{coin}_r{rng}", DEPTH.format("spot"), {"exchange_list": "ALL", "symbol": coin, "range": rng}))
        out.append((f"depth_futures_all_{coin}_r1", DEPTH.format("futures"), {"exchange_list": "ALL", "symbol": coin, "range": "1"}))
        out.append((f"taker_spot_{coin}", "/api/spot/aggregated-taker-buy-sell-volume/history", {"exchange_list": SPOT, "symbol": coin}))
        out.append(
            (f"taker_futures_{coin}", "/api/futures/aggregated-taker-buy-sell-volume/history", {"exchange_list": PERP, "symbol": coin})
        )
        out.append((f"liquidations_{coin}", "/api/futures/liquidation/aggregated-history", {"exchange_list": PERP, "symbol": coin}))
    out += [
        ("depth_spot_binance_BTC_r1", DEPTH.format("spot"), {"exchange_list": "Binance", "symbol": "BTC", "range": "1"}),
        ("depth_spot_coinbase_BTC_r1", "/api/spot/orderbook/ask-bids-history", {"exchange": "Coinbase", "symbol": "BTC-USD", "range": "1"}),
    ]
    return out


async def poll(http: Any, name: str, path: str, params: dict[str, str]) -> dict[str, Any]:
    now = int(time.time() * 1000)
    q = {**params, "interval": "4h", "limit": 2, "start_time": now - 9 * 3_600_000, "end_time": now}
    try:
        rows = await cgp.get(http, path, q)
        return {"t": now, "k": name, "rows": (rows or [])[-2:]}
    except ProviderError as e:
        return {"t": now, "k": name, "err": e.reason}


def write(out: Path, recs: list[dict[str, Any]]) -> None:
    day = time.strftime("%Y-%m-%d", time.gmtime(recs[0]["t"] / 1000))
    with (out / f"{day}.jsonl").open("a") as f:
        f.writelines(json.dumps(r, separators=(",", ":")) + "\n" for r in recs)


async def main(out: Path, once: bool) -> int:
    key = cgp.load_key()
    if not key:
        print("no CoinGlass key", file=sys.stderr)
        return 1
    http = cgp.client(key, retries=1)
    try:
        while True:
            recs = [await poll(http, *s) for s in series()]
            write(out, recs)
            errs = [r["err"] for r in recs if "err" in r]
            if errs and all(e in ("auth", "provider_tier") for e in errs) and len(errs) == len(recs):
                print("key refused on every series: plan over, stopping", flush=True)
                (out / PLAN_OVER).touch()
                return 0
            if errs:
                print(time.strftime("%H:%M"), "errors", errs, flush=True)
            if once:
                return 0
            await asyncio.sleep(60 - time.time() % 60 + 3)
    finally:
        await http.aclose()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--once", action="store_true")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    sys.exit(asyncio.run(main(a.out, a.once)))
