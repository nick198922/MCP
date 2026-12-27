#!/usr/bin/env python3
"""Calibration of the modelled liquidation map (card docs/ideas/IDEA-20261211-free-liq-map.md, item 2, pre-registered).

Stages:
  fetch  - Binance USD-M daily `metrics` and 1m klines of BTCUSDT / ETHUSDT into the per-file cache (rt.binance_vision).
           Each metrics file is timed by its own stamp lag against that day's 1m closes (the liquidation_map tool's
           rule): Binance reissued the archive file by file in 2026-12 and the two versions stamp the same snapshot
           5 min apart, so a cache filled on different dates mixes both. A day with no klines or an undecided lag is
           skipped and printed, never timed by the first-version rule.
  smoke  - coverage only (map days, metrics, Hyperliquid runs, liquidation event counts) and the card's known number;
           prints no metric (no rho, no share).
  run    - the registered metrics (a) Spearman vs Hyperliquid and (b) top-decile share vs the naive map, gates, per-asset
           table, sanity checks; rows to <cache>/run_rows.json, summary to <cache>/run.txt.
  refit  - only if a gate failed: the one registered refit of the leverage buckets (first half fit, second half test).

Data: metrics through providers (build_server -> rt.binance_vision); the live store read-only (`liquidations` with
sqlite3 mode=ro, Hyperliquid positions with Store.trader_positions_as_of on a mode=ro connection). No raw httpx.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import functools
import logging
import math
import sqlite3
import sys
import time
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common_helpers import connect_ro, needs_fetch, read_json, rss_mb, write_json  # noqa: E402

from tradedesk.analytics import hl_liq_map, liq_map_model  # noqa: E402
from tradedesk.analytics import liq_map_calibration as cal  # noqa: E402
from tradedesk.analytics.liquidation_rows import binance_coinm_base  # noqa: E402
from tradedesk.analytics.oi_depth_fragility import mean_ci_wider  # noqa: E402
from tradedesk.analytics.stop_management import cochran_q  # noqa: E402
from tradedesk.core.errors import ProviderError  # noqa: E402
from tradedesk.server import build_server  # noqa: E402
from tradedesk.store.db import Store  # noqa: E402
from tradedesk.tools.liq_map import _file_times  # noqa: E402

DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
COINS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
LOOKBACK = 30
FIRST_BINANCE = date(2026, 10, 18)  # first full day of the stream (secondary Binance-only row)
FIRST_ALL = date(2026, 10, 29)  # Bybit / OKX rows 17-28.10 are wrong (docs/knowledge/data-sources.md)
PERPS = {
    "BTC": {"binanceusdm": ("BTCUSDT", "BTCUSDC", "BTCUSD_PERP"), "bybit": ("BTCUSDT",), "okx": ("BTC-USDT-SWAP", "BTC-USD-SWAP")},
    "ETH": {"binanceusdm": ("ETHUSDT", "ETHUSDC", "ETHUSD_PERP"), "bybit": ("ETHUSDT",), "okx": ("ETH-USDT-SWAP", "ETH-USD-SWAP")},
}
FIRST_CLEAN = date(2026, 11, 29)  # first map day whose 24 h window is wholly after the Binance parser fix (28.11 ~05:20)
PARSER_FIX = date(2026, 11, 28)
COINM_FIX = date(2026, 12, 5)
# (label, event sources, first map day, role). Registration fix 2026-12-12: primary = Bybit + OKX over the whole period.
LABELS = (
    ("primary", ("bybit", "okx"), FIRST_ALL, "primary: Bybit + OKX perps"),
    ("clean_all", ("binance_clean", "bybit", "okx"), FIRST_CLEAN, "reference: Binance(clean) + Bybit + OKX"),
    ("binance_clean", ("binance_clean",), FIRST_CLEAN, "reference: Binance(clean) only"),
    ("bybit_shift", ("bybit_shift", "okx"), FIRST_ALL, "reference: Bybit(price -> trigger, mm 0.005) + OKX"),
    ("void_all", ("binance_raw", "bybit", "okx"), FIRST_ALL, "VOID, comparison only: Binance(raw) + Bybit + OKX (first run)"),
)
PRIMARY = "primary"
KNOWN_DAY = date(2026, 12, 11)  # card's known number: BTC map at 11.12 00:00, 8 640 points, untracked ~4.85 %
HL_MAX_AGE_S = 3 * 3600
HL_MIN_SHARE = 0.9
MIN_NONEMPTY = 5
AT_SLACK_S = 600
CACHE_VERSION = 1
NO_KLINES = "no 1m klines"
LAG_UNDECIDED = "stamp lag undecided"


def day_s(d: date) -> float:
    return datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()


def iso(d: date) -> str:
    return d.isoformat()


def metrics_path(cache: Path, sym: str, d: date) -> Path:
    return cache / "metrics" / sym / f"{iso(d)}.json"


def klines_path(cache: Path, sym: str, d: date) -> Path:
    return cache / "klines_1m" / sym / f"{iso(d)}.json"


CACHE_PATHS = {"metrics": metrics_path, "klines_1m": klines_path}


# ---------------------------------------------------------------- fetch


async def stage_fetch(cache: Path, first: date, last: date) -> None:
    _, rt = build_server()
    jobs = [(s, first + timedelta(days=i)) for s in COINS.values() for i in range((last - first).days + 1)]
    todo = [(k, s, d) for k, path in CACHE_PATHS.items() for s, d in jobs if needs_fetch(path(cache, s, d))]
    print(f"metrics + 1m klines: {2 * len(jobs)} files, {len(todo)} to fetch", flush=True)
    sem = asyncio.Semaphore(8)
    t0 = time.time()
    done = 0

    async def one(kind: str, sym: str, d: date) -> None:
        nonlocal done
        p = CACHE_PATHS[kind](cache, sym, d)
        # a recent day may simply not be published yet: its 404 is expected (not a provider failure in health)
        old = d < datetime.now(UTC).date() - timedelta(days=3)
        async with sem:
            try:
                if kind == "metrics":
                    rows = (await rt.binance_vision.um_metrics_daily(sym, iso(d), expect_404=not old)).data
                else:
                    # [open_ms, open, high, low, close]: the day's 1m closes give the metrics file's own stamp lag
                    rows = [x[:5] for x in (await rt.binance_vision.um_klines_daily(sym, "1m", iso(d), expect_404=not old)).data]
                write_json(p, {"v": CACHE_VERSION, "rows": rows})
            except ProviderError as e:
                # a recent day: no "missing" marker, so a later fetch tries again
                if e.reason == "data_unavailable" and old:
                    write_json(p, {"v": CACHE_VERSION, "missing": e.reason})
                else:
                    print(f"  {kind} {sym} {d}: {e.reason} {e.detail}", flush=True)
            done += 1
            if done % 40 == 0:
                print(f"  {done}/{len(todo)} {time.time() - t0:.0f}s rss {rss_mb():.0f} MB", flush=True)

    try:
        await asyncio.gather(*(one(k, s, d) for k, s, d in todo))
    finally:
        await rt.aclose()
    print(f"fetch done {time.time() - t0:.0f}s rss {rss_mb():.0f} MB", flush=True)


# ---------------------------------------------------------------- loaders


def _cached_rows(p: Path) -> list | None:
    if needs_fetch(p):
        return None
    j = read_json(p)
    return j.get("rows") if isinstance(j, dict) else None


def load_rows(cache: Path, sym: str, d: date) -> list | None:
    return _cached_rows(metrics_path(cache, sym, d))


@functools.cache
def timed_day(cache: Path, sym: str, d: date) -> tuple[list, np.ndarray] | str | None:
    """Rows of one cached daily metrics file and their observation times (epoch ms) from that file's own stamp lag
    against the day's cached 1m closes (``tools.liq_map._file_times``, the liquidation_map tool's rule). None: no
    metrics file; a str (NO_KLINES / LAG_UNDECIDED): the day is skipped, never timed by the first-version rule.
    Cached per process: the cache files do not change within a stage and refit rebuilds each map many times."""
    rows = load_rows(cache, sym, d)
    if not rows:
        return None
    k1m = _cached_rows(klines_path(cache, sym, d))
    if not k1m:
        return NO_KLINES
    obs, _ = _file_times(rows, k1m)
    return LAG_UNDECIDED if obs is None else (rows, obs)


def series_for(cache: Path, sym: str, d: date) -> tuple[list, list, list, int, dict[str, list[str]]]:
    """Series of days D-30..D-1 (each file timed by its own stamp lag), the number of those days used, and the days
    skipped per reason (metrics present, but no 1m klines or an undecided lag)."""
    rows: list = []
    times: list[np.ndarray] = []
    skipped: dict[str, list[str]] = {}
    for i in range(LOOKBACK, 0, -1):
        day = d - timedelta(days=i)
        got = timed_day(cache, sym, day)
        if isinstance(got, str):
            skipped.setdefault(got, []).append(iso(day))
        elif got is not None:
            rows.extend(got[0])
            times.append(got[1])
    if not rows:
        return [], [], [], 0, skipped
    ts, oi, px = liq_map_model.series_from_metrics(rows, obs_ms=np.concatenate(times))
    return ts, oi, px, len(times), skipped


def _ev(r: dict[str, Any], price: float | None = None) -> tuple[float, float, str, float]:
    return (float(r["ts"]), float(price if price is not None else (r["price"] or 0)), str(r["side"]), float(r["notional_usd"] or 0))


def load_events(coin: str, t_from: float) -> tuple[dict[str, list[tuple[float, float, str, float]]], dict[str, Any]]:
    """Liquidation event sources, each sorted by ts as (ts, price, side, notional_usd), and the cleaning counts.

    Sources (registration fix 2026-12-12): binance_raw (every stored Binance row as is: the void old row only),
    binance_clean (old-parser rows left out, COIN-M corrected: cal.clean_liquidation_rows), bybit, bybit_shift (Bybit
    bankruptcy price moved to the trigger level, reference), okx."""
    con = connect_ro(DB)
    con.row_factory = sqlite3.Row
    out: dict[str, list] = {}
    stats: dict[str, Any] = {}
    try:
        for venue, syms in PERPS[coin].items():
            q = (
                "SELECT ts, venue, symbol, side, qty, price, notional_usd, qty_src FROM liquidations WHERE venue = ? "
                f"AND ts >= ? AND symbol IN ({','.join('?' * len(syms))}) ORDER BY ts"
            )
            rows = [dict(r) for r in con.execute(q, (venue, t_from, *syms))]
            if venue == "binanceusdm":
                out["binance_raw"] = [_ev(r) for r in rows]
                c = cal.clean_liquidation_rows(rows)
                out["binance_clean"] = [_ev(r) for r in c["rows"]]
                stats = {k: v for k, v in c.items() if k != "rows"}
                # COIN-M rows per day (raw stored USD vs USD after the fix), for the venue table
                stats["coinm"] = [
                    (float(r["ts"]), float(r["notional_usd"] or 0), r.get("qty_src"))
                    for r in rows
                    if binance_coinm_base(r["symbol"]) is not None
                ]
                stats["coinm_fixed"] = [(float(r["ts"]), float(r["notional_usd"])) for r in c["rows"] if r.get("coinm_corrected")]
                stats["old_ts"] = [float(r["ts"]) for r in rows if r.get("qty_src") is None]
            elif venue == "bybit":
                out["bybit"] = [_ev(r) for r in rows]
                out["bybit_shift"] = [_ev(r, cal.bybit_trigger_price(float(r["price"] or 0), str(r["side"]))) for r in rows]
            else:
                out[venue] = [_ev(r) for r in rows]
    finally:
        con.close()
    return out, stats


class EventIndex:
    def __init__(self, ev: list[tuple[float, float, str, float]]) -> None:
        self.ev = ev
        self.ts = [e[0] for e in ev]

    def slice(self, t0: float, t1: float) -> list:
        return self.ev[bisect.bisect_left(self.ts, t0) : bisect.bisect_left(self.ts, t1)]


async def open_store_ro() -> Store:
    st = Store(DB)
    # Read-only connection on the production store: Store.init() would switch WAL and migrate (writes), so the
    # connection is attached directly; trader_positions_as_of only reads.
    st._conn = await aiosqlite.connect(f"file:{urllib.parse.quote(DB)}?mode=ro", uri=True)
    return st


def hl_rows(got: dict[str, Any], coin: str) -> list[dict[str, Any]]:
    rows = []
    for x in got["rows"]:
        size, liq = x.get("size"), x.get("liq_px")
        if size is None or not math.isfinite(float(size)) or float(size) <= 0 or x.get("side") not in ("long", "short"):
            continue
        rows.append(
            {
                "coin": coin,
                "side": x["side"],
                "size": float(size),
                "liq_px": float(liq) if liq is not None else None,
                "value_usd": x.get("value_usd"),
                "ts": x.get("ts"),
            }
        )
    return rows


def map_days(cache: Path, last: date) -> list[date]:
    return [FIRST_BINANCE + timedelta(days=i) for i in range((last - FIRST_BINANCE).days + 1)]


def last_map_day(now: datetime) -> date:
    """Last D whose 24 h window has ended (with 1 h for the stream to land) and whose D-1 archive file can exist."""
    return (now - timedelta(hours=25)).date()


# ---------------------------------------------------------------- per-map computation


def build_map(cache: Path, coin: str, d: date, buckets=liq_map_model.LEVERAGE_BUCKETS) -> dict[str, Any]:
    """The model and naive maps at D 00:00 ("m", "naive", "at_ts"; absent when there is no series) with "loaded",
    "skipped" (series_for) and "ok" (a map whose last point is within AT_SLACK_S of D 00:00)."""
    ts, oi, px, loaded, skipped = series_for(cache, COINS[coin], d)
    now = day_s(d)
    out: dict[str, Any] = {"loaded": loaded, "skipped": skipped, "ok": False}
    if not ts:
        return out
    try:
        m = liq_map_model.model_map(ts, oi, px, now=now, buckets=buckets)
        nv = cal.naive_map(ts, px, now=now, buckets=buckets)
    except ValueError:
        return out
    # the naive map is binned around the model's price (same last point)
    return {**out, "m": m, "naive": nv, "at_ts": m["ts"], "ok": m["ts"] >= now - AT_SLACK_S}


def excluded_reason(b: dict[str, Any], d: date) -> str | None:
    """Why the map of day ``d`` is left out of the run, or None when it is in."""
    if b["ok"]:
        return None
    d1 = iso(d - timedelta(days=1))
    why = next((k for k, days in b["skipped"].items() if d1 in days), None)
    return f"D-1 metrics file skipped: {why}" if why else "no metrics series at D 00:00"


def skip_lines(rows: list[dict[str, Any]]) -> list[str]:
    """Distinct (coin, day) metrics files skipped by the stamp-lag rule over all maps of the run, with the reason."""
    skips = sorted({(r["coin"], day, why) for r in rows for why, days in r.get("days_skipped", {}).items() for day in days})
    n = {why: sum(1 for s in skips if s[2] == why) for why in (NO_KLINES, LAG_UNDECIDED)}
    head = (
        "archive days skipped (each metrics file timed by its own stamp lag against 1m closes, never the first-version "
        f"rule): {len(skips)} file-days ({NO_KLINES} {n[NO_KLINES]}, {LAG_UNDECIDED} {n[LAG_UNDECIDED]})"
    )
    return [head, *(f"  skipped {coin} {day}: {why}" for coin, day, why in skips)]


TABLE_SOURCES = ("binance_raw", "binance_clean", "bybit", "okx")


def accumulate_days(acc: dict[str, Any], ev: dict[str, EventIndex], stats: dict[str, Any], days: list[date]) -> None:
    """Per calendar day (UTC) and source: events, USD, timestamps (for gaps, merged over coins); COIN-M USD raw / fixed
    and old-parser rows of Binance. Summed over coins into ``acc``."""
    for d in days:
        t0, t1 = day_s(d), day_s(d) + cal.DAY_S
        k = iso(d)
        for s in TABLE_SOURCES:
            evs = ev[s].slice(t0, t1)
            a = acc.setdefault((k, s), {"n": 0, "usd": 0.0, "ts": []})
            a["n"] += len(evs)
            a["usd"] += sum(e[3] for e in evs)
            a["ts"].extend(e[0] for e in evs)
        c = acc.setdefault((k, "coinm"), {"n": 0, "raw": 0.0, "fixed": 0.0, "old": 0})
        c["n"] += sum(1 for ts, _, _ in stats.get("coinm", []) if t0 <= ts < t1)
        c["raw"] += sum(u for ts, u, _ in stats.get("coinm", []) if t0 <= ts < t1)
        c["fixed"] += sum(u for ts, u in stats.get("coinm_fixed", []) if t0 <= ts < t1)
        c["old"] += sum(1 for ts in stats.get("old_ts", []) if t0 <= ts < t1)


def day_table(acc: dict[str, Any], days: list[date]) -> list[dict[str, Any]]:
    out = []
    for d in days:
        k = iso(d)
        t0, t1 = day_s(d), day_s(d) + cal.DAY_S
        row: dict[str, Any] = {"date": k}
        for s in TABLE_SOURCES:
            a = acc[(k, s)]
            row[s] = {"n": a["n"], "usd": a["usd"], "gap_h": cal.max_gap_s(sorted(a["ts"]), t0, t1) / 3600}
        row["coinm"] = acc[(k, "coinm")]
        out.append(row)
    return out


async def compute_rows(cache: Path, last: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    st = await open_store_ro()
    rows: list[dict[str, Any]] = []
    acc: dict[Any, Any] = {}
    clean_stats: dict[str, Any] = {}
    try:
        for coin in COINS:
            srcs, stats = load_events(coin, day_s(FIRST_BINANCE) - 3600)
            ev = {v: EventIndex(e) for v, e in srcs.items()}
            del srcs
            accumulate_days(acc, ev, stats, map_days(cache, last))
            clean_stats[coin] = {k: v for k, v in stats.items() if k not in ("coinm", "coinm_fixed", "old_ts")}
            for d in map_days(cache, last):
                t_build = time.time()
                b = build_map(cache, coin, d)
                row: dict[str, Any] = {"coin": coin, "date": iso(d), "days_skipped": b["skipped"]}
                why = excluded_reason(b, d)
                if why:
                    row["excluded"] = why
                    rows.append(row)
                    continue
                m, at = b["m"], b["at_ts"]
                mc, nc = cal.cells(m), cal.cells(b["naive"])
                row.update(
                    at_ts=at,
                    price=m["price"],
                    points=m["points"],
                    untracked_share=m["untracked_share"],
                    days_loaded=b["loaded"],
                    model_cells=mc.tolist(),
                    naive_cells=nc.tolist(),
                )
                # (b) real liquidations, next 24 h
                for label, venues, first, _ in LABELS:
                    if d < first:
                        continue
                    evs = [e for v in venues for e in ev[v].slice(at, at + cal.DAY_S)]
                    rc = cal.real_cells(evs, m["price"], at)
                    row[f"real_{label}"] = {
                        "cells": rc["cells"].tolist(),
                        "outside": rc["outside"],
                        "n": rc["n"],
                        "n_outside": rc["n_outside"],
                        "per_venue_n": {v: len(ev[v].slice(at, at + cal.DAY_S)) for v in venues},
                        "near": [e[1] for e in evs if e[0] < at + 3600][:200],
                    }
                # (a) Hyperliquid
                got = await st.trader_positions_as_of("hyperliquid", [coin], int(at), HL_MAX_AGE_S, min_share=HL_MIN_SHARE)
                if got is None:
                    row["hl"] = None
                else:
                    hr = hl_rows(got, coin)
                    hm = hl_liq_map.liq_map(hr, coin, m["price"], bin_frac=cal.BIN_FRAC, max_dist=cal.WINDOW)
                    hc = cal.cells(hm)
                    in_win = float(hc.sum())
                    beyond = sum(hm["beyond_below"]) + sum(hm["beyond_above"])
                    fresh_px = [
                        float(x["value_usd"]) / x["size"]
                        for x in hr
                        if x.get("value_usd") and x.get("ts") and at - float(x["ts"]) <= HL_MAX_AGE_S
                    ]
                    row["hl"] = {
                        "run_ts": got["run_ts"],
                        "accounts": got["accounts"],
                        "intended": got["intended"],
                        "positions": hm["positions"],
                        "cells": hc.tolist(),
                        "in_window_usd": in_win,
                        "beyond_usd": beyond,
                        "safe_usd": hm["safe_long_usd"] + hm["safe_short_usd"],
                        "fresh_px_median": float(np.median(fresh_px)) if fresh_px else None,
                    }
                row["sec"] = round(time.time() - t_build, 2)
                rows.append(row)
            print(f"  {coin}: {sum(1 for r in rows if r['coin'] == coin)} map days, rss {rss_mb():.0f} MB", flush=True)
    finally:
        await st.conn.close()
    return rows, {"days": day_table(acc, map_days(cache, last)), "clean": clean_stats}


# ---------------------------------------------------------------- metrics from rows


def rho_rows(rows: list[dict[str, Any]], key: str = "model_cells", *, cells_mode: bool = False) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        hl = r.get("hl")
        if not hl or key not in r:
            continue
        mb = np.array(r[key]) if cells_mode else cal.per_bin(np.array(r[key]))
        hb = np.array(hl["cells"]) if cells_mode else cal.per_bin(np.array(hl["cells"]))
        ne_m, ne_h = int((cal.per_bin(np.array(r[key])) > 0).sum()), int((cal.per_bin(np.array(hl["cells"])) > 0).sum())
        inc = ne_m >= MIN_NONEMPTY and ne_h >= MIN_NONEMPTY
        out.append(
            {
                "coin": r["coin"],
                "date": r["date"],
                "included": inc,
                "ne_m": ne_m,
                "ne_h": ne_h,
                "rho": cal.spearman(mb, hb) if inc else math.nan,
            }
        )
    return out


def share_rows(rows: list[dict[str, Any]], label: str, key: str = "model_cells") -> list[dict[str, Any]]:
    out = []
    for r in rows:
        real = r.get(f"real_{label}")
        if not real or key not in r:
            continue
        rc = np.array(real["cells"])
        if rc.sum() <= 0:
            continue
        out.append(
            {
                "coin": r["coin"],
                "date": r["date"],
                "model": cal.top_share(np.array(r[key]), rc),
                "naive": cal.top_share(np.array(r["naive_cells"]), rc),
                "vol": float(rc.sum()),
                "top_vol_model": float((cal.top_weights(np.array(r[key])) * rc).sum()),
                "top_vol_naive": float((cal.top_weights(np.array(r["naive_cells"])) * rc).sum()),
            }
        )
    return out


def summarize_b(sr: list[dict[str, Any]], dates: set[str] | None = None) -> dict[str, Any]:
    s = [x for x in sr if dates is None or x["date"] in dates]
    if len({x["date"] for x in s}) < 3:
        return {"n_days": len({x["date"] for x in s}), "n_maps": len(s), "dates": sorted({x["date"] for x in s})}
    ds, sm = cal.daily_mean((x["date"], x["model"]) for x in s)
    _, sn = cal.daily_mean((x["date"], x["naive"]) for x in s)
    _, df = cal.daily_mean((x["date"], x["model"] - x["naive"]) for x in s)
    ci_m = mean_ci_wider(sm, nw_lag=5, block=5)
    ci_d = mean_ci_wider(df, nw_lag=5, block=5)
    vol = sum(x["vol"] for x in s)
    return {
        "n_days": len(ds),
        "n_maps": len(s),
        "share_model": ci_m,
        "share_naive": float(np.mean(sn)) if len(sn) else math.nan,
        "diff": ci_d,
        "gate": cal.gate_b(ci_m["mean"], ci_d),
        "pooled_model": sum(x["top_vol_model"] for x in s) / vol if vol else math.nan,
        "pooled_naive": sum(x["top_vol_naive"] for x in s) / vol if vol else math.nan,
        "dates": ds,
    }


def fmt_ci(c: dict[str, float], pct: bool = True) -> str:
    k = 100 if pct else 1
    return f"{c['mean'] * k:+.2f} [{c['lo'] * k:+.2f}; {c['hi'] * k:+.2f}] (n {int(c['n'])}, se {c['se'] * k:.2f})"


def report(rows: list[dict[str, Any]], out: list[str]) -> dict[str, Any]:
    p = out.append
    # coverage
    ok = [r for r in rows if "model_cells" in r]
    p(f"map days: {len(rows)} (coin x date), with model: {len(ok)}, excluded: {len(rows) - len(ok)}")
    for r in rows:
        if "excluded" in r:
            p(f"  excluded {r['coin']} {r['date']}: {r['excluded']}")
    out.extend(skip_lines(rows))
    # sanity: event prices in the first hour vs model price, HL implied price vs model price
    dev = [abs(px / r["price"] - 1) for r in ok if r.get(f"real_{PRIMARY}") for px in r[f"real_{PRIMARY}"]["near"]]
    hl_dev = [abs(r["hl"]["fresh_px_median"] / r["price"] - 1) for r in ok if r.get("hl") and r["hl"]["fresh_px_median"]]
    p(
        f"sanity: |event price / model price - 1| first hour: median {np.median(dev) * 100:.2f} %, p99 {np.quantile(dev, 0.99) * 100:.2f} % (n {len(dev)})"
        if dev
        else "sanity: no events"
    )
    if hl_dev:
        p(
            f"sanity: |HL value/size / model price - 1| (rows <= 3 h old): median {np.median(hl_dev) * 100:.2f} %, max {max(hl_dev) * 100:.2f} % (n {len(hl_dev)})"
        )
    # (a)
    rr = rho_rows(ok)
    hl_maps = [r for r in ok if r.get("hl")]
    no_hl = [r for r in ok if "hl" in r and r["hl"] is None]
    inc = [x for x in rr if x["included"]]
    p("")
    p(
        f"(a) Hyperliquid: maps with a run <= 3 h: {len(hl_maps)}, without: {len(no_hl)}; included (>= {MIN_NONEMPTY} non-empty bins both): {len(inc)}"
    )
    for coin in COINS:
        hm = [r for r in hl_maps if r["coin"] == coin]
        if hm:
            iw = sum(r["hl"]["in_window_usd"] for r in hm)
            bw = sum(r["hl"]["beyond_usd"] for r in hm)
            sf = sum(r["hl"]["safe_usd"] for r in hm)
            p(
                f"  {coin}: maps {len(hm)}, included {sum(1 for x in inc if x['coin'] == coin)}, HL USD in +-10 % {iw / max(iw + bw, 1) * 100:.1f} % of mapped "
                f"(safe, no liq_px: {sf / 1e6:.0f} M summed over maps), accounts answered median {np.median([r['hl']['accounts'] for r in hm]):.0f} / {np.median([r['hl']['intended'] for r in hm]):.0f}"
            )
    ne = [x["ne_h"] for x in rr]
    if ne:
        p(
            f"  HL non-empty bins in +-10 % per map: max {max(ne)}, median {np.median(ne):.1f}, maps with >= 1: {sum(1 for v in ne if v)}, "
            f">= {MIN_NONEMPTY}: {sum(1 for v in ne if v >= MIN_NONEMPTY)}; model non-empty bins median {np.median([x['ne_m'] for x in rr]):.0f}"
        )
        p("  per map (coin date ne_h): " + ", ".join(f"{x['coin']} {x['date'][5:]} {x['ne_h']}" for x in rr))
    ga = cal.gate_a([x["rho"] for x in inc])
    p(f"  gate (a): median rho {ga['median']:+.3f} over {ga['n']} maps (>= 0.30 with >= 14 maps) -> {ga['status']}")
    for coin in COINS:
        v = [x["rho"] for x in inc if x["coin"] == coin]
        if v:
            p(f"    {coin}: n {len(v)}, median rho {np.median(v):+.3f}, min {min(v):+.3f}, max {max(v):+.3f}")
    rn = [x["rho"] for x in rho_rows(ok, "naive_cells") if x["included"]]
    rc = [x["rho"] for x in rho_rows(ok, cells_mode=True) if x["included"]]
    if rn:
        p(
            f"  reference: naive map vs HL median rho {np.median(rn):+.3f} (n {len(rn)}); model 160 cells vs HL median rho {np.median(rc):+.3f}"
        )
    # (b)
    p("")
    sr = share_rows(ok, PRIMARY)
    sb = summarize_b(sr)
    g = sb["gate"]
    p(f"(b) primary (Bybit + OKX perps, map days from {iso(FIRST_ALL)}; registration fix 12.12): {sb['n_days']} days, {sb['n_maps']} maps")
    p(f"  share model (mean of daily means), %: {fmt_ci(sb['share_model'])}")
    p(f"  share naive, %: {sb['share_naive'] * 100:+.2f}; cell share 10.00")
    p(f"  diff model - naive, pp: {fmt_ci(sb['diff'])}; MDE80 {g['mde80'] * 100:.2f} pp")
    p(f"  gate (b): share >= 0.20 {g['share_ok']}, CI lo > 0 {g['diff_ok']} -> {g['status']}")
    p(f"  reference: volume-weighted share model {sb['pooled_model'] * 100:.2f} %, naive {sb['pooled_naive'] * 100:.2f} %")
    vol_by_date: dict[str, float] = {}
    for x in sr:
        vol_by_date[x["date"]] = vol_by_date.get(x["date"], 0) + x["vol"]
    top3 = sorted(vol_by_date, key=lambda d: -vol_by_date[d])[:3]
    s3 = summarize_b(sr, set(vol_by_date) - set(top3))
    p(f"  without the 3 largest-volume dates {top3}: share {fmt_ci(s3['share_model'])}, diff {fmt_ci(s3['diff'])}")
    for label, _, first_d, role in LABELS[1:]:
        ob = summarize_b(share_rows(ok, label))
        if "share_model" not in ob:
            p(f"  {role} from {iso(first_d)}: {ob['n_days']} days, too few")
            continue
        p(
            f"  {role} from {iso(first_d)}: {ob['n_days']} days, share {fmt_ci(ob['share_model'])}, naive {ob['share_naive'] * 100:.2f}, "
            f"diff {fmt_ci(ob['diff'])} [{ob['gate']['status']}]"
        )
    same = summarize_b(sr, set(summarize_b(share_rows(ok, "clean_all"))["dates"]))
    if "share_model" in same:
        p(f"  primary on the same dates as the clean-all reference: share {fmt_ci(same['share_model'])}, diff {fmt_ci(same['diff'])}")
    first, second = cal.halves(sb["dates"])
    for name, half in (("first half", first), ("second half", second)):
        h = summarize_b(sr, set(half))
        p(f"  time split {name} ({half[0]}..{half[-1]}): share {fmt_ci(h['share_model'])}, diff {fmt_ci(h['diff'])}")
    outside = sum(r[f"real_{PRIMARY}"]["outside"] for r in ok if r.get(f"real_{PRIMARY}"))
    inside = sum(sum(r[f"real_{PRIMARY}"]["cells"]) for r in ok if r.get(f"real_{PRIMARY}"))
    p(f"  volume beyond +-10 % (not in denominators): {outside / max(outside + inside, 1) * 100:.2f} %")
    # per asset (5a)
    p("")
    p("per asset (b, primary): coin | n | share % | diff pp [CI]")
    means, ses = [], []
    for coin in COINS:
        sc = summarize_b([x for x in sr if x["coin"] == coin])
        means.append(sc["diff"]["mean"])
        ses.append(sc["diff"]["se"])
        p(f"  {coin} | {sc['n_maps']} | {sc['share_model']['mean'] * 100:.2f} | {fmt_ci(sc['diff'])}")
    q, dfq, i2 = cochran_q(np.array(means), np.array(ses))
    p(f"  Cochran Q {q:.2f} (df {dfq}), I2 {i2 * 100:.0f} %; persistence top-10: not applicable with 2 assets")
    return {"a": ga, "b": g, "a_rows": rr, "b_dates": sb["dates"]}


def venue_report(extra: dict[str, Any], out: list[str]) -> list[str]:
    """Cleaning counts and the weekly venue summary into ``out``; returns the daily table lines (venues_daily.txt)."""
    p = out.append
    p("")
    p("liquidation rows cleaning (BTC+ETH perps of the run, from 17.10 23:00 UTC):")
    for coin, c in extra["clean"].items():
        p(
            f"  {coin} Binance: old parser (qty_src NULL) left out {c['old_parser']} rows, stored USD {c['old_parser_usd'] / 1e6:.1f} M; "
            f"COIN-M corrected {c['coinm_corrected']} (dropped {c['coinm_dropped']}): stored USD {c['coinm_usd_raw'] / 1e6:,.1f} M -> {c['coinm_usd_fixed'] / 1e6:.2f} M"
        )
    marks = {iso(PARSER_FIX): "<- Binance parser fix (~05:20 UTC)", iso(COINM_FIX): "<- COIN-M fix (~07:00 UTC)"}

    def cell(x: dict[str, Any]) -> str:
        return f"{x['n']:>6} {x['usd'] / 1e6:>9.2f}M {x['gap_h']:>5.1f}h"

    daily = [
        "date       | binance raw: n usd maxgap | binance clean          | old-parser n | COIN-M n raw USD -> fixed | bybit                  | okx"
    ]
    for r in extra["days"]:
        cm = r["coinm"]
        daily.append(
            f"{r['date']} | {cell(r['binance_raw'])} | {cell(r['binance_clean'])} | {cm['old']:>6} | {cm['n']:>4} {cm['raw'] / 1e6:>10.1f}M -> {cm['fixed'] / 1e6:>6.2f}M"
            f" | {cell(r['bybit'])} | {cell(r['okx'])} {marks.get(r['date'], '')}"
        )
    p("venues by week (BTC+ETH perps; events / USD M; days with 0 events; max stream pause h); daily table in venues_daily.txt:")
    weeks: dict[str, list[dict[str, Any]]] = {}
    for r in extra["days"]:
        d = date.fromisoformat(r["date"])
        weeks.setdefault(iso(d - timedelta(days=d.weekday())), []).append(r)
    for wk, rs in weeks.items():
        parts = []
        for s in TABLE_SOURCES:
            n = sum(r[s]["n"] for r in rs)
            u = sum(r[s]["usd"] for r in rs)
            z = sum(1 for r in rs if r[s]["n"] == 0)
            gp = max(r[s]["gap_h"] for r in rs)
            parts.append(f"{s} {n} / {u / 1e6:,.0f} / {z} / {gp:.1f}")
        cm_raw = sum(r["coinm"]["raw"] for r in rs) / 1e6
        cm_fix = sum(r["coinm"]["fixed"] for r in rs) / 1e6
        flag = " *" + "".join(m for k, m in marks.items() if any(r["date"] == k for r in rs)) if any(r["date"] in marks for r in rs) else ""
        p(f"  wk {wk} ({len(rs)} d): " + "; ".join(parts) + f"; COIN-M raw {cm_raw:,.0f} M -> fixed {cm_fix:.2f} M{flag}")
    return daily


# ---------------------------------------------------------------- stages


def stage_smoke(cache: Path, last: date) -> None:
    out: list[str] = []
    days = map_days(cache, last)
    for coin, sym in COINS.items():
        have = [d for d in days if all(load_rows(cache, sym, d - timedelta(days=i)) is not None for i in (1,))]
        timed = [d for d in have if isinstance(timed_day(cache, sym, d - timedelta(days=1)), tuple)]
        out.append(
            f"{coin}: map days {len(days)} ({iso(days[0])}..{iso(days[-1])}), with the D-1 metrics file: {len(have)}, "
            f"of them timed by a decided stamp lag: {len(timed)}"
        )
    # known number: BTC map at 2026-12-11 00:00 (card: 8 640 points, untracked 4.85 %)
    t0 = time.time()
    b = build_map(cache, "BTC", date(2026, 12, 11))
    if "m" in b:
        out.append(
            f"known number BTC 2026-12-11 00:00: points {b['m']['points']}, untracked {b['m']['untracked_share'] * 100:.2f} %, "
            f"days loaded {b['loaded']}, skipped {b['skipped']}, at_ts ok {b['ok']}, build {time.time() - t0:.2f}s"
        )
    # coverage of the store (counts only)
    con = connect_ro(DB)
    try:
        for coin in COINS:
            for venue, syms in PERPS[coin].items():
                q = f"SELECT COUNT(*), COUNT(DISTINCT CAST(ts / 86400 AS INT)) FROM liquidations WHERE venue = ? AND ts >= ? AND symbol IN ({','.join('?' * len(syms))})"
                n, nd = con.execute(q, (venue, day_s(FIRST_BINANCE), *syms)).fetchone()
                out.append(f"  liquidations {coin} {venue}: {n} events on {nd} days since {iso(FIRST_BINANCE)}")
        runs = con.execute("SELECT COUNT(DISTINCT ts), MIN(ts), MAX(ts) FROM trader_polls WHERE venue = 'hyperliquid'").fetchone()
        out.append(
            f"  hyperliquid runs: {runs[0]}, {datetime.fromtimestamp(runs[1], UTC):%Y-%m-%d %H:%M}..{datetime.fromtimestamp(runs[2], UTC):%Y-%m-%d %H:%M}"
        )
    finally:
        con.close()

    async def hl_days() -> list[str]:
        st = await open_store_ro()
        got_days = []
        try:
            for d in days:
                g = await st.trader_positions_as_of("hyperliquid", ["BTC"], int(day_s(d)), HL_MAX_AGE_S, min_share=HL_MIN_SHARE)
                if g is not None:
                    got_days.append(iso(d))
        finally:
            await st.conn.close()
        return got_days

    hd = asyncio.run(hl_days())
    out.append(f"  map days with a Hyperliquid run <= 3 h before 00:00: {len(hd)} ({hd[0] if hd else '-'}..{hd[-1] if hd else '-'})")
    out.append(f"rss {rss_mb():.0f} MB")
    print("\n".join(out))


def known_number(cache: Path) -> str:
    """The card's number (BTC map at 11.12 00:00: 8 640 points, untracked ~4.85 %), or why it is not reproduced."""
    b = build_map(cache, "BTC", KNOWN_DAY)
    d1 = KNOWN_DAY - timedelta(days=1)
    if "m" not in b:
        return f"known number BTC {iso(KNOWN_DAY)} 00:00: NOT reproduced, no series (skipped {b['skipped']})"
    have = load_rows(cache, COINS["BTC"], d1) is not None
    head = "reproduced" if b["ok"] and b["m"]["points"] == 8640 else "NOT reproduced"
    why = "" if have else f" (metrics file {iso(d1)} not in the cache / not published yet)"
    return (
        f"known number BTC {iso(KNOWN_DAY)} 00:00 (card: 8640 points, untracked 4.85 %): {head}{why}: points {b['m']['points']}, "
        f"untracked {b['m']['untracked_share'] * 100:.2f} %, days loaded {b['loaded']}, skipped {b['skipped']}, at_ts ok {b['ok']}"
    )


def stage_run(cache: Path, last: date) -> None:
    t0 = time.time()
    rows, extra = asyncio.run(compute_rows(cache, last))
    write_json(cache / "run_rows.json", {"v": CACHE_VERSION, "last": iso(last), "rows": rows})
    out = [
        f"run {datetime.now(UTC):%Y-%m-%d %H:%M} UTC, map days {iso(FIRST_BINANCE)}..{iso(last)}, {time.time() - t0:.0f}s, rss {rss_mb():.0f} MB",
        "registration fix 12.12: (b) on clean rows only; primary = Bybit + OKX; Binance old-parser rows left out, COIN-M corrected",
        known_number(cache),
    ]
    daily = venue_report(extra, out)
    (cache / "venues_daily.txt").write_text("\n".join(daily) + "\n")
    out.append("")
    res = report(rows, out)
    (cache / "run.txt").write_text("\n".join(out) + "\n")
    write_json(cache / "run_gates.json", {"a": res["a"], "b": res["b"]})
    print("\n".join(out))


def stage_refit(cache: Path) -> None:
    j = read_json(cache / "run_rows.json")
    gates = read_json(cache / "run_gates.json")
    rows = [r for r in j["rows"] if "model_cells" in r]
    fail_a, fail_b = gates["a"]["status"] != "pass", gates["b"]["status"] != "pass"
    if not (fail_a or fail_b):
        print("both gates passed: no refit")
        return
    a_dates = sorted({x["date"] for x in rho_rows(rows) if x["included"]})
    b_dates = summarize_b(share_rows(rows, PRIMARY))["dates"]
    a1, a2 = cal.halves(a_dates)
    b1, b2 = cal.halves(b_dates)
    grid = cal.bucket_grid()
    log = [
        f"refit {datetime.now(UTC):%Y-%m-%d %H:%M} UTC on clean rows, (b) series '{PRIMARY}' (Bybit + OKX); the void first refit (#119) does not count",
        f"refit: grid {len(grid)}, fail a {fail_a}, fail b {fail_b}; a halves {len(a1)}/{len(a2)} dates, b halves {len(b1)}/{len(b2)}"
        + (f" (b first {b1[0]}..{b1[-1]}, second {b2[0]}..{b2[-1]})" if b1 and b2 else ""),
    ]
    print(log[-1], flush=True)
    need = {(r["coin"], r["date"]) for r in rows if r["date"] in set(a1) | set(b1)}

    def evaluate(buckets, keys) -> tuple[float, float, list[dict[str, Any]]]:
        sub = []
        for r in rows:
            if (r["coin"], r["date"]) not in keys:
                continue
            b = build_map(cache, r["coin"], date.fromisoformat(r["date"]), buckets)
            rr = dict(r)
            rr["model_cells"], rr["naive_cells"] = cal.cells(b["m"]).tolist(), cal.cells(b["naive"]).tolist()
            sub.append(rr)
        ra = [x["rho"] for x in rho_rows(sub) if x["included"] and x["date"] in a_keys]
        sb = summarize_b([x for x in share_rows(sub, PRIMARY) if x["date"] in b_keys])
        return (float(np.median(ra)) if ra else math.nan), sb["diff"]["mean"] if "diff" in sb else math.nan, sub

    a_keys, b_keys = set(a1), set(b1)
    scores = []
    t0 = time.time()
    for i, bk in enumerate(grid):
        ma, mb, _ = evaluate(bk, need)
        scores.append((ma, mb))
        if (i + 1) % 10 == 0:
            print(f"  {i + 1}/{len(grid)} {time.time() - t0:.0f}s rss {rss_mb():.0f} MB", flush=True)
    sa = cal.rank_avg([-(x[0] if math.isfinite(x[0]) else -9) for x in scores])
    sbr = cal.rank_avg([-(x[1] if math.isfinite(x[1]) else -9) for x in scores])
    obj = (sa + sbr) / 2 if (fail_a and fail_b) else (sa if fail_a else sbr)
    best = int(np.argmin(obj))  # argmin takes the first (smaller grid index) on ties
    write_json(
        cache / "refit_scores.json",
        {"grid": [list(map(list, g)) for g in grid], "first_half": [{"rho": a, "diff": b} for a, b in scores], "best": best},
    )
    log.append(
        f"objective: {'mean rank of both' if (fail_a and fail_b) else ('rho' if fail_a else 'diff')}"
        + (
            " ((a) NaN for every set -> equal ranks, so the mean rank orders by (b))"
            if all(not math.isfinite(x[0]) for x in scores)
            else ""
        )
    )
    # first half of the chosen set, in full (same gates, for the record)
    a_keys, b_keys = set(a1), set(b1)
    _, _, sub1 = evaluate(grid[best], need)
    s1 = summarize_b([x for x in share_rows(sub1, PRIMARY) if x["date"] in b_keys])
    log.append(f"chosen buckets #{best}: {grid[best]}; first half median rho {scores[best][0]:+.3f}, diff {scores[best][1] * 100:+.2f} pp")
    if "share_model" in s1:
        log.append(f"  first half (b) share {fmt_ci(s1['share_model'])}, diff {fmt_ci(s1['diff'])} -> {s1['gate']['status']}")
    print("\n".join(log[-2:]), flush=True)
    a_keys, b_keys = set(a2), set(b2)
    keys2 = {(r["coin"], r["date"]) for r in rows if r["date"] in a_keys | b_keys}
    _, _, sub = evaluate(grid[best], keys2)
    ga = cal.gate_a([x["rho"] for x in rho_rows(sub) if x["included"] and x["date"] in a_keys], min_maps=8)
    sb = summarize_b([x for x in share_rows(sub, PRIMARY) if x["date"] in b_keys])
    out = [
        *log,
        f"refit test on the second half: buckets {grid[best]}",
        f"  (a) median rho {ga['median']:+.3f} over {ga['n']} maps (>= 0.30, >= 8 maps) -> {ga['status']}",
        f"  (b) share {fmt_ci(sb['share_model'])}, naive {sb['share_naive'] * 100:.2f}, diff {fmt_ci(sb['diff'])}; "
        f"MDE80 {sb['gate']['mde80'] * 100:.2f} pp -> {sb['gate']['status']}"
        if "share_model" in sb
        else f"  (b) {sb['n_days']} days: too few",
    ]
    (cache / "refit.txt").write_text("\n".join(out) + "\n")
    print("\n".join(out[len(log) :]))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("fetch", "smoke", "run", "refit"), required=True)
    ap.add_argument("--cache-dir", type=Path, default=Path.home() / ".cache/tradedesk-agents/liq_map_calibration")
    ap.add_argument("--last", type=date.fromisoformat, default=None, help="last map day (default: now - 25 h)")
    a = ap.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    last = a.last or last_map_day(datetime.now(UTC))
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    if a.stage == "fetch":
        # through KNOWN_DAY - 1 as well: the card's known number (sanity) needs that file
        end = max(last, KNOWN_DAY) - timedelta(days=1)
        asyncio.run(stage_fetch(a.cache_dir, FIRST_BINANCE - timedelta(days=LOOKBACK), end))
    elif a.stage == "smoke":
        stage_smoke(a.cache_dir, last)
    elif a.stage == "run":
        stage_run(a.cache_dir, last)
    else:
        stage_refit(a.cache_dir)


if __name__ == "__main__":
    main()
