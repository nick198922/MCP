"""Chased entry vs a filled limit at the signal close (IDEA-20261030-demo-setups-depth, item «вхід, добраний ринком,
проти заповненої лімітки», audit 01.12).

The demo enters a close-entry setup with a post-only limit near the signal bar's close and, when nothing fills within
10 minutes and the price is still within 0.25R of the plan, buys the rest at the market (``execution/orders.py``,
read only). On history the passport fills every entry at the close. This module splits historical trades by what the
first minutes after the close did:

- ``touched``: within the window the price traded at (``strict=False``) or through (``strict=True``) the close from the
  limit side (long: a 1m low below the close; short: a 1m high above it), optionally by ``depth`` price units more;
- ``demo_entry``: a minute-by-minute emulation of the demo's rule with a limit resting at the close: 'maker' if a minute
  trades through it, 'missed' once a minute closes more than ``max_chase_r`` R toward the target, else 'chased' at the
  close of the window's last minute;
- ``remaining_r``: the registered metric (revision 2026-12-02, after the critic's review, before any R): the part of
  the trade's R earned after the window, R - mark-to-market at the window's end. The raw R from the close is not
  comparable across a split defined by the same path's first minutes (under a martingale its difference equals the
  groups' different window marks, about -0.1...-0.2R here), R_rem is (zero difference under H0).

Pure functions, no I/O; time enters only through the bars passed in. Prices in quote units, R in units of the planned
risk ``|close - stop|``; fees are decimals of notional (0.00055 = 0.055 %).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

import numpy as np

MINUTE_MS = 60_000
WINDOW_MIN = 10  # execution/orders.py ENTRY_WAIT_MS
MAX_CHASE_R = 0.25  # execution/orders.py MAX_CHASE_R


@dataclass(frozen=True)
class Minutes:
    """1m bars, open times (ms) ascending."""

    t: np.ndarray
    o: np.ndarray
    h: np.ndarray
    low: np.ndarray
    c: np.ndarray

    @classmethod
    def from_rows(cls, rows: list[list[float]]) -> Minutes:
        a = np.asarray(rows, dtype=float).reshape(-1, 5)
        return cls(a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4])

    def __len__(self) -> int:
        return int(self.t.size)


def window(m: Minutes, t0: int, minutes: int) -> Minutes:
    """Bars opening in [t0, t0 + minutes)."""
    k = (m.t >= t0) & (m.t < t0 + minutes * MINUTE_MS)
    return Minutes(m.t[k], m.o[k], m.h[k], m.low[k], m.c[k])


def complete(w: Minutes, t0: int, minutes: int) -> bool:
    """Every minute of [t0, t0 + minutes) present (a gap makes the split unknowable)."""
    return len(w) == minutes and bool(np.all(w.t == t0 + MINUTE_MS * np.arange(minutes)))


def _sign(side: str) -> float:
    if side not in ("long", "short"):
        raise ValueError(f"side {side!r}")
    return 1.0 if side == "long" else -1.0


def _through(side: str, ref: float, lo: float, hi: float, depth: float, strict: bool) -> bool:
    if side == "long":
        return lo < ref - depth if strict else lo <= ref - depth
    return hi > ref + depth if strict else hi >= ref + depth


def touched(side: str, ref: float, w: Minutes, *, depth: float = 0.0, strict: bool = True) -> bool:
    """Did a limit at ``ref`` on the entry side get traded at / through within the bars ``w``?"""
    _sign(side)
    if len(w) == 0:
        return False
    return _through(side, ref, float(np.min(w.low)), float(np.max(w.h)), depth, strict)


def demo_entry(
    side: str, ref: float, stop: float, w: Minutes, *, max_chase_r: float = MAX_CHASE_R, strict: bool = True
) -> tuple[str, float | None, int]:
    """(kind, entry price, minute index) of the demo's entry with the limit resting at ``ref``: per minute, a fill
    first (the bar traded through ``ref``), else a cancel when its close ran more than ``max_chase_r`` R toward the
    target; after the last minute the rest goes in at that minute's close ('chased'). Ignores the queue, the spread
    and the re-quote to the best bid (all make the demo's maker share differ from this proxy)."""
    s = _sign(side)
    r_unit = abs(ref - stop)
    if r_unit <= 0 or not math.isfinite(r_unit):
        raise ValueError("planned risk must be positive")
    if len(w) == 0:
        raise ValueError("empty window")
    for k in range(len(w)):
        if _through(side, ref, float(w.low[k]), float(w.h[k]), 0.0, strict):
            return "maker", ref, k
        if s * (float(w.c[k]) - ref) / r_unit > max_chase_r:
            return "missed", None, k
    return "chased", float(w.c[-1]), len(w) - 1


def mark_r(side: str, ref: float, stop: float, target: float | None, w: Minutes) -> tuple[float, bool]:
    """(R of a trade entered at ``ref`` marked at the end of the bars ``w``, closed inside ``w``), R in units of
    |ref - stop|, gross of costs. Minute by minute: a bar reaching the stop closes the trade at -1R, else a bar reaching
    ``target`` (None / NaN: no target) at its R; both in one bar count as the stop (pessimistic, as the passport). An
    open trade is marked at the last bar's close."""
    s = _sign(side)
    r_unit = abs(ref - stop)
    if r_unit <= 0 or not math.isfinite(r_unit):
        raise ValueError("planned risk must be positive")
    if len(w) == 0:
        raise ValueError("empty window")
    tg = math.nan if target is None else float(target)
    has_tg = math.isfinite(tg)
    for k in range(len(w)):
        lo, hi = float(w.low[k]), float(w.h[k])
        if (lo <= stop) if s > 0 else (hi >= stop):
            return -1.0, True
        if has_tg and ((hi >= tg) if s > 0 else (lo <= tg)):
            return s * (tg - ref) / r_unit, True
    return s * (float(w.c[-1]) - ref) / r_unit, False


def remaining_r(side: str, ref: float, stop: float, target: float | None, r: float, w: Minutes) -> tuple[float, bool, float]:
    """(R_rem, closed, mark): the part of the trade's R (``r``, entered at ``ref``) earned after the window ``w``,
    R_rem = r - mark_r. With a martingale price and exits that are stopping times E[R_rem | first minutes] = -costs
    whatever the window's path did, so a split by that path has zero difference under H0 (the raw r does not: its
    difference carries the window's own mark-to-market). Equals ``chase_r(side, ref, close of w, stop, r, 0)`` for a
    trade still open at the window's end."""
    mark, closed = mark_r(side, ref, stop, target, w)
    return r - mark, closed, mark


def chase_r(side: str, ref: float, px: float, stop: float, r_maker: float, extra_fee: float) -> float:
    """Approximate R of the same trade entered at ``px`` instead of ``ref`` (same exit price and time; R in units of
    the planned risk |ref - stop|): the entry slippage toward the target and the extra entry fee (taker minus maker,
    decimal of notional) are subtracted. Exact for stop / target / time exits; a break-even stop that depends on the
    entry is not re-simulated."""
    s = _sign(side)
    r_unit = abs(ref - stop)
    return r_maker - s * (px - ref) / r_unit - extra_fee * px / r_unit


# ---------------------------------------------------------------- statistics


def _codes(x: Any) -> np.ndarray:
    return np.unique(np.asarray(x), return_inverse=True)[1].astype(np.int64)


def _strat_diff(r: np.ndarray, g: np.ndarray, st: np.ndarray, w: np.ndarray, n_st: int) -> float:
    """Weighted within-stratum difference mean(g) - mean(~g), weights n1 n0 / (n1 + n0) (observation weights w)."""
    n1 = np.bincount(st, weights=w * g, minlength=n_st)
    n0 = np.bincount(st, weights=w * ~g, minlength=n_st)
    s1 = np.bincount(st, weights=w * g * r, minlength=n_st)
    s0 = np.bincount(st, weights=w * ~g * r, minlength=n_st)
    ok = (n1 > 0) & (n0 > 0)
    if not ok.any():
        return math.nan
    d = s1[ok] / n1[ok] - s0[ok] / n0[ok]
    wt = n1[ok] * n0[ok] / (n1[ok] + n0[ok])
    return float(np.sum(wt * d) / np.sum(wt))


def stratified_diff(r: Any, g: Any, strata: Any) -> float:
    """Mean R of group ``g`` minus the rest, within strata (e.g. setups), pooled with weights n1 n0 / (n1 + n0)."""
    rr = np.asarray(r, dtype=float)
    gg = np.asarray(g, dtype=bool)
    st = _codes(strata)
    return _strat_diff(rr, gg, st, np.ones(rr.size), int(st.max()) + 1 if st.size else 0)


def diff_boot(r: Any, g: Any, strata: Any, clusters: Any, *, n_boot: int = 10_000, seed: int = 20261030) -> dict[str, float]:
    """Stratified difference with a cluster bootstrap (clusters resampled with replacement): n1, n0, d, 95 % CI,
    bootstrap SE and the two-sided p of H0 d = 0 (twice the smaller tail share of the bootstrap draws beyond 0)."""
    rr = np.asarray(r, dtype=float)
    gg = np.asarray(g, dtype=bool)
    st = _codes(strata)
    cl = _codes(clusters)
    out = {"n1": float(gg.sum()), "n0": float((~gg).sum()), "k": float(cl.max() + 1) if cl.size else 0.0}
    if rr.size == 0:
        return {**out, "d": math.nan, "lo": math.nan, "hi": math.nan, "se": math.nan, "p": math.nan}
    n_st, k = int(st.max()) + 1, int(cl.max()) + 1
    d = _strat_diff(rr, gg, st, np.ones(rr.size), n_st)
    rng = np.random.default_rng(seed)
    bs = np.empty(n_boot)
    for b in range(n_boot):
        wc = np.bincount(rng.integers(0, k, k), minlength=k).astype(float)
        bs[b] = _strat_diff(rr, gg, st, wc[cl], n_st)
    bs = bs[np.isfinite(bs)]
    if bs.size < 2:
        return {**out, "d": d, "lo": math.nan, "hi": math.nan, "se": math.nan, "p": math.nan}
    p = min(1.0, 2.0 * min(float(np.mean(bs <= 0)), float(np.mean(bs >= 0))))
    lo, hi = np.quantile(bs, [0.025, 0.975])
    return {**out, "d": d, "lo": float(lo), "hi": float(hi), "se": float(np.std(bs, ddof=1)), "p": p}


def placebo_p(r: Any, g: Any, strata: Any, *, perm_strata: Any = None, n_perm: int = 2000, seed: int = 20261030) -> dict[str, float]:
    """Placebo: the labels permuted within ``perm_strata`` (default ``strata``; e.g. setup x week so that a week's
    common move stays with its week), the difference pooled over ``strata`` as observed. Returns the observed d, the
    mean and the 2.5 / 97.5 % quantiles of the placebo d, and the two-sided share of placebo |d| >= observed |d|
    (+1 smoothed). Descriptive in the chase-split registration (not a verdict condition)."""
    rr = np.asarray(r, dtype=float)
    gg = np.asarray(g, dtype=bool)
    st = _codes(strata)
    ps = st if perm_strata is None else _codes(perm_strata)
    n_st = int(st.max()) + 1
    one = np.ones(rr.size)
    d = _strat_diff(rr, gg, st, one, n_st)
    rng = np.random.default_rng(seed)
    idx = [np.flatnonzero(ps == s) for s in range(int(ps.max()) + 1)]
    pd = np.empty(n_perm)
    for b in range(n_perm):
        gp = np.zeros(rr.size, dtype=bool)
        for ix in idx:
            m = int(gg[ix].sum())
            if m:
                gp[rng.choice(ix, m, replace=False)] = True
        pd[b] = _strat_diff(rr, gp, st, one, n_st)
    lo, hi = np.quantile(pd, [0.025, 0.975])
    p = (1.0 + float(np.sum(np.abs(pd) >= abs(d) - 1e-12))) / (n_perm + 1.0)
    return {"d": d, "mean": float(np.mean(pd)), "lo": float(lo), "hi": float(hi), "p": p}


def mde80(sd: float, n1: float, n0: float, alpha: float = 0.05) -> float:
    """Minimum detectable difference of two means at 80 % power, two-sided level ``alpha`` (normal approximation)."""
    if n1 <= 0 or n0 <= 0:
        return math.inf
    z = NormalDist().inv_cdf(1.0 - alpha / 2.0) + NormalDist().inv_cdf(0.80)
    return z * sd * math.sqrt(1.0 / n1 + 1.0 / n0)


# ---------------------------------------------------------------- registered verdict (card, revision 2026-12-02)

USEFUL_R = 0.05  # R, the useful effect (twice the 0.025R taker cost per chased trade, report 2026-11-02)
OPPOSITE = "✗ (opposite sign)"


def verdict(d: float, lo: float, hi: float, q: float, d_oos: float, useful: float = USEFUL_R) -> str:
    """One split's verdict on the pooled 2021+ difference (d, 95 % CI [lo, hi], Holm-adjusted p ``q``) and the OOS
    difference. Branches in this order, the first that holds wins:
    1. '✓': q < 0.05 and d >= useful and d_oos > 0;
    2. '✗': lo > -useful and hi < useful (a useful effect excluded, significant or not);
    3. '✗ (opposite sign)': q < 0.05 and d < 0;
    4. '≈': q < 0.05 and d > 0 (d below ``useful`` with the CI reaching it, or d_oos <= 0);
    5. '◯': otherwise. A non-finite d, lo, hi or q gives '◯'; a non-finite d_oos fails branch 1 only."""
    if not all(math.isfinite(x) for x in (d, lo, hi, q)):
        return "◯"
    if q < 0.05 and d >= useful and math.isfinite(d_oos) and d_oos > 0:
        return "✓"
    if lo > -useful and hi < useful:
        return "✗"
    if q < 0.05 and d < 0:
        return OPPOSITE
    if q < 0.05 and d > 0:
        return "≈"
    return "◯"


def overall(vs: list[str]) -> str:
    """Both splits together: '◯' if one is '✓' and another is the opposite sign (contradiction); else '✓' if any is
    '✓'; '✗' if all are a '✗'; '≈' if any is '≈'; else '◯'."""
    if "✓" in vs and OPPOSITE in vs:
        return "◯"
    if "✓" in vs:
        return "✓"
    if vs and all(v.startswith("✗") for v in vs):
        return "✗"
    return "≈" if "≈" in vs else "◯"
