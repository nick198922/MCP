"""Book walls item 2 (IDEA-20261114-book-walls): event definitions, controls, sweeps and power (analytic cases)."""

from __future__ import annotations

import math

import pytest

from tradedesk.analytics import book_walls_p2 as p2

M = p2.MINUTE_MS
D = p2.DAY_MS


def wall(**kw):
    base = {
        "id": 1,
        "venue": "binanceusdm",
        "symbol": "BTCUSDT",
        "side": "bid",
        "price": 100.0,
        "open_ms": 0,
        "close_ms": 1,
        "size_open": 30.0,
        "size_max": 30.0,
        "size_end": 0.0,
        "threshold": 25.0,
        "dist_open": 0.002,
        "dist_min": 0.0005,
        "dist_close": 0.0005,
        "mid_close": 100.05,
        "traded": 0.0,
        "reason": "pulled_near",
        "gaps": 0,
    }
    return base | kw


def test_dedup_exact_keeps_lowest_id():
    rows = [wall(id=5), wall(id=2), wall(id=3, price=101.0)]
    kept, groups, extra = p2.dedup_exact(rows)
    assert (groups, extra) == (1, 1)
    assert sorted(r["id"] for r in kept) == [2, 3]


def test_h1_group_split_by_dist_open():
    assert p2.h1_group(wall(dist_open=0.0005)) == "born"
    assert p2.h1_group(wall(dist_open=p2.NEAR_DIST)) == "born"
    assert p2.h1_group(wall(dist_open=0.002)) == "approached"
    assert p2.h1_group(wall(side="ask", dist_open=0.0005)) == "ask_born"
    assert p2.h1_group(wall(reason="consumed")) is None


def test_entry_minute_is_strictly_after_close():
    assert p2.entry_minute_ms(10 * M) == 11 * M
    assert p2.entry_minute_ms(10 * M + 59_999) == 11 * M


def test_nonoverlap_greedy():
    assert p2.nonoverlap([31, 0, 10, 15], 15) == [1, 3, 0]


def test_tod_close_wraps_midnight():
    assert p2.tod_close(23 * 60 * M + 50 * M, D + 10 * M, 30)
    assert not p2.tod_close(12 * 60 * M, 13 * 60 * M, 30)


def test_control_minutes_rules():
    t = 5 * D + 600 * M
    cands = [t + 10 * M, 3 * D + 600 * M, 3 * D + 640 * M, 2 * D + 610 * M, 1 * D + 620 * M]
    by = p2.by_minute_of_day(cands)
    ev = sorted([t, 2 * D + 600 * M])  # an event 10 min before the day-2 candidate
    got = sorted(p2.control_minutes(t, 60, by, ev))
    # same day dropped; 640 min is 40 min off the time of day; day 2 is within the 15-min exclusion
    assert got == [1 * D + 620 * M, 3 * D + 600 * M]
    # exclusion = horizon (60 min) still keeps day 1 (no event near it)
    assert sorted(p2.control_minutes(t, 60, by, ev, excl_min=None)) == [1 * D + 620 * M, 3 * D + 600 * M]
    bins = {1 * D + 620 * M: 0, 3 * D + 600 * M: 2}
    assert p2.control_minutes(t, 60, by, ev, dd_bin=2, bins=bins) == [3 * D + 600 * M]


def test_drawdown_and_forward_return():
    mids = {i * M: 100.0 + i for i in range(31)} | {i * M: 130.0 - (i - 30) for i in range(31, 61)}
    assert p2.drawdown_60(mids, 60 * M) == pytest.approx(100.0 / 130.0 - 1.0)
    assert p2.drawdown_60({0: 1.0}, 60 * M) is None
    assert p2.fwd_return(mids, 0, 15) == pytest.approx(0.15)
    assert p2.fwd_return(mids, 0, 1000) is None


def test_drawdown_ignores_later_minutes():
    mids = {i * M: 100.0 for i in range(61)}
    a = p2.drawdown_60(mids, 60 * M)
    mids |= {i * M: 50.0 + i for i in range(61, 200)}
    assert p2.drawdown_60(mids, 60 * M) == a == 0.0


def test_quantile_bins():
    edges = p2.quantile_edges(list(range(10)), 5)
    assert edges == [2, 4, 6, 8]
    assert [p2.bin_of(x, edges) for x in (0, 2, 9)] == [0, 1, 4]


def bars_from(lows, highs=None, closes=None):
    out = []
    for i, lo in enumerate(lows):
        hi = (highs or [lo + 2.0] * len(lows))[i]
        cl = (closes or [lo + 1.0] * len(lows))[i]
        out.append({"ts": i * p2.BAR_MS, "open": cl, "high": hi, "low": lo, "close": cl})
    return out


def test_sweep_long_and_break():
    # swing low 95 at idx 3 (known from idx 7); idx 9 trades to 94 and closes 96 -> long sweep
    lows = [99, 98, 97, 95, 97, 98, 99, 99, 99, 94, 99, 99]
    closes = [x + 1.0 for x in lows]
    closes[9] = 96.0
    sw = [s for s in p2.sweeps(bars_from(lows, closes=closes)) if s["dir"] == "long"]
    assert sw == [{"idx": 9, "ts": 9 * p2.BAR_MS, "dir": "long", "level": 95.0, "extreme": 94.0, "entry": 96.0}]
    closes[9] = 94.5  # closes below the level: a break, no setup
    assert not [s for s in p2.sweeps(bars_from(lows, closes=closes)) if s["dir"] == "long"]


def test_sweeps_before_t_do_not_change_with_later_bars():
    lows = [99, 98, 97, 95, 97, 98, 99, 99, 99, 94, 99, 99, 98, 97, 96, 97, 98, 99]
    closes = [x + 1.0 for x in lows]
    closes[9] = 96.0
    a = p2.sweeps(bars_from(lows, closes=closes))
    lows2 = lows[:12] + [50, 60, 40, 70, 30, 80]
    closes2 = closes[:12] + [51, 61, 41, 71, 31, 81]
    b = p2.sweeps(bars_from(lows2, closes=closes2))
    assert [s for s in a if s["idx"] < 12] == [s for s in b if s["idx"] < 12]


def test_risk_bounds():
    assert p2.risk_ok({"entry": 100.0, "extreme": 99.0})
    assert not p2.risk_ok({"entry": 100.0, "extreme": 99.99})
    assert not p2.risk_ok({"entry": 100.0, "extreme": 97.0})


SW = {"ts": 100 * M, "dir": "long", "level": 100.0, "extreme": 99.5, "entry": 100.2}
T0, T1 = 100 * M, 100 * M + p2.BAR_MS


def test_classify_sweep():
    assert p2.classify_sweep(SW, []) == "control"
    consumed = wall(price=99.8, open_ms=T0 - M, close_ms=T0 + 2 * M, reason="consumed")
    assert p2.classify_sweep(SW, [consumed]) == "absorbed"
    long_lived = wall(price=99.8, open_ms=T1 - p2.LONG_LIFE_MS, close_ms=T1 + 10 * M, reason="withdrawn")
    assert p2.classify_sweep(SW, [long_lived]) == "absorbed"
    pulled = wall(price=99.8, open_ms=T1 - 30 * M, close_ms=T0 + M, reason="pulled_near")
    assert p2.classify_sweep(SW, [pulled]) == "spoof"
    young = wall(price=99.8, open_ms=T0, close_ms=T1 + 10 * M, reason="consumed")
    assert p2.classify_sweep(SW, [young]) == "other"  # its later consumption is not known at the bar close
    old = wall(price=99.8, open_ms=0, close_ms=T0 - p2.PRE_MS - 1, reason="withdrawn")
    assert p2.classify_sweep(SW, [old]) == "control"
    ask = wall(side="ask", price=99.8, open_ms=T0 - M, close_ms=T0 + M, reason="consumed")
    assert p2.classify_sweep(SW, [ask]) == "control"
    outside = wall(price=98.0, open_ms=T0 - M, close_ms=T0 + M, reason="consumed")
    assert p2.classify_sweep(SW, [outside]) == "control"


def test_classify_uses_nothing_after_bar_close():
    a = wall(price=99.8, open_ms=T0, close_ms=T1 + 10 * M, reason="consumed")
    b = a | {"reason": "pulled_near", "close_ms": T1 + 50 * M}
    assert p2.classify_sweep(SW, [a]) == p2.classify_sweep(SW, [b])


def test_classify_short_mirror():
    sw = {"ts": T0, "dir": "short", "level": 100.0, "extreme": 100.5, "entry": 99.8}
    w = wall(side="ask", price=100.3, open_ms=T0 - M, close_ms=T0 + M, reason="consumed")
    assert p2.classify_sweep(sw, [w]) == "absorbed"


def test_covered_rows_and_gaps():
    minutes = {t for t in range(0, 900, 60)}
    assert p2.covered(minutes, {120: 1}, 0, 600_000)
    assert not p2.covered(minutes, {120: 1}, 0, 600_000, allow_gaps=False)
    assert not p2.covered(minutes - {300}, {}, 0, 600_000)


def test_costs_and_power():
    assert p2.side_cost("binanceusdm", 0.0002) == pytest.approx(0.00065)
    assert p2.side_cost("binance", None) == pytest.approx(0.001)
    assert p2.cost_in_r(100.0, 99.0, 0.0011) == pytest.approx(0.11)
    assert p2.z_one_sided(0.05) == pytest.approx(1.6449, abs=1e-4)
    assert p2.mde(1.0) == pytest.approx(1.6449 + 0.8416, abs=1e-3)
    assert p2.n_for_mde(1.3, 0.3) == 117
    assert p2.horizon_sd(0.5, 365 * 1440) == pytest.approx(0.5)
    assert p2.horizon_sd(0.5, 15) == pytest.approx(0.5 * math.sqrt(15 / 525600))


def test_windows():
    assert p2.START_OF[("binance", "ETHUSDT")] - p2.REGIME_START == D
    assert (p2.EVENT_END - p2.REGIME_START) / D == pytest.approx(28 + (12 * 60 + 39) / 1440)
