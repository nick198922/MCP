"""IDEA-20261207-book-delta-multiday: does the +-1 % book imbalance of BTCUSDT over the last 2 closed UTC days predict the
next 3 days, beyond the return of those same 2 days?

Stages (run one at a time):

  fetch    bookDepth day files -> per-day features, daily klines, funding; per-file JSON cache, a rerun resumes
  quality  depth data only: coverage, thin-side days, agreement with the older cache; computes no return
  report   the registered test; ``--synthetic`` replaces all prices and funding by a seeded random walk, to check the code
           without showing any real outcome
  explore  EXPLORATORY, not registered: the primary without the fall of December 2026 (run after ``report``)

    uv run python scripts/verify_book_delta_multiday.py fetch
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common_helpers as cmn  # noqa: E402

from tradedesk.analytics import book_delta as bd  # noqa: E402
from tradedesk.analytics.market_makers_depth import depth_day_features, trailing_mean  # noqa: E402
from tradedesk.analytics.oi_depth_fragility import mean_ci_wider  # noqa: E402
from tradedesk.core.errors import ProviderError  # noqa: E402

CACHE = Path.home() / ".cache" / "tradedesk-agents" / "book_delta_multiday"
OLD_DEPTH = Path.home() / ".cache" / "tradedesk-agents" / "market_makers_depth" / "depth"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
FIRST_DAY = "2023-01-01"
LAST_DAY = "2026-12-06"  # last closed UTC day when the card was registered
DAY_MS = 86_400_000

# Registered in the card (docs/ideas/IDEA-20261207-book-delta-multiday.md) before any return was computed.
MIN_SNAP = 1440
MIN_HOURS = 20
MAX_THIN = 0.01
LOOKBACK, HORIZON = 2, 3
WINDOW, MIN_COUNT = 180, 120
OOS_START = "2025-10-01"
FEE_SIDE = 0.00055
SLIP_SIDE = 0.0005
SEED = 20261207
N_BOOT = 10_000
N_PLACEBO = 999
MIN_SHIFT = 30
FALL_FIRST_DAY = "2026-12-03"  # exploratory only: BTC fell on 2026-12-03..05 (seen after the registration commit)


def days_between(first: str, last: str) -> list[str]:
    a, b = (datetime.fromisoformat(x) for x in (first, last))
    return [(a + timedelta(days=i)).strftime("%Y-%m-%d") for i in range((b - a).days + 1)]


def months_of(days: list[str]) -> list[str]:
    return sorted({d[:7] for d in days})


# ---------------------------------------------------------------- fetch


async def fetch(cache: Path, limit_months: int | None) -> None:
    from tradedesk.server import build_server

    days = days_between(FIRST_DAY, LAST_DAY)
    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sem = asyncio.Semaphore(12)
    errors: Counter[str] = Counter()
    n_files = 0
    t0 = time.time()

    async def depth_day(s: str, d: str) -> Any:
        nonlocal n_files
        async with sem:
            try:
                f = await rt.binance_vision.um_book_depth_daily(s, d)
            except ProviderError as e:
                if e.reason == "data_unavailable":
                    return None
                errors[e.reason] += 1
                return "ERR"
            n_files += 1
            cols = (f.data["ts"], f.data["pct"], f.data["notional"])
            feat = {**depth_day_features(*cols, levels=(1.0,)), **bd.snapshot_quality(*cols)}
            return {k: (round(v, 6) if np.isfinite(v) else None) for k, v in feat.items()}

    try:
        for s in SYMBOLS:
            todo = [m for m in months_of(days) if cmn.needs_fetch(cache / "depth" / s / f"{m}.json")]
            for m in todo[:limit_months]:
                md = [d for d in days if d[:7] == m]
                res = await asyncio.gather(*[depth_day(s, d) for d in md])
                if "ERR" in res:
                    continue  # transient: a rerun retries the month
                cmn.write_json(cache / "depth" / s / f"{m}.json", dict(zip(md, res, strict=True)))
                print(f"{s} {m}: {n_files} files, {time.time() - t0:.0f}s, errors {dict(errors)}, rss {cmn.rss_mb():.0f} MB", flush=True)
            start = int(datetime.fromisoformat(FIRST_DAY).replace(tzinfo=UTC).timestamp() * 1000)
            end = int(datetime.fromisoformat(LAST_DAY).replace(tzinfo=UTC).timestamp() * 1000) + DAY_MS
            p = cache / "klines" / f"{s}.json"
            if cmn.needs_fetch(p):
                f = await rt.binance_futures.klines_range(s, "1d", start, end, max_pages=4)
                cmn.write_json(p, {"complete": f.data["complete"], "rows": [[float(x) for x in r[:6]] for r in f.data["rows"]]})
            p = cache / "funding" / f"{s}.json"
            if cmn.needs_fetch(p):
                f = await rt.exchanges.funding_rate_history_range("binanceusdm", f"{s[:-4]}/USDT:USDT", start, end)
                cmn.write_json(p, f.data)
                print(f"{s} funding: complete={f.data['complete']} truncated={f.data['truncated']} rows={len(f.data['rows'])}", flush=True)
    finally:
        await rt.aclose()
    print(f"done: {n_files} files in {time.time() - t0:.0f}s, errors {dict(errors)}, rss {cmn.rss_mb():.0f} MB")


def load_depth(cache: Path, s: str, days: list[str]) -> dict[str, np.ndarray]:
    """Aligned daily arrays of the cached depth features (NaN for missing days)."""
    rec: dict[str, Any] = {}
    for m in months_of(days):
        p = cache / "depth" / s / f"{m}.json"
        if p.exists():
            rec.update(cmn.read_json(p))
    keys = ("n_snap", "bid1", "ask1", "hours", "n_thin", "bid_med", "ask_med", "imb_snap")
    out = {k: np.full(len(days), np.nan) for k in keys}
    for i, d in enumerate(days):
        r = rec.get(d)
        for k in keys:
            if r and r.get(k) is not None:
                out[k][i] = r[k]
    return out


# ---------------------------------------------------------------- quality (depth only)


def stage_quality(cache: Path) -> None:
    days = days_between(FIRST_DAY, LAST_DAY)
    for s in SYMBOLS:
        x = load_depth(cache, s, days)
        have = np.isfinite(x["bid1"])
        imb = (x["bid1"] - x["ask1"]) / (x["bid1"] + x["ask1"])
        thin = x["n_thin"] / x["n_snap"]
        print(f"== {s}: {len(days)} days, with depth {have.sum()}")
        miss = [d for d, h in zip(days, have, strict=True) if not h]
        by_m = Counter(d[:7] for d in miss)
        print("  missing days by month:", dict(by_m))
        for q in (2880, 2500, 2000, 1440, 720):
            print(f"  days with n_snap < {q}: {int((x['n_snap'][have] < q).sum())}", end=";")
        print(f"\n  days with < 24 hours covered: {int((x['hours'][have] < 24).sum())}, < 20: {int((x['hours'][have] < 20).sum())}")
        print("  share of thin snapshots, days >0 / >1 % / >10 % / >50 %:", [int((thin[have] > c).sum()) for c in (0, 0.01, 0.1, 0.5)])
        print(
            "  |imbalance of daily means| quantiles 50/90/95/99/100 %:",
            np.round(np.quantile(np.abs(imb[have]), [0.5, 0.9, 0.95, 0.99, 1]), 3),
        )
        for i in sorted(np.flatnonzero(have), key=lambda i: -abs(imb[i]))[:14]:
            print(
                f"    {days[i]} imb {imb[i]:+.3f} snap-mean {x['imb_snap'][i]:+.3f} bid {x['bid1'][i] / 1e6:.0f}M ask {x['ask1'][i] / 1e6:.0f}M "
                f"med {x['bid_med'][i] / 1e6:.0f}/{x['ask_med'][i] / 1e6:.0f}M n {x['n_snap'][i]:.0f} h {x['hours'][i]:.0f} thin {thin[i]:.2f}"
            )
        print("  yearly mean / SD / lag-1 autocorrelation of the daily imbalance:")
        for y in ("2023", "2024", "2025", "2026"):
            v = imb[np.array([d[:4] == y for d in days]) & have]
            ac = float(np.corrcoef(v[1:], v[:-1])[0, 1])
            print(f"    {y}: n {v.size} mean {v.mean():+.4f} sd {v.std():.4f} ac1 {ac:+.2f}")
        diffs = []
        for p in sorted((OLD_DEPTH / s).glob("*.json")):
            for d, r in cmn.read_json(p).items():
                if r and d in days and r["bid1"] and np.isfinite(x["bid1"][days.index(d)]):
                    i = days.index(d)
                    diffs.append(max(abs(x["bid1"][i] / r["bid1"] - 1), abs(x["ask1"][i] / max(r["ask1"], 1) - 1)))
        print(
            f"  vs older cache: {len(diffs)} common days, max relative difference of bid1 / ask1 {max(diffs):.2e}"
            if diffs
            else "  no older cache"
        )


# ---------------------------------------------------------------- report (the registered test)


def day_ms(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000)


def daily_funding(rows: list[dict[str, Any]], days: list[str]) -> np.ndarray:
    """Funding per day d: settlements in (d 00:00, d+1 00:00] UTC, i.e. those paid by a position held from the open of d
    to the next open. Settlement stamps carry a few ms of jitter, so they are rounded to the hour first."""
    out = np.zeros(len(days))
    t0 = day_ms(days[0])
    for r in rows:
        hour = round((r["timestamp"] - t0) / 3_600_000)
        i = (hour - 1) // 24
        if 0 <= i < len(days):
            out[i] += float(r["fundingRate"])
    return out


class Series:
    """Aligned daily arrays of one symbol."""

    def __init__(self, cache: Path, s: str, synthetic: bool) -> None:
        self.days = days_between(FIRST_DAY, LAST_DAY)
        self.depth = load_depth(cache, s, self.days)
        n = len(self.days)
        if synthetic:
            rng = np.random.default_rng(1)
            self.open = 100 * np.exp(np.cumsum(rng.normal(0, 0.025, n)))
            self.funding = rng.normal(0.0002, 0.0002, n)
            return
        k, f = cmn.read_json(cache / "klines" / f"{s}.json"), cmn.read_json(cache / "funding" / f"{s}.json")
        if not (k["complete"] and f["complete"]):
            raise SystemExit(f"{s}: klines or funding history is incomplete")
        pos = {day_ms(d): i for i, d in enumerate(self.days)}
        self.open = np.full(n, np.nan)
        for r in k["rows"]:
            if int(r[0]) in pos:
                self.open[pos[int(r[0])]] = r[1]
        self.funding = daily_funding(f["rows"], self.days)

    def signal(self, lookback: int, *, medians: bool = False, keep_thin: bool = False) -> np.ndarray:
        x = self.depth
        imb = bd.imbalance(x["bid_med"], x["ask_med"]) if medians else bd.imbalance(x["bid1"], x["ask1"])
        bad = ~(x["n_snap"] >= MIN_SNAP) | ~(x["hours"] >= MIN_HOURS)
        if not keep_thin:
            bad |= ~(x["n_thin"] <= MAX_THIN * x["n_snap"])
        return trailing_mean(np.where(bad, np.nan, imb), lookback, lookback)


class Cell:
    """Rows of one configuration: signal tercile, forward return, control return of the same signal days."""

    def __init__(self, s: Series, sig: np.ndarray, lookback: int, horizon: int, window: int = WINDOW, min_count: int = MIN_COUNT) -> None:
        self.g = bd.trailing_terciles(sig, window=window, min_count=min_count)
        self.y = bd.forward_return(s.open, horizon)
        self.r = bd.past_return(s.open, lookback)
        self.ok = np.isfinite(self.g) & np.isfinite(self.y) & np.isfinite(self.r)

    def xy(self, mask: np.ndarray | None = None, controls: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
        m = self.ok if mask is None else self.ok & mask
        c = (self.r if controls is None else controls)[m]
        return self.y[m], bd.tercile_design(self.g[m], c)

    def delta(self, mask: np.ndarray | None = None, controls: np.ndarray | None = None) -> dict[str, float]:
        y, X = self.xy(mask, controls)
        return bd.coef_ci(y, X, n_boot=N_BOOT, seed=SEED)


def pc(x: float) -> str:
    return f"{100 * x:+.2f} %"


def line(label: str, c: dict[str, float]) -> None:
    print(
        f"  {label:<46} n {c['n']:5.0f}  delta {pc(c['b'])}  CI [{pc(c['lo'])}; {pc(c['hi'])}]  MDE80 {100 * 2.8 * c['se']:.2f} %",
        flush=True,
    )


def placebo(s: Series, sig: np.ndarray, observed: float) -> tuple[float, np.ndarray]:
    rng = np.random.default_rng(SEED)
    n = sig.size
    out = np.array(
        [bd.ols_coef(*Cell(s, np.roll(sig, int(k)), LOOKBACK, HORIZON).xy()) for k in rng.integers(MIN_SHIFT, n - MIN_SHIFT + 1, N_PLACEBO)]
    )
    return (1 + int((out >= observed).sum())) / (N_PLACEBO + 1), out


def stage_report(cache: Path, synthetic: bool) -> None:
    if synthetic:
        print("SYNTHETIC PRICES AND FUNDING: a code check, not a result")
    btc = Series(cache, "BTCUSDT", synthetic)
    days = np.array(btc.days)
    month = np.array([d[:7] for d in btc.days])
    oos = days >= OOS_START
    cut = btc.days.index(OOS_START)
    is_ = np.arange(days.size) + 1 + HORIZON < cut  # exit open strictly before the OOS start
    sig = btc.signal(LOOKBACK)
    c = Cell(btc, sig, LOOKBACK, HORIZON)
    rows = np.flatnonzero(c.ok)
    print(
        f"BTCUSDT rows {rows.size}, signal days {days[rows[0]]}..{days[rows[-1]]}; days without an open {int((~np.isfinite(btc.open)).sum())}"
    )
    print(
        "rows bottom / middle / top:",
        [int((c.g[c.ok] == v).sum()) for v in (-1, 0, 1)],
        "; IS",
        int((c.ok & is_).sum()),
        "OOS",
        int((c.ok & oos).sum()),
    )

    print("\n1. Primary: top minus bottom third, next 3 d, controlled for the return of the same 2 d")
    full = c.delta()
    d_oos = c.delta(oos)
    line("full sample", full)
    line(f"IS (exit before {OOS_START})", c.delta(is_))
    line(f"OOS (signal from {OOS_START})", d_oos)
    p, pl = placebo(btc, sig, full["b"])
    print(
        f"  placebo: {N_PLACEBO} time shifts >= {MIN_SHIFT} d: mean {pc(pl.mean())}, SD {100 * pl.std():.2f} %, 95th {pc(np.quantile(pl, 0.95))}, one-sided p {p:.3f}"
    )
    mark, why = bd.verdict(full, d_oos["b"], p)
    print(f"  VERDICT by the registered rule: {mark} ({why})")

    print("\n2. The mechanical link")
    none = np.empty((days.size, 0))
    line("no control, full sample", c.delta(controls=none))
    line("no control, IS", c.delta(is_, none))
    line("no control, OOS", c.delta(oos, none))
    m = c.ok
    print(f"  correlation of the signal with the return of the same 2 d: {np.corrcoef(sig[m], c.r[m])[0, 1]:+.3f}")
    for v, name in ((-1, "bottom"), (0, "middle"), (1, "top")):
        k = m & (c.g == v)
        print(f"  {name:<6} n {int(k.sum()):4d}  mean return of the same 2 d {pc(c.r[k].mean())}  mean next 3 d {pc(c.y[k].mean())}")
    y, X = c.xy()
    r2 = bd.coef_ci(y, X, col=3, n_boot=N_BOOT, seed=SEED)
    print(f"  coefficient of the control (per unit of 2 d return): {r2['b']:+.3f} [{r2['lo']:+.3f}; {r2['hi']:+.3f}]")

    print("\n3. Robustness (declared in advance, none can give a confirmation)")
    for lb in (1, 2, 3):
        for h in (2, 3, 4):
            line(
                f"lookback {lb} d, horizon {h} d" + (" (= primary)" if (lb, h) == (LOOKBACK, HORIZON) else ""),
                Cell(btc, btc.signal(lb), lb, h).delta(),
            )
    edges = np.quantile(c.r[m], [0.2, 0.4, 0.6, 0.8])
    q = np.digitize(c.r, edges)
    line("control: 5 bins of the 2 d return", c.delta(controls=np.column_stack([q == j for j in range(1, 5)]).astype(float)))
    r7 = bd.past_return(btc.open, 7)
    line("control: 2 d and 7 d return", c.delta(np.isfinite(r7), np.column_stack([c.r, r7])))
    line("threshold window 90 d", Cell(btc, sig, LOOKBACK, HORIZON, 90, 60).delta())
    line("threshold window 365 d", Cell(btc, sig, LOOKBACK, HORIZON, 365, 240).delta())
    line("signal from daily medians of the sides", Cell(btc, btc.signal(LOOKBACK, medians=True), LOOKBACK, HORIZON).delta())
    line("thin-side days kept", Cell(btc, btc.signal(LOOKBACK, keep_thin=True), LOOKBACK, HORIZON).delta())
    for ph in range(3):
        line(f"non-overlapping, phase {ph}", c.delta(np.arange(days.size) % 3 == ph))
    for yr in ("2023", "2024", "2025", "2026"):
        line(f"year {yr}", c.delta(np.array([d[:4] == yr for d in btc.days])))
    infl = {mo: full["b"] - bd.ols_coef(*c.xy(month != mo)) for mo in sorted(set(month[m]))}
    top = sorted(infl, key=lambda mo: -infl[mo])[:5]
    line("without 5 months: " + " ".join(top), c.delta(~np.isin(month, top)))
    eth = Series(cache, "ETHUSDT", synthetic)
    e = Cell(eth, eth.signal(LOOKBACK), LOOKBACK, HORIZON)
    line("ETHUSDT, full sample", e.delta())
    line("ETHUSDT, IS", e.delta(is_))
    line("ETHUSDT, OOS", e.delta(oos))

    print("\n4. Trades on notional: long in the top third, short in the bottom third, 3 d (description, overlapping entries)")
    fund = bd.forward_sum(btc.funding, HORIZON)
    for name, v in (("long, top third", 1), ("short, bottom third", -1)):
        for per, pm in (("full", m), ("OOS", m & oos)):
            k = pm & (c.g == v)
            gross = v * c.y[k]
            net = gross - 2 * FEE_SIDE - v * fund[k]
            a, b = mean_ci_wider(gross, seed=SEED), mean_ci_wider(net, seed=SEED)
            print(
                f"  {name:<20} {per:<4} n {int(k.sum()):4d}  gross {pc(a['mean'])}  net {pc(b['mean'])} [{pc(b['lo'])}; {pc(b['hi'])}]"
                f"  net with {100 * SLIP_SIDE:.2f} % slippage a side {pc(b['mean'] - 2 * SLIP_SIDE)}"
            )
    print(f"  any day, long 3 d, gross: {pc(c.y[m].mean())}")
    print(f"\npeak rss {cmn.rss_mb():.0f} MB")


def stage_explore(cache: Path) -> None:
    """Primary configuration without signal days t whose holding days t+1..t+HORIZON reach the fall."""
    s = Series(cache, "BTCUSDT", False)
    c = Cell(s, s.signal(LOOKBACK), LOOKBACK, HORIZON)
    days = np.array(s.days)
    keep = np.arange(days.size) + HORIZON < s.days.index(FALL_FIRST_DAY)
    print(f"EXPLORATORY (not registered): holding window must end before {FALL_FIRST_DAY}")
    for d in days[c.ok & ~keep]:
        i = s.days.index(d)
        print(f"  dropped signal day {d}: third {c.g[i]:+.0f}, next 3 d {pc(c.y[i])}")
    line("primary without the fall, full sample", c.delta(keep))
    line("primary without the fall, OOS", c.delta(keep & (days >= OOS_START)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=("fetch", "quality", "report", "explore"))
    ap.add_argument("--cache-dir", type=Path, default=CACHE)
    ap.add_argument("--limit-months", type=int, default=None, help="fetch: at most this many depth months per symbol (a timing sample)")
    ap.add_argument("--synthetic", action="store_true", help="report: random-walk prices instead of real ones (code check)")
    a = ap.parse_args()
    if a.stage == "fetch":
        asyncio.run(fetch(a.cache_dir, a.limit_months))
    elif a.stage == "quality":
        stage_quality(a.cache_dir)
    elif a.stage == "explore":
        stage_explore(a.cache_dir)
    else:
        stage_report(a.cache_dir, a.synthetic)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
