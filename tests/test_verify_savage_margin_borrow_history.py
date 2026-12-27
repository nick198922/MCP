"""Synthetic end-to-end test of scripts/verify_savage_margin_borrow_history.py (design + metric path, no I/O)."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_savage_margin_borrow_history as v  # noqa: E402

D0 = 20_200


def _panel(boost: float, seed: int = 11) -> tuple[v.Panel, list[tuple[int, str]]]:
    """100 coins x 60 days; events: 2 coins a day on days 20..59 whose rate on D - 1 is multiplied by ``boost``."""
    rng = np.random.default_rng(seed)
    coins = [f"C{i:02d}" for i in range(100)]  # 20 per turnover quintile: two events of a day never run out
    rates = {c: {d: float(rng.uniform(0.0005, 0.002)) for d in range(D0, D0 + 60)} for c in coins}
    bars = {c: [{d: (float(rng.uniform(1e6, 1e8)), float(rng.normal(0, 0.05))) for d in range(D0, D0 + 60)}] for c in coins}
    events = []
    for d in range(D0 + 20, D0 + 60):
        for c in rng.choice(coins, size=2, replace=False):
            events.append((d, str(c)))
            rates[str(c)][d - 1] *= boost
    rates["BTC"] = dict(rates["C00"])  # excluded unit never enters the pool
    bars["BTC"] = bars["C00"]
    return v.Panel(rates, bars), sorted(events)


def test_design_counts_and_point_in_time_features():
    panel, events = _panel(1.0)
    sets, why = v.build_sets(panel, events, lag=1, k=5, use_bins=True, seed=v.SEED)
    assert len(sets) == len(events) == 80
    assert all(len(s["controls"]) == 5 for s in sets)
    assert all("BTC" not in s["controls"] for s in sets)
    dc = v.design_counts(sets, why, 40)
    assert dc["events_covered"] == 80 and dc["event_days"] == 40
    assert dc["features"]["ch7"]["events_scored"] == 80
    # no control is shared between two events of the same day
    by_day: dict[int, list[str]] = {}
    for s in sets:
        by_day.setdefault(s["day"], []).extend(s["controls"])
    assert all(len(cs) == len(set(cs)) for cs in by_day.values())


def test_metric_detects_boost_and_null_is_near_half():
    panel, events = _panel(4.0)
    sets, _ = v.build_sets(panel, events, lag=1, k=5, use_bins=True, seed=v.SEED)
    r = v.feature_block(sets, "level", n_boot=500, n_perm=200)
    assert r["auc"] > 0.9 and r["ci"][0] > 0.8
    assert r["perm_p"] < 0.01
    # lag 2 does not see the boosted D - 1 rows: level is noise there
    sets2, _ = v.build_sets(panel, events, lag=2, k=5, use_bins=True, seed=v.SEED)
    r2 = v.feature_block(sets2, "level", n_boot=500, n_perm=0)
    assert abs(r2["auc"] - 0.5) < 0.12
    pa = v.per_asset_block(r)
    assert "heterogeneity" in pa and "persistence" in pa


def test_run_metric_synthetic(monkeypatch, capsys):
    monkeypatch.setattr(v, "N_BOOT", 300)
    monkeypatch.setattr(v, "N_PERM", 100)
    panel, events = _panel(4.0)
    sets, _ = v.build_sets(panel, events, lag=v.LAG, k=v.K, use_bins=True, seed=v.SEED)
    out: dict = {}
    v.run_metric(panel, events, sets, out)
    assert out["gates"]["level"] is True and out["verdict"] == "✓"
    assert set(out["variants"]) == {"lag2", "K10", "no_turnover_bins", "first_half", "second_half", "without_top2_days"}
    assert "_u" not in out["primary"]["level"]
    assert "PRIMARY" in capsys.readouterr().out
