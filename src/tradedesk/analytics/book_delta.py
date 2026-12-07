"""Order-book delta of BTC as a multi-day direction signal (IDEA-20261207-book-delta-multiday).

Pure functions, no I/O. Daily series are aligned arrays indexed by UTC day (index t = day t; values of day t are known at
its close, 24:00 UTC); missing days are NaN. Rates and returns are decimals (0.01 = 1 %).
"""

from __future__ import annotations

import numpy as np


def snapshot_quality(ts: np.ndarray, pct: np.ndarray, notional: np.ndarray, *, level: float = 1.0, thin: float = 0.1) -> dict[str, float]:
    """Within-day health of the book at +-``level`` % for one symbol-day of ``bookDepth`` snapshots.

    Only snapshots with exactly one bid and one ask row at the level count. Returns ``hours`` (distinct UTC hours with
    such a snapshot), ``n_thin`` (snapshots where the smaller side is below ``thin`` x the larger one), ``bid_med`` and
    ``ask_med`` (medians over snapshots, USD) and ``imb_snap`` (mean over snapshots of (bid - ask) / (bid + ask))."""
    ts = np.asarray(ts)
    pct = np.asarray(pct, dtype=float)
    val = np.asarray(notional, dtype=float)
    nan = float("nan")
    out = {"hours": 0.0, "n_thin": 0.0, "bid_med": nan, "ask_med": nan, "imb_snap": nan}
    if ts.size == 0:
        return out
    uniq, idx = np.unique(ts, return_inverse=True)
    sides = []
    ok = np.ones(uniq.size, dtype=bool)
    for sgn in (-1, 1):
        m = np.isclose(pct, sgn * level)
        ok &= np.bincount(idx[m], minlength=uniq.size) == 1
        sides.append(np.bincount(idx[m], weights=val[m], minlength=uniq.size))
    b, a = sides[0][ok], sides[1][ok]
    good = (b + a) > 0
    b, a, t = b[good], a[good], uniq[ok][good]
    if t.size == 0:
        return out
    out["hours"] = float(np.unique(t // 3600).size)
    out["n_thin"] = float((np.minimum(b, a) < thin * np.maximum(b, a)).sum())
    out["bid_med"] = float(np.median(b))
    out["ask_med"] = float(np.median(a))
    out["imb_snap"] = float(((b - a) / (b + a)).mean())
    return out


def imbalance(bid: np.ndarray, ask: np.ndarray) -> np.ndarray:
    """(bid - ask) / (bid + ask), in [-1, 1]; NaN where a side is missing or both are zero."""
    b, a = np.asarray(bid, dtype=float), np.asarray(ask, dtype=float)
    tot = b + a
    return np.where(tot > 0, (b - a) / np.where(tot > 0, tot, 1.0), np.nan)


def forward_return(open_: np.ndarray, horizon: int) -> np.ndarray:
    """Simple return of a position entered at the open of day t+1 and closed ``horizon`` days later at the open:
    ``open[t+1+horizon] / open[t+1] - 1``; NaN where either open is missing. Index t is the signal day."""
    o = np.asarray(open_, dtype=float)
    out = np.full(o.size, np.nan)
    n = o.size - 1 - horizon
    if n > 0:
        out[:n] = o[1 + horizon :] / o[1 : 1 + n] - 1.0
    return out


def past_return(open_: np.ndarray, lookback: int) -> np.ndarray:
    """Simple return of the ``lookback`` days ending at the close of day t (= the open of day t+1, the entry price):
    ``open[t+1] / open[t+1-lookback] - 1``. Covers exactly the days of a ``lookback``-day signal."""
    o = np.asarray(open_, dtype=float)
    out = np.full(o.size, np.nan)
    lo = lookback - 1
    if o.size - 1 > lo:
        out[lo:-1] = o[lo + 1 :] / o[: o.size - 1 - lo] - 1.0
    return out


def forward_sum(x: np.ndarray, horizon: int) -> np.ndarray:
    """Sum of the daily values of days t+1 .. t+horizon (e.g. funding paid by a position entered at the open of t+1)."""
    v = np.asarray(x, dtype=float)
    out = np.full(v.size, np.nan)
    for t in range(v.size - horizon):
        out[t] = v[t + 1 : t + 1 + horizon].sum()
    return out


def trailing_terciles(x: np.ndarray, *, window: int = 180, min_count: int = 120) -> np.ndarray:
    """+1 / 0 / -1 for the top / middle / bottom third of ``x[t]`` against the finite values of the previous ``window``
    days (strictly before t); NaN where ``x[t]`` is missing or fewer than ``min_count`` such values exist."""
    v = np.asarray(x, dtype=float)
    out = np.full(v.size, np.nan)
    for t in range(v.size):
        h = v[max(0, t - window) : t]
        h = h[np.isfinite(h)]
        if not np.isfinite(v[t]) or h.size < min_count:
            continue
        lo, hi = np.quantile(h, [1 / 3, 2 / 3])
        out[t] = 1.0 if v[t] > hi else (-1.0 if v[t] < lo else 0.0)
    return out


def tercile_design(group: np.ndarray, controls: np.ndarray) -> np.ndarray:
    """Design matrix [1, top, middle, controls...] (bottom third is the baseline): column 1 is top minus bottom."""
    g = np.asarray(group, dtype=float)
    c = np.asarray(controls, dtype=float).reshape(g.size, -1)
    return np.column_stack([np.ones(g.size), g == 1.0, g == 0.0, c]).astype(float)


def coef_ci(
    y: np.ndarray, X: np.ndarray, col: int = 1, *, nw_lag: int = 10, block: int = 10, n_boot: int = 10_000, seed: int = 0
) -> dict[str, float]:
    """OLS coefficient ``col`` of ``y`` on ``X`` with the wider of two 95 % CIs: Newey-West (Bartlett) +-1.96 SE and a
    circular block bootstrap of whole rows (percentile). Rows are in time order without NaNs. ``se`` is the larger SE."""
    n, k = X.shape
    inv = np.linalg.pinv(X.T @ X)
    beta = inv @ (X.T @ y)
    u = X * (y - X @ beta)[:, None]
    s = u.T @ u
    for j in range(1, min(nw_lag, n - 1) + 1):
        g = u[j:].T @ u[:-j]
        s += (1.0 - j / (nw_lag + 1.0)) * (g + g.T)
    b = float(beta[col])
    se_nw = float(np.sqrt(max((inv @ s @ inv)[col, col], 0.0)))
    rng = np.random.default_rng(seed)
    bl = max(1, min(block, n))
    off = np.arange(bl)
    bs = np.empty(n_boot)
    for i in range(n_boot):
        idx = ((rng.integers(0, n, size=-(-n // bl))[:, None] + off) % n).ravel()[:n]
        Xi = X[idx]
        bs[i] = (np.linalg.pinv(Xi.T @ Xi) @ (Xi.T @ y[idx]))[col]
    b_lo, b_hi = (float(q) for q in np.quantile(bs, [0.025, 0.975]))
    n_lo, n_hi = b - 1.96 * se_nw, b + 1.96 * se_nw
    lo, hi = (b_lo, b_hi) if (b_hi - b_lo) >= (n_hi - n_lo) else (n_lo, n_hi)
    return {"n": float(n), "k": float(k), "b": b, "se": max(se_nw, float(bs.std(ddof=1))), "se_nw": se_nw, "lo": lo, "hi": hi}


def ols_coef(y: np.ndarray, X: np.ndarray, col: int = 1) -> float:
    """OLS coefficient ``col`` of ``y`` on ``X``."""
    return float((np.linalg.pinv(X.T @ X) @ (X.T @ y))[col])


def verdict(full: dict[str, float], oos_b: float, placebo_p: float, *, size: float = 0.01) -> tuple[str, str]:
    """Registered rule on the controlled top-minus-bottom difference: (marker, reason). Order: the kill criteria of the
    card first (upper CI bound below ``size``; negative sign out of sample), then the confirmation, else inconclusive."""
    if full["hi"] < size:
        return "✗", "upper CI bound below the practical size"
    if oos_b < 0:
        return "✗", "negative sign out of sample"
    if full["lo"] > 0 and full["b"] >= size and placebo_p <= 0.05:
        return "✓", "CI above zero, size reached, OOS sign positive, placebo passed"
    if full["lo"] > 0:
        return "≈", "CI above zero, but the estimate is below the practical size or the placebo p is above 0.05"
    return "◯", "CI contains both zero and the practical size"
