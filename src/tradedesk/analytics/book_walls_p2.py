"""Order-book walls, item 2 of IDEA-20261114-book-walls: event definitions, controls, sweeps and power (pure).

Pre-registered 2026-12-24 (card section "Реєстрація п. 2 (2026-12-24)") before any price after a wall was read. Rows are
those of ``book_wall_event`` / ``book_depth_minute`` (schema 41) as dicts; 5-minute bars are dicts with ``ts`` (open, unix
ms), ``open``, ``high``, ``low``, ``close``. Times are unix ms unless a name says ``_s``; distances, returns and costs are
decimals (0.001 = 10 bp). No I/O, no clock: every function sees only what it is given, and nothing at time t depends on
data after the time the function is told it may look at (``asof`` / the bar close).

H1: a ``pulled_near`` bid wall (removed within ``NEAR_DIST`` of the mid) -> mid return over 15 / 60 / 240 min from the
first minute row after the close, minus the mean return of control minutes (same venue / symbol, same time of day
+-``CTRL_TOD_MIN``, same bin of the drawdown from the 60-min high, no event of the same group within +-``CTRL_EXCL_MIN``), split
by ``dist_open``: "born" (opened already within ``NEAR_DIST``: flicker at the touch) vs "approached" (the mid came to it).

H2: same-bar sweeps of confirmed 5-min swing levels (long: low pierced, close back above; short: mirror), bracket entry at
the sweep close, stop at the sweep extreme, target ``TARGET_R`` R, time exit after ``MAX_HOLD_BARS``; the sweep is
"absorbed" (treatment) when a wall of the defending side sat in the swept zone during the sweep bar and was consumed or
had lived >= ``LONG_LIFE_MS`` and was still there at the close, "control" when no wall of that side touched the zone.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from tradedesk.analytics.book_walls import GRACE_MS, NEAR_DIST

MINUTE_MS = 60_000
DAY_MS = 86_400_000
BAR_MS = 5 * MINUTE_MS


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp() * 1000)


# Windows (registered): events by close time in [start, EVENT_END); prices up to PRICE_END. Primary: Binance USD-M BTC and
# ETH, Binance spot BTC from the one regime of 2026-11-24 11:21 UTC. Secondary (outside the primary Holm families): spot ETH,
# new 375-ETH regime from the restart of 2026-11-25 11:21 UTC (item 1a passed). Bybit and Coinbase are not used.
REGIME_START = _ms("2026-11-24T11:21:00")
SPOT_ETH_START = _ms("2026-11-25T11:21:00")
EVENT_END = _ms("2026-12-23T00:00:00")
PRICE_END = _ms("2026-12-24T00:00:00")
SPLIT = _ms("2026-12-09T00:00:00")  # time split for robustness (first / second half)
PRIMARY: tuple[tuple[str, str], ...] = (("binanceusdm", "BTCUSDT"), ("binanceusdm", "ETHUSDT"), ("binance", "BTCUSDT"))
SECONDARY: tuple[tuple[str, str], ...] = (("binance", "ETHUSDT"),)
START_OF: dict[tuple[str, str], int] = {k: REGIME_START for k in PRIMARY} | {("binance", "ETHUSDT"): SPOT_ETH_START}

# H1
HORIZONS_MIN = (15, 60, 240)
CTRL_TOD_MIN = 30  # control minutes within +-30 min of the event's time of day, on any day of the window
DD_LOOKBACK_MIN = 60  # "same price distance": drawdown of the mid from its 60-min high, matched by quintile bin
DD_BINS = 5
MIN_CONTROLS = 5  # fewer matched control minutes -> the event is dropped (counted)
# "No event": no event of the same group entered within +-15 min of a control minute, at every horizon. An exclusion of
# +-horizon leaves no controls for "born" walls on USD-M BTC (~200 a day: median pool 3 at 60 min, 0 at 240 min in the
# blind counts of 2026-12-24), so it is a sensitivity reported where the pool is large enough.
CTRL_EXCL_MIN = 15
# H2
SWING_N = 3  # swing low: lower than the 3 bars before (strict) and not above the 3 after; known at the close of i + 3
LEVEL_MAX_AGE_BARS = 288  # a level not swept within 24 h of its confirmation expires
TARGET_R = 2.0
MAX_HOLD_BARS = 48  # 4 h
MIN_RISK = 0.0005  # stop distance below 5 bp of the entry: skipped (cost-dominated)
MAX_RISK = 0.02
ZONE_TOL = 0.0005  # the swept zone: [extreme x (1 - tol), level x (1 + tol)] for a low sweep (mirror for a high)
LONG_LIFE_MS = 10 * MINUTE_MS
PRE_MS = 10 * MINUTE_MS  # control: no wall of the side in the zone over [bar open - 10 min, bar close]
# Costs (per side, decimal): taker fee plus half the spread of the minute row at entry and exit.
FEE: dict[str, float] = {"binanceusdm": 0.00055, "binance": 0.0010}
# Power gate
Z_POWER = 0.841621  # 80 % power
H1_GATE_COST_SIDES = 2  # H1: the MDE of the excess return must not exceed the round-trip fee of the venue
H2_GATE_R = 0.30  # H2: the MDE of the treatment - control difference must not exceed 0.30 R
H2_SD_R_PRIOR = 1.3  # assumed SD of a -1 / +2 R bracket with a time exit, for the counts stage only
VOL_PRIOR: dict[str, float] = {"BTC": 0.50, "ETH": 0.70}  # assumed annual vol, for the counts stage only
MIN_EFF_EVENTS = 30  # fewer non-overlapping events in a group -> inconclusive regardless of the MDE
MIN_DAYS = 14


def base_of(symbol: str) -> str:
    return symbol.upper().removesuffix("USDT")


def wall_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """All columns of a wall row but ``id``, in a fixed order: equal keys = an exact duplicate."""
    return tuple((k, row[k]) for k in sorted(row) if k != "id")


def dedup_exact(rows: Iterable[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """(rows with exact duplicates dropped, keeping the lowest id; groups with duplicates; extra rows dropped)."""
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    extra: dict[tuple[Any, ...], int] = {}
    for r in sorted(rows, key=lambda x: x.get("id") or 0):
        k = wall_key(r)
        if k in seen:
            extra[k] = extra.get(k, 0) + 1
        else:
            seen[k] = dict(r)
    return list(seen.values()), len(extra), sum(extra.values())


def h1_group(row: Mapping[str, Any]) -> str | None:
    """'born' / 'approached' for a ``pulled_near`` bid wall, 'ask_born' / 'ask_approached' for an ask one (exploratory
    mirror), None otherwise. Born = ``dist_open`` <= ``NEAR_DIST`` (opened already at the touch)."""
    if row.get("reason") != "pulled_near":
        return None
    born = float(row["dist_open"]) <= NEAR_DIST
    g = "born" if born else "approached"
    return g if row.get("side") == "bid" else f"ask_{g}"


def entry_minute_ms(close_ms: int) -> int:
    """Start of the first whole minute after the close: its first book state is the earliest price known after it."""
    return (int(close_ms) // MINUTE_MS + 1) * MINUTE_MS


def nonoverlap(times_ms: Sequence[int], horizon_ms: int) -> list[int]:
    """Indices of a greedy non-overlapping subset in time order: an event is kept when it starts at or after the end
    (start + horizon) of the last kept one."""
    keep: list[int] = []
    last_end = -math.inf
    for i in sorted(range(len(times_ms)), key=lambda j: times_ms[j]):
        if times_ms[i] >= last_end:
            keep.append(i)
            last_end = times_ms[i] + horizon_ms
    return keep


def minute_of_day(ms: int) -> int:
    return int(ms % DAY_MS) // MINUTE_MS


def tod_close(a_ms: int, b_ms: int, tol_min: int = CTRL_TOD_MIN) -> bool:
    d = abs(minute_of_day(a_ms) - minute_of_day(b_ms))
    return min(d, 1440 - d) <= tol_min


def drawdown_60(mids: Mapping[int, float], t_ms: int, lookback_min: int = DD_LOOKBACK_MIN) -> float | None:
    """mid(t) / max(mid over [t - lookback, t]) - 1 (<= 0) from minute rows keyed by minute ms; None without mid(t) or
    with fewer than half the lookback minutes present. Reads nothing after t."""
    m = mids.get(t_ms)
    if m is None:
        return None
    window = [mids[t] for t in range(t_ms - lookback_min * MINUTE_MS, t_ms + 1, MINUTE_MS) if t in mids]
    if len(window) < (lookback_min + 1) / 2:
        return None
    return m / max(window) - 1.0


def quantile_edges(values: Sequence[float], bins: int = DD_BINS) -> list[float]:
    """Inner edges (bins - 1) of equal-count bins."""
    xs = sorted(values)
    if not xs:
        return []
    return [xs[min(len(xs) - 1, int(len(xs) * k / bins))] for k in range(1, bins)]


def bin_of(x: float, edges: Sequence[float]) -> int:
    return sum(1 for e in edges if x >= e)


def fwd_return(mids: Mapping[int, float], t_ms: int, horizon_min: int) -> float | None:
    a, b = mids.get(t_ms), mids.get(t_ms + horizon_min * MINUTE_MS)
    if a is None or b is None or a <= 0:
        return None
    return b / a - 1.0


def by_minute_of_day(candidates: Iterable[int]) -> dict[int, list[int]]:
    """Candidate minutes (ms) grouped by minute of day, for ``control_minutes``."""
    out: dict[int, list[int]] = {}
    for c in candidates:
        out.setdefault(minute_of_day(c), []).append(c)
    return out


def control_minutes(
    t_ms: int,
    horizon_min: int,
    candidates_by_mod: Mapping[int, Sequence[int]],
    event_times_sorted: Sequence[int],
    *,
    dd_bin: int | None = None,
    bins: Mapping[int, int] | None = None,
    excl_min: int | None = CTRL_EXCL_MIN,
) -> list[int]:
    """Control minutes for an event entered at ``t_ms``: candidate minutes (already restricted to the window, with a
    price at t and t + horizon; grouped by ``by_minute_of_day``) on another UTC day, within +-``CTRL_TOD_MIN`` of its
    time of day, with no event of the same group entered in (c - excl, c + excl) (``event_times_sorted`` ascending;
    ``excl_min=None`` = the horizon), and in the same drawdown bin when ``dd_bin`` / ``bins`` are given."""
    h = (horizon_min if excl_min is None else excl_min) * MINUTE_MS
    ev = event_times_sorted
    out: list[int] = []
    mod = minute_of_day(t_ms)
    pool = (c for d in range(-CTRL_TOD_MIN, CTRL_TOD_MIN + 1) for c in candidates_by_mod.get((mod + d) % 1440, ()))
    for c in pool:
        if c // DAY_MS == t_ms // DAY_MS:
            continue
        if dd_bin is not None and (bins is None or bins.get(c) != dd_bin):
            continue
        j = bisect.bisect_right(ev, c - h)
        if j < len(ev) and ev[j] < c + h:
            continue
        out.append(c)
    return out


def side_cost(venue: str, spread: float | None) -> float:
    """Cost of one taker side as a decimal of notional: fee + half the quoted spread (0 when unknown)."""
    return FEE[venue] + (float(spread) / 2.0 if spread is not None and spread > 0 else 0.0)


# ---- H2: swings and sweeps on 5-minute bars -------------------------------------------------------------------------


def swing_levels(bars: Sequence[Mapping[str, Any]], n: int = SWING_N) -> list[dict[str, Any]]:
    """Swing lows / highs with the index from which they are known (``known`` = i + n + 1: after the close of i + n)."""
    out: list[dict[str, Any]] = []
    for i in range(n, len(bars) - n):
        lo, hi = float(bars[i]["low"]), float(bars[i]["high"])
        left_lo = min(float(bars[k]["low"]) for k in range(i - n, i))
        right_lo = min(float(bars[k]["low"]) for k in range(i + 1, i + n + 1))
        left_hi = max(float(bars[k]["high"]) for k in range(i - n, i))
        right_hi = max(float(bars[k]["high"]) for k in range(i + 1, i + n + 1))
        if lo < left_lo and lo <= right_lo:
            out.append({"kind": "low", "idx": i, "known": i + n + 1, "price": lo})
        if hi > left_hi and hi >= right_hi:
            out.append({"kind": "high", "idx": i, "known": i + n + 1, "price": hi})
    return out


def sweeps(bars: Sequence[Mapping[str, Any]], n: int = SWING_N, max_age: int = LEVEL_MAX_AGE_BARS) -> list[dict[str, Any]]:
    """Same-bar sweeps: the first bar j >= known that trades past a swing level; a sweep when it closes back on the
    level's side (long for a low, short for a high), else the level is broken; either way the level ends there. A
    level untouched for ``max_age`` bars after it is known expires. Uses bars up to j only."""
    out: list[dict[str, Any]] = []
    for lv in swing_levels(bars, n):
        p = lv["price"]
        for j in range(lv["known"], min(len(bars), lv["known"] + max_age)):
            b = bars[j]
            lo, hi, cl = float(b["low"]), float(b["high"]), float(b["close"])
            if lv["kind"] == "low" and lo < p:
                if cl > p:
                    out.append({"idx": j, "ts": int(b["ts"]), "dir": "long", "level": p, "extreme": lo, "entry": cl})
                break
            if lv["kind"] == "high" and hi > p:
                if cl < p:
                    out.append({"idx": j, "ts": int(b["ts"]), "dir": "short", "level": p, "extreme": hi, "entry": cl})
                break
    out.sort(key=lambda s: (s["ts"], s["dir"], s["level"]))
    return out


def risk_ok(sw: Mapping[str, Any]) -> bool:
    risk = abs(float(sw["entry"]) - float(sw["extreme"])) / float(sw["entry"])
    return MIN_RISK <= risk <= MAX_RISK


def in_zone(price: float, sw: Mapping[str, Any], tol: float = ZONE_TOL) -> bool:
    lv, ex = float(sw["level"]), float(sw["extreme"])
    if sw["dir"] == "long":
        return ex * (1 - tol) <= price <= lv * (1 + tol)
    return lv * (1 - tol) <= price <= ex * (1 + tol)


def classify_sweep(sw: Mapping[str, Any], walls: Iterable[Mapping[str, Any]], bar_ms: int = BAR_MS) -> str:
    """'absorbed' / 'spoof' / 'control' / 'other' for a sweep, from the walls of its venue / symbol. Only what is known
    at the sweep bar's close t1 is used: a wall's close time and reason only when it closed by t1 (+ ``GRACE_MS`` for
    'consumed', whose trades may arrive up to 1 s late), otherwise only that it was still open at t1.

    absorbed: a defending-side wall (bid for a long, ask for a short) in the zone, overlapping the bar, that was
    consumed by t1 + grace, or opened at least ``LONG_LIFE_MS`` before t1 and was still open at t1.
    spoof: not absorbed, and such a wall was ``pulled_near`` within the bar.
    control: no defending-side wall in the zone overlapping [t0 - ``PRE_MS``, t1].
    other: the rest (short-lived or withdrawn walls in the zone)."""
    t0 = int(sw["ts"])
    t1 = t0 + bar_ms
    side = "bid" if sw["dir"] == "long" else "ask"
    near = [w for w in walls if w["side"] == side and in_zone(float(w["price"]), sw) and int(w["open_ms"]) <= t1]
    in_bar = [w for w in near if int(w["close_ms"]) >= t0]
    for w in in_bar:
        closed_by = int(w["close_ms"]) <= t1
        if w["reason"] == "consumed" and int(w["close_ms"]) <= t1 + GRACE_MS:
            return "absorbed"
        if not closed_by and int(w["open_ms"]) <= t1 - LONG_LIFE_MS:
            return "absorbed"
    if any(w["reason"] == "pulled_near" and int(w["close_ms"]) <= t1 for w in in_bar):
        return "spoof"
    if not any(int(w["close_ms"]) >= t0 - PRE_MS for w in near):
        return "control"
    return "other"


def covered(minutes_s: set[int], gaps_s: Mapping[int, int], t0_ms: int, t1_ms: int, *, allow_gaps: bool = True) -> bool:
    """True when every minute row in [t0, t1) exists (the collector was running); with ``allow_gaps=False`` also none
    reports a feed break. Breaks are mostly the planned reconnect of every collector window (~15 min, a few seconds
    long; walls survive it, ``book_wall_event.gaps``), so the primary rule allows them and the strict one is a
    sensitivity."""
    for t in range(t0_ms // MINUTE_MS * 60, t1_ms // 1000, 60):
        if t not in minutes_s or (not allow_gaps and gaps_s.get(t, 0) > 0):
            return False
    return True


def cost_in_r(entry: float, extreme: float, cost_rt: float) -> float:
    """A round-trip cost (decimal of notional) in R units of a bracket with its stop at ``extreme``."""
    return cost_rt * entry / abs(entry - extreme)


# ---- power ----------------------------------------------------------------------------------------------------------


def z_one_sided(alpha: float) -> float:
    """Upper quantile of the standard normal (bisection on erfc; no scipy)."""
    lo, hi = 0.0, 10.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if 0.5 * math.erfc(mid / math.sqrt(2)) > alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def mde(se: float, alpha: float = 0.05, m: int = 1) -> float:
    """Minimum detectable effect at 80 % power, one-sided, with the strictest Holm level alpha / m."""
    return (z_one_sided(alpha / m) + Z_POWER) * se


def horizon_sd(annual_vol: float, horizon_min: int) -> float:
    """SD of a log-return over ``horizon_min`` under an annual vol (365-day, 24 h market)."""
    return annual_vol * math.sqrt(horizon_min / (365 * 1440))


def n_for_mde(sd: float, target: float, alpha: float = 0.05, m: int = 1) -> int:
    """Independent observations needed for ``mde(sd / sqrt(n)) <= target``."""
    k = z_one_sided(alpha / m) + Z_POWER
    return math.ceil((k * sd / target) ** 2)
