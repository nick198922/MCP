"""Post-listing mid-age decay short, pooled re-test: Binance events + Bybit-only listings (profit-search item 2).

Idea card: docs/ideas/IDEA-20261025-post-listing-midage-decay-short.md (one line under «Прогрес», 22.12.2026). This is
a count-only power check with NO registration: step 0 on 2026-10-28 failed the power gate on Binance alone (n 513, MDE
8.2 pp > 6 pp, ≈ 958 events needed). The free Bybit trade archive lists delisted contracts too
(``rt.bybit_public``), and Bybit v5 klines still answer for them, so Bybit-only assets could add events.

Stage ``count``: counts only. It lists the Bybit universe, drops stock/ETF/FX/commodity tokens (``is_tradfi_base``),
keeps assets that never had a Binance USDT-M perp (ticker match + ``BYBIT_BINANCE_ALIASES``; re-ticked assets outside
the map are not caught, so n is an upper bound), fetches their daily bars around the window (per-file cache), applies
the step-0 filters (d0 range, a bar at age 30, median turnover >= 5 M USD) and prints n, month clusters and the
PROJECTED MDE at the step-0 reference SD and ICC. It never computes a return, an SD of returns or any outcome. Result
on 22.12.2026 (after the critic's fixes): 1 181 folders, 191 never on Binance, Bybit-only adds 61 events (113 fail the
5 M turnover filter), the pool of all three sources (n 586) projects MDE 7.79 pp > 6 pp, so no registration and no
outcome stage were written. The k1d cache is keyed by symbol only (no window, no format version): reuse it only for
this window.

    uv run python scripts/verify_post_listing_midage_pool.py --stage count \
        --cache-dir ~/.cache/tradedesk-agents/post_listing_midage_pool
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import common_helpers as cmn  # noqa: E402

from tradedesk.analytics.funding_spread import normalize_asset  # noqa: E402
from tradedesk.analytics.listing_drift import DAY_MS, DailyBars, symbol_eligible  # noqa: E402
from tradedesk.analytics.post_listing_midage import (  # noqa: E402
    MIN_TURNOVER,
    bybit_kline_rows,
    bybit_only,
    is_tradfi_base,
    median_turnover,
    projected_mde,
    window_days,
)
from tradedesk.core.errors import ProviderError  # noqa: E402

D_FIRST = int(datetime(2022, 1, 1, tzinfo=UTC).timestamp()) // 86400
# Data end of this count-only check (no registration was written): last complete UTC day before the run
# (2026-12-21); an event counts only if its exit (close of age 89) is <= it.
DATA_END = int(datetime(2026, 12, 21, tzinfo=UTC).timestamp()) // 86400
BIN_OLD_LAST = int(datetime(2026, 6, 15, tzinfo=UTC).timestamp()) // 86400  # end of the step-0 Binance d0 range
PAUSE_S = 0.12


def ymd(day: int) -> str:
    return datetime.fromtimestamp(day * 86400, tz=UTC).strftime("%Y-%m-%d")


async def fetch_json(path: Path, go: Any) -> Any:
    """Per-file cache: read if valid, else fetch, write atomically (pid temp name) and return. ``None`` cached for
    ``data_unavailable``."""
    try:
        return json.loads(path.read_text())  # noqa: ASYNC240 - small cache file, sequential script
    except (OSError, ValueError):
        pass
    try:
        data = await go()
    except ProviderError as e:
        if e.reason != "data_unavailable":
            raise
        data = None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{__import__('os').getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)
    await asyncio.sleep(PAUSE_S)
    return data


async def stage_count(rt: Any, cache: Path, gate_json: Path, ld_cache: Path) -> dict[str, Any]:
    t_start = time.time()
    # Binance assets ever listed as a USDT-M perp (archive dirs, delisted included) + the listing_drift symbol cache.
    um = await fetch_json(cache / "binance_um_symbols.json", lambda: _data(rt.binance_vision.um_symbols()))
    syms_ld = cmn.read_json(ld_cache / "symbols.json") if (ld_cache / "symbols.json").exists() else []
    bin_syms = {s for s in (um or []) + list(syms_ld or []) if isinstance(s, str) and s.endswith("USDT")}
    bin_assets = {normalize_asset(s[:-4], "binanceusdm")[0] for s in bin_syms}
    print(f"binance USDT-M symbols ever: {len(bin_syms)} -> assets {len(bin_assets)}", flush=True)

    by_syms = await fetch_json(cache / "bybit_trading_symbols.json", lambda: _data(rt.bybit_public.trading_symbols()))
    funnel: Counter[str] = Counter()
    by_assets: dict[str, str] = {}
    for s in by_syms or []:
        base = s[:-4]
        if not symbol_eligible(s, None, None):
            funnel["not eligible (stable/wrapped/name)"] += 1
            continue
        if is_tradfi_base(base):
            funnel["tradfi base (stock/ETF/FX/commodity token)"] += 1
            continue
        by_assets[s] = normalize_asset(base, "bybit")[0]
    only_ticker = bybit_only(by_assets, bin_assets, aliases={})
    only = bybit_only(by_assets, bin_assets)  # + BYBIT_BINANCE_ALIASES (re-ticked assets)
    funnel["on Binance under another ticker (alias map)"] = len(only_ticker) - len(only)
    cmn.write_json(cache / "bybit_only_symbols.json", dict(sorted(only.items())))  # audit list, names only
    # one event per asset: earliest Bybit symbol of the asset (e.g. SHIB1000 vs 1000SHIB)
    print(
        f"bybit USDT folders: {len(by_syms or [])}; eligible {len(by_assets)}; never on Binance UM by ticker: "
        f"{len(only_ticker)}; after the alias map: {len(only)}",
        flush=True,
    )

    first: dict[str, int] = {}
    for i, s in enumerate(sorted(only)):
        days = await fetch_json(cache / "days" / f"{s}.json", lambda s=s: _data(rt.bybit_public.trading_days(s)))
        if days:
            first[s] = int(datetime.fromisoformat(days[0]).replace(tzinfo=UTC).timestamp()) // 86400
        else:
            funnel["no trading days in archive"] += 1
        if i % 100 == 0:
            print(f"  days {i}/{len(only)} rss {cmn.rss_mb():.0f} MB {time.time() - t_start:.0f}s", flush=True)
    per_asset: dict[str, str] = {}
    for s in sorted(first, key=lambda x: first[x]):
        per_asset.setdefault(only[s], s)
    funnel["duplicate symbol of an asset"] = len(first) - len(per_asset)

    events: list[dict[str, Any]] = []
    late_archive = 0
    for i, (a, s) in enumerate(sorted(per_asset.items())):
        d0 = first[s]
        if d0 < D_FIRST:
            funnel["d0 before 2022-01-01"] += 1
            continue
        E, X = window_days(d0)
        if X > DATA_END:
            funnel["window not completed by 2026-12-21"] += 1
            continue
        start_ms, end_ms = (d0 - 10) * DAY_MS, (X + 1) * DAY_MS - 1
        raw = await fetch_json(
            cache / "k1d" / f"{s}.json",
            lambda s=s, a0=start_ms, a1=end_ms: _kline(rt, s, a0, a1),
        )
        b = DailyBars.from_rows(bybit_kline_rows(raw or []))
        if b.first is None:
            funnel["no daily bars"] += 1
            continue
        if b.first < d0:
            late_archive += 1  # trade archive starts after the first kline: take the kline day as d0
            d0 = b.first
            E, X = window_days(d0)
            if d0 < D_FIRST:
                funnel["d0 before 2022-01-01"] += 1
                continue
        if E not in b.open:
            funnel["no bar at age 30 (delisted/halted)"] += 1
            continue
        to = median_turnover(b.qv, E)
        if to is None or to < MIN_TURNOVER:
            funnel["median turnover < 5M USD (or < 20 days)"] += 1
            continue
        funnel["IN"] += 1
        events.append({"symbol": s, "asset": a, "d0": ymd(d0), "month": ymd(d0)[:7], "turnover_med": round(to)})
        if i % 100 == 0:
            print(f"  klines {i}/{len(per_asset)} rss {cmn.rss_mb():.0f} MB {time.time() - t_start:.0f}s", flush=True)

    gate = cmn.read_json(gate_json)
    bin_months = [e["month"] for e in gate.get("events", []) if isinstance(e, dict) and "month" in e]
    # Binance events after the step-0 range (d0 2026-06-16 .. exit by DATA_END), from the listing_drift events cache
    # (t0 < 2026-09-16 there, so d0 2026-09-16..23 are not counted yet).
    import verify_listing_drift as ld

    new_bin: list[str] = []
    for e in ld.build_events(ld_cache)[0]:
        d0 = int(e["t0"]) // DAY_MS
        if BIN_OLD_LAST < d0 and window_days(d0)[1] <= DATA_END:
            new_bin.append(ymd(d0)[:7])
    by_months = [e["month"] for e in events]
    by_year = Counter(m[:4] for m in by_months)
    print(f"bybit-only funnel: {dict(funnel)}; trade archive later than first kline: {late_archive}")
    print(f"bybit-only events by year: {dict(sorted(by_year.items()))}")
    rows = [
        ("binance step-0 (n 513)", bin_months),
        ("binance new d0 2026-06-16.. (no turnover filter yet)", new_bin),
        ("bybit-only", by_months),
        ("pool: binance step-0 + bybit-only", bin_months + by_months),
        ("pool: all three", bin_months + new_bin + by_months),
    ]
    print("\nPROJECTED MDE at reference SD 49.8 pp, ICC 0.051 (counts only; gate 6 pp):")
    proj = {}
    for label, months in rows:
        m = projected_mde(months) if len(months) > 1 else float("inf")
        proj[label] = {"n": len(months), "months": len(set(months)), "mde": m}
        print(f"  {label:<55} n={len(months):5d} months={len(set(months)):3d} MDE={m * 100:5.2f}pp")
    out = {"funnel": dict(funnel), "late_archive": late_archive, "events": events, "projection": proj}
    cmn.write_json(cache / "count.json", out)
    print(f"count.json written; {time.time() - t_start:.0f}s, peak RSS {cmn.rss_mb():.0f} MB")
    return out


async def _data(coro: Any) -> Any:
    return (await coro).data


async def _kline(rt: Any, symbol: str, start_ms: int, end_ms: int) -> Any:
    f = await rt.exchanges.public_get(
        "bybit",
        "publicGetV5MarketKline",
        {"category": "linear", "symbol": symbol, "interval": "D", "start": start_ms, "end": end_ms, "limit": 1000},
    )
    res = (f.data or {}).get("result") or {}
    return res.get("list") or []


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    base = Path.home() / ".cache/tradedesk-agents"
    ap.add_argument("--stage", choices=["count"], required=True)
    ap.add_argument("--cache-dir", type=Path, default=base / "post_listing_midage_pool")
    ap.add_argument("--gate-json", type=Path, default=base / "post_listing_midage" / "gate.json")
    ap.add_argument("--ld-cache", type=Path, default=base / "listing_drift")
    a = ap.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from tradedesk.server import build_server

    _, rt = build_server()
    asyncio.run(stage_count(rt, a.cache_dir.expanduser(), a.gate_json.expanduser(), a.ld_cache.expanduser()))


if __name__ == "__main__":
    main()
