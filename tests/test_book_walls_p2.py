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


# ---- outcome stage --------------------------------------------------------------------------------------------------


def _flat_mids(days: int, value: float = 100.0) -> dict[int, float]:
    return {t: value for t in range(0, days * D, M)}


def test_h1_outcomes_excess_and_net_short():
    mids = _flat_mids(10)
    t = 5 * D + 600 * M
    mids[t + 60 * M] = 99.0  # event: -1 % over 60 min; every control minute: 0
    spreads = {t: 0.0002, t + 60 * M: 0.0002}
    cands = p2.control_candidates(mids, 0, 10 * D - 60 * M, 60)
    rows, drops = p2.h1_outcomes([t], "binanceusdm", 60, mids, spreads, cands, [t], None)
    assert drops == {"no_price": 0, "no_bin": 0, "few_controls": 0}
    (r,) = rows
    assert r["r"] == pytest.approx(-0.01)
    assert r["ctrl"] == pytest.approx(0.0)
    assert r["excess"] == pytest.approx(-0.01)
    assert r["short_net"] == pytest.approx(0.01 - 2 * 0.00065)
    # 9 other days x 61 minutes of day (+-30 min); the event's own day is never a control
    assert r["n_ctrl"] == 9 * 61
    assert r["day"] == 5


def test_h1_outcomes_drops_and_nonoverlap():
    mids = _flat_mids(10)
    t = 5 * D + 600 * M
    del mids[t + 3 * M + 15 * M]
    cands = p2.control_candidates(mids, 0, 10 * D, 15)
    entries = [t, t + 3 * M, t + 10 * M, t + 20 * M]  # t+3: no exit price; t+10 overlaps t; t+20 kept
    rows, drops = p2.h1_outcomes(entries, "binance", 15, mids, {}, cands, sorted(entries), None)
    assert drops["no_price"] == 1
    assert [r["t"] for r in rows] == [t, t + 20 * M]
    assert rows[0]["short_net"] == pytest.approx(-2 * 0.001)  # no spread rows: fee only
    # no other-day minute in the event's drawdown bin -> fewer than 5 controls
    bins = {c: 0 for c in mids}
    bins[t] = 1
    rows, drops = p2.h1_outcomes([t], "binance", 15, mids, {}, cands, [t], bins)
    assert rows == [] and drops["few_controls"] == 1
    rows, drops = p2.h1_outcomes([t], "binance", 15, mids, {}, cands, [t], {})
    assert rows == [] and drops["no_bin"] == 1


def test_h1_outcome_of_an_event_ignores_prices_after_its_exit_on_its_day():
    mids = _flat_mids(10)
    t = 5 * D + 600 * M
    cands = p2.control_candidates(mids, 0, 10 * D - 60 * M, 60)
    a, _ = p2.h1_outcomes([t], "binance", 60, mids, {}, cands, [t], None)
    mids2 = dict(mids)
    for k in range(t + 61 * M, t + 61 * M + 30 * M, M):
        mids2[k] = 50.0  # the event's own day after its exit: no control minute there (same day), event exit before
    b, _ = p2.h1_outcomes([t], "binance", 60, mids2, {}, cands, [t], None)
    assert a[0]["r"] == b[0]["r"] and a[0]["ctrl"] == b[0]["ctrl"]


def test_dd_bins_quintiles():
    mids = {i * M: 100.0 - i for i in range(100)}  # falling: drawdown grows with t
    bins, edges = p2.dd_bins(mids, 50 * M, 100 * M)
    assert len(edges) == 4
    assert bins[50 * M] == 4 and bins[99 * M] == 0  # least negative drawdown -> top bin
    assert set(bins.values()) == {0, 1, 2, 3, 4}


def test_grid_returns_sd_and_pooled_se():
    mids = {0: 100.0, 15 * M: 101.0, 30 * M: 99.99}
    assert p2.grid_returns(mids, 0, 30 * M, 15) == pytest.approx([0.01, -0.01])
    assert p2.sample_sd([1.0, 3.0]) == pytest.approx(math.sqrt(2.0))
    assert math.isnan(p2.sample_sd([1.0]))
    assert p2.pooled_se([(4, 0.02), (16, 0.01)]) == pytest.approx(math.sqrt(0.0032) / 20)
    assert p2.pooled_se([]) == math.inf


def test_stratified_delta_analytic():
    v = [1.0, 3.0, 0.0, 1.0, 1.0, 1.0, 1.0]
    t = [True, True, False, True, False, False, False]
    s = ["A", "A", "A", "B", "B", "B", "B"]
    # A: w = 2/3, d = 2; B: w = 3/4, d = 0 -> (4/3) / (17/12) = 16/17
    assert p2.stratified_delta(v, t, s) == pytest.approx(16 / 17)
    assert math.isnan(p2.stratified_delta([1.0], [True], ["A"]))


def test_stratified_delta_boot_degenerate_and_ci_contains_estimate():
    v, t, s, d = [], [], [], []
    for day in range(6):
        v += [1.0, 0.0]
        t += [True, False]
        s += ["A", "A"]
        d += [day, day]
    b = p2.stratified_delta_boot(v, t, s, d, n_boot=500)
    assert b.size == 500 and float(b.min()) == pytest.approx(1.0) and float(b.max()) == pytest.approx(1.0)
    assert p2.stratified_delta_boot([1.0, 0.0], [True, False], ["A", "A"], [0, 0]).size == 0


def test_permutation_sd_delta_zero_cases():
    v = [1.0, 1.0, 1.0, 1.0]
    t = [True, False, True, False]
    s = ["A"] * 4
    assert p2.permutation_sd_delta(v, t, s, [0, 0, 1, 1], n_perm=200) == pytest.approx(0.0)
    # labels cannot move: each cell holds one group only
    v2 = [2.0, 0.0, 2.0, 0.0]
    assert p2.permutation_sd_delta(v2, t, s, [0, 1, 2, 3], n_perm=200) == pytest.approx(0.0)
    # a mixed cell -> positive spread
    assert p2.permutation_sd_delta(v2, t, s, [0, 0, 0, 0], n_perm=500) > 0.5


def _bar(ts, o, h, lo, c):
    return {"ts": ts, "open": o, "high": h, "low": lo, "close": c}


def test_h2_trade_target_stop_first_and_cost():
    sw = {"idx": 0, "dir": "long", "entry": 100.0, "extreme": 99.0, "ts": 0, "level": 99.5}
    bars = [_bar(0, 99.8, 100.1, 98.9, 100.0), _bar(1, 100.0, 102.1, 99.5, 102.0)]
    got = p2.h2_trade(bars, sw, cost_side=0.001)
    assert got["outcome"] == "target" and got["r"] == pytest.approx(2.0)
    assert got["net"] == pytest.approx(2.0 - 0.2)
    both = [bars[0], _bar(1, 100.0, 102.5, 98.5, 101.0)]
    assert p2.h2_trade(both, sw)["r"] == pytest.approx(-1.0)  # stop first when both in one bar
    assert p2.h2_trade(bars[:1], sw) is None
    # later bars do not change a trade that exited earlier (no look-ahead)
    more = [*bars, _bar(2, 102.0, 150.0, 50.0, 60.0)]
    assert p2.h2_trade(more, sw, cost_side=0.001) == got


def test_absorbed_kind_and_future_reason_blind():
    c = wall(price=99.8, open_ms=T0 - M, close_ms=T0 + 2 * M, reason="consumed")
    lg = wall(price=99.8, open_ms=T1 - 20 * M, close_ms=T1 + 30 * M, reason="withdrawn")
    assert p2.absorbed_kind(SW, [c]) == "consumed"
    assert p2.absorbed_kind(SW, [lg]) == "long"
    assert p2.absorbed_kind(SW, [c, lg]) == "both"
    assert p2.absorbed_kind(SW, [wall(price=99.8, open_ms=T0, close_ms=T0 + M, reason="withdrawn")]) is None
    # the eventual reason of a wall still open at t1 is not used
    assert p2.absorbed_kind(SW, [lg | {"reason": "consumed"}]) == "long"
    assert p2.classify_sweep(SW, [lg], tol=0.0002) == p2.classify_sweep(SW, [lg | {"reason": "pulled_near"}], tol=0.0002)


def test_h1_family_verdict_rules():
    ok = {"gate": True, "n": 100, "days": 20, "p_holm": 0.01, "net_lo": 0.0001, "halves": True}
    assert p2.h1_family_verdict([ok]) == "✓"
    assert p2.h1_family_verdict([ok | {"net_lo": -0.001}]) == "≈"
    assert p2.h1_family_verdict([ok | {"halves": False}]) == "≈"
    assert p2.h1_family_verdict([ok | {"p_holm": 0.2}]) == "✗"
    assert p2.h1_family_verdict([ok | {"gate": False}]) == "◯"
    assert p2.h1_family_verdict([ok | {"n": 29}]) == "◯"
    assert p2.h1_family_verdict([ok | {"days": 13}]) == "◯"
    # a horizon outside the gate does not vote: one gated non-significant horizon -> ✗
    assert p2.h1_family_verdict([ok | {"gate": False}, ok | {"p_holm": 0.3}]) == "✗"


def test_h2_verdict_rules():
    assert p2.h2_verdict(False, 0.1, 0.1, True) == "◯"
    assert p2.h2_verdict(True, 0.1, 0.1, True) == "✓"
    assert p2.h2_verdict(True, 0.1, -0.1, True) == "≈"
    assert p2.h2_verdict(True, 0.1, 0.1, False) == "≈"
    assert p2.h2_verdict(True, -0.1, 0.1, True) == "✗"
    assert p2.h2_verdict(True, None, None, True) == "✗"


def test_h1_group_born_threshold_sensitivity():
    w = wall(dist_open=0.0015)
    assert p2.h1_group(w) == "approached"
    assert p2.h1_group(w, born_dist=0.0020) == "born"
    assert p2.h1_group(w, born_dist=0.0005) == "approached"


def test_windows():
    assert p2.START_OF[("binance", "ETHUSDT")] - p2.REGIME_START == D
    assert (p2.EVENT_END - p2.REGIME_START) / D == pytest.approx(28 + (12 * 60 + 39) / 1440)
