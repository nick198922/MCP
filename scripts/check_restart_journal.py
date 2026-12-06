"""Do the stream journals keep their hours across service restarts? (BACKLOG, item 534 follow-up; standing card, 560.)

    uv run python scripts/check_restart_journal.py [--db PATH] [--now ISO] [--fixed-from ISO] [--reflog PATH] [--out PATH]

Item 534 (merged 2026-12-04, 16fee3bf) bounded uvicorn's wait for open connections (``timeout_graceful_shutdown``) and
made the book-walls job write ``book_stream_hour`` with its minute rows. Expected after it: restarts by the hourly update
timer (``*:20:00``) start <= ~60 s after ``:20:00`` (no SIGKILL after ``TimeoutStopSec``), and no restart hour is short
(< 3300 s connected) in ``book_stream_hour`` or ``liquidation_stream_hour``.

Restarts are read from the store, not from systemd: a new process runs every collector job at once, so a run step
shorter than the job's period marks a restart. Item 534 used ``funding`` alone (period 3600 s); that misses a restart
whose first run lands >= 3600 s after the old process's last one (a fast restart at :20:2x after a process started at
:20:1x), which after the fix is the usual case. Here a restart is any step shorter than the period in ``funding``
(3600 s), ``atm_term`` or ``basis_hist`` (300 s each), steps within ``MERGE_S`` merged; its start is the earliest of
those runs. A normal step is period + run time, so a shorter one cannot come from the same process. A fast restart can
still be missed (``atm_term`` and ``basis_hist`` start together, so they miss the same ones): check with ``--reflog``.

Before / after: a restart is "after" when it starts later than ``--fixed-from``, the start of the first process that
ran the fix (default: ``FIXED_FROM``; its own stop was still old code, so it counts as "before").
``--reflog`` (``~/tradedesk-mcp/.git/logs/HEAD``) adds, per restart, whether the clone's HEAD moved in the 10 minutes
before it, and the pulls that moved HEAD with no restart found after them.

Coverage only: connected seconds, delays, counts. No price, wall or liquidation content is read. No network; the store
is opened read-only (``mode=ro``).
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_collection_coverage import FULL_HOUR_S, HOUR, MIN, REGISTERED_STREAMS, WALLS_FROM, _iso, _ts  # noqa: E402
from common_helpers import connect_ro, write_json  # noqa: E402

DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
MERGED_AT = "2026-12-04T05:41:51+00:00"  # 16fee3bf, item 534 merged into main
TIMER_MINUTE = 20  # tradedesk-update.timer: OnCalendar=*-*-* *:20:00 (scripts/server/20-self-service.sh)
TIMER_MAX_DELAY_S = 600  # a restart later than this after :20:00 is not counted as the timer's
FIXED_FROM = "2026-12-04T06:21:53+00:00"  # first runs of the first process with the fix (the deploy restart)
FAST_DELAY_S = 60  # item 534's target: a timer restart starts <= ~60 s after :20:00
MERGE_S = 120  # first runs of one new process closer than this are one restart
PERIODS = {"funding_hist": 3600, "atm_term": 300, "basis_hist": 300}  # collector job periods (config.py defaults)
BOOK_STREAMS = (*REGISTERED_STREAMS, "bybit:book")  # coinbase:book is off since 2026-12-01
LIQ_EXCHANGES = ("binance", "bybit", "okx")
PULL_LOOKBACK_S = 600


# --- pure counting ---------------------------------------------------------------------------------------------------


def restart_starts(series: Iterable[tuple[Iterable[int], int]], merge_s: int = MERGE_S) -> list[int]:
    """Restart starts from collector run times. ``series``: (distinct run ts of one job, its period in s). A run whose
    step from the previous run of the same job is shorter than the period is a new process's first run; such runs
    across jobs closer than ``merge_s`` to the previous one are one restart, dated by the earliest."""
    hits: list[int] = []
    for runs, period in series:
        ts = sorted({int(t) for t in runs})
        hits += [b for a, b in zip(ts, ts[1:], strict=False) if b - a < period]
    out: list[int] = []
    for t in sorted(hits):
        if out and t - out[-1] < merge_s:
            continue
        out.append(t)
    return out


def timer_delay(start: int, minute: int = TIMER_MINUTE, max_delay: int = TIMER_MAX_DELAY_S) -> int | None:
    """Seconds from the latest ``:minute:00`` at or before ``start``, or None when that is more than ``max_delay`` (not a
    restart by the hourly timer: by hand, a crash, another step)."""
    off = minute * MIN
    d = start - ((start - off) // HOUR * HOUR + off)
    return d if d <= max_delay else None


def restart_rows(
    starts: Iterable[int],
    book: dict[tuple[str, int], float],
    liq: dict[tuple[str, int], float],
    fixed_from: int,
    now: int,
    streams: Iterable[str] = BOOK_STREAMS,
    exchanges: Iterable[str] = LIQ_EXCHANGES,
) -> list[dict[str, Any]]:
    """One row per restart: start, delay after ``:20:00`` (None: not the timer's), the hour of the stop (start - delay;
    the start's hour for others), the lowest ``connected_s`` of that hour over ``streams`` (book) and ``exchanges``
    (liquidations; a missing row counts as 0), whether each is short (< FULL_HOUR_S), and the period ("after" when the
    start is later than ``fixed_from``). An hour not over at ``now`` is ``complete: False``: no journal value, not
    short (its delay still counts)."""
    streams, exchanges = tuple(streams), tuple(exchanges)
    out = []
    for s in sorted(starts):
        delay = timer_delay(s)
        hour = (s - (delay or 0)) // HOUR * HOUR
        complete = hour + HOUR <= now
        b = min((book.get((k, hour), 0.0) for k in streams), default=None) if complete else None
        lq = min((liq.get((k, hour), 0.0) for k in exchanges), default=None) if complete else None
        out.append(
            {
                "start": s,
                "delay_s": delay,
                "hour": hour,
                "complete": complete,
                "book_min_s": b,
                "liq_min_s": lq,
                "book_short": b is not None and b < FULL_HOUR_S,
                "liq_short": lq is not None and lq < FULL_HOUR_S,
                "period": "after" if s > fixed_from else "before",
            }
        )
    return out


def summarize(rows: Iterable[dict[str, Any]], period: str, fast_s: int = FAST_DELAY_S) -> dict[str, Any]:
    """Counts for one period: restarts, timer restarts, their delays (min / median / max, how many > ``fast_s``), and
    restart hours short in the book / liquidation journal (all restarts, and the timer's slow and fast ones)."""
    rs = [r for r in rows if r["period"] == period]
    timer = [r for r in rs if r["delay_s"] is not None]
    d = sorted(r["delay_s"] for r in timer)
    slow = [r for r in timer if r["delay_s"] > fast_s]
    fast = [r for r in timer if r["delay_s"] <= fast_s]
    return {
        "restarts": len(rs),
        "complete_hours": sum(r["complete"] for r in rs),
        "timer": len(timer),
        "other": len(rs) - len(timer),
        "delay_min": d[0] if d else None,
        "delay_median": statistics.median(d) if d else None,
        "delay_max": d[-1] if d else None,
        "timer_slow": len(slow),
        "book_short": sum(r["book_short"] for r in rs),
        "liq_short": sum(r["liq_short"] for r in rs),
        "either_short": sum(r["book_short"] or r["liq_short"] for r in rs),
        "slow_either_short": sum(r["book_short"] or r["liq_short"] for r in slow),
        "fast_either_short": sum(r["book_short"] or r["liq_short"] for r in fast),
    }


def unexplained_short(
    journal: dict[tuple[str, int], float], keys: Iterable[str], restart_hours: Iterable[int], start: int, end: int
) -> list[tuple[int, str, float]]:
    """Complete hours in [start, end) where a journal key has connected_s < FULL_HOUR_S (a missing row counts as 0) and
    no restart stopped in that hour: (hour, key, connected_s), by hour."""
    rh = set(restart_hours)
    h0 = -(-start // HOUR) * HOUR
    out = []
    for h in range(h0, end - HOUR + 1, HOUR):
        if h in rh:
            continue
        for k in keys:
            c = journal.get((k, h), 0.0)
            if c < FULL_HOUR_S:
                out.append((h, k, c))
    return out


def parse_reflog(text: str) -> list[tuple[int, str, str]]:
    """(unix ts, old sha, new sha) of each HEAD move in a git reflog (``.git/logs/HEAD``); unparsable lines skipped."""
    out = []
    for line in text.splitlines():
        head = line.split("\t", 1)[0].split()
        try:
            out.append((int(head[-2]), head[0], head[1]))
        except (IndexError, ValueError):
            continue
    return out


def match_pulls(
    starts: Iterable[int], moves: Iterable[tuple[int, str, str]], start: int, end: int, lookback: int = PULL_LOOKBACK_S
) -> dict[str, Any]:
    """Restarts in [start, end) with a HEAD move in the ``lookback`` seconds before them, and HEAD moves at the timer's
    ``:20`` (within 60 s) with no restart in the ``lookback`` seconds after them (a pull that did not restart the
    service, or a restart the run times did not show)."""
    st = sorted(s for s in starts if start <= s < end)
    times = sorted(int(t) for t, _, _ in moves)
    with_pull = [s for s in st if any(s - lookback <= t <= s for t in times)]
    timer_moves = sorted((int(t), new) for t, _, new in moves if start <= t < end and (t - TIMER_MINUTE * MIN) % HOUR < MIN)
    unmatched = [(t, new) for t, new in timer_moves if not any(t <= s <= t + lookback for s in st)]
    return {
        "restarts": len(st),
        "restarts_after_a_pull": len(with_pull),
        "restarts_without_a_pull": [_iso(s) for s in st if s not in with_pull],
        "timer_pulls": len(timer_moves),
        "timer_pulls_without_restart": [(_iso(t), new[:8]) for t, new in unmatched],
    }


# --- store (read-only) ------------------------------------------------------------------------------------------------


def _journal(con, table: str, key: str, start: int, end: int) -> dict[tuple[str, int], float]:
    rows = con.execute(f"SELECT {key}, hour_ts, connected_s FROM {table} WHERE hour_ts >= ? AND hour_ts < ?", (start, end))
    return {(str(k), int(h)): float(c or 0.0) for k, h, c in rows}


def collect(con, start: int, now: int, merged: int, fixed_from: int | None) -> dict[str, Any]:
    series = []
    for table, period in PERIODS.items():
        runs = [r[0] for r in con.execute(f"SELECT DISTINCT ts FROM {table} WHERE ts >= ? AND ts < ?", (start - HOUR, now))]
        series.append((runs, period))
    starts = [s for s in restart_starts(series) if start <= s < now]
    if fixed_from is None:
        fixed_from = next((s for s in starts if s > merged), now)
    book = _journal(con, "book_stream_hour", "stream", start - HOUR, now)
    liq = _journal(con, "liquidation_stream_hour", "exchange", start - HOUR, now)
    rows = restart_rows(starts, book, liq, fixed_from, now)
    end_complete = now // HOUR * HOUR
    hours = [r["hour"] for r in rows]
    cur = now // HOUR * HOUR
    return {
        "window": [_iso(start), _iso(now)],
        "merged": _iso(merged),
        "fixed_from": _iso(fixed_from),
        "fixed_from_ts": fixed_from,
        "rows": rows,
        "before": summarize(rows, "before"),
        "after": summarize(rows, "after"),
        "unexplained_book": {
            p: unexplained_short(book, BOOK_STREAMS, hours, a, b)
            for p, (a, b) in {"before": (start, fixed_from), "after": (fixed_from, end_complete)}.items()
        },
        "unexplained_liq": {
            p: unexplained_short(liq, LIQ_EXCHANGES, hours, a, b)
            for p, (a, b) in {"before": (start, fixed_from), "after": (fixed_from, end_complete)}.items()
        },
        # Lag of the current hour's journal: now - (hour start + connected_s). With the minute-row journal (item 534)
        # it stays under ~60 s plus any downtime this hour; with the old end-of-window journal, up to the window (900 s).
        "current_hour_lag_s": {k: round(now - cur - book[(k, cur)]) for k in BOOK_STREAMS if (k, cur) in book},
    }


def _print(res: dict[str, Any]) -> None:
    print(f"window {res['window'][0]} .. {res['window'][1]} UTC; merged {res['merged']}; fix running from {res['fixed_from']}")
    for p in ("before", "after"):
        s = res[p]
        print(
            f"  {p:6}: restarts {s['restarts']} (timer {s['timer']}, other {s['other']}; stop hour over "
            f"{s['complete_hours']}); timer delay min/median/max "
            f"{s['delay_min']}/{s['delay_median']}/{s['delay_max']} s, > {FAST_DELAY_S} s: {s['timer_slow']}; restart "
            f"hours short (< {FULL_HOUR_S} s): book {s['book_short']}, liquidations {s['liq_short']}, either "
            f"{s['either_short']} (slow timer {s['slow_either_short']}, fast timer {s['fast_either_short']})"
        )
        ub, ul = res["unexplained_book"][p], res["unexplained_liq"][p]
        print(
            f"    short hours with no restart: book {len(ub)} (hours {len({h for h, _, _ in ub})}), liquidations {len(ul)} (hours {len({h for h, _, _ in ul})})"
        )
        for h, k, c in ub + ul:
            print(f"      {_iso(h)} {k} {c:.0f}")
    print("  restarts after the fix (start, delay after :20, book / liquidation min connected of the stop hour):")
    for r in res["rows"]:
        if r["period"] == "after":
            j = f"book {r['book_min_s']:.0f} liq {r['liq_min_s']:.0f}" if r["complete"] else "hour not over"
            print(f"    {_iso(r['start'])}:{r['start'] % 60:02d} delay {r['delay_s']} {j}")
    print(f"  current hour journal lag (s): {res['current_hour_lag_s']}")
    if "pulls" in res:
        for p, m in res["pulls"].items():
            print(f"  reflog {p}: {m}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--from", dest="start", default=WALLS_FROM, help="ISO start of the window (default: book-walls start)")
    p.add_argument("--now", default=None, help="ISO end of the window (default: now, UTC)")
    p.add_argument("--merged", default=MERGED_AT, help="ISO merge time of the fix")
    p.add_argument("--fixed-from", default=FIXED_FROM, help="ISO start of the first process with the fix (default: %(default)s)")
    p.add_argument("--reflog", type=Path, default=None, help="git reflog of the server clone (.git/logs/HEAD), read-only")
    p.add_argument("--out", type=Path, default=None, help="also write the result as JSON here")
    a = p.parse_args(argv)
    now = _ts(a.now) if a.now else int(datetime.now(UTC).timestamp())
    con = connect_ro(a.db, timeout=30)
    try:
        res = collect(con, _ts(a.start), now, _ts(a.merged), _ts(a.fixed_from))
    finally:
        con.close()
    if a.now:  # the stored hour keeps growing after a past --now, so its lag says nothing
        res["current_hour_lag_s"] = "not measured with --now (run without it)"
    if a.reflog:
        moves = parse_reflog(a.reflog.read_text(errors="replace"))
        starts = [r["start"] for r in res["rows"]]
        ff = res["fixed_from_ts"]
        # the restart at fixed_from belongs to "before" (its stop ran the old code), as in restart_rows
        res["pulls"] = {"before": match_pulls(starts, moves, _ts(a.start), ff + 1), "after": match_pulls(starts, moves, ff + 1, now)}
    _print(res)
    if a.out:
        write_json(a.out, res)
        print(f"written {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
