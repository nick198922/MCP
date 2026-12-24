"""Order-book walls, item 2 of IDEA-20261114-book-walls: H1 (pulled_near bid wall) and H2 (absorbed sweep level).

    uv run python scripts/verify_book_walls_p2.py counts [--db PATH] [--cache-dir DIR] [--no-fetch]

Stage ``counts`` (registration, 2026-12-24) is blind to outcomes: it reads ``book_wall_event``, ``book_depth_minute``
and ``book_stream_hour`` READ-ONLY (``mode=ro``) and 5-minute bars of the same venues (through the runtime providers,
cached per file under ``--cache-dir``), and prints only counts: walls by reason / side, exact duplicates, H1 events by
group with their non-overlapping numbers and control pools (by row existence, never by price value), H2 sweeps by
class (a sweep is defined by its own bar; nothing after the sweep bar is read), stream / minute coverage, and the MDE
under the prior vols of ``analytics/book_walls_p2.py``. No return, R or price change after a wall is computed here.

Stage ``pnl`` (added 2026-12-24 after the registration commit; cached bars only, DB read-only) computes the registered
outcomes: the MDE gates are printed first (H1: SD of unconditional grid returns and the kept N; H2: sign-blind
permutation SE), then H1 (both families, 3 horizons, Holm, net short, halves, sensitivities, per key, ask mirror) and
H2 (stratified absorbed - control net R, day-bootstrap CI, sensitivities, exploratory splits, per key), and the demo
signals descriptively. Full output: ``<cache-dir>/pnl.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import resource
import sqlite3
import statistics
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from tradedesk.analytics import book_walls_p2 as p2

DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
DEFAULT_CACHE = str(Path.home() / ".cache/tradedesk-agents/book-walls-p2")
CACHE_VERSION = "v1"
PAGE = 1000
CCXT = {
    ("binanceusdm", "BTCUSDT"): ("binanceusdm", "BTC/USDT:USDT"),
    ("binanceusdm", "ETHUSDT"): ("binanceusdm", "ETH/USDT:USDT"),
    ("binance", "BTCUSDT"): ("binance", "BTC/USDT"),
    ("binance", "ETHUSDT"): ("binance", "ETH/USDT"),
}
STREAMS = ("binance:depth", "binance:trades", "binance_spot:book")


def _rss() -> str:
    return f"rss {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB"


def _t(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def connect(db: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def load_walls(con: sqlite3.Connection, venue: str, symbol: str, lo_ms: int, hi_ms: int) -> list[dict[str, Any]]:
    cur = con.execute(
        "SELECT * FROM book_wall_event WHERE venue = ? AND symbol = ? AND close_ms >= ? AND open_ms < ?",
        (venue, symbol, lo_ms, hi_ms),
    )
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur]


def load_minutes(con: sqlite3.Connection, venue: str, symbol: str, lo_ms: int, hi_ms: int) -> tuple[set[int], dict[int, int]]:
    """Minute rows present (unix s) and their feed-break counts; prices are not read in this stage."""
    present: set[int] = set()
    gaps: dict[int, int] = {}
    for ts, g in con.execute(
        "SELECT ts, gaps FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?",
        (venue, symbol, lo_ms // 1000, hi_ms // 1000),
    ):
        present.add(int(ts))
        if g:
            gaps[int(ts)] = int(g)
    return present, gaps


def stream_coverage(con: sqlite3.Connection, lo_ms: int, hi_ms: int) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    hours = (hi_ms - lo_ms) // 3_600_000
    for s in STREAMS:
        r = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(connected_s), 0), COALESCE(SUM(failures), 0), COALESCE(SUM(reconnects), 0)"
            " FROM book_stream_hour WHERE stream = ? AND hour_ts >= ? AND hour_ts + 3600 <= ?",
            (s, lo_ms // 1000, hi_ms // 1000),
        ).fetchone()
        out[s] = {
            "hours_expected": hours,
            "hours_rows": r[0],
            "connected_share": r[1] / (hours * 3600) if hours else 0.0,
            "failures": r[2],
            "reconnects": r[3],
        }
    return out


async def bars_5m(rt: Any, cache: Path, key: tuple[str, str], start: int, end: int, fetch: bool) -> list[dict[str, Any]]:
    """5-minute bars [start, end) of the venue of ``key``, one cache file per (version, key, start, end)."""
    ex, sym = CCXT[key]
    p = cache / f"{CACHE_VERSION}_{key[0]}_{key[1]}_5m_{start}_{end}.json"
    if p.exists():
        raw = json.loads(p.read_text())
    elif not fetch or rt is None:
        return []
    else:
        raw = {}
        cur = start
        while cur < end:
            until = min(cur + PAGE * p2.BAR_MS - 1, end - 1)
            rows = (await rt.exchanges.ohlcv(ex, sym, "5m", PAGE, cur, until)).data or []
            for r in rows:
                if start <= int(r[0]) < end and r[4] is not None:
                    raw[str(int(r[0]))] = [float(x) for x in r[1:5]]
            print(f"  bars {key} {_t(cur)} .. {_t(until)}: total {len(raw)}, {_rss()}", flush=True)
            cur = until + 1
            await asyncio.sleep(0.3)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(raw))
    return [
        {"ts": int(k), "open": v[0], "high": v[1], "low": v[2], "close": v[3]} for k, v in sorted(raw.items(), key=lambda kv: int(kv[0]))
    ]


def h1_counts(key: tuple[str, str], walls: list[dict[str, Any]], minutes: set[int], start: int) -> dict[str, Any]:
    """Per H1 group: events, UTC days, events with entry / horizon minute rows, non-overlapping events per horizon and
    the control pool (time of day, exclusion, row existence; the drawdown bin is applied in the outcome stage)."""
    out: dict[str, Any] = {}
    present_ms = {t * 1000 for t in minutes}
    for g in ("approached", "born", "ask_approached", "ask_born"):
        ev = [w for w in walls if p2.h1_group(w) == g and start <= int(w["close_ms"]) < p2.EVENT_END]
        entries = sorted(p2.entry_minute_ms(int(w["close_ms"])) for w in ev)
        row: dict[str, Any] = {"events": len(ev), "days": len({t // p2.DAY_MS for t in entries})}
        for h in p2.HORIZONS_MIN:
            hm = h * p2.MINUTE_MS
            ok = [t for t in entries if t in present_ms and t + hm in present_ms]
            keep = [ok[i] for i in p2.nonoverlap(ok, hm)]
            cand = p2.by_minute_of_day(c for c in present_ms if c + hm in present_ms and start <= c < p2.EVENT_END)
            bid = g in ("approached", "born")
            pools = [len(p2.control_minutes(t, h, cand, entries)) for t in keep] if bid else []
            pools_h = [len(p2.control_minutes(t, h, cand, entries, excl_min=None)) for t in keep] if bid else []
            row[f"h{h}"] = {
                "with_prices_rows": len(ok),
                "nonoverlap": len(keep),
                "nonoverlap_days": len({t // p2.DAY_MS for t in keep}),
                "ctrl_median": statistics.median(pools) if pools else None,
                "ctrl_lt_min": sum(1 for n in pools if n < p2.MIN_CONTROLS),
                "ctrl_excl_h_median": statistics.median(pools_h) if pools_h else None,
                "ctrl_excl_h_lt_min": sum(1 for n in pools_h if n < p2.MIN_CONTROLS),
            }
        out[g] = row
    return out


def h2_counts(
    key: tuple[str, str], bars: list[dict[str, Any]], walls: list[dict[str, Any]], minutes: set[int], gaps: dict[int, int], start: int
) -> dict[str, Any]:
    sws = [s for s in p2.sweeps(bars) if start <= s["ts"] < p2.EVENT_END]
    c: Counter[str] = Counter()
    days: dict[str, set[int]] = {}
    for s in sws:
        if not p2.risk_ok(s):
            c["risk_out"] += 1
            continue
        if not p2.covered(minutes, gaps, s["ts"] - p2.PRE_MS, s["ts"] + p2.BAR_MS):
            c["uncovered"] += 1
            continue
        cls = p2.classify_sweep(s, walls)
        c[f"{s['dir']}:{cls}"] += 1
        c[cls] += 1
        if not p2.covered(minutes, gaps, s["ts"], s["ts"] + p2.BAR_MS, allow_gaps=False):
            c[f"{cls}:bar_gap"] += 1
        days.setdefault(cls, set()).add(s["ts"] // p2.DAY_MS)
    return {"sweeps": len(sws), **dict(c), "days": {k: len(v) for k, v in days.items()}}


def mde_h1(groups: list[tuple[str, int]], h: int) -> tuple[float, float]:
    """(MDE, round-trip fee) of the pooled mean excess return over keys with n non-overlapping events each."""
    n = sum(k for _, k in groups)
    if n == 0:
        return math.inf, math.nan
    var = sum(k * p2.horizon_sd(p2.VOL_PRIOR[p2.base_of(sym.split(":")[1])], h) ** 2 for sym, k in groups) / n**2
    fee = 0.0
    for sym, k in groups:
        venue = "binanceusdm" if sym.startswith("usdm:") else "binance"
        fee += k * p2.H1_GATE_COST_SIDES * p2.FEE[venue]
    return p2.mde(math.sqrt(var), m=len(p2.HORIZONS_MIN)), fee / n


async def counts(a: argparse.Namespace) -> int:
    cache = Path(a.cache_dir)
    con = connect(a.db)
    rt = None
    if not a.no_fetch:
        from tradedesk.server import build_server

        _, rt = build_server()
    report: dict[str, Any] = {"window": {"event_end": _t(p2.EVENT_END), "price_end": _t(p2.PRICE_END)}, "keys": {}}
    try:
        report["streams"] = stream_coverage(con, p2.REGIME_START, p2.PRICE_END)
        for key in (*p2.PRIMARY, *p2.SECONDARY):
            start = p2.START_OF[key]
            raw = load_walls(con, key[0], key[1], start - 3_600_000, p2.PRICE_END)
            walls, dup_groups, dup_extra = p2.dedup_exact(raw)
            minutes, gaps = load_minutes(con, key[0], key[1], start, p2.PRICE_END)
            in_win = [w for w in walls if start <= int(w["close_ms"]) < p2.EVENT_END]
            exp_min = (p2.PRICE_END - start) // p2.MINUTE_MS
            k: dict[str, Any] = {
                "start": _t(start),
                "rows_loaded": len(raw),
                "dup_groups": dup_groups,
                "dup_extra": dup_extra,
                "reason_side": dict(Counter(f"{w['reason']}:{w['side']}" for w in in_win)),
                "walls_gaps_gt0": sum(1 for w in in_win if w["gaps"]),
                "minutes_present": len(minutes),
                "minutes_expected": exp_min,
                "minutes_with_gaps": len(gaps),
            }
            print(f"{key}: walls {len(in_win)}, dup {dup_groups}/{dup_extra}, minutes {len(minutes)}/{exp_min}, {_rss()}", flush=True)
            k["h1"] = h1_counts(key, walls, minutes, start)
            bars = await bars_5m(rt, cache, key, start - 2 * 3_600_000, p2.PRICE_END, not a.no_fetch)
            k["bars"] = len(bars)
            k["h2"] = h2_counts(key, bars, walls, minutes, gaps, start) if bars else {}
            report["keys"][f"{key[0]}:{key[1]}"] = k
    finally:
        con.close()
        if rt is not None:
            await rt.aclose()
    # Power under the prior vols (counts only).
    power: dict[str, Any] = {}
    for g in ("approached", "born"):
        for h in p2.HORIZONS_MIN:
            grp = [
                (f"{'usdm' if v == 'binanceusdm' else 'spot'}:{s}", report["keys"][f"{v}:{s}"]["h1"][g][f"h{h}"]["nonoverlap"])
                for v, s in p2.PRIMARY
            ]
            m, fee = mde_h1(grp, h)
            n = sum(x for _, x in grp)
            power[f"{g}:h{h}"] = {"n": n, "mde": m, "fee_rt": fee, "gate": bool(m <= fee)}
    nt = sum(report["keys"][f"{v}:{s}"]["h2"].get("absorbed", 0) for v, s in p2.PRIMARY)
    nc = sum(report["keys"][f"{v}:{s}"]["h2"].get("control", 0) for v, s in p2.PRIMARY)
    se = p2.H2_SD_R_PRIOR * math.sqrt(1 / nt + 1 / nc) if nt and nc else math.inf
    power["h2"] = {
        "n_absorbed": nt,
        "n_control": nc,
        "mde_r": p2.mde(se),
        "gate_r": p2.H2_GATE_R,
        "gate": bool(p2.mde(se) <= p2.H2_GATE_R),
        "n_absorbed_needed": p2.n_for_mde(p2.H2_SD_R_PRIOR, p2.H2_GATE_R),
    }
    report["power"] = power
    out = cache / "counts.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, default=str))
    print_summary(report)
    print(f"full output: {out}; {_rss()}")
    return 0


def print_summary(r: dict[str, Any]) -> None:
    print("\n## Streams (connected share of the window)")
    for s, v in r["streams"].items():
        print(f"  {s:20s} {v['connected_share']:.3f}  hour rows {v['hours_rows']}/{v['hours_expected']}  failures {v['failures']}")
    for key, k in r["keys"].items():
        print(
            f"\n## {key} from {k['start']}: minutes {k['minutes_present']}/{k['minutes_expected']} (with gaps {k['minutes_with_gaps']}),"
            f" dup groups {k['dup_groups']} extra {k['dup_extra']}, walls with gaps {k['walls_gaps_gt0']}"
        )
        print("  reason:side " + ", ".join(f"{a}={b}" for a, b in sorted(k["reason_side"].items())))
        for g, row in k["h1"].items():
            hs = "; ".join(
                f"h{h}: rows {row[f'h{h}']['with_prices_rows']} nonov {row[f'h{h}']['nonoverlap']}"
                f" ({row[f'h{h}']['nonoverlap_days']} d) ctrl med {row[f'h{h}']['ctrl_median']} <min {row[f'h{h}']['ctrl_lt_min']}"
                f" [excl=h: {row[f'h{h}']['ctrl_excl_h_median']} <min {row[f'h{h}']['ctrl_excl_h_lt_min']}]"
                for h in p2.HORIZONS_MIN
            )
            print(f"  H1 {g:15s} events {row['events']:6d} days {row['days']:2d} | {hs}")
        print(f"  H2 bars {k['bars']}: {json.dumps(k['h2'])}")
    print("\n## Power (prior vols BTC 50 %, ETH 70 %; H2 SD 1.3 R), primary keys pooled")
    for name, v in r["power"].items():
        print(f"  {name}: {json.dumps(v, default=lambda x: round(x, 5))}")


# ---- stage pnl (outcomes; strictly the registered definitions) -------------------------------------------------------


def load_minute_prices(con: sqlite3.Connection, venue: str, symbol: str, lo_ms: int, hi_ms: int) -> dict[str, Any]:
    mids: dict[int, float] = {}
    spreads: dict[int, float] = {}
    present: set[int] = set()
    gaps: dict[int, int] = {}
    for ts, mid, spread, g in con.execute(
        "SELECT ts, mid, spread, gaps FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?",
        (venue, symbol, lo_ms // 1000, hi_ms // 1000),
    ):
        t = int(ts)
        present.add(t)
        if g:
            gaps[t] = int(g)
        if mid and mid > 0:
            mids[t * 1000] = float(mid)
            spreads[t * 1000] = float(spread)
    return {"mids": mids, "spreads": spreads, "present": present, "gaps": gaps}


def _bp(x: float | None) -> str:
    return "   n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x * 1e4:+6.1f}"


def _ci_bp(ci: tuple[float, float] | None) -> str:
    return "[n/a]" if ci is None else f"[{ci[0] * 1e4:+.1f}, {ci[1] * 1e4:+.1f}]"


def _ci_r(ci: tuple[float, float] | None) -> str:
    return "[n/a]" if ci is None else f"[{ci[0]:+.3f}, {ci[1]:+.3f}]"


def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.4f}"


def _mean(xs: list[float]) -> float:
    return math.fsum(xs) / len(xs) if xs else math.nan


def summarise_h1(rows: list[dict[str, Any]], *, top_k: int = 0) -> dict[str, Any]:
    """Pooled stats of H1 rows: mean excess, day-cluster CI, one-sided p (excess < 0), net short mean / CI, halves.
    ``top_k`` > 0: drop the k days that contribute most to the effect (most negative summed excess for the excess
    stats; best summed net for the short)."""
    from tradedesk.analytics import liquidation_flush as lf

    ex = [r["excess"] for r in rows]
    net = [r["short_net"] for r in rows]
    days = [r["day"] for r in rows]
    ex_days = days
    net_days = days
    dropped: list[Any] = []
    if top_k:
        neg, ex_days, dropped = lf.without_top_days([-x for x in ex], days, top_k)
        ex = [-x for x in neg]
        net, net_days, _ = lf.without_top_days(net, days, top_k)
    first, second = p2.split_halves(rows)
    return {
        "n": len(ex),
        "days": len(set(ex_days)),
        "excess": _mean(ex),
        "excess_ci": lf.cluster_bootstrap_ci(ex, ex_days) if ex else None,
        "p_lt0": lf.cluster_bootstrap_p([-x for x in ex], ex_days) if ex else None,
        "p_gt0": lf.cluster_bootstrap_p(ex, ex_days) if ex else None,
        "net": _mean(net),
        "net_ci": lf.cluster_bootstrap_ci(net, net_days) if net else None,
        "raw_r": _mean([r["r"] for r in rows]),
        "h1_excess": _mean([r["excess"] for r in first]),
        "h2_excess": _mean([r["excess"] for r in second]),
        "n_h1": len(first),
        "n_h2": len(second),
        "dropped_days": [str(d) for d in dropped],
    }


class H1Data:
    def __init__(self, keys: dict[tuple[str, str], dict[str, Any]]):
        self.k = keys

    def run(
        self,
        group: str,
        key: tuple[str, str],
        h: int,
        *,
        born_dist: float = p2.NEAR_DIST,
        match_dd: bool = True,
        excl_min: int | None = p2.CTRL_EXCL_MIN,
        cost_mult: float = 1.0,
        gaps0: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, int], int]:
        d = self.k[key]
        start = d["start"]
        ev = [w for w in d["walls"] if p2.h1_group(w, born_dist) == group and start <= int(w["close_ms"]) < p2.EVENT_END]
        excl = sorted(p2.entry_minute_ms(int(w["close_ms"])) for w in ev)
        use = [w for w in ev if not gaps0 or not w["gaps"]]
        entries = [p2.entry_minute_ms(int(w["close_ms"])) for w in use]
        rows, drops = p2.h1_outcomes(
            entries,
            key[0],
            h,
            d["mids"],
            d["spreads"],
            d["cands"][h],
            excl,
            d["bins"] if match_dd else None,
            excl_min=excl_min,
            cost_mult=cost_mult,
        )
        for r in rows:
            r["key"] = f"{key[0]}:{key[1]}"
        return rows, drops, len(use)


def h1_section(data: H1Data, out: dict[str, Any]) -> None:
    from tradedesk.analytics import liquidation_flush as lf
    from tradedesk.analytics import per_asset

    fams = ("approached", "born")
    base: dict[tuple[str, int], list[dict[str, Any]]] = {}
    per_key: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    drops_all: dict[str, Any] = {}
    for g in (*fams, "ask_approached", "ask_born"):
        for h in p2.HORIZONS_MIN:
            pooled: list[dict[str, Any]] = []
            for key in (*p2.PRIMARY, *p2.SECONDARY):
                rows, drops, n_ev = data.run(g, key, h)
                per_key[(g, f"{key[0]}:{key[1]}", h)] = rows
                drops_all[f"{g}:{key[0]}:{key[1]}:h{h}"] = {"events": n_ev, **drops, "kept": len(rows)}
                if key in p2.PRIMARY:
                    pooled += rows
            base[(g, h)] = pooled
    out["h1_drops"] = drops_all

    # 1. MDE gates (no outcome mean is printed before these).
    print("\n## H1 MDE gates (SD of unconditional grid returns of each key; N = kept non-overlapping events)")
    gates: dict[str, Any] = {}
    for g in fams:
        for h in p2.HORIZONS_MIN:
            parts, fee, n_tot = [], 0.0, 0
            for key in p2.PRIMARY:
                d = data.k[key]
                n_k = len(per_key[(g, f"{key[0]}:{key[1]}", h)])
                sd_k = p2.sample_sd(p2.grid_returns(d["mids"], d["start"], p2.EVENT_END, h))
                parts.append((n_k, sd_k))
                fee += n_k * p2.H1_GATE_COST_SIDES * p2.FEE[key[0]]
                n_tot += n_k
            se = p2.pooled_se(parts)
            m = p2.mde(se, m=len(p2.HORIZONS_MIN))
            fee_rt = fee / n_tot if n_tot else math.nan
            gates[f"{g}:h{h}"] = {
                "n": n_tot,
                "se": se,
                "mde": m,
                "fee_rt": fee_rt,
                "gate": bool(m <= fee_rt),
                "sd_k": [s for _, s in parts],
            }
            sds = ", ".join(f"{s * 1e4:.1f}" for _, s in parts)
            print(
                f"  {g:10s} h{h:<3d} N {n_tot:5d}  SD_k bp [{sds}]  MDE {m * 1e4:5.1f} bp  fee {fee_rt * 1e4:4.1f} bp  gate {'PASS' if m <= fee_rt else 'fail'}"
            )
    out["h1_gates"] = gates
    print("  drops (events -> no price / no dd bin / <5 controls -> kept), primary keys:")
    for g in fams:
        for key in p2.PRIMARY:
            s = " | ".join(
                f"h{h}: {drops_all[f'{g}:{key[0]}:{key[1]}:h{h}']['events']}->"
                f"{drops_all[f'{g}:{key[0]}:{key[1]}:h{h}']['no_price']}/{drops_all[f'{g}:{key[0]}:{key[1]}:h{h}']['no_bin']}/"
                f"{drops_all[f'{g}:{key[0]}:{key[1]}:h{h}']['few_controls']}->{drops_all[f'{g}:{key[0]}:{key[1]}:h{h}']['kept']}"
                for h in p2.HORIZONS_MIN
            )
            print(f"    {g:10s} {key[0]}:{key[1]:8s} {s}")

    # 2. Primary results, Holm over the 3 horizons within each family.
    print("\n## H1 primary (pooled 3 keys; excess = event - mean of matched controls; short net = -r - costs; bp)")
    res: dict[str, Any] = {}
    for g in fams:
        sums = {h: summarise_h1(base[(g, h)]) for h in p2.HORIZONS_MIN}
        ph = lf.holm([sums[h]["p_lt0"] if sums[h]["p_lt0"] is not None else 1.0 for h in p2.HORIZONS_MIN])
        hz = []
        for (h, s), pa in zip(sums.items(), ph, strict=True):
            gt = gates[f"{g}:h{h}"]
            row = {
                "h": h,
                **s,
                "p_holm": pa,
                "gate": gt["gate"],
                "net_lo": s["net_ci"][0] if s["net_ci"] else None,
                "halves": bool(s["h1_excess"] < 0 and s["h2_excess"] < 0),
            }
            row["label"] = p2.h1_horizon_label(row)
            hz.append(row)
            print(
                f"  {g:10s} h{h:<3d} n {s['n']:5d} d {s['days']:2d} excess {_bp(s['excess'])} {_ci_bp(s['excess_ci'])} p<0 {_p(s['p_lt0'])}"
                f" holm {pa:.4f} | short net {_bp(s['net'])} {_ci_bp(s['net_ci'])} | halves {_bp(s['h1_excess'])}/{_bp(s['h2_excess'])}"
                f" (n {s['n_h1']}/{s['n_h2']}) | gate {'PASS' if gt['gate'] else 'fail'} -> {row['label']}"
            )
        res[g] = {"horizons": hz, "verdict": p2.h1_family_verdict(hz)}
        print(f"  => family {g}: {res[g]['verdict']}")
    out["h1"] = res

    # 3. Sensitivities (all variants reported; none chosen after results).
    print("\n## H1 sensitivities (excess bp [CI], holm within variant; short net bp [CI])")
    variants: list[tuple[str, dict[str, Any]]] = [
        ("excl=+-h", {"excl_min": None}),
        ("no dd60 match", {"match_dd": False}),
        ("costs x2", {"cost_mult": 2.0}),
        ("walls gaps=0", {"gaps0": True}),
        ("born<=5bp", {"born_dist": 0.0005}),
        ("born<=20bp", {"born_dist": 0.0020}),
    ]
    sens: dict[str, Any] = {}
    for g in fams:
        for name, kw in [("without top-3 days", {}), *variants]:
            sums = {}
            for h in p2.HORIZONS_MIN:
                if name == "without top-3 days":
                    sums[h] = summarise_h1(base[(g, h)], top_k=3)
                else:
                    rows = [r for key in p2.PRIMARY for r in data.run(g, key, h, **kw)[0]]
                    sums[h] = summarise_h1(rows)
            ph = lf.holm([sums[h]["p_lt0"] if sums[h]["p_lt0"] is not None else 1.0 for h in p2.HORIZONS_MIN])
            sens[f"{g}:{name}"] = {f"h{h}": {**sums[h], "p_holm": pa} for h, pa in zip(p2.HORIZONS_MIN, ph, strict=True)}
            cells = "; ".join(
                f"h{h} n {sums[h]['n']} {_bp(sums[h]['excess'])} {_ci_bp(sums[h]['excess_ci'])} holm {pa:.3f} net {_bp(sums[h]['net'])}"
                f" {_ci_bp(sums[h]['net_ci'])}"
                for h, pa in zip(p2.HORIZONS_MIN, ph, strict=True)
            )
            print(f"  {g:10s} {name:18s} {cells}")
    out["h1_sens"] = sens

    # 4. Per asset (+ secondary spot ETH), heterogeneity, persistence.
    print("\n## H1 per key (excess bp [CI]; short net bp [CI]); spot ETH = secondary key, outside the families")
    pa_out: dict[str, Any] = {}
    for g in fams:
        for h in p2.HORIZONS_MIN:
            for key in (*p2.PRIMARY, *p2.SECONDARY):
                ks = f"{key[0]}:{key[1]}"
                s = summarise_h1(per_key[(g, ks, h)])
                pa_out[f"{g}:{ks}:h{h}"] = s
                print(
                    f"  {g:10s} h{h:<3d} {ks:20s} n {s['n']:5d} excess {_bp(s['excess'])} {_ci_bp(s['excess_ci'])} net {_bp(s['net'])} {_ci_bp(s['net_ci'])}"
                )
            rows = base[(g, h)]
            q = per_asset.cluster_robust_q([r["excess"] for r in rows], [r["key"] for r in rows], [r["day"] for r in rows])
            pa_out[f"{g}:Q:h{h}"] = q
            # persistence: best (most negative excess) key in the first half -> second half vs the other keys
            first = {ks: [r["excess"] for r in rows if r["key"] == ks and r["t"] < p2.SPLIT] for ks in {r["key"] for r in rows}}
            cand = {ks: _mean(v) for ks, v in first.items() if len(v) >= 5}
            pers = ""
            if cand:
                best = min(cand, key=lambda x: cand[x])
                sec_b = [r["excess"] for r in rows if r["key"] == best and r["t"] >= p2.SPLIT]
                sec_o = [r["excess"] for r in rows if r["key"] != best and r["t"] >= p2.SPLIT]
                pers = f"best 1st half {best} ({_bp(cand[best])}) -> 2nd half {_bp(_mean(sec_b))} (n {len(sec_b)}) vs rest {_bp(_mean(sec_o))} (n {len(sec_o)})"
                pa_out[f"{g}:persist:h{h}"] = pers
            qp = "n/a" if q["p"] is None else f"{q['p']:.3f}"
            print(f"    Q {q['q']:.2f} df {q['df']} p {qp} I2 {q['i2']:.2f} (keys with n >= 30: {q['k']}); {pers}")
    out["h1_per_key"] = pa_out

    # 5. Exploratory ask mirror (predicted: support, excess > 0).
    print("\n## H1 exploratory: ask mirror (pulled_near ask wall; predicted excess > 0), pooled primary keys")
    ask: dict[str, Any] = {}
    for g in ("ask_approached", "ask_born"):
        sums = {h: summarise_h1(base[(g, h)]) for h in p2.HORIZONS_MIN}
        ph = lf.holm([sums[h]["p_gt0"] if sums[h]["p_gt0"] is not None else 1.0 for h in p2.HORIZONS_MIN])
        for (h, s), pa in zip(sums.items(), ph, strict=True):
            ask[f"{g}:h{h}"] = {**s, "p_holm_gt0": pa}
            print(
                f"  {g:14s} h{h:<3d} n {s['n']:5d} excess {_bp(s['excess'])} {_ci_bp(s['excess_ci'])} p>0 holm {pa:.4f} | raw r {_bp(s['raw_r'])}"
            )
    out["h1_ask"] = ask
    out["h1_rows_base"] = {f"{g}:h{h}": rows for (g, h), rows in base.items() if g in fams}


def h2_rows_for_key(key: tuple[str, str], d: dict[str, Any]) -> tuple[list[dict[str, Any]], Counter[str]]:
    bars = d["bars"]
    c: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    for s in p2.sweeps(bars):
        if not (d["start"] <= s["ts"] < p2.EVENT_END):
            continue
        if not p2.risk_ok(s):
            c["risk_out"] += 1
            continue
        if not p2.covered(d["present"], d["gaps"], s["ts"] - p2.PRE_MS, s["ts"] + p2.BAR_MS):
            c["uncovered"] += 1
            continue
        t1 = s["ts"] + p2.BAR_MS
        cost = p2.side_cost(key[0], d["spreads"].get(t1))
        tr = {tgt: p2.h2_trade(bars, s, target_r=tgt, cost_side=cost) for tgt in (1.5, 2.0, 3.0)}
        if tr[2.0] is None:
            c["no_bars_after"] += 1
            continue
        cls = p2.classify_sweep(s, d["walls"])
        row = {
            "key": f"{key[0]}:{key[1]}",
            "t": s["ts"],
            "day": s["ts"] // p2.DAY_MS,
            "dir": s["dir"],
            "cls": cls,
            "kind": p2.absorbed_kind(s, d["walls"]) if cls == "absorbed" else None,
            "cls_z2": p2.classify_sweep(s, d["walls"], tol=0.0002),
            "cls_z10": p2.classify_sweep(s, d["walls"], tol=0.0010),
            "bar_gap": not p2.covered(d["present"], d["gaps"], s["ts"], t1, allow_gaps=False),
            "cost_side": cost,
            "r": tr[2.0]["r"],
            "net": tr[2.0]["net"],
            "net15": tr[1.5]["net"],  # type: ignore[index]
            "net30": tr[3.0]["net"],  # type: ignore[index]
            "outcome": tr[2.0]["outcome"],
        }
        rows.append(row)
        c[cls] += 1
    return rows, c


def h2_compare(rows: list[dict[str, Any]], treat: Any, ctrl: Any, val: str = "net", *, boot: bool = True) -> dict[str, Any]:
    from tradedesk.analytics import liquidation_flush as lf

    sel = [r for r in rows if treat(r) or ctrl(r)]
    tr = [treat(r) for r in sel]
    v = [r[val] for r in sel]
    st = [r["key"] for r in sel]
    dy = [r["day"] for r in sel]
    out: dict[str, Any] = {"n_t": sum(tr), "n_c": len(tr) - sum(tr), "delta": p2.stratified_delta(v, tr, st) if sel else math.nan}
    if boot and sel:
        b = p2.stratified_delta_boot(v, tr, st, dy)
        out["delta_ci"] = (float(np.quantile(b, 0.025)), float(np.quantile(b, 0.975))) if b.size else None
    tv = [r[val] for r in sel if treat(r)]
    td = [r["day"] for r in sel if treat(r)]
    cv = [r[val] for r in sel if not treat(r)]
    out["mean_t"] = _mean(tv)
    out["mean_c"] = _mean(cv)
    out["t_ci"] = lf.cluster_bootstrap_ci(tv, td) if boot and tv else None
    first, second = p2.split_halves(sel)
    out["delta_h1"] = (
        p2.stratified_delta([r[val] for r in first], [treat(r) for r in first], [r["key"] for r in first]) if first else math.nan
    )
    out["delta_h2"] = (
        p2.stratified_delta([r[val] for r in second], [treat(r) for r in second], [r["key"] for r in second]) if second else math.nan
    )
    return out


def _fmt_cmp(name: str, c: dict[str, Any]) -> str:
    return (
        f"  {name:24s} nT {c['n_t']:4d} nC {c['n_c']:4d} | T {c['mean_t']:+.3f} {_ci_r(c.get('t_ci'))} C {c['mean_c']:+.3f}"
        f" | delta {c['delta']:+.3f} {_ci_r(c.get('delta_ci'))} halves {c['delta_h1']:+.3f}/{c['delta_h2']:+.3f}"
    )


def h2_section(data: dict[tuple[str, str], dict[str, Any]], out: dict[str, Any]) -> None:
    from tradedesk.analytics import liquidation_flush as lf
    from tradedesk.analytics import per_asset

    allrows: list[dict[str, Any]] = []
    counts: dict[str, Any] = {}
    for key in (*p2.PRIMARY, *p2.SECONDARY):
        rows, c = h2_rows_for_key(key, data[key])
        counts[f"{key[0]}:{key[1]}"] = dict(c)
        allrows += rows
    out["h2_counts"] = counts
    print("\n## H2 sweeps by class (risk 5 bp - 2 %, covered)")
    for k, v in counts.items():
        print(f"  {k:20s} {json.dumps(v)}")
    prim = [r for r in allrows if tuple(r["key"].split(":")) in p2.PRIMARY]
    is_t = lambda r: r["cls"] == "absorbed"  # noqa: E731
    is_c = lambda r: r["cls"] == "control"  # noqa: E731

    # 1. Gate first (permutation SD of the stratified difference, labels shuffled within key x day: sign-blind).
    sel = [r for r in prim if is_t(r) or is_c(r)]
    se = p2.permutation_sd_delta(
        [r["net"] for r in sel], [is_t(r) for r in sel], [r["key"] for r in sel], [(r["key"], r["day"]) for r in sel]
    )
    m = p2.mde(se)
    gate = bool(m <= p2.H2_GATE_R)
    out["h2_gate"] = {
        "se": se,
        "mde": m,
        "gate_r": p2.H2_GATE_R,
        "gate": gate,
        "n_t": sum(map(is_t, sel)),
        "n_c": len(sel) - sum(map(is_t, sel)),
    }
    print(f"\n## H2 MDE gate: permutation SE {se:.3f} R -> MDE {m:.3f} R vs {p2.H2_GATE_R} R: {'PASS' if gate else 'fail'}")

    # 2. Primary.
    base = h2_compare(prim, is_t, is_c)
    halves_pos = bool(base["delta_h1"] > 0 and base["delta_h2"] > 0)
    verdict = p2.h2_verdict(
        gate, base["delta_ci"][0] if base.get("delta_ci") else None, base["t_ci"][0] if base.get("t_ci") else None, halves_pos
    )
    out["h2"] = {**base, "halves_pos": halves_pos, "verdict": verdict}
    print("\n## H2 primary (net R, target 2R, stratified by key; CI = day bootstrap 10 000)")
    print(_fmt_cmp("absorbed - control", base))
    print(f"  => H2: {verdict}")

    # 3. Sensitivities and exploratory splits.
    print("\n## H2 sensitivities (registered list) and exploratory splits")
    sens: dict[str, Any] = {}
    for name, rows, t, c, val in [
        ("strict: no gaps in bar", [r for r in prim if not r["bar_gap"]], is_t, is_c, "net"),
        ("target 1.5R", prim, is_t, is_c, "net15"),
        ("target 3R", prim, is_t, is_c, "net30"),
        ("zone 2 bp", prim, lambda r: r["cls_z2"] == "absorbed", lambda r: r["cls_z2"] == "control", "net"),
        ("zone 10 bp", prim, lambda r: r["cls_z10"] == "absorbed", lambda r: r["cls_z10"] == "control", "net"),
        ("costs x2", [r | {"net2x": r["net"] - (r["r"] - r["net"])} for r in prim], is_t, is_c, "net2x"),
        ("gross R (no costs)", prim, is_t, is_c, "r"),
        ("EXPL consumed only", prim, lambda r: r["kind"] == "consumed", is_c, "net"),
        ("EXPL long-lived only", prim, lambda r: r["kind"] == "long", is_c, "net"),
        ("EXPL both rules", prim, lambda r: r["kind"] == "both", is_c, "net"),
        ("EXPL spoof - control", prim, lambda r: r["cls"] == "spoof", is_c, "net"),
        ("EXPL long sweeps", [r for r in prim if r["dir"] == "long"], is_t, is_c, "net"),
        ("EXPL short sweeps", [r for r in prim if r["dir"] == "short"], is_t, is_c, "net"),
    ]:
        cmp_ = h2_compare(rows, t, c, val)
        sens[name] = cmp_
        print(_fmt_cmp(name, cmp_))
    # without the top-3 days of the absorbed group
    tv = [r["net"] for r in prim if is_t(r)]
    td = [r["day"] for r in prim if is_t(r)]
    _, _, drop = lf.without_top_days(tv, td, 3)
    cmp_ = h2_compare([r for r in prim if r["day"] not in drop], is_t, is_c)
    sens["without top-3 absorbed days"] = cmp_
    print(_fmt_cmp("without top-3 days", cmp_))
    out["h2_sens"] = sens

    # 4. Per key, heterogeneity, persistence.
    print("\n## H2 per key (absorbed / control net R; spot ETH = secondary)")
    pk: dict[str, Any] = {}
    for key in (*p2.PRIMARY, *p2.SECONDARY):
        ks = f"{key[0]}:{key[1]}"
        rk = [r for r in allrows if r["key"] == ks]
        c = h2_compare(rk, is_t, is_c)
        pk[ks] = c
        print(_fmt_cmp(ks, c))
    q = per_asset.cluster_robust_q(
        [r["net"] for r in prim if is_t(r)], [r["key"] for r in prim if is_t(r)], [r["day"] for r in prim if is_t(r)]
    )
    pk["Q_absorbed"] = q
    qp = "n/a" if q["p"] is None else f"{q['p']:.3f}"
    print(f"  Q (absorbed net R across keys) {q['q']:.2f} df {q['df']} p {qp} I2 {q['i2']:.2f} (keys with n >= 30: {q['k']})")
    first = {}
    for key in p2.PRIMARY:
        ks = f"{key[0]}:{key[1]}"
        rk = [r for r in prim if r["key"] == ks and r["t"] < p2.SPLIT]
        first[ks] = h2_compare(rk, is_t, is_c, boot=False)["delta"]
    okk = {k: v for k, v in first.items() if not math.isnan(v)}
    if okk:
        best = max(okk, key=lambda x: okk[x])
        sec = h2_compare([r for r in prim if r["key"] == best and r["t"] >= p2.SPLIT], is_t, is_c, boot=False)["delta"]
        rest = h2_compare([r for r in prim if r["key"] != best and r["t"] >= p2.SPLIT], is_t, is_c, boot=False)["delta"]
        pk["persist"] = {"best_first": best, "delta_first": okk[best], "delta_second": sec, "rest_second": rest}
        print(f"  persistence: best 1st half {best} ({okk[best]:+.3f}) -> 2nd half {sec:+.3f} vs rest {rest:+.3f}")
    out["h2_per_key"] = pk
    out["h2_rows"] = allrows


def demo_signals(con: sqlite3.Connection, walls: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Descriptive only: demo signals of S3 / S12 / S38 (Bybit) on BTC / ETH in the window, and how many had a
    defending-side Binance USD-M wall in the zone between the planned stop and entry (+-5 bp) at the fill / signal time
    (open then, or closed within the 10 min before). No verdict (other venue, small n)."""
    out: dict[str, Any] = {}
    q = (
        "SELECT setup, symbol, side, signal_ts, opened_ts, entry, stop, r_multiple, status FROM demo_trade"
        " WHERE setup IN ('S3', 'S12', 'S38') AND symbol IN ('BTC/USDT:USDT', 'ETH/USDT:USDT') AND signal_ts >= ? AND signal_ts < ?"
    )
    for setup, sym, side, sig, opened, entry, stop, rm, status in con.execute(q, (p2.REGIME_START, p2.EVENT_END)):
        t = int(opened or sig)
        lo, hi = sorted((float(stop), float(entry)))
        lo, hi = lo * (1 - p2.ZONE_TOL), hi * (1 + p2.ZONE_TOL)
        ws = walls["BTCUSDT" if sym.startswith("BTC") else "ETHUSDT"]
        defend = "bid" if side == "long" else "ask"
        has = any(
            w["side"] == defend and lo <= float(w["price"]) <= hi and int(w["open_ms"]) <= t and int(w["close_ms"]) >= t - p2.PRE_MS
            for w in ws
        )
        o = out.setdefault(setup, {"n": 0, "with_wall": 0, "closed": 0, "r_wall": [], "r_none": []})
        o["n"] += 1
        o["with_wall"] += int(has)
        if status == "closed" and rm is not None:
            o["closed"] += 1
            o["r_wall" if has else "r_none"].append(float(rm))
    for o in out.values():
        o["mean_r_wall"] = _mean(o.pop("r_wall")) if o.get("r_wall") is not None else math.nan
        o["mean_r_none"] = _mean(o.pop("r_none")) if o.get("r_none") is not None else math.nan
    return out


def sanity(data: dict[tuple[str, str], dict[str, Any]]) -> None:
    print("## Sanity (units, levels, gaps, consistency mid vs 5-min close)")
    for key, d in data.items():
        bars = d["bars"]
        gaps = sum(1 for a, b in zip(bars, bars[1:], strict=False) if b["ts"] - a["ts"] != p2.BAR_MS)
        diffs = [abs(d["mids"][b["ts"] + p2.BAR_MS] / b["close"] - 1) for b in bars if (b["ts"] + p2.BAR_MS) in d["mids"]]
        sp = [v for v in d["spreads"].values()]
        mids = list(d["mids"].values())
        print(
            f"  {key[0]}:{key[1]:8s} mids {len(mids)} median {statistics.median(mids):.1f}; spread median {statistics.median(sp) * 1e4:.2f} bp"
            f" p99 {sorted(sp)[int(0.99 * len(sp))] * 1e4:.2f} bp; 5m bars {len(bars)} gaps {gaps};"
            f" |mid(t1)/close - 1| median {statistics.median(diffs) * 1e4:.2f} bp p99 {sorted(diffs)[int(0.99 * len(diffs))] * 1e4:.1f} bp"
        )


async def pnl(a: argparse.Namespace) -> int:
    cache = Path(a.cache_dir)
    con = connect(a.db)
    data: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        for key in (*p2.PRIMARY, *p2.SECONDARY):
            start = p2.START_OF[key]
            walls, dg, de = p2.dedup_exact(load_walls(con, key[0], key[1], start - 3_600_000, p2.PRICE_END))
            mp = load_minute_prices(con, key[0], key[1], start - 2 * 3_600_000, p2.PRICE_END)
            bars = await bars_5m(None, cache, key, start - 2 * 3_600_000, p2.PRICE_END, False)
            if not bars:
                print(f"no cached 5-min bars for {key}: run the counts stage first")
                return 2
            bins, _ = p2.dd_bins(mp["mids"], start, p2.EVENT_END)
            cands = {h: p2.control_candidates(mp["mids"], start, p2.EVENT_END, h) for h in p2.HORIZONS_MIN}
            data[key] = {"start": start, "walls": walls, "bars": bars, "bins": bins, "cands": cands, **mp}
            print(f"{key}: walls {len(walls)} (dup {dg}/{de}), minute mids {len(mp['mids'])}, bars {len(bars)}, {_rss()}", flush=True)
        demo = demo_signals(con, {s: data[("binanceusdm", s)]["walls"] for s in ("BTCUSDT", "ETHUSDT")})
    finally:
        con.close()
    sanity(data)
    out: dict[str, Any] = {}
    h1_section(H1Data(data), out)
    print(f"  [{_rss()}]", flush=True)
    h2_section(data, out)
    out["demo"] = demo
    print("\n## Demo signals (descriptive, Bybit; Binance USD-M wall of the defending side between stop and entry)")
    for s, o in demo.items():
        print(
            f"  {s}: n {o['n']}, with wall {o['with_wall']}, closed {o['closed']}, mean R with wall {o['mean_r_wall']:+.2f} / without {o['mean_r_none']:+.2f}"
        )
    if not demo:
        print("  no S3 / S12 / S38 demo signals on BTC / ETH in the window")
    p = cache / "pnl.json"
    p.write_text(json.dumps(out, default=str))
    print(f"\nfull output: {p}; {_rss()}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["counts", "pnl"])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE)
    ap.add_argument("--no-fetch", action="store_true", help="use cached bars only (H2 counts empty without them)")
    a = ap.parse_args()
    return asyncio.run(counts(a) if a.stage == "counts" else pnl(a))


if __name__ == "__main__":
    sys.exit(main())
