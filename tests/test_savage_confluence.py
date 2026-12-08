import math

import numpy as np
import pytest

from tradedesk.analytics import savage_confluence as sc

M5 = sc.BAR_MS
DAY = sc.DAY_MS


def test_taker_shift_analytic():
    t = np.arange(0, 12 * M5, M5)  # block = bars 0..5, impulse = bars 6..8
    q = np.full(t.size, 100.0)
    tq = np.where(t < 6 * M5, 50.0, 30.0)
    assert sc.taker_shift(t, q, tq, 0, 6 * M5, 9 * M5, asof=10 * M5) == pytest.approx(0.30 - 0.50)


def test_taker_shift_ignores_bars_after_impulse_and_rejects_lookahead():
    t = np.arange(0, 12 * M5, M5)
    q = np.full(t.size, 100.0)
    tq = np.full(t.size, 50.0)
    base = sc.taker_shift(t, q, tq, 0, 6 * M5, 9 * M5, asof=9 * M5)
    tq2 = tq.copy()
    tq2[9:] = 99.0  # bars at or after the entry change
    assert sc.taker_shift(t, q, tq2, 0, 6 * M5, 9 * M5, asof=9 * M5) == base == 0.0
    with pytest.raises(ValueError):
        sc.taker_shift(t, q, tq, 0, 6 * M5, 10 * M5, asof=9 * M5)


def test_ask_dominance_buckets_valid_and_thin_snapshots():
    day0 = 1_700_006_400_000  # a UTC midnight
    s = day0 // 1000
    ts = [s, s, s + 30, s + 30, s + 300, s + 300, s + 330, s + 330, s + 330]
    pct = [-1, 1, -1, 1, -1, 1, -1, 1, 1]
    val = [100.0, 300.0, 300.0, 100.0, 100.0, 5.0, 100.0, 100.0, 100.0]
    n, m = sc.ask_dominance_buckets(np.array(ts), np.array(pct, float), np.array(val), day0)
    assert n.size == 288
    assert n[0] == 2 and m[0] == pytest.approx((0.5 + -0.5) / 2)
    assert n[1] == 0 and math.isnan(m[1])  # one thin snapshot, one with two ask rows: both dropped


def _series(t_end: int, n_days: int, ref_vals, x_val):
    known, vals = [], []
    for d in range(n_days, 0, -1):
        for j in range(12):
            known.append(t_end - d * DAY - 3_600_000 + j * M5)
            vals.append(ref_vals[d - 1])
    for j in range(12):
        known.append(t_end - 3_600_000 + j * M5)
        vals.append(x_val)
    return np.array(known), np.array(vals, float)


def test_window_z_analytic():
    t = 100 * DAY
    refs = [float(i % 2) for i in range(30)]  # 0, 1, 0, 1 ...: mean 0.5
    known, vals = _series(t, 30, refs, 2.0)
    sd = float(np.std(refs, ddof=1))
    z = sc.window_z(known, vals, np.ones(vals.size), t)
    assert z == pytest.approx((2.0 - 0.5) / sd)


def test_window_z_needs_coverage_and_ignores_future():
    t = 100 * DAY
    known, vals = _series(t, 30, [float(i % 3) for i in range(30)], 1.7)
    w = np.ones(vals.size)
    base = sc.window_z(known, vals, w, t)
    k2 = np.concatenate([known, t + np.arange(0, 50) * M5])
    v2 = np.concatenate([vals, np.full(50, 1e6)])
    assert sc.window_z(k2, v2, np.ones(v2.size), t) == pytest.approx(base)
    assert math.isnan(sc.window_z(known[:-5], vals[:-5], w[:-5], t))  # 7 of 12 points in the entry window
    assert math.isnan(sc.window_z(known, vals, w, t, min_ref=31))


def test_level_z_analytic_and_point_in_time():
    t = 40 * DAY
    known = np.arange(t - 30 * DAY, t, M5)
    vals = np.where(np.arange(known.size) % 2 == 0, 1.0, 3.0)
    vals[-1] = 3.0
    r = vals
    expect = (3.0 - r.mean()) / r.std(ddof=1)
    assert sc.level_z(known, vals, t) == pytest.approx(expect)
    k2 = np.concatenate([known, [t, t + M5]])
    v2 = np.concatenate([vals, [100.0, 100.0]])
    assert sc.level_z(k2, v2, t) == pytest.approx(expect)  # a row observed AT t is not known before t
    assert math.isnan(sc.level_z(known[:-4], vals[:-4], t))  # last row 25 min old > 15 min
    assert math.isnan(sc.level_z(known, vals, t, min_n=known.size + 1))


def test_align_signs():
    # short (-1): weaker buys (F1 < 0), asks dominate (F2 > 0), crowd long (F3 > 0) are all in favour
    assert sc.align(-1, -0.1, 1.0, 2.0) == (0.1, 1.0, 2.0)
    assert sc.align(1, 0.1, -1.0, -2.0) == (0.1, 1.0, 2.0)
    with pytest.raises(ValueError):
        sc.align(0, 0, 0, 0)


def test_score_mean_of_scaled():
    a = np.array([[1.0, 2.0, 3.0], [0.0, np.nan, 1.0]])
    s = sc.score(a, [1.0, 2.0, 3.0])
    assert s[0] == pytest.approx(1.0) and math.isnan(s[1])
    with pytest.raises(ValueError):
        sc.score(a, [1.0, 0.0, 1.0])


def test_expanding_top_point_in_time():
    t = [1, 2, 3, 4, 4, 5]
    x = [1.0, 2.0, 3.0, 10.0, 0.0, 2.5]
    out = sc.expanding_top(t, x, min_prior=3)
    assert np.isnan(out[:3]).all()
    assert out[3] == 1.0 and out[4] == 0.0  # cut-off from times 1..3 only, the same-time trade is not used
    assert out[5] == 0.0  # q 2/3 of [1, 2, 3, 10, 0] is 2.67 > 2.5
    x2 = x[:-1] + [99.0]
    assert np.array_equal(sc.expanding_top(t, x2, min_prior=3)[:5], out[:5], equal_nan=True)


def test_ols_bootstrap_exact_line():
    x = np.arange(20, dtype=float)
    y = 1.0 + 2.0 * x
    X = np.column_stack([np.ones(x.size), x])
    r = sc.cluster_bootstrap_coef(y, X, [i // 2 for i in range(20)], n_boot=200)
    assert r["b"] == pytest.approx(2.0) and r["lo"] == pytest.approx(2.0) and r["hi"] == pytest.approx(2.0)
    assert r["p"] == pytest.approx(1 / 201)


def test_vif_and_mde():
    x = np.array([1.0, -1.0, 1.0, -1.0])
    c = np.array([1.0, 1.0, -1.0, -1.0])
    assert sc.vif(x, c) == pytest.approx(1.0)
    y = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    c2 = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 7.0])
    r2 = np.corrcoef(y, c2)[0, 1] ** 2
    assert sc.vif(y, c2) == pytest.approx(1 / (1 - r2))
    assert sc.mde_slope(100, 1.0) == pytest.approx(0.28)
    assert sc.mde_slope(100, 1.0, deff=4.0, vif_x=1.0) == pytest.approx(0.56)
