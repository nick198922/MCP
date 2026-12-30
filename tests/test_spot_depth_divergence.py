"""Savage item 15: aggregated spot depth delta, divergence events and the registered verdict rule (analytic cases)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from tradedesk.analytics import spot_depth_divergence as sd

NAN = float("nan")


def test_depth_delta_and_imbalance_validity() -> None:
    d = sd.depth_delta(np.array([100.0, 100.0, 5.0, 0.0, NAN]), np.array([60.0, 100.0, 100.0, 50.0, 10.0]))
    assert d[0] == pytest.approx(40.0)
    assert d[1] == 0.0
    assert all(math.isnan(x) for x in d[2:])  # 5 < 0.1 * 100, a zero side, a missing side
    imb = sd.depth_imbalance(np.array([100.0, 5.0]), np.array([60.0, 100.0]))
    assert imb[0] == pytest.approx(40.0 / 160.0)
    assert math.isnan(imb[1])


def test_trailing_sum_needs_all_values() -> None:
    out = sd.trailing_sum(np.array([1.0, 2.0, 3.0, NAN, 5.0, 6.0]), 2)
    assert math.isnan(out[0])
    assert out[1:3].tolist() == [3.0, 5.0]
    assert math.isnan(out[3]) and math.isnan(out[4])
    assert out[5] == 11.0


def test_divergence_signal_cross_and_falls() -> None:
    o = np.array([100.0, 101.0, 102.0, 101.0, 100.0, 99.0])
    d = np.array([5.0, 3.0, -1.0, 2.0, 4.0, 1.0])
    # j=1: r = o[2]/o[1] - 1 > 0, d[1]=3 >= 0 -> none; j=2 (k=1): r = o[3]/o[2] - 1 < 0, d[2] < 0 -> no long
    s1 = sd.divergence_signal(o, d, 1)
    assert math.isnan(s1[0]) and math.isnan(s1[5])
    assert s1[1] == 0.0
    # k=1, j=1: price up (101 -> 102), delta 5 -> 3 stays positive: no cross; "falls" also needs delta < 0
    o2 = np.array([100.0, 100.0, 101.0, 103.0, 102.0])
    d2 = np.array([1.0, 2.0, -1.0, -3.0, 0.0])
    s = sd.divergence_signal(o2, d2, 1)
    assert s[2] == -1.0  # r = 103/101 - 1 > 0, delta 2 -> -1 crosses below zero
    assert s[3] == 0.0  # r < 0 but delta negative: no long
    f = sd.divergence_signal(o2, d2, 1, mode="falls")
    assert f[2] == -1.0
    # long mirror: price down, delta crosses above zero
    s3 = sd.divergence_signal(np.array([100.0, 100.0, 99.0]), np.array([-2.0, 1.0, 0.0]), 1)
    assert s3[1] == 1.0
    with pytest.raises(ValueError):
        sd.divergence_signal(o2, d2, 1, mode="other")


def test_divergence_signal_does_not_look_ahead() -> None:
    rng = np.random.default_rng(3)
    o = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 300)))
    d = rng.normal(0, 1, 300)
    base = sd.divergence_signal(o, d, 2)
    t = 150
    o2, d2 = o.copy(), d.copy()
    o2[t + 2 :] *= 1.3  # opens after the decision at the open of bar t+1
    d2[t + 1 :] = -d2[t + 1 :]  # depth rows after bar t
    other = sd.divergence_signal(o2, d2, 2)
    np.testing.assert_array_equal(np.nan_to_num(base[: t + 1], nan=9.0), np.nan_to_num(other[: t + 1], nan=9.0))


def test_take_non_overlapping() -> None:
    s = np.array([-1.0, 1.0, 0.0, NAN, 1.0, 1.0, 0.0, 0.0, -1.0, 0.0])
    got = sd.take_non_overlapping(s, n_bars=10, horizon=3)
    # j=0 -> entry 1, exit 4; j=1 entry 2 < 4 skipped; j=4 entry 5 >= 4 taken, exit 8; j=5 skipped; j=8 entry 9, exit 12 >= 10 dropped
    assert got == [(0, 1, -1.0), (4, 5, 1.0)]
    delayed = sd.take_non_overlapping(s, n_bars=10, horizon=3, delay=1)
    assert delayed[0] == (0, 2, -1.0)


def test_bar_funding_windows() -> None:
    h = 3_600_000
    t = np.array([0, 4 * h, 8 * h, 12 * h])
    # the settlement at 0 belongs to the bar before the first one; (4h, 8h] holds 8h; 9h falls in (8h, 12h]
    f = sd.bar_funding(t, 4 * h, [(0, 0.5), (4 * h, 0.001), (8 * h, 0.002), (9 * h, 0.003), (16 * h, 0.0)])
    assert f.tolist() == pytest.approx([0.001, 0.002, 0.003, 0.0])
    short = sd.bar_funding(t, 4 * h, [(4 * h, 0.001), (9 * h, 0.003)])
    assert math.isnan(short[2]) and math.isnan(short[3])  # windows ending after the last settlement
    assert sd.bar_funding(np.array([], dtype=np.int64), h, []).size == 0
    assert math.isnan(sd.bar_funding(t, h, [])[0])


def test_trade_returns_costs_and_funding_sign() -> None:
    o = np.array([100.0, 100.0, 110.0, 121.0, 100.0])
    f = np.array([0.0, 0.001, 0.002, 0.0, 0.0])
    r = sd.trade_returns(o, f, [(0, 1, 1.0), (1, 2, -1.0)], 2, fee_side=0.0005)
    assert r["gross"].tolist() == pytest.approx([0.21, -(100.0 / 110.0 - 1.0)])
    assert r["net"][0] == pytest.approx(0.21 - 0.001 - 0.003)  # a long pays positive funding
    assert r["net"][1] == pytest.approx(-(100.0 / 110.0 - 1.0) - 0.001 + 0.002)  # a short receives it
    empty = sd.trade_returns(o, f, [], 2, fee_side=0.0005)
    assert empty["net"].size == 0


def test_p_and_mde() -> None:
    assert sd.one_sided_p(1.96, 1.0) == pytest.approx(0.025, abs=1e-4)
    assert math.isnan(sd.one_sided_p(1.0, 0.0))
    assert sd.mde80(1.0, m=3) == pytest.approx(2.128 + 0.8416, abs=2e-3)
    assert sd.mde80(1.0, m=1) == pytest.approx(1.645 + 0.8416, abs=2e-3)


@pytest.mark.parametrize(
    ("args", "mark"),
    [
        ((0.02, 0.01, 0.03, 0.01, 0.01, 0.01, 0.01), "◯"),  # SE 1 % -> MDE 2.97 % > 1 %: gate
        ((0.0, -0.005, 0.005, 0.002, 0.01, 0.5, 0.5), "✗"),  # upper bound below 1 %
        ((0.012, -0.001, 0.025, 0.002, -0.01, 0.5, 0.5), "✗"),  # negative OOS
        ((0.015, 0.011, 0.019, 0.002, 0.01, 0.01, 0.01), "✓"),
        ((0.015, 0.011, 0.019, 0.002, 0.01, 0.2, 0.01), "≈"),
        ((0.006, -0.001, 0.013, 0.002, 0.01, 0.2, 0.5), "◯"),
    ],
)
def test_verdict_rule(args: tuple[float, ...], mark: str) -> None:
    assert sd.verdict(*args, size=0.01)[0] == mark
