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


# ---------------------------------------------------------------- forward (b) on the demo journal

D = cs.DAY_MS
H4 = 4 * cs.HOUR_MS
AFTER_READ = cs.FWD_READ_MS + D
AFTER_FALLBACK = cs.FWD_FALLBACK_MS + D


def trow(**kw: object) -> dict[str, object]:
    """A closed forward demo row (S3 4h maker, signal bar closing 4h after the cutoff), overridden by ``kw``."""
    base: dict[str, object] = {
        "setup": "S3",
        "timeframe": "4h",
        "signal_ts": cs.FWD_FROM_MS,
        "status": "closed",
        "r_multiple": 0.5,
        "closed_ts": cs.FWD_FROM_MS + 2 * D,
        "entry_kind": "maker",
        "version": "v3",
        "opened_ts": cs.FWD_FROM_MS + H4,
    }
    return {**base, **kw}


def test_fwd_group() -> None:
    assert cs.fwd_group("maker") is True
    assert cs.fwd_group("taker") is False and cs.fwd_group("mixed") is False
    assert cs.fwd_group(None) is None and cs.fwd_group("other") is None


def test_fwd_classify_reasons_and_strict_cutoff() -> None:
    now = AFTER_READ
    assert cs.fwd_classify(trow(), now_ms=now) == "forward"
    assert cs.fwd_classify(trow(setup="S28"), now_ms=now) == "setup"
    assert cs.fwd_classify(trow(status="open"), now_ms=now) == "not closed"
    assert cs.fwd_classify(trow(r_multiple=None), now_ms=now) == "no R"
    assert cs.fwd_classify(trow(r_multiple=math.nan), now_ms=now) == "no R"
    assert cs.fwd_classify(trow(closed_ts=now + 1), now_ms=now) == "closed after now"
    assert cs.fwd_classify(trow(closed_ts=None), now_ms=now) == "closed after now"
    assert cs.fwd_classify(trow(timeframe="15m"), now_ms=now) == "no timeframe"
    assert cs.fwd_classify(trow(entry_kind=None), now_ms=now) == "no group"
    # the signal bar's close (open + timeframe) must be strictly after the cutoff
    assert cs.fwd_classify(trow(signal_ts=cs.FWD_FROM_MS - H4), now_ms=now) == "seen"
    assert cs.fwd_classify(trow(signal_ts=cs.FWD_FROM_MS - H4 + 1), now_ms=now) == "forward"
    assert cs.fwd_classify(trow(timeframe="1d", signal_ts=cs.FWD_FROM_MS - D), now_ms=now) == "seen"
    assert cs.fwd_classify(trow(timeframe="1d", signal_ts=cs.FWD_FROM_MS - H4), now_ms=now) == "forward"
    assert cs.fwd_signal_close(trow(timeframe="1d")) == cs.FWD_FROM_MS + D


def test_fwd_classify_s12_entry_version() -> None:
    now = AFTER_READ
    s12 = {"setup": "S12", "version": "v9"}
    assert cs.fwd_classify(trow(**s12), now_ms=now) == "forward"
    assert cs.fwd_classify(trow(**{**s12, "version": "v4"}), now_ms=now) == "forward"
    assert cs.fwd_classify(trow(**{**s12, "version": "v7"}), now_ms=now) == "S12 not v4 entry"
    # untagged: a resting limit means v7; else the epoch of the open time (after 31.10 -> v9)
    assert cs.fwd_classify(trow(setup="S12", version=None, rest_until=1), now_ms=now) == "S12 not v4 entry"
    assert cs.fwd_classify(trow(setup="S12", version=None), now_ms=now) == "forward"
    assert cs.fwd_classify(trow(setup="S12", version=None, opened_ts=None), now_ms=now) == "S12 not v4 entry"
    assert cs.fwd_classify(trow(version="v7"), now_ms=now) == "forward"  # versions matter for S12 only


def test_fwd_gate_dates_and_n() -> None:
    g = cs.fwd_gate(140, 60, now_ms=cs.FWD_READ_MS - 1)
    assert g.met and g.status == "before" and not g.may_show_r and g.n == 200
    assert cs.fwd_gate(140, 60, now_ms=cs.FWD_READ_MS).status == "read"
    assert cs.fwd_gate(140, 60, now_ms=AFTER_FALLBACK).status == "read"
    g = cs.fwd_gate(150, 59, now_ms=AFTER_READ)
    assert not g.met and g.status == "wait" and not g.may_show_r
    assert (g.short_n, g.short_maker, g.short_chased) == (0, 0, 1)
    g = cs.fwd_gate(100, 70, now_ms=AFTER_READ)
    assert (g.short_n, g.short_maker, g.short_chased, g.status) == (30, 0, 0, "wait")
    assert cs.fwd_gate(100, 70, now_ms=cs.FWD_FALLBACK_MS - 1).status == "wait"
    g = cs.fwd_gate(100, 70, now_ms=cs.FWD_FALLBACK_MS)
    assert g.status == "descriptive" and g.may_show_r
    g = cs.fwd_gate(0, 0, now_ms=0)
    assert (g.short_n, g.short_maker, g.short_chased) == (200, 60, 60)


def test_fwd_decision_branches() -> None:
    assert cs.fwd_decision(0.01, 0.30, "read") == "maker better"
    assert cs.fwd_decision(-0.20, 0.04, "read") == "taker not worse"
    assert cs.fwd_decision(0.01, 0.04, "read") == "maker better; taker not worse"
    assert cs.fwd_decision(-0.20, 0.05, "read") == "descriptive"  # upper bound must be strictly below 0.05R
    assert cs.fwd_decision(0.0, 0.30, "read") == "descriptive"  # lower bound must be strictly above 0
    assert cs.fwd_decision(0.10, 0.30, "descriptive") == "descriptive"  # below the gates on the fallback date
    assert cs.fwd_decision(0.10, 0.30, "wait") == "descriptive"
    assert cs.fwd_decision(math.nan, 0.01, "read") == "descriptive"


def test_fwd_read_hides_r_before_the_date() -> None:
    r, mk = np.ones(300), np.r_[np.ones(150, bool), np.zeros(150, bool)]
    st, dy = np.array(["S3"] * 300), np.arange(300) % 30
    out = cs.fwd_read(r, mk, st, dy, now_ms=cs.FWD_READ_MS - 1, n_boot=50)
    assert set(out) == {"gate"} and out["gate"].status == "before"
    out = cs.fwd_read(r[:100], mk[:100], st[:100], dy[:100], now_ms=AFTER_READ, n_boot=50)
    assert set(out) == {"gate"} and out["gate"].status == "wait"
    out = cs.fwd_read(r[:100], mk[:100], st[:100], dy[:100], now_ms=AFTER_FALLBACK, n_boot=50)
    assert out["gate"].status == "descriptive" and out["decision"] == "descriptive" and "d" in out


def test_fwd_read_strata_remove_the_setup_mix() -> None:
    # S3: maker 80 x +1.0, chased 20 x +0.8; S12: maker 20 x -1.0, chased 80 x -1.2. Within each setup Δ = +0.2;
    # the raw pooled difference is 0.6 - (-0.8) = +1.4 because the setups' group mixes differ.
    r = np.r_[np.full(80, 1.0), np.full(20, 0.8), np.full(20, -1.0), np.full(80, -1.2)]
    mk = np.r_[np.ones(80, bool), np.zeros(20, bool), np.ones(20, bool), np.zeros(80, bool)]
    st = np.array(["S3"] * 100 + ["S12"] * 100)
    dy = np.arange(200) % 40
    assert r[mk].mean() - r[~mk].mean() == pytest.approx(1.4)
    out = cs.fwd_read(r, mk, st, dy, now_ms=AFTER_READ, n_boot=200)
    assert out["gate"].status == "read"
    assert out["d"] == pytest.approx(0.2) and out["lo"] == pytest.approx(0.2) and out["hi"] == pytest.approx(0.2)
    assert out["decision"] == "maker better"


def test_fwd_strata_weights() -> None:
    # S3: n1 = n0 = 50, Δ 0.3 (weight 25); S14: n1 10, n0 90, Δ 0 (weight 9); S40: one group only (no weight)
    r = np.r_[np.full(50, 0.3), np.zeros(50), np.zeros(100), np.full(7, 5.0)]
    mk = np.r_[np.ones(50, bool), np.zeros(50, bool), np.ones(10, bool), np.zeros(90, bool), np.ones(7, bool)]
    st = np.array(["S3"] * 100 + ["S14"] * 100 + ["S40"] * 7)
    assert cs.stratified_diff(r, mk, st) == pytest.approx(25 * 0.3 / 34)


def test_fwd_clusters_by_signal_day_widen_the_ci() -> None:
    # 60 signal days, 5 trades each sharing the day's R and group: by day the effective n is 60, not 300
    rng = np.random.default_rng(7)
    day_r = rng.normal(0.0, 1.0, 60)
    r = np.repeat(day_r, 5)
    mk = np.repeat(np.arange(60) % 2 == 0, 5)
    st = np.array(["S12"] * 300)
    by_day = cs.fwd_read(r, mk, st, np.repeat(np.arange(60), 5), now_ms=AFTER_READ, n_boot=2000)
    by_trade = cs.fwd_read(r, mk, st, np.arange(300), now_ms=AFTER_READ, n_boot=2000)
    assert by_day["d"] == pytest.approx(by_trade["d"])
    ratio = (by_day["hi"] - by_day["lo"]) / (by_trade["hi"] - by_trade["lo"])
    assert 1.8 < ratio < 2.8  # about sqrt(5) = 2.24


def test_fwd_reading_ignores_rows_closed_after_now() -> None:
    now = AFTER_READ
    rows = [
        trow(
            setup=s, entry_kind=k, r_multiple=float(i % 7) / 3 - 1, signal_ts=cs.FWD_FROM_MS + i * H4, closed_ts=cs.FWD_FROM_MS + i * H4 + D
        )
        for i, (s, k) in enumerate((s, k) for s in ("S3", "S38", "S39") for k in ("maker", "taker", "mixed", "maker") for _ in range(20))
    ]

    def read(rs: list[dict[str, object]]) -> dict[str, object]:
        f = [x for x in rs if cs.fwd_classify(x, now_ms=now) == "forward"]
        return cs.fwd_read(
            [x["r_multiple"] for x in f],
            [cs.fwd_group(x["entry_kind"]) for x in f],
            [x["setup"] for x in f],
            [int(x["signal_ts"]) // D for x in f],
            now_ms=now,
            n_boot=300,
        )

    before = read(rows)
    later = [trow(entry_kind=k, r_multiple=v, closed_ts=now + 1 + i) for i, (k, v) in enumerate((("maker", 9.0), ("taker", -9.0)) * 50)]
    after = read(rows + later)
    assert before["gate"] == after["gate"] and before["gate"].status == "read"
    for k in ("d", "lo", "hi", "decision"):
        assert before[k] == after[k]


def test_fwd_eta() -> None:
    now = cs.FWD_FROM_MS + 10 * D
    # pace 3 maker / day, 2 chased / day: maker gate in 10 days, chased in 20, the 200 total (150 short at 5 / day) in 30
    assert cs.fwd_eta(30, 20, now_ms=now) == now + 30 * D
    assert cs.fwd_eta(150, 60, now_ms=now) == now
    assert cs.fwd_eta(30, 0, now_ms=now) is None
    assert cs.fwd_eta(30, 20, now_ms=cs.FWD_FROM_MS) is None


def _script():  # type: ignore[no-untyped-def]
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import verify_chase_split as v

    return v


def _fwd_store(tmp_path):  # type: ignore[no-untyped-def]
    """A synthetic ``demo_trade`` store: 140 maker (S3, +0.625R), 70 taker (S12 v9, -0.375R), 70 mixed (S3, -0.375R)
    after the cutoff, one seen maker before it and one closed row with a NULL R."""
    import sqlite3

    db = tmp_path / "store.sqlite"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE demo_trade (link_id TEXT, setup TEXT, timeframe TEXT, signal_ts INTEGER, status TEXT, closed_ts INTEGER,"
        " opened_ts INTEGER, entry_kind TEXT, version TEXT, rest_until INTEGER, r_multiple REAL)"
    )
    rows = [
        (f"m{i}", "S3", "4h", cs.FWD_FROM_MS + i * H4, "closed", cs.FWD_FROM_MS + D + i * H4, None, "maker", "v3", None, 0.625)
        for i in range(140)
    ]
    rows += [
        (f"t{i}", "S12", "4h", cs.FWD_FROM_MS + i * H4, "closed", cs.FWD_FROM_MS + D + i * H4, None, "taker", "v9", None, -0.375)
        for i in range(70)
    ]
    rows += [
        (f"c{i}", "S3", "4h", cs.FWD_FROM_MS + i * H4, "closed", cs.FWD_FROM_MS + D + i * H4, None, "mixed", "v3", None, -0.375)
        for i in range(70)
    ]
    rows += [("seen", "S3", "4h", cs.FWD_FROM_MS - H4, "closed", cs.FWD_FROM_MS + D, None, "maker", "v3", None, 0.625)]
    rows += [("noR", "S3", "4h", cs.FWD_FROM_MS + H4, "closed", cs.FWD_FROM_MS + D, None, "maker", "v3", None, None)]
    con.executemany("INSERT INTO demo_trade VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


def test_script_forward_stages_hide_r_before_the_date(tmp_path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    import argparse

    v = _script()
    a = argparse.Namespace(db=_fwd_store(tmp_path))

    monkeypatch.setattr(v.time, "time", lambda: (cs.FWD_READ_MS - 1) / 1000)
    v.stage_forward_count(a, ())
    v.stage_forward(a, ())
    out = capsys.readouterr().out
    assert "| **разом** | 140 | 70 | 70 | 140 | 280 |" in out and "gate status at now: before" in out
    assert "not printed" in out and "Δ =" not in out and "0.625" not in out and "decision" not in out

    monkeypatch.setattr(v.time, "time", lambda: AFTER_READ / 1000)
    v.stage_forward(a, ())
    out = capsys.readouterr().out
    # S3 maker +0.625 vs S3 mixed -0.375 (Δ 1.0, weight 140 * 70 / 210); S12 has chased trades only (no weight)
    assert "Δ +1.000 [+1.000; +1.000]" in out and "decision: maker better" in out
    assert "seen before the registration (descriptive only" in out


def test_script_blind_rows_carry_no_journal_r(tmp_path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    import argparse

    v = _script()
    a = argparse.Namespace(db=_fwd_store(tmp_path))
    blind = {r["r_multiple"] for r in v.fwd_rows(a, blind=True)}
    assert blind == {0.0, None}
    assert {r["r_multiple"] for r in v.fwd_rows(a, blind=False)} == {0.625, -0.375, None}

    # every row the forward stages hold before the date: placeholder or NULL, never the journal R
    seen: list[object] = []
    real = v.fwd_rows

    def spy(a: argparse.Namespace, *, blind: bool) -> list[dict[str, object]]:
        rows = real(a, blind=blind)
        seen.extend(r["r_multiple"] for r in rows)
        return rows

    monkeypatch.setattr(v, "fwd_rows", spy)
    monkeypatch.setattr(v.time, "time", lambda: (cs.FWD_READ_MS - 1) / 1000)
    v.stage_forward_count(a, ())
    v.stage_forward(a, ())
    capsys.readouterr()
    assert seen and set(seen) <= {0.0, None}


def test_script_forward_rerun_keeps_the_first_reading(tmp_path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    import sys

    v = _script()
    db, out = _fwd_store(tmp_path), tmp_path / "out"
    out.mkdir()
    legacy = out / "forward.txt"
    legacy.write_text("legacy\n")
    monkeypatch.setattr(v, "OUT", {})  # main keeps the closed file in OUT; do not leak it into other tests
    monkeypatch.setattr(sys, "argv", ["verify_chase_split.py", "--stage", "forward", "--db", str(db), "--cache-dir", str(out)])

    monkeypatch.setattr(v.time, "time", lambda: AFTER_READ / 1000)
    assert v.main() == 0
    first = out / f"forward-{v.datetime.fromtimestamp(AFTER_READ / 1000, v.UTC):%Y%m%d-%H%M%S}.txt"
    text = first.read_text()
    assert "decision: maker better" in text

    # the same second again: refused with a nonzero exit, the reading untouched
    assert v.main() == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert first.read_text() == text

    # a later run writes its own file
    monkeypatch.setattr(v.time, "time", lambda: (AFTER_READ + 60_000) / 1000)
    assert v.main() == 0
    assert sorted(p.name for p in out.iterdir()) == ["forward-20270116-000000.txt", "forward-20270116-000100.txt", "forward.txt"]
    assert first.read_text() == text and legacy.read_text() == "legacy\n"
