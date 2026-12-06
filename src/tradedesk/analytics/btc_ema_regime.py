"""BTC daily regime at a trade's entry: close above / below EMA50 and the sign of the EMA50 slope (IDEA-20261030-demo-
setups-depth, registration «Демо проти плацебо — усі шорти до 29.11, режим BTC», 2026-12-06).

Pure functions, no I/O; times are ms UTC and passed in. A regime at time ``t`` reads only the daily bars closed at or
before ``t`` (open + bar length ≤ t), so bars after ``t`` never change it.

The slope is EMA50 now minus EMA50 ``slope_bars`` daily bars earlier. A one-bar slope is not used: EMA_t − EMA_{t−1} =
α·(close_t − EMA_{t−1}), so its sign almost always equals «close above EMA» and the split would carry no second axis.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from tradedesk.analytics.course_s14_ema import Bars, ema, segment_pos

EMA_N = 50
SLOPE_BARS = 10

__all__ = ["EMA_N", "SLOPE_BARS", "Regime", "ema_regimes", "regime_at", "regime_label"]


@dataclass(frozen=True)
class Regime:
    above: int  # +1 close above EMA50, −1 below (or equal), 0 undefined (too few bars)
    slope: int  # +1 EMA50 rising over ``slope_bars``, −1 falling (or flat), 0 undefined


def ema_regimes(b: Bars, n: int = EMA_N, slope_bars: int = SLOPE_BARS) -> tuple[np.ndarray, np.ndarray]:
    """Per daily bar i, computed on bars 0..i only: (above, slope) as int arrays of +1 / −1 / 0 (see :class:`Regime`).
    A data hole longer than the EMA's gap limit restarts the EMA (``segment_pos``)."""
    size = len(b)
    above = np.zeros(size, dtype=np.int64)
    slope = np.zeros(size, dtype=np.int64)
    if size == 0:
        return above, slope
    e = ema(b.c, n, segment_pos(b.t))
    ok = np.isfinite(e)
    above[ok] = np.where(b.c[ok] > e[ok], 1, -1)
    if size > slope_bars:
        prev = np.concatenate([np.full(slope_bars, np.nan), e[:-slope_bars]])
        ok2 = ok & np.isfinite(prev)
        slope[ok2] = np.where(e[ok2] > prev[ok2], 1, -1)
    return above, slope


def regime_at(open_ms: Sequence[int], above: Sequence[int], slope: Sequence[int], ts_ms: int, bar_ms: int) -> Regime:
    """Regime of the last daily bar closed at or before ``ts_ms``; ``Regime(0, 0)`` if none has closed."""
    i = int(np.searchsorted(np.asarray(open_ms, dtype=np.int64), ts_ms - bar_ms, side="right")) - 1
    return Regime(int(above[i]), int(slope[i])) if i >= 0 else Regime(0, 0)


def regime_label(r: Regime) -> str:
    """'above/up', 'above/down', 'below/up', 'below/down', or 'undefined' if either axis is 0."""
    if r.above == 0 or r.slope == 0:
        return "undefined"
    return f"{'above' if r.above > 0 else 'below'}/{'up' if r.slope > 0 else 'down'}"
