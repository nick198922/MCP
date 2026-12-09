"""analytics/signal_days.py: «one signal day — one bet» rows on analytic references."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tradedesk.analytics import signal_days as sd

H = 3_600_000
D = 24 * H


def ms(day: int, hour: int = 0) -> int:
    return int(datetime(2026, 12, day, tzinfo=UTC).timestamp() * 1000) + hour * H


def row(day: int, r: float | None, hour: int = 0, **kw: object) -> dict[str, object]:
    return {"signal_ts": ms(day, hour), "r_multiple": r, **kw}


def test_day_share_reference() -> None:
    rows = [row(1, 2.0), row(1, -1.0, 4), row(4, 2.0), row(4, 2.0, 20), row(4, -1.0), row(5, -1.0)]
    d = sd.day_share(rows)
    assert d.n == 6 and d.n_days == 3 and d.no_signal == 0
    assert d.total == pytest.approx(3.0) and d.mean == pytest.approx(0.5)
    assert d.best_day == "2026-12-04" and d.best_n == 3 and d.best_total == pytest.approx(3.0)
    assert d.best_share == pytest.approx(1.0)  # 3 of 3
    assert d.rest_n == 3 and d.rest_mean == pytest.approx(0.0)  # (2 - 1 - 1) / 3


def test_share_over_100_and_undefined_for_nonpositive_sum() -> None:
    d = sd.day_share([row(1, 3.0), row(2, -1.0)])
    assert d.best_share == pytest.approx(1.5)  # 3 / 2
    neg = sd.day_share([row(1, -1.0), row(2, 0.5)])
    assert neg.best_day == "2026-12-02" and neg.best_share is None  # sum -0.5 <= 0
    zero = sd.day_share([row(1, 1.0), row(2, -1.0)])
    assert zero.best_share is None


def test_tie_goes_to_earlier_day_and_utc_boundary() -> None:
    d = sd.day_share([row(3, 1.0), row(2, 1.0)])
    assert d.best_day == "2026-12-02"
    # 23:00 on the 1st and 00:00 on the 2nd are different UTC days
    d2 = sd.day_share([row(1, 1.0, 23), row(2, 1.0)])
    assert d2.n_days == 2


def test_no_signal_rows_stay_in_n_and_rest() -> None:
    rows = [row(1, 2.0), {"signal_ts": None, "r_multiple": 1.0}, {"r_multiple": "x"}, row(2, None)]
    d = sd.day_share(rows)
    assert d.n == 2 and d.n_days == 1 and d.no_signal == 1
    assert d.best_day == "2026-12-01" and d.rest_n == 1 and d.rest_mean == pytest.approx(1.0)
    assert "угод без часу сигналу 1" in sd.day_share_text(d)


def test_empty_and_single_day() -> None:
    e = sd.day_share([])
    assert e.n == 0 and e.mean is None and e.best_day is None
    assert sd.day_share_text(e).startswith("днів сигналу 0")
    one = sd.day_share([row(1, 1.0), row(1, 0.5)])
    assert one.rest_n == 0 and one.rest_mean is None
    assert "без нього — (n 0)" in sd.day_share_text(one)


def test_custom_key_and_text() -> None:
    d = sd.day_share([{"signal_ts": ms(1), "r_demo": 1.0}, {"signal_ts": ms(2), "r_demo": 3.0}], key="r_demo")
    t = sd.day_share_text(d)
    assert "найкращий день 2026-12-02: n 1, Σ R +3.00 з +4.00 (частка 75%)" in t
    assert "середній R без нього +1.000 (n 1)" in t


def test_rows_before_t_do_not_depend_on_rows_after_t() -> None:
    """The rows of the sample closed before t are the same whatever is closed after t."""
    base = [row(1, 2.0, closed_ts=ms(2)), row(2, -1.0, closed_ts=ms(3))]
    t = ms(4)
    later_a = [row(5, 9.0, closed_ts=ms(6))]
    later_b = [row(1, -7.0, closed_ts=ms(6)), row(6, 1.0, closed_ts=ms(7))]
    cut = lambda rows: [r for r in rows if int(r["closed_ts"]) < t]  # noqa: E731
    assert sd.day_share(cut(base + later_a)) == sd.day_share(cut(base + later_b)) == sd.day_share(base)


def hold(setup: str, tf: str) -> int:
    return 7 * D if tf == "4h" else 30 * D


TF = {"4h": 4 * H, "1d": D}


def test_placebo_scope_horizon_and_text() -> None:
    rows = [
        row(1, 1.0, side="short", timeframe="4h", setup="S38"),
        row(3, 1.0, 8, side="short", timeframe="4h", setup="S39"),
        row(2, 1.0, side="short", timeframe="1d", setup="S14"),
        row(2, -1.0, side="long", timeframe="4h", setup="S3"),
    ]
    hz = ms(3, 8) + 4 * H + 7 * D  # the 4h shorts: 03.12 12:00 + 7 d = 10.12 12:00
    hz_all = ms(2) + D + 30 * D  # the 1d short (S14): 02.12 + 1 d + 30 d = 2027-01-02 00:00
    s = sd.placebo_scope(rows, hz - 1, TF, hold)
    assert (s.shorts, s.shorts_1d, s.shorts_other, s.horizon_ms, s.all_horizon_ms, s.ready) == (2, 1, 0, hz, hz_all, False)
    t = sd.placebo_text(s)
    assert "ще не можна — v2 не раніше 2026-12-10 12:00 UTC (горизонт плацебо 4h-шортів вибірки)" in t
    assert "з усіма угодами вибірки — не раніше 2027-01-02 00:00 UTC" in t and "--stage counts" in t
    free = sd.placebo_scope(rows, None, TF, hold)  # no now: the same text whenever the report is repeated
    assert free.ready is None and "v2 не раніше 2026-12-10 12:00 UTC" in sd.placebo_text(free)
    assert "можливий" not in sd.placebo_text(free)
    # the 4h horizon has passed, the 1d short's has not: still «не можна», never «пройдено»
    mid = sd.placebo_scope(rows, hz, TF, hold)
    assert mid.ready is False and "ще не можна" in sd.placebo_text(mid)
    s2 = sd.placebo_scope(rows, hz_all, TF, hold)
    t2 = sd.placebo_text(s2)
    assert s2.ready and "минув (2027-01-02 00:00 UTC), але це ще не дозвіл на v2" in t2 and "--stage counts" in t2
    assert sd.placebo_text(s2, "  Δ +0.050 [-0.1; +0.2]").endswith(": Δ +0.050 [-0.1; +0.2]")
    none = sd.placebo_scope([rows[2], rows[3]], hz, TF, hold)
    assert none.shorts == 0 and "4h-шортів у вибірці нема (шортів поза протоколом v2: 1d 1)" in sd.placebo_text(none)


def test_placebo_text_never_promises_the_earlier_4h_date_with_a_1d_short() -> None:
    """Review 09.12, remark 1 (S14 / S3 / S16): a 4h short and a 1d short in the sample. The v2 run takes every trade of
    the setups in its window, so the date printed is a lower bound and the 1d horizon is named; nothing says v2 runs."""
    rows = [row(1, 1.0, side="short", timeframe="4h", setup="S16"), row(1, -1.0, side="short", timeframe="1d", setup="S16")]
    h4 = ms(1) + 4 * H + 7 * D
    for now in (None, h4, h4 + D):
        t = sd.placebo_text(sd.placebo_scope(rows, now, TF, hold))
        assert "не раніше 2026-12-08 04:00 UTC" in t and "не раніше 2027-01-01 00:00 UTC" in t
        assert "можливий з" not in t and "пройдено" not in t and "--stage counts" in t
    # a long 1d trade also moves the lower bound (v2 takes both sides)
    longs = [rows[0], row(2, 1.0, side="long", timeframe="1d", setup="S16")]
    assert "з усіма угодами вибірки — не раніше 2027-01-02 00:00 UTC" in sd.placebo_text(sd.placebo_scope(longs, None, TF, hold))


def test_shorts_outside_v2_are_labelled_by_why() -> None:
    """Review 09.12, remark 3: a 4h short without a signal time is not a «1d short»."""
    rows = [
        row(1, 1.0, side="short", timeframe="4h", setup="S38"),
        {"r_multiple": 1.0, "side": "short", "timeframe": "4h", "setup": "S38", "signal_ts": None},
        row(2, 1.0, side="short", timeframe="1d", setup="S14"),
    ]
    s = sd.placebo_scope(rows, None, TF, hold)
    assert (s.shorts, s.shorts_1d, s.shorts_other) == (1, 1, 1)
    assert "шортів поза ним: 1d 1, без часу сигналу / інший таймфрейм 1)" in sd.placebo_text(s)
    only = sd.placebo_scope(rows[1:2], None, TF, hold)
    assert "нема (шортів поза протоколом v2: без часу сигналу / інший таймфрейм 1)" in sd.placebo_text(only)
