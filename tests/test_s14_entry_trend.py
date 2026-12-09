"""analytics/s14_entry_trend: trend_ok on the S14 entry bar (registration «S14, гілка 1d і trend_ok…», part C)."""

from __future__ import annotations

import numpy as np
import pytest

from tradedesk.analytics import s14_entry_trend as et
from tradedesk.analytics import setup_signals as ss
from tradedesk.analytics.course_s14_ema import Bars, indicators, trend_ok

H4 = 4 * 3_600_000
P = ss.S14_PARAMS


def _bars(n: int, seed: int) -> Bars:
    """The regime-switching walk of tests/test_setup_signals.py (seeds 3 / 5 / 10 give S14 on both sides)."""
    rng = np.random.default_rng(seed)
    drift = np.repeat(rng.choice([-0.004, 0.0, 0.0, 0.004], size=n // 60 + 1), 60)[:n]
    c = 100 * np.exp(np.cumsum(drift + rng.normal(0, 0.012, n)))
    o = np.concatenate([[c[0]], c[:-1]])
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.006, n)))
    low = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.006, n)))
    t = 1_700_000_000_000 // H4 * H4 + np.arange(n) * H4
    return Bars(t.astype(np.int64), o, h, low, c, H4)


def _other_future(b: Bars, t: int, rng: np.random.Generator) -> Bars:
    c2 = b.c.copy()
    c2[t + 1 :] = b.c[t] * np.exp(np.cumsum(rng.normal(rng.choice([-0.02, 0.02]), 0.03, len(b) - t - 1)))
    o2 = np.concatenate([[b.o[0]], c2[:-1]])
    o2[: t + 1] = b.o[: t + 1]
    h2, l2 = b.h.copy(), b.low.copy()
    h2[t + 1 :] = np.maximum(o2, c2)[t + 1 :] * 1.004
    l2[t + 1 :] = np.minimum(o2, c2)[t + 1 :] * 0.996
    return Bars(b.t, o2, h2, l2, c2, b.bar_ms)


@pytest.mark.parametrize("seed", [3, 5, 10])
def test_every_live_signal_is_reproduced_with_the_trend_on_its_peak_and_the_entry_flag_matches(seed):
    b = _bars(700, seed)
    sigs = ss.s14_all(b, "4h")
    assert {s.side for s in sigs} == {"long", "short"}
    rng = np.random.default_rng(1)
    for s in sigs:
        r = et.entry_trend(b, s.side, s.signal_ts, P)
        assert r.reproduced and r.at_peak is True  # the detector checks trend_ok on the peak
        assert r.bars_from_peak is not None and 1 <= r.bars_from_peak <= P.impulse_bars
        bb = b if s.side == "long" else b.mirrored()
        ind = indicators(bb, P)
        i = int(np.searchsorted(b.t, s.signal_ts))
        assert r.at_entry is trend_ok(ind, i, P) and r.at_prev is trend_ok(ind, i - 1, P)
        assert r.run_entry == int(ind.above_run[i])
        # nothing after the signal bar matters (the window ends at it)
        assert et.entry_trend(_other_future(b, i, rng), s.side, s.signal_ts, P) == r


def test_the_window_is_the_live_one_and_a_missing_bar_gives_none():
    b = _bars(300, 3)
    assert et.window_upto(b, int(b.t[10]) + 1) is None
    assert et.entry_trend(b, "long", int(b.t[10]) + 1, P) == et.NONE
    w = et.window_upto(b, int(b.t[250]), window=100)
    assert w is not None and len(w) == 100 and int(w.t[-1]) == int(b.t[250])
    with pytest.raises(ValueError):
        et.entry_trend(b, "flat", int(b.t[250]), P)


def _r(rep: bool, entry: bool | None, prev: bool = True, run: int = 12, rising: bool = True, peak: bool = True, gap: int = 5):
    return et.EntryTrend(rep, entry, prev, peak, run, rising, gap)


def test_count_and_the_registered_threshold():
    rows = [
        _r(True, False, prev=False, run=0, rising=True, gap=3),
        _r(True, True, gap=7),
        _r(True, True, gap=9),
        _r(True, True, gap=11),
        _r(True, True, gap=20),
        _r(False, False),  # candles there, no signal: outside the share
        et.NONE,  # no candle
    ]
    c = et.count(rows, P.trend_bars)
    assert (c.n, c.no_data, c.not_reproduced, c.reproduced) == (7, 1, 1, 5)
    assert (c.off_entry, c.off_prev, c.run_broken, c.mid_not_rising, c.peak_not_ok) == (1, 1, 1, 0, 0)
    assert c.share == pytest.approx(0.2) and c.large is True  # 20 % is «large» (>= 20 %)
    assert c.from_peak_median == 9 and c.from_peak_max == 20
    assert "ВЕЛИКА" in et.count_text("шорт 4h", c)
    c2 = et.count(rows[1:], P.trend_bars)
    assert c2.share == 0 and c2.large is False and "мала" in et.count_text("x", c2)
    assert et.count([], P.trend_bars).share is None and "відтворено 0" in et.count_text("x", et.count([], P.trend_bars))


def test_cross_count_entry_by_previous_bar():
    rows = [
        _r(True, False, prev=False),  # gone before the entry bar
        _r(True, False, prev=False),
        _r(True, False, prev=True),  # the entry bar itself breaks it
        _r(True, True, prev=False),  # back on the entry bar
        _r(True, True, prev=True),
        _r(False, False, prev=False),  # not reproduced: outside every count
    ]
    c = et.count(rows, P.trend_bars)
    assert (c.off_entry, c.off_prev) == (3, 3)
    assert (c.off_both, c.off_entry_only, c.off_prev_only) == (2, 1, 1)
    assert c.off_both + c.off_entry_only == c.off_entry and c.off_both + c.off_prev_only == c.off_prev
    assert "хибний на обох 2, лише на вході 1, лише на попередній 1" in et.count_text("x", c)


def test_finite_rows_count_days_on_the_same_rows_as_n():
    d = et.DAY_MS
    t = np.array([3 * d + 5, 1 * d, 2 * d + 7, 1 * d + 9, 4 * d], dtype=np.int64)
    r = np.array([0.5, -1.0, np.nan, 2.0, np.nan])
    v, days = et.finite_rows(t, r)
    np.testing.assert_allclose(v, [-1.0, 2.0, 0.5])  # time order; NaN rows dropped
    assert days == 2  # days 1 and 3; days 2 and 4 had only NaN rows
    v0, d0 = et.finite_rows(np.array([], dtype=np.int64), np.array([]))
    assert v0.size == 0 and d0 == 0
    assert (et.non_overlapping_windows(109, 30), et.non_overlapping_windows(29, 30), et.non_overlapping_windows(5, 0)) == (3, 0, 0)
