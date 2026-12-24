"""Savage Traderrr's factors as a score on NYSE-open POC trades (IDEA-20261208-savage-confluence).

Pure functions, no I/O; time is a parameter. Every factor of a trade uses only values KNOWN strictly before ``t``, the
open of the entry bar (``known < t``). A value's known time is the moment it could be read: the close of a 5m kline,
the observation time of a ``metrics`` row (``oi_flush.archive_obs_times``, with the file's ``oi_flush.stamp_lag`` for
files Binance reissued in 2026-12), the last millisecond of a depth bucket.

- F1 ``taker_shift``: taker-buy share of quote volume in the impulse (09:30 .. close of the sweep bar) minus the share
  in the block (08:30 .. 09:30). "Price rises on weaker market buys" = a negative value before a short.
- F2 ``window_z`` of ask dominance (ask - bid) / (ask + bid) at +-1 %: mean over [t - 60 min, t) against the same
  window on each of the previous 30 days.
- F3 ``level_z`` of ``count_long_short_ratio`` (accounts): the last row before ``t`` against all rows of [t - 30 d, t).

``align`` turns them into "in favour of the trade" (side +1 long, -1 short): a1 = side * F1, a2 = -side * F2,
a3 = -side * F3. ``score`` is the mean of the aligned factors, each divided by a fixed scale (its SD in-sample).
Rates and shares are decimals.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

BAR_MS = 5 * 60_000
DAY_MS = 86_400_000
BUCKET_MS = 5 * 60_000


def taker_shift(
    t: np.ndarray, quote: np.ndarray, taker_quote: np.ndarray, block_start: int, open_at: int, impulse_end: int, *, asof: int
) -> float:
    """Taker-buy share of quote volume over bars opening in [open_at, impulse_end) minus the share over bars opening in
    [block_start, open_at). ``impulse_end`` is the close of the last impulse bar and must be <= ``asof`` (the entry
    time). NaN when a window has no volume."""
    if impulse_end > asof:
        raise ValueError("impulse_end after the decision time")
    t = np.asarray(t, dtype=np.int64)
    q, tq = np.asarray(quote, dtype=float), np.asarray(taker_quote, dtype=float)

    def share(lo: int, hi: int) -> float:
        m = (t >= lo) & (t + BAR_MS <= hi)
        v = float(q[m].sum())
        return float(tq[m].sum()) / v if v > 0 else math.nan

    return share(open_at, impulse_end) - share(block_start, open_at)


def ask_dominance_buckets(
    ts_s: np.ndarray, pct: np.ndarray, notional: np.ndarray, day_start_ms: int, *, level: float = 1.0, thin: float = 0.1
) -> tuple[np.ndarray, np.ndarray]:
    """Per 5-minute bucket of one UTC day: (number of valid snapshots, their mean (ask - bid) / (ask + bid)) at
    +-``level`` %. A snapshot is valid with exactly one bid row (-level) and one ask row (+level) and the smaller side
    at least ``thin`` x the larger (one-sided books, e.g. BTC 2025-10-10..15, are dropped). 288 buckets."""
    ts = np.asarray(ts_s, dtype=np.int64)
    p, val = np.asarray(pct, dtype=float), np.asarray(notional, dtype=float)
    n_b = DAY_MS // BUCKET_MS
    cnt, tot = np.zeros(n_b, dtype=np.int64), np.zeros(n_b)
    bid: dict[int, list[float]] = {}
    ask: dict[int, list[float]] = {}
    for k, x, v in zip(ts.tolist(), p.tolist(), val.tolist(), strict=True):
        if abs(x + level) < 1e-9:
            bid.setdefault(k, []).append(v)
        elif abs(x - level) < 1e-9:
            ask.setdefault(k, []).append(v)
    for k in bid.keys() & ask.keys():
        b, a = bid[k], ask[k]
        if len(b) != 1 or len(a) != 1 or not (b[0] > 0 and a[0] > 0) or min(b[0], a[0]) < thin * max(b[0], a[0]):
            continue
        i = (k * 1000 - day_start_ms) // BUCKET_MS
        if 0 <= i < n_b:
            cnt[i] += 1
            tot[i] += (a[0] - b[0]) / (a[0] + b[0])
    mean = np.where(cnt > 0, tot / np.maximum(cnt, 1), np.nan)
    return cnt, mean


def _window(known: np.ndarray, vals: np.ndarray, w: np.ndarray, lo: int, hi: int, min_points: int) -> float:
    i0, i1 = int(np.searchsorted(known, lo, side="left")), int(np.searchsorted(known, hi, side="left"))
    v, ww = vals[i0:i1], w[i0:i1]
    ok = np.isfinite(v) & (ww > 0)
    if int(ok.sum()) < min_points:
        return math.nan
    return float(np.sum(v[ok] * ww[ok]) / np.sum(ww[ok]))


def window_z(
    known: np.ndarray,
    vals: np.ndarray,
    weights: np.ndarray,
    t: int,
    *,
    window_ms: int = 3_600_000,
    n_ref: int = 30,
    min_ref: int = 20,
    min_points: int = 10,
) -> float:
    """z of the weighted mean of ``vals`` with ``t - window_ms <= known < t`` against the same window ending at
    ``t - k days``, k = 1..``n_ref``. A window needs ``min_points`` finite points with weight > 0; z needs ``min_ref``
    reference windows and a positive SD (ddof 1). ``known`` sorted ascending."""
    k = np.asarray(known, dtype=np.int64)
    v, w = np.asarray(vals, dtype=float), np.asarray(weights, dtype=float)
    x = _window(k, v, w, t - window_ms, t, min_points)
    if not math.isfinite(x):
        return math.nan
    refs = [_window(k, v, w, t - d * DAY_MS - window_ms, t - d * DAY_MS, min_points) for d in range(1, n_ref + 1)]
    r = np.asarray([y for y in refs if math.isfinite(y)])
    if r.size < min_ref:
        return math.nan
    sd = float(r.std(ddof=1))
    return (x - float(r.mean())) / sd if sd > 0 else math.nan


def level_z(
    known: np.ndarray, vals: np.ndarray, t: int, *, lookback_ms: int = 30 * DAY_MS, max_age_ms: int = 15 * 60_000, min_n: int = 6000
) -> float:
    """z of the last value with ``t - max_age_ms <= known < t`` against every finite value with
    ``t - lookback_ms <= known < t`` (at least ``min_n`` of them; SD ddof 1). ``known`` sorted ascending."""
    k = np.asarray(known, dtype=np.int64)
    v = np.asarray(vals, dtype=float)
    i0, i1 = int(np.searchsorted(k, t - lookback_ms, side="left")), int(np.searchsorted(k, t, side="left"))
    ref = v[i0:i1]
    ok = np.isfinite(ref)
    if i1 == i0 or int(ok.sum()) < min_n:
        return math.nan
    j = i1 - 1
    while j >= i0 and not math.isfinite(v[j]):
        j -= 1
    if j < i0 or k[j] < t - max_age_ms:
        return math.nan
    r = ref[ok]
    sd = float(r.std(ddof=1))
    return (float(v[j]) - float(r.mean())) / sd if sd > 0 else math.nan


def align(side: int, f1: float, f2: float, f3: float) -> tuple[float, float, float]:
    """Factors turned "in favour of the trade": side +1 long (the block low was swept), -1 short."""
    if side not in (1, -1):
        raise ValueError("side must be +1 or -1")
    return side * f1, -side * f2, -side * f3


def score(aligned: np.ndarray, scale: Sequence[float]) -> np.ndarray:
    """Mean over columns of ``aligned / scale`` (rows = trades); NaN if any factor of a row is missing."""
    a = np.asarray(aligned, dtype=float)
    s = np.asarray(scale, dtype=float)
    if a.ndim != 2 or a.shape[1] != s.size or np.any(s <= 0):
        raise ValueError("aligned must be (n, k) and scale k positive numbers")
    return (a / s).mean(axis=1)


def expanding_top(t: Sequence[int], x: Sequence[float], *, q: float = 2 / 3, min_prior: int = 100) -> np.ndarray:
    """1.0 if ``x[i]`` is above the ``q`` quantile of the finite ``x`` of trades with an EARLIER time (strictly), 0.0
    if not, NaN with fewer than ``min_prior`` such trades or a missing ``x[i]``. Point in time: a cut-off never uses
    the trade itself, same-time trades or later ones."""
    tt, xx = np.asarray(t, dtype=np.int64), np.asarray(x, dtype=float)
    out = np.full(xx.size, np.nan)
    for i in range(xx.size):
        if not math.isfinite(xx[i]):
            continue
        prior = xx[(tt < tt[i]) & np.isfinite(xx)]
        if prior.size >= min_prior:
            out[i] = 1.0 if xx[i] > float(np.quantile(prior, q)) else 0.0
    return out


def ols(y: np.ndarray, X: np.ndarray) -> np.ndarray:
    """OLS coefficients of ``y`` on the design matrix ``X`` (include a constant column yourself)."""
    return np.linalg.lstsq(np.asarray(X, dtype=float), np.asarray(y, dtype=float), rcond=None)[0]


def cluster_bootstrap_coef(
    y: np.ndarray, X: np.ndarray, clusters: Sequence[Any], *, col: int = 1, n_boot: int = 10_000, seed: int = 20261208
) -> dict[str, float]:
    """OLS coefficient ``col`` with a percentile 95 % CI from resampling whole clusters (dates) with replacement, and
    the one-sided p for coefficient > 0: (1 + #draws <= 0) / (n_boot + 1)."""
    yy, XX = np.asarray(y, dtype=float), np.asarray(X, dtype=float)
    keys = {c: i for i, c in enumerate(dict.fromkeys(clusters))}
    g = np.fromiter((keys[c] for c in clusters), dtype=np.int64, count=yy.size)
    members = [np.flatnonzero(g == i) for i in range(len(keys))]
    b0 = float(ols(yy, XX)[col])
    rng = np.random.default_rng(seed)
    draws = np.empty(n_boot)
    for r in range(n_boot):
        idx = np.concatenate([members[i] for i in rng.integers(0, len(members), len(members))])
        draws[r] = ols(yy[idx], XX[idx])[col]
    lo, hi = np.quantile(draws, [0.025, 0.975])
    return {"b": b0, "lo": float(lo), "hi": float(hi), "p": float((1 + np.sum(draws <= 0)) / (n_boot + 1))}


def vif(x: np.ndarray, controls: np.ndarray) -> float:
    """Variance inflation of ``x`` from the controls: 1 / (1 - R^2) of ``x`` on [1, controls]."""
    xx = np.asarray(x, dtype=float)
    c = np.asarray(controls, dtype=float).reshape(xx.size, -1)
    X = np.column_stack([np.ones(xx.size), c])
    res = xx - X @ ols(xx, X)
    ss = float(np.sum((xx - xx.mean()) ** 2))
    r2 = 1.0 - float(np.sum(res**2)) / ss if ss > 0 else math.nan
    return 1.0 / (1.0 - r2) if r2 < 1 else math.inf


def mde_slope(n: int, sd_y: float, *, deff: float = 1.0, vif_x: float = 1.0, k: float = 2.8) -> float:
    """Minimum detectable OLS slope per 1 SD of x (alpha 5 % two-sided, power 80 %): k * sd_y * sqrt(deff * vif / n)."""
    return k * sd_y * math.sqrt(deff * vif_x / n) if n > 0 else math.nan
