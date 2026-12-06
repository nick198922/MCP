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
    Targets (bars > t): ``y1`` = ln((H - L)_{t+1} / atr14), ``y3`` = ln(max H - min L over t+1..t+3 / (3 atr14)).
    Missing inputs give NaN."""
    h = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    c = np.asarray(close, dtype=float)
    q = np.asarray(qv, dtype=float)
    pv = parkinson_var(h, lo)
    tr = true_range(h, lo, c)
    nan = float("nan")
    out = {k: nan for k in ("lrv1", "lrv7", "lrv30", "atr14", "lturn", "y1", "y3")}
    if t < 0 or t >= h.size:
        return out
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


def oi_day_summary(rows: Sequence[Sequence[float]], day_start_ms: int) -> dict[str, float] | None:
    """End-of-day OI of one daily ``metrics`` file (rows ``[create_time_ms, oi_coins, oi_value_usdt]``).

    Observation times follow ``archive_obs_times``. Returns ``n_rows`` (positive snapshots observed inside the day;
    288 = complete), ``oi_close`` (USDT value of the last snapshot
    observed <= the day end), ``oi_open`` (first snapshot observed >= the day start), ``oi_close_coins``, ``oi_min``
    (lowest value in the day) and ``close_lag_min`` (minutes between the last snapshot and the day end); None without a
    positive snapshot inside the day."""
    if not rows:
        return None
    a = np.asarray(rows, dtype=float)
    obs = archive_obs_times(a[:, 0].astype(np.int64))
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


def quintile_spread(score: np.ndarray, y: np.ndarray, *, min_n: int = 50) -> float:
    """Mean ``y`` of the top score quintile minus the bottom one (rank-based, ties by position); NaN below ``min_n``
    finite pairs. The quintile size is ``n // 5``."""
    s = np.asarray(score, dtype=float)
    v = np.asarray(y, dtype=float)
    ok = np.isfinite(s) & np.isfinite(v)
    if ok.sum() < min_n:
        return float("nan")
    s, v = s[ok], v[ok]
    order = np.argsort(s, kind="stable")
    k = len(s) // 5
    return float(v[order[-k:]].mean() - v[order[:k]].mean())


def fwl_spread(score: np.ndarray, y: np.ndarray, controls: np.ndarray, *, min_n: int = 50) -> float:
    """Incremental quintile spread (Frisch-Waugh-Lovell): residualize both ``score`` and ``y`` on ``controls`` within
    the cross-section, then ``quintile_spread`` of the residuals. Rows with any NaN are dropped first."""
    s = np.asarray(score, dtype=float)
    v = np.asarray(y, dtype=float)
    x = np.asarray(controls, dtype=float).reshape(len(s), -1)
    ok = np.isfinite(s) & np.isfinite(v) & np.all(np.isfinite(x), axis=1)
    if ok.sum() < min_n:
        return float("nan")
    return quintile_spread(residualize(s[ok], x[ok]), residualize(v[ok], x[ok]), min_n=min_n)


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
