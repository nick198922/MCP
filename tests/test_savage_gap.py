"""Item 10 of IDEA-20261219-savage-system: the management walk and costs of ``analytics/savage_gap.py``."""

from __future__ import annotations

import random
from datetime import date

import pytest

from tradedesk.analytics import savage_gap as sg
from tradedesk.analytics import savage_setup_filter as ssf

M = 1_000_000  # entry minute


def ohlc(rows: list[tuple[float, float, float, float]], start: int = M) -> ssf.Ohlc:
    o, h, lo, c = ({start + i: r[k] for i, r in enumerate(rows)} for k in range(4))
    return ssf.Ohlc(o, h, lo, c)


def lv_long(mg: sg.Mgmt) -> ssf.Levels:
    return sg.given_levels(100.0, 99.0, 1, mg)  # dist 1 %: T1 101.1 (a) / 101.5 (b), runner 103


def test_given_levels_and_wrong_side() -> None:
    lv = lv_long(sg.HIS)
    assert lv.dist == pytest.approx(0.01)
    assert lv.t1 == pytest.approx(101.1)
    assert lv.runner == pytest.approx(103.0)
    with pytest.raises(ValueError):
        sg.given_levels(100.0, 101.0, 1, sg.HIS)  # long with the stop above the entry
    with pytest.raises(ValueError):
        sg.given_levels(100.0, 95.0, 1, sg.HIS)  # 5 % > 3 %
    short = sg.given_levels(100.0, 100.5, -1, sg.HIS)
    assert short.t1 == pytest.approx(100.0 * (1 - 1.1 * 0.005))


def test_breakeven_then_back_to_entry_is_zero_and_costs_two_sides() -> None:
    bars = ohlc([(100, 100.2, 99.9, 100), (100, 100.6, 100.1, 100.4), (100.4, 100.4, 99.95, 100)])
    out = sg.simulate(bars, M, 1, lv_long(sg.HIS), M + 2, sg.HIS, first_target=M + 1)
    assert out.kinds == ("be",)
    assert out.gross == pytest.approx(0.0)
    assert out.costs["bybit_taker"] == pytest.approx(2 * 0.00055 * 100 / 1.0)  # 0.11R
    assert out.costs["bybit_maker"] == pytest.approx((0.0002 + 0.00055) * 100 / 1.0)
    assert out.net("gross") == pytest.approx(0.0)


def test_trigger_bar_keeps_old_stop_then_t1_and_rest_at_entry() -> None:
    # bar m+1 reaches 0.5R and comes back to 99.95 (old stop 99 holds, no BE exit yet); m+2 hits T1; m+3 touches entry
    bars = ohlc([(100, 100.1, 99.9, 100), (100, 100.6, 99.95, 100.2), (100.2, 101.2, 100.1, 101), (101, 101, 99.9, 100)])
    out = sg.simulate(bars, M, 1, lv_long(sg.HIS), M + 3, sg.HIS, first_target=M + 1)
    assert out.kinds == ("t1", "be")
    assert out.gross == pytest.approx(0.8 * 1.1)


def test_trigger_bar_that_also_hits_the_old_stop_is_minus_one() -> None:
    bars = ohlc([(100, 100.1, 99.9, 100), (100, 100.6, 98.9, 99.5)])
    out = sg.simulate(bars, M, 1, lv_long(sg.HIS), M + 1, sg.HIS, first_target=M + 1)
    assert out.kinds == ("stop",)
    assert out.gross == pytest.approx(-1.0)


def test_item5_t1_and_runner_with_maker_fees() -> None:
    bars = ohlc([(100, 100.2, 99.8, 100), (100, 101.6, 100.1, 101.5), (101.5, 103.2, 101.4, 103)])
    out = sg.simulate(bars, M, 1, lv_long(sg.ITEM5), M + 2, sg.ITEM5)
    assert out.kinds == ("t1", "runner")
    assert out.gross == pytest.approx(0.9 * 1.5 + 0.1 * 3.0)
    maker = (0.0002 * 100 + 0.0002 * 0.9 * 101.5 + 0.0002 * 0.1 * 103) / 1.0
    assert out.costs["bybit_maker"] == pytest.approx(maker)
    taker07 = 0.0007 * (100 + 0.9 * 101.5 + 0.1 * 103) / 1.0
    assert out.costs["p5_taker"] == pytest.approx(taker07)


def test_time_exit_and_short_mirror() -> None:
    lv = sg.given_levels(100.0, 101.0, -1, sg.HIS)
    bars = ohlc([(100, 100.3, 99.8, 100), (100, 100.2, 99.7, 99.8)])
    out = sg.simulate(bars, M, -1, lv, M + 1, sg.HIS)
    assert out.kinds == ("time",)
    assert out.gross == pytest.approx(0.2)  # short from 100 to 99.8 on a 1 % stop


def test_no_be_equals_item5_walk_on_random_paths() -> None:
    rng = random.Random(7)
    for _ in range(400):
        p, rows = 100.0, []
        for _ in range(40):
            o = p
            c = o * (1 + rng.gauss(0, 0.004))
            rows.append((o, max(o, c) * (1 + abs(rng.gauss(0, 0.002))), min(o, c) * (1 - abs(rng.gauss(0, 0.002))), c))
            p = c
        bars = ohlc(rows)
        side = rng.choice((1, -1))
        lv = ssf.levels(bars.open[M], bars.low[M] if side > 0 else bars.high[M], side)
        mg = sg.Mgmt("x", rng.choice((1.0, 1.5)), rng.choice((0.8, 0.9, 1.0)), 3.0, None)
        ft = rng.choice((M, M + 1))
        lv2 = sg.with_mgmt(lv, mg)
        assert sg.walk_mgmt(bars, M, side, lv2, M + 39, mg, first_target=ft) == ssf.walk(
            bars, M, side, lv2, M + 39, t1_share=mg.t1_share, first_target=ft
        )


def test_item5_simulation_matches_ssf_simulate_trade() -> None:
    rows = [(100, 100.1, 99.9, 100.0), (100.0, 100.3, 99.4, 99.6), (99.6, 100.2, 99.5, 100.1), (100.1, 100.9, 100.0, 100.8)]
    rows += [(100.8, 101.0, 99.0, 99.2)] * 3
    bars = ohlc(rows, start=M - 1)
    ref = ssf.simulate_trade(bars, M, 1, M + 5)
    lv = ssf.levels(bars.open[M], bars.low[M - 1], 1)
    out = sg.simulate(bars, M, 1, lv, M + 5, sg.ITEM5)
    assert out.gross == pytest.approx(ref.r_gross, abs=1e-12)
    assert out.costs["p5_taker"] == pytest.approx(ref.cost_r, abs=1e-12)


def test_result_does_not_depend_on_bars_after_the_last_exit() -> None:
    rows = [(100, 100.1, 99.9, 100), (100, 100.6, 100.1, 100.4), (100.4, 100.4, 99.95, 100)]
    a = sg.simulate(ohlc(rows + [(100, 105, 95, 100)] * 5), M, 1, lv_long(sg.HIS), M + 7, sg.HIS, first_target=M + 1)
    b = sg.simulate(ohlc(rows + [(100, 100.01, 99.99, 100)] * 5), M, 1, lv_long(sg.HIS), M + 7, sg.HIS, first_target=M + 1)
    assert a == b
    assert a.last_minute == M + 2


def test_fill_bar_first_bar_holding_the_entry_within_precision() -> None:
    bars = ohlc([(100, 100.2, 99.9, 100.1), (100.1, 100.3, 100.0, 100.2), (100.2, 100.4, 99.5, 99.6)])
    assert sg.fill_bar(bars, M, 2, 100.0) == M
    assert sg.fill_bar(bars, M, 2, 99.6) == M + 2
    assert sg.fill_bar(bars, M, 1, 99.6) is None  # outside [t0, t0 + 1]
    assert sg.fill_bar(bars, M, 5, 98.0) is None  # window runs into a missing bar


def test_missing_bar_raises() -> None:
    bars = ohlc([(100, 100.1, 99.9, 100)])
    with pytest.raises(ssf.MissingBar):
        sg.simulate(bars, M, 1, lv_long(sg.HIS), M + 3, sg.HIS)


def test_ci_point_is_pooled_mean_and_paired_difference() -> None:
    d1, d2, d3 = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)
    a = [(d1, 1.0), (d1, -1.0), (d2, 2.0)]
    b = [(d2, 0.5), (d3, -0.5)]
    assert sg.ci([a]).point == pytest.approx(2.0 / 3)
    c = sg.ci([a, b], n_boot=2000)
    assert c.point == pytest.approx(2.0 / 3 - 0.0)
    assert c.lo <= c.point <= c.hi
