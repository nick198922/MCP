"""Synthetic tests of item 5 (setup with the filter): the mandatory cases of step (3) of "Реєстрація п. 5"."""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pytest

from tradedesk.analytics import savage_entry_factors as sef
from tradedesk.analytics import savage_setup_filter as ssf
from tradedesk.analytics.book_walls import GRACE_MS

DAY = date(2026, 11, 4)  # Wednesday, EST
M = ssf.et_minute(DAY, 10, 0)  # entry minute
END = ssf.session_end_minute(DAY)
QUIET = (100.0, 100.2, 99.9, 100.1)  # inside stop 99.57 / T1 100.645 of entry 100


def ohlc(bars: dict[int, tuple[float, float, float, float]]) -> ssf.Ohlc:
    return ssf.Ohlc(*({k: v[i] for k, v in bars.items()} for i in range(4)))


def long_bars(**over: tuple[float, float, float, float]) -> dict[int, tuple[float, float, float, float]]:
    """Long setup at M: bar M-1 low 99.99 (natural distance 0.03 % < s, so dist = s = 0.43 %), open(M) = 100, quiet bars
    to the session end; ``over`` maps offsets 'k3' -> bar M+3."""
    b = {x: QUIET for x in range(M - 2, END + 1)}
    b[M - 1] = (100.0, 100.05, 99.99, 100.0)
    b[M] = (100.0, 100.2, 99.9, 100.1)
    for k, v in over.items():
        b[M + int(k[1:])] = v
    return b


LV = ssf.levels(100.0, 99.99, 1)


def test_levels_default_distance_and_targets():
    assert LV.dist == pytest.approx(0.0043)
    assert (LV.stop, LV.t1, LV.runner) == pytest.approx((99.57, 100.645, 101.29))


def test_exit_in_bar_m_stop():
    r = ssf.simulate_trade(ohlc(long_bars(k0=(100.0, 100.1, 99.5, 99.6))), M, 1, END)
    assert [f.kind for f in r.fills] == ["stop"]
    assert r.last_minute == M and r.r_gross == pytest.approx(-1.0)


def test_bar_m_t1_closes_rest_at_entry_even_with_3r():
    r = ssf.simulate_trade(ohlc(long_bars(k0=(100.0, 101.5, 99.95, 101.0))), M, 1, END)
    assert [(f.kind, f.price, f.share) for f in r.fills] == [("t1", pytest.approx(100.645), 0.9), ("be", 100.0, pytest.approx(0.1))]
    assert r.last_minute == M and r.t1_minute == M
    assert r.r_gross == pytest.approx(0.9 * 1.5)


def test_later_bar_with_t1_and_entry_closes_rest_at_zero():
    r = ssf.simulate_trade(ohlc(long_bars(k2=(100.1, 101.5, 99.95, 100.5))), M, 1, END)
    assert [f.kind for f in r.fills] == ["t1", "be"]
    assert r.last_minute == M + 2 and r.r_gross == pytest.approx(1.35)


def test_bar_with_t1_and_3r_without_entry_exits_rest_at_3r():
    r = ssf.simulate_trade(ohlc(long_bars(k2=(100.1, 101.4, 100.05, 101.0))), M, 1, END)
    assert [(f.kind, f.minute) for f in r.fills] == [("t1", M + 2), ("runner", M + 2)]
    assert r.r_gross == pytest.approx(0.9 * 1.5 + 0.1 * 3.0)


def test_stop_first_when_bar_touches_stop_and_t1():
    r = ssf.simulate_trade(ohlc(long_bars(k2=(100.0, 100.8, 99.5, 100.0))), M, 1, END)
    assert [f.kind for f in r.fills] == ["stop"] and r.r_gross == pytest.approx(-1.0)


def test_open_beyond_stop_exits_at_open_and_open_beyond_t1_at_t1():
    r = ssf.simulate_trade(ohlc(long_bars(k2=(99.0, 99.2, 98.8, 99.1))), M, 1, END)
    assert [(f.kind, f.price) for f in r.fills] == [("open_stop", 99.0)]
    r = ssf.simulate_trade(ohlc(long_bars(k2=(101.0, 101.1, 100.9, 101.0))), M, 1, END)
    # 90 % at T1 (no improvement to the open), the rest in the same bar: no entry touch, no 3R -> lives on to the next
    # bar, which opens at the entry (quiet bar, open 100) and closes it there
    assert [(f.kind, f.price) for f in r.fills][0] == ("open_t1", pytest.approx(100.645))
    assert r.t1_minute == M + 2 and [(f.kind, f.minute) for f in r.fills][1] == ("open_be", M + 3)
    r = ssf.simulate_trade(ohlc(long_bars(k2=(101.0, 101.1, 99.9, 101.0))), M, 1, END)
    assert [f.kind for f in r.fills] == ["open_t1", "be"]


def test_rest_after_t1_gap_below_entry_exits_at_open():
    r = ssf.simulate_trade(ohlc(long_bars(k2=(100.1, 100.7, 100.05, 100.5), k3=(99.8, 99.9, 99.7, 99.8))), M, 1, END)
    assert [(f.kind, f.minute, f.price) for f in r.fills][1] == ("open_be", M + 3, 99.8)


def test_time_exit_at_close_of_1559_and_early_close():
    r = ssf.simulate_trade(ohlc(long_bars()), M, 1, END)
    assert [(f.kind, f.minute, f.price, f.share) for f in r.fills] == [("time", END, 100.1, 1.0)]
    assert sef.minute_dt(END).astimezone(sef.ET).strftime("%H:%M") == "15:59"
    assert sef.minute_dt(ssf.session_end_minute(date(2026, 12, 24))).astimezone(sef.ET).strftime("%H:%M") == "12:59"
    assert sef.minute_dt(ssf.session_end_minute(date(2025, 7, 3))).astimezone(sef.ET).strftime("%H:%M") == "12:59"


def test_stop_price_when_open_is_beyond_ext():
    # long: low(m-1) = 100.5 above open(m) = 100 -> dn < 0, dist = s, stop = entry * (1 - s) (no abs)
    lv = ssf.levels(100.0, 100.5, 1)
    assert lv.dn < 0 and lv.dist == pytest.approx(0.0043) and lv.stop == pytest.approx(99.57)
    # natural distance above s: stop = ext * (1 - 0.0002)
    lv = ssf.levels(100.0, 99.0, 1)
    assert lv.dist == pytest.approx(0.010198) and lv.stop == pytest.approx(99.0 * 0.9998)
    # short mirror: high(m-1) = 99.5 below open 100 -> dist = s, stop above the entry
    lv = ssf.levels(100.0, 99.5, -1)
    assert lv.dn < 0 and lv.stop == pytest.approx(100.43) and lv.t1 == pytest.approx(99.355)


def test_maker_levels_from_limit_and_stop_only_in_bar_m():
    b = long_bars(k0=(100.1, 101.0, 100.0, 100.5), k1=(100.5, 100.9, 100.4, 100.8))
    b[M - 1] = (100.0, 100.3, 100.0, 100.2)  # L = close(m-1) = 100.2, ext = 100.0
    r = ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker")
    assert r.levels.entry == 100.2
    assert r.levels.dist == pytest.approx(0.0043) and r.levels.stop == pytest.approx(100.2 * (1 - 0.0043))
    # bar m reached T1 (100.846) but targets start at m+1
    assert r.fills[0].kind == "t1" and r.fills[0].minute == M + 1
    b[M] = (100.1, 100.3, 99.6, 99.9)  # stop 99.769 touched in bar m
    r = ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker")
    assert [(f.kind, f.minute) for f in r.fills] == [("stop", M)]
    b[M] = (99.7, 100.3, 99.6, 99.9)  # open(m) already beyond the stop -> exit at open, as (i)
    r = ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker")
    assert [(f.kind, f.price) for f in r.fills] == [("open_stop", 99.7)]
    b[M] = (100.3, 100.5, 100.2, 100.4)  # low(m) not below L -> no trade
    assert ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker") is None


def test_costs_and_maker_fees():
    r = ssf.simulate_trade(ohlc(long_bars(k0=(100.0, 100.1, 99.5, 99.6))), M, 1, END)
    assert r.cost_r == pytest.approx(0.0007 * (100 + 99.57) / (100 * 0.0043))
    assert r.r_net == pytest.approx(-1.0 - r.cost_r)
    b = long_bars(k2=(100.1, 101.4, 100.05, 101.0))
    b[M] = (100.1, 100.2, 99.95, 100.1)
    b[M - 1] = (100.0, 100.05, 99.99, 100.0)  # L = 100.0, filled (low(m) 99.95 < L)
    r = ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker")
    exp = (0.0002 * 100 + 0.0002 * 0.9 * r.levels.t1 + 0.0002 * 0.1 * r.levels.runner) / (100 * r.levels.dist)
    assert r.cost_r == pytest.approx(exp)
    r15 = ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker", cost_mult=1.5)
    assert r15.cost_r == pytest.approx(1.5 * exp)


def short_bars(**over: tuple[float, float, float, float]) -> dict[int, tuple[float, float, float, float]]:
    """Short mirror of ``long_bars``: bar M-1 high 100.01 (natural distance 0.01 % < s -> dist = s), open(M) = 100,
    so stop 100.43, T1 99.355, 3R 98.71."""
    b = {x: QUIET for x in range(M - 2, END + 1)}
    b[M - 1] = (100.0, 100.01, 99.95, 100.0)
    b[M] = QUIET
    for k, v in over.items():
        b[M + int(k[1:])] = v
    return b


def test_short_walk_mirrors_the_long():
    lv = ssf.simulate_trade(ohlc(short_bars()), M, -1, END).levels
    assert (lv.stop, lv.t1, lv.runner) == pytest.approx((100.43, 99.355, 98.71))
    r = ssf.simulate_trade(ohlc(short_bars(k2=(100.0, 100.5, 99.9, 100.2))), M, -1, END)  # high >= stop
    assert [f.kind for f in r.fills] == ["stop"] and r.r_gross == pytest.approx(-1.0)
    r = ssf.simulate_trade(ohlc(short_bars(k2=(100.0, 100.5, 99.3, 100.2))), M, -1, END)  # stop and T1: stop first
    assert [f.kind for f in r.fills] == ["stop"]
    r = ssf.simulate_trade(ohlc(short_bars(k2=(100.5, 100.6, 100.4, 100.5))), M, -1, END)  # open above the stop
    assert [(f.kind, f.price) for f in r.fills] == [("open_stop", 100.5)]
    r = ssf.simulate_trade(ohlc(short_bars(k2=(99.9, 100.05, 99.3, 99.5))), M, -1, END)  # T1 then entry, same bar
    assert [(f.kind, f.price) for f in r.fills] == [("t1", pytest.approx(99.355)), ("be", 100.0)]
    assert r.r_gross == pytest.approx(1.35)
    r = ssf.simulate_trade(ohlc(short_bars(k2=(99.9, 99.95, 98.6, 98.8))), M, -1, END)  # T1 and 3R, no entry
    assert [(f.kind, f.minute) for f in r.fills] == [("t1", M + 2), ("runner", M + 2)]
    assert r.r_gross == pytest.approx(0.9 * 1.5 + 0.1 * 3.0)
    r = ssf.simulate_trade(ohlc(short_bars()), M, -1, END)  # time exit at close(15:59) = 100.1: a loss for a short
    assert [(f.kind, f.minute, f.price) for f in r.fills] == [("time", END, 100.1)]
    assert r.r_gross == pytest.approx(-0.1 / (100 * 0.0043))


def test_short_maker_fill_needs_high_above_limit():
    b = short_bars()
    b[M - 1] = (100.0, 100.3, 99.8, 100.0)  # L = close(m-1) = 100.0, ext = high(m-1) = 100.3
    b[M] = (99.95, 100.1, 99.9, 100.0)  # high 100.1 > L -> filled at L
    r = ssf.simulate_trade(ohlc(b), M, -1, END, variant="maker")
    assert r.levels.entry == 100.0 and r.levels.stop == pytest.approx(100.43)
    b[M] = (99.95, 99.99, 99.9, 99.95)  # high not above L -> no trade
    assert ssf.simulate_trade(ohlc(b), M, -1, END, variant="maker") is None


def test_maker_fee_by_exit_kind():
    """Maker variant: targets (t1, open_t1, runner, open_runner) pay the maker fee, stops, the break-even rest (be,
    open_be) and the time exit pay the taker fee (card, step (3), interpretation 9)."""

    def maker(**over):
        b = long_bars(**over)
        b[M - 1] = (100.0, 100.05, 99.99, 100.0)  # L = 100.0, ext 99.99 -> dist = s, stop 99.57, T1 100.645, 3R 101.29
        b[M] = (100.1, 100.2, 99.95, 100.1)  # filled (low 99.95 < L), nothing else in bar m
        return ssf.simulate_trade(ohlc(b), M, 1, END, variant="maker")

    den = 100 * 0.0043
    r = maker(k2=(100.0, 100.1, 99.5, 99.6))
    assert [f.kind for f in r.fills] == ["stop"]
    assert r.cost_r == pytest.approx((0.0002 * 100 + 0.0007 * 99.57) / den)
    r = maker(k2=(100.1, 101.0, 99.95, 100.5))
    assert [f.kind for f in r.fills] == ["t1", "be"]
    assert r.cost_r == pytest.approx((0.0002 * 100 + 0.0002 * 0.9 * 100.645 + 0.0007 * 0.1 * 100.0) / den)
    r = maker(k2=(101.0, 101.1, 100.9, 101.0))  # open above T1; next quiet bar opens at the entry
    assert [(f.kind, f.price) for f in r.fills] == [("open_t1", pytest.approx(100.645)), ("open_be", 100.0)]
    assert r.cost_r == pytest.approx((0.0002 * 100 + 0.0002 * 0.9 * 100.645 + 0.0007 * 0.1 * 100.0) / den)
    r = maker(k2=(101.0, 101.1, 100.9, 101.0), k3=(101.5, 101.6, 101.4, 101.5))  # next bar opens above 3R
    assert [(f.kind, f.price) for f in r.fills] == [("open_t1", pytest.approx(100.645)), ("open_runner", pytest.approx(101.29))]
    assert r.cost_r == pytest.approx((0.0002 * 100 + 0.0002 * 0.9 * 100.645 + 0.0002 * 0.1 * 101.29) / den)
    r = maker()
    assert [(f.kind, f.price) for f in r.fills] == [("time", 100.1)]
    assert r.cost_r == pytest.approx((0.0002 * 100 + 0.0007 * 100.1) / den)


def test_missing_reasons_split_book_rows_and_wall():
    full = {k: 0.1 for k in sef.P_NAMES}
    assert ssf.missing_reasons(full) == []
    assert ssf.missing_reasons({**full, "P12": None}) == ["book_wall"]
    assert ssf.missing_reasons({**full, "P9": None, "P12": None}) == ["book_rows"]
    assert ssf.missing_reasons({**full, "P1": float("nan"), "P5": None, "P8": None}) == ["aggTrades", "1m", "book_rows"]


def test_funding_on_share_open_at_1600_utc():
    fm = ssf.funding_minute(DAY)  # 16:00 UTC = 11:00 EST
    assert fm == M + 60
    b = long_bars(k70=(100.0, 101.4, 100.05, 101.0))  # T1 and 3R at 16:10 UTC
    r = ssf.simulate_trade(ohlc(b), M, 1, END, funding_at=fm, funding_rate=0.0001)
    assert r.funding_r == pytest.approx(-0.0001 / 0.0043) and not r.funding_missing
    r = ssf.simulate_trade(ohlc(b), M, -1, END, funding_at=fm, funding_rate=0.0001)  # short receives
    assert r.funding_r > 0
    r = ssf.simulate_trade(ohlc(b), M, 1, END, funding_at=fm, funding_rate=None)
    assert r.funding_r == 0 and r.funding_missing
    # only the 10 % rest open at 16:00
    b = long_bars(k10=(100.1, 100.7, 100.05, 100.5), k70=(100.6, 101.4, 100.5, 101.0))
    for x in range(M + 11, M + 70):
        b[x] = (100.3, 100.4, 100.2, 100.3)
    r = ssf.simulate_trade(ohlc(b), M, 1, END, funding_at=fm, funding_rate=0.0001)
    assert r.funding_r == pytest.approx(-0.0001 * 0.1 / 0.0043)
    # closed before 16:00 -> nothing
    r = ssf.simulate_trade(ohlc(long_bars(k5=(100.0, 100.1, 99.5, 99.6))), M, 1, END, funding_at=fm, funding_rate=0.0001)
    assert r.funding_r == 0 and not r.funding_missing


def _select(bars: dict, minutes: list[int]):
    o = ohlc(bars)
    evs = [ssf.Event(m, 1, DAY) for m in minutes]
    return ssf.select_trades(evs, lambda e: True, lambda e: True, lambda e: ssf.simulate_trade(o, e.minute, e.side, END))


def test_rest_blocks_next_event_until_its_exit():
    b = long_bars(k2=(100.1, 100.7, 100.05, 100.5), k10=(100.2, 100.3, 99.9, 100.0))  # T1 at m+2, rest at entry m+10
    for x in range(M + 3, M + 10):
        b[x] = (100.3, 100.4, 100.2, 100.3)
    sel = _select(b, [M, M + 5, M + 10, M + 11])
    got = [e.minute for e, _ in sel.trades]
    assert got[0] == M and M + 5 not in got and M + 10 not in got and got[1] == M + 11
    assert sel.counts["blocked"] == 2 and sel.counts["blocked_by_rest"] == 2


def test_rest_exit_at_3r_in_bar_frees_the_position():
    b = long_bars(k2=(100.1, 100.7, 100.05, 100.5), k3=(100.5, 100.6, 100.4, 100.6), k4=(100.6, 101.3, 100.5, 101.0))
    sel = _select(b, [M, M + 4, M + 5])
    assert [e.minute for e, _ in sel.trades] == [M, M + 5]
    first = sel.trades[0][1]
    assert [f.kind for f in first.fills] == ["t1", "runner"] and first.last_minute == M + 4
    assert sel.counts["blocked"] == 1 and sel.counts["blocked_by_rest"] == 1


def test_unfilled_maker_takes_no_position_and_order_of_steps():
    evs = [ssf.Event(M + i, 1, DAY) for i in range(4)]
    sel = ssf.select_trades(
        evs,
        lambda e: e.minute != M,
        lambda e: e.minute != M + 1,
        lambda e: None if e.minute == M + 2 else ssf.simulate_trade(ohlc(long_bars()), e.minute, 1, END),
    )
    assert sel.counts == {"events": 4, "no_cover": 1, "below_tau": 1, "blocked": 0, "blocked_by_rest": 0, "unfilled": 1, "trades": 1}


def test_dedup_same_side_30_min_reset_daily():
    nxt = ssf.et_minute(date(2026, 11, 5), 6, 40)
    sig = [(M, 1), (M + 10, 1), (M + 5, -1), (M + 29, 1), (M + 30, 1), (M + 31, -1), (M + 35, -1), (nxt, 1)]
    got = [(e.minute - M, e.side) for e in ssf.dedup_events(sig)]
    assert got == [(0, 1), (5, -1), (30, 1), (35, -1), (nxt - M, 1)]


def test_tau_rule_and_fallback():
    rows = [(i, 1, float(i), True) for i in range(120)] + [(1000 + i, 1, 500.0, False) for i in range(50)]
    t = ssf.tau_from_events(rows)
    assert t.rule == "snapshot" and t.tau == pytest.approx(59.5) and t.n_used == 120 and t.n_complete == 170
    t = ssf.tau_from_events(rows[:99] + rows[120:])
    assert t.rule == "fallback_all" and t.n_used == 149
    assert ssf.weighted_median([1, 2, 3, 4], [1, 1, 1, 1]) == 2 and ssf.weighted_median([1, 2, 3], [1, 1, 5]) == 3


def test_tau_days_drop_2025_07_04():
    assert ssf.tau_days(["2025-07-03", "2025-07-04", "2025-07-07"]) == [date(2025, 7, 3), date(2025, 7, 7)]


def test_day_block_ci_with_empty_days_and_paired():
    days = [date(2026, 11, d) for d in (2, 3, 4, 5)]
    r, n = ssf.day_sums(days, [(days[0], 1.0), (days[0], 1.0), (days[2], 1.0)])
    ci = ssf.day_block_ci([(r, n)], n_boot=500)
    assert ci.point == 1.0 and ci.lo == ci.hi == 1.0 and ci.n == 3
    assert 0 < ci.n_dropped < 100  # draws of days 3 and 5 only (no trade): (2/4)^4 = 6 %
    r2, n2 = ssf.day_sums(days, [(days[0], 0.5), (days[1], 0.5)])
    inc = ssf.day_block_ci([(r, n), (r2, n2)], n_boot=500)
    assert inc.point == pytest.approx(0.5) and inc.lo == inc.hi == pytest.approx(0.5)
    assert inc.n_dropped >= ci.n_dropped


def test_mde_and_power_match_registration():
    assert ssf.mde(1.2, 1.3, 90) == pytest.approx(0.44, abs=0.005)
    assert ssf.power_reject(-0.33, 1.2, 1.3, 90) == pytest.approx(0.52, abs=0.02)
    assert ssf.power_reject(-0.33, 1.2, 1.3, 200) == pytest.approx(0.88, abs=0.02)


# ---------------------------------------------------------------- causality


def _world(seed: int = 1):
    rng = np.random.default_rng(seed)
    t0 = M
    ms = range(t0 - 1600, t0 + 300)
    close, opn, high, low, qv = {}, {}, {}, {}, {}
    p = 100_000.0
    for x in ms:
        o = p
        p *= 1 + rng.normal(0, 4e-4)
        opn[x], close[x] = o, p
        high[x], low[x] = max(o, p) * (1 + abs(rng.normal(0, 2e-4))), min(o, p) * (1 - abs(rng.normal(0, 2e-4)))
        qv[x] = float(rng.uniform(1e6, 5e6))
    blk = min(low[x] for x in range(t0 - 61, t0 - 1))
    low[t0 - 1] = blk * (1 - 0.006)  # sweep below the block, range >= 0.5 %
    high[t0 - 1] = min(high[t0 - 1], close[t0 - 2])
    n = 6000
    ts = np.sort(rng.integers((t0 - 61) * 60_000, (t0 + 10) * 60_000, n))
    agg = {"ts_ms": ts, "price": 100_000 + rng.normal(0, 50, n), "qty": rng.uniform(0.01, 8, n), "is_buyer_maker": rng.random(n) < 0.5}
    rows = {
        x: {
            "ts": x * 60,
            "source": "snapshot",
            "bid_usd_05": float(rng.uniform(1e6, 3e6)),
            "ask_usd_05": float(rng.uniform(1e6, 3e6)),
            "bid_usd_1": float(rng.uniform(2e6, 6e6)),
            "ask_usd_1": float(rng.uniform(2e6, 6e6)),
            "walls_bid": int(rng.integers(0, 4)),
            "walls_ask": int(rng.integers(0, 4)),
        }
        for x in range(t0 - 40, t0 + 20)
    }
    t_ms = t0 * 60_000
    walls = [
        {"close_ms": t_ms - GRACE_MS, "reason": "withdrawn", "side": "bid"},  # counted (close + grace == t0)
        {"close_ms": t_ms - 10 * 60_000, "reason": "withdrawn", "side": "ask"},
        {"close_ms": t_ms - 5 * 60_000, "reason": "withdrawn", "side": "bid"},
    ]
    return t0, (opn, high, low, close, qv), agg, rows, walls


def _inputs(t0, b, agg, rows, walls):
    opn, high, low, close, qv = b
    sig = sef.c1_situation(high, low, close, t0)
    x = ssf.p5_factors(t0, 1, sef.Bars1m(close, high, low, qv), agg, agg, rows, walls)
    tr = ssf.simulate_trade(ssf.Ohlc(opn, high, low, close), t0, 1, t0 + 200)
    return sig, x, tr.levels


def test_causality_signal_factors_and_stop():
    t0, b, agg, rows, walls = _world()
    sig, x, lv = _inputs(t0, b, agg, rows, walls)
    assert sig == 1 and ssf.complete_p(x) and x["P12"] == 1.0  # bid at close + grace == t0, bid at -5 min, ask at -10
    opn, high, low, close, qv = (dict(d) for d in b)
    rng = np.random.default_rng(7)
    for x_ in range(t0, t0 + 300):  # bars >= m change; open(m) is kept (the stop may read it)
        high[x_], low[x_], close[x_], qv[x_] = high[x_] * 1.01, low[x_] * 0.97, close[x_] * 1.02, qv[x_] * 9
        if x_ > t0:
            opn[x_] *= 0.98
    rows2 = {k: (dict(v, bid_usd_05=v["bid_usd_05"] * 5, source="warm", warm_s=0) if k >= t0 else v) for k, v in rows.items()}
    walls2 = walls + [
        {"close_ms": t0 * 60_000 - GRACE_MS + 1, "reason": "withdrawn", "side": "bid"},  # close + grace > t0: not seen
        {"close_ms": t0 * 60_000 + 30_000, "reason": "withdrawn", "side": "ask"},
    ]
    n2 = 500
    ts2 = rng.integers(t0 * 60_000, (t0 + 10) * 60_000, n2)
    agg2 = {
        "ts_ms": np.concatenate([agg["ts_ms"], ts2]),
        "price": np.concatenate([agg["price"], np.full(n2, 90_000.0)]),
        "qty": np.concatenate([agg["qty"], np.full(n2, 50.0)]),
        "is_buyer_maker": np.concatenate([agg["is_buyer_maker"], np.zeros(n2, bool)]),
    }
    sig2, x2, lv2 = _inputs(t0, (opn, high, low, close, qv), agg2, rows2, walls2)
    assert sig2 == sig
    assert x2 == x
    assert lv2 == lv  # the stop reads open(m) and bar m-1 only
    opn[t0] *= 1.001  # open(m) does move the entry and the stop
    assert _inputs(t0, (opn, high, low, close, qv), agg2, rows2, walls2)[2] != lv


def test_selection_before_t_does_not_change_with_bars_after_t():
    b = long_bars(k2=(100.1, 100.7, 100.05, 100.5))
    t = M + 40
    evs = [M, M + 20, M + 35, M + 60, M + 90]
    before = [(e.minute, r.fills[0]) for e, r in _select(b, evs).trades if e.minute <= t and r.last_minute < t]
    adm_before = [e.minute for e, _ in _select(b, evs).trades if e.minute <= t]
    b2 = dict(b)
    for x in range(t + 1, END + 1):
        b2[x] = (100.0, 102.0, 98.0, 100.0)
    sel2 = _select(b2, evs)
    assert [e.minute for e, _ in sel2.trades if e.minute <= t] == adm_before
    assert [(e.minute, r.fills[0]) for e, r in sel2.trades if e.minute <= t and r.last_minute < t] == before


def test_missing_bar_raises():
    b = long_bars()
    del b[M + 3]
    with pytest.raises(ssf.MissingBar):
        ssf.simulate_trade(ohlc(b), M, 1, END)


def _runner():
    import importlib.util
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    spec = importlib.util.spec_from_file_location("verify_savage_setup_filter_script", root / "scripts" / "verify_savage_setup_filter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_e_stages_refuse_until_tau_and_digests_are_committed(tmp_path, monkeypatch):
    r = _runner()
    monkeypatch.setattr(r, "code_state", lambda: "a" * 40)
    monkeypatch.setattr(r, "LOADED_CODE", "a" * 40)
    monkeypatch.setattr(r, "TAU_REG", dict.fromkeys(r.TAU_REG))
    monkeypatch.setattr(r, "E1_REG", {"test_book_digest": None, "test_k1m_digest": None, "registration_commit": "c"})
    probs = r.e_gate(tmp_path, tmp_path)
    assert any("TAU_REG['tau']" in p for p in probs) and any("test_book_digest" in p for p in probs)
    monkeypatch.setattr(r, "TAU_REG", {"tau": 0.1, "rule": "snapshot", "events_sha256": "x", "tau_json_sha256": "y"})
    monkeypatch.setattr(r, "E1_REG", {"test_book_digest": "a", "test_k1m_digest": "b", "registration_commit": "c"})
    monkeypatch.setattr(r, "code_state", lambda: "a" * 40 + "+dirty")
    assert any("differs from HEAD" in p for p in r.e_gate(tmp_path, tmp_path))
    # item 8: a clean current state does not rescue a dirty / unknown value loaded at import
    monkeypatch.setattr(r, "code_state", lambda: "a" * 40)
    for bad in ("a" * 40 + "+dirty", "unknown"):
        monkeypatch.setattr(r, "LOADED_CODE", bad)
        assert any("differs from HEAD" in p for p in r.e_gate(tmp_path, tmp_path))
    # HEAD moved after import
    monkeypatch.setattr(r, "LOADED_CODE", "b" * 40)
    assert any("differs from HEAD" in p for p in r.e_gate(tmp_path, tmp_path))
    monkeypatch.setattr(r, "LOADED_CODE", "a" * 40)
    assert any("tau_2026-12-27.json is absent" in p for p in r.e_gate(tmp_path, tmp_path))


def test_test_day_cache_is_tied_to_code(tmp_path, monkeypatch):
    """Critic B 27.12, blocker 2: a test/forward day cached by other code is recomputed; train days are not checked."""
    import json

    r = _runner()
    monkeypatch.setattr(r, "code_state", lambda: "new")
    p = tmp_path / "d.json"
    test_day = r.TEST_FROM
    train_day = r.TEST_FROM - timedelta(days=1)
    p.write_text(json.dumps({"version": r.FACTORS_VERSION, "code": "old", "events": []}))
    assert r.read_day_doc(p, test_day) is None
    assert r.read_day_doc(p, train_day) is not None
    p.write_text(json.dumps({"version": r.FACTORS_VERSION, "code": "new", "events": []}))
    assert r.read_day_doc(p, test_day) is not None


def test_day_record_caches_only_archive_absence(tmp_path, monkeypatch):
    """Critic C 27.12, blocker 1: a transient provider failure leaves no cache file (the next call computes the day),
    a 404 of a recent day is not cached either, a truncated cache file is recomputed, and only a 404 of a published
    day becomes ``no_1m``."""
    import asyncio
    import json

    from tradedesk.core.errors import ProviderError

    r = _runner()
    d = date(2025, 9, 3)
    p = tmp_path / "factors" / f"{d}.json"
    state = {"err": ProviderError("binance_vision", "backend_error", "HTTP 503")}

    async def day_bars(rt, day):
        if state["err"] is not None:
            raise state["err"]
        return {}

    class Book:
        n_bad = 0

        def __init__(self, _dir):
            pass

        def inputs(self, m):
            return {}, []

    async def agg_windows(rt, market, ms):
        return {m: None for m in ms}, 0

    monkeypatch.setattr(r, "day_bars", day_bars)
    monkeypatch.setattr(r.v, "BookStore", Book)
    monkeypatch.setattr(r.v, "agg_windows", agg_windows)
    monkeypatch.setattr(ssf, "day_signals", lambda o, day, hol: [(M, 1)])
    monkeypatch.setattr(ssf, "p5_factors", lambda *a: {k: 0.5 for k in sef.P_NAMES})
    monkeypatch.setattr(ssf, "snapshot_row", lambda rows, m: True)
    run = lambda today=date(2026, 12, 27): asyncio.run(r.day_record(None, d, tmp_path, tmp_path, today=today))  # noqa: E731

    with pytest.raises(ProviderError):
        run()
    assert not p.exists()
    state["err"] = ProviderError("binance_vision", "data_unavailable", "HTTP 404")
    with pytest.raises(ProviderError):
        run(today=d + timedelta(days=1))  # maybe not published yet
    assert not p.exists()
    state["err"] = None
    doc = run()
    assert "no_1m" not in doc and [(e["m"], e["side"], e["reasons"]) for e in doc["events"]] == [(M, 1, [])]
    assert json.loads(p.read_text()) == doc and not list(p.parent.glob("*.tmp"))
    p.write_text(p.read_text()[:20])  # a write killed half-way
    state["err"] = ProviderError("binance_vision", "data_unavailable", "HTTP 404")
    doc = run()
    assert doc["no_1m"].startswith("data_unavailable") and doc["events"] == []
    assert r.no_1m_days([doc]) == [str(d)] and r.coverage_counts([doc])["days_no_1m"] == 1


def test_e_stage_refuses_on_a_day_without_1m(tmp_path, monkeypatch):
    import argparse
    import json

    import tradedesk.server

    r = _runner()
    (tmp_path / "tau_2026-12-27.json").write_text(json.dumps({"robust": {}}))
    monkeypatch.setattr(r, "load_model", lambda _c: (None, [], [], []))
    monkeypatch.setattr(r, "e_gate", lambda c, b: [])
    monkeypatch.setattr(tradedesk.server, "build_server", lambda: (None, None))

    async def collect(rt, days, cache, book_dir):
        return [{"day": str(days[0]), "version": r.FACTORS_VERSION, "events": []}, {"day": str(days[1]), "no_1m": "x", "events": []}]

    async def funding_rates(*a):
        raise AssertionError("must stop before funding")

    monkeypatch.setattr(r, "collect", collect)
    monkeypatch.setattr(r, "funding_rates", funding_rates)
    a = argparse.Namespace(cache_dir=str(tmp_path), book_dir=str(tmp_path))
    assert r.run_e(a, "e1") == 2
    assert not list(tmp_path.glob("e1_*"))


def test_code_state_counts_untracked_files_as_dirty(monkeypatch):
    r = _runner()
    assert {"src/tradedesk/analytics/savage_detector.py", "src/tradedesk/analytics/book_walls.py", "scripts/spot_book_fold.py"} <= set(
        r.CODE_FILES
    )
    monkeypatch.setattr(r, "CODE_FILES", (*r.CODE_FILES, "scripts/no_such_file_for_this_test.py"))
    assert r.code_state().endswith("+dirty")


def test_tau_day_list_check(tmp_path):
    import json

    r = _runner()
    (tmp_path / "tau_days_2026-12-27.json").write_text(json.dumps({"days": ["2025-07-03", "2025-07-04", "2026-11-02"]}))
    days, probs = r.load_tau_days(tmp_path)
    assert days == [date(2025, 7, 3), date(2026, 11, 2)]
    assert any("sha256 differs" in p for p in probs) and any("207 / 206" in p for p in probs) and any("outside" in p for p in probs)


def test_variants_cover_the_registered_robustness_list():
    r = _runner()
    vs = r.variants(0.2, {"g_upper_third": 0.5, "g_upper_quarter": 0.7, "gg_weighted_median_M_controls": -0.1})
    assert vs["main"] == {"tau": 0.2, "one_position": True, "sim": {}, "side": None, "cover": True}
    assert vs["base"]["tau"] == -np.inf and vs["base"]["cover"] is True and vs["i_base_all_events"]["cover"] is False
    assert {
        "a_t1_1R",
        "a_t1_2R",
        "b_all_at_t1",
        "v_s_032",
        "v_s_062",
        "g_tau_third",
        "g_tau_quarter",
        "gg_tau_controls",
        "d_no_one_position",
        "e_maker",
        "ye_long",
        "ye_short",
        "z_cost_x1_5",
    } <= set(vs)


def test_linear_score_matches_item4_score():
    fit = sef.Fit(tuple(sef.P_NAMES), np.arange(12.0), np.full(12, 2.0), np.r_[0.3, np.linspace(-1, 1, 12)], 1, 1)
    x = {k: float(i) * 1.5 for i, k in enumerate(sef.P_NAMES)}
    o = sef.Obs(1, 1, M, DAY, x)
    assert ssf.linear_score(fit, x) == pytest.approx(float(sef.score(fit, [o])[0]))
    assert not math.isnan(ssf.linear_score(fit, x))


def test_code_stamp_is_pinned_during_an_e_run(monkeypatch):
    """Critic B re-review 27.12, item 6: a commit landing mid-run must not relabel days computed by the loaded code."""
    r = _runner()
    monkeypatch.setattr(r, "code_state", lambda: "head2")
    assert r.code_stamp() == "head2"
    monkeypatch.setattr(r, "_PINNED_CODE", "head1")
    assert r.code_stamp() == "head1"


def test_run_e_pins_loaded_code_not_a_later_head(tmp_path, monkeypatch):
    """Critic B re-review 3, item 8: day records carry the code loaded at import even if HEAD moves before the pin."""
    import argparse
    import json

    import tradedesk.server

    r = _runner()
    monkeypatch.setattr(r, "LOADED_CODE", "a" * 40)
    states = iter(["b" * 40] * 10)
    monkeypatch.setattr(r, "code_state", lambda: next(states))
    (tmp_path / "tau_2026-12-27.json").write_text(json.dumps({"robust": {}}))
    monkeypatch.setattr(r, "load_model", lambda _c: (None, [], [], []))
    monkeypatch.setattr(r, "e_gate", lambda c, b: [])
    monkeypatch.setattr(tradedesk.server, "build_server", lambda: (None, None))
    seen = []

    async def collect(rt, days, cache, book_dir):
        seen.append(r.code_stamp())
        return [{"day": str(days[0]), "version": r.FACTORS_VERSION, "events": []}, {"day": str(days[1]), "no_1m": "x", "events": []}]

    monkeypatch.setattr(r, "collect", collect)

    async def funding_rates(*a):
        raise AssertionError("stop")

    monkeypatch.setattr(r, "funding_rates", funding_rates)
    a = argparse.Namespace(cache_dir=str(tmp_path), book_dir=str(tmp_path))
    r.run_e(a, "e1")
    assert seen == ["a" * 40]
