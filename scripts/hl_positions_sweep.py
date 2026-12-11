"""Sweep of real Hyperliquid positions with their liquidation prices (free public API), for a liquidation map.

    uv run python scripts/hl_positions_sweep.py [--mode auto|full|core] [--out ~/private/data/hl_positions]

The stats leaderboard (refreshed once a UTC day) lists every account with its value; accounts worth >= --min-account
(default $10k, largest first) are asked for ``clearinghouseState`` one by one and their BTC, ETH and SOL positions kept.
A full sweep of ~16 000 accounts at 4.5 requests a second (half the IP limit of 1200 weight a minute, weight 2 per
request; other jobs share the IP) takes about an hour, so ``auto`` runs a full sweep when the last one is older than
23 h and otherwise a ``core`` sweep: the accounts that held >= 95 % of each coin's notional in the last full sweep
(``analytics.hl_liq_map.core_accounts``). Run hourly by ``deploy/user-units/tradedesk-hl-positions.timer``.

Output, outside git (public on-chain data, kept for own research):
- ``<out>/<YYYY-MM-DD>/<HHMM>.jsonl.gz``: one position a line (addr, coin, side, size, entry_px, liq_px, lev_type, lev,
  margin_used, value_usd), UTC time of the sweep start;
- ``<out>/<YYYY-MM-DD>/<HHMM>.summary.json``: mode, accounts asked and failed, duration, mark and open interest per
  coin, coverage (swept long / short size against open interest) and the liquidation map (0.1 % bins of the mark).
Network only through ``core.http.Http`` (providers.hyperliquid). No key, no orders.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn

from tradedesk.analytics import hl_liq_map as lm
from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers import hyperliquid as hl

COINS = ("BTC", "ETH", "SOL")
OUT = Path.home() / "private" / "data" / "hl_positions"
RATE = 4.5  # requests a second: weight 2 each -> 540 of the IP's 1200 a minute
FULL_EVERY_S = 23 * 3600
WORKERS = 6


def client() -> hl.Hyperliquid:
    return hl.Hyperliquid(
        Http("hyperliquid", hl.BASE_URL, rate=RATE, burst=2, timeout=20.0, retries=3, backoff_base=1.0),
        stats=Http("hyperliquid:stats", hl.STATS_URL, rate=1, burst=1, timeout=180.0, retries=2),
    )


def read_json(p: Path) -> Any:
    return json.loads(p.read_text()) if p.exists() else None


async def addresses(h: hl.Hyperliquid, out: Path, min_account: float, today: str) -> list[str]:
    """Accounts worth >= min_account, largest first; the leaderboard is downloaded at most once a UTC day."""
    p = out / "addresses.json"
    cached = read_json(p)
    if cached and cached.get("day") == today and cached.get("min_account") == min_account:
        return cached["addrs"]
    rows = hl.parse_leaderboard((await h.leaderboard()).data, min_account)
    addrs = [r["account"] for r in sorted(rows, key=lambda r: (-r["account_value"], r["account"])) if hl.is_address(r["account"])]
    cmn.write_json(p, {"day": today, "min_account": min_account, "addrs": addrs})
    return addrs


async def sweep(h: hl.Hyperliquid, addrs: list[str]) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    failed = 0
    queue: asyncio.Queue[str] = asyncio.Queue()
    for a in addrs:
        queue.put_nowait(a)

    async def worker() -> None:
        nonlocal failed
        while not queue.empty():
            a = queue.get_nowait()
            try:
                st = (await h.clearinghouse_state(a)).data
                rows.extend({"addr": a, **r} for r in hl.parse_position_rows(st, COINS))
            except ProviderError:
                failed += 1

    await asyncio.gather(*[worker() for _ in range(WORKERS)])
    return rows, failed


def save_rows(p: Path, rows: list[dict[str, Any]]) -> None:
    tmp = cmn.unique_tmp(p)
    try:
        with gzip.open(tmp, "wt") as f:
            f.writelines(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def run(args: argparse.Namespace) -> int:
    out: Path = args.out
    h = client()
    t0 = time.time()
    start = datetime.now(UTC)
    try:
        ctx = {r["coin"]: r for r in (await h.asset_contexts()).data if r["coin"] in COINS}
        last = read_json(out / "last_full.json") or {}
        core = read_json(out / "core.json") or {}
        mode = args.mode
        if mode == "auto":
            mode = "full" if time.time() - last.get("ts", 0) > FULL_EVERY_S or not core.get("addrs") else "core"
        if mode == "full":
            addrs = await addresses(h, out, args.min_account, start.strftime("%Y-%m-%d"))
        else:
            addrs = core["addrs"]
        rows, failed = await sweep(h, addrs)
    except ProviderError as e:
        print(f"hyperliquid: {e.reason}: {e.detail}", file=sys.stderr)
        return 1
    finally:
        await h.aclose()
    marks = {c: ctx[c]["mark_px"] for c in COINS}
    day = out / start.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    stem = start.strftime("%H%M")
    save_rows(day / f"{stem}.jsonl.gz", rows)
    summary = {
        "ts": int(start.timestamp()),
        "mode": mode,
        "accounts": len(addrs),
        "failed": failed,
        "positions": len(rows),
        "duration_s": round(time.time() - t0),
        "marks": marks,
        "open_interest": {c: ctx[c]["open_interest"] for c in COINS},
        "coverage": {c: lm.coverage(rows, c, ctx[c]["open_interest"]) for c in COINS},
        "maps": {c: lm.liq_map(rows, c, marks[c]) for c in COINS},
    }
    cmn.write_json(day / f"{stem}.summary.json", summary)
    if mode == "full" and failed <= 0.05 * max(1, len(addrs)):
        cmn.write_json(out / "core.json", {"ts": summary["ts"], "addrs": lm.core_accounts(rows, COINS, marks)})
        cmn.write_json(out / "last_full.json", {"ts": summary["ts"], "accounts": len(addrs)})
    cov = summary["coverage"]["BTC"]
    print(
        f"{mode}: {len(addrs)} accounts, {failed} failed, {len(rows)} positions, {summary['duration_s']} s; "
        f"BTC long {cov['long_share']:.1%} / short {cov['short_share']:.1%} of OI",
        flush=True,
    )
    return 0 if failed <= 0.2 * max(1, len(addrs)) else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mode", choices=("auto", "full", "core"), default="auto")
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--min-account", type=float, default=10_000.0)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
