"""S14: is the trend condition still met on the entry candle? (weekly audit 08.12, bookkeeping, no R).

The S14 detector (``course_s14_ema.find_signals(..., "sweep")``) checks ``trend_ok`` on the bar of the impulse peak k
(up to ``impulse_bars`` bars before the signal), while the comment shown to the owner says «тренд висхідний — 10+
закриттів за EMA21, EMA21 росте…» as if it held at entry. This module recomputes the trend on the signal bar i (the entry
is at its close) from the candles the live scan saw. Registration: ``docs/ideas/IDEA-20261030-demo-setups-depth.md``,
section «Попередня реєстрація: S14, гілка 1d і trend_ok на свічці входу», part C. Pure functions, no I/O: the candles
come in, and only bars that open at or before ``signal_ts`` are used (time is the parameter).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from statistics import median

import numpy as np

from .course_s14_ema import Bars, Params, find_signals, indicators, trend_ok
from .demo_vs_backtest import LIVE_WINDOW

SHARE_LARGE = 0.20  # registered: >= 20 % of a side's reproduced trades with trend_ok false on the entry bar


@dataclass(frozen=True)
class EntryTrend:
    reproduced: bool  # the detector gives an S14 signal on the signal bar of this window
    at_entry: bool | None  # trend_ok on the signal bar i (None: the bar is not in the candles)
    at_prev: bool | None  # trend_ok on bar i - 1
    at_peak: bool | None  # trend_ok on the impulse peak k (True for every reproduced signal)
    run_entry: int | None  # closes in a row above EMA21 up to bar i
    mid_rising_entry: bool | None  # EMA21 rising (in the trade's direction) on bar i
    bars_from_peak: int | None  # i - k


NONE = EntryTrend(False, None, None, None, None, None, None)


def window_upto(bars: Bars, signal_ts: int, window: int = LIVE_WINDOW) -> Bars | None:
    """The last ``window`` bars opening at or before ``signal_ts``; None when the signal bar is not among them."""
    j = int(np.searchsorted(bars.t, signal_ts, side="right"))
    if j == 0 or int(bars.t[j - 1]) != signal_ts:
        return None
    return bars.slice(max(0, j - window), j)


def entry_trend(bars: Bars, side: str, signal_ts: int, p: Params, window: int = LIVE_WINDOW) -> EntryTrend:
    """Trend flags of one S14 trade on its signal bar (module docstring). ``bars``: candles of the trade's timeframe;
    bars after ``signal_ts`` are ignored. ``side``: 'long' or 'short' (shorts on the mirrored bars, as ``s14_all``)."""
    if side not in ("long", "short"):
        raise ValueError(side)
    win = window_upto(bars, signal_ts, window)
    if win is None or len(win) < 2:
        return NONE
    bb = win if side == "long" else win.mirrored()
    ind = indicators(bb, p)
    i = len(bb) - 1
    sig = next((s for s in find_signals(bb, ind, p, variant="sweep") if s.idx == i), None)
    k = sig.hi_idx if sig is not None else int(ind.hi_idx[i])
    return EntryTrend(
        reproduced=sig is not None,
        at_entry=trend_ok(ind, i, p),
        at_prev=trend_ok(ind, i - 1, p),
        at_peak=trend_ok(ind, k, p) if k >= 0 else None,
        run_entry=int(ind.above_run[i]),
        mid_rising_entry=bool(ind.e_mid[i] > ind.e_mid[i - 1]),
        bars_from_peak=(i - k) if k >= 0 else None,
    )


@dataclass(frozen=True)
class TrendCount:
    n: int  # trades counted
    no_data: int  # signal bar not in the candles
    not_reproduced: int  # candles there, detector gives no signal on that bar (outside the share)
    reproduced: int
    off_entry: int  # reproduced with trend_ok false on the entry bar
    off_prev: int  # ... on the bar before it
    off_both: int  # off on the entry bar and on the bar before it (the trend was gone before the entry bar)
    off_entry_only: int  # off on the entry bar, met on the bar before it (the entry bar itself breaks it)
    off_prev_only: int  # off on the bar before, met again on the entry bar
    run_broken: int  # ... closes in a row above EMA21 < trend_bars on the entry bar
    mid_not_rising: int  # ... EMA21 not rising on the entry bar
    peak_not_ok: int  # reproduced with trend_ok false on the peak: must be 0 (code check)
    from_peak_median: float | None
    from_peak_max: int | None

    @property
    def share(self) -> float | None:
        return self.off_entry / self.reproduced if self.reproduced else None

    @property
    def large(self) -> bool | None:
        s = self.share
        return None if s is None else s >= SHARE_LARGE


def count(results: Iterable[EntryTrend], trend_bars: int) -> TrendCount:
    rs = list(results)
    rep = [r for r in rs if r.reproduced]
    gaps = [r.bars_from_peak for r in rep if r.bars_from_peak is not None]
    return TrendCount(
        n=len(rs),
        no_data=sum(1 for r in rs if r.at_entry is None),
        not_reproduced=sum(1 for r in rs if not r.reproduced and r.at_entry is not None),
        reproduced=len(rep),
        off_entry=sum(1 for r in rep if r.at_entry is False),
        off_prev=sum(1 for r in rep if r.at_prev is False),
        off_both=sum(1 for r in rep if r.at_entry is False and r.at_prev is False),
        off_entry_only=sum(1 for r in rep if r.at_entry is False and r.at_prev is True),
        off_prev_only=sum(1 for r in rep if r.at_entry is True and r.at_prev is False),
        run_broken=sum(1 for r in rep if (r.run_entry or 0) < trend_bars),
        mid_not_rising=sum(1 for r in rep if r.mid_rising_entry is False),
        peak_not_ok=sum(1 for r in rep if r.at_peak is not True),
        from_peak_median=float(median(gaps)) if gaps else None,
        from_peak_max=max(gaps) if gaps else None,
    )


DAY_MS = 86_400_000


def finite_rows(t_ms: np.ndarray, r: np.ndarray) -> tuple[np.ndarray, int]:
    """Part A.3 bookkeeping: (R of the rows with a finite R, in time order; UTC days of those same rows). A row with
    R = NaN drops out of both, so the day count matches n."""
    t = np.asarray(t_ms, dtype=np.int64)
    v = np.asarray(r, dtype=float)
    order = np.argsort(t, kind="stable")
    t, v = t[order], v[order]
    fin = np.isfinite(v)
    return v[fin], int(np.unique(t[fin] // DAY_MS).size)


def non_overlapping_windows(n: int, size: int) -> int:
    """How many disjoint windows of ``size`` fit in ``n`` rows (the rolling band's independent count)."""
    return n // size if size > 0 else 0


def count_text(label: str, c: TrendCount) -> str:
    """One Ukrainian line (no R)."""
    if not c.reproduced:
        return f"{label}: n {c.n}, відтворено 0 (немає свічки {c.no_data}, детектор не дав сигналу {c.not_reproduced})"
    share = c.share or 0.0
    flag = "ВЕЛИКА (≥ 20 %)" if c.large else "мала (< 20 %)"
    med = "—" if c.from_peak_median is None else f"{c.from_peak_median:g}"
    return (
        f"{label}: n {c.n}, відтворено {c.reproduced} (немає свічки {c.no_data}, не відтворено {c.not_reproduced}); "
        f"trend_ok невиконано на свічці входу {c.off_entry} ({share:.0%}, {flag}), на попередній {c.off_prev} "
        f"(хибний на обох {c.off_both}, лише на вході {c.off_entry_only}, лише на попередній {c.off_prev_only}); "
        f"серія закриттів за EMA21 обірвана {c.run_broken}, EMA21 не росте {c.mid_not_rising}; "
        f"від вершини імпульсу свічок: медіана {med}, макс. {c.from_peak_max}; перевірка: trend_ok на вершині хибний {c.peak_not_ok}"
    )
