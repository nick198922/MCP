"""Open-interest confirmation of liquidation flushes (IDEA-20261024-oi-confirmed-liquidation-flush).

Pure functions, no I/O. Rates and changes are decimals (-0.02 = -2 %). Times are epoch milliseconds UTC.

Archive semantics (``data.binance.vision`` daily ``metrics``) changed between 2024-03-03 14:30 and 2024-03-04 00:45 UTC
(measured on 6 383 flush events with a full lag grid, docs/verification/2026-10-24-oi-confirmed-liquidation-flush.md:
value / OI of a row matched the 1m close at the stamp in 91 % of events before the switch and the close five minutes
after the stamp in 63 % afterwards, e.g. the 2025-10-10 cascade). The switch time 2024-03-04 00:00 UTC (the daily file
boundary) is an ASSUMPTION inside that window, not checked on raw rows; verify it before relying on rows of
2024-03-03. The pre-switch rule is pinned by a synthetic test only (no real pre-2024-03 archive sample in fixtures).
Before the switch the row stamped ``create_time`` is a snapshot taken AT ``create_time``; from the switch on it is
taken at ``create_time + 5 min``. Every function here works on OBSERVATION times (``archive_obs_times``) so a caller
cannot use a snapshot before it existed.

Binance then REISSUED the daily files file by file in 2026-12 (a cache downloaded 2026-12-06 holds both versions;
one downloaded 2026-12-22 has only reissued files through 2026-09): in a reissued file rows from the switch on are
stamped 5 min later, so every row is a snapshot AT ``create_time``. Stamps and download dates cannot tell the two
versions apart; ``stamp_lag`` measures the lag of one file from its own rows against 1m closes and
``archive_obs_times(..., lag_ms=...)`` applies it."""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping, Sequence
from typing import Any

import numpy as np

MIN_MS = 60_000
OBS_LAG_MS = 5 * MIN_MS


SEMANTICS_SWITCH_MS = 1_709_510_400_000  # 2024-03-04 00:00 UTC: assumed; events bracket it in (03-03 14:30, 03-04 00:45]


def observation_times(create_ms: Sequence[float] | np.ndarray, lag_ms: int = OBS_LAG_MS) -> np.ndarray:
    """Observation time of each archive row with one fixed lag: ``create_time + lag``."""
    return np.asarray(create_ms, dtype=np.int64) + int(lag_ms)


def archive_obs_times(
    create_ms: Sequence[float] | np.ndarray, *, switch_ms: int = SEMANTICS_SWITCH_MS, lag_ms: int | None = None
) -> np.ndarray:
    """Observation time of archive ``metrics`` rows: ``create_time`` before ``switch_ms``, ``create_time + 5 min`` after.

    That two-regime rule is the FIRST archive version. ``lag_ms``: the stamp lag measured for the file the rows come
    from (``stamp_lag``; 0 for a reissued file); every row is then observed at ``create_time + lag_ms`` and
    ``switch_ms`` is ignored. Rows of files with different lags need separate calls. The result stays sorted (rows
    before the switch end at 23:55 of the last old day, observed then; the first new row 00:00 is observed at 00:05).

    WARNING: ``lag_ms=None`` means "first archive version", not "lag unknown". An undecided ``stamp_lag`` result
    (``lag_ms`` None) passed here silently applies the first-version rule, which on a reissued file observes every row
    from the switch on 5 min late. Use ``file_obs_times`` with the ``stamp_lag`` result instead: it returns None then."""
    if lag_ms is not None:
        return observation_times(create_ms, lag_ms)
    c = np.asarray(create_ms, dtype=np.int64)
    return c + np.where(c >= switch_ms, OBS_LAG_MS, 0).astype(np.int64)


def file_obs_times(create_ms: Sequence[float] | np.ndarray, lag: Mapping[str, Any]) -> np.ndarray | None:
    """Observation times of the rows of ONE archive ``metrics`` file from that file's own ``stamp_lag`` result:
    ``create_time + lag["lag_ms"]``; None when the lag is undecided (skip the file or check it by hand). Unlike
    ``archive_obs_times(lag_ms=None)`` it never falls back to the first-version rule."""
    lag_ms = lag.get("lag_ms")
    return None if lag_ms is None else observation_times(create_ms, int(lag_ms))


def stamp_lag(
    create_ms: Sequence[float] | np.ndarray,
    oi: Sequence[float] | np.ndarray,
    oi_value: Sequence[float] | np.ndarray,
    k1m_open_ms: Sequence[float] | np.ndarray,
    k1m_close: Sequence[float] | np.ndarray,
    *,
    lags_ms: Sequence[int] = (0, OBS_LAG_MS),
    min_votes: int = 50,
    min_share: float = 0.6,
) -> dict[str, Any]:
    """Stamp lag of ONE daily archive ``metrics`` file, measured from its rows: when the snapshot was taken after
    ``create_time``.

    Each row's implied price ``oi_value / oi`` (about the mark price at the snapshot) is compared with the 1m close at
    ``create_time + lag`` (close of the 1m kline opening at ``create_time + lag - 1 min``) for every lag in
    ``lags_ms``; the row votes for the lag with the smallest relative error (ties and rows without a positive OI, value
    or close do not vote). ``k1m_open_ms`` / ``k1m_close``: 1m klines of the same symbol covering the file's day.

    Returns ``{"lag_ms", "votes" {lag: rows}, "n_votes", "share"}``: ``lag_ms`` is the winner when at least
    ``min_votes`` rows voted and its share is at least ``min_share``, else None (undecided: do not guess, skip the
    file or check it by hand; never pass that None on as ``archive_obs_times(lag_ms=None)``, which means "first
    version", use ``file_obs_times``). Measured 2026-12-24 on 10 750 cached files (5 375 days downloaded both 2026-10-24
    and 2026-12-22, 2021-12 .. 2026-09): first-version files after 2024-03-04 gave a lag-0 share 0.02-0.15 (1st-99th
    percentile), reissued files 0.85-0.99, files before 2024-03-04 0.83-0.98; at least 85 votes per file, none
    undecided or misclassified at the defaults. A day without price moves gives few decisive votes."""
    if not lags_ms:
        raise ValueError("lags_ms must not be empty")
    c = np.asarray(create_ms, dtype=np.int64)
    o, v = np.asarray(oi, dtype=float), np.asarray(oi_value, dtype=float)
    ko, kc = np.asarray(k1m_open_ms, dtype=np.int64), np.asarray(k1m_close, dtype=float)
    order = np.argsort(ko, kind="stable")
    ko, kc = ko[order], kc[order]
    good = np.isfinite(o) & np.isfinite(v) & (o > 0) & (v > 0)
    implied = np.where(good, v / np.where(good, o, 1.0), np.nan)
    errs = np.full((len(lags_ms), c.size), np.nan)
    if ko.size:
        for j, lag in enumerate(lags_ms):
            t = c + int(lag) - MIN_MS
            i = np.minimum(np.searchsorted(ko, t), ko.size - 1)
            px = np.where((ko[i] == t) & (kc[i] > 0), kc[i], np.nan)
            errs[j] = np.abs(implied / px - 1.0)
    ok = np.all(np.isfinite(errs), axis=0)
    e = errs[:, ok]
    best = np.argmin(e, axis=0) if e.size else np.empty(0, dtype=np.int64)
    decisive = (e == e.min(axis=0)).sum(axis=0) == 1 if e.size else np.empty(0, dtype=bool)
    counts = np.bincount(best[decisive], minlength=len(lags_ms))
    votes = {int(lag): int(counts[j]) for j, lag in enumerate(lags_ms)}
    n = int(counts.sum())
    if n == 0:
        return {"lag_ms": None, "votes": votes, "n_votes": 0, "share": None}
    top = int(np.argmax(counts))
    share = float(counts[top]) / n
    lag = int(lags_ms[top]) if n >= min_votes and share >= min_share else None
    return {"lag_ms": lag, "votes": votes, "n_votes": n, "share": share}


def oi_at(obs_ts: np.ndarray, oi: np.ndarray, t: int, *, asof: int) -> float | None:
    """OI snapshot observed exactly at ``t``; None if missing, non-positive, or ``t`` is after the decision time ``asof``."""
    if t > asof:
        return None
    i = int(np.searchsorted(obs_ts, t, side="left"))
    if i >= obs_ts.size or int(obs_ts[i]) != t:
        return None
    v = float(oi[i])
    return v if v > 0 else None


def oi_change(obs_ts: np.ndarray, oi: np.ndarray, t_end: int, *, lookback_ms: int, asof: int) -> float | None:
    """``OI(t_end) / OI(t_end - lookback) - 1`` from snapshots observed exactly at those times and not after ``asof``.

    For a flush bar ``[t0, t0 + 5m)`` the card's ΔOI is ``t_end = t0 + 5m`` and ``lookback = 10m`` (OI at the end of the
    bar against OI five minutes before the bar opened). Returns None when either snapshot is missing."""
    a = oi_at(obs_ts, oi, t_end - lookback_ms, asof=asof)
    b = oi_at(obs_ts, oi, t_end, asof=asof)
    if a is None or b is None:
        return None
    return b / a - 1.0


def basket(d_oi: float | None, *, a_max: float = -0.02, b_min: float = -0.005) -> str | None:
    """'A' (forced: ΔOI <= a_max), 'B' (informational: ΔOI > b_min), None for the gap between them or missing ΔOI."""
    if d_oi is None or not math.isfinite(d_oi):
        return None
    if d_oi <= a_max:
        return "A"
    if d_oi > b_min:
        return "B"
    return None


def units_consistent(oi: float, oi_value: float, ref_price: float, *, tol: float = 0.10) -> bool:
    """True if ``oi_value / oi`` (implied price, USDT per OI unit) is within ``tol`` of the kline price.

    A mismatch flags a contract multiplier change, a relaunched contract or a broken row; ΔOI in coins is then unusable."""
    if not (oi > 0 and oi_value > 0 and ref_price > 0):
        return False
    return abs(oi_value / oi / ref_price - 1.0) <= tol


def _cluster_sums(values: Sequence[float], clusters: Sequence[Hashable], weights: float) -> dict[Hashable, float]:
    out: dict[Hashable, float] = {}
    for v, c in zip(values, clusters, strict=True):
        out[c] = out.get(c, 0.0) + v * weights
    return out


def cluster_se_mean(values: Sequence[float], clusters: Sequence[Hashable]) -> float | None:
    """Cluster-robust standard error of a sample mean (CR1: CR0 times G/(G-1)); None with fewer than 2 clusters."""
    n = len(values)
    if n == 0:
        return None
    m = math.fsum(values) / n
    sums = _cluster_sums([v - m for v in values], clusters, 1.0 / n)
    g = len(sums)
    if g < 2:
        return None
    return math.sqrt(math.fsum(s * s for s in sums.values()) * g / (g - 1))


def cluster_se_diff(
    values_a: Sequence[float], clusters_a: Sequence[Hashable], values_b: Sequence[float], clusters_b: Sequence[Hashable]
) -> float | None:
    """Cluster-robust SE of ``mean(A) - mean(B)`` when A and B share clusters (e.g. both have events on one day).

    Influence of an A observation is ``(x - mean_A) / n_A``, of a B observation ``-(x - mean_B) / n_B``; they are summed
    within each cluster, so the covariance between the two means on shared days is included. CR1 small-sample factor."""
    na, nb = len(values_a), len(values_b)
    if na == 0 or nb == 0:
        return None
    ma, mb = math.fsum(values_a) / na, math.fsum(values_b) / nb
    sums = _cluster_sums([v - ma for v in values_a], clusters_a, 1.0 / na)
    for c, s in _cluster_sums([v - mb for v in values_b], clusters_b, -1.0 / nb).items():
        sums[c] = sums.get(c, 0.0) + s
    g = len(sums)
    if g < 2:
        return None
    return math.sqrt(math.fsum(s * s for s in sums.values()) * g / (g - 1))


def cluster_bootstrap_diff(
    values_a: Sequence[float],
    clusters_a: Sequence[Hashable],
    values_b: Sequence[float],
    clusters_b: Sequence[Hashable],
    *,
    n_boot: int = 10_000,
    seed: int = 7,
) -> np.ndarray:
    """Bootstrap distribution of ``mean(A) - mean(B)``, resampling whole clusters (days) jointly for both groups.

    A resample in which one group has no observation is dropped (the array can be shorter than ``n_boot``)."""
    keys = sorted(set(clusters_a) | set(clusters_b), key=str)
    if not keys or not values_a or not values_b:
        return np.array([])
    pos = {k: i for i, k in enumerate(keys)}
    g = len(keys)
    sa, ca, sb, cb = np.zeros(g), np.zeros(g), np.zeros(g), np.zeros(g)
    for v, c in zip(values_a, clusters_a, strict=True):
        sa[pos[c]] += v
        ca[pos[c]] += 1
    for v, c in zip(values_b, clusters_b, strict=True):
        sb[pos[c]] += v
        cb[pos[c]] += 1
    rng = np.random.default_rng(seed)
    out = []
    chunk = max(1, 2_000_000 // g)
    for lo in range(0, n_boot, chunk):
        idx = rng.integers(0, g, size=(min(n_boot, lo + chunk) - lo, g))
        na, nb = ca[idx].sum(axis=1), cb[idx].sum(axis=1)
        ok = (na > 0) & (nb > 0)
        out.append(sa[idx].sum(axis=1)[ok] / na[ok] - sb[idx].sum(axis=1)[ok] / nb[ok])
    return np.concatenate(out)


def mde(se: float | None, *, z_alpha: float = 1.959964, z_power: float = 0.841621) -> float | None:
    """Minimum detectable effect at two-sided 5 % and 80 % power: ``(z_alpha + z_power) * se`` (≈ 2.8 se)."""
    return None if se is None else (z_alpha + z_power) * se


def effective_cluster_sd(se: float | None, n_clusters: int) -> float | None:
    """``se * sqrt(G)``: the per-cluster SD implied by a cluster-robust SE (comparable to the card's 6.7 % estimate)."""
    return None if se is None or n_clusters <= 0 else se * math.sqrt(n_clusters)
