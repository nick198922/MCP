"""Order-book walls, item 2 of IDEA-20261114-book-walls: H1 (pulled_near bid wall) and H2 (absorbed sweep level).

    uv run python scripts/verify_book_walls_p2.py counts [--db PATH] [--cache-dir DIR] [--no-fetch]

Stage ``counts`` (registration, 2026-12-24) is blind to outcomes: it reads ``book_wall_event``, ``book_depth_minute``
and ``book_stream_hour`` READ-ONLY (``mode=ro``) and 5-minute bars of the same venues (through the runtime providers,
cached per file under ``--cache-dir``), and prints only counts: walls by reason / side, exact duplicates, H1 events by
group with their non-overlapping numbers and control pools (by row existence, never by price value), H2 sweeps by
class (a sweep is defined by its own bar; nothing after the sweep bar is read), stream / minute coverage, and the MDE
under the prior vols of ``analytics/book_walls_p2.py``. No return, R or price change after a wall is computed here.
The outcome stage (``pnl``) is added in the next run, after the registration is committed.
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["counts"])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE)
    ap.add_argument("--no-fetch", action="store_true", help="use cached bars only (H2 counts empty without them)")
    a = ap.parse_args()
    return asyncio.run(counts(a))


if __name__ == "__main__":
    sys.exit(main())
