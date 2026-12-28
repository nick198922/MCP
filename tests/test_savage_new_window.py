"""Item 12 of IDEA-20261219-savage-system: pos24, zone, day sign, news flag and MDE (analytic expectations)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from tradedesk.analytics import savage_new_window as nw

T0 = 30_000_000  # an epoch minute


def flat_bars(t0: int = T0, lo: float = 100.0, hi: float = 110.0, last: float = 102.5) -> tuple[dict, dict, dict]:
    """Range bars [t0-1440, t0-61] with low ``lo`` and high ``hi``; bars after it inside the range; close(t0-1) = last."""
    high, low, close = {}, {}, {}
    for m in range(t0 - 1500, t0 + 200):
        high[m], low[m], close[m] = 105.0, 104.0, 104.5
    high[t0 - 1000], low[t0 - 300] = hi, lo
    close[t0 - 1] = last
    return high, low, close


def test_pos24_analytic() -> None:
    high, low, close = flat_bars()
    assert nw.pos24(high, low, close, T0) == pytest.approx(0.25)


def test_pos24_ignores_the_block_hour_and_later_bars() -> None:
    high, low, close = flat_bars()
    base = nw.pos24(high, low, close, T0)
    for m in range(T0 - 60, T0 + 200):  # the swept block hour [t0-60, t0-1] and everything after t0
        if m != T0 - 1:
            high[m], low[m] = 1e6, 1.0
    for m in range(T0, T0 + 200):
        close[m] = 1.0
    assert nw.pos24(high, low, close, T0) == base


def test_pos24_range_edges_inclusive() -> None:
    high, low, close = flat_bars()
    high[T0 - 1440], low[T0 - 61] = 120.0, 90.0
    assert nw.pos24(high, low, close, T0) == pytest.approx((102.5 - 90.0) / 30.0)
    high[T0 - 1441], low[T0 - 60] = 500.0, 1.0  # just outside the range
    assert nw.pos24(high, low, close, T0) == pytest.approx((102.5 - 90.0) / 30.0)


def test_pos24_missing_or_zero_range() -> None:
    high, low, close = flat_bars()
    del high[T0 - 700]
    assert nw.pos24(high, low, close, T0) is None
    high, low, close = flat_bars()
    del close[T0 - 1]
    assert nw.pos24(high, low, close, T0) is None
    h = {m: 1.0 for m in range(T0 - 1440, T0)}
    assert nw.pos24(h, dict(h), dict(h), T0) is None


def test_in_zone() -> None:
    assert nw.in_zone(1, 0.2) and nw.in_zone(1, 0.5) and not nw.in_zone(1, 0.51)
    assert nw.in_zone(-1, 0.8) and nw.in_zone(-1, 0.5) and not nw.in_zone(-1, 0.49)
    with pytest.raises(ValueError):
        nw.in_zone(0, 0.5)


def test_day_sign() -> None:
    close = {T0 - 1441: 100.0, T0 - 1: 101.0}
    assert nw.day_sign(close, T0) == 1
    close[T0 - 1] = 99.0
    assert nw.day_sign(close, T0) == -1
    close[T0 - 1] = 100.0
    assert nw.day_sign(close, T0) == 0
    assert nw.day_sign({T0 - 1: 1.0}, T0) is None


def test_news_flag_window() -> None:
    assert nw.news_flag(T0, [T0 - 60]) and nw.news_flag(T0, [T0 + 120]) and nw.news_flag(T0, [T0])
    assert not nw.news_flag(T0, [T0 - 61, T0 + 121])
    assert not nw.news_flag(T0, [])


def test_day_block_p_matches_the_ci() -> None:
    from tradedesk.analytics import savage_setup_filter as ssf

    rng = np.random.default_rng(3)
    k = np.ones(40)
    strong = (rng.normal(0.8, 0.3, 40), k)
    null = (rng.normal(0.0, 1.0, 40), k)
    assert nw.day_block_p([strong], seed=1) == 0.0
    p = nw.day_block_p([null, strong], seed=1)
    ci = ssf.day_block_ci([null, strong], seed=1, level=0.95)
    assert (p < 0.05) == (ci.hi < 0 or ci.lo > 0)
    assert 0.0 <= nw.day_block_p([null], seed=1) <= 1.0


def test_holm() -> None:
    assert nw.holm({"a": 0.01, "b": 0.04}) == {"a": True, "b": True}
    assert nw.holm({"a": 0.03, "b": 0.04}) == {"a": False, "b": False}
    assert nw.holm({"a": 0.02}, m=3) == {"a": False}  # first step alpha / 3
    assert nw.holm({"a": 0.016}, m=3) == {"a": True}
    assert nw.holm({"c": 0.024}, m=2) == {"c": True} and nw.holm({"c": 0.026}, m=2) == {"c": False}


def test_holm_guards_m_and_nan() -> None:
    with pytest.raises(ValueError):
        nw.holm({"a": 0.01, "b": 0.01}, m=1)
    assert nw.holm({"a": math.nan, "b": 0.001}, m=2) == {"b": True, "a": False}
    assert nw.holm({"a": None, "b": 0.001}) == {"b": True, "a": False}
    assert nw.holm({"a": math.nan}, m=1) == {"a": False}


def test_mostly_day_direction() -> None:
    assert nw.mostly_day_direction(0.10, [0.04, 0.03])
    assert not nw.mostly_day_direction(0.10, [0.06, 0.03])  # one stratum keeps at least half
    assert not nw.mostly_day_direction(-0.10, [-0.2, -0.3])  # only a positive difference is labelled
    assert not nw.mostly_day_direction(0.10, [0.01, None])  # a stratum without a value: no label


def test_mde() -> None:
    z = 1.959963984540054 + 0.8416212335729143
    assert nw.mde_diff(1.0, 1.0, 100, 100) == pytest.approx(z * math.sqrt(0.02))
    assert nw.mde_mean(1.0, 1.3, 50) == pytest.approx(z * math.sqrt(1.3) / math.sqrt(50))
    assert nw.mde_diff(1.0, 1.0, 0, 5) == math.inf and nw.mde_mean(1.0, 1.0, 0) == math.inf
