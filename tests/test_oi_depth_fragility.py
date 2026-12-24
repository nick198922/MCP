import math

import numpy as np
import pytest

from tradedesk.analytics.oi_depth_fragility import (
    DAY_MS,
    circular_block_indices,
    day_features,
    expanding_top_flag,
    fragility,
    fwl_spread,
    group_sides,
    mean_ci_wider,
    newey_west_se,
    oi_day_summary,
    parkinson_var,
    quintile_spread,
    residualize,
    true_range,
)
from tradedesk.analytics.oi_flush import SEMANTICS_SWITCH_MS


def _bars(n: int, seed: int = 1) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    h = c * (1 + rng.uniform(0.005, 0.03, n))
    lo = c * (1 - rng.uniform(0.005, 0.03, n))
    q = rng.uniform(1e6, 5e6, n)
    return h, lo, c, q


def test_parkinson_and_true_range_analytic():
    pv = parkinson_var(np.array([110.0, 1.0]), np.array([100.0, 0.0]))
    assert pv[0] == pytest.approx(math.log(1.1) ** 2 / (4 * math.log(2)))
    assert math.isnan(pv[1])
    tr = true_range(np.array([10.0, 12.0, 9.0]), np.array([8.0, 11.0, 7.0]), np.array([9.0, 11.5, 8.0]))
    assert tr.tolist() == pytest.approx([2.0, 3.0, 4.5])  # gap up from 9 to 12; then max(9, 11.5) - 7


def test_day_features_constant_bars():
    n = 40
    h, lo, c, q = np.full(n, 110.0), np.full(n, 100.0), np.full(n, 105.0), np.full(n, 2e6)
    f = day_features(h, lo, c, q, 35)
    lv = 0.5 * math.log(math.log(1.1) ** 2 / (4 * math.log(2)))
    assert f["lrv1"] == pytest.approx(lv) and f["lrv7"] == pytest.approx(lv) and f["lrv30"] == pytest.approx(lv)
    assert f["atr14"] == pytest.approx(10.0)
    assert f["lturn"] == pytest.approx(math.log(2e6))
    assert f["y1"] == pytest.approx(0.0)  # next range 10 / ATR 10
    assert f["y3"] == pytest.approx(math.log(10 / 30))
    g = day_features(h, lo, c, q, n - 1)
    assert math.isnan(g["y1"]) and math.isnan(g["y3"])  # no future bars
    assert math.isnan(day_features(h, lo, c, q, 5)["lrv30"])  # < 20 bars


def test_day_features_no_lookahead():
    h, lo, c, q = _bars(80)
    t = 50
    base = day_features(h, lo, c, q, t)
    h2, lo2, c2, q2 = h.copy(), lo.copy(), c.copy(), q.copy()
    h2[t + 1 :] *= 3
    lo2[t + 1 :] *= 0.5
    c2[t + 1 :] *= 2
    q2[t + 1 :] *= 10
    moved = day_features(h2, lo2, c2, q2, t)
    for k in ("lrv1", "lrv7", "lrv30", "atr14", "lturn"):
        assert moved[k] == pytest.approx(base[k])
    assert moved["y1"] != pytest.approx(base["y1"])


def test_oi_day_summary_semantics():
    d_old = SEMANTICS_SWITCH_MS - 10 * DAY_MS
    rows = [[d_old + i * 300_000, 10.0 + i, 1000.0 + i] for i in range(288)]
    s = oi_day_summary(rows, d_old)
    assert s["n_rows"] == 288 and s["oi_open"] == 1000.0 and s["oi_close"] == 1287.0
    assert s["close_lag_min"] == pytest.approx(5.0)  # last stamp 23:55 observed at 23:55
    d_new = SEMANTICS_SWITCH_MS + 10 * DAY_MS
    rows = [[d_new + i * 300_000, 10.0, 2000.0 + i] for i in range(288)]
    s = oi_day_summary(rows, d_new)
    assert s["oi_close"] == 2287.0 and s["close_lag_min"] == pytest.approx(0.0)  # 23:55 + 5 min = day end
    assert s["oi_min"] == 2000.0
    assert oi_day_summary([], d_new) is None
    assert oi_day_summary([[d_new, 1.0, 0.0]], d_new) is None


def test_oi_day_summary_reissued_file_lag():
    """A reissued file (2026-12) is observed at the stamp: with lag_ms=0 the last row 23:55 closes 5 min before the day
    end; the default keeps the first-version rule."""
    d_new = SEMANTICS_SWITCH_MS + 10 * DAY_MS
    rows = [[d_new + i * 300_000, 10.0, 2000.0 + i] for i in range(288)]
    assert oi_day_summary(rows, d_new)["close_lag_min"] == pytest.approx(0.0)
    s = oi_day_summary(rows, d_new, lag_ms=0)
    assert s["n_rows"] == 288 and s["oi_open"] == 2000.0 and s["oi_close"] == 2287.0
    assert s["close_lag_min"] == pytest.approx(5.0)


def test_oi_day_summary_ignores_rows_after_day_end():
    d = SEMANTICS_SWITCH_MS + DAY_MS
    rows = [[d + i * 300_000, 1.0, 100.0] for i in range(288)]
    base = oi_day_summary(rows, d)
    rows2 = rows + [[d + DAY_MS + 300_000, 1.0, 9e9]]  # observed after the day end
    assert oi_day_summary(rows2, d) == base


def test_fragility():
    assert fragility(math.e * 5, 5) == pytest.approx(1.0)
    assert math.isnan(fragility(0, 5)) and math.isnan(fragility(5, float("nan")))


def test_residualize_and_spreads():
    rng = np.random.default_rng(3)
    x = rng.normal(size=(500, 2))
    y = 1 + 2 * x[:, 0] - x[:, 1]
    assert np.allclose(residualize(y, x), 0, atol=1e-9)
    score = np.arange(100.0)
    v = np.where(score >= 80, 1.0, 0.0)
    assert quintile_spread(score, v) == pytest.approx(1.0)
    assert math.isnan(quintile_spread(score[:20], v[:20]))
    # y depends on the score only through a control -> no incremental spread
    ctl = rng.normal(size=400)
    s = ctl + 0.0 * rng.normal(size=400)
    y2 = 3 * ctl
    assert fwl_spread(s + 1e-3 * rng.normal(size=400), y2, ctl) == pytest.approx(0.0, abs=1e-6)
    # a direct effect survives
    s3 = rng.normal(size=400)
    y3 = 0.5 * s3 + ctl
    assert fwl_spread(s3, y3, ctl) > 0.5


def test_day_features_return_and_forward_vol():
    n = 40
    h, lo, c, q = np.full(n, 110.0), np.full(n, 100.0), np.full(n, 105.0), np.full(n, 2e6)
    c[31] = 105.0 * math.e
    f = day_features(h, lo, c, q, 30)
    assert f["r1"] == pytest.approx(1.0)
    assert f["rv3"] == pytest.approx(math.sqrt(365 * math.log(1.1) ** 2 / (4 * math.log(2))))
    assert math.isnan(day_features(h, lo, c, q, n - 2)["rv3"])  # needs t+1..t+3


def test_group_sides_and_terciles():
    s = np.arange(10.0)
    sides = group_sides(s, 5)
    assert sides.tolist() == [-1, -1, 0, 0, 0, 0, 0, 0, 1, 1]
    assert group_sides(np.array([np.nan, 1.0, 2.0, 3.0, 4.0, 5.0]), 5).tolist() == [0, -1, 0, 0, 0, 1]
    v = np.where(s >= 7, 1.0, 0.0)
    assert quintile_spread(s, v, min_n=5, groups=3) == pytest.approx(1.0)  # top 3 = 7, 8, 9


def test_circular_block_indices_shape_and_contiguity():
    idx = circular_block_indices(7, 3, 50, np.random.default_rng(0))
    assert idx.shape == (50, 7)
    assert idx.min() >= 0 and idx.max() <= 6
    # inside a block consecutive positions follow each other modulo n
    assert np.all((idx[:, 1] - idx[:, 0]) % 7 == 1) and np.all((idx[:, 2] - idx[:, 1]) % 7 == 1)


def test_mean_ci_wider_contains_mean_and_constant():
    rng = np.random.default_rng(5)
    x = 0.1 + rng.normal(0, 1, 400)
    r = mean_ci_wider(x, n_boot=500, seed=1)
    assert r["lo"] < r["mean"] < r["hi"]
    assert r["se"] >= r["se_nw"] and r["se"] == pytest.approx(1 / 20, rel=0.25)
    c = mean_ci_wider(np.full(20, 0.3), n_boot=100)
    assert c["mean"] == pytest.approx(0.3) and c["lo"] == pytest.approx(0.3) and c["hi"] == pytest.approx(0.3)


def test_expanding_top_flag_and_no_lookahead():
    x = np.arange(300.0)
    f = expanding_top_flag(x, min_hist=180)
    assert np.all(np.isnan(f[:180])) and np.all(f[180:] == 1.0)  # rising series: always above the past quantile
    y = np.concatenate([np.arange(200.0), [10.0]])
    assert expanding_top_flag(y, min_hist=180)[-1] == 0.0
    z = np.random.default_rng(2).normal(size=400)
    base = expanding_top_flag(z, min_hist=100)
    z2 = z.copy()
    z2[300:] += 50  # data after t = 299 change
    assert np.array_equal(expanding_top_flag(z2, min_hist=100)[:300], base[:300], equal_nan=True)


def test_newey_west_iid_and_constant():
    x = np.array([1.0, -1.0] * 50)
    assert newey_west_se(x, 0) == pytest.approx(1.0 / math.sqrt(100))
    assert newey_west_se(np.ones(10), 3) == pytest.approx(0.0)
    assert math.isnan(newey_west_se(np.array([1.0]), 2))
