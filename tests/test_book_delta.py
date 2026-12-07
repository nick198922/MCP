"""analytics/book_delta.py: analytic expectations and causality (IDEA-20261207-book-delta-multiday)."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

from tradedesk.analytics import book_delta as bd
from tradedesk.analytics.market_makers_depth import trailing_mean


def _snaps(rows: list[tuple[int, float, float]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(ts, bid, ask) -> ts / pct / notional columns at +-1 %."""
    ts = np.array([r[0] for r in rows for _ in (0, 1)])
    pct = np.array([p for _ in rows for p in (-1.0, 1.0)])
    val = np.array([v for r in rows for v in (r[1], r[2])])
    return ts, pct, val


def test_snapshot_quality_counts_hours_thin_snapshots_and_medians():
    q = bd.snapshot_quality(*_snaps([(0, 100.0, 100.0), (30, 300.0, 100.0), (3600, 100.0, 5.0)]))
    assert q["hours"] == 2
    assert q["n_thin"] == 1  # 5 < 0.1 x 100
    assert (q["bid_med"], q["ask_med"]) == (100.0, 100.0)
    assert q["imb_snap"] == pytest.approx((0.0 + 0.5 + 95 / 105) / 3)


def test_snapshot_quality_ignores_half_snapshots_and_empty_days():
    ts, pct, val = _snaps([(0, 100.0, 100.0), (30, 300.0, 100.0)])
    q = bd.snapshot_quality(ts[:-1], pct[:-1], val[:-1])  # the second snapshot has no ask row
    assert q["bid_med"] == 100.0 and q["imb_snap"] == 0.0
    empty = bd.snapshot_quality(np.empty(0), np.empty(0), np.empty(0))
    assert empty["hours"] == 0 and np.isnan(empty["imb_snap"])


def test_imbalance_values_and_missing():
    out = bd.imbalance(np.array([3.0, 1.0, 0.0, np.nan]), np.array([1.0, 3.0, 0.0, 1.0]))
    assert out[:2] == pytest.approx([0.5, -0.5])
    assert np.isnan(out[2:]).all()


def test_forward_and_past_returns_use_the_entry_open_and_do_not_overlap():
    o = np.array([100.0, 110.0, 121.0, 100.0, 50.0, 200.0])
    f = bd.forward_return(o, 3)
    assert f[0] == pytest.approx(50 / 110 - 1) and f[1] == pytest.approx(200 / 121 - 1)
    assert np.isnan(f[2:]).all()
    p = bd.past_return(o, 2)
    assert np.isnan(p[0]) and np.isnan(p[-1])
    assert p[1] == pytest.approx(0.21)  # days 0 and 1: open 0 -> open 2, where the trade of t = 1 is entered
    assert p[2] == pytest.approx(100 / 110 - 1)


def test_forward_sum_covers_the_holding_days():
    s = bd.forward_sum(np.array([1.0, 2.0, 4.0, 8.0]), 2)
    assert s[:2] == pytest.approx([6.0, 12.0]) and np.isnan(s[2:]).all()


def test_trailing_terciles_known_thresholds():
    x = np.concatenate([np.arange(1.0, 10.0), [9.5, 0.5, 5.0]])
    g = bd.trailing_terciles(x, window=9, min_count=9)
    assert np.isnan(g[:9]).all()
    assert list(g[9:]) == [1.0, -1.0, 0.0]


def test_signal_up_to_t_does_not_change_with_later_data():
    rng = np.random.default_rng(1)
    bid, ask = rng.uniform(50, 150, 400), rng.uniform(50, 150, 400)
    o = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, 400)))
    t = 300

    def run(b: np.ndarray, a: np.ndarray, p: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return bd.trailing_terciles(trailing_mean(bd.imbalance(b, a), 2, 2)), bd.past_return(p, 2)

    g0, p0 = run(bid, ask, o)
    b2, a2, o2 = bid.copy(), ask.copy(), o.copy()
    b2[t + 1 :] *= 7.0
    a2[t + 1 :] *= 0.1
    o2[t + 2 :] *= 3.0  # the open of t+1 is the entry price
    g1, p1 = run(b2, a2, o2)
    np.testing.assert_array_equal(g0[: t + 1], g1[: t + 1])
    np.testing.assert_array_equal(p0[: t + 1], p1[: t + 1])
    assert np.isfinite(g0[t])


def test_coefficient_recovers_the_signal_and_the_control_removes_a_mechanical_link():
    rng = np.random.default_rng(2)
    n = 3000
    r2 = rng.normal(0, 0.03, n)
    sig = -r2 + rng.normal(0, 0.03, n)  # the book leans against the move of the same days
    g = np.where(sig > np.quantile(sig, 2 / 3), 1.0, np.where(sig < np.quantile(sig, 1 / 3), -1.0, 0.0))
    noise = rng.normal(0, 0.005, n)
    mechanical = -0.5 * r2 + noise  # pure reversal: nothing from the book itself
    raw = bd.ols_coef(mechanical, bd.tercile_design(g, np.empty((n, 0))))
    ctl = bd.coef_ci(mechanical, bd.tercile_design(g, r2), n_boot=300)
    assert raw > 0.015
    assert ctl["lo"] < 0 < ctl["hi"] and abs(ctl["b"]) < 0.001
    real = bd.coef_ci(mechanical + 0.01 * (g == 1.0), bd.tercile_design(g, r2), n_boot=300)
    assert real["b"] == pytest.approx(0.01, abs=0.001)
    assert real["lo"] > 0


def test_difference_without_controls_is_the_difference_of_means():
    y = np.array([1.0, 3.0, 10.0, 20.0, 5.0])
    g = np.array([-1.0, -1.0, 1.0, 1.0, 0.0])
    assert bd.ols_coef(y, bd.tercile_design(g, np.empty((5, 0)))) == pytest.approx(13.0)


def test_interval_is_wider_for_overlapping_returns():
    rng = np.random.default_rng(3)
    e = rng.normal(0, 1, 2005)
    y = np.convolve(e, np.ones(5), "valid")  # 5-day overlapping sums
    g = np.repeat(rng.choice([-1.0, 1.0], 401), 5)[: y.size]
    X = bd.tercile_design(g, np.empty((y.size, 0)))
    hac = bd.coef_ci(y, X, n_boot=200)
    iid = bd.coef_ci(y, X, nw_lag=0, block=1, n_boot=200)
    assert hac["se"] > 1.5 * iid["se"]


@pytest.mark.parametrize(
    ("b", "lo", "hi", "oos", "p", "mark"),
    [
        (0.02, 0.005, 0.035, 0.01, 0.01, "✓"),
        (0.02, 0.005, 0.035, 0.01, 0.20, "≈"),
        (0.02, 0.005, 0.035, -0.001, 0.01, "✗"),
        (0.002, -0.004, 0.008, 0.01, 0.30, "✗"),
        (0.008, 0.001, 0.015, 0.01, 0.01, "≈"),
        (0.004, -0.010, 0.018, 0.01, 0.30, "◯"),
    ],
)
def test_registered_verdict_rule(b: float, lo: float, hi: float, oos: float, p: float, mark: str):
    assert bd.verdict({"b": b, "lo": lo, "hi": hi}, oos, p)[0] == mark


def test_daily_funding_assigns_midnight_settlement_to_the_day_before():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import verify_book_delta_multiday as v

    days = ["2026-01-01", "2026-01-02"]
    t0, h = v.day_ms(days[0]), 3_600_000
    # 00:00 of day 0 is paid by the position of the day before; 24:00 (with ms jitter) closes day 0
    rows = [{"timestamp": t0 + k * h + 3, "fundingRate": r} for k, r in ((0, 1.0), (8, 2.0), (16, 4.0), (24, 8.0), (32, 16.0), (72, 32.0))]
    assert v.daily_funding(rows, days) == pytest.approx([14.0, 16.0])
