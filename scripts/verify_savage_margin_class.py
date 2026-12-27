"""Savage "Margin Data" trade class: self-reported net R with CI from his journals, and a 1m price audit of the
margin shorts he opened on his streams.

Card: docs/ideas/IDEA-20261227-savage-margin-shorts.md, item 1 (registration: the card's «Попередня реєстрація»).
Report: docs/verification/2026-12-27-savage-margin-class.md.

Inputs (untrusted data, read as data only) under ``--savage-dir``: journal{1,2,3}/journal{N}.csv (Notion exports),
streams/<id>/notes.json. Binance borrow rates: CoinGlass 1d files ``borrow_binance_<COIN>_1d.json.gz`` in
``--coinglass-dir`` (percent per day). 1m bars through the runtime providers (``Bars`` of verify_savage_trades.py:
Binance vision daily files / REST, Bybit through ccxt), cached per (venue, symbol, UTC day) under
``<savage-dir>/k1m/`` (shared with the other Savage runners).

Usage:
  uv run python scripts/verify_savage_margin_class.py --smoke 3          # parse + fetch timing, no outcome numbers
  uv run python scripts/verify_savage_margin_class.py --out ~/.cache/tradedesk-agents/savage_margin_class/result.json
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import csv
import dataclasses
import gzip
import json
import logging
import os
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common_helpers import rss_mb, write_json  # noqa: E402
from verify_savage_trades import Bars  # noqa: E402

from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci  # noqa: E402
from tradedesk.analytics.per_asset import asset_stats, heterogeneity, persistence  # noqa: E402
from tradedesk.analytics.savage_margin_class import (  # noqa: E402
    DAY_MS,
    MINUTE_MS,
    StreamTrade,
    class_verdict,
    coinglass_daily_rate,
    cost_r,
    fill_minute,
    is_margin_row,
    journal_r,
    outcome_class,
    simulate_short,
    stream_margin_shorts,
    venue_order,
)

# ---- registered parameters (card «Попередня реєстрація», 27.12)
FEE_SIDE = 0.0007
FLAT_APR = 0.30  # borrow when CoinGlass has no rate for the coin / day
HOLD_DAYS_JOURNAL = 1.0
HORIZON_H = 72
DEFAULT_RR = 2.0  # stream target when the notes give none
ENTRY_BEFORE_MIN, ENTRY_AFTER_MIN = 5, 30  # fill = first 1m bar holding the entry in [t - 5 min, t + 30 min]
N_BOOT = 10_000
SENS_STOP = (0.01, 0.02, 0.05)
SENS_HOLD = (0.25, 1.0, 3.0)
SENS_APR = (0.0, 0.10, 0.30, 1.00)
SENS_FEE = (0.0007, 0.0014)


def day_ms(date: str) -> int:
    return int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp() * 1000)


# ------------------------------------------------------------------------------------------------ loading


def load_journal_rows(sdir: Path) -> list[dict[str, Any]]:
    out = []
    for j in (1, 2, 3):
        p = sdir / f"journal{j}" / f"journal{j}.csv"
        with p.open(encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if not is_margin_row(row):
                    continue
                r, status = journal_r(row)
                out.append(
                    {
                        "journal": j,
                        "no": row.get("№"),
                        "date": (row.get("Date") or "")[:10],
                        "ticker": (row.get("Ticker") or "").upper().strip(),
                        "side": (row.get("Position") or "").lower(),
                        "result": row.get("Result") or "",
                        "outcome": outcome_class(row.get("Result")),
                        "r": r,
                        "status": status,
                    }
                )
    return out


def load_stream_trades(sdir: Path, margin_keys: set[tuple[str, str]]) -> tuple[list[StreamTrade], collections.Counter]:
    trades: list[StreamTrade] = []
    why: collections.Counter = collections.Counter()
    files = sorted((sdir / "streams").glob("*/notes.json"))
    why["notes files"] = len(files)
    for p in files:
        try:
            notes = json.loads(p.read_text())
        except (OSError, ValueError):
            why["notes unreadable"] += 1
            continue
        t, w = stream_margin_shorts(notes, margin_keys, stream_id=p.parent.name)
        trades += t
        why.update(w)
    return trades, why


COINGLASS_DIR_DEFAULT = "/home/tradedesk/private/data/coinglass"


def default_coinglass_dir() -> str:
    """``TRADEDESK_COINGLASS_DIR`` if set, else the fixed server path. Not ``Path.home()``: agents run with another
    HOME, where ``private/`` does not exist (critic 27.12: every rate silently fell back to the flat APR)."""
    return os.environ.get("TRADEDESK_COINGLASS_DIR") or COINGLASS_DIR_DEFAULT


class Borrow:
    """CoinGlass Binance borrow rates, one file per coin, loaded on first use. A missing directory or one without
    any ``borrow_binance_*_1d.json.gz`` file is an error (no silent flat-APR run); a coin without a file or a day
    without a rate falls back to ``FLAT_APR`` and is counted apart in ``stats``."""

    def __init__(self, d: Path) -> None:
        if not d.is_dir() or next(d.glob("borrow_binance_*_1d.json.gz"), None) is None:
            raise SystemExit(f"CoinGlass borrow files not found in {d} (pass --coinglass-dir or TRADEDESK_COINGLASS_DIR)")
        self.d, self.rows, self.stats = d, {}, collections.Counter()
        self.no_file: set[str] = set()

    def daily(self, coin: str, date: str) -> float:
        if coin not in self.rows:
            p = self.d / f"borrow_binance_{coin}_1d.json.gz"
            try:
                with gzip.open(p) as fh:
                    self.rows[coin] = json.load(fh).get("rows") or []
            except (OSError, ValueError):
                self.rows[coin] = []
                self.no_file.add(coin)
        v = coinglass_daily_rate(self.rows[coin], day_ms(date))
        if v is None:
            self.stats["flat APR: no coin file" if coin in self.no_file else "flat APR: no rate on date"] += 1
            return FLAT_APR / 365.0
        self.stats["coinglass"] += 1
        return v


# ------------------------------------------------------------------------------------------------ statistics


def summ(values: list[float], clusters: list[str]) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "ci": None, "days": 0}
    ci = cluster_bootstrap_ci(values, clusters, n_boot=N_BOOT)
    return {"n": n, "mean": float(np.mean(values)), "ci": ci, "days": len(set(clusters))}


def fmt(s: dict[str, Any]) -> str:
    if not s["n"]:
        return "n=0"
    ci = f"[{s['ci'][0]:+.3f}; {s['ci'][1]:+.3f}]" if s["ci"] else "[—]"
    return f"n={s['n']:4d} days={s['days']:4d} mean={s['mean']:+.3f} CI {ci}"


def journal_block(rows: list[dict], borrow: Borrow, stop_frac: float, out: dict, lines: list[str]) -> None:
    usable = [r for r in rows if r["r"] is not None]
    st = collections.Counter(r["status"] for r in rows)
    oc = collections.Counter(r["outcome"] for r in rows)
    lines.append(f"journal margin rows {len(rows)}  status {dict(st)}  outcome {dict(oc)}")
    out["journal_counts"] = {"rows": len(rows), "status": dict(st), "outcome": dict(oc)}
    shares = {k: v / len(rows) for k, v in oc.items()}
    out["journal_outcome_shares"] = shares

    def net(r: dict, sf: float = stop_frac, hold: float = HOLD_DAYS_JOURNAL, apr: float | None = None, fee: float = FEE_SIDE) -> float:
        b = borrow.daily(r["ticker"], r["date"]) if apr is None else apr / 365.0
        return r["r"] - cost_r(sf, fee_side=fee, borrow_daily=b, hold_days=hold)

    samples = {
        "A_all_margin (primary)": usable,
        "B_shorts": [r for r in usable if r["side"] == "short"],
        "C_as_counted_27.12 (both numbers only)": [r for r in usable if r["status"] == "both"],
    }
    out["journal"] = {}
    for name, s in samples.items():
        cl = [r["date"] for r in s]
        g, n_ = summ([r["r"] for r in s], cl), summ([net(r) for r in s], cl)
        out["journal"][name] = {"gross": g, "net": n_}
        lines.append(f"  {name:42s} gross {fmt(g)}")
        lines.append(f"  {'':42s} net   {fmt(n_)}")
    prim = usable
    cl = [r["date"] for r in prim]
    lines.append("  by journal (net):")
    out["by_journal"] = {}
    for j in (1, 2, 3):
        s = [r for r in prim if r["journal"] == j]
        x = summ([net(r) for r in s], [r["date"] for r in s])
        out["by_journal"][j] = x
        lines.append(f"    journal{j} {fmt(x)}")
    by_m: dict[str, list[dict]] = collections.defaultdict(list)
    for r in prim:
        by_m[r["date"][:7]].append(r)
    out["by_month"] = {
        m: {
            "n": len(v),
            "mean_net": float(np.mean([net(r) for r in v])),
            "sl": sum(r["outcome"] == "sl" for r in v) / len(v),
            "be": sum(r["outcome"] == "be" for r in v) / len(v),
        }
        for m, v in sorted(by_m.items())
    }
    lines.append("  by month: " + "  ".join(f"{m}:{d['n']}/{d['mean_net']:+.2f}" for m, d in out["by_month"].items()))
    # sensitivity
    sens = []
    for sf in (*SENS_STOP, stop_frac):
        for hold in SENS_HOLD:
            for apr in SENS_APR:
                for fee in SENS_FEE:
                    v = [net(r, sf, hold, apr, fee) for r in prim]
                    sens.append(
                        {
                            "stop_frac": sf,
                            "hold_d": hold,
                            "apr": apr,
                            "fee": fee,
                            "mean": float(np.mean(v)),
                            "ci": cluster_bootstrap_ci(v, cl, n_boot=2000),
                        }
                    )
    out["journal_sensitivity"] = sens
    worst = min(sens, key=lambda d: d["mean"])
    lines.append(f"  sensitivity {len(sens)} variants: mean net from {worst['mean']:+.3f} ({worst}) to {max(d['mean'] for d in sens):+.3f}")
    # robustness: time split, top contributors
    dates = sorted({r["date"] for r in prim})
    mid = dates[len(dates) // 2]
    for name, s in (("first half", [r for r in prim if r["date"] < mid]), ("second half", [r for r in prim if r["date"] >= mid])):
        x = summ([net(r) for r in s], [r["date"] for r in s])
        out.setdefault("journal_split", {})[name] = x
        lines.append(f"  {name} (split {mid}) {fmt(x)}")
    nets = sorted(((net(r), i) for i, r in enumerate(prim)), reverse=True)
    drop = {i for _, i in nets[:5]}
    s = [r for i, r in enumerate(prim) if i not in drop]
    x = summ([net(r) for r in s], [r["date"] for r in s])
    out["journal_drop_top5_trades"] = x
    lines.append(f"  without top-5 trades {fmt(x)}")
    tick_sum = collections.Counter()
    for r in prim:
        tick_sum[r["ticker"]] += net(r)
    top3 = {t for t, _ in tick_sum.most_common(3)}
    s = [r for r in prim if r["ticker"] not in top3]
    x = summ([net(r) for r in s], [r["date"] for r in s])
    out["journal_drop_top3_tickers"] = {"tickers": sorted(top3), **x}
    lines.append(f"  without top-3 tickers {sorted(top3)} {fmt(x)}")
    # per asset (5a)
    vals, assets = [net(r) for r in prim], [r["ticker"] for r in prim]
    table = [dataclasses.asdict(s) for s in asset_stats(vals, assets, min_n=5)]
    out["per_asset"] = table
    het = heterogeneity(vals, assets, min_n=5)
    out["heterogeneity"] = {k: v for k, v in het.items() if isinstance(v, (int, float, str)) or v is None}
    lines.append(f"  per-asset: {len(table)} tickers with n>=5; heterogeneity {out['heterogeneity']}")
    ism = [r["date"] < mid for r in prim]
    per = persistence(vals, assets, cl, ism, min_n_is=3, min_n_oos_rho=3, n_boot=N_BOOT)
    out["persistence"] = {k: v for k, v in per.items() if k != "is_ranked"}
    lines.append(
        f"  persistence: top {per['top']} OOS {per['top_oos_mean']:+.3f} (n={per['n_top_oos']}) vs rest {per['rest_oos_mean']:+.3f} "
        f"(n={per['n_rest_oos']}), diff CI {per['diff_ci']}, rho {per['rho']:.2f} (k={per['rho_n']})"
    )


async def fetch_bars(bars: Bars, t: StreamTrade, horizon_h: int) -> tuple[str | None, str | None, list[tuple[int, float, float]]]:
    """Bars of the first venue in the notes' order that has bars around the entry time AND holds the entry price
    in the fill window; else the first venue with bars there (entry then 'not traded'); else nothing."""
    start, end = t.t_ms - 10 * MINUTE_MS, t.t_ms + (ENTRY_AFTER_MIN + 1) * MINUTE_MS + horizon_h * 3_600_000
    first: tuple[str, str, list] | None = None
    for venue in venue_order(t.exchange_text):
        sym = t.asset + "USDT"
        w = await bars.window(venue, sym, start, end)
        traded, _ = fill_minute(w, t.entry, t.t_ms, before_min=ENTRY_BEFORE_MIN, after_min=ENTRY_AFTER_MIN)
        if traded:
            return venue, sym, w
        if traded is False and first is None:
            first = (venue, sym, w)
    if first:
        return first
    return None, None, []


def stream_block(trades: list[StreamTrade], bars_by: dict, borrow: Borrow, jrows: list[dict], out: dict, lines: list[str]) -> None:
    jmap: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
    for r in jrows:
        jmap[(r["date"], r["ticker"])].append(r)
    recs = []
    for t in trades:
        venue, w = bars_by.get(id(t), (None, []))
        rec: dict[str, Any] = {
            "stream": t.stream_id,
            "n": t.n,
            "date": t.date,
            "asset": t.asset,
            "venue": venue,
            "entry": t.entry,
            "stop": t.stop,
            "target": t.target,
            "stop_frac": t.stop_frac,
            "margin_by": t.margin_by,
        }
        traded, fill_ms = fill_minute(w, t.entry, t.t_ms, before_min=ENTRY_BEFORE_MIN, after_min=ENTRY_AFTER_MIN) if w else (None, None)
        rec["entry_traded"], rec["fill_ms"] = traded, fill_ms
        risk = t.stop - t.entry
        start = (fill_ms if fill_ms is not None else t.t_ms) + MINUTE_MS
        tgt_main = t.target if t.target is not None else t.entry - DEFAULT_RR * risk
        variants = {
            "primary": (tgt_main, HORIZON_H),
            "rr1": (t.entry - risk, HORIZON_H),
            "rr2": (t.entry - 2 * risk, HORIZON_H),
            "primary_24h": (tgt_main, 24),
        }
        b_daily = borrow.daily(t.asset, t.date)
        for k, (tgt, h) in variants.items():
            sim = simulate_short(w, t.entry, t.stop, tgt, start, start - MINUTE_MS + h * 3_600_000) if w else None
            if sim is None:
                rec[k] = None
                continue
            hold = (sim["exit_ms"] - start + MINUTE_MS) / DAY_MS
            rec[k] = {**sim, "hold_d": hold, "net": sim["r"] - cost_r(t.stop_frac, fee_side=FEE_SIDE, borrow_daily=b_daily, hold_days=hold)}
        # stress (critic 27.12, exploratory, not the verdict): entry bar's high >= stop counts as a stop, and a stop
        # fills at -1.1R (gap slippage); costs as in primary
        p = rec["primary"]
        if p is not None and fill_ms is not None:
            hit_entry_bar = any(ts == fill_ms and h >= t.stop for ts, h, _ in w)
            r_st = -1.1 if (hit_entry_bar or p["exit"] == "stop") else p["r"]
            hold = MINUTE_MS / DAY_MS if hit_entry_bar else p["hold_d"]
            rec["primary_stress"] = {
                "entry_bar_stop": hit_entry_bar,
                "net": r_st - cost_r(t.stop_frac, fee_side=FEE_SIDE, borrow_daily=b_daily, hold_days=hold),
            }
        js = jmap.get((t.date, t.asset), [])
        rec["journal_rows"] = len(js)
        if len(js) == 1:
            rec["journal_r"], rec["journal_outcome"] = js[0]["r"], js[0]["outcome"]
        recs.append(rec)
    out["stream_trades"] = recs
    ok = [r for r in recs if r["entry_traded"] is True and r["primary"] is not None]
    lines.append(
        f"stream margin shorts {len(recs)}: bars {sum(r['venue'] is not None for r in recs)}, entry traded "
        f"{sum(r['entry_traded'] is True for r in recs)}, not traded {sum(r['entry_traded'] is False for r in recs)}, "
        f"venues {dict(collections.Counter(r['venue'] for r in recs))}"
    )
    out["stream"] = {}
    for k in ("primary", "rr1", "rr2", "primary_24h"):
        s = [r for r in ok if r[k] is not None]
        cl = [r["date"] for r in s]
        g, n_ = summ([r[k]["r"] for r in s], cl), summ([r[k]["net"] for r in s], cl)
        ex = collections.Counter(r[k]["exit"] for r in s)
        out["stream"][k] = {"gross": g, "net": n_, "exits": dict(ex)}
        lines.append(f"  {k:12s} gross {fmt(g)}  exits {dict(ex)}")
        lines.append(f"  {'':12s} net   {fmt(n_)}")
    s = [r for r in ok if r.get("primary_stress")]
    x = summ([r["primary_stress"]["net"] for r in s], [r["date"] for r in s])
    out["stream"]["primary_stress"] = {"net": x, "entry_bar_stops": sum(r["primary_stress"]["entry_bar_stop"] for r in s)}
    lines.append(
        f"  primary stress (entry-bar stop, stop -1.1R; exploratory) net {fmt(x)}  entry-bar stops {out['stream']['primary_stress']['entry_bar_stops']}"
    )
    out["stream_audit_mix"] = {
        "own_target": sum(r["target"] is not None for r in ok),
        "default_2R": sum(r["target"] is None for r in ok),
        "margin_by": dict(collections.Counter(r["margin_by"] for r in ok)),
        "with_journal_row": sum(r["journal_rows"] > 0 for r in ok),
        "stream_id_empty": sum(not r["stream"] for r in recs),
    }
    lines.append(f"  audit mix {out['stream_audit_mix']}")
    m = [r for r in ok if r.get("journal_outcome")]
    agree = collections.Counter((r["journal_outcome"], r["primary"]["exit"]) for r in m)
    out["stream_vs_journal"] = {f"{a}|{b}": c for (a, b), c in agree.items()}
    lines.append(f"  matched to one journal row: {len(m)}; (journal outcome | mechanical exit): {dict(agree)}")
    pj = [r for r in m if r.get("journal_r") is not None]
    if pj:
        lines.append(
            f"  same trades: journal R mean {np.mean([r['journal_r'] for r in pj]):+.3f} vs mechanical gross "
            f"{np.mean([r['primary']['r'] for r in pj]):+.3f} (n={len(pj)})"
        )


def run(a: argparse.Namespace) -> None:
    t0 = time.time()
    sdir = Path(a.savage_dir).expanduser()
    borrow = None if a.smoke else Borrow(Path(a.coinglass_dir).expanduser())  # fail before the long bar fetch
    jrows = load_journal_rows(sdir)
    margin_keys = {(r["date"], r["ticker"]) for r in jrows}
    trades, why = load_stream_trades(sdir, margin_keys)
    fracs = [t.stop_frac for t in trades]
    stop_med = statistics.median(fracs) if fracs else 0.02
    print(f"journal margin rows {len(jrows)}; stream margin shorts parsed {len(trades)}; drops {dict(why)}", flush=True)
    print(
        f"stop distance of parsed stream shorts: median {stop_med:.4f}, p25 {np.quantile(fracs, 0.25):.4f}, p75 {np.quantile(fracs, 0.75):.4f}"
        if fracs
        else "no stream shorts",
        flush=True,
    )
    rt = None
    if not a.no_net:
        from tradedesk.server import build_server

        _, rt = build_server()
        logging.getLogger("httpx").setLevel(logging.WARNING)
    bars = Bars(rt, sdir, a.no_net)
    todo = trades[: a.smoke] if a.smoke else trades
    bars_by: dict[int, tuple[str | None, list]] = {}

    async def go() -> None:
        for i, t in enumerate(todo, 1):
            venue, _sym, w = await fetch_bars(bars, t, HORIZON_H)
            bars_by[id(t)] = (venue, w)
            if i % 10 == 0 or a.smoke:
                print(
                    f"  bars {i}/{len(todo)} {t.date} {t.asset} venue={venue} n_bars={len(w)} {time.time() - t0:.0f}s rss {rss_mb():.0f} MB",
                    flush=True,
                )

    asyncio.run(go())
    print(f"bar stats {dict(bars.stats)}", flush=True)
    if a.smoke:
        print(f"smoke done: {len(todo)} trades in {time.time() - t0:.0f}s (no outcome metrics printed)")
        return
    assert borrow is not None
    out: dict[str, Any] = {
        "params": {
            "fee_side": FEE_SIDE,
            "flat_apr": FLAT_APR,
            "hold_days_journal": HOLD_DAYS_JOURNAL,
            "horizon_h": HORIZON_H,
            "default_rr": DEFAULT_RR,
            "stop_frac_journal": stop_med,
            "n_boot": N_BOOT,
        }
    }
    lines: list[str] = []
    journal_block(jrows, borrow, stop_med, out, lines)
    stream_block(trades, bars_by, borrow, jrows, out, lines)
    j = out["journal"]["A_all_margin (primary)"]["net"]
    s = out["stream"]["primary"]["net"]
    out["verdict"] = {
        "journal_self_report": class_verdict(j["mean"] or 0.0, j["ci"], auditable=False, n=j["n"]),
        "stream_audit": class_verdict(s["mean"] or 0.0, s["ci"], auditable=True, n=s["n"]),
    }
    out["borrow_stats"] = dict(borrow.stats)
    lines.append(f"verdict {out['verdict']}  borrow {dict(borrow.stats)}  peak rss {rss_mb():.0f} MB  {time.time() - t0:.0f}s")
    out["summary"] = lines
    p = Path(a.out).expanduser()
    write_json(p, out)
    print("\n".join(lines))
    print(f"written {p}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--savage-dir", default=str(Path.home() / ".cache/tradedesk-agents/savage"))
    ap.add_argument("--coinglass-dir", default=default_coinglass_dir())
    ap.add_argument("--out", default=str(Path.home() / ".cache/tradedesk-agents/savage_margin_class/result.json"))
    ap.add_argument("--no-net", action="store_true", help="cached 1m bars only")
    ap.add_argument("--smoke", type=int, default=0, help="parse, fetch bars of the first N stream trades, no outcomes")
    run(ap.parse_args())


if __name__ == "__main__":
    main()
