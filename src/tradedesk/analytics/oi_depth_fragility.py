"""OI-to-depth fragility (IDEA-20261206-oi-depth-fragility): pure helpers, no I/O.

Fragility of a perp on UTC day t is ``F = ln(OI_USD at the end of t / book depth within +-1 % on t)``: forced market
flow scales with open interest, its price impact with 1 / depth (Kyle's lambda). The target is the size of the next
day's move, ``ln(range_{t+1} / ATR14_t)``; the controls are HAR-style realised-volatility terms and turnover. Every
feature at index ``t`` uses bars ``<= t`` only; targets use ``t+1 ..`` only. Rates and returns are decimals.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

from tradedesk.analytics.oi_flush import archive_obs_times

DAY_MS = 86_400_000
LN2x4 = 4.0 * math.log(2.0)


def parkinson_var(high: np.ndarray, low: np.ndarray) -> np.ndarray:
    """Parkinson daily variance ``ln(H/L)^2 / (4 ln 2)`` per bar; NaN where a price is missing or non-positive."""
    h = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    ok = (h > 0) & (lo > 0) & np.isfinite(h) & np.isfinite(lo)
    out = np.full(h.shape, np.nan)
    out[ok] = np.log(h[ok] / lo[ok]) ** 2 / LN2x4
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Wilder true range per bar: max(H, prev C) - min(L, prev C); the first bar (no previous close) is H - L."""
    h = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    c = np.asarray(close, dtype=float)
    pc = np.concatenate([[np.nan], c[:-1]])
    hi2 = np.where(np.isfinite(pc), np.fmax(h, pc), h)
    lo2 = np.where(np.isfinite(pc), np.fmin(lo, pc), lo)
    return hi2 - lo2


def _trailing(x: np.ndarray, t: int, window: int, min_count: int, fn: str) -> float:
    lo = max(0, t - window + 1)
    w = x[lo : t + 1]
    w = w[np.isfinite(w)]
    if w.size < min_count:
        return float("nan")
    return float(np.mean(w)) if fn == "mean" else float(np.median(w))


def day_features(high: np.ndarray, low: np.ndarray, close: np.ndarray, qv: np.ndarray, t: int) -> dict[str, float]:
    """Controls and targets of one symbol at day index ``t`` (arrays are one symbol's consecutive UTC days).

    Controls (bars <= t): ``lrv1``, ``lrv7``, ``lrv30`` = 0.5 ln(mean Parkinson variance over 1 / 7 / 30 days) (log
    daily vol, HAR terms; 7 needs >= 5 bars, 30 needs >= 20), ``atr14`` = mean true range over 14 days (>= 10 bars),
    ``lturn`` = ln(median quote volume over 7 days, USDT; >= 5 bars).
    Targets (bars > t): ``y1`` = ln((H - L)_{t+1} / atr14), ``y3`` = ln(max H - min L over t+1..t+3 / (3 atr14)),
    ``r1`` = ln(C_{t+1} / C_t) (next-day log return), ``rv3`` = sqrt(365 x mean Parkinson variance over t+1..t+3)
    (annualised decimal vol, all three bars required). Missing inputs give NaN."""
    h = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    c = np.asarray(close, dtype=float)
    q = np.asarray(qv, dtype=float)
    pv = parkinson_var(h, lo)
    tr = true_range(h, lo, c)
    nan = float("nan")
    out = {k: nan for k in ("lrv1", "lrv7", "lrv30", "atr14", "lturn", "y1", "y3", "r1", "rv3")}
    if t < 0 or t >= h.size:
        return out
    if t + 1 < h.size and c[t] > 0 and c[t + 1] > 0:
        out["r1"] = math.log(c[t + 1] / c[t])
    if t + 3 < h.size and np.all(np.isfinite(pv[t + 1 : t + 4])):
        out["rv3"] = math.sqrt(365.0 * float(np.mean(pv[t + 1 : t + 4])))
    for k, w, m in (("lrv1", 1, 1), ("lrv7", 7, 5), ("lrv30", 30, 20)):
        v = _trailing(pv, t, w, m, "mean")
        out[k] = 0.5 * math.log(v) if v > 0 else nan
    atr = _trailing(tr, t, 14, 10, "mean")
    out["atr14"] = atr
    med = _trailing(np.where(q > 0, q, np.nan), t, 7, 5, "median")
    out["lturn"] = math.log(med) if med > 0 else nan
    if not atr > 0:
        return out
    if t + 1 < h.size and h[t + 1] > lo[t + 1] > 0:
        out["y1"] = math.log((h[t + 1] - lo[t + 1]) / atr)
    if t + 3 < h.size:
        hh, ll = h[t + 1 : t + 4], lo[t + 1 : t + 4]
        if np.all(np.isfinite(hh)) and np.all(np.isfinite(ll)) and hh.max() > ll.min() > 0:
            out["y3"] = math.log((hh.max() - ll.min()) / (3.0 * atr))
    return out


def oi_day_summary(rows: Sequence[Sequence[float]], day_start_ms: int, *, lag_ms: int | None = None) -> dict[str, float] | None:
    """End-of-day OI of one daily ``metrics`` file (rows ``[create_time_ms, oi_coins, oi_value_usdt]``).

    Observation times follow ``archive_obs_times`` (``lag_ms``: the file's measured stamp lag, ``oi_flush.stamp_lag``;
    None keeps the first-version two-regime rule). Returns ``n_rows`` (positive snapshots observed inside the day;
    288 = complete), ``oi_close`` (USDT value of the last snapshot
    observed <= the day end), ``oi_open`` (first snapshot observed >= the day start), ``oi_close_coins``, ``oi_min``
    (lowest value in the day) and ``close_lag_min`` (minutes between the last snapshot and the day end); None without a
    positive snapshot inside the day."""
    if not rows:
        return None
    a = np.asarray(rows, dtype=float)
    obs = archive_obs_times(a[:, 0].astype(np.int64), lag_ms=lag_ms)
    end = day_start_ms + DAY_MS
    m = (obs >= day_start_ms) & (obs <= end) & (a[:, 2] > 0)
    if not m.any():
        return None
    v, coins, o = a[m, 2], a[m, 1], obs[m]
    return {
        "n_rows": float(m.sum()),
        "oi_open": float(v[0]),
        "oi_close": float(v[-1]),
        "oi_close_coins": float(coins[-1]),
        "oi_min": float(v.min()),
        "close_lag_min": float((end - o[-1]) / 60_000),
    }


def fragility(oi_usd: float, depth_usd: float) -> float:
    """``ln(OI / depth)``; NaN unless both are positive and finite."""
    if not (oi_usd > 0 and depth_usd > 0 and math.isfinite(oi_usd) and math.isfinite(depth_usd)):
        return float("nan")
    return math.log(oi_usd / depth_usd)


def residualize(y: np.ndarray, x: np.ndarray) -> np.ndarray:
    """OLS residuals of ``y`` on ``[1, x]`` (``x`` is n x k, k may be 0). Rows with any NaN give NaN."""
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float).reshape(len(y), -1)
    ok = np.isfinite(y) & np.all(np.isfinite(x), axis=1)
    out = np.full(len(y), np.nan)
    if ok.sum() <= x.shape[1] + 1:
        return out
    a = np.column_stack([np.ones(int(ok.sum())), x[ok]])
    beta, *_ = np.linalg.lstsq(a, y[ok], rcond=None)
    out[ok] = y[ok] - a @ beta
    return out


def quintile_spread(score: np.ndarray, y: np.ndarray, *, min_n: int = 50, groups: int = 5) -> float:
    """Mean ``y`` of the top score group minus the bottom one (rank-based, ties by position); NaN below ``min_n``
    finite pairs. The group size is ``n // groups`` (5 = quintiles, 3 = terciles, 10 = deciles)."""
    s = np.asarray(score, dtype=float)
    v = np.asarray(y, dtype=float)
    ok = np.isfinite(s) & np.isfinite(v)
    if ok.sum() < min_n:
        return float("nan")
    s, v = s[ok], v[ok]
    order = np.argsort(s, kind="stable")
    k = len(s) // groups
    return float(v[order[-k:]].mean() - v[order[:k]].mean())


def fwl_spread(score: np.ndarray, y: np.ndarray, controls: np.ndarray, *, min_n: int = 50, groups: int = 5) -> float:
    """Incremental quintile spread (Frisch-Waugh-Lovell): residualize both ``score`` and ``y`` on ``controls`` within
    the cross-section, then ``quintile_spread`` of the residuals. Rows with any NaN are dropped first."""
    s = np.asarray(score, dtype=float)
    v = np.asarray(y, dtype=float)
    x = np.asarray(controls, dtype=float).reshape(len(s), -1)
    ok = np.isfinite(s) & np.isfinite(v) & np.all(np.isfinite(x), axis=1)
    if ok.sum() < min_n:
        return float("nan")
    return quintile_spread(residualize(s[ok], x[ok]), residualize(v[ok], x[ok]), min_n=min_n, groups=groups)


def group_sides(score: np.ndarray, groups: int = 5) -> np.ndarray:
    """+1 for the top ``n // groups`` scores, -1 for the bottom ones, 0 otherwise (same ranking as ``quintile_spread``;
    NaN scores get 0)."""
    s = np.asarray(score, dtype=float)
    out = np.zeros(s.size)
    ok = np.flatnonzero(np.isfinite(s))
    order = ok[np.argsort(s[ok], kind="stable")]
    k = ok.size // groups
    if k > 0:
        out[order[-k:]] = 1.0
        out[order[:k]] = -1.0
    return out


def circular_block_indices(n: int, block: int, n_boot: int, rng: np.random.Generator) -> np.ndarray:
    """Index matrix (n_boot x n) of a circular block bootstrap of a series of length ``n``: blocks of ``block``
    consecutive positions (wrapping around the end) with uniform random starts, cut to length ``n``."""
    b = max(1, min(block, n))
    nb = -(-n // b)
    starts = rng.integers(0, n, size=(n_boot, nb))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]) % n
    return idx.reshape(n_boot, nb * b)[:, :n]


def mean_ci_wider(x: np.ndarray, *, nw_lag: int = 10, block: int = 10, n_boot: int = 10_000, seed: int = 0) -> dict[str, float]:
    """Mean of a time series with the wider of two 95 % CIs: circular block bootstrap (percentile) and Newey-West
    (mean +- 1.96 SE). ``se`` is the larger of the NW SE and the bootstrap SD (used for MDE = 2.8 x se). NaNs dropped."""
    v = np.asarray(x, dtype=float)
    v = v[np.isfinite(v)]
    nan = float("nan")
    if v.size < 3:
        return {"n": float(v.size), "mean": float(v.mean()) if v.size else nan, "se": nan, "lo": nan, "hi": nan}
    m = float(v.mean())
    se_nw = newey_west_se(v, nw_lag)
    bm = v[circular_block_indices(v.size, block, n_boot, np.random.default_rng(seed))].mean(axis=1)
    b_lo, b_hi = (float(q) for q in np.quantile(bm, [0.025, 0.975]))
    n_lo, n_hi = m - 1.96 * se_nw, m + 1.96 * se_nw
    lo, hi = (b_lo, b_hi) if (b_hi - b_lo) >= (n_hi - n_lo) else (n_lo, n_hi)
    return {
        "n": float(v.size),
        "mean": m,
        "se": max(se_nw, float(np.std(bm, ddof=1))),
        "se_nw": se_nw,
        "se_boot": float(np.std(bm, ddof=1)),
        "lo": lo,
        "hi": hi,
    }


def expanding_top_flag(x: np.ndarray, *, q: float = 0.8, min_hist: int = 180) -> np.ndarray:
    """1.0 where ``x[t]`` is at or above the ``q`` quantile of the finite values strictly before ``t`` (an expanding
    window of the series' own history), 0.0 below it, NaN where ``x[t]`` is NaN or fewer than ``min_hist`` earlier
    finite values exist. Uses data ``<= t`` only."""
    v = np.asarray(x, dtype=float)
    out = np.full(v.size, np.nan)
    for t in range(v.size):
        if not np.isfinite(v[t]):
            continue
        h = v[:t][np.isfinite(v[:t])]
        if h.size >= min_hist:
            out[t] = 1.0 if v[t] >= np.quantile(h, q) else 0.0
    return out


def newey_west_se(x: np.ndarray, lags: int) -> float:
    """Newey-West (Bartlett) standard error of the mean of a time series (NaNs dropped, order kept)."""
    v = np.asarray(x, dtype=float)
    v = v[np.isfinite(v)]
    n = v.size
    if n < 2:
        return float("nan")
    e = v - v.mean()
    s = float(e @ e) / n
    for k in range(1, min(lags, n - 1) + 1):
        s += 2.0 * (1.0 - k / (lags + 1.0)) * float(e[k:] @ e[:-k]) / n
    return math.sqrt(max(s, 0.0) / n)
