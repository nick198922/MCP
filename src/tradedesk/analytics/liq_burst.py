"""Liquidation-burst trigger (card IDEA-20261231-liq-burst-maker-bid, step 0; standing item 661).

Pure functions, no I/O. Time is unix seconds and always a parameter.

- A *burst trigger* fires at the first second where the rolling 60-second sum of liquidation USD of one symbol and
  one side crosses the threshold from below (the crossing instant, not the first liquidation of the burst: a
  60-second sum is known only when it is reached, triage item 4 of the card). The next trigger of the same series
  comes no earlier than ``refractory_s`` (30 min) after the previous one; a crossing inside that pause is skipped
  and does not restart it.
- *Clean hours* follow the rule of ``scripts/verify_ws_ipv4.py`` (``analytics.ws_ipv4_check.clean_hours``): a
  complete hour whose Binance liquidation-stream journal row exists with ``connected_s >= 3300``, and so does the
  previous hour's. A trigger in any other hour is dropped (and counted): the stream may have missed liquidations.
  Triggers are found on all seconds first and split by hour afterwards, so the 30-min pause also runs from a
  dropped trigger (a crossing within 30 min after it is skipped, not promoted).
- Control minutes for the power estimate are random minutes at the same UTC minute of day on other days, away from
  every trigger: the estimate never reads prices after an event.
"""

from __future__ import annotations

import bisect
import math
import random
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from tradedesk.analytics import ws_ipv4_check

WINDOW_S = 60
REFRACTORY_S = 1800
HOUR = 3600
DAY = 86400
Z_MDE = 2.8  # two-sided alpha 0.05, power 0.80


@dataclass(frozen=True)
class Trigger:
    ts: int  # unix s, the second at which the rolling sum crossed the threshold
    sum_usd: float  # rolling sum at that second (>= threshold)


def per_second(rows: Iterable[tuple[int, float]]) -> list[tuple[int, float]]:
    """(second, USD) rows -> one row per second (USD summed), sorted by time; non-finite or non-positive USD is
    left out."""
    acc: dict[int, float] = {}
    for ts, usd in rows:
        u = float(usd)
        if math.isfinite(u) and u > 0:
            acc[int(ts)] = acc.get(int(ts), 0.0) + u
    return sorted(acc.items())


def rolling_sums(seconds: Sequence[tuple[int, float]], window_s: int = WINDOW_S) -> list[tuple[int, float, float]]:
    """For each second with a row: (t, S(t), S(t - 1)), S(t) = USD in seconds [t - window_s + 1, t]. ``seconds``
    must be sorted and unique (``per_second``). S(t - 1) is the sum one second earlier, so ``S(t-1) < thr <= S(t)``
    is an upward crossing at t (the sum only rises when a row arrives)."""
    out: list[tuple[int, float, float]] = []
    lo = 0
    total = 0.0
    for t, v in seconds:
        total += v
        while seconds[lo][0] <= t - window_s:
            total -= seconds[lo][1]
            lo += 1
        # S(t - 1) covers [t - window_s, t - 1]: the current window minus the row at t, plus the row at t - window_s
        prev = total - v
        j = lo - 1
        if j >= 0 and seconds[j][0] == t - window_s:
            prev += seconds[j][1]
        out.append((t, max(total, 0.0), max(prev, 0.0)))
    return out


def triggers(
    seconds: Sequence[tuple[int, float]],
    threshold: float,
    window_s: int = WINDOW_S,
    refractory_s: int = REFRACTORY_S,
) -> list[Trigger]:
    """Upward crossings of ``threshold`` by the rolling ``window_s`` sum, at least ``refractory_s`` apart."""
    if threshold <= 0:
        raise ValueError("threshold must be positive")
    out: list[Trigger] = []
    last: int | None = None
    for t, s, prev in rolling_sums(seconds, window_s):
        if s >= threshold and prev < threshold and (last is None or t - last >= refractory_s):
            out.append(Trigger(t, s))
            last = t
    return out


def clean_hour_set(binance_journal: Mapping[int, tuple[float, int]], start: int, end: int, now: float) -> set[int]:
    """Clean hours in [start, end) by the rule of ``verify_ws_ipv4`` (``ws_ipv4_check.clean_hours``).
    ``binance_journal`` is ``{hour_ts: (connected_s, failures)}`` of ``liquidation_stream_hour`` exchange 'binance'."""
    return set(ws_ipv4_check.clean_hours({ws_ipv4_check.LIQ_REF: binance_journal}, start, end, now))


def split_clean(trigs: Iterable[Trigger], clean: set[int]) -> tuple[list[Trigger], list[Trigger]]:
    """(kept, dropped): a trigger is kept when the hour of its second is clean."""
    kept: list[Trigger] = []
    dropped: list[Trigger] = []
    for tr in trigs:
        (kept if tr.ts - tr.ts % HOUR in clean else dropped).append(tr)
    return kept, dropped


def nonempty_minute_median(seconds: Iterable[tuple[int, float]]) -> float | None:
    """Median USD of the UTC minutes that have at least one row (the base of the ``k x median`` alt thresholds);
    None without rows."""
    mins: dict[int, float] = {}
    for t, v in seconds:
        mins[t - t % 60] = mins.get(t - t % 60, 0.0) + v
    return statistics.median(mins.values()) if mins else None


def per_week(n: int, hours: int) -> float | None:
    """Events per 168 hours of observation; None for no hours."""
    return None if hours <= 0 else n * 168.0 / hours


def project(n: int, hours_observed: int, weeks: float) -> float | None:
    """Expected count in ``weeks`` of calendar time at the observed rate (hours_observed = every hour of the window,
    clean or not, because the forward drops unclean hours too)."""
    return None if hours_observed <= 0 else n * weeks * 168.0 / hours_observed


def away_from(minutes: Iterable[int], exclude_ts: Iterable[int], exclude_s: int = HOUR) -> list[int]:
    """The minutes (input order) farther than ``exclude_s`` from every ``exclude_ts``."""
    excl = sorted(int(x) for x in exclude_ts)
    out: list[int] = []
    for m in minutes:
        i = bisect.bisect_left(excl, int(m) - exclude_s)
        if not (i < len(excl) and excl[i] <= int(m) + exclude_s):
            out.append(int(m))
    return out


def control_minutes(
    event_ts: Sequence[int],
    candidates: Iterable[int],
    exclude_ts: Iterable[int],
    per_event: int,
    seed: int,
    exclude_s: int = HOUR,
) -> list[int]:
    """Random control minutes: for each event, up to ``per_event`` candidate minutes (unix s, minute starts) with the
    same UTC minute of day on another day, none within ``exclude_s`` of any ``exclude_ts`` (both sides: no minute
    near a trigger, so no post-event price is read). Deterministic for a seed; candidates are drawn without
    replacement per event."""
    by_mod: dict[int, list[int]] = {}
    for m in away_from(sorted(set(int(c) for c in candidates)), exclude_ts, exclude_s):
        by_mod.setdefault(m % DAY, []).append(m)
    rng = random.Random(seed)
    out: list[int] = []
    for e in event_ts:
        mod = (int(e) - int(e) % 60) % DAY
        pool = [m for m in by_mod.get(mod, []) if m // DAY != int(e) // DAY]
        out.extend(rng.sample(pool, min(per_event, len(pool))))
    return out


def moves(mids: Mapping[int, float], minutes: Iterable[int], horizon_s: int = 900) -> list[float]:
    """Simple returns mid(m + horizon) / mid(m) - 1 for the minutes where both mids exist and are positive."""
    out: list[float] = []
    for m in minutes:
        a, b = mids.get(m), mids.get(m + horizon_s)
        if a and b and a > 0 and b > 0:
            out.append(b / a - 1.0)
    return out


def mde(sd: float, n: float, paired_control: bool = False, z: float = Z_MDE) -> float | None:
    """Minimum detectable mean: z x sd / sqrt(n); with an equal-size independent control (difference burst -
    control) the SE grows by sqrt(2). None for n <= 0."""
    if n <= 0:
        return None
    return z * sd * (math.sqrt(2.0) if paired_control else 1.0) / math.sqrt(n)
