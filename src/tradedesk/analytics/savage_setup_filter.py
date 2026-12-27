"""Setup with the entry filter, item 5 of IDEA-20261219-savage-system ("Реєстрація п. 5", 27.12, edition (2)).

Pure functions, no I/O: the runner (``scripts/verify_savage_setup_filter.py``) passes bars, factor inputs, the session
end and the funding rate in. Minutes are integer epoch minutes (``epoch_ms // 60_000``); the bar ``m`` opens at ``m``.
Prices in USD, rates and distances are decimals (0.0043 = 0.43 %), R is on the trade's risk (entry to stop), not on
notional.

* Base situation: ``c1_situation`` of item 4 at minute m inside ET [06:30, 12:30) of an NYSE day (``day_signals``),
  30-min same-side dedup counted from the last event accepted by dedup, reset per ET day (``dedup_events``).
* Order of operations (``select_trades``): signal -> dedup -> coverage (all 12 factors) -> tau -> one position.
* Trade (``simulate_trade``): market entry at open(m) (maker: limit at close(m-1), filled only if low(m) < L for a long),
  stop distance dist = max(d * (entry - ext * (1 - d * 0.0002)) / entry, s), stop / T1 / runner target from the entry,
  90 % at T1 = 1.5R, the rest to breakeven with a 3R target, time exit at the close of the 15:59 ET bar (12:59 on early
  closes); bar walk (i) -> (ii) -> (iii) -> (ii') from bar m inclusive, stop first; costs per part on its fill
  notional; Binance funding at 16:00 UTC on the share open at the start of that bar.
* Filter: linear score of the frozen model P (``linear_score``), tau rule of the registration (``tau_from_events``);
  P12 counts only walls with ``close_ms + GRACE_MS <= t0`` (``p5_walls``).
* Day-block bootstrap of Sum R / Sum n with days without trades, single arm or paired increment (``day_block_ci``).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from statistics import NormalDist

import numpy as np

from tradedesk.analytics import savage_entry_factors as sef
from tradedesk.analytics.book_walls import GRACE_MS
from tradedesk.analytics.savage_detector import EARLY_CLOSES

STOP_BUFFER = 0.0002  # ext * (1 - d * 0.0002)
S_STOP = 0.0043  # median of his BTC train stop distances (registration, "Угода")
T1_R = 1.5
RUNNER_R = 3.0
T1_SHARE = 0.9
TAKER_FEE = 0.0007  # per side, on the notional of each part
MAKER_FEE = 0.0002
DEDUP_MIN = 30
TAU_MIN_EVENTS = 100  # fewer snapshot events -> tau over all complete events (with 'warm')
FUNDING_HOUR_UTC = 16
SESSION_END_ET = (15, 59)
EARLY_END_ET = (12, 59)
# early closes: the calendar (2025-12-24, 2026-11-27, 2026-12-24) plus the 2025 ones the registration names for the
# descriptive train part (2025-07-03, 2025-11-28; the 2025 calendar of tradfi_offhours starts at 2025-12-24)
SHORT_DAYS: frozenset[date] = EARLY_CLOSES | {date(2025, 7, 3), date(2025, 11, 28)}
# NYSE holiday missing from savage_detector.HOLIDAYS that lies in the frozen tau day list (review B (2), 2): excluded by code
TAU_EXCLUDED_DAYS: frozenset[date] = frozenset({date(2025, 7, 4)})
TARGET_KINDS = frozenset({"t1", "open_t1", "runner", "open_runner"})  # limit orders: maker in the maker variant


class MissingBar(ValueError):
    """A 1m bar the trade walk needs is absent (the registration names no rule for it: the runner stops)."""


@dataclass(frozen=True)
class Ohlc:
    """1m bars keyed by epoch minute."""

    open: Mapping[int, float]
    high: Mapping[int, float]
    low: Mapping[int, float]
    close: Mapping[int, float]

    def bar(self, m: int) -> tuple[float, float, float, float]:
        o, h, lo, c = self.open.get(m), self.high.get(m), self.low.get(m), self.close.get(m)
        if o is None or h is None or lo is None or c is None:
            raise MissingBar(f"1m bar {sef.minute_dt(m):%Y-%m-%d %H:%M} UTC is missing")
        return o, h, lo, c


@dataclass(frozen=True)
class Levels:
    entry: float
    dn: float  # signed natural distance; < 0 when the entry is already beyond ext
    dist: float
    stop: float
    t1: float
    runner: float


@dataclass(frozen=True)
class Fill:
    minute: int
    price: float
    share: float
    kind: str  # stop, open_stop, t1, open_t1, be, open_be, runner, open_runner, time


@dataclass(frozen=True)
class TradeResult:
    minute: int
    side: int
    variant: str
    levels: Levels
    fills: tuple[Fill, ...]
    last_minute: int
    t1_minute: int | None
    r_gross: float
    cost_r: float
    funding_r: float
    funding_missing: bool

    @property
    def r_net(self) -> float:
        return self.r_gross - self.cost_r + self.funding_r


@dataclass(frozen=True)
class Event:
    minute: int
    side: int
    day: date  # ET date of the signal minute


# ---------------------------------------------------------------- calendar


def et_minute(day: date, hh: int, mm: int) -> int:
    return int(datetime(day.year, day.month, day.day, hh, mm, tzinfo=sef.ET).timestamp()) // 60


def session_end_minute(day: date, short_days: Iterable[date] = SHORT_DAYS) -> int:
    """Epoch minute of the bar 15:59 ET (12:59 ET on early closes) of the ET day ``day``: its close is the time exit."""
    hh, mm = EARLY_END_ET if day in frozenset(short_days) else SESSION_END_ET
    return et_minute(day, hh, mm)


def funding_minute(day: date) -> int:
    """Epoch minute of the Binance USD-M settlement at 16:00 UTC of ``day`` (entries 06:30-12:30 ET lie on that UTC
    date and the time exit is before the next settlement at 00:00 UTC)."""
    return int(datetime(day.year, day.month, day.day, FUNDING_HOUR_UTC, tzinfo=UTC).timestamp()) // 60


def tau_days(days: Iterable[str | date]) -> list[date]:
    """Frozen tau day list without ``TAU_EXCLUDED_DAYS`` (the list file stays frozen by its sha256)."""
    out = [d if isinstance(d, date) else date.fromisoformat(d) for d in days]
    return [d for d in out if d not in TAU_EXCLUDED_DAYS]


# ---------------------------------------------------------------- base situation


def day_signals(bars: Ohlc, day: date, holidays: Iterable[date]) -> list[tuple[int, int]]:
    """(minute, side) of every C1 situation with the entry minute inside ET [06:30, 12:30) of ``day``; reads bars <= m-1
    only (``sef.c1_situation``)."""
    hol = frozenset(holidays)
    if day.weekday() >= 5 or day in hol:
        return []
    a = et_minute(day, 6, 30)
    out = []
    for m in range(a, a + (sef.WIN_END_ET - sef.WIN_START_ET)):
        if not sef.in_session_window(m, hol):
            continue
        d = sef.c1_situation(bars.high, bars.low, bars.close, m)
        if d:
            out.append((m, d))
    return out


def dedup_events(signals: Iterable[tuple[int, int]], window_min: int = DEDUP_MIN) -> list[Event]:
    """Step (2): a signal of side d is kept if it is >= ``window_min`` minutes after the last kept signal of side d of
    the same ET day (counted by signal minute; reset daily). Later steps never feed back into this one."""
    out: list[Event] = []
    last: dict[tuple[date, int], int] = {}
    for m, d in sorted(signals):
        day = sef.et_day_and_minute(m)[0]
        k = (day, d)
        if k in last and m - last[k] < window_min:
            continue
        last[k] = m
        out.append(Event(m, d, day))
    return out


# ---------------------------------------------------------------- factors and score


def p5_walls(walls: Sequence[Mapping] | None, t0: int) -> list[Mapping] | None:
    """Walls item 5 may see at t0: ``close_ms + GRACE_MS <= t0`` (the fold classifies a closed wall with data up to
    ``close_ms + GRACE_MS``); the lower bound t0 - 30 min is applied by ``sef.book_factors``."""
    if walls is None:
        return None
    lim = t0 * sef.MINUTE_MS
    return [w for w in walls if w.get("close_ms") is not None and w["close_ms"] + GRACE_MS <= lim]


def p5_factors(
    t0: int,
    side: int,
    bars: sef.Bars1m,
    agg_um: Mapping | None,
    agg_spot: Mapping | None,
    book_rows: Mapping[int, Mapping],
    walls: Sequence[Mapping] | None,
) -> dict[str, float | None]:
    """P1-P12 at t0 for side ``side`` by the item-4 definitions, P12 on ``p5_walls`` (None = missing, never 0)."""
    x = sef.entry_factors(t0, side, bars, agg_um, agg_spot, book_rows, p5_walls(walls, t0))
    return {k: x[k] for k in sef.P_NAMES}


def complete_p(x: Mapping[str, float | None]) -> bool:
    return all(x.get(k) is not None and math.isfinite(x[k]) for k in sef.P_NAMES)  # type: ignore[arg-type]


def missing_reasons(x: Mapping[str, float | None]) -> list[str]:
    """Why an event is skipped, by source: 'aggTrades' (P1-P4, P6, P7), '1m' (P5), 'book_rows' (any of P8-P11: fold
    rows / warm-up), 'book_wall' (P12 only, P8-P11 present: the hourly wall file flagged bad or missing; critic C
    27.12, item 5). Empty list = complete."""
    miss = {k for k in sef.P_NAMES if x.get(k) is None or not math.isfinite(x[k])}  # type: ignore[arg-type]
    out = []
    if miss & {"P1", "P2", "P3", "P4", "P6", "P7"}:
        out.append("aggTrades")
    if "P5" in miss:
        out.append("1m")
    if miss & {"P8", "P9", "P10", "P11"}:
        out.append("book_rows")
    elif "P12" in miss:
        out.append("book_wall")
    return out


def snapshot_row(book_rows: Mapping[int, Mapping], t0: int) -> bool | None:
    """True if the fold row of t0-1 is usable and not from source 'warm' (snapshot epoch), False if it is 'warm',
    None without a usable row."""
    r = book_rows.get(t0 - 1)
    if not sef.usable_book_row(r):
        return None
    return r.get("source") != "warm"  # type: ignore[union-attr]


def linear_score(fit: sef.Fit, x: Mapping[str, float | None]) -> float:
    """``sef.score`` of one complete row: standardised by the train mean / SD, times beta without the intercept."""
    v = np.array([float(x[n]) for n in fit.names], dtype=float)  # type: ignore[arg-type]
    return float(((v - fit.mean) / fit.sd) @ fit.beta[1:])


def weighted_median(values: Sequence[float], weights: Sequence[float]) -> float:
    """Smallest value whose cumulative weight (ascending) reaches half of the total weight."""
    v, w = np.asarray(values, dtype=float), np.asarray(weights, dtype=float)
    if v.size == 0 or w.sum() <= 0:
        return float("nan")
    o = np.argsort(v, kind="stable")
    cw = np.cumsum(w[o])
    return float(v[o][int(np.searchsorted(cw, 0.5 * cw[-1] - 1e-12))])


@dataclass(frozen=True)
class TauResult:
    tau: float
    rule: str  # 'snapshot' or 'fallback_all' (< TAU_MIN_EVENTS snapshot events)
    n_used: int
    n_snapshot: int
    n_complete: int
    used: tuple[tuple[int, int], ...]  # (minute, side) of the events tau is the median of


def tau_from_events(rows: Iterable[tuple[int, int, float, bool | None]], min_events: int = TAU_MIN_EVENTS) -> TauResult:
    """Registered tau: median score of the complete train events whose fold row t0-1 is not 'warm' (``snapshot`` True);
    with fewer than ``min_events`` of them, the median over all complete events (with 'warm'). ``rows``: (minute, side,
    score, snapshot) of complete events after steps (1)-(3)."""
    allr = sorted(rows)
    snap = [r for r in allr if r[3] is True]
    use, rule = (snap, "snapshot") if len(snap) >= min_events else (allr, "fallback_all")
    tau = float(np.median([r[2] for r in use])) if use else float("nan")
    return TauResult(tau, rule, len(use), len(snap), len(allr), tuple((r[0], r[1]) for r in use))


# ---------------------------------------------------------------- the trade


def levels(entry: float, ext: float, side: int, s: float = S_STOP, t1_r: float = T1_R, runner_r: float = RUNNER_R) -> Levels:
    """dn = d * (entry - ext * (1 - d * 0.0002)) / entry, dist = max(dn, s), stop = entry * (1 - d * dist) (no abs)."""
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    dn = side * (entry - ext * (1 - side * STOP_BUFFER)) / entry
    dist = max(dn, s)
    return Levels(entry, dn, dist, entry * (1 - side * dist), entry * (1 + side * t1_r * dist), entry * (1 + side * runner_r * dist))


def _beyond(p: float, level: float, side: int, adverse: bool) -> bool:
    """Long: adverse = p <= level, favourable = p >= level; mirrored for a short."""
    return side * (p - level) <= 0 if adverse else side * (p - level) >= 0


def walk(
    bars: Ohlc, m: int, side: int, lv: Levels, end_minute: int, *, t1_share: float = T1_SHARE, first_target: int | None = None
) -> tuple[list[Fill], int | None]:
    """Bar walk (i) -> (ii) -> (iii) -> (ii') of the registration from bar ``m`` inclusive to ``end_minute``; targets are
    checked from ``first_target`` (default m; the maker variant passes m + 1). Returns the fills and the T1 minute."""
    if end_minute < m:
        raise ValueError("end_minute lies before the entry bar")
    first_target = m if first_target is None else first_target
    rest = round(1.0 - t1_share, 12)
    fills: list[Fill] = []
    phase, open_share, t1_minute = 0, 1.0, None
    for b in range(m, end_minute + 1):
        o, h, lo, c = bars.bar(b)
        adv, fav = (lo, h) if side > 0 else (h, lo)
        if phase == 0:
            hit = False
            if _beyond(o, lv.stop, side, adverse=True):  # (i) open beyond the stop
                fills.append(Fill(b, o, 1.0, "open_stop"))
                return fills, t1_minute
            if b >= first_target and _beyond(o, lv.t1, side, adverse=False):  # (i) open beyond T1: at T1, no improvement
                fills.append(Fill(b, lv.t1, t1_share, "open_t1"))
                hit = True
            else:
                if _beyond(adv, lv.stop, side, adverse=True):  # (ii) stop first, even if the bar also reached T1
                    fills.append(Fill(b, lv.stop, 1.0, "stop"))
                    return fills, t1_minute
                if b >= first_target and _beyond(fav, lv.t1, side, adverse=False):  # (iii)
                    fills.append(Fill(b, lv.t1, t1_share, "t1"))
                    hit = True
            if hit:
                phase, open_share, t1_minute = 1, rest, b
                if open_share <= 0:
                    return fills, t1_minute
                if _beyond(adv, lv.entry, side, adverse=True):  # (iii) the same bar touched entry: the rest at 0
                    fills.append(Fill(b, lv.entry, rest, "be"))
                    return fills, t1_minute
                if _beyond(fav, lv.runner, side, adverse=False):  # (ii') the same bar reached 3R
                    fills.append(Fill(b, lv.runner, rest, "runner"))
                    return fills, t1_minute
        else:  # (iv) after T1: stop = entry, target = 3R
            if _beyond(o, lv.entry, side, adverse=True):
                fills.append(Fill(b, o, rest, "open_be"))
                return fills, t1_minute
            if _beyond(o, lv.runner, side, adverse=False):
                fills.append(Fill(b, lv.runner, rest, "open_runner"))
                return fills, t1_minute
            if _beyond(adv, lv.entry, side, adverse=True):
                fills.append(Fill(b, lv.entry, rest, "be"))
                return fills, t1_minute
            if _beyond(fav, lv.runner, side, adverse=False):
                fills.append(Fill(b, lv.runner, rest, "runner"))
                return fills, t1_minute
        if b == end_minute:  # (v) time exit at the close of the 15:59 ET bar
            fills.append(Fill(b, c, open_share, "time"))
    return fills, t1_minute


def simulate_trade(
    bars: Ohlc,
    m: int,
    side: int,
    end_minute: int,
    *,
    variant: str = "taker",
    s: float = S_STOP,
    t1_r: float = T1_R,
    runner_r: float = RUNNER_R,
    t1_share: float = T1_SHARE,
    cost_mult: float = 1.0,
    taker_fee: float = TAKER_FEE,
    maker_fee: float = MAKER_FEE,
    maker_entry_fee: float = MAKER_FEE,
    funding_at: int | None = None,
    funding_rate: float | None = None,
) -> TradeResult | None:
    """One trade of event (m, side). ``variant`` 'taker': entry = open(m), every part pays ``taker_fee``. 'maker': limit
    at L = close(m-1), filled only if low(m) < L (long; high(m) > L short), otherwise None (no trade, no position);
    levels from L, only the stop in bar m (targets from m+1), targets pay ``maker_fee``, stops and the time exit
    ``taker_fee``, the entry ``maker_entry_fee``. Every fee is times ``cost_mult``. Cost in R = Sum(fee * fill notional)
    / (entry notional * dist). Funding: if m < ``funding_at`` <= last exit bar, R -= d * rate * share open at the start
    of that bar / dist (rate None -> 0 and ``funding_missing``). Reads bars m-1 .. last exit bar only."""
    if variant not in ("taker", "maker"):
        raise ValueError(f"variant must be 'taker' or 'maker', got {variant!r}")
    o_m, h_m, l_m, _ = bars.bar(m)
    _, h_p, l_p, c_p = bars.bar(m - 1)
    ext = l_p if side > 0 else h_p
    if variant == "taker":
        entry, first_target, entry_fee = o_m, m, taker_fee
    else:
        entry = c_p
        if not (l_m < entry if side > 0 else h_m > entry):
            return None
        first_target, entry_fee = m + 1, maker_entry_fee
    lv = levels(entry, ext, side, s, t1_r, runner_r)
    fills, t1_minute = walk(bars, m, side, lv, end_minute, t1_share=t1_share, first_target=first_target)
    r_gross = sum(f.share * side * (f.price - entry) for f in fills) / (entry * lv.dist)
    fee = lambda f: maker_fee if variant == "maker" and f.kind in TARGET_KINDS else taker_fee  # noqa: E731
    cost = cost_mult * (entry_fee * entry + sum(fee(f) * f.share * f.price for f in fills)) / (entry * lv.dist)
    last = max(f.minute for f in fills)
    fund, fmiss = 0.0, False
    if funding_at is not None and m < funding_at <= last:
        frac = 1.0 - sum(f.share for f in fills if f.minute < funding_at)
        if funding_rate is None:
            fmiss = True
        else:
            fund = -side * funding_rate * frac / lv.dist
    return TradeResult(m, side, variant, lv, tuple(fills), last, t1_minute, r_gross, cost, fund, fmiss)


# ---------------------------------------------------------------- pipeline


@dataclass
class Selection:
    trades: list[tuple[Event, TradeResult]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


def select_trades(
    events: Sequence[Event],
    covered: Callable[[Event], bool],
    passes: Callable[[Event], bool],
    simulate: Callable[[Event], TradeResult | None],
    *,
    one_position: bool = True,
) -> Selection:
    """Steps (3)-(5) after dedup, in time order: coverage (``covered``), tau (``passes``), one position of any side (an
    event at m' enters only if the last exit bar of the open position < m'; the 10 % rest blocks too). An unfilled maker
    limit (``simulate`` -> None) takes no position. ``simulate`` is called only for admitted events, so a decision at
    m' never reads anything after m' except through trades already closed before m'."""
    sel = Selection(counts=dict.fromkeys(("events", "no_cover", "below_tau", "blocked", "blocked_by_rest", "unfilled", "trades"), 0))
    c = sel.counts
    busy_until, t1_at = -1, None
    for e in sorted(events, key=lambda e: (e.minute, e.side)):
        c["events"] += 1
        if not covered(e):
            c["no_cover"] += 1
            continue
        if not passes(e):
            c["below_tau"] += 1
            continue
        if one_position and busy_until >= e.minute:
            c["blocked"] += 1
            if t1_at is not None and t1_at < e.minute:
                c["blocked_by_rest"] += 1
            continue
        r = simulate(e)
        if r is None:
            c["unfilled"] += 1
            continue
        sel.trades.append((e, r))
        c["trades"] += 1
        busy_until, t1_at = r.last_minute, r.t1_minute
    return sel


# ---------------------------------------------------------------- inference


def day_sums(days: Sequence[date], trades: Iterable[tuple[date, float]]) -> tuple[np.ndarray, np.ndarray]:
    """Per-day Sum R and n over ``days`` (days without trades are 0 / 0); a trade on a day outside ``days`` raises."""
    idx = {d: i for i, d in enumerate(days)}
    r, n = np.zeros(len(days)), np.zeros(len(days))
    for d, x in trades:
        r[idx[d]] += x
        n[idx[d]] += 1
    return r, n


@dataclass(frozen=True)
class Ci:
    point: float
    lo: float
    hi: float
    n: int
    n_dropped: int
    n_boot: int


def day_block_ci(arms: Sequence[tuple[np.ndarray, np.ndarray]], *, seed: int = 20261227, n_boot: int = 10_000, level: float = 0.975) -> Ci:
    """Percentile day-block bootstrap of Sum R / Sum n (one arm) or of its difference arm 0 - arm 1 (paired: the same
    drawn days for both). Every day of the sample, with or without trades, is a block. A draw with 0 trades in any arm
    is dropped and counted. ``n`` = trades of arm 0."""
    if len(arms) not in (1, 2):
        raise ValueError("one or two arms")
    n_days = len(arms[0][0])
    if any(len(r) != n_days or len(k) != n_days for r, k in arms):
        raise ValueError("arms must share the day list")

    def stat(rs: list[np.ndarray], ns: list[np.ndarray]) -> np.ndarray:
        ratio = [r / np.where(n > 0, n, 1) for r, n in zip(rs, ns, strict=True)]
        return ratio[0] if len(ratio) == 1 else ratio[0] - ratio[1]

    tot_n = [float(k.sum()) for _, k in arms]
    point = (
        float("nan") if min(tot_n) == 0 else float(stat([np.array([r.sum()]) for r, _ in arms], [np.array([k.sum()]) for _, k in arms])[0])
    )
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n_days, size=(n_boot, n_days)) if n_days else np.zeros((n_boot, 0), dtype=int)
    rs = [r[idx].sum(1) for r, _ in arms]
    ns = [k[idx].sum(1) for _, k in arms]
    ok = np.all(np.vstack([n > 0 for n in ns]), axis=0)
    vals = stat([r[ok] for r in rs], [n[ok] for n in ns])
    q = (1 - level) / 2
    lo, hi = (float(np.quantile(vals, q)), float(np.quantile(vals, 1 - q))) if vals.size else (float("nan"), float("nan"))
    return Ci(point, lo, hi, int(tot_n[0]), int(n_boot - ok.sum()), n_boot)


def mde(sd: float, design: float, n: int) -> float:
    """MDE of the registration: 3.08 * SD * sqrt(design) / sqrt(n) (two-sided 97.5 %, power 80 %)."""
    return float("nan") if n <= 0 else 3.08 * sd * math.sqrt(design) / math.sqrt(n)


def power_reject(mean: float, sd: float, design: float, n: int) -> float:
    """P(upper bound of the two-sided 97.5 % CI < 0) at true mean ``mean`` < 0: Phi((-mean - 2.24 SE) / SE)."""
    if n <= 0:
        return float("nan")
    se = sd * math.sqrt(design) / math.sqrt(n)
    return float(NormalDist().cdf((-mean - 2.24 * se) / se))
