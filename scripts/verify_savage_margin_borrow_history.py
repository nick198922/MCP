"""Savage margin shorts, item 2: Binance borrow rate (CoinGlass, daily) of the alts he margin-shorted vs matched
controls of the same day; matched-set AUC per feature.

Card: docs/ideas/IDEA-20261227-savage-margin-shorts.md, item 2 (registration «Попередня реєстрація п. 2»).
Analytics: src/tradedesk/analytics/savage_margin_borrow.py. Journal parsing reused from verify_savage_margin_class.py.

Inputs (untrusted data, read as data only): journals under ``--savage-dir`` (journal{1,2,3}/journal{N}.csv);
CoinGlass ``borrow_binance_<COIN>_1d.json.gz`` in ``--coinglass-dir`` (private, never copied into the repo; only
aggregate numbers are printed). Binance USDT-M 1d bars through the runtime providers (``rt.binance_vision``,
monthly archive files), cached per (symbol, month) under ``<cache-dir>/k1d/<SYM>/<YYYY-MM>.json`` (rows
``[open_ms, open, high, low, close, quote_volume]`` or ``null`` for a month the symbol did not trade).

Usage:
  uv run python scripts/verify_savage_margin_borrow_history.py --smoke              # counts only, no metric
  uv run python scripts/verify_savage_margin_borrow_history.py --smoke --smoke-days 5   # small timing sample
  uv run python scripts/verify_savage_margin_borrow_history.py --run                # full registered test
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import gzip
import json
import logging
import math
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common_helpers import read_json, rss_mb, write_json  # noqa: E402
from verify_savage_margin_class import default_coinglass_dir, load_journal_rows  # noqa: E402

from tradedesk.analytics import savage_margin_borrow as smb  # noqa: E402
from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci, cluster_bootstrap_means  # noqa: E402
from tradedesk.analytics.per_asset import asset_stats, heterogeneity, persistence  # noqa: E402
from tradedesk.analytics.savage_margin_class import norm_asset  # noqa: E402
from tradedesk.core.errors import ProviderError  # noqa: E402

# ---- registered parameters (card «Попередня реєстрація п. 2», 27.12)
SEED = 20261227
K = 5  # controls per event
N_BINS = 5  # turnover quintiles of the day's eligible coins
LAG = 1  # features and matching use day D - 1 (the bar / rate row that ends at D 00:00 UTC)
N_BOOT = 10_000
N_PERM = 10_000
M_TESTS = len(smb.FEATURES)  # Bonferroni over 3 features
ALPHA_GATE = 0.05 / M_TESTS
MAX_MDE = 0.15
PERP_PATTERNS = ("{c}USDT", "1000{c}USDT", "1000000{c}USDT", "1M{c}USDT")
CACHE_DEFAULT = "/home/tradedesk/.cache/tradedesk-agents/savage_margin_borrow_history"
SAVAGE_DEFAULT = "/home/tradedesk/.cache/tradedesk-agents/savage"


def emit(msg: str) -> None:
    print(msg, flush=True)


def day_num(date: str) -> int:
    return int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp() // 86400)


def ymd(day: int) -> str:
    return datetime.fromtimestamp(day * 86400, UTC).strftime("%Y-%m-%d")


def month_of(day: int) -> str:
    return ymd(day)[:7]


# ------------------------------------------------------------------------------------------------ events


def load_events(sdir: Path) -> tuple[list[tuple[int, str]], collections.Counter]:
    """Unique (journal day, coin) of his margin-data SHORT rows on alts."""
    why: collections.Counter = collections.Counter()
    seen: set[tuple[int, str]] = set()
    for r in load_journal_rows(sdir):
        why["margin rows"] += 1
        if r["side"] != "short":
            why["not short"] += 1
            continue
        coin = norm_asset(r["ticker"])
        if not coin or coin in smb.EXCLUDED:
            why["not an alt"] += 1
            continue
        try:
            d = day_num(r["date"])
        except ValueError:
            why["bad date"] += 1
            continue
        if (d, coin) in seen:
            why["duplicate day+coin"] += 1
            continue
        seen.add((d, coin))
    why["events"] = len(seen)
    return sorted(seen), why


def load_rates(cdir: Path) -> dict[str, dict[int, float]]:
    files = sorted(cdir.glob("borrow_binance_*_1d.json.gz"))
    if not files:
        raise SystemExit(f"CoinGlass borrow files not found in {cdir} (pass --coinglass-dir or TRADEDESK_COINGLASS_DIR)")
    out = {}
    for p in files:
        coin = p.name[len("borrow_binance_") : -len("_1d.json.gz")].upper()
        with gzip.open(p) as fh:
            out[coin] = smb.daily_rate_map(json.load(fh).get("rows") or [])
    return out


# ------------------------------------------------------------------------------------------------ perp bars


async def um_symbols(rt: Any, cache: Path) -> list[str]:
    p = cache / "um_symbols.json"
    if p.exists():
        return read_json(p)
    syms = (await rt.binance_vision.um_symbols()).data
    write_json(p, syms)
    return syms


def kpath(cache: Path, sym: str, mo: str) -> Path:
    return cache / "k1d" / sym / f"{mo}.json"


async def fetch_bars(rt: Any, cache: Path, jobs: list[tuple[str, str]]) -> collections.Counter:
    sem = asyncio.Semaphore(8)
    errors: collections.Counter = collections.Counter()
    done, t0 = 0, time.time()

    async def one(sym: str, mo: str) -> None:
        nonlocal done
        async with sem:
            try:
                f = await rt.binance_vision.um_klines_monthly(sym, "1d", int(mo[:4]), int(mo[5:]))
                rows: Any = [[r[0], r[1], r[2], r[3], r[4], r[6]] for r in f.data]
            except ProviderError as e:
                if e.reason != "data_unavailable":
                    errors[e.reason] += 1
                    return
                rows = None
        write_json(kpath(cache, sym, mo), rows)
        done += 1
        if done % 200 == 0 or done == len(jobs):
            emit(f"  [fetch] {done}/{len(jobs)} in {time.time() - t0:.0f}s, rss {rss_mb():.0f} MB")

    await asyncio.gather(*[one(s, mo) for s, mo in jobs])
    return errors


def load_bars(cache: Path, sym: str, months: list[str]) -> dict[int, tuple[float, float]]:
    """day -> (quote volume, close / open - 1) of the symbol's 1d bars in ``months`` (cached files only)."""
    out: dict[int, tuple[float, float]] = {}
    for mo in months:
        p = kpath(cache, sym, mo)
        if not p.exists():
            continue
        rows = read_json(p) or []
        for r in rows:
            t, o, c, qv = int(r[0]), float(r[1]), float(r[4]), float(r[5])
            if t > 10**14:  # microsecond timestamps in newer archives
                t //= 1000
            if o > 0 and qv > 0:
                out[smb.day_of_ms(t)] = (qv, c / o - 1.0)
    return out


# ------------------------------------------------------------------------------------------------ design


class Panel:
    """Per coin: rates (CoinGlass) and perp bars (UM 1d, preferring ``<COIN>USDT`` over multiplier tickers)."""

    def __init__(self, rates: dict[str, dict[int, float]], bars: dict[str, list[dict[int, tuple[float, float]]]]):
        self.rates, self.bars = rates, bars

    def bar(self, coin: str, day: int) -> tuple[float, float] | None:
        for series in self.bars.get(coin, []):
            if day in series:
                return series[day]
        return None

    def units(self, day: int, lag: int) -> dict[str, tuple[float, float]]:
        """Eligible coins for events on ``day``: an alt with a CoinGlass rate row and a perp bar on day - lag."""
        out = {}
        for coin, r in self.rates.items():
            if coin in smb.EXCLUDED or (day - lag) not in r:
                continue
            b = self.bar(coin, day - lag)
            if b is not None:
                out[coin] = (math.log(b[0]), b[1])
        return out


def build_sets(
    panel: Panel, events: list[tuple[int, str]], *, lag: int, k: int, use_bins: bool, seed: int
) -> tuple[list[dict[str, Any]], collections.Counter]:
    """Matched sets: {"day", "coin", "controls", "feat": {coin: features}} for each covered event."""
    by_day: dict[int, list[str]] = collections.defaultdict(list)
    for d, c in events:
        by_day[d].append(c)
    rng = np.random.default_rng(seed)
    why: collections.Counter = collections.Counter()
    sets = []
    for d in sorted(by_day):
        units = panel.units(d, lag)
        why["pool size sum"] += len(units)
        m = smb.match_controls(sorted(by_day[d]), units, k=k, rng=rng, n_bins=N_BINS, use_bins=use_bins)
        for c in sorted(by_day[d]):
            if c not in panel.rates:
                why["event: no CoinGlass file"] += 1
                continue
            if (d - lag) not in panel.rates[c]:
                why["event: no rate on D-lag"] += 1
                continue
            if c not in units:
                why["event: no perp bar on D-lag"] += 1
                continue
            if not m[c]:
                why["event: no control"] += 1
                continue
            why["event: covered"] += 1
            feats = {u: smb.borrow_features(panel.rates[u], d, lag=lag) for u in [c, *m[c]]}
            sets.append({"day": d, "coin": c, "controls": m[c], "feat": feats})
    return sets, why


def design_counts(sets: list[dict[str, Any]], why: collections.Counter, n_days: int) -> dict[str, Any]:
    """Counts only (no outcome): events, controls, feature coverage, projected MDE from the H0 standard error."""
    n_ctrl = [len(s["controls"]) for s in sets]
    cov = {}
    for f in smb.FEATURES:
        ks = []
        for s in sets:
            if s["feat"][s["coin"]][f] is None:
                continue
            k_ok = sum(1 for c in s["controls"] if s["feat"][c][f] is not None)
            if k_ok:
                ks.append(k_ok)
        se = smb.null_se(ks)
        cov[f] = {
            "events_scored": len(ks),
            "controls_scored": sum(ks),
            "null_se": se,
            "projected_mde": smb.mde_auc(se, m_tests=M_TESTS) if se else None,
        }
    return {
        "events_covered": len(sets),
        "event_days": len({s["day"] for s in sets}),
        "event_coins": len({s["coin"] for s in sets}),
        "controls_per_event": dict(sorted(collections.Counter(n_ctrl).items())),
        "mean_pool": why["pool size sum"] / n_days if n_days else 0.0,
        "drops": {k: v for k, v in why.items() if k.startswith("event")},
        "features": cov,
    }


# ------------------------------------------------------------------------------------------------ metric


def feature_block(sets: list[dict[str, Any]], f: str, *, n_boot: int, n_perm: int) -> dict[str, Any]:
    rows = []
    for s in sets:
        e = s["feat"][s["coin"]][f]
        cs = [s["feat"][c][f] for c in s["controls"]]
        u = smb.set_u(e, cs)
        if u is not None:
            rows.append((s, e, [c for c in cs if c is not None], u))
    us = [r[3] for r in rows]
    days = [r[0]["day"] for r in rows]
    auc = smb.matched_auc(us)
    res: dict[str, Any] = {"n": len(rows), "days": len(set(days)), "auc": auc}
    if len(set(days)) < 2:
        return {**res, "ci": None, "ci95": None}
    res["ci"] = cluster_bootstrap_ci(us, days, n_boot=n_boot, seed=SEED, alpha=ALPHA_GATE)
    res["ci95"] = cluster_bootstrap_ci(us, days, n_boot=n_boot, seed=SEED, alpha=0.05)
    res["boot_sd"] = float(np.std(cluster_bootstrap_means(us, days, n_boot=n_boot, seed=SEED), ddof=1))
    res["null_se"] = smb.null_se([len(r[2]) for r in rows])
    res["perm_p"] = smb.permutation_p([(r[1], r[2]) for r in rows], auc, n_perm=n_perm, seed=SEED) if n_perm else None
    res["_u"] = us
    res["_days"] = days
    res["_coins"] = [r[0]["coin"] for r in rows]
    return res


def per_asset_block(res: dict[str, Any]) -> dict[str, Any]:
    us, days, coins = res["_u"], res["_days"], res["_coins"]
    med = statistics.median(days)
    vals = [u - 0.5 for u in us]
    tab = [
        {"coin": s.asset, "n": s.n, "auc": s.mean + 0.5, "ci": None if s.ci is None else (s.ci[0] + 0.5, s.ci[1] + 0.5)}
        for s in asset_stats(vals, coins, min_n=5)
    ]
    het = heterogeneity(vals, coins, min_n=5)
    pers = persistence(vals, coins, days, [d < med for d in days], min_n_is=3, top_frac=0.25, n_boot=2000, seed=SEED)
    return {"table": tab, "heterogeneity": het, "persistence": pers}


def strip(res: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in res.items() if not k.startswith("_")}


def variant(panel: Panel, events: list[tuple[int, str]], name: str, *, lag: int, k: int, use_bins: bool, n_perm: int) -> dict[str, Any]:
    sets, _ = build_sets(panel, events, lag=lag, k=k, use_bins=use_bins, seed=SEED)
    return {f: strip(feature_block(sets, f, n_boot=N_BOOT, n_perm=n_perm)) for f in smb.FEATURES} | {"_name": name}


def fmt_res(r: dict[str, Any]) -> str:
    ci = r.get("ci")
    c95 = r.get("ci95")
    a = r.get("auc")
    s = f"n={r['n']:4d} days={r['days']:3d} AUC={a:.3f}" if a is not None else f"n={r['n']} AUC=—"
    if ci:
        s += f" CI98.3=[{ci[0]:.3f};{ci[1]:.3f}]"
    if c95:
        s += f" CI95=[{c95[0]:.3f};{c95[1]:.3f}]"
    if r.get("perm_p") is not None:
        s += f" perm_p={r['perm_p']:.4f}"
    return s


def run_metric(panel: Panel, events: list[tuple[int, str]], sets: list[dict[str, Any]], out: dict[str, Any]) -> None:
    lines = []
    prim = {f: feature_block(sets, f, n_boot=N_BOOT, n_perm=N_PERM) for f in smb.FEATURES}
    ses = [max(r.get("boot_sd") or 0.0, r.get("null_se") or 0.0) for r in prim.values() if r.get("auc") is not None]
    mde = smb.mde_auc(max(ses), m_tests=M_TESTS) if ses else None
    verdict = smb.overall_verdict(prim, mde=mde, max_mde=MAX_MDE)
    out["primary"] = {f: strip(r) for f, r in prim.items()}
    out["mde"] = mde
    out["verdict"] = verdict
    out["gates"] = {f: smb.feature_verdict(r.get("auc"), r.get("ci")) for f, r in prim.items()}
    mde_s = f"{mde:.3f}" if mde is not None else "—"
    lines.append(f"PRIMARY lag={LAG} K={K} bins={N_BINS}: MDE={mde_s} (max {MAX_MDE}) verdict {verdict}")
    for f, r in prim.items():
        lines.append(f"  {f:5s} {fmt_res(r)} gate={out['gates'][f]}")

    # registered robustness variants (all reported; none changes the verdict)
    out["variants"] = {}
    for name, kw in (
        ("lag2", {"lag": 2, "k": K, "use_bins": True}),
        ("K10", {"lag": LAG, "k": 10, "use_bins": True}),
        ("no_turnover_bins", {"lag": LAG, "k": K, "use_bins": False}),
    ):
        v = variant(panel, events, name, lag=kw["lag"], k=kw["k"], use_bins=kw["use_bins"], n_perm=0)
        v.pop("_name")
        out["variants"][name] = v
        lines.append(f"VARIANT {name}")
        lines += [f"  {f:5s} {fmt_res(v[f])}" for f in smb.FEATURES]

    days_sorted = sorted({s["day"] for s in sets})
    med = statistics.median(days_sorted)
    cnt = collections.Counter(s["day"] for s in sets)
    top2 = {d for d, _ in cnt.most_common(2)}
    for name, keep in (
        ("first_half", lambda s: s["day"] < med),
        ("second_half", lambda s: s["day"] >= med),
        ("without_top2_days", lambda s: s["day"] not in top2),
    ):
        sub = [s for s in sets if keep(s)]
        v = {f: strip(feature_block(sub, f, n_boot=N_BOOT, n_perm=0)) for f in smb.FEATURES}
        out["variants"][name] = v
        lines.append(f"SPLIT {name}")
        lines += [f"  {f:5s} {fmt_res(v[f])}" for f in smb.FEATURES]

    out["per_asset"] = {}
    for f, r in prim.items():
        if r.get("auc") is None or r.get("ci") is None:
            continue
        pa = per_asset_block(r)
        out["per_asset"][f] = pa
        h, p = pa["heterogeneity"], pa["persistence"]
        lines.append(
            f"PER-ASSET {f}: coins n>=5 {len(pa['table'])}; Cochran Q={h.get('q', float('nan')):.1f} df={h.get('df')} "
            f"p={h.get('p')} I2={h.get('i2', float('nan')):.2f}; persistence top-vs-rest OOS diff={p.get('diff')} ci={p.get('diff_ci')} rho={p.get('rho')}"
        )
    out["summary"] = lines
    emit("\n".join(lines))


# ------------------------------------------------------------------------------------------------ main


def run(a: argparse.Namespace) -> None:
    t0 = time.time()
    cache = Path(a.cache_dir)
    events, why_ev = load_events(Path(a.savage_dir))
    rates = load_rates(Path(a.coinglass_dir))
    emit(f"events {dict(why_ev)}; CoinGlass coins {len(rates)}; rss {rss_mb():.0f} MB")
    days = sorted({d for d, _ in events})
    if a.smoke_days:
        keep = set(days[: a.smoke_days])
        events = [e for e in events if e[0] in keep]
        days = sorted(keep)
    months = sorted({month_of(d - dd) for d in days for dd in (1, 2)})
    emit(f"event days {len(days)} ({ymd(days[0])} … {ymd(days[-1])}); bar months {months[0]} … {months[-1]} ({len(months)})")

    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    async def go() -> dict[str, list[str]]:
        try:
            syms = set(await um_symbols(rt, cache))
            perp_of = {c: [p.format(c=c) for p in PERP_PATTERNS if p.format(c=c) in syms] for c in rates if c not in smb.EXCLUDED}
            jobs = [(s, mo) for ps in perp_of.values() for s in ps for mo in months if not kpath(cache, s, mo).exists()]
            emit(f"UM symbols {len(syms)}; alts with a perp ticker {sum(1 for v in perp_of.values() if v)}; bar files to fetch {len(jobs)}")
            if jobs and not a.no_net:
                errs = await fetch_bars(rt, cache, jobs)
                emit(f"fetch done in {time.time() - t0:.0f}s; transient errors {dict(errs)}")
            return perp_of
        finally:
            await rt.aclose()

    perp_of = asyncio.run(go())
    multi = sum(1 for v in perp_of.values() if len(v) > 1)
    bars = {c: [load_bars(cache, s, months) for s in ps] for c, ps in perp_of.items() if ps}
    panel = Panel(rates, bars)
    sets, why = build_sets(panel, events, lag=LAG, k=K, use_bins=True, seed=SEED)
    dc = design_counts(sets, why, len(days))
    emit(f"coins with >1 perp ticker (prefer <COIN>USDT): {multi}; rss {rss_mb():.0f} MB")
    emit(
        f"DESIGN (counts only): covered events {dc['events_covered']} on {dc['event_days']} days, {dc['event_coins']} coins; "
        f"mean pool/day {dc['mean_pool']:.0f}; controls per event {dc['controls_per_event']}; drops {dc['drops']}"
    )
    for f, c in dc["features"].items():
        pm = c["projected_mde"]
        emit(
            f"  feature {f:5s}: events scored {c['events_scored']}, controls scored {c['controls_scored']}, "
            f"projected MDE (H0 SE, Bonferroni 3, power 0.8) {pm:.3f}"
            if pm
            else f"  feature {f:5s}: no scored sets"
        )
    out: dict[str, Any] = {
        "params": {"seed": SEED, "k": K, "n_bins": N_BINS, "lag": LAG, "n_boot": N_BOOT, "n_perm": N_PERM, "m_tests": M_TESTS},
        "events": dict(why_ev),
        "design": dc,
    }
    if a.smoke or not a.run:
        emit(f"smoke done in {time.time() - t0:.0f}s, peak rss {rss_mb():.0f} MB (no metric computed)")
        return
    run_metric(panel, events, sets, out)
    p = Path(a.out)
    write_json(p, out)
    emit(f"written {p}; {time.time() - t0:.0f}s, peak rss {rss_mb():.0f} MB")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--savage-dir", default=SAVAGE_DEFAULT)
    ap.add_argument("--coinglass-dir", default=default_coinglass_dir())
    ap.add_argument("--cache-dir", default=CACHE_DEFAULT)
    ap.add_argument("--out", default=f"{CACHE_DEFAULT}/result.json")
    ap.add_argument("--no-net", action="store_true", help="cached bars only")
    ap.add_argument("--smoke", action="store_true", help="design counts only, no metric")
    ap.add_argument("--smoke-days", type=int, default=0, help="limit to the first N event days (timing sample)")
    ap.add_argument("--run", action="store_true", help="full registered test (metric)")
    run(ap.parse_args())


if __name__ == "__main__":
    main()
