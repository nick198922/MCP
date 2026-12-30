"""Aggregated spot order-book delta (bids minus asks within a band around the price, USD) as a trading signal.

Savage card item 15 (``docs/ideas/IDEA-20261219-savage-system.md``). Bars are indexed by their open time ``T_j``; a
decision taken at ``T_{j+1}`` (the open of bar ``j+1``) may use depth rows ``<= j`` and opens ``<= j+1``. Pure
functions, no I/O. Returns are simple fractions on notional (0.01 = 1 %); funding rates are fractions per settlement.
The tercile scheme and the regression CI live in :mod:`tradedesk.analytics.book_delta`.
"""

from __future__ import annotations

from statistics import NormalDist

import numpy as np


def depth_delta(bid: np.ndarray, ask: np.ndarray, *, thin: float = 0.1) -> np.ndarray:
    """``bid - ask`` (USD); NaN where a side is missing, not positive, or the smaller side is below ``thin`` times the
    larger one (an "empty side" row of the source, not a real book)."""
    b, a = np.asarray(bid, dtype=float), np.asarray(ask, dtype=float)
    ok = np.isfinite(b) & np.isfinite(a) & (b > 0) & (a > 0)
    small, big = np.minimum(b, a), np.maximum(b, a)
    ok &= small >= thin * np.where(ok, big, 0.0)
    return np.where(ok, b - a, np.nan)


def depth_imbalance(bid: np.ndarray, ask: np.ndarray, *, thin: float = 0.1) -> np.ndarray:
    """``(bid - ask) / (bid + ask)`` with the validity rule of :func:`depth_delta`."""
    b, a = np.asarray(bid, dtype=float), np.asarray(ask, dtype=float)
    d = depth_delta(b, a, thin=thin)
    return np.where(np.isfinite(d), d / np.where(np.isfinite(d), b + a, 1.0), np.nan)


def trailing_sum(x: np.ndarray, n: int) -> np.ndarray:
    """``x[t-n+1] + ... + x[t]``; NaN unless all ``n`` values are finite (and for ``t < n-1``)."""
    v = np.asarray(x, dtype=float)
    out = np.full(v.size, np.nan)
    for t in range(n - 1, v.size):
        w = v[t - n + 1 : t + 1]
        if np.isfinite(w).all():
            out[t] = float(w.sum())
    return out


def divergence_signal(open_: np.ndarray, delta: np.ndarray, k: int, *, mode: str = "cross") -> np.ndarray:
    """Direction decided at the open of bar ``j+1`` from the bars up to ``j``: -1 (short), +1 (long), 0 (none), NaN
    where an input is missing.

    ``r = open[j+1] / open[j+1-k] - 1`` is the price move of the last ``k`` closed bars. ``mode="cross"``: short if
    ``r > 0`` and ``delta[j] < 0 <= delta[j-k]`` (the delta crossed below zero during the move up); long if ``r < 0``
    and ``delta[j] > 0 >= delta[j-k]``. ``mode="falls"``: short if ``r > 0``, ``delta[j] < 0`` and
    ``delta[j] < delta[j-k]``; long mirrored."""
    if mode not in ("cross", "falls"):
        raise ValueError(f"unknown mode {mode!r}")
    o, d = np.asarray(open_, dtype=float), np.asarray(delta, dtype=float)
    n = min(o.size - 1, d.size)
    out = np.full(d.size, np.nan)
    for j in range(k, n):
        r = o[j + 1] / o[j + 1 - k] - 1.0
        now, then = d[j], d[j - k]
        if not (np.isfinite(r) and np.isfinite(now) and np.isfinite(then)):
            continue
        if mode == "cross":
            short = r > 0 and now < 0 <= then
            long = r < 0 and now > 0 >= then
        else:
            short = r > 0 and now < 0 and now < then
            long = r < 0 and now > 0 and now > then
        out[j] = -1.0 if short else (1.0 if long else 0.0)
    return out


def take_non_overlapping(signal: np.ndarray, n_bars: int, horizon: int, *, delay: int = 0) -> list[tuple[int, int, float]]:
    """``(j, entry, direction)`` of the events taken in time order: entry at bar ``j + 1 + delay``, exit at
    ``entry + horizon`` (both opens, exit ``< n_bars``); an event is taken only if its entry is not before the exit of
    the previous taken one, so the trades never overlap."""
    s = np.asarray(signal, dtype=float)
    out: list[tuple[int, int, float]] = []
    free = 0
    for j in range(s.size):
        if not np.isfinite(s[j]) or s[j] == 0:
            continue
        e = j + 1 + delay
        if e < free or e + horizon >= n_bars:
            continue
        out.append((j, e, float(s[j])))
        free = e + horizon
    return out


def bar_funding(bar_open_ms: np.ndarray, step_ms: int, rows: list[tuple[int, float]]) -> np.ndarray:
    """Sum of the funding rates settled in ``(T_i, T_i + step]`` for each bar ``i`` (a position held from the open of
    bar ``e`` to the open of bar ``e+h`` pays bars ``e .. e+h-1``). NaN for a bar after the last settlement row."""
    t = np.asarray(bar_open_ms, dtype=np.int64)
    out = np.zeros(t.size)
    if t.size == 0:
        return out
    last = max((int(ts) for ts, _ in rows), default=None)
    for ts, rate in rows:
        i = int(np.searchsorted(t, int(ts), side="left")) - 1  # largest i with T_i < ts
        if 0 <= i < t.size and int(ts) <= int(t[i]) + step_ms:
            out[i] += float(rate)
    if last is None:
        return np.full(t.size, np.nan)
    out[t + step_ms > last] = np.nan
    return out


def trade_returns(
    open_: np.ndarray, funding: np.ndarray, trades: list[tuple[int, int, float]], horizon: int, *, fee_side: float, slip_side: float = 0.0
) -> dict[str, np.ndarray]:
    """Per trade: ``gross = d * (open[e+h] / open[e] - 1)``; ``net = gross - 2 * (fee + slip) - d * sum(funding[e..e+h-1])``
    (a long pays positive funding). Arrays ``j``, ``entry``, ``d``, ``gross``, ``net``."""
    o, f = np.asarray(open_, dtype=float), np.asarray(funding, dtype=float)
    j = np.array([t[0] for t in trades], dtype=int)
    e = np.array([t[1] for t in trades], dtype=int)
    d = np.array([t[2] for t in trades], dtype=float)
    gross = d * (o[e + horizon] / o[e] - 1.0) if e.size else np.empty(0)
    fund = np.array([f[x : x + horizon].sum() for x in e]) if e.size else np.empty(0)
    net = gross - 2.0 * (fee_side + slip_side) - d * fund
    return {"j": j, "entry": e, "d": d, "gross": gross, "net": net}


def one_sided_p(b: float, se: float) -> float:
    """P(Z >= b / se) under the normal null of no effect (H1: positive)."""
    if not (se > 0 and np.isfinite(b)):
        return float("nan")
    return 1.0 - NormalDist().cdf(b / se)


def mde80(se: float, *, m: int = 3, alpha: float = 0.05) -> float:
    """Minimum detectable effect at 80 % power for a one-sided test at Holm's first-step level ``alpha / m``."""
    z = NormalDist().inv_cdf
    return (z(1.0 - alpha / m) + z(0.80)) * se


def verdict(
    est: float, lo: float, hi: float, se: float, oos: float, placebo_p: float, holm_p: float, *, size: float, m: int = 3
) -> tuple[str, str]:
    """Registered rule of item 15 (top to bottom): the power gate first (MDE80 > ``size`` -> descriptive), then the
    kill criteria, then the confirmation."""
    if not (mde80(se, m=m) <= size):
        return "◯", "power gate not passed (MDE80 above the practical size): descriptive only"
    if hi < size:
        return "✗", "upper CI bound below the practical size"
    if oos < 0:
        return "✗", "negative sign out of sample"
    if lo > 0 and est >= size and placebo_p <= 0.05 and holm_p <= 0.05:
        return "✓", "CI above zero, size reached, placebo and Holm passed"
    if lo > 0:
        return "≈", "CI above zero, but size, placebo or Holm not passed"
    return "◯", "CI contains both zero and the practical size"
