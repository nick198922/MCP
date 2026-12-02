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

Pure functions, no I/O; time enters only through the bars passed in. Prices in quote units; R in the unit ``ru`` the
caller passes, which for the registered metric is the passport's risk unit (``passport_ru``: |close - stop| plus the
taker fee on both prices, as ``stop_management.risk_unit``; revision 2 of 2026-12-02: a mark in units of |close - stop|
against a passport R in ``risk_unit`` gives a null difference (kappa - 1) * delta-mark != 0). Fees are decimals of
notional (0.00055 = 0.055 %).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

import numpy as np

from tradedesk.analytics.course_s14_ema import Bars
from tradedesk.analytics.stop_management import TAKER, Fees, StopRule, simulate_stop_rule

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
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


def passport_ru(ref: float, stop: float, taker: float = TAKER) -> float:
    """The passport's risk unit of an entry at ``ref`` (either side): |ref - stop| + taker * (|ref| + |stop|), equal to
    ``stop_management.risk_unit`` on the side's own (for a short, negated) prices."""
    return abs(ref - stop) + taker * (abs(ref) + abs(stop))


def target_from_rr(side: str, entry: float, stop: float, rr: float, taker: float = TAKER) -> float:
    """The target whose ``execution.orders.reward_risk_at`` (R:R after the taker fee on both sides) equals ``rr``:
    the inverse of gain / loss with loss = s (entry - stop) + f (entry + stop), gain = s (target - entry) - f (entry +
    target). The passport caches keep that after-fee rr, not the target."""
    s = _sign(side)
    loss = s * (entry - stop) + taker * (entry + stop)
    if s > 0:
        return (rr * loss + entry * (1.0 + taker)) / (1.0 - taker)
    return (entry * (1.0 - taker) - rr * loss) / (1.0 + taker)


def mark_r(side: str, ref: float, stop: float, target: float | None, w: Minutes, *, ru: float) -> tuple[float, bool]:
    """(R of a trade entered at ``ref`` marked at the end of the bars ``w``, closed inside ``w``), R in units of
    ``ru``, gross of costs. Minute by minute: a bar reaching the stop closes the trade at -|ref - stop| / ru, else a
    bar reaching ``target`` (None / NaN: no target) at its R; both in one bar count as the stop (pessimistic, as the
    passport). An open trade is marked at the last bar's close."""
    s = _sign(side)
    if not abs(ref - stop) > 0 or not math.isfinite(ref - stop) or not ru > 0 or not math.isfinite(ru):
        raise ValueError("planned risk must be positive")
    if len(w) == 0:
        raise ValueError("empty window")
    tg = math.nan if target is None else float(target)
    has_tg = math.isfinite(tg)
    for k in range(len(w)):
        lo, hi = float(w.low[k]), float(w.h[k])
        if (lo <= stop) if s > 0 else (hi >= stop):
            return s * (stop - ref) / ru, True
        if has_tg and ((hi >= tg) if s > 0 else (lo <= tg)):
            return s * (tg - ref) / ru, True
    return s * (float(w.c[-1]) - ref) / ru, False


def window_mark(side: str, ref: float, stop: float, rr: float, w: Minutes) -> tuple[float, bool]:
    """The registered mark of a passport trade (entry at the signal close ``ref``, the cached after-fee ``rr``): the
    passport's target (``target_from_rr``) and its risk unit (``passport_ru``), so that passport R - mark has zero
    expectation given the window under a martingale (up to the passport's 1h pessimism and the costs)."""
    return mark_r(side, ref, stop, target_from_rr(side, ref, stop, rr), w, ru=passport_ru(ref, stop))


def remaining_r(side: str, ref: float, stop: float, target: float | None, r: float, w: Minutes, *, ru: float) -> tuple[float, bool, float]:
    """(R_rem, closed, mark): the part of the trade's R (``r``, entered at ``ref``, in units of ``ru``) earned after
    the window ``w``, R_rem = r - mark_r. With a martingale price and exits that are stopping times E[R_rem | first
    minutes] = -costs whatever the window's path did, so a split by that path has zero difference under H0 (the raw r
    does not: its difference carries the window's own mark-to-market). ``ru`` must be the unit of ``r``. Equals
    ``chase_r(side, ref, close of w, stop, r, 0, ru=ru)`` for a trade still open at the window's end."""
    mark, closed = mark_r(side, ref, stop, target, w, ru=ru)
    return r - mark, closed, mark


def chase_r(side: str, ref: float, px: float, stop: float, r_maker: float, extra_fee: float, *, ru: float) -> float:
    """Approximate R of the same trade entered at ``px`` instead of ``ref`` (same exit price and time; R in units of
    ``ru``, the unit of ``r_maker``): the entry slippage toward the target and the extra entry fee (taker minus maker,
    decimal of notional) are subtracted. Exact for stop / target / time exits; a break-even stop that depends on the
    entry is not re-simulated."""
    s = _sign(side)
    return r_maker - s * (px - ref) / ru - extra_fee * px / ru


def passport_cost_r(side: str, entry: float, stop: float, r_net: float, exit_kind: str, fees: Fees = Fees()) -> float:
    """The cost (R) inside a passport's net R, recovered from r_net and the exit kind (``simulate_stop_rule``: maker
    entry, maker exit at the target, taker plus slippage otherwise): solve r_net * ru = s (px - entry) - (maker |entry|
    + fee_out |px|) for the exit price px, then cost = (maker |entry| + fee_out |px|) / ru. For caches without a cost
    column (S12 rows)."""
    s = _sign(side)
    ru = passport_ru(entry, stop, fees.risk_taker)
    fo = fees.maker if exit_kind == "target" else fees.taker_exit
    e = abs(entry)
    px = (r_net * ru + e * (1.0 + fees.maker)) / (1.0 - fo) if s > 0 else (e * (1.0 - fees.maker) - r_net * ru) / (1.0 + fo)
    return (fees.maker * e + fo * abs(px)) / ru


# ---------------------------------------------------------------- synthetic null (H0) through the passport simulator

RULE_B = StopRule("B", be_frac=0.5)  # verify_setup_passport.RULE_B


def null_sim(
    stop_pct: float,
    n: int,
    *,
    daily_vol: float = 0.045,
    rr_gross: float = 2.0,
    hold_h: int = 168,
    ticks_min: int = 6,
    ticks_hour: int = 60,
    seed: int = 20261202,
    chunk: int = 2000,
) -> dict[str, np.ndarray]:
    """H0 by construction: an arithmetic random walk (a martingale, ``daily_vol`` per day as a decimal of the price
    100) sampled at ``ticks_min`` ticks a minute in the first hour and ``ticks_hour`` ticks an hour after it; 1m bars of
    the first 10 minutes and 1h bars over ``hold_h`` hours are built from the same ticks. Trades alternate long /
    short, entry at the close 100, stop ``stop_pct`` away, gross target ``rr_gross`` R. R is the passport's:
    ``simulate_stop_rule`` with rule B and ``Fees()`` on the side's (mirrored for a short) 1h bars; the mark is
    ``window_mark`` with the cached after-fee rr, exactly as the runner. Per trade: the splits A / B (as the runner),
    R, the mark, R_rem, the old mark's R_rem (|c - stop| units, target c + s rr_after |c - stop|: the code before
    revision 2), the passport cost and the control variate Y = s (P_tau - P_10) / ru, where tau = max(t+10 min, a
    stopping time next to the passport's exit: the first tick of the exit bar beyond the stop in force or the target,
    the bar's open for a gap, the bar's close for a time exit), so E[Y | first 10 minutes] = 0 exactly and
    E[delta (R_rem - Y)] = E[delta R_rem] with a much smaller variance (what is left: costs, overshoot of the levels,
    the 1h pessimism)."""
    rng = np.random.default_rng(seed)
    n1 = 60 * ticks_min  # ticks of the first hour
    n_later = (hold_h - 1) * ticks_hour
    sig_t1 = daily_vol * 100.0 / math.sqrt(1440 * ticks_min)
    sig_th = daily_vol * 100.0 / math.sqrt(24 * ticks_hour)
    i10 = 10 * ticks_min
    edges = np.concatenate([[0], n1 + ticks_hour * np.arange(hold_h)])  # tick index of each hour's start, then the end
    bounds, ends = edges[:-1], edges[1:]  # the open tick and the close tick of each hour
    t_h = HOUR_MS * np.arange(hold_h)
    out: dict[str, list[Any]] = {k: [] for k in ("side", "gA", "gB", "r", "mark", "rem", "rem_old", "cost", "y", "closed")}
    c = 100.0
    for i0 in range(0, n, chunk):
        m = min(chunk, n - i0)
        inc = np.concatenate([rng.normal(0, sig_t1, (m, n1)), rng.normal(0, sig_th, (m, n_later))], axis=1)
        P = np.concatenate([np.full((m, 1), c), c + np.cumsum(inc, axis=1)], axis=1)
        # 1h bars: open = price at the hour's start, high / low over its ticks including the open, close = last tick
        hh = np.empty((m, hold_h))
        ll = np.empty((m, hold_h))
        for j in range(hold_h):
            seg = P[:, bounds[j] : ends[j] + 1]
            hh[:, j], ll[:, j] = seg.max(axis=1), seg.min(axis=1)
        oo, cc = P[:, bounds], P[:, ends]
        mt = MINUTE_MS * np.arange(10)
        for k in range(m):
            side = "long" if (i0 + k) % 2 == 0 else "short"
            s = 1.0 if side == "long" else -1.0
            stop = c * (1.0 - s * stop_pct)
            tg = c + s * rr_gross * abs(c - stop)
            loss = s * (c - stop) + TAKER * (c + stop)
            rr_after = (s * (tg - c) - TAKER * (c + tg)) / loss  # execution.orders.reward_risk_at (read-only copy)
            pk = P[k]
            mo = pk[0:i10:ticks_min]
            seg = pk[: i10 + 1]
            mh = np.array([seg[q * ticks_min : (q + 1) * ticks_min + 1].max() for q in range(10)])
            ml = np.array([seg[q * ticks_min : (q + 1) * ticks_min + 1].min() for q in range(10)])
            w10 = Minutes(mt.astype(np.int64), mo, mh, ml, pk[ticks_min : i10 + 1 : ticks_min])
            ru = passport_ru(c, stop)
            mark, closed = window_mark(side, c, stop, rr_after, w10)
            mark_old, _ = mark_r(side, c, stop, c + s * rr_after * abs(c - stop), w10, ru=abs(c - stop))
            bars = Bars(t_h.astype(np.int64), oo[k], hh[k], ll[k], cc[k], HOUR_MS)
            path = bars if s > 0 else bars.mirrored()
            o = simulate_stop_rule(path, 0, s * c, s * stop, s * tg, hold_h * HOUR_MS, RULE_B, fees=Fees())
            if o is None:
                raise ValueError("no outcome")
            j = (o.exit_ms - HOUR_MS) // HOUR_MS
            if o.exit_kind.endswith("_gap"):
                tau = int(bounds[j])
            elif o.exit_kind in ("stop", "be", "target"):
                # the first tick of the exit bar outside (stop in force, target): the exit bar is the first bar whose
                # range leaves that band, so this is a stopping time; the passport's level may differ from the price
                # there (overshoot; target first and the stop later in the same bar is booked as the stop)
                cur = s * c + Fees().be_offset * c if o.moved and o.move_ms <= int(t_h[j]) else s * stop
                xs = s * pk[bounds[j] : ends[j] + 1]
                out_ = np.flatnonzero((xs <= cur) | (xs >= s * tg))
                tau = int(bounds[j] + out_[0]) if out_.size else int(ends[j])
            else:  # time, data_end: the bar's close
                tau = int(ends[j])
            tau = max(tau, i10)
            out["side"].append(side)
            out["gA"].append(touched(side, c, w10))
            out["gB"].append(touched(side, c, w10, depth=0.1 * abs(c - stop)))
            out["r"].append(o.r_net)
            out["mark"].append(mark)
            out["rem"].append(o.r_net - mark)
            out["rem_old"].append(o.r_net - mark_old)
            out["cost"].append(o.cost_r)
            out["y"].append(s * (pk[tau] - pk[i10]) / ru)
            out["closed"].append(closed)
    return {k: np.asarray(v) for k, v in out.items()}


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
