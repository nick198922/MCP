"""Futures / perpetual maths: basis, funding annualisation."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any


def basis(mark: float, index: float, expiry: datetime, now: datetime) -> dict[str, Any]:
    days = max((expiry - now).total_seconds() / 86400.0, 0.0)
    pct = mark / index - 1.0
    out: dict[str, Any] = {
        "days_to_expiry": round(days, 3),
        "basis_abs": mark - index,
        "basis_pct": pct,
        "annualized_simple": None,
        "annualized_log": None,
    }
    if days > 0.05:  # avoid blowing up on contracts expiring within ~1 hour
        out["annualized_simple"] = pct * 365.0 / days
        out["annualized_log"] = math.log(mark / index) * 365.0 / days
    return out


_INTERVAL = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([hmd])\s*$", re.I)


def parse_interval_hours(value: Any, default: float = 8.0) -> float:
    """'8h' -> 8.0, '1h' -> 1.0, '30m' -> 0.5, 4 -> 4.0. Falls back to `default`."""
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, str):
        m = _INTERVAL.match(value)
        if m:
            n, unit = float(m.group(1)), m.group(2).lower()
            return n * {"h": 1.0, "m": 1 / 60.0, "d": 24.0}[unit]
    return default


def annualize_funding(rate: float, interval_hours: float) -> float:
    """Simple (non-compounded) annualised funding rate as a fraction (0.10 = 10 %)."""
    return rate * (8760.0 / interval_hours)


def _stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "stdev": None, "min": None, "max": None}
    n = len(values)
    mean = sum(values) / n
    lo, hi = min(values), max(values)
    if n < 2:
        return {"mean": mean, "stdev": None, "min": lo, "max": hi}
    if lo == hi:  # constant series: exact 0, not the ~1e-20 rounding residue of a mean that misses the value by an ulp
        return {"mean": mean, "stdev": 0.0, "min": lo, "max": hi}
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return {"mean": mean, "stdev": math.sqrt(var), "min": lo, "max": hi}


def _percentile_rank(values: list[float], x: float) -> float | None:
    """Fraction of values strictly below x plus half the ties, scaled to [0, 1]."""
    if not values:
        return None
    below = sum(1 for v in values if v < x)
    ties = sum(1 for v in values if v == x)
    return (below + 0.5 * ties) / len(values)


def detect_interval_hours(entries: list[dict[str, Any]], fallback: float = 8.0) -> float:
    """Median positive spacing between entry timestamps, in hours, returned as is (not rounded to a cadence).

    Returns ``fallback`` when there are fewer than two distinct stamps or the median spacing is under 15 minutes.
    """
    ts = sorted(int(e["ts_ms"]) for e in entries if e.get("ts_ms") is not None)
    if len(ts) < 2:
        return fallback
    diffs = sorted(ts[i + 1] - ts[i] for i in range(len(ts) - 1) if ts[i + 1] > ts[i])
    if not diffs:
        return fallback
    median_ms = diffs[len(diffs) // 2]
    hours = median_ms / 3_600_000
    return hours if hours >= 0.25 else fallback


CADENCE_MIN_RUN = 3  # consecutive equal gaps that make a funding interval (a lone odd gap is a hole or a switch)


def funding_cadences(ts_ms: list[int], min_run: int = CADENCE_MIN_RUN) -> list[float]:
    """Funding intervals (hours) a sorted payment series ran at, in order of appearance, repeats of the same interval
    merged: ``[4.0, 1.0]`` = 4 h then 1 h. Gaps are snapped to the quarter hour (venue timestamps jitter by a few ms);
    an interval counts only when held for ``min_run`` consecutive gaps, so one missing payment (a double gap) or the
    odd gap at a switch (Binance 1 h -> 4 h left one 2 h gap) is not an interval. More than one distinct value = the
    venue changed the symbol's interval inside the window."""
    gaps = [round((b - a) / 900_000) / 4 for a, b in zip(ts_ms, ts_ms[1:], strict=False) if b > a]
    out: list[float] = []
    i = 0
    while i < len(gaps):
        j = i
        while j < len(gaps) and gaps[j] == gaps[i]:
            j += 1
        if j - i >= min_run and gaps[i] > 0 and (not out or out[-1] != gaps[i]):
            out.append(gaps[i])
        i = j
    return out


def payment_intervals(rows: list[dict[str, Any]], cadences: list[float], latest_interval: float) -> list[float]:
    """Interval (hours) each payment of a sorted mixed-interval series ran at, for normalising rates to per hour.

    The first payment gets the series' first cadence; a later one the gap before it (snapped to the quarter hour) when
    that gap is one of ``cadences``; the last payment gets ``latest_interval`` (its own interval, as in
    `summarise_funding_history`); any other gap (a missing payment, the one-off gap at a switch, a duplicate stamp)
    keeps the previous payment's interval. ``cadences`` must be non-empty with positive values (as `funding_cadences`
    returns for a mixed series) and ``latest_interval`` positive, so every value is positive."""
    known = set(cadences)
    out = [cadences[0]]
    for a, b in zip(rows, rows[1:], strict=False):
        gap = round((b["ts_ms"] - a["ts_ms"]) / 900_000) / 4
        out.append(gap if gap in known else out[-1])
    out[-1] = latest_interval if len(out) > 1 else out[-1]
    return out


def summarise_funding_history(
    entries: list[dict[str, Any]],
    *,
    interval_hours: float | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Stats over a funding-rate time series.

    `entries` are dicts with at least ``rate`` (per-interval, decimal) and ``ts_ms``.
    If `interval_hours` is None it is detected from the median timestamp spacing
    (fallback 8h), or, when the series ran at more than one interval (``intervals_hours``,
    see `funding_cadences`), it is the latest payment's own interval (the gap before it, to
    the quarter hour): the median of a 4h/1h mix can be a gap no payment ran at. Returns mean/stdev/min/max over all, 7d and 30d windows; latest
    value with its z-score (vs the full window) and percentile rank; annualised
    carry (sum of payments over the covered span, robust to interval changes);
    the latest rate annualised at the latest payment's own interval; polarity flips.
    The rate stats are over rates per interval as paid, so across an interval switch they
    mix rates over different periods (the caller warns); carry and the latest APR do not.
    ``z_score_latest_per_hour`` / ``percentile_latest_per_hour`` are over rates divided by the interval each payment
    ran at (`payment_intervals`) when the series is mixed, so they are comparable across a switch; on a single
    interval (or a given `interval_hours`) they equal ``z_score_latest`` / ``percentile_latest``.
    """
    rows = sorted(
        [{"ts_ms": int(e["ts_ms"]), "rate": float(e["rate"])} for e in entries if e.get("rate") is not None],
        key=lambda r: r["ts_ms"],
    )
    if not rows:
        return {"count": 0}

    cadences = funding_cadences([r["ts_ms"] for r in rows])
    mixed = interval_hours is None and len(set(cadences)) > 1
    if interval_hours is None:
        interval_hours = cadences[-1] if mixed else detect_interval_hours(rows)
    first_interval = cadences[0] if mixed else interval_hours
    latest_interval = (rows[-1]["ts_ms"] - rows[-2]["ts_ms"]) / 3_600_000 if len(rows) >= 2 else interval_hours
    if latest_interval < 0.25:
        latest_interval = interval_hours
    elif mixed:
        # the latest payment's own interval, so it matches latest_annualized: right after a switch (OKX BIGTIME
        # 2026-12-06: ten 1 h gaps, then one 4 h payment) the new interval has no 3-gap run yet
        interval_hours = round(latest_interval * 4) / 4

    rates = [r["rate"] for r in rows]
    stats_all = _stats(rates)
    latest = rows[-1]
    anchor_ms = now_ms if now_ms is not None else latest["ts_ms"]

    def window(days: float) -> list[float]:
        cutoff = anchor_ms - int(days * 86_400_000)
        return [r["rate"] for r in rows if r["ts_ms"] >= cutoff]

    # sign changes among non-zero rates: a zero rate has no sign, so +, 0, + is no flip and +, 0, - is one
    signs = [x > 0 for x in rates if x != 0]
    flips = sum(1 for a, b in zip(signs, signs[1:], strict=False) if a != b)
    mean_rate = stats_all["mean"]
    # Carry = actual payments over the covered span (one interval before the first payment to the last), so a
    # venue switching 8h -> 1h mid-window does not scale hourly rates by the 8h count or vice versa. The interval
    # before the first payment is the one the series started at.
    span_ms = rows[-1]["ts_ms"] - rows[0]["ts_ms"] + first_interval * 3_600_000
    carry_annualized = sum(rates) * 365 * 86_400_000 / span_ms if span_ms > 0 else None

    z = None
    sd = stats_all["stdev"]
    if sd is not None and sd > 0:
        z = (latest["rate"] - stats_all["mean"]) / sd  # type: ignore[operator]

    # Per-hour z-score and percentile: on a single interval rate / interval is a constant scale, so they equal the
    # per-interval ones (copied, not recomputed). On a mixed series each payment is divided by the interval it ran at.
    z_hour, pct_hour = z, _percentile_rank(rates, latest["rate"])
    if mixed:
        per_hour = [x / h for x, h in zip(rates, payment_intervals(rows, cadences, interval_hours), strict=True)]
        st_hour = _stats(per_hour)
        sd_hour = st_hour["stdev"]
        z_hour = (per_hour[-1] - st_hour["mean"]) / sd_hour if sd_hour is not None and sd_hour > 0 else None  # type: ignore[operator]
        pct_hour = _percentile_rank(per_hour, per_hour[-1])

    return {
        "count": len(rows),
        "first_ts_ms": rows[0]["ts_ms"],
        "last_ts_ms": latest["ts_ms"],
        "latest_rate": latest["rate"],
        "latest_annualized": latest["rate"] * 8760.0 / latest_interval,
        "mean_rate": mean_rate,
        "stdev_rate": sd,
        "min_rate": stats_all["min"],
        "max_rate": stats_all["max"],
        "mean_7d": _stats(window(7))["mean"],
        "mean_30d": _stats(window(30))["mean"],
        "carry_annualized": carry_annualized,
        "z_score_latest": z,
        "percentile_latest": _percentile_rank(rates, latest["rate"]),
        "z_score_latest_per_hour": z_hour,
        "percentile_latest_per_hour": pct_hour,
        "polarity_flips": flips,
        "interval_hours": interval_hours,
        "intervals_hours": cadences,
    }
