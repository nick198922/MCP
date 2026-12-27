"""Tests for analytics/savage_margin_borrow.py (card IDEA-20261227-savage-margin-shorts, item 2).

Synthetic analytic benchmarks only: no private CoinGlass data in the tests."""

from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np
import pytest

from tradedesk.analytics import savage_margin_borrow as smb

D = 20_000  # an arbitrary UTC day number


def test_daily_rate_map_percent_to_fraction_and_days():
    rows = [
        {"time": D * smb.DAY_MS, "interest_rate": 0.15},
        {"time": (D + 1) * smb.DAY_MS, "interest_rate": None},
        {"time": (D + 2) * smb.DAY_MS, "interest_rate": -1},
        {"time": None, "interest_rate": 0.2},
    ]
    assert smb.daily_rate_map(rows) == {D: pytest.approx(0.0015)}


def test_borrow_features_analytic_values():
    rates = {D - 1: 0.002, D - 2: 0.001, D - 8: 0.004, D: 99.0}
    f = smb.borrow_features(rates, D, lag=1)
    assert f["level"] == pytest.approx(0.002)
    assert f["ch1"] == pytest.approx(math.log(2.0))
    assert f["ch7"] == pytest.approx(math.log(0.5))


def test_borrow_features_missing_day_is_none_no_forward_fill():
    rates = {D - 1: 0.002, D - 3: 0.001}
    f = smb.borrow_features(rates, D)
    assert f["level"] == pytest.approx(0.002)
    assert f["ch1"] is None and f["ch7"] is None
    assert smb.borrow_features({D - 2: 0.002}, D)["level"] is None


def test_borrow_features_zero_rate_has_no_log_change():
    f = smb.borrow_features({D - 1: 0.0, D - 2: 0.001}, D)
    assert f["level"] == 0.0 and f["ch1"] is None


def test_borrow_features_point_in_time():
    """Rows from day D - lag + 1 on (the event day and later) never change the features."""
    base = {d: 0.001 * (1 + (d % 7)) for d in range(D - 30, D)}
    for lag in (1, 2):
        f0 = smb.borrow_features(base, D, lag=lag)
        later = dict(base)
        for d in range(D - lag + 1, D + 30):
            later[d] = 5.0 + d
        assert smb.borrow_features(later, D, lag=lag) == f0
    with pytest.raises(ValueError):
        smb.borrow_features(base, D, lag=0)


def test_quantile_bins_equal_counts():
    vals = {f"C{i:02d}": float(i) for i in range(10)}
    b = smb.quantile_bins(vals, 5)
    assert [b[f"C{i:02d}"] for i in range(10)] == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4]


def test_match_controls_same_bin_nearest_return_without_replacement():
    # Two turnover bins (n_bins 2): low C1..C4 + E1, high H1..H4 + E2.
    units = {
        "E1": (1.0, 0.10),
        "C1": (1.1, 0.11),
        "C2": (1.2, 0.30),
        "C3": (0.9, 0.09),
        "C4": (0.8, -0.5),
        "E2": (9.0, -0.2),
        "H1": (9.1, -0.21),
        "H2": (9.2, 0.0),
        "H3": (8.9, -0.25),
        "H4": (8.8, 0.10),
    }
    m = smb.match_controls(["E1", "E2", "ZZ"], units, k=2, rng=np.random.default_rng(1), n_bins=2)
    assert sorted(m["E1"]) == ["C1", "C3"]
    assert sorted(m["E2"]) == ["H1", "H3"]
    assert m["ZZ"] == []
    # without bins the nearest-by-return set of E1 may cross bins; no control is shared between events
    m2 = smb.match_controls(["E1", "E2"], units, k=4, rng=np.random.default_rng(1), use_bins=False)
    assert not set(m2["E1"]) & set(m2["E2"])
    assert "E1" not in m2["E2"] and "E2" not in m2["E1"]


def test_match_controls_seeded_reproducible():
    rng_units = np.random.default_rng(5)
    units = {f"C{i}": (float(rng_units.normal()), float(rng_units.normal())) for i in range(60)}
    ev = ["C1", "C7", "C30"]
    a = smb.match_controls(ev, units, k=5, rng=np.random.default_rng(20261227))
    b = smb.match_controls(ev, units, k=5, rng=np.random.default_rng(20261227))
    assert a == b
    assert all(len(v) == 5 for v in a.values())


def test_set_u_ties_and_missing():
    assert smb.set_u(1.0, [0.0, 1.0, 2.0, None]) == pytest.approx(0.5)
    assert smb.set_u(3.0, [0.0, 1.0]) == 1.0
    assert smb.set_u(None, [0.0]) is None
    assert smb.set_u(1.0, [None]) is None


def test_null_se_analytic():
    assert smb.null_se([1] * 100) == pytest.approx(0.5 / 10)
    assert smb.null_se([5] * 300) == pytest.approx(math.sqrt(7 / 60 / 300))
    assert smb.null_se([0]) is None


def test_mde_auc_bonferroni_three():
    z = NormalDist().inv_cdf(1 - 0.05 / 6) + NormalDist().inv_cdf(0.8)
    assert smb.mde_auc(0.02, m_tests=3) == pytest.approx(z * 0.02)
    assert smb.z_gate(1) == pytest.approx(1.959964, abs=1e-5)


def test_matched_auc_binormal_benchmark():
    """Event ~ N(d, 1), controls ~ N(0, 1): AUC = Phi(d / sqrt 2)."""
    rng = np.random.default_rng(7)
    d, n, k = 1.0, 3000, 5
    us = [smb.set_u(float(rng.normal(d)), list(rng.normal(size=k))) for _ in range(n)]
    expected = NormalDist().cdf(d / math.sqrt(2))
    assert smb.matched_auc(us) == pytest.approx(expected, abs=0.015)
    assert smb.matched_auc([]) is None


def test_permutation_p_separated_and_null():
    rng = np.random.default_rng(3)
    sep = [(10.0 + float(rng.random()), list(rng.random(4))) for _ in range(40)]
    auc_sep = smb.matched_auc([smb.set_u(e, cs) for e, cs in sep])
    assert auc_sep == 1.0
    assert smb.permutation_p(sep, auc_sep, n_perm=500) == pytest.approx(1 / 501)
    null = [(float(rng.normal()), list(rng.normal(size=4))) for _ in range(200)]
    auc_null = smb.matched_auc([smb.set_u(e, cs) for e, cs in null])
    assert smb.permutation_p(null, auc_null, n_perm=500) > 0.01
    assert smb.permutation_p([], 0.5) is None


def test_feature_and_overall_verdict():
    assert smb.feature_verdict(0.70, (0.60, 0.80))
    assert not smb.feature_verdict(0.70, (0.55, 0.80))
    assert not smb.feature_verdict(0.64, (0.60, 0.70))
    ok = {"level": {"auc": 0.70, "ci": (0.60, 0.80)}, "ch1": {"auc": 0.5, "ci": (0.4, 0.6)}}
    assert smb.overall_verdict(ok, mde=None) == "✓"
    low = {f: {"auc": 0.55, "ci": (0.50, 0.60)} for f in smb.FEATURES}
    assert smb.overall_verdict(low, mde=0.08) == "✗"
    assert smb.overall_verdict(low, mde=0.20) == "◯"
    mid = {"level": {"auc": 0.62, "ci": (0.52, 0.72)}, "ch1": {"auc": 0.5, "ci": (0.4, 0.6)}}
    assert smb.overall_verdict(mid, mde=0.10) == "≈"
    wide = {"level": {"auc": 0.62, "ci": (0.48, 0.76)}}
    assert smb.overall_verdict(wide, mde=0.10) == "◯"


def test_score_sets_drops_unscored():
    scores = {"E": 1.0, "A": 0.5, "B": None, "F": None, "G": 0.2}
    out = smb.score_sets({"E": ["A", "B"], "F": ["G"], "H": []}, scores.get)
    assert out == [("E", 1.0, [0.5])]


def test_excluded_has_majors_and_stables():
    assert {"BTC", "ETH", "USDC", "FDUSD", "WBTC"} <= smb.EXCLUDED
