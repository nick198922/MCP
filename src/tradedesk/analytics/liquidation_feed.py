"""Is the stored liquidation feed stale? Pure helpers for an empty ``liquidations_summary`` window. No I/O; ``now_ts``
is passed in.

An empty window alone cannot tell a quiet market from a stopped collector. Two stored facts help:
  - the newest stored liquidation of the venue filter (any symbol): its age;
  - the collector's own hourly connection journal (table ``liquidation_stream_hour``, schema 40): the newest UTC hour
    in which the venue's WebSocket job had an open connection. It is written after every collector run (600 s windows on
    the server), so a running collector keeps its newest connected hour at most one hour behind the current one.

Thresholds, from our store (2026-10-17 .. 2026-12-05, about 49 days, measured 2026-12-05): the longest gap between two
consecutive stored liquidations of one venue (any symbol) was 10,092 s = 2.8 h on Bybit (three configured symbols; 53
gaps of 1 h or more, 3 of 2 h or more, none of 6 h), 3,616 s on Binance and 1,791 s on OKX. So:
  - ``STALE_AFTER_S`` = 6 h: no row for longer than that is beyond every venue-wide gap seen, about twice Bybit's longest;
    a short quiet window, even on Bybit, stays silent;
  - ``LINK_DOWN_AFTER_S`` = 2 h: the journal shows no open link for two hours after the end of its newest connected
    hour, i.e. at least two whole hours without a connection, where a running collector is at most one hour behind.
    Hour granularity means a stop is noticed 2-3 h after it happens: no warning does not prove the collector is alive.

The newest connected hour says nothing about the rest of the window (a stream down for hours that has just come back),
and without a venue filter one live exchange hides a dead one. ``link_coverage`` therefore sums, per collector exchange,
the journal's connected seconds over the window, and ``coverage_note`` warns when a material part had no open link.
Measured on the server store 2026-12-05 (hours 2026-11-12 19:00 .. 2026-12-05 12:00 UTC, three exchanges, no hour
missing): the worst trailing span without a connection on a working collector was 1,250 s in 1 h, 1,811 s in 2 h
(Binance, 2026-12-04 04:00), 3,710 s in 6 h (17 %) and 8,542 s in 24 h (10 %), in the period of slow restarts that lost
up to ~10 min of the journal each (fixed 2026-12-04, since then ~50 s per hourly restart) and of the IPv6 stream drops.
So a spread-out loss is material from ``COVERAGE_GAP_MIN_S`` = 1 h AND ``COVERAGE_GAP_FRAC`` = 20 % of the checked
span, above all of these. That share alone is slow on long windows (20 % of a 24 h window is 4.75 h, so one exchange
down 4 h inside it and back, or dead for the last 4.5 h, stayed silent), hence a second, independent rule: at least
``DOWN_RUN_MIN_H`` = 2 consecutive whole checked UTC hours each with under ``DOWN_HOUR_MAX_CONNECTED_S`` = 1,800 s
connected (an hour with no journal row counts as 0). Over the same 545 journal hours no hour of any exchange had under
1,800 s connected, so the rule adds no warning on a working collector. Latency of this rule: a stop is named 1.75-2.75 h
after it (two whole hours under 30 min, plus the 15 min lag), and only in a window of at least 2 h 15 min (a window of
3 h 15 min or more always has room for two whole hours); an ended outage is always named when it lasted over about
2 h, and can be from about 1 h, depending on how it falls on the UTC hours. The share rule can name a permanent stop
earlier (from about 1.25 h) and works in windows from 75 min. The collector writes an exchange's hours at
the end of each run (600 s windows plus a 5 s restart on the server), so the newest ``JOURNAL_LAG_S`` = 15 min of the
window are not checked (pending, not down). The lag is fixed, sized for collector windows
(``TRADEDESK_COLLECT_LIQUIDATIONS_WINDOW_SECONDS``) up to about 15 min: a longer window would count its unwritten tail
as not connected. An exchange's journal starts inside its first hour, so that hour's part before its connected seconds
is unknown, not down.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

STALE_AFTER_S = 6 * 3600
LINK_DOWN_AFTER_S = 2 * 3600
HOUR_S = 3600
JOURNAL_LAG_S = 15 * 60
COVERAGE_GAP_MIN_S = 3600
COVERAGE_GAP_FRAC = 0.2
DOWN_HOUR_MAX_CONNECTED_S = 1800
DOWN_RUN_MIN_H = 2

# Stored ``liquidations.venue`` -> the collector job's exchange in ``liquidation_stream_hour.exchange``.
JOURNAL_EXCHANGE = {"binanceusdm": "binance", "bybit": "bybit", "okx": "okx"}


def journal_exchanges(venue: str | None) -> tuple[str, ...] | None:
    """Journal exchanges that cover the venue filter: None for no filter (every exchange), () for a venue no collector
    job writes."""
    if not venue:
        return None
    ex = JOURNAL_EXCHANGE.get(venue)
    return (ex,) if ex else ()


def _utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _age(seconds: int) -> str:
    # A note is only written past LINK_DOWN_AFTER_S, so hours are the smallest unit needed.
    return f"{seconds / 86400:.1f} days" if seconds >= 48 * 3600 else f"{seconds / 3600:.1f} h"


LONGEST_GAP_SEEN = "2.8 h on Bybit, as measured 2026-12-05"


def link_down(*, now_ts: int, last_row_ts: int, link_hour_ts: int | None) -> bool:
    """The journal shows no open link for ``LINK_DOWN_AFTER_S`` after its newest connected hour, and no row came for as
    long: ``empty_window_note`` then calls the collector stopped for the venue filter."""
    if link_hour_ts is None:
        return False
    return now_ts - (link_hour_ts + 3600) > LINK_DOWN_AFTER_S and now_ts - last_row_ts > LINK_DOWN_AFTER_S


def empty_window_note(*, now_ts: int, window_s: int, last_row_ts: int, link_hour_ts: int | None, scope: str) -> str | None:
    """Warning for an empty window whose venue filter has older rows, or None when the gap is ordinary.

    ``last_row_ts``: newest stored liquidation of the venue filter (any symbol), unix s, 0 .. ``now_ts``.
    ``link_hour_ts``: start of the newest UTC hour the connection journal shows the stream connected (unix s), None when
    the journal has no such hour for the venue (or could not be read). ``scope``: the venue filter as text.

    The journal is checked first: no open link for ``LINK_DOWN_AFTER_S`` (and no row for as long) reads as a stopped
    collector, even when the newest row is inside the window (a symbol filter): then the window after the link's end is
    not covered. Otherwise silent when the newest row is inside the window (only the symbol filter is quiet) or at most
    ``STALE_AFTER_S`` old. Past that, an open link in the newest journal hour is reported as just that: one hour, not
    coverage of the whole gap (the collector may have been down and just come back), so the gap is not called a quiet
    market; without a journal the rows alone cannot tell."""
    age = now_ts - last_row_ts
    if link_hour_ts is not None:
        link_end = link_hour_ts + 3600
        if link_down(now_ts=now_ts, last_row_ts=last_row_ts, link_hour_ts=link_hour_ts):
            if age <= window_s:
                return (
                    f"The window is not fully covered for {scope}: its newest stored liquidation (any symbol) is at "
                    f"{_utc(last_row_ts)}, inside the window, but the collector's connection journal shows no open link "
                    f"after {_utc(link_end)}: the collector looks stopped or disconnected for this venue, so the part of "
                    "the window after that is not covered and the count of 0 is not a quiet market (system_health collector[])"
                )
            return (
                f"No liquidation stored for {scope} for {_age(age)} (newest row at {_utc(last_row_ts)}); the collector's "
                f"connection journal shows no open link after {_utc(link_end)}: the collector looks stopped or "
                "disconnected for this venue, so the empty window is not a quiet market (system_health collector[])"
            )
    if age <= window_s or age <= STALE_AFTER_S:
        return None
    head = (
        f"No liquidation stored for {scope} for {_age(age)} (newest row at {_utc(last_row_ts)}), longer than any "
        f"venue-wide gap seen in our store ({LONGEST_GAP_SEEN})"
    )
    if link_hour_ts is not None:
        return (
            f"{head}. The collector's connection journal shows the link open in the hour from {_utc(link_hour_ts)}, its "
            "newest connected hour; it does not show whether the link was open through the rest of the gap, so a "
            "quiet market, messages the parser dropped and a collector that was down and has just come back cannot be "
            "told apart here (system_health collector[], incl. rows_dropped)"
        )
    return (
        f"{head}. No connection journal for this venue: a quiet market and a stopped collector cannot be told apart "
        "from rows alone (system_health collector[])"
    )


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def link_coverage(
    *,
    now_ts: int,
    window_s: int,
    exchanges: Sequence[str],
    first_hour: Mapping[Any, Any],
    hours: Iterable[tuple[Any, Any, Any]],
    lag_s: int = JOURNAL_LAG_S,
) -> list[dict[str, Any]]:
    """Per collector exchange, how much of the window [now_ts - window_s, now_ts] the connection journal shows connected.

    ``first_hour``: exchange -> start of its oldest journal hour (the journal's start; any row); ``hours``: (exchange,
    hour start, connected_s) rows of hours that may overlap the window. The window splits into ``unknown_s`` (before the
    exchange's journal starts, or all of it without a journal: unknown, not down), ``checked_s`` (from there to
    ``lag_s`` before ``now_ts``) and ``pending_s`` (the newest ``lag_s``: not journaled yet). The journal starts inside
    its first hour, at an unknown second: that hour counts as unknown except its connected seconds (placed at its end).
    ``connected_s`` sums, per hour, its connected seconds capped at the hour's overlap with the checked span: an upper
    bound, since the journal does not place them within the hour, so ``not_connected_s`` = checked - connected is a lower
    bound (unless journal writes were lost). ``connected_fraction`` = connected / checked, None when nothing is checked.
    ``down_run_h``: the longest run of consecutive whole checked UTC hours each with under ``DOWN_HOUR_MAX_CONNECTED_S``
    connected (no row = 0), ``down_run_from_ts`` its first hour (None when 0). Seconds are rounded to int; rows with a
    non-numeric hour or connected_s are skipped (a missing hour counts as not connected)."""
    since = now_ts - window_s
    end = max(now_ts - lag_s, since)
    by_ex: dict[str, list[tuple[float, float]]] = {ex: [] for ex in exchanges}
    for ex, hour, conn in hours:
        h, c = _num(hour), _num(conn)
        if isinstance(ex, str) and ex in by_ex and h is not None and c is not None:
            by_ex[ex].append((h, max(c, 0.0)))
    out = []
    for ex in exchanges:
        rows = by_ex[ex]
        first = _num(first_hour.get(ex))
        if first is None:
            journal_start = float(now_ts)
        else:
            # An oldest hour before the window does not matter here: its end is at most ``since``.
            first_conn = min(sum(c for h, c in rows if h == first), float(HOUR_S))
            journal_start = first + HOUR_S - first_conn
        start = min(max(journal_start, since), now_ts)
        checked = max(0.0, end - start)
        covered = sum(min(c, max(0.0, min(h + HOUR_S, end) - max(h, start))) for h, c in rows)
        checked_r = round(checked)
        covered_r = min(round(covered), checked_r)  # hours not aligned to the hour (another writer) may overlap
        run_h, run_from = _down_run(rows, start=start, end=end)
        out.append(
            {
                "exchange": ex,
                "checked_s": checked_r,
                "connected_s": covered_r,
                "not_connected_s": checked_r - covered_r,
                "unknown_s": round(start - since),
                "pending_s": round(now_ts - max(end, start)),
                "connected_fraction": round(covered_r / checked_r, 4) if checked_r else None,
                "down_run_h": run_h,
                "down_run_from_ts": run_from,
            }
        )
    return out


def _down_run(rows: Sequence[tuple[float, float]], *, start: float, end: float) -> tuple[int, int | None]:
    """Longest run of consecutive whole UTC hours inside [start, end] each with under ``DOWN_HOUR_MAX_CONNECTED_S``
    connected (rows summed by the UTC hour they start in; no row = 0), and the run's first hour."""
    per_hour: dict[int, float] = {}
    for h, c in rows:
        key = int(h // HOUR_S * HOUR_S)
        per_hour[key] = per_hour.get(key, 0.0) + c
    best, best_from, run, run_from = 0, None, 0, 0
    h = int(math.ceil(start / HOUR_S) * HOUR_S)
    while h + HOUR_S <= end:
        if per_hour.get(h, 0.0) < DOWN_HOUR_MAX_CONNECTED_S:
            run, run_from = run + 1, run_from if run else h
            if run > best:
                best, best_from = run, run_from
        else:
            run = 0
        h += HOUR_S
    return best, best_from


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h"


def _material(c: Mapping[str, Any]) -> bool:
    nc = c["not_connected_s"]
    spread = nc >= COVERAGE_GAP_MIN_S and nc >= COVERAGE_GAP_FRAC * c["checked_s"]
    return c["checked_s"] > 0 and (spread or c["down_run_h"] >= DOWN_RUN_MIN_H)


def _part(c: Mapping[str, Any]) -> str:
    text = f"{c['exchange']} {_hours(c['not_connected_s'])} of {_hours(c['checked_s'])} checked"
    if c["down_run_h"] >= DOWN_RUN_MIN_H:
        text += (
            f", {c['down_run_h']} whole UTC hours in a row from {_utc(c['down_run_from_ts'])} each under "
            f"{DOWN_HOUR_MAX_CONNECTED_S // 60} min connected"
        )
    return text


def coverage_note(coverage: Iterable[Mapping[str, Any]]) -> str | None:
    """Warning naming each exchange (rows of ``link_coverage``) whose checked span had no open link for at least
    ``COVERAGE_GAP_MIN_S`` and at least ``COVERAGE_GAP_FRAC`` of it, or ``DOWN_RUN_MIN_H`` or more whole hours in a row
    each under ``DOWN_HOUR_MAX_CONNECTED_S`` connected; else None. Unknown and pending time never warns."""
    bad = [c for c in coverage if _material(c)]
    if not bad:
        return None
    parts = "; ".join(_part(c) for c in bad)
    return (
        f"The collector's connection journal shows no open link for a material part of the window ({parts}): "
        "liquidations in that time were not collected, so the count of 0 is not a quiet market there. The figure is a "
        "lower bound (connected seconds are not placed within their hour); not checked: the newest "
        f"{JOURNAL_LAG_S // 60} min (not journaled yet) and any time before an exchange's journal starts (unknown, not "
        "down). Per exchange in link_coverage (system_health collector[])"
    )
