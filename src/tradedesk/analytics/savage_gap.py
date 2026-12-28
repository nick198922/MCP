"""Gap decomposition, item 10 of IDEA-20261219-savage-system ("Попередня реєстрація п. 10", 28.12).

Where is R lost between the author's BTC trades and the mechanical events of item 5: in the entry selection, in the
trade management or in the costs. Pure functions, no I/O: the runner (``scripts/verify_savage_gap.py``) passes the 1m
bars (``savage_setup_filter.Ohlc``), the entry minute, the levels and the session end in. Minutes are epoch minutes,
prices USD, distances and fees decimals (0.00055 = 0.055 %), R on the trade's risk (entry to stop), not on notional.

* ``Mgmt``: first target ``t1_r`` with share ``t1_share``, the rest to a ``runner_r`` target with the stop at entry,
  and an optional pre-T1 breakeven trigger ``be_r``: the bar whose favourable extreme reaches entry + be_r * R moves the
  stop to entry from the NEXT bar (the old stop still holds in that bar). ``be_r=None`` is the item-5 walk exactly
  (``savage_setup_filter.walk``); ``ITEM5`` and ``HIS`` are the registered (b) and (a).
* ``walk_mgmt``: bar walk (i) open beyond stop / target -> (ii) stop first -> (iii) T1 -> (ii') runner, from bar ``m``
  inclusive, targets and the BE trigger from ``first_target``; time exit at the close of ``end_minute``.
* ``Fees``: per-part fee on each fill's notional; targets (T1, runner) may differ from stops, breakeven and time exits.
* ``ci``: day-block bootstrap of the mean R (one arm) or of a paired difference over the union of the arms' days.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from tradedesk.analytics import savage_setup_filter as ssf


@dataclass(frozen=True)
class Mgmt:
    name: str
    t1_r: float
    t1_share: float
    runner_r: float = ssf.RUNNER_R
    be_r: float | None = None  # pre-T1 breakeven trigger in R; None: the stop moves to entry only after T1


ITEM5 = Mgmt("b_item5", ssf.T1_R, ssf.T1_SHARE, ssf.RUNNER_R, None)
HIS = Mgmt("a_his", 1.1, 0.8, ssf.RUNNER_R, 0.5)
# robustness of (a), one parameter at a time; every row is reported, none is chosen
HIS_VARIANTS: tuple[Mgmt, ...] = (
    Mgmt("a_be03", 1.1, 0.8, ssf.RUNNER_R, 0.3),
    Mgmt("a_be10", 1.1, 0.8, ssf.RUNNER_R, 1.0),
    Mgmt("a_no_be", 1.1, 0.8, ssf.RUNNER_R, None),
    Mgmt("a_t1_10", 1.0, 0.8, ssf.RUNNER_R, 0.5),
    Mgmt("a_t1_12", 1.2, 0.8, ssf.RUNNER_R, 0.5),
    Mgmt("a_share75", 1.1, 0.75, ssf.RUNNER_R, 0.5),
    Mgmt("a_share90", 1.1, 0.9, ssf.RUNNER_R, 0.5),
)


@dataclass(frozen=True)
class Fees:
    name: str
    entry: float
    target: float  # T1 and runner fills (limit orders)
    stop: float  # stop, breakeven and time exits


GROSS = Fees("gross", 0.0, 0.0, 0.0)
BYBIT_TAKER = Fees("bybit_taker", 0.00055, 0.00055, 0.00055)
BYBIT_MAKER = Fees("bybit_maker", 0.0002, 0.0002, 0.00055)
P5_TAKER = Fees("p5_taker", ssf.TAKER_FEE, ssf.TAKER_FEE, ssf.TAKER_FEE)
FEES: tuple[Fees, ...] = (GROSS, BYBIT_TAKER, BYBIT_MAKER, P5_TAKER)


def with_mgmt(lv: ssf.Levels, mg: Mgmt) -> ssf.Levels:
    """The same entry and stop, T1 and runner targets of ``mg``."""
    return ssf.Levels(
        lv.entry,
        lv.dn,
        lv.dist,
        lv.stop,
        lv.entry * (1 + _side(lv) * mg.t1_r * lv.dist),
        lv.entry * (1 + _side(lv) * mg.runner_r * lv.dist),
    )


def _side(lv: ssf.Levels) -> int:
    return 1 if lv.stop < lv.entry else -1


def given_levels(entry: float, stop: float, side: int, mg: Mgmt, max_dist: float = 0.03) -> ssf.Levels:
    """Levels of a trade with a given entry and stop (the author's): dist = d * (entry - stop) / entry, which must lie in
    (0, ``max_dist``]; otherwise ValueError (stop on the wrong side or implausible)."""
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    dist = side * (entry - stop) / entry
    if not 0 < dist <= max_dist:
        raise ValueError(f"stop distance {dist:.5f} outside (0, {max_dist}]")
    return ssf.Levels(entry, dist, dist, stop, entry * (1 + side * mg.t1_r * dist), entry * (1 + side * mg.runner_r * dist))


def fixed_levels(entry: float, side: int, dist: float, mg: Mgmt) -> ssf.Levels:
    """Levels with a fixed stop distance (H91-s043, and H106 where the author gave no stop)."""
    return given_levels(entry, entry * (1 - side * dist), side, mg, max_dist=max(dist, 0.03))


def fill_bar(bars: ssf.Ohlc, t0: int, prec: int, entry: float) -> int | None:
    """Entry bar of an author's trade: the first bar in [t0, t0 + prec] whose range holds his entry price (registration
    p. 10, "Ціни"); None if there is no such bar or a bar of the window is missing (the walk then starts at t0)."""
    for b in range(t0, t0 + max(prec, 0) + 1):
        try:
            _, h, lo, _ = bars.bar(b)
        except ssf.MissingBar:
            return None
        if lo <= entry <= h:
            return b
    return None


def walk_mgmt(
    bars: ssf.Ohlc, m: int, side: int, lv: ssf.Levels, end_minute: int, mg: Mgmt, *, first_target: int | None = None
) -> tuple[list[ssf.Fill], int | None]:
    """Bar walk of the registration with the management ``mg``. With ``mg.be_r`` None it equals ``ssf.walk``. Returns
    the fills and the T1 minute; reads bars m .. last exit bar only."""
    if end_minute < m:
        raise ValueError("end_minute lies before the entry bar")
    first_target = m if first_target is None else first_target
    beyond = ssf._beyond
    rest = round(1.0 - mg.t1_share, 12)
    be_px = None if mg.be_r is None else lv.entry * (1 + side * mg.be_r * lv.dist)
    fills: list[ssf.Fill] = []
    phase, open_share, t1_minute = 0, 1.0, None
    stop, at_be, arm = lv.stop, False, False
    for b in range(m, end_minute + 1):
        o, h, lo, c = bars.bar(b)
        adv, fav = (lo, h) if side > 0 else (h, lo)
        if phase == 0:
            kind = "be" if at_be else "stop"
            hit = False
            if beyond(o, stop, side, adverse=True):  # (i) open beyond the current stop
                fills.append(ssf.Fill(b, o, 1.0, "open_" + kind))
                return fills, t1_minute
            if b >= first_target and beyond(o, lv.t1, side, adverse=False):  # (i) open beyond T1: at T1
                fills.append(ssf.Fill(b, lv.t1, mg.t1_share, "open_t1"))
                hit = True
            else:
                if beyond(adv, stop, side, adverse=True):  # (ii) stop first
                    fills.append(ssf.Fill(b, stop, 1.0, kind))
                    return fills, t1_minute
                if b >= first_target and beyond(fav, lv.t1, side, adverse=False):  # (iii)
                    fills.append(ssf.Fill(b, lv.t1, mg.t1_share, "t1"))
                    hit = True
            if hit:
                phase, open_share, t1_minute = 1, rest, b
                if open_share <= 0:
                    return fills, t1_minute
                if beyond(adv, lv.entry, side, adverse=True):  # the same bar touched entry: the rest at 0
                    fills.append(ssf.Fill(b, lv.entry, rest, "be"))
                    return fills, t1_minute
                if beyond(fav, lv.runner, side, adverse=False):  # (ii') the same bar reached the runner target
                    fills.append(ssf.Fill(b, lv.runner, rest, "runner"))
                    return fills, t1_minute
            elif be_px is not None and not at_be and b >= first_target and beyond(fav, be_px, side, adverse=False):
                arm = True  # breakeven from the next bar
        else:  # after T1: stop = entry, target = runner
            if beyond(o, lv.entry, side, adverse=True):
                fills.append(ssf.Fill(b, o, rest, "open_be"))
                return fills, t1_minute
            if beyond(o, lv.runner, side, adverse=False):
                fills.append(ssf.Fill(b, lv.runner, rest, "open_runner"))
                return fills, t1_minute
            if beyond(adv, lv.entry, side, adverse=True):
                fills.append(ssf.Fill(b, lv.entry, rest, "be"))
                return fills, t1_minute
            if beyond(fav, lv.runner, side, adverse=False):
                fills.append(ssf.Fill(b, lv.runner, rest, "runner"))
                return fills, t1_minute
        if b == end_minute:  # (v) time exit
            fills.append(ssf.Fill(b, c, open_share, "time"))
        elif arm:
            stop, at_be, arm = lv.entry, True, False
    return fills, t1_minute


def gross_r(fills: Sequence[ssf.Fill], side: int, lv: ssf.Levels) -> float:
    return sum(f.share * side * (f.price - lv.entry) for f in fills) / (lv.entry * lv.dist)


def cost_r(fills: Sequence[ssf.Fill], lv: ssf.Levels, fees: Fees) -> float:
    """Sum(fee * fill notional) / (entry notional * dist); targets pay ``fees.target``, every other exit ``fees.stop``."""
    paid = fees.entry * lv.entry + sum((fees.target if f.kind in ssf.TARGET_KINDS else fees.stop) * f.share * f.price for f in fills)
    return paid / (lv.entry * lv.dist)


@dataclass(frozen=True)
class Outcome:
    gross: float
    costs: dict[str, float]  # fee name -> cost in R
    kinds: tuple[str, ...]
    last_minute: int

    def net(self, fees: str) -> float:
        return self.gross - self.costs[fees]


def simulate(
    bars: ssf.Ohlc,
    m: int,
    side: int,
    lv: ssf.Levels,
    end_minute: int,
    mg: Mgmt,
    *,
    first_target: int | None = None,
    fees: Sequence[Fees] = FEES,
) -> Outcome:
    lv = with_mgmt(lv, mg)
    fills, _ = walk_mgmt(bars, m, side, lv, end_minute, mg, first_target=first_target)
    return Outcome(
        gross_r(fills, side, lv), {f.name: cost_r(fills, lv, f) for f in fees}, tuple(f.kind for f in fills), max(f.minute for f in fills)
    )


def ci(arms: Sequence[Sequence[tuple[date, float]]], *, seed: int = 20261228, n_boot: int = 10_000, level: float = 0.95) -> ssf.Ci:
    """Mean R of one arm, or the paired difference arm 0 - arm 1, with the day-block bootstrap of ``ssf.day_block_ci``
    over the union of the days that hold a trade in any arm."""
    days = sorted({d for arm in arms for d, _ in arm})
    return ssf.day_block_ci([ssf.day_sums(days, arm) for arm in arms], seed=seed, n_boot=n_boot, level=level)
