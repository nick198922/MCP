"""Tests of analytics.chase_split (analytic expectations, no network)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from tradedesk.analytics import chase_split as cs

T0 = 1_700_000_000_000 // 3_600_000 * 3_600_000  # an hour boundary
M = cs.MINUTE_MS


def bars(rows: list[tuple[float, float, float, float]], t0: int = T0) -> cs.Minutes:
    return cs.Minutes.from_rows([[t0 + k * M, *r] for k, r in enumerate(rows)])


def test_window_and_complete() -> None:
    m = bars([(100, 101, 99, 100)] * 15, T0 - 2 * M)
    w = cs.window(m, T0, 10)
    assert len(w) == 10 and w.t[0] == T0
    assert cs.complete(w, T0, 10)
    gap = cs.Minutes(np.delete(w.t, 3), *(np.delete(x, 3) for x in (w.o, w.h, w.low, w.c)))
    assert not cs.complete(gap, T0, 10)


def test_touched_long_short_strict() -> None:
    w = bars([(100.0, 100.5, 100.0, 100.4), (100.4, 101.0, 100.2, 100.9)])
    assert not cs.touched("long", 100.0, w)  # low == close: at, not through
    assert cs.touched("long", 100.0, w, strict=False)
    assert not cs.touched("long", 100.0, w, depth=0.1, strict=False)
    assert cs.touched("short", 100.9, w)  # high 101 > 100.9
    assert not cs.touched("short", 101.0, w)
    assert cs.touched("short", 101.0, w, strict=False)
    with pytest.raises(ValueError):
        cs.touched("flat", 1.0, w)


def test_demo_entry_kinds() -> None:
    # long, close 100, stop 96 -> R = 4; 0.25R = 1.0
    maker = bars([(100.0, 100.6, 100.1, 100.5), (100.5, 100.7, 99.9, 100.2)])
    assert cs.demo_entry("long", 100.0, 96.0, maker) == ("maker", 100.0, 1)
    missed = bars([(100.0, 100.6, 100.1, 100.5), (100.5, 101.3, 100.4, 101.2)])  # close 101.2 = +0.30R
    assert cs.demo_entry("long", 100.0, 96.0, missed) == ("missed", None, 1)
    chased = bars([(100.0, 100.6, 100.1, 100.5), (100.5, 100.9, 100.4, 100.8)])
    assert cs.demo_entry("long", 100.0, 96.0, chased) == ("chased", 100.8, 1)
    # short mirror: close 100, stop 104
    s_chased = bars([(100.0, 99.9, 99.4, 99.5), (99.5, 99.6, 99.1, 99.2)])
    assert cs.demo_entry("short", 100.0, 104.0, s_chased) == ("chased", 99.2, 1)
    s_maker = bars([(100.0, 100.1, 99.4, 99.5)])
    assert cs.demo_entry("short", 100.0, 104.0, s_maker)[0] == "maker"
    with pytest.raises(ValueError):
        cs.demo_entry("long", 100.0, 100.0, maker)


def test_chase_r_analytic() -> None:
    # long 100 / stop 96 (R 4 USD), chased at 100.8: -0.2R slippage, fee 0.00035 * 100.8 / 4 = 0.00882R
    assert cs.chase_r("long", 100.0, 100.8, 96.0, 1.5, 0.00035, ru=4.0) == pytest.approx(1.5 - 0.2 - 0.00882)
    assert cs.chase_r("short", 100.0, 99.2, 104.0, -1.0, 0.0, ru=4.0) == pytest.approx(-1.2)
    # in the passport's unit 4 + 0.00055 * 196 = 4.1078: the slippage is 0.8 / 4.1078 R
    ru = cs.passport_ru(100.0, 96.0)
    assert ru == pytest.approx(4.1078)
    assert cs.chase_r("long", 100.0, 100.8, 96.0, 1.5, 0.0, ru=ru) == pytest.approx(1.5 - 0.8 / 4.1078)


def test_passport_units_target_and_cost() -> None:
    """The mark's unit, target and the recovered cost equal the passport simulator's (critic's round 2, items 1, 3, 4)."""
    from tradedesk.analytics.course_s14_ema import Bars
    from tradedesk.analytics.stop_management import Fees, risk_unit, simulate_stop_rule
    from tradedesk.execution.orders import reward_risk_at  # read-only: the guard's after-fee R:R kept in the caches

    assert cs.passport_ru(100.0, 96.0) == pytest.approx(risk_unit(100.0, 96.0, Fees()))
    assert cs.passport_ru(100.0, 104.0) == pytest.approx(risk_unit(-100.0, -104.0, Fees()))  # a short, mirrored
    for side, e, st, tg in (("long", 100.0, 96.0, 108.5), ("short", 100.0, 104.0, 91.7)):
        rr = reward_risk_at(side, e, st, tg)
        assert cs.target_from_rr(side, e, st, rr) == pytest.approx(tg, rel=1e-12)
        ru = cs.passport_ru(e, st)
        s = 1.0 if side == "long" else -1.0
        hit_tg = bars([(e, e + 0.1, tg - 0.1, tg)]) if s < 0 else bars([(e, tg + 0.1, e - 0.1, tg)])
        hit_st = bars([(e, e + 0.1, st - 0.1, st)]) if s > 0 else bars([(e, st + 0.1, e - 0.1, st)])
        assert cs.window_mark(side, e, st, rr, hit_tg) == (pytest.approx(s * (tg - e) / ru), True)
        assert cs.window_mark(side, e, st, rr, hit_st) == (pytest.approx(-abs(e - st) / ru), True)  # -kappa, not -1
        # the cost inside a simulated net R (raw prices; a short runs on the mirrored bars), recovered from r_net and
        # the exit kind: one path to the target, one to the stop
        h = 3_600_000
        t2, o2 = np.array([0, h]), np.array([e, e])
        for last in (tg, st):
            hi = np.array([e + 0.1, max(e, last) + 1.0])
            lo = np.array([e - 0.1, min(e, last) - 1.0])
            raw = Bars(t2, o2, hi, lo, np.array([e, last]), h)
            p = raw if s > 0 else raw.mirrored()
            o = simulate_stop_rule(p, 0, s * e, s * st, s * tg, 2 * h, cs.RULE_B, fees=Fees())
            assert o is not None
            assert cs.passport_cost_r(side, e, st, o.r_net, o.exit_kind) == pytest.approx(o.cost_r, rel=1e-9)


def test_stratified_diff_analytic() -> None:
    r = [1.0, 0.0, 3.0, 1.0, 1.0]
    g = [True, False, True, False, False]
    s = ["a", "a", "b", "b", "b"]
    # a: d 1, w 1*1/2 = 0.5; b: d 2, w 1*2/3 = 2/3 -> (0.5 + 4/3) / (0.5 + 2/3) = 11/7
    assert cs.stratified_diff(r, g, s) == pytest.approx(11 / 7)
    assert math.isnan(cs.stratified_diff([1.0, 2.0], [True, True], ["a", "a"]))


def test_diff_boot_and_placebo() -> None:
    rng = np.random.default_rng(1)
    n = 4000
    g = rng.random(n) < 0.6
    r = rng.normal(0.0, 1.0, n) + 0.3 * g
    st = rng.integers(0, 3, n)
    cl = np.arange(n) // 10
    b = cs.diff_boot(r, g, st, cl, n_boot=400, seed=3)
    assert b["lo"] < 0.3 < b["hi"] and b["lo"] > 0 and b["p"] < 0.01
    assert b["n1"] + b["n0"] == n
    assert cs.diff_boot(r, g, st, cl, n_boot=400, seed=3)["lo"] == b["lo"]  # seeded
    p = cs.placebo_p(r, g, st, n_perm=300, seed=4)
    assert p["p"] < 0.01 and abs(p["mean"]) < 0.05
    null = cs.placebo_p(rng.normal(0, 1, 600), rng.random(600) < 0.5, np.zeros(600), n_perm=300, seed=5)
    assert null["p"] > 0.01


def test_mde80() -> None:
    z = 1.959964 + 0.841621
    assert cs.mde80(1.3, 100, 100) == pytest.approx(z * 1.3 * math.sqrt(0.02), rel=1e-5)
    assert cs.mde80(1.0, 0, 5) == math.inf
    assert cs.mde80(1.0, 100, 100, alpha=0.05 / 7) > cs.mde80(1.0, 100, 100)


def test_mark_and_remaining_r() -> None:
    # long 100 / stop 96 / target 108 (2R); open at the window's end: mark (101 - 100) / 4 = 0.25R
    w = bars([(100.0, 101.5, 99.5, 101.0)] * 3)
    assert cs.mark_r("long", 100.0, 96.0, 108.0, w, ru=4.0) == (pytest.approx(0.25), False)
    rem, closed, mark = cs.remaining_r("long", 100.0, 96.0, 108.0, 1.7, w, ru=4.0)
    assert (rem, closed, mark) == (pytest.approx(1.45), False, pytest.approx(0.25))
    assert rem == pytest.approx(cs.chase_r("long", 100.0, 101.0, 96.0, 1.7, 0.0, ru=4.0))
    # stop reached in minute 2 -> closed at -1R even if the price comes back
    w2 = bars([(100.0, 100.5, 99.0, 99.5), (99.5, 99.6, 95.9, 96.5), (96.5, 101.0, 96.4, 100.8)])
    assert cs.mark_r("long", 100.0, 96.0, 108.0, w2, ru=4.0) == (-1.0, True)
    assert cs.mark_r("long", 100.0, 96.0, 108.0, w2, ru=5.0) == (pytest.approx(-0.8), True)  # -|c - stop| / ru
    # short target reached; both in one bar -> the stop (pessimistic)
    w3 = bars([(100.0, 100.2, 91.0, 92.0)])
    assert cs.mark_r("short", 100.0, 104.0, 92.0, w3, ru=4.0) == (pytest.approx(2.0), True)
    assert cs.mark_r("short", 100.0, 104.0, 92.0, bars([(100.0, 104.5, 91.0, 92.0)]), ru=4.0) == (-1.0, True)
    assert cs.mark_r("short", 100.0, 104.0, None, w3, ru=4.0) == (pytest.approx(2.0), False)  # no target: close 92


def test_verdict_branches() -> None:
    v = cs.verdict
    assert v(0.06, 0.02, 0.10, 0.01, 0.03) == "✓"
    assert v(0.06, 0.02, 0.10, 0.01, -0.01) == "≈"  # OOS <= 0
    assert v(0.06, 0.02, 0.10, 0.01, math.nan) == "≈"
    # the critic's cases: significant but below the useful effect, CI inside +-0.05 -> ✗ whatever the OOS
    assert v(0.02, 0.005, 0.04, 0.01, 0.01) == "✗"
    assert v(0.02, 0.005, 0.04, 0.01, -0.02) == "✗"
    assert v(0.03, 0.01, 0.06, 0.01, 0.02) == "≈"  # d < 0.05, CI reaches it
    assert v(-0.10, -0.15, -0.05, 0.001, -0.1) == cs.OPPOSITE
    assert v(-0.02, -0.04, -0.001, 0.02, -0.1) == "✗"  # opposite sign but inside +-0.05
    assert v(0.04, -0.06, 0.14, 0.4, 0.05) == "◯"
    assert v(math.nan, 0.0, 0.0, 0.5, 0.0) == "◯"
    assert cs.overall(["✓", cs.OPPOSITE]) == "◯"
    assert cs.overall(["✓", "◯"]) == "✓"
    assert cs.overall(["✗", cs.OPPOSITE]) == "✗"
    assert cs.overall(["≈", "✗"]) == "≈"
    assert cs.overall(["◯", "✗"]) == "◯"


def test_placebo_within_perm_strata() -> None:
    # week effect: weeks with many 'touched' trades have low r. A permutation within week keeps each week's group
    # counts, so its placebo distribution carries the week-driven difference (centred near the observed d); a
    # permutation over the whole setup centres at 0 and calls the week effect significant
    rng = np.random.default_rng(7)
    wk = np.repeat(np.arange(40), 50)
    share = np.where(wk % 2 == 0, 0.9, 0.1)
    g = rng.random(wk.size) < share
    r = rng.normal(0, 0.3, wk.size) - 1.0 * (wk % 2 == 0)
    st = np.zeros(wk.size)
    naive = cs.placebo_p(r, g, st, n_perm=300, seed=1)
    within = cs.placebo_p(r, g, st, perm_strata=wk, n_perm=300, seed=1)
    assert naive["d"] == within["d"] < -0.5
    assert naive["p"] < 0.01 and abs(naive["mean"]) < 0.05
    assert abs(within["mean"] - within["d"]) < 0.1 and within["p"] > 0.01


def test_martingale_raw_difference_biased_remaining_not() -> None:
    """Random walk, fixed stop -1R / target +2R from the close, exit at the first touch, no selection at all: the
    split by the first 10 minutes has a strongly negative raw difference (the old design's ✗ 'opposite sign') and a
    zero remaining-R difference. A +-0.125 grid walk (exact in binary) hits the stop and the target exactly, so the
    exits are true stopping times (no overshoot) and E[R | first 10 minutes] = the 10-minute mark."""
    rng = np.random.default_rng(20261202)
    n, k = 3000, 400
    ref, stop, tg = 100.0, 99.0, 102.0
    steps = rng.choice([-0.125, 0.125], (n, k))
    cl = ref + np.cumsum(steps, axis=1)
    op = np.concatenate([np.full((n, 1), ref), cl[:, :-1]], axis=1)
    r, rem, g = np.empty(n), np.empty(n), np.zeros(n, dtype=bool)
    for i in range(n):
        lo, hi = np.minimum(op[i], cl[i]), np.maximum(op[i], cl[i])
        m = cs.Minutes(T0 + M * np.arange(k), op[i], hi, lo, cl[i])
        r[i], _ = cs.mark_r("long", ref, stop, tg, m, ru=1.0)  # the trade's whole R (time exit at the last close)
        w10 = cs.window(m, T0, 10)
        g[i] = cs.touched("long", ref, w10)
        rem[i] = cs.remaining_r("long", ref, stop, tg, r[i], w10, ru=1.0)[0]
    st, cl_ = np.zeros(n), np.arange(n)
    raw = cs.diff_boot(r, g, st, cl_, n_boot=300, seed=1)
    new = cs.diff_boot(rem, g, st, cl_, n_boot=300, seed=1)
    assert 0.05 < 1 - g.mean() < 0.5  # both groups populated
    assert raw["hi"] < -0.05  # the old metric: mechanically negative (CI excludes the useful-effect band)
    assert cs.verdict(raw["d"], raw["lo"], raw["hi"], raw["p"], raw["d"]) == cs.OPPOSITE
    assert new["lo"] < 0.0 < new["hi"] and abs(new["d"]) < 3.0 * new["se"]
    assert raw["d"] < new["lo"]  # the raw difference lies outside the remaining-R CI
    assert cs.verdict(new["d"], new["lo"], new["hi"], new["p"], new["d"]) != cs.OPPOSITE


@pytest.mark.parametrize("stop_pct", [0.02, 0.04])
def test_null_through_passport_simulator(stop_pct: float) -> None:
    """Critic's round 2, item 2: H0 through the real passport simulator (minute-level random walk, daily vol 4.5 %,
    1h Bars, ``simulate_stop_rule`` rule B with ``Fees()``, the mark exactly as the runner's ``window_mark``). The
    control-variate estimate of the null Δ R_rem (R_rem − Y, the same expectation) stays within 0.01R for both
    splits, its CI covers the band, and the old mark (|c − stop| units, after-fee rr as a gross multiple) shifts Δ
    toward H1 by more than 0.004R on the same trades (paired), so the test catches the critic's units bias. The
    large-n numbers for the registration come from ``verify_chase_split.py --stage null``."""
    z = cs.null_sim(stop_pct, 2500, seed=20261202)
    one, idx = np.zeros(z["r"].size), np.arange(z["r"].size)
    for nm in ("gA", "gB"):
        g = z[nm]
        assert 0.03 < 1.0 - g.mean() < 0.97  # both groups populated
        b = cs.diff_boot(z["rem"] - z["y"], g, one, idx, n_boot=400, seed=1)
        assert abs(b["d"]) <= 0.01 and -0.01 < b["lo"] and b["hi"] < 0.01, (nm, b)  # SD of R_rem − Y ≈ 0.02-0.03R
        # the units fix: paired shift of the old code's R_rem against the new one (deterministic given the windows)
        old = cs.stratified_diff(z["rem_old"] - z["rem"], g, one)
        assert old > (0.01 if stop_pct == 0.02 else 0.002), (nm, old)
        if stop_pct == 0.02:  # on the old code this test fails: its null Δ leaves the 0.01R band
            assert cs.stratified_diff(z["rem_old"] - z["y"], g, one) > 0.01, nm
    assert np.all(np.isfinite(z["rem"])) and np.all(np.isfinite(z["y"]))


def test_no_lookahead_after_window() -> None:
    """The split of a trade uses the window's minutes only: bars after t0 + window change nothing."""
    base = [(100.0, 100.6, 100.1, 100.5)] * 10
    after_a = [(100.5, 100.6, 90.0, 95.0)] * 5
    after_b = [(100.5, 130.0, 100.4, 125.0)] * 5
    ma, mb = bars(base + after_a), bars(base + after_b)
    wa, wb = cs.window(ma, T0, 10), cs.window(mb, T0, 10)
    assert cs.touched("long", 100.0, wa) == cs.touched("long", 100.0, wb) is False
    assert cs.demo_entry("long", 100.0, 96.0, wa) == cs.demo_entry("long", 100.0, 96.0, wb) == ("chased", 100.5, 9)
