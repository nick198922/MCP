"""Mid-period collection coverage of two scheduled checks (standing card, item 532). COVERAGE ONLY.

    uv run python scripts/check_collection_coverage.py [--db PATH] [--now ISO] [--out PATH] [--open-window-min N]
                                                       [--no-health] [--url URL]

(a) Order-book walls (IDEA-20261114-book-walls, item 2, analysis not before 2026-12-22 11:21 UTC): per venue x symbol,
expected vs present minutes of ``book_depth_minute`` from the registered start (per UTC day), the longest internal gaps,
the tail since the last row, the book breaks the rows report (``gaps``), the hourly connection journal
``book_stream_hour`` per stream, and whether any wall opened in the window under the venue's coin minimum (a regime
change; only MIN(threshold) and the first such open time are read, no wall is counted), and the exact duplicate rows of
``book_wall_event`` (equal in every column but ``id``; groups and extra rows only, counted in SQL, nothing removed).

(a2) Open-walls snapshot vs depth rows (standing card, item 642), per venue x symbol over [now - ``--open-window-min``,
now): the ``book_depth_minute`` minutes whose ``walls_bid + walls_ask`` differs from the number of ``book_wall_open``
rows of the same (venue, symbol, ts), only minutes with ``ts % OPEN_SNAPSHOT_EVERY_S = 0`` (the snapshot cadence of
item 634), from the first ``book_wall_open`` row of the table on (earlier depth minutes, before the deploy of
migration 50, are counted apart as ``minutes_before_table``; a mismatch at the minute of a deploy or of a collector
restart can be legitimate, docs/changes/2026-12-29-book-walls-open-snapshot.md, and the output says so);
``book_wall_open`` rows whose ``state_ms`` lies outside [ts * 1000, ts * 1000 + 60 000), and rows with
``state_ms`` NULL written after migration 51 (the store keeps no migration time: "after" = a minute later than the first
minute with a non-NULL ``state_ms`` anywhere in the table, so the deploy minute is not counted; with no such row yet,
every NULL row in the window counts); the reverse direction, ``orphan_open_minutes`` (``book_wall_open`` minutes in
the compared span at the same cadence with no ``book_depth_minute`` row: item 634 writes both in one transaction, so it
must be 0); and ``last_error`` / run times of the ``book_walls:*`` jobs in ``system_health``.
That is not a table: it is read from the RUNNING service at ``--url`` (as ``scripts/verify_ws_ipv4.py`` does; a store
path other than ``--db`` = another process, not read), so it is the state at the read (``health_as_of``: the minute
the run started, floored, taken from the clock before the call, not the instant of the read, which can be seconds and,
across a minute boundary, one minute later; equal to ``now`` without ``--now``, and with ``--now`` in the past a note
says the jobs are not those of the counted window);
``--no-health`` skips it. A store without ``book_wall_open``
(before schema 50) or without ``state_ms`` (before 51), or an unreachable service, gives ``n/a`` with the reason.

The registered series (``REGISTERED``) and their journal streams (``REGISTERED_STREAMS``) are always reported, so one
with no row at all shows 0 of the expected minutes / hours instead of dropping out of the output. Any other series or
stream (a venue added later: ``okx``, ``bybit_spot``, 30.12) is counted from its first row (``start``), not from
``WALLS_FROM``, so it does not show weeks before it existed as a hole.

(b) Hyperliquid liquidation-magnet recount (IDEA-20261025-hl-whale-liquidation-magnet, period [first HL poll marker,
+42 days)): the counters the card has the coordinator check ~24 h after the merge (share of ``trader_polls`` markers
with ``ok = 1``, account-runs with ``trader_positions`` rows but no marker) and the collector cadence (runs = marker ts
U row ts, as ``recount_runs``; steps longer than 90 min, as ``run_gaps``), and the card's check (d) on the last run
(every position >= $2.5M of an account polled ok has a row at that run; sizes from the collector's own state). The
registered completeness gates (polled / known / exposure shares of ``recount_completeness``) are NOT computed: an early
completeness check was not registered.

Caveats of (b): ``trader_position_state`` is the CURRENT state, not the state at ``--now``. When it holds a write at or
after the counting end (``--now`` in the past and a run since, or a run after the period end), check (d) is skipped
and says so. Without ``--now``, a run in progress counts: its markers are written ``ok = 0`` before polling, so the
``ok = 1`` share is understated until it finishes (run again a few minutes later, or pass ``--now`` before the run).

Blind by design: no price, mid, return, number of walls, episode, P&L or other outcome is read into Python or printed
(the wall tallies are the number of exact duplicate rows, grouped inside SQL, and in (a2) the expected / stored wall
counts of at most ``OPEN_EXAMPLES`` mismatching minutes of the last ``--open-window-min`` minutes per key: matching
minutes are counted in SQL and never read); no candle is fetched; no venue is contacted (the only connection is the
``system_health`` call to the local service, skipped with ``--no-health``). The store is opened read-only (``mode=ro``).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common_helpers import connect_ro, has_table, write_json  # noqa: E402

from tradedesk.analytics.book_walls import min_qty_for  # noqa: E402
from tradedesk.collector.book_walls import VENUE_ID  # noqa: E402

DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
MIN = 60
HOUR = 3600
DAY = 86400
# (a) registered starts (card IDEA-20261114-book-walls, items 1, 1a and 2)
WALLS_FROM = "2026-11-24T11:21:00+00:00"  # one regime for Binance USD-M, spot BTC, Bybit, Coinbase
ETH_SPOT_FROM = "2026-11-25T11:21:00+00:00"  # Binance spot ETH: new regime (bar 375 ETH) from this restart
WALLS_ANALYSIS_AT = "2026-12-22T11:21:00+00:00"  # item 2 not before
REGISTERED = {("binanceusdm", "BTCUSDT"), ("binanceusdm", "ETHUSDT"), ("binance", "BTCUSDT"), ("binance", "ETHUSDT")}
REGISTERED_STREAMS = ("binance:depth", "binance:trades", "binance_spot:book")  # the journal streams of REGISTERED
FULL_HOUR_S = 3300  # a journal hour with less connected time is reported as short (a restart or an outage)
# (a2) open-walls snapshot vs depth rows (item 642)
OPEN_WINDOW_MIN = 60  # default --open-window-min
# Snapshot cadence: docs/changes/2026-12-29-book-walls-open-snapshot.md (item 634) writes it every minute; were it the
# 5-minute fallback, 300 here compares only minutes with ts % 300 = 0.
OPEN_SNAPSHOT_EVERY_S = 60
OPEN_EXAMPLES = 5
STATE_SPAN_MS = 60_000  # state_ms of a row of minute ts lies in [ts * 1000, ts * 1000 + 60 000)
# (b) as in scripts/verify_hl_liq_magnet_step0.py and analytics/hl_liq_magnet.py
RECOUNT_DAYS = 42
CADENCE_S = HOUR  # the trader_positions job runs hourly
GAP_S = 5400  # GAP_S of the runner: a longer step between runs is a collector gap
MIN_STEP_S = 3000  # MIN_STEP_S of the runner: runs closer than this are repeats (restarts)
REWRITE_USD = 2_500_000.0  # collector/scheduler.py TRADER_POSITIONS_REWRITE_USD: a row at every run from this value
TOP_GAPS = 5


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M")


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts // DAY * DAY, UTC).strftime("%Y-%m-%d")


# --- pure counting ---------------------------------------------------------------------------------------------------


def minute_coverage(ts: Iterable[int], start: int, end: int, top: int = TOP_GAPS) -> dict[str, Any]:
    """Coverage of minute rows (``ts`` = start of a UTC minute) in [start, end): expected minutes are the minute starts
    in the window (``start`` rounded up, ``end`` excluded). ``per_day``: UTC day -> [expected, present]. Missing
    minutes after the last present row are the ``tail`` (a stopped or switched-off feed), not an internal gap;
    ``gaps``: the ``top`` longest internal runs of missing minutes as (first missing minute, minutes)."""
    first = -(-start // MIN) * MIN
    minutes = range(first, end, MIN)
    have = {int(t) // MIN * MIN for t in ts}
    have = {t for t in have if first <= t < end}
    per_day: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for m in minutes:
        d = per_day[_day(m)]
        d[0] += 1
        if m in have:
            d[1] += 1
            if run_start is not None:
                runs.append((run_start, (m - run_start) // MIN))
                run_start = None
        elif run_start is None:
            run_start = m
    tail = 0 if run_start is None else (end - run_start + MIN - 1) // MIN
    expected, present = len(minutes), len(have)
    runs.sort(key=lambda r: (-r[1], r[0]))
    return {
        "expected": expected,
        "present": present,
        "missing": expected - present,
        "share": present / expected if expected else None,
        "missing_internal": sum(n for _, n in runs),
        "tail_minutes": tail,
        "last_row": max(have) if have else None,
        "gaps": runs[:top],
        "per_day": {k: per_day[k] for k in sorted(per_day)},
    }


def stream_hours(
    rows: Iterable[tuple[str, int, float, int, int]],
    start: int,
    end: int,
    streams: Iterable[str] = (),
    starts: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per stream, the hourly journal (stream, hour_ts, connected_s, failures, reconnects) over the full hours in
    [start, end): hours expected / with a row, connected share (connected_s capped at 3600 per hour, over all expected
    hours), hours under ``FULL_HOUR_S``, failures, reconnects, and the connected share per UTC day. Every stream in
    ``streams`` is reported even without a row (0 hours with a row, 0 connected). ``starts``: a later start of a stream
    (its first hour, for a stream added after ``start``); its hours before that are not expected."""
    h0 = -(-start // HOUR) * HOUR
    all_hours = list(range(h0, end - HOUR + 1, HOUR))
    by: dict[str, dict[int, list[float]]] = defaultdict(dict)
    for stream in streams:
        by.setdefault(stream, {})
    for stream, h, conn, fails, rec in rows:
        h = int(h)
        if h0 <= h and h + HOUR <= end:
            cur = by[stream].setdefault(h, [0.0, 0, 0])
            cur[0] += float(conn or 0.0)
            cur[1] += int(fails or 0)
            cur[2] += int(rec or 0)
    out: dict[str, dict[str, Any]] = {}
    for stream, hours in sorted(by.items()):
        s0 = (starts or {}).get(stream, h0)
        expected = [h for h in all_hours if h >= s0]
        day_conn: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for h in expected:
            d = day_conn[_day(h)]
            d[1] += HOUR
            d[0] += min(HOUR, hours.get(h, [0.0])[0])
        short = sorted(h for h in expected if min(HOUR, hours.get(h, [0.0])[0]) < FULL_HOUR_S)
        total = sum(min(HOUR, hours.get(h, [0.0])[0]) for h in expected)
        out[stream] = {
            "hours_expected": len(expected),
            "hours_with_row": sum(1 for h in expected if h in hours),
            "connected_share": total / (len(expected) * HOUR) if expected else None,
            "short_hours": len(short),
            "short_hours_first": [_iso(h) for h in short[:TOP_GAPS]],
            "failures": sum(v[1] for v in hours.values()),
            "reconnects": sum(v[2] for v in hours.values()),
            "per_day_connected": {k: round(v[0] / v[1], 4) for k, v in sorted(day_conn.items())},
        }
    return out


def poll_coverage(
    markers: Iterable[tuple[str, int, int]],
    row_runs: Iterable[tuple[str, int]],
    start: int,
    now: int,
    *,
    cadence_s: int = CADENCE_S,
    gap_s: int = GAP_S,
    min_step_s: int = MIN_STEP_S,
    top: int = TOP_GAPS,
) -> dict[str, Any]:
    """Collector-side counters of the recount period so far, [start, now): ``markers`` (account, ts, ok) and the
    distinct (account, ts) of position rows. Marker share with ok = 1 (the card's coordinator check, raise if < 97 %),
    markers ok = 0 that still have rows at that ts (polled under rules rev. 4), account-runs with rows but no marker
    (must be 0), runs = marker ts U row ts (``recount_runs``) vs the hourly cadence, steps between runs longer than
    ``gap_s`` (``run_gaps``; the step from the last run to ``now`` too, as ``tail``) and repeats closer than
    ``min_step_s``. No completeness share (polled / known / exposure) is derived here."""
    mk: dict[tuple[str, int], bool] = {}
    for acc, ts, ok in markers:
        if start <= int(ts) < now:
            mk[(str(acc), int(ts))] = bool(ok)
    rr = {(str(a), int(t)) for a, t in row_runs if start <= int(t) < now}
    n_ok = sum(mk.values())
    ok0 = [k for k, v in mk.items() if not v]
    unmarked = sorted(k for k in rr if k not in mk)
    runs = sorted({t for _, t in mk} | {t for _, t in rr})
    per_run = Counter(t for _, t in mk)
    sizes = [per_run.get(r, 0) for r in runs]
    steps = [(a, b) for a, b in zip(runs, runs[1:], strict=False)]
    gaps = sorted(((a, b - a) for a, b in steps if b - a > gap_s), key=lambda g: (-g[1], g[0]))
    per_day: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # runs, markers, markers ok = 0
    for r in runs:
        per_day[_day(r)][0] += 1
    for (_, t), v in mk.items():
        per_day[_day(t)][1] += 1
        per_day[_day(t)][2] += 0 if v else 1
    return {
        "markers": len(mk),
        "markers_ok": n_ok,
        "ok_share": n_ok / len(mk) if mk else None,
        "markers_not_ok": len(ok0),
        "markers_not_ok_with_rows": sum(1 for k in ok0 if k in rr),
        "account_runs_with_rows": len(rr),
        "rows_unmarked": len(unmarked),
        "rows_unmarked_runs": len({t for _, t in unmarked}),
        "rows_unmarked_first": _iso(unmarked[0][1]) if unmarked else None,
        "runs": len(runs),
        "runs_expected": (now - 1 - start) // cadence_s + 1 if now > start else 0,
        "runs_without_markers": sum(1 for r in runs if per_run.get(r, 0) == 0),
        "first_run": runs[0] if runs else None,
        "last_run": runs[-1] if runs else None,
        "tail_s": now - runs[-1] if runs else None,
        "repeats": sum(1 for a, b in steps if b - a < min_step_s),
        "max_step_s": max((b - a for a, b in steps), default=None),
        "gaps": gaps[:top],
        "n_gaps": len(gaps),
        "markers_per_run_min": min(sizes) if sizes else None,
        "markers_per_run_median": statistics.median(sizes) if sizes else None,
        "per_day": {k: per_day[k] for k in sorted(per_day)},
    }


def last_run_rewrites(
    last_ts: int,
    ok_accounts: Iterable[str],
    states: dict[str, tuple[int, list[dict[str, Any]]]],
    rows: Iterable[tuple[str, str]],
    min_usd: float = REWRITE_USD,
) -> dict[str, Any]:
    """The card's coordinator check (d) on the last run ``last_ts``: every position with |value_usd| >= ``min_usd`` in
    the stored state (``states``: account -> (state ts, positions)) of an account polled ok at that run must have a
    ``trader_positions`` row (``rows``: (account, market) at ``last_ts``). Only a state written at ``last_ts`` is
    checked: a newer one (a run in progress) is skipped, and an older one is ``stale`` (the run wrote nothing for that
    account: nothing changed and no position was at the bar *at the run*; the stored value_usd is from the older
    write, so a position shown >= the bar there is ``stale_big``, undecidable without a price, not a missing row)."""
    have = {(str(a), str(m)) for a, m in rows}
    checked = big = newer = stale = stale_big = missing = 0
    for acc in sorted(set(ok_accounts)):
        if acc not in states:
            continue
        ts, positions = states[acc]
        if ts > last_ts:
            newer += 1
            continue
        n_big = sum(1 for p in positions if abs(float(p.get("value_usd") or 0.0)) >= min_usd)
        if ts < last_ts:
            stale += 1
            stale_big += n_big
            continue
        checked += 1
        big += n_big
        missing += sum(1 for p in positions if abs(float(p.get("value_usd") or 0.0)) >= min_usd and (acc, str(p.get("market"))) not in have)
    return {
        "accounts_checked": checked,
        "accounts_state_newer": newer,
        "accounts_state_older": stale,
        "big_positions": big,
        "missing_rows": missing,
        "stale_big": stale_big,
    }


def health_time(as_of: int | None, now: int | None) -> dict[str, Any]:
    """When the ``system_health`` answer was read (``as_of``, unix seconds; None = not asked). The service reports its
    state at the read, not at ``now``: with ``now`` a minute or more before the read (``--now`` in the past), the jobs
    shown are the current ones, not those of the counted window, and ``health_note`` says so. A ``now`` in the future is
    not considered (no note): a check of the future is meaningless and its window is empty."""
    if as_of is None:
        return {}
    out: dict[str, Any] = {"health_as_of": _iso(as_of)}
    if now is not None and as_of - now >= MIN:
        out["health_note"] = (
            f"read from the running service at {_iso(as_of)}, not at --now {_iso(now)}: the job state is the current one, "
            "not that of the counted window"
        )
    return out


def walls_health(health: tuple[dict[str, Any] | None, str] | None, as_of: int | None = None, now: int | None = None) -> dict[str, Any]:
    """The ``book_walls:*`` jobs of a ``system_health`` answer (``health`` = (data or None, source or why not read), as
    ``verify_ws_ipv4.read_health`` returns; None = not asked): runs, failures, last error / failure and their times, the
    last run time and each feed's last frame time (UTC minutes). ``n/a`` with the reason when there is no answer or the
    service runs no collector. With the read time ``as_of``: ``health_as_of`` (and ``health_note`` when ``now`` lies in
    the past, see ``health_time``)."""
    if health is None:
        return {"status": "n/a", "reason": "not read (--no-health)"}
    data, why = health
    when = health_time(as_of, now)
    if data is None:
        return {"status": "n/a", "reason": why, **when}
    jobs_in = data.get("collector")
    if not isinstance(jobs_in, list):
        return {"status": "n/a", "reason": f"the service runs no collector (collector = null; {why})", **when}
    jobs: dict[str, dict[str, Any]] = {}
    for j in jobs_in:
        name = str(j.get("name") or "") if isinstance(j, dict) else ""
        if not name.startswith("book_walls:"):
            continue
        stream = j.get("stream") if isinstance(j.get("stream"), dict) else {}
        jobs[name] = {
            "runs": j.get("runs"),
            "failures": j.get("failures"),
            "last_run": _iso(j.get("last_run_ts")),
            "last_error": j.get("last_error"),
            "last_failure": j.get("last_failure"),
            "last_failure_at": _iso(j.get("last_failure_ts")),
            "last_message": {str(f): _iso(v.get("last_message_ts")) for f, v in sorted(stream.items()) if isinstance(v, dict)},
        }
    return {"status": "ok", "source": why, **when, "jobs": dict(sorted(jobs.items()))}


def last_run_skip(last_ts: int, upto: int, max_state_ts: int | None) -> str | None:
    """Why check (d) on the last run ``last_ts`` of [start, upto) cannot be trusted, or None. The stored state is the
    current one: a write at or after ``upto`` (a run after the counting end: ``--now`` in the past, or past the period
    end) overwrote the state the run left, so the accounts it rewrote would look 'newer' and the rest unverifiable."""
    if max_state_ts is not None and max_state_ts >= upto:
        return (
            f"skipped: trader_position_state has a write at {_iso(max_state_ts)}, at or after the counting end "
            f"{_iso(upto)}, so it is not the state the run of {_iso(last_ts)} left; run without --now to check (d)"
        )
    return None


# --- store (read-only) ------------------------------------------------------------------------------------------------


def wall_duplicates(con, venue: str, symbol: str, start: int, end: int) -> tuple[int, int]:
    """Exact duplicate rows of ``book_wall_event`` among the walls of (venue, symbol) opened in [start, end) (unix
    seconds): rows equal in every column except ``id`` (``GROUP BY`` treats NULLs as equal, so two 'gap' walls with
    ``size_end`` NULL and all else equal are a duplicate; NULL vs 0 is not). Returns (groups with > 1 row, extra rows
    = rows minus groups). Counted in SQL: no wall content reaches Python. Nothing is removed (read-only store)."""
    cols = ", ".join(f'"{r[1]}"' for r in con.execute("PRAGMA table_info(book_wall_event)") if r[1] != "id")
    row = con.execute(
        f"SELECT COUNT(*), COALESCE(SUM(n - 1), 0) FROM (SELECT COUNT(*) AS n FROM book_wall_event"
        f" WHERE venue = ? AND symbol = ? AND open_ms >= ? AND open_ms < ? GROUP BY {cols} HAVING COUNT(*) > 1)",
        (venue, symbol, start * 1000, end * 1000),
    ).fetchone()
    return int(row[0]), int(row[1])


def open_vs_depth(
    con, keys: Iterable[tuple[str, str]], now: int, window_min: int = OPEN_WINDOW_MIN, every_s: int = OPEN_SNAPSHOT_EVERY_S
) -> dict[str, Any]:
    """(a2) per (venue, symbol) over [now - window_min min, now): minutes of ``book_depth_minute`` (``ts % every_s =
    0``) whose ``walls_bid + walls_ask`` (NULL = 0) differs from the number of ``book_wall_open`` rows of the same
    (venue, symbol, ts), with the first ``OPEN_EXAMPLES`` as (UTC minute, expected, stored); snapshot rows whose
    ``state_ms`` is outside [ts * 1000, ts * 1000 + 60 000) and rows with ``state_ms`` NULL after migration 51 (later
    than the first minute with a non-NULL ``state_ms`` in the table; without one, every NULL row in the window). Matching
    minutes are counted in SQL. Depth minutes before the first ``book_wall_open`` row of the table (the deploy of
    migration 50; an empty table = the whole window) are ``minutes_before_table``, not compared. ``orphan_open_minutes``:
    distinct (venue, symbol, ts) of ``book_wall_open`` in the compared span [compared_from, now) at the same cadence with
    no ``book_depth_minute`` row, over every key of the table (``orphan_open_by_key``: the keys with any). ``n/a`` with
    the reason when the table (schema 50) or the column (51) is missing."""
    start = now - window_min * MIN
    out: dict[str, Any] = {"window": [_iso(start), _iso(now)], "window_min": window_min, "snapshot_every_s": every_s}
    if not has_table(con, "book_wall_open"):
        out.update(status="n/a", reason="no table book_wall_open in this store (before schema 50)")
        return out
    has_state = any(r[1] == "state_ms" for r in con.execute("PRAGMA table_info(book_wall_open)"))
    null_after: int | None = None
    if has_state:
        first = con.execute("SELECT MIN(ts) FROM book_wall_open WHERE state_ms IS NOT NULL").fetchone()[0]
        null_after = int(first) if first is not None else start - 1
        out["state_ms"] = {
            "status": "ok",
            "first_minute_with_state_ms": _iso(first),
            "null_counted_after": _iso(null_after) if first is not None else "window start (no row with state_ms yet)",
        }
    else:
        out["state_ms"] = {"status": "n/a", "reason": "no column state_ms in book_wall_open (before schema 51)"}
    # Depth minutes before the first snapshot row anywhere (the deploy of migration 50) have no rows by construction:
    # they are counted apart, not as mismatches. An empty table puts the whole window before it.
    table_first = con.execute("SELECT MIN(ts) FROM book_wall_open").fetchone()[0]
    lower = min(max(start, int(table_first)), now) if table_first is not None else now
    out["table_first_minute"] = _iso(table_first)
    out["compared_from"] = _iso(lower)
    if table_first is None:
        out["table_note"] = "table still empty: every depth minute of the window is before it, none is compared"
    out["status"] = "ok"
    out["keys"] = {}
    compared = mismatched = oob = nulls = before = 0
    depth_n = "SELECT COUNT(*) FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ? AND ts % ? = 0"
    for venue, symbol in sorted(set(keys)):
        n_before = con.execute(depth_n, (venue, symbol, start, lower, every_s)).fetchone()[0]
        n = con.execute(depth_n, (venue, symbol, lower, now, every_s)).fetchone()[0]
        bad = con.execute(
            "SELECT ts, exp, got FROM (SELECT d.ts AS ts, COALESCE(d.walls_bid, 0) + COALESCE(d.walls_ask, 0) AS exp,"
            " (SELECT COUNT(*) FROM book_wall_open o WHERE o.venue = d.venue AND o.symbol = d.symbol AND o.ts = d.ts) AS got"
            " FROM book_depth_minute d WHERE d.venue = ? AND d.symbol = ? AND d.ts >= ? AND d.ts < ? AND d.ts % ? = 0)"
            " WHERE exp != got ORDER BY ts",
            (venue, symbol, lower, now, every_s),
        ).fetchall()
        k: dict[str, Any] = {
            "minutes_before_table": int(n_before),
            "minutes_compared": int(n),
            "mismatches": len(bad),
            "examples": [[_iso(t), int(e), int(g)] for t, e, g in bad[:OPEN_EXAMPLES]],
            "state_out_of_bounds": None,
            "state_null_after_51": None,
        }
        if has_state:
            row = con.execute(
                "SELECT COALESCE(SUM(CASE WHEN state_ms IS NOT NULL AND (state_ms < ts * 1000 OR state_ms >= ts * 1000 + ?)"
                " THEN 1 ELSE 0 END), 0), COALESCE(SUM(CASE WHEN state_ms IS NULL AND ts > ? THEN 1 ELSE 0 END), 0)"
                " FROM book_wall_open WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?",
                (STATE_SPAN_MS, null_after, venue, symbol, start, now),
            ).fetchone()
            k.update(state_out_of_bounds=int(row[0]), state_null_after_51=int(row[1]))
            oob, nulls = oob + k["state_out_of_bounds"], nulls + k["state_null_after_51"]
        compared, mismatched = compared + k["minutes_compared"], mismatched + k["mismatches"]
        before += k["minutes_before_table"]
        out["keys"][f"{venue}:{symbol}"] = k
    # The reverse direction (review of item 642, remark 2): snapshot minutes with no depth row. The writer of item 634
    # puts both in one transaction, so any orphan is a write fault. Same window and cadence as the comparison, over the
    # whole table (a key with no depth row at all is the clearest orphan and is not in ``keys``).
    orphans = con.execute(
        "SELECT o.venue, o.symbol, COUNT(DISTINCT o.ts) FROM book_wall_open o WHERE o.ts >= ? AND o.ts < ? AND o.ts % ? = 0"
        " AND NOT EXISTS (SELECT 1 FROM book_depth_minute d WHERE d.venue = o.venue AND d.symbol = o.symbol AND d.ts = o.ts)"
        " GROUP BY o.venue, o.symbol ORDER BY o.venue, o.symbol",
        (lower, now, every_s),
    ).fetchall()
    out.update(
        orphan_open_minutes=sum(int(n) for _, _, n in orphans),
        orphan_open_by_key={f"{v}:{s}": int(n) for v, s, n in orphans},
        minutes_before_table=before,
        minutes_compared=compared,
        mismatches=mismatched,
        state_out_of_bounds=oob if has_state else None,
        state_null_after_51=nulls if has_state else None,
    )
    return out


def walls_section(
    con,
    now: int,
    open_window_min: int = OPEN_WINDOW_MIN,
    health: tuple[dict[str, Any] | None, str] | None = None,
    health_as_of: int | None = None,
) -> dict[str, Any]:
    start_all, start_eth = _ts(WALLS_FROM), _ts(ETH_SPOT_FROM)
    job_of = {table: job for job, table in VENUE_ID.items()}
    first_ts = {
        (str(v), str(s)): int(t) for v, s, t in con.execute("SELECT venue, symbol, MIN(ts) FROM book_depth_minute GROUP BY venue, symbol")
    }
    found = set(first_ts)
    out: dict[str, Any] = {"from": WALLS_FROM, "eth_spot_from": ETH_SPOT_FROM, "analysis_at": WALLS_ANALYSIS_AT, "keys": {}}
    dup_groups = dup_extra = 0
    for venue, symbol in sorted(found | REGISTERED):  # a registered series with no row shows 0 / expected
        if (venue, symbol) == ("binance", "ETHUSDT"):
            start = start_eth
        elif (venue, symbol) in REGISTERED:
            start = start_all
        else:  # a venue added later (okx, bybit_spot: 30.12) is counted from its first row, not from WALLS_FROM
            start = min(max(start_all, first_ts[(venue, symbol)]), now)
        ts = [r[0] for r in con.execute(
            "SELECT ts FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?", (venue, symbol, start, now)
        )]  # fmt: skip
        breaks = con.execute(
            "SELECT COALESCE(SUM(gaps), 0), COALESCE(MAX(gaps), 0) FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?",
            (venue, symbol, start, now),
        ).fetchone()
        bar = min_qty_for(symbol, job_of.get(venue))
        lo = con.execute(
            "SELECT MIN(threshold), MIN(CASE WHEN threshold < ? THEN open_ms END) FROM book_wall_event"
            " WHERE venue = ? AND symbol = ? AND open_ms >= ? AND open_ms < ?",
            (bar if bar is not None else -1.0, venue, symbol, start * 1000, now * 1000),
        ).fetchone()
        groups, extra = wall_duplicates(con, venue, symbol, start, now)
        dup_groups, dup_extra = dup_groups + groups, dup_extra + extra
        cov = minute_coverage(ts, start, now)
        cov.update(
            wall_dup_groups=groups,
            wall_dup_extra_rows=extra,
            registered=(venue, symbol) in REGISTERED,
            start=_iso(start),
            book_breaks_sum=int(breaks[0]),
            book_breaks_max_minute=int(breaks[1]),
            coin_min=bar,
            min_threshold=lo[0],
            first_open_under_coin_min=_iso(lo[1] / 1000) if lo[1] is not None else None,
        )
        out["keys"][f"{venue}:{symbol}"] = cov
    out["wall_duplicates"] = {
        "scope": "walls opened in each listed venue:symbol window [start, now); keys without book_depth_minute rows are not counted",
        "groups": dup_groups,
        "extra_rows": dup_extra,
        "by_key": {k: [c["wall_dup_groups"], c["wall_dup_extra_rows"]] for k, c in out["keys"].items() if c["wall_dup_groups"]},
    }
    rows = con.execute(
        "SELECT stream, hour_ts, connected_s, failures, reconnects FROM book_stream_hour WHERE hour_ts >= ? AND hour_ts < ?",
        (start_all, now),
    ).fetchall()
    stream_first = {
        str(s): int(h)
        for s, h in con.execute("SELECT stream, MIN(hour_ts) FROM book_stream_hour GROUP BY stream")
        if str(s) not in REGISTERED_STREAMS
    }
    out["streams"] = stream_hours(rows, start_all, now, REGISTERED_STREAMS, starts=stream_first)
    out["open_vs_depth"] = open_vs_depth(con, found | REGISTERED, now, open_window_min)
    out["book_walls_health"] = walls_health(health, health_as_of, now)
    return out


def hl_section(con, now: int) -> dict[str, Any]:
    first = con.execute("SELECT MIN(ts) FROM trader_polls WHERE venue = 'hyperliquid'").fetchone()[0]
    if first is None:
        return {"polls_from": None}
    start, end = int(first), int(first) + RECOUNT_DAYS * DAY
    upto = min(now, end)
    markers = con.execute(
        "SELECT account, ts, ok FROM trader_polls WHERE venue = 'hyperliquid' AND ts >= ? AND ts < ?", (start, upto)
    ).fetchall()
    row_runs = con.execute(
        "SELECT DISTINCT account, ts FROM trader_positions WHERE venue = 'hyperliquid' AND ts >= ? AND ts < ?", (start, upto)
    ).fetchall()
    out = poll_coverage(markers, row_runs, start, upto)
    max_state = con.execute("SELECT MAX(ts) FROM trader_position_state WHERE venue = 'hyperliquid'").fetchone()[0]
    skip = last_run_skip(int(out["last_run"]), upto, max_state) if out["last_run"] is not None else None
    if skip is not None:
        out["last_run_check"] = {"run": _iso(int(out["last_run"])), "skipped": skip}
    elif out["last_run"] is not None:
        last = int(out["last_run"])
        ok_acc = [str(a) for a, t, ok in markers if int(t) == last and ok]
        states: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        for acc, ts, pj in con.execute("SELECT account, ts, positions_json FROM trader_position_state WHERE venue = 'hyperliquid'"):
            try:
                states[str(acc)] = (int(ts), list(json.loads(pj or "[]")))
            except (ValueError, TypeError):
                states[str(acc)] = (int(ts), [])
        rows = con.execute("SELECT account, market FROM trader_positions WHERE venue = 'hyperliquid' AND ts = ?", (last,)).fetchall()
        out["last_run_check"] = {"run": _iso(last), **last_run_rewrites(last, ok_acc, states, rows)}
    out.update(polls_from=_iso(start), period_end=_iso(end), counted_to=_iso(upto), elapsed_days=round((upto - start) / DAY, 2))
    return out


def _pct(x: float | None, digits: int) -> str:
    """A share as a percentage, or ``n/a`` when nothing was expected (the share is None)."""
    return "n/a" if x is None else f"{x:.{digits}%}"


def _print_open(o: dict[str, Any], health: dict[str, Any]) -> None:
    """(a2): the open-walls snapshot vs the depth rows, then the book_walls:* jobs of system_health."""
    head = f"  open walls (book_wall_open) vs depth rows, {o['window'][0]} .. {o['window'][1]} UTC"
    if o["status"] != "ok":
        print(f"{head}: n/a ({o['reason']})")
    else:
        st = o["state_ms"]
        state = (
            f"state_ms outside its minute {o['state_out_of_bounds']}, NULL after schema 51 {o['state_null_after_51']} "
            f"(counted after {st['null_counted_after']})"
            if st["status"] == "ok"
            else f"state_ms n/a ({st['reason']})"
        )
        print(
            f"{head}, minutes with ts % {o['snapshot_every_s']} = 0: {o['mismatches']} of {o['minutes_compared']} minutes "
            f"with rows != walls_bid + walls_ask; {state}"
        )
        print(
            f"    compared from {o['compared_from']} (first book_wall_open row {o['table_first_minute'] or '-'}); "
            f"{o['minutes_before_table']} depth minutes before the table, not compared"
            + (f"; {o['table_note']}" if o.get("table_note") else "")
        )
        print(
            f"    orphan snapshot minutes (book_wall_open rows without a book_depth_minute row, same span and cadence): "
            f"{o['orphan_open_minutes']}; by key: {o['orphan_open_by_key'] or 'none'}"
        )
        if o["mismatches"]:
            print(
                "    note: a mismatch (got 0) at the minute of a deploy or a collector restart can be legitimate (item 634: "
                "the minute keeps the row of the old process); compare it with last_run / last frame in system_health below"
            )
        for key, k in o["keys"].items():
            ex = ", ".join(f"{t} expected {e} got {g}" for t, e, g in k["examples"]) or "-"
            print(
                f"    {key:22} minutes {k['minutes_compared']}, mismatches {k['mismatches']} (first: {ex}), "
                f"before table {k['minutes_before_table']}; state_ms "
                f"outside {k['state_out_of_bounds'] if k['state_out_of_bounds'] is not None else 'n/a'}, NULL after 51 "
                f"{k['state_null_after_51'] if k['state_null_after_51'] is not None else 'n/a'}"
            )
    as_of = f", as of {health['health_as_of']} UTC" if health.get("health_as_of") else ""
    if health["status"] != "ok":
        print(f"  system_health book_walls:*: n/a ({health['reason']}){as_of}")
    else:
        print(f"  system_health book_walls:* from {health['source']}{as_of}: {len(health['jobs'])} jobs")
    if health.get("health_note"):
        print(f"    note: {health['health_note']}")
    if health["status"] != "ok":
        return
    for name, j in health["jobs"].items():
        print(
            f"    {name:22} runs {j['runs']} failures {j['failures']} last run {j['last_run']}; last_error {j['last_error']}; "
            f"last failure {j['last_failure']} at {j['last_failure_at']}; last frame {j['last_message'] or '-'}"
        )


def _print(res: dict[str, Any]) -> None:
    w = res["walls"]
    print(f"(a) book walls: window from {w['from']} (spot ETH from {w['eth_spot_from']}) to {res['now']} UTC")
    for key, c in w["keys"].items():
        tag = "registered" if c["registered"] else "other"
        gaps = ", ".join(f"{_iso(t)}+{n}m" for t, n in c["gaps"]) or "-"
        print(
            f"  {key:22} [{tag}] minutes {c['present']}/{c['expected']} ({_pct(c['share'], 4)}); internal missing "
            f"{c['missing_internal']}, tail {c['tail_minutes']} (last row {_iso(c['last_row'])}); longest gaps: {gaps}; "
            f"book breaks {c['book_breaks_sum']} (max {c['book_breaks_max_minute']}/min); coin min {c['coin_min']}, "
            f"min threshold {c['min_threshold']}, first open under the coin min {c['first_open_under_coin_min']}"
        )
        low = {d: v for d, v in c["per_day"].items() if v[1] < v[0]}
        print(f"    days short of expected: {low or 'none'}")
    d = w["wall_duplicates"]
    print(
        f"  book_wall_event exact duplicates (all columns but id; {d['scope']}): {d['groups']} groups, "
        f"{d['extra_rows']} extra rows; by key [groups, extra]: {d['by_key'] or 'none'} (not removed; exclusion is decided "
        f"in the item 2 registration)"
    )
    for s, v in w["streams"].items():
        print(
            f"  journal {s:18} hours {v['hours_with_row']}/{v['hours_expected']} connected {_pct(v['connected_share'], 2)} "
            f"short hours (< {FULL_HOUR_S}s) {v['short_hours']} first {v['short_hours_first']} failures {v['failures']} "
            f"reconnects {v['reconnects']}"
        )
    _print_open(w["open_vs_depth"], w["book_walls_health"])
    h = res["hl"]
    if h.get("polls_from") is None:
        print("(b) HL recount: no Hyperliquid poll markers")
        return
    print(f"(b) HL recount: period {h['polls_from']} .. {h['period_end']} UTC, counted to {h['counted_to']} ({h['elapsed_days']} days)")
    print(
        f"  markers {h['markers']}, ok=1 {h['markers_ok']} ({_pct(h['ok_share'], 4)}), ok=0 {h['markers_not_ok']} "
        f"(with rows {h['markers_not_ok_with_rows']}); account-runs with rows {h['account_runs_with_rows']}, "
        f"without a marker {h['rows_unmarked']} (runs {h['rows_unmarked_runs']}, first {h['rows_unmarked_first']})"
    )
    gaps = ", ".join(f"{_iso(t)}+{n / 60:.0f}m" for t, n in h["gaps"]) or "-"
    print(
        f"  runs {h['runs']} vs {h['runs_expected']} at the hourly cadence; runs without markers "
        f"{h['runs_without_markers']}; repeats (< {MIN_STEP_S}s) {h['repeats']}; steps > {GAP_S // 60} min: "
        f"{h['n_gaps']} ({gaps}); longest step {(h['max_step_s'] or 0) / 60:.0f} min; since the last run "
        f"{(h['tail_s'] or 0) / 60:.0f} min; markers per run min {h['markers_per_run_min']} median "
        f"{h['markers_per_run_median']}"
    )
    if "skipped" in h.get("last_run_check", {}):
        print(f"  last run rewrite check NOT RUN (unreliable): {h['last_run_check']['skipped']}")
    elif "last_run_check" in h:
        print(f"  last run rewrite check (positions >= ${REWRITE_USD / 1e6:.1f}M of ok accounts): {h['last_run_check']}")


def _read_health(url: str | None, db: str) -> tuple[dict[str, Any] | None, str]:
    """``system_health`` of the running service through ``verify_ws_ipv4`` (an answer for another store is not read);
    any failure becomes (None, why), never an exception."""
    try:
        import verify_ws_ipv4 as v  # noqa: PLC0415 - scripts/verify_ws_ipv4.py: the same client and store check

        return v.check_store(v.read_health(url or v.DEFAULT_URL), db)
    except Exception as e:  # noqa: BLE001 - the coverage report must not fail on the health read
        return None, f"system_health not read: {type(e).__name__}: {e}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--now", default=None, help="ISO time to count to (default: now, UTC)")
    p.add_argument("--out", type=Path, default=None, help="also write the result as JSON here")
    p.add_argument(
        "--open-window-min", type=int, default=OPEN_WINDOW_MIN, help="minutes before --now for the open-walls vs depth check (default 60)"
    )
    p.add_argument("--no-health", action="store_true", help="do not read system_health of the running service")
    p.add_argument("--url", default=None, help="MCP URL of the running service (default: that of scripts/verify_ws_ipv4.py)")
    a = p.parse_args(argv)
    if a.open_window_min < 1:
        p.error("--open-window-min must be >= 1")
    clock = int(datetime.now(UTC).timestamp()) // MIN * MIN  # one reading: without --now, health_as_of equals now
    now = _ts(a.now) if a.now else clock
    health = None if a.no_health else _read_health(a.url, a.db)
    health_as_of = None if a.no_health else clock
    con = connect_ro(a.db, timeout=30)
    try:
        walls = walls_section(con, now, a.open_window_min, health, health_as_of)
        res = {"now": _iso(now), "walls": walls, "hl": hl_section(con, now)}
    finally:
        con.close()
    _print(res)
    if a.out:
        write_json(a.out, res)
        print(f"written {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
