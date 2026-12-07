"""False move at the NYSE open, absorbed and broken the other way (IDEA-20261207-nyse-open-absorption).

Pure functions, no I/O. The pre-open block is the high H and low L of 08:30-09:30 New York. If 09:30-10:00 first trades
below L, a buy stop at H works from the next 5m bar until 11:00 (a sweep of H mirrors this). The stop is the lowest
price since 09:30 minus 0.05 %, read from bars closed before the entry bar; target 1.5R; time exit 16:00.

As in ``session_stop_hunt`` the logic exists once, for a short (the high is swept, the entry is a sell stop at the
block low); a long is the same on negated prices. ``find_entry`` reads no price after the entry bar, so it can count
events without outcomes; ``manage`` alone computes a result. Costs are decimals of price per side (0.0007 = 0.07 %).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np

from tradedesk.analytics.catalyst_scalp import is_trading_day
from tradedesk.analytics.s16_modules import value_area, volume_profile
from tradedesk.analytics.session_stop_hunt import BAR_MS, HOUR_MS, MARKET_SIDE, STOP_BUFFER, Bars, walk
from tradedesk.analytics.tradfi_offhours import et_ms

TARGET_R = 1.5
MIN_RISK = 0.0028  # no trade with a narrower stop: the 0.14 % round trip would exceed 0.5R
POC_BINS = 24
MIN_EDGE_R = 0.10  # the card's threshold for E[R] net and for NYSE - placebo


@dataclass(frozen=True)
class Clock:
    """Times (ms UTC) of one day. Bars belong to a window by open time: block [block_start, open_at), sweep [open_at,
    sweep_end), entries before entry_end; an open trade closes at the close of the bar that ends at exit_at."""

    day: str
    block_start: int
    open_at: int
    sweep_end: int
    entry_end: int
    exit_at: int


def nyse_clock(day: date, shift_hours: int = 0, block_start: tuple[int, int] = (8, 30)) -> Clock:
    """The card's New York times on ``day`` (DST by zoneinfo), all moved by ``shift_hours`` for the placebo clocks."""
    s = shift_hours * HOUR_MS
    return Clock(
        day.isoformat(),
        et_ms(day, *block_start) + s,
        et_ms(day, 9, 30) + s,
        et_ms(day, 10, 0) + s,
        et_ms(day, 11, 0) + s,
        et_ms(day, 16, 0) + s,
    )


def split_days(start: date, end: date, holidays: Iterable[date]) -> tuple[list[date], list[date]]:
    """(NYSE trading days, Saturdays and Sundays) with ``start <= day <= end``; weekday holidays are in neither."""
    hol = frozenset(holidays)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    return [d for d in days if is_trading_day(d, hol)], [d for d in days if d.weekday() >= 5]


@dataclass(frozen=True)
class Entry:
    """A filled entry in short space (prices negated for a long); indices are into the day bars returned with it."""

    side: int  # +1 long (the block low was swept), -1 short
    level: float
    fill: float
    stop: float
    sweep_idx: int
    entry_idx: int
    live_bar: bool  # True: filled inside the entry bar; False: at its close

    @property
    def risk(self) -> float:
        return self.stop - self.fill

    @property
    def stop_pct(self) -> float:
        return self.risk / abs(self.fill)


def find_entry(
    bars: Bars, ck: Clock, *, level: str = "edge", trigger: str = "stop", min_risk: float = MIN_RISK, vol: np.ndarray | None = None
) -> tuple[Entry | None, Bars | None, str]:
    """The day's entry as (entry, day bars in short space, reason), without reading any price after the entry bar.

    ``level``: "edge" (far side of the block), "poc" (volume POC of the block, needs ``vol`` aligned with ``bars``) or
    "or30" (far side of the 09:30-10:00 range, active from 10:00). ``trigger``: "stop" (stop order at the level, filled
    at the open when the bar opens beyond it) or "close" (first close beyond the level). Reasons: ok, gap (a missing bar
    from the block to the time exit), no_sweep, both_first (one bar breaks both sides first), no_absorption,
    tiny_stop (risk below ``min_risk`` of the fill; the day is over), no_level (block without volume or range)."""
    i0 = int(np.searchsorted(bars.t, ck.block_start))
    n = (ck.exit_at - ck.block_start) // BAR_MS
    if i0 + n > bars.t.size or bars.t[i0] != ck.block_start or bars.t[i0 + n - 1] != ck.exit_at - BAR_MS:
        return None, None, "gap"
    day = bars.slice(i0, i0 + n)
    i_open, i_sweep, i_entry = ((x - ck.block_start) // BAR_MS for x in (ck.open_at, ck.sweep_end, ck.entry_end))
    hi, lo = float(day.h[:i_open].max()), float(day.low[:i_open].min())
    for k in range(i_open, i_sweep):
        up, dn = bool(day.h[k] > hi), bool(day.low[k] < lo)
        if up and dn:
            return None, None, "both_first"
        if up or dn:
            break
    else:
        return None, None, "no_sweep"
    side = 1 if dn else -1
    b = day.mirrored() if dn else day
    first = k + 1
    if level == "edge":
        lvl = -hi if dn else lo
    elif level == "or30":
        first = i_sweep
        lvl = float(b.low[i_open:i_sweep].min())
    elif level == "poc":
        if vol is None:
            raise ValueError("level='poc' needs vol")
        if hi <= lo:
            return None, None, "no_level"
        edges, v = volume_profile(day.low[:i_open], day.h[:i_open], vol[i0 : i0 + i_open], (hi - lo) / POC_BINS)
        poc = value_area(edges, v)[1]
        if not math.isfinite(poc):
            return None, None, "no_level"
        lvl = -poc if dn else poc
    else:
        raise ValueError(f"unknown level {level!r}")
    if trigger not in ("stop", "close"):
        raise ValueError(f"unknown trigger {trigger!r}")
    live = trigger == "stop"
    for j in range(first, i_entry):
        if not (b.low[j] <= lvl if live else b.c[j] < lvl):
            continue
        fill = min(lvl, float(b.o[j])) if live else float(b.c[j])
        extreme = float(b.h[i_open : j if live else j + 1].max())  # a live entry bar has not closed: its extreme is unknown
        e = Entry(side, lvl, fill, extreme + STOP_BUFFER * abs(extreme), k, j, live)
        return (e, b, "ok") if e.stop_pct >= min_risk else (None, None, "tiny_stop")
    return None, None, "no_absorption"


@dataclass(frozen=True)
class Result:
    exit_kind: str  # stop | stop_gap | target | time
    ambiguous: bool  # the order of events inside a 5m bar was assumed, not observed
    r_gross: float
    cost_r: float
    exit_idx: int

    @property
    def r_net(self) -> float:
        return self.r_gross - self.cost_r


def _walk_favourable(b: Bars, start: int, last: int, stop: float, target: float) -> tuple[float, str, int]:
    for j in range(start, last + 1):
        if b.o[j] >= stop:
            return float(b.o[j]), "stop_gap", j
        if b.low[j] <= target:
            return target, "target", j
        if b.h[j] >= stop:
            return stop, "stop", j
    return float(b.c[last]), "time", last


def manage(
    e: Entry, b: Bars, *, target_r: float = TARGET_R, runner: float = 0.0, favourable: bool = False, side_cost: float = MARKET_SIDE
) -> Result:
    """Outcome of ``e`` on the day bars returned with it. Unknown order inside a bar counts against the trade: a live
    entry bar that touches the stop is a loss at the stop and cannot pay the target; stop and target in one bar is a
    stop. ``favourable`` reads the same bars the other way (an upper bound). ``runner`` is the fraction kept after the
    target with its stop at the entry price until the time exit."""
    last = b.t.size - 1
    j0 = e.entry_idx
    target = e.fill - target_r * e.risk
    hit_stop = e.live_bar and bool(b.h[j0] >= e.stop)
    hit_target = e.live_bar and bool(b.low[j0] <= target)
    both = False
    if favourable and hit_target:
        px, kind, j = target, "target", j0
    elif favourable:
        px, kind, j = _walk_favourable(b, j0 + 1, last, e.stop, target)
    elif hit_stop:
        px, kind, j = e.stop, "stop", j0
    else:
        px, kind, both, j = walk(b, j0 + 1, last, e.fill, e.stop, target)
    rest = px
    if runner and kind == "target":
        rest = e.fill if b.h[j] >= e.fill else walk(b, j + 1, last, e.fill, e.fill, -math.inf)[0]
    exit_px = (1 - runner) * px + runner * rest
    cost = side_cost * (abs(e.fill) + abs(exit_px)) / e.risk
    return Result(kind, hit_stop or hit_target or both, (e.fill - exit_px) / e.risk, cost, j)


def verdict(mean: float, ci: tuple[float, float], diff: float, diff_ci: tuple[float, float]) -> tuple[str, str]:
    """The registered decision on net R (pooled mean, NYSE - placebo): confirmed, then rejected, then inconclusive."""
    if mean >= MIN_EDGE_R and ci[0] > 0 and diff >= MIN_EDGE_R and diff_ci[0] > 0:
        return "confirmed", "mean and difference >= 0.10R, both CIs above zero"
    why = []
    if ci[1] < MIN_EDGE_R:
        why.append("(a) upper CI of the mean < 0.10R")
    if diff <= 0:
        why.append("(b) NYSE - placebo <= 0")
        if diff_ci[1] >= MIN_EDGE_R and len(why) == 1:
            why.append("the difference CI does not exclude +0.10R")
    if why:
        return "rejected", "; ".join(why)
    return "inconclusive", "neither the confirmation nor a kill condition is met"


def hour_shares(bars: Bars, volume: np.ndarray, day: date) -> np.ndarray | None:
    """24 x 3 array for the 24 h from 12 h before to 12 h after 09:30 New York (row 12 is the first NYSE hour): share
    of the volume, share of the sum of squared 5m returns (open to close), hour range / 24 h range. None with a missing
    bar or a day without volume or movement."""
    t0 = et_ms(day, 9, 30) - 12 * HOUR_MS
    i = int(np.searchsorted(bars.t, t0))
    n = 24 * HOUR_MS // BAR_MS
    if i + n > bars.t.size or bars.t[i] != t0 or bars.t[i + n - 1] != t0 + (n - 1) * BAR_MS:
        return None
    d = bars.slice(i, i + n)
    v = volume[i : i + n].reshape(24, -1).sum(axis=1)
    rv = (np.log(d.c / d.o) ** 2).reshape(24, -1).sum(axis=1)
    rng = float(d.h.max() - d.low.min())
    if not (v.sum() > 0 and rv.sum() > 0 and rng > 0):
        return None
    hours = (d.h.reshape(24, -1).max(axis=1) - d.low.reshape(24, -1).min(axis=1)) / rng
    return np.column_stack([v / v.sum(), rv / rv.sum(), hours])
