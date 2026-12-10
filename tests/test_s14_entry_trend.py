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


def test_bar_key_and_the_registered_gate():
    assert et.bar_key("1d", 1000) != et.bar_key("4h", 1000) and et.bar_key("4h", 1000) == et.bar_key("4h", 1000.0)
    assert et.branch_gate(30, 10) and not et.branch_gate(29, 10) and not et.branch_gate(30, 9)


def test_band_reading_uses_the_actual_n_only_when_the_gate_holds():
    flat = [0.0] * 60  # every window mean is 0: the band is a point
    up, mid, down = [0.5] * 35, [0.0] * 35, [-0.5] * 35
    a = et.band_reading(flat, up, True, reps=200)
    assert (a.n_fact, a.band_n, a.windows, a.reading) == (35, 35, 1, "above")  # r_band(v, n_fact), 60 // 35 windows
    assert a.mean == pytest.approx(0.5) and a.band["windows"] == 26  # 60 - 35 + 1 rolling windows
    assert et.band_reading(flat, mid, True, reps=200).reading == "inside"
    assert et.band_reading(flat, down, True, reps=200).reading == "below"
    d = et.band_reading(flat, up[:8], False, reps=200)
    assert (d.n_fact, d.band_n, d.windows, d.reading) == (8, 30, 2, "descriptive")  # reference band n 30, nothing compared
    assert "середнє демо" not in et.band_text("x", d, 60) and "лише описово" in et.band_text("x", d, 60)
    nb = et.band_reading(flat, [0.1] * 70, True, reps=200)
    assert nb.reading == "no_band" and "смуги нема" in et.band_text("x", nb, 60)
    # analytic rolling band: values 0..59 in time order, n 30 -> window means 14.5 .. 44.5 (31 windows), median 29.5
    r = et.band_reading(np.arange(60.0), [100.0] * 30 + [float("nan")], True, reps=200)
    assert r.n_fact == 30 and r.band["roll_p50"] == pytest.approx(29.5) and r.band["windows"] == 31 and r.reading == "above"
    # the demo order does not change the reading; non-finite passport rows are dropped
    assert et.band_reading([*flat, float("nan")], list(reversed(up)), True, reps=200) == a


def test_band_reading_with_no_demo_rows_and_the_gate_met_builds_no_band():
    """Review 10.12, п. 1: r_band(pv, 0) used to raise; with no finite demo R of the side there is no n_fact band."""
    for demo in ([], [float("nan")]):
        b = et.band_reading([0.0] * 40, demo, True, reps=50)
        assert (b.n_fact, b.mean, b.band_n, b.windows, b.applies, b.reading) == (0, None, 0, 0, True, "no_demo")
        assert b.band["windows"] == 0 and np.isnan(b.band["roll_p5"])
        t = et.band_text("1d шорти", b, 40)
        assert t == "1d шорти: n_факт 0; рядків паспорта 40, смугу не будуємо → " + et.READING_TEXT["no_demo"]
    # below the gate an empty side is still the n 30 reference band, nothing compared
    d = et.band_reading([0.0] * 40, [], False, reps=50)
    assert (d.n_fact, d.band_n, d.windows, d.reading) == (0, 30, 1, "descriptive")


def _doc(**over):
    doc = {"format": 1, "setup": "S14", "passport_check": {"n": 1868, "mean": -0.04912}, "rows": {"1d шорти": {"r": [0.1, -1, 2]}}}
    return {**doc, **over}


def test_band_file_problem_checks_format_setup_passport_and_rows():
    assert et.band_file_problem(_doc()) is None
    assert et.band_file_problem(_doc(rows={})) is None  # a missing label is reported by the reader row by row
    assert et.band_file_problem([1, 2]) == "не об'єкт JSON"
    assert et.band_file_problem({k: v for k, v in _doc().items() if k != "format"}) == "формат None, очікується 1"
    assert et.band_file_problem(_doc(format="1")) == "формат '1', очікується 1"
    assert et.band_file_problem(_doc(setup="S12")) == "сетап 'S12', очікується S14"
    assert et.band_file_problem(_doc(passport_check=None)) == "нема контрольних чисел паспорта (passport_check)"
    assert et.band_file_problem(_doc(passport_check={"n": 1868, "mean": -0.0496})).startswith("контроль паспорта n 1868, -0.050")
    assert et.band_file_problem(_doc(passport_check={"n": 1867, "mean": -0.049})).startswith("контроль паспорта n 1867")
    assert et.band_file_problem(_doc(rows=[])) == "нема rows"
    for bad in ({"days": 3}, {"r": "0.1"}, {"r": [0.1, None]}, {"r": [float("nan")]}, {"r": [True]}, 5, {"r": [10**399]}, {"r": [2**53]}):
        assert et.band_file_problem(_doc(rows={"1d шорти": bad})) == "rows['1d шорти'].r — не список скінченних чисел"
    assert et.band_file_problem(_doc(rows={"1d шорти": {"r": [2**53 - 1, -1, 0.5]}})) is None  # ints a float64 holds exactly
    big = "контроль паспорта: n або mean — не скінченне число в межах float64"
    assert et.band_file_problem(_doc(passport_check={"n": 1868, "mean": 10**399})) == big
    assert et.band_file_problem(_doc(passport_check={"n": 10**399, "mean": -0.049})) == big
    assert et.band_file_problem(_doc(passport_check={"n": 1868, "mean": float("inf")})) == big


def test_band_file_problem_never_raises_on_an_unexpected_value():
    """Review 10.12, п. 8: a value the checks do not foresee gives a problem string, not an exception."""

    class Weird(dict):
        def get(self, key, default=None):
            raise TypeError("odd")

    assert et.band_file_problem(Weird()) == "не перевіряється (TypeError)"
