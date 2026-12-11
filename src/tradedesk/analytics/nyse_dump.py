"""Savage Traderrr's stream 407 at the NYSE open as mechanical rules (IDEA-20261211-nyse-dump). Pure functions, no I/O.

A ``Day`` holds contiguous 1m bars of one New York day. The logic exists once, for a long; a short is the same on
negated prices (``flip``). Entries read nothing after the signal bar's close; ``walk`` alone computes an outcome.

- H1 ``dump_entry``: from 09:30 price runs at least ``thr`` away from the 09:30 open before 10:15; the first 1m close
  back through the POC of the volume profile since 09:30 (at least ``SETTLE`` minutes after the extreme) signals, the
  entry is the next open, the stop sits behind the extreme, the target is the near edge of the 09:00-09:30 block.
- H2 ``exhausted``: net taker selling on spot in the 5 minutes of the extreme is at most half of the worst earlier one.
- H3 ``break_entry``: the first 1m close outside the 09:00-09:30 block in 09:30-09:40, entry at the next open in the
  direction of the break, stop behind the other edge.

Costs are decimals of price per side (0.0007 = 0.07 %).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

BUFFER = 0.0002  # stop distance beyond the extreme or edge
MIN_RISK = 0.0025
BIN = 0.0002  # POC profile bin, share of the 09:30 open
SETTLE = 3  # minutes between the extreme and the signal
SIGNAL_FROM = 5  # no POC signal in the first minutes: the profile is empty
SIDE_COST = 0.0007


@dataclass(frozen=True)
class Day:
    """1m bars; ``i_open`` is the 09:30 bar. ``v`` is volume, ``net`` is taker buys minus taker sells (base units)."""

    o: np.ndarray
    h: np.ndarray
    low: np.ndarray
    c: np.ndarray
    v: np.ndarray
    i_open: int

    def flip(self) -> Day:
        return Day(-self.o, -self.low, -self.h, -self.c, self.v, self.i_open)


@dataclass(frozen=True)
class Entry:
    """Long-space prices (negated for a short). ``sig`` is the signal bar, the fill is the open of ``sig + 1``."""

    side: int
    sig: int
    fill: float
    stop: float
    target: float
    ext: int  # bar of the extreme (H1) or of the break (H3)

    @property
    def risk(self) -> float:
        return self.fill - self.stop

    @property
    def stop_pct(self) -> float:
        return self.risk / abs(self.fill)

    @property
    def rr(self) -> float:
        return (self.target - self.fill) / self.risk


class Profile:
    """Running volume-by-price histogram: each bar's volume spread evenly over the bins its range touches."""

    def __init__(self, width: float) -> None:
        self.w = width
        self.q: dict[int, float] = {}

    def add(self, low: float, high: float, vol: float) -> None:
        a, b = int(low // self.w), int(high // self.w)
        x = vol / (b - a + 1)
        for k in range(a, b + 1):
            self.q[k] = self.q.get(k, 0.0) + x

    def poc(self) -> float:
        """Centre of the fullest bin (the lowest one on a tie)."""
        k = max(sorted(self.q), key=lambda i: self.q[i])
        return (k + 0.5) * self.w


def dump_entry(d: Day, *, thr: float = 0.01, dump_min: int = 45, last_min: int = 90, min_rr: float = 1.0) -> tuple[Entry | None, str]:
    """The H1 entry as (entry, reason). Reasons: ok, no_dump, no_reclaim, tiny_stop, low_rr. One chance per day."""
    i0 = d.i_open
    ref = float(d.o[i0])
    for k in range(i0, i0 + dump_min):
        dn, up = float(d.low[k]) <= ref * (1 - thr), float(d.h[k]) >= ref * (1 + thr)
        if dn or up:
            break
    else:
        return None, "no_dump"
    if dn and up:
        return None, "no_dump"
    side = 1 if dn else -1
    x = d if dn else d.flip()
    prof = Profile(abs(ref) * BIN)
    prev_above = True
    for t in range(i0, i0 + last_min):
        prof.add(float(x.low[t]), float(x.h[t]), float(x.v[t]))
        above = float(x.c[t]) > prof.poc()
        crossed, prev_above = above and not prev_above, above
        if t <= k or t - i0 < SIGNAL_FROM or not crossed:
            continue
        ext = i0 + int(np.argmin(x.low[i0 : t + 1]))
        if t - ext < SETTLE:
            continue
        fill, lo = float(x.o[t + 1]), float(x.low[ext])
        e = Entry(side, t, fill, lo - BUFFER * abs(lo), float(x.low[i0 - 30 : i0].min()), ext)
        if e.stop_pct < MIN_RISK:
            return None, "tiny_stop"
        return (e, "ok") if e.rr >= min_rr else (None, "low_rr")
    return None, "no_reclaim"


def break_entry(d: Day, *, first_min: int = 10, target_r: float = 1.5) -> tuple[Entry | None, str]:
    """The H3 entry. Reasons: ok, no_break, tiny_stop."""
    i0 = d.i_open
    hi, lo = float(d.h[i0 - 30 : i0].max()), float(d.low[i0 - 30 : i0].min())
    for t in range(i0, i0 + first_min):
        c = float(d.c[t])
        if c > hi or c < lo:
            side = 1 if c > hi else -1
            x, far = (d, lo) if side > 0 else (d.flip(), -hi)
            fill, stop = float(x.o[t + 1]), far - BUFFER * abs(far)
            e = Entry(side, t, fill, stop, fill + target_r * (fill - stop), t)
            return (e, "ok") if e.stop_pct >= MIN_RISK else (None, "tiny_stop")
    return None, "no_break"


def exhausted(net: np.ndarray, e: Entry, i_open: int) -> bool | None:
    """H2: ``net`` is spot taker buys minus sells per minute (real sign). 5m bars from 09:30; compares the bar of the
    extreme with the worst earlier one, in the direction of the dump. None when the extreme is in the first 5m bar or
    nothing earlier was net against the trade."""
    n = (e.ext - i_open) // 5
    if n < 1:
        return None
    s = [-e.side * float(net[i_open + 5 * j : min(i_open + 5 * j + 5, e.sig + 1)].sum()) for j in range(n + 1)]
    worst = max(s[:-1])
    return None if worst <= 0 else s[-1] <= 0.5 * worst


def walk(d: Day, e: Entry, i_exit: int, *, target: float | None = None) -> tuple[float, str]:
    """(exit price in long space, kind). Stop before target in one bar; an open behind the stop exits at the open."""
    x = d if e.side > 0 else d.flip()
    tp = e.target if target is None else target
    for j in range(e.sig + 1, i_exit):
        if float(x.o[j]) <= e.stop:
            return float(x.o[j]), "stop"
        if float(x.low[j]) <= e.stop:
            return e.stop, "stop"
        if float(x.h[j]) >= tp:
            return tp, "target"
    return float(x.c[i_exit - 1]), "time"


def r_of(e: Entry, px: float, cost_in: float = SIDE_COST, cost_out: float = SIDE_COST) -> tuple[float, float]:
    """(gross R, costs in R)."""
    return (px - e.fill) / e.risk, (cost_in * abs(e.fill) + cost_out * abs(px)) / e.risk


def round_step(price: float) -> float:
    """The round-number grid nearest to 2 % of price among 1, 2, 5 x 10^k (46 000 -> 1 000)."""
    t = 0.02 * price
    k = 10.0 ** np.floor(np.log10(t))
    return float(min((m * k for m in (1.0, 2.0, 5.0, 10.0)), key=lambda s: abs(np.log(s / t))))


def near_round(extreme: float, entry: float, tol: float = 0.003) -> bool:
    """A round level lies between the extreme and the entry, or within ``tol`` of the entry (real prices)."""
    step = round_step(entry)
    lo, hi = min(extreme, entry * (1 - tol)), max(extreme, entry * (1 + tol))
    return bool(np.floor(hi / step) * step >= lo)
