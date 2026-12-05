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
"""

from __future__ import annotations

from datetime import UTC, datetime

STALE_AFTER_S = 6 * 3600
LINK_DOWN_AFTER_S = 2 * 3600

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
        if now_ts - link_end > LINK_DOWN_AFTER_S and age > LINK_DOWN_AFTER_S:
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
