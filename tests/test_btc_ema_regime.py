import numpy as np

from tradedesk.analytics.btc_ema_regime import Regime, ema_regimes, regime_at, regime_label
from tradedesk.analytics.course_s14_ema import Bars

DAY = 86_400_000


def _bars(closes: list[float], t0: int = 0) -> Bars:
    c = np.asarray(closes, dtype=float)
    t = t0 + np.arange(c.size, dtype=np.int64) * DAY
    return Bars(t, c, c, c, c, DAY)


def test_rising_series_is_above_and_up() -> None:
    b = _bars([100.0 + i for i in range(80)])
    above, slope = ema_regimes(b, n=50, slope_bars=10)
    assert above[:49].tolist() == [0] * 49  # EMA undefined before 50 bars
    assert slope[:59].tolist() == [0] * 59  # slope needs the EMA 10 bars earlier
    assert set(above[49:].tolist()) == {1}
    assert set(slope[59:].tolist()) == {1}


def test_falling_series_is_below_and_down() -> None:
    b = _bars([300.0 - 2 * i for i in range(80)])
    above, slope = ema_regimes(b, n=50, slope_bars=10)
    assert set(above[50:].tolist()) == {-1}
    assert set(slope[60:].tolist()) == {-1}


def test_drop_after_rise_flips_close_before_slope() -> None:
    # 70 rising bars, then a crash below the EMA: close is below at once, the 10-bar slope stays up for a while
    closes = [100.0 + i for i in range(70)] + [120.0] * 3
    b = _bars(closes)
    above, slope = ema_regimes(b, n=50, slope_bars=10)
    assert above[-1] == -1
    assert slope[-1] == 1
    assert regime_label(Regime(int(above[-1]), int(slope[-1]))) == "below/up"


def test_regime_at_uses_last_closed_bar_only() -> None:
    b = _bars([100.0 + i for i in range(80)])
    above, slope = ema_regimes(b)
    t = [int(x) for x in b.t]
    # at the open of bar 70 (= close of bar 69) the regime is that of bar 69; inside bar 70 too
    assert regime_at(t, above, slope, t[70], DAY) == Regime(int(above[69]), int(slope[69]))
    assert regime_at(t, above, slope, t[70] + DAY - 1, DAY) == Regime(int(above[69]), int(slope[69]))
    assert regime_at(t, above, slope, t[0] + DAY - 1, DAY) == Regime(0, 0)


def test_no_lookahead_bars_after_t_do_not_change_regime() -> None:
    base = [100.0 + i for i in range(70)]
    b1 = _bars(base + [170.0, 171.0, 172.0])
    b2 = _bars(base + [10.0, 5.0, 1.0])  # the future after bar 69 differs completely
    t_entry = int(b1.t[70])  # entry at the close of bar 69
    r1 = regime_at([int(x) for x in b1.t], *ema_regimes(b1), t_entry, DAY)
    r2 = regime_at([int(x) for x in b2.t], *ema_regimes(b2), t_entry, DAY)
    assert r1 == r2 == Regime(1, 1)


def test_label_undefined() -> None:
    assert regime_label(Regime(0, 1)) == "undefined"
    assert regime_label(Regime(1, 0)) == "undefined"
    assert regime_label(Regime(-1, -1)) == "below/down"
