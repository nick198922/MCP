"""Savage Traderrr's factors for one NYSE session of BTC, written to a table, plus a short post (IDEA-20261219-savage-system,
item 6). Read-only: no orders, no keys; descriptive, not a signal (the mechanical NYSE-open rules were negative on history).

    uv run python scripts/savage_detector.py                          # every phase of today (New York date) already past
    uv run python scripts/savage_detector.py --phase pre_open         # 09:25 ET = 15:25 UTC+1 in winter
    uv run python scripts/savage_detector.py --date 2026-12-18 --out /tmp/post.txt   # backfill a past session
    uv run python scripts/savage_detector.py --phase session --live --telegram       # what the timers run
    uv run python scripts/savage_detector.py --previous                              # next-morning backfill

Phases (New York clock, DST-correct; ``analytics/savage_detector.py`` documents every factor):
  pre_open  asof 09:25 ET: liquidity delta at +-0.5 / 1 % over 1 and 3 days (CoinGlass spot / futures depth; our
            ``book_depth_minute`` of Binance spot at +-0.5 % only, see ``BOOK_BANDS``), the block 08:30-09:25 ET with
            its POC (aggTrades from data.binance.vision, published the next day; live from the REST ``aggTrades``
            within ``REST_BUDGET_S``; from 1m bars, said in ``missing``, only when both fail), walls from
            ``book_wall_event`` (last 24 h) and open now (spot and USD-M), CoinGlass taker flow and liquidations. The
            columns ``book_binance_1_*`` and ``book_binanceusdm_*_{imb,delta_btc}_*`` are no longer filled from 20.12
            (the store rarely has those bands); older rows keep them. From slice 4: the USD-M perp's block
            (``perp_block_*``: the archive ``um``, else 1m bars of fapi; no REST walk, see ``fetch_trades``) and our
            own liquidation stream (``liq_stream_{long,short}_usd_{60m,24h}``: table ``liquidations``, BTC contracts
            of Binance USD-M / COIN-M, Bybit and OKX; a lower bound, Binance sends one per symbol a second; empty with
            a reason when the collector's connection journal shows a material gap, see ``stream_liq_factors``).
  session   asof 11:00 ET: the dump beyond the block in 09:30-10:00 ET and one row per minute of absorption state,
            for spot and the USD-M perp (``perp_*`` factors and minute columns; a minute row exists when either
            market has one).
  evening   asof the NYSE close (16:00 ET): the snapshot factors again (incl. ``liq_stream_*``) and the move since
            the 09:30 open. From 2026-12-28 (``C1_FROM``) also the C1 events of item 12б into ``c1_events.csv``: the
            deduplicated C1 situations of ET [06:30, 12:30) on USD-M 1m bars with pos24 / in_zone / day_sign / dist and
            the news flags, computed by ``verify_savage_new_window.event_rows`` (the registered code of item 12, not a
            copy); ``news`` on the events seed (CPI / NFP / FOMC) as in that runner, ``news_cal`` on the USD
            high-impact releases of the ``macro_calendar`` rules (ForexFactory this week, the seed where the feed
            does not reach; ``news_cal_feed`` says which); an unknown flag is empty, never 0. No exit, no R, no
            decision: pos24 is a description only (H2 was killed on set (c)); the news flags are the forward
            observation of H3, whose flag is ``news_cal`` on rows with ``news_cal_feed`` 1, else ``news`` (empty: the
            event is excluded), on ``run_kind`` live rows (backfill: a sensitivity check only).
A phase whose asof is still in the future is skipped. Every factor that cannot be computed is an empty cell with a reason
in the ``missing`` column (never an exception); a cell that is empty as a state (no dump, no wall closed) has a reason
under a key ending ``_note``, and the columns of the other phases (one table for all) are named under
``not_in_phase_note``. Network only through the runtime providers (``build_server()``).

Inputs: the store (read-only, ``--db``), CoinGlass live files (``--coinglass-dir``, default $TRADEDESK_COINGLASS_LIVE_DIR,
else the collector's directory under /home/tradedesk; written by ``scripts/coinglass_live.py`` until the Hobbyist plan
ends on 2027-01-08), Binance spot and USD-M 1m klines and aggTrades, the ForexFactory weekly feed (C1 news flag).
Outputs in ``--table-dir`` (outside git): ``factors.csv`` (one row per date, phase and ``run_kind``), ``minutes.csv``
(one row per minute after the dump, written first; ``run_utc`` (wall clock) and ``run_id`` tie both to one run) and
``c1_events.csv`` (one row per C1 event and ``run_kind``, or one row with an empty ``t_utc`` for a day without one).
``run_kind`` is ``live`` when the run comes within ``LIVE_LAG_MS`` of the phase's asof, else ``backfill``: the next-morning
backfill (aggTrades POC) does not overwrite the live snapshot the post showed. A rerun of the same date and kind replaces
its rows; ``minutes.csv`` keeps the latest session run of the day that has minute rows (a backfill without any, or
whose 1m bars failed for spot or the perp, leaves the day's rows alone when the file has any, else writes the minutes it
has; match their ``run_id`` to the session row); ``c1_events.csv`` keeps the day's rows when a rerun found no bars, or
when they had every 1m bar and the feed (``k1m_missing`` 0, ``news_cal_feed`` 1) and the rerun's do not. On a
live run the 60 min ``liq_stream_*`` figure may lack the collector's last ~10 min of rows: ``missing`` says so. An
unreadable old table is renamed to ``<name>.corrupt-<run>``, never deleted.
The minute ``cg_taker_*_delta_usd`` lags its bar by the poll offset (about 45 s, see ``minute_taker_delta``). The
post goes to stdout, to ``--out`` and with ``--telegram`` to the group's ``agents`` topic (``scripts/tg_send.py``)
before the tables are written; a table failure exits with code 1, a failed Telegram send with code 3.

Daily schedule: user timers in deploy/user-units/tradedesk-savage-detector-*.timer (New York calendar): 09:26 pre_open,
11:02 session, 13:05 and 16:05 evening (on a normal day the close is not reached at 13:05; on an early-close day
``--live`` skips the 16:05 run, 3 h after the close), and ``--previous`` at 08:00 New York (its own ``backfill`` rows,
the block from the archive). The live units stop a run after TimeoutStartSec=5min, so the REST aggTrades walk has its
own ``REST_BUDGET_S`` (90 s); past it the block's POC is from 1m bars and the post still goes out. The C1 events have
their own ``C1_BUDGET_S`` (120 s); past it they are a reason in ``missing`` and the post and ``factors.csv`` still go out.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import secrets
import sqlite3
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import common_helpers as cmn  # noqa: E402

from tradedesk.analytics import savage_detector as sd  # noqa: E402
from tradedesk.analytics import savage_new_window as nw  # noqa: E402
from tradedesk.analytics import savage_setup_filter as ssf  # noqa: E402
from tradedesk.analytics.liquidation_feed import JOURNAL_EXCHANGE, link_coverage  # noqa: E402
from tradedesk.analytics.liquidation_rows import binance_coinm_note  # noqa: E402
from tradedesk.analytics.macro_calendar import build_macro_calendar  # noqa: E402
from tradedesk.analytics.tradfi_offhours import ET  # noqa: E402
from tradedesk.core.errors import ProviderError  # noqa: E402

DEFAULT_DB = Path("/var/lib/tradedesk-mcp/tradedesk.sqlite")
CG_ENV = "TRADEDESK_COINGLASS_LIVE_DIR"
# The collector (tradedesk-coinglass-live, user tradedesk) writes here; a fixed path, so another user's run does not
# look in its own home.
DEFAULT_CG = Path("/home/tradedesk/private/data/coinglass/live")
LIVE_LAG_MS = 30 * 60_000  # a run this close to a phase's asof is the live snapshot; later it is a backfill
# The REST aggTrades walk (about 60 pages, 15 s when Binance is healthy) must end well inside the units'
# TimeoutStartSec=5min, with the archive, the 1m bars and CoinGlass still to come; past it the POC is from 1m bars.
REST_BUDGET_S = 90.0
# The C1 events (USD-M 1m bars and the ForexFactory feed) of the evening run, under the same unit timeout.
C1_BUDGET_S = 120.0
DEFAULT_TABLE = Path.home() / ".cache" / "tradedesk-agents" / "savage_detector"
SYMBOL = "BTCUSDT"
PHASES = ("pre_open", "session", "evening")
CG_DEPTH = {"cg_spot_r05": "depth_spot_all_BTC_r0.5", "cg_spot_r1": "depth_spot_all_BTC_r1", "cg_fut_r1": "depth_futures_all_BTC_r1"}
CG_TAKER = {"cg_taker_spot": "taker_spot_BTC", "cg_taker_fut": "taker_futures_BTC"}
TAKER_FIELDS = ("aggregated_buy_volume_usd", "aggregated_sell_volume_usd")
CG_LIQ = "liquidations_BTC"
LIQ_FIELDS = ("aggregated_long_liquidation_usd", "aggregated_short_liquidation_usd")
WINDOWS = {"1d": sd.DAY_MS, "3d": 3 * sd.DAY_MS}
MIN_POINTS = {"1d": 360, "3d": 1080}  # a quarter of the minutes in the window (CoinGlass polls and book rows are per minute)
BOOK_VENUES = ("binance", "binanceusdm")  # open walls at asof from both
# Depth bands per venue that our book rows reach often enough. In 2026-12-10..19 Binance spot reached +-0.5 % on both
# sides in 47-78 % of the minutes of a day (above MIN_POINTS), +-1 % in none; the USD-M view is about 0.3 %, so it
# reached neither (+-0.25 % in 41-65 %, but the collector stores no such column). docs/changes/...-slice3.md. Keys
# name the store columns; ``Store.depth_rows`` reads only bid_05 / ask_05.
BOOK_BANDS: dict[str, dict[str, float]] = {"binance": {"05": 0.005}, "binanceusdm": {}}
JOURNAL_CHECK_MS = 3 * sd.HOUR_MS + 15 * sd.MIN_MS  # liquidation_feed: a window of 3 h 15 min always holds two whole hours
MINUTE_COLS = ("t", "close", "ext", "new_ext", "against", "with_", "delta", "cvd", "back_in_block", "since_ext", "state")
# Item 12б of the card: the forward (b) of item 12 starts on this NYSE day (verify_savage_new_window.FORWARD_FROM).
C1_FROM = date(2026, 12, 28)
C1_TABLE = "c1_events.csv"
C1_LOOKBACK_MIN = 1441  # nw.day_sign reads close(t0 - 1441); nw.pos24 the bars from t0 - 1440
C1_COLS = ("t_utc", "side", "pos24", "in_zone", "day_sign", "dist", "dn", "news", "news_cal", "news_cal_kinds", "news_cal_feed")


class Phase:
    """Factors of one phase: ``factors`` (None = missing) and ``missing`` (group -> reason). Every None factor is named
    by ``fail`` / ``note`` (``explained``); ``flag_unexplained`` puts any other one into ``missing``, so an empty cell
    never comes without a reason (BACKLOG 21.12)."""

    def __init__(self, asof: int) -> None:
        self.asof = asof
        self.factors: dict[str, Any] = {}
        self.missing: dict[str, str] = {}
        self.explained: set[str] = set()

    def fail(self, group: str, fields: Iterable[str], reason: str) -> None:
        fields = list(fields)
        for f in fields:
            self.factors[f] = None
        self.note(group, reason, fields)

    def note(self, key: str, reason: str, fields: Iterable[str]) -> None:
        """``reason`` under ``key`` in ``missing`` for the empty ``fields`` (a key ending in ``sd.NOTE_SUFFIX`` is a
        state such as 'no dump', not a failed input: the post leaves it out)."""
        self.missing[key] = reason
        self.explained.update(fields)

    def flag_unexplained(self) -> None:
        left = sorted(f for f, v in self.factors.items() if v is None and f not in self.explained)
        if left:
            self.missing["unexplained"] = f"empty without a recorded reason: {', '.join(left)}"[:300]

    def as_dict(self) -> dict[str, Any]:
        return {"asof": self.asof, "factors": self.factors, "missing": self.missing}


def reason_of(e: BaseException) -> str:
    if isinstance(e, ProviderError):
        return f"{e.reason}: {e.detail}"[:160] if e.detail else e.reason
    return f"{type(e).__name__}: {e}"[:160]


# ---------------------------------------------------------------- inputs


class CoinGlass:
    """CoinGlass live records by UTC day of the poll, read once per day file; untrusted data, parsed as JSON only."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._days: dict[str, list[dict[str, Any]] | None] = {}

    def _day(self, day: str) -> list[dict[str, Any]] | None:
        if day not in self._days:
            p = self.root / f"{day}.jsonl"
            recs: list[dict[str, Any]] | None = None
            try:
                # Bad bytes become U+FFFD, so a damaged line fails json.loads and is skipped instead of the whole file.
                with p.open(encoding="utf-8", errors="replace") as fh:
                    recs = []
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(r, dict):
                            recs.append(r)
            except OSError:
                recs = None
            self._days[day] = recs
        return self._days[day]

    def records(self, start_ms: int, end_ms: int) -> tuple[list[dict[str, Any]], str | None]:
        """Records polled in ``[start_ms, end_ms)`` and None, or ([], reason) when no day file of the span exists."""
        d, last = datetime.fromtimestamp(start_ms / 1000, UTC).date(), datetime.fromtimestamp((end_ms - 1) / 1000, UTC).date()
        out: list[dict[str, Any]] = []
        found = False
        while d <= last:
            recs = self._day(d.isoformat())
            if recs is not None:
                found = True
                out.extend(r for r in recs if isinstance(r.get("t"), int) and start_ms <= r["t"] < end_ms)
            d += timedelta(days=1)
        if not found:
            return [], f"no CoinGlass live file in {self.root} for the window"
        return out, None


class Store:
    """Read-only store queries; a missing or unreadable store gives a reason, not an exception."""

    def __init__(self, path: Path) -> None:
        self.con, self.reason = cmn.open_ro(path)
        if self.con is not None:
            self.con.execute("PRAGMA busy_timeout = 30000")

    def depth_rows(self, venue: str, start_ms: int, end_ms: int) -> list[tuple[Any, ...]]:
        """``(ts, bid_05, ask_05, bid_view, ask_view, walls_bid, walls_ask)``: the only band used is 0.5 % (``BOOK_BANDS``)."""
        assert self.con is not None
        q = (
            "SELECT ts, bid_05, ask_05, bid_view, ask_view, walls_bid, walls_ask FROM book_depth_minute"
            " WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ? ORDER BY ts"
        )
        return self.con.execute(q, (venue, SYMBOL, start_ms // 1000, -(-end_ms // 1000))).fetchall()

    def wall_rows(self, start_ms: int, end_ms: int) -> list[tuple[Any, ...]]:
        assert self.con is not None
        marks = ", ".join("?" * len(sd.WALL_VENUES))
        q = (
            "SELECT venue, side, price, size_max, reason, close_ms FROM book_wall_event"
            f" WHERE venue IN ({marks}) AND symbol = ? AND close_ms >= ? AND close_ms < ?"
        )
        return self.con.execute(q, (*sd.WALL_VENUES, SYMBOL, start_ms, end_ms)).fetchall()

    def liquidation_rows(self, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        """Stored liquidations whose symbol starts with 'BTC' in the window (``sd.stream_liquidations`` picks the BTC
        contracts and cuts the window exactly)."""
        assert self.con is not None
        cols = ("ts", "venue", "symbol", "side", "qty", "price", "notional_usd", "qty_src")
        q = f"SELECT {', '.join(cols)} FROM liquidations WHERE symbol >= 'BTC' AND symbol < 'BTD' AND ts >= ? AND ts < ?"
        return [dict(zip(cols, r, strict=True)) for r in self.con.execute(q, (start_ms // 1000, -(-end_ms // 1000)))]

    def liquidation_journal(self, since_s: int, until_s: int) -> dict[str, Any]:
        """The collector's connection journal for the window, as ``Store.liquidation_stream_window`` in the server's
        store (``first`` = exchange -> oldest hour, ``hours`` = (exchange, hour_ts, connected_s)). The SQL is a copy of
        that method's (a sync connection here, aiosqlite there): change both together;
        ``test_liquidation_journal_matches_the_server_store_query`` runs the two on one database."""
        assert self.con is not None
        ex = tuple(JOURNAL_EXCHANGE.values())
        marks = ",".join("?" * len(ex))
        first = self.con.execute(
            f"SELECT exchange, MIN(hour_ts) FROM liquidation_stream_hour WHERE hour_ts >= 0 AND hour_ts <= ?"
            f" AND exchange IN ({marks}) GROUP BY exchange",
            (until_s, *ex),
        ).fetchall()
        hours = self.con.execute(
            "SELECT exchange, hour_ts, connected_s FROM liquidation_stream_hour WHERE hour_ts > ? AND hour_ts <= ?"
            f" AND typeof(connected_s) IN ('integer', 'real') AND exchange IN ({marks}) ORDER BY exchange, hour_ts",
            (since_s - 3600, until_s, *ex),
        ).fetchall()
        return {"first": {r[0]: r[1] for r in first}, "hours": [tuple(r) for r in hours]}

    def close(self) -> None:
        if self.con is not None:
            self.con.close()


# ---------------------------------------------------------------- factor groups


def depth_factors(ph: Phase, cg: CoinGlass, store: Store) -> None:
    asof = ph.asof
    recs, why = cg.records(asof - 3 * sd.DAY_MS, asof)
    for name, key in CG_DEPTH.items():
        fields = [f"{name}_{m}_{w}" for w in WINDOWS for m in ("imb", "delta_usd")]
        if why:
            ph.fail(name, fields, why)
            continue
        t, b, a = sd.cg_depth_series(recs, key)
        for w, ms in WINDOWS.items():
            r = sd.depth_delta(t, b, a, asof=asof, window_ms=ms, min_points=MIN_POINTS[w])
            ph.factors[f"{name}_imb_{w}"], ph.factors[f"{name}_delta_usd_{w}"] = r["imb"], r["delta"]
            if r["imb"] is None:
                ph.note(f"{name}_{w}", f"{r['n']} CoinGlass polls, need {MIN_POINTS[w]}", [f"{name}_imb_{w}", f"{name}_delta_usd_{w}"])
    for venue in BOOK_VENUES:
        group = f"book_{venue}"
        bands = BOOK_BANDS[venue]
        fields = [f"{group}_{band}_{m}_{w}" for band in bands for w in WINDOWS for m in ("imb", "delta_btc")]
        fields += [f"walls_{venue}_open_bid", f"walls_{venue}_open_ask"]
        if store.con is None:
            ph.fail(group, fields, f"store {store.reason}")
            continue
        try:
            rows = store.depth_rows(venue, asof - (3 * sd.DAY_MS if bands else 2 * sd.MIN_MS), asof)
        except sqlite3.Error as e:
            ph.fail(group, fields, reason_of(e))
            continue
        cols = list(zip(*rows, strict=True)) if rows else [()] * 7
        for band, frac in bands.items():
            bid = [x if x is not None else float("nan") for x in cols[1]]
            ask = [x if x is not None else float("nan") for x in cols[2]]
            bv = [x if x is not None else 0.0 for x in cols[3]]
            av = [x if x is not None else 0.0 for x in cols[4]]
            t, b, a = sd.book_band(list(cols[0]), bid, ask, bv, av, frac)
            for w, ms in WINDOWS.items():
                r = sd.depth_delta(t, b, a, asof=asof, window_ms=ms, min_points=MIN_POINTS[w])
                ph.factors[f"{group}_{band}_imb_{w}"], ph.factors[f"{group}_{band}_delta_btc_{w}"] = r["imb"], r["delta"]
                if r["imb"] is None:
                    ph.note(
                        f"{group}_{band}_{w}",
                        f"book reaches +-{frac:.1%} in {r['n']} minutes, need {MIN_POINTS[w]}",
                        [f"{group}_{band}_imb_{w}", f"{group}_{band}_delta_btc_{w}"],
                    )
        last = [r for r in rows if asof - 2 * sd.MIN_MS <= int(r[0]) * 1000 < asof]
        if last and last[-1][5] is not None and last[-1][6] is not None:
            ph.factors[f"walls_{venue}_open_bid"], ph.factors[f"walls_{venue}_open_ask"] = int(last[-1][5]), int(last[-1][6])
        else:
            ph.fail(f"walls_{venue}_open", [f"walls_{venue}_open_bid", f"walls_{venue}_open_ask"], "no book row in the last 2 minutes")


def wall_factors(ph: Phase, store: Store) -> None:
    keys = [f"walls_{k}" for k in sd.walls_summary([], asof=ph.asof)]
    if store.con is None:
        ph.fail("walls_24h", keys, f"store {store.reason}")
        return
    try:
        rows = store.wall_rows(ph.asof - sd.DAY_MS, ph.asof)
    except sqlite3.Error as e:
        ph.fail("walls_24h", keys, reason_of(e))
        return
    for k, v in sd.walls_summary(rows, asof=ph.asof).items():
        ph.factors[f"walls_{k}"] = v
    none = [f"{v} {s}" for v in sd.WALL_VENUES for s in ("bid", "ask") if ph.factors[f"walls_{v}_top_{s}_price"] is None]
    if none:
        fields = [f"walls_{v.replace(' ', '_top_')}_{m}" for v in none for m in ("price", "usd", "reason")]
        ph.note(f"walls_top{sd.NOTE_SUFFIX}", f"no wall closed in the last 24 h: {', '.join(none)}", fields)


def flow_factors(ph: Phase, cg: CoinGlass, block: tuple[int, int] | None) -> None:
    asof = ph.asof
    recs, why = cg.records(asof - sd.DAY_MS - sd.BAR4H_MS, asof)
    spans = {"60m": (asof - sd.HOUR_MS, asof)}
    if block:
        spans["block"] = block
    for name, key in CG_TAKER.items():
        obs = sd.cg_running_obs(recs, key, TAKER_FIELDS) if not why else {}
        for span, (a, z) in spans.items():
            fields = [f"{name}_delta_usd_{span}", f"{name}_buy_share_{span}"]
            w = sd.window_flow(obs, a, z, 2)
            if why or not w["complete"] or w["values"] is None:
                ph.fail(f"{name}_{span}", fields, why or "CoinGlass polls missing or stale at a window edge")
                continue
            buy, sell = w["values"]
            ph.factors[fields[0]] = buy - sell
            ph.factors[fields[1]] = buy / (buy + sell) if buy + sell > 0 else None
            if ph.factors[fields[1]] is None:
                ph.note(f"{name}_{span}_share", "no taker volume in the window", fields[1:])
    obs = sd.cg_running_obs(recs, CG_LIQ, LIQ_FIELDS) if not why else {}
    for span, (a, z) in {"60m": (asof - sd.HOUR_MS, asof), "24h": (asof - sd.DAY_MS, asof)}.items():
        fields = [f"cg_liq_long_usd_{span}", f"cg_liq_short_usd_{span}"]
        w = sd.window_flow(obs, a, z, 2)
        if why or not w["complete"] or w["values"] is None:
            ph.fail(f"cg_liq_{span}", fields, why or "CoinGlass polls missing or stale at a window edge")
            continue
        ph.factors[fields[0]], ph.factors[fields[1]] = w["values"]


def stream_liq_factors(ph: Phase, store: Store, now: int, live: bool = False) -> None:
    """Our own liquidation stream (``liquidations``, all three collector venues, BTC contracts) next to CoinGlass's
    ``cg_liq_*``: USD of longs / shorts liquidated in the last 60 min and 24 h. A window is a reason, not a number, when
    the store cannot be read, when no collector journal covers it, when an exchange's journal starts inside the checked
    span or is absent (``sd.stream_journal_unknown``), or when the journal shows a material gap for any exchange (a
    partial sum would read as a quiet market). Old Binance COIN-M rows left out by ``correct_binance_coinm`` keep the
    number and add ``liq_stream_{span}_coinm`` to ``missing``. The journal is checked over at least ``JOURNAL_CHECK_MS``:
    its rules need 75 min (share) and 2 h 15 min (two dead hours in a row), more than the 60 min window. They miss a
    stop shorter than an hour, so the 60 min window also has ``sd.stream_window_gaps`` (12 min lost in the journal hours
    over it; ``now``, the run's wall clock in ms, tells it which hours the journal has closed and so count whole). Hourly
    and 15 min behind, the journal does not see a stop in the last 15 min before asof: such a 60 min zero is not proven
    quiet. On a live run the connected seconds of the collector's last run (up to 15 min) can also hide a loss before
    them in the asof hour.

    ``live`` (a run within ``LIVE_LAG_MS`` of asof): the collector stores rows in batches of 100 or at the end of its
    10 min run, so the last ~10 min of Bybit and OKX (a few minutes of Binance) are often not in the store yet. The 60
    min figure stays, with ``sd.STREAM_LIVE_KEY`` in ``missing`` (the post labels it); the backfill row has the tail."""
    asof = ph.asof
    spans = {"60m": sd.HOUR_MS, "24h": sd.DAY_MS}
    for span, ms in spans.items():
        group, fields = f"liq_stream_{span}", [f"liq_stream_long_usd_{span}", f"liq_stream_short_usd_{span}"]
        if store.con is None:
            ph.fail(group, fields, f"store {store.reason}")
            continue
        check_s = max(ms, JOURNAL_CHECK_MS) // 1000
        try:
            rows = store.liquidation_rows(asof - ms, asof)
            journal = store.liquidation_journal(asof // 1000 - check_s, asof // 1000)
        except sqlite3.Error as e:
            ph.fail(group, fields, reason_of(e))
            continue
        cov = link_coverage(
            now_ts=asof // 1000,
            window_s=check_s,
            exchanges=tuple(JOURNAL_EXCHANGE.values()),
            first_hour=journal["first"],
            hours=journal["hours"],
        )
        if not any(c["checked_s"] for c in cov):
            why = "no collector journal covers the window"
        else:
            why = sd.stream_link_gaps(cov) or sd.stream_journal_unknown(cov)
        if not why and span == "60m":
            why = sd.stream_window_gaps(
                journal["hours"],
                journal["first"],
                exchanges=tuple(JOURNAL_EXCHANGE.values()),
                start_s=(asof - ms) // 1000,
                now_s=asof // 1000,
                journal_now_s=now // 1000,
            )
        if why:
            ph.fail(group, fields, why)
            continue
        s = sd.stream_liquidations(rows, asof - ms, asof)
        ph.factors[fields[0]], ph.factors[fields[1]] = s["long_usd"], s["short_usd"]
        if s["coinm_dropped"]:  # old COIN-M rows left out: the sum is lower, say why (review 2026-12-20 slice 4, item 4)
            ph.missing[f"{group}_coinm"] = binance_coinm_note(s["coinm_corrected"], s["coinm_dropped"])
        if live and span == "60m":
            ph.missing[sd.STREAM_LIVE_KEY] = sd.STREAM_LIVE_NOTE


BLOCK_FIELDS = ("block_high", "block_low", "block_poc", "block_vwap", "block_volume_btc", "block_delta_btc", "block_source")


def block_factors(
    ph: Phase,
    trades: Mapping[str, Any] | None,
    trades_why: str | None,
    k: Mapping[str, Any] | None,
    start: int,
    end: int,
    source: str | None = "aggtrades_spot",
    prefix: str = "",
    k_why: str | None = None,
) -> None:
    """The block's factors from aggTrades, else from 1m bars (``k_why``: why there are none); ``prefix`` 'perp_' for
    the USD-M perp."""
    b = sd.trade_block(trades, start, end) if trades is not None else None
    if b is None:
        if trades_why is None:
            trades_why = "no aggTrades in the block"
        b = sd.kline_block(k, start, end) if k is not None else None
        source = "klines_1m"
        if b is not None:
            ph.missing[f"{prefix}block_poc_aggtrades"] = f"{trades_why}; POC approximated from 1m bars"
    if b is None:
        bars = k_why if k is None and k_why else "none in the block"
        ph.fail(f"{prefix}block", [prefix + f for f in BLOCK_FIELDS], f"aggTrades: {trades_why}; 1m bars: {bars}")
        return
    vals = {
        "block_high": b["high"],
        "block_low": b["low"],
        "block_poc": b["poc"],
        "block_vwap": b["vwap"],
        "block_volume_btc": b["volume"],
        "block_delta_btc": b["delta"],
        "block_source": source,
    }
    ph.factors.update({prefix + k_: v for k_, v in vals.items()})
    if b["vwap"] is None:
        ph.note(f"{prefix}block_vwap", "no volume in the block", [f"{prefix}block_vwap"])


def minute_taker_delta(obs: Mapping[int, Any], t: int) -> float | None:
    """Taker buy - sell USD of the minute row opening at ``t``: the change of the running total between the last poll
    at or before ``t`` and the last poll at or before ``t + 1m``, each at most 1 minute old (one missed poll gives None
    instead of gluing several minutes into one row). Lookahead-free, so it lags the bar by the poll offset:
    ``coinglass_live.py`` polls at about :15 of each minute, so the row covers about ``[t - 45 s, t + 15 s)``, mostly
    the previous minute. Across a 4h reset the tail of the old bar after its last poll is lost (about 45 s)."""
    w = sd.window_flow(obs, t, t + sd.MIN_MS, 2, max_stale_ms=sd.MIN_MS)
    return w["values"][0] - w["values"][1] if w["complete"] and w["values"] else None


SESSION_FIELDS = (
    "block_full_high",
    "block_full_low",
    "price_open",
    "dump_side",
    "dump_ms",
    "dump_ext",
    "dump_depth_pct",
    "final_state",
    "first_absorbed_ms",
    "price",
)

# factors.csv is one table for every phase, so a row has empty cells under the other phases' columns. BACKLOG 21.12:
# the session row's empty POC, CoinGlass, walls and liquidation cells, with ``missing`` empty, read as a silent
# failure, but the session phase never computes them. Each row names them under ``SCOPE_KEY``: (label, the row that
# has them, fnmatch patterns of the columns; ``test_every_empty_cell_of_a_row_has_a_reason`` checks the patterns).
_SESSION_COLS = tuple(p + f for p in ("", "perp_") for f in SESSION_FIELDS)
_BLOCK_COLS = (*(p + f for p in ("", "perp_") for f in BLOCK_FIELDS), "cg_taker_*_block")
_DUMP = (
    "the dump and absorption (block_full_*, price_open, dump_*, final_state, first_absorbed_ms, the same with perp_, perp_price)",
    "session",
    _SESSION_COLS,
)
_BLOCK = ("the 08:30-09:25 ET block and its taker flow (block_*, perp_block_*, cg_taker_*_block)", "pre_open", _BLOCK_COLS)
_CHANGE = ("change_from_open", "evening", ("change_from_open",))
NOT_IN_PHASE: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    "pre_open": (_DUMP, _CHANGE),
    "session": (
        _BLOCK,
        (
            "depth, walls, CoinGlass taker and liquidations, our stream (cg_*, book_*, walls_*, liq_stream_*)",
            "pre_open and evening",
            ("cg_*", "book_*", "walls_*", "liq_stream_*"),
        ),
        _CHANGE,
    ),
    "evening": (_BLOCK, _DUMP),
}
SCOPE_KEY = f"not_in_phase{sd.NOTE_SUFFIX}"


def scope_note(phase: str) -> str:
    """Why a ``phase`` row has empty cells under the other phases' columns (``NOT_IN_PHASE``)."""
    return "not computed in this phase, see the other rows: " + "; ".join(f"{label}: {row}" for label, row, _ in NOT_IN_PHASE[phase])


def dump_factors(ph: Phase, ck: sd.SessionClock, k: Mapping[str, Any] | None, k_why: str | None, prefix: str = "") -> list[dict[str, Any]]:
    """The dump and the absorption minutes of one market's 1m bars; factors under ``prefix`` ('perp_' for USD-M)."""
    fields = [prefix + f for f in SESSION_FIELDS]
    if k is None:
        ph.fail(f"{prefix}dump", fields, f"1m bars: {k_why}")
        return []
    kb = sd.kline_block(k, ck.block_start, ck.open_at)
    n_open = int(((k["t"] >= ck.open_at) & (k["t"] < ck.sweep_end)).sum())
    if kb is None or n_open == 0:
        ph.fail(f"{prefix}dump", fields, "no 1m bars in the block or in 09:30-10:00 ET")
        return []
    if kb["minutes"] < 60 or n_open < 30:
        ph.missing[f"{prefix}klines_gaps"] = f"1m bars: {kb['minutes']}/60 in the block, {n_open}/30 in 09:30-10:00 ET"
    i_open = k["t"] == ck.open_at
    side, idx = sd.find_dump(k, ck, kb["high"], kb["low"])
    vals: dict[str, Any] = dict.fromkeys(SESSION_FIELDS)
    vals.update(
        {
            "block_full_high": kb["high"],
            "block_full_low": kb["low"],
            "price_open": float(k["o"][i_open][0]) if i_open.any() else None,
            "dump_side": side,
            "price": sd.price_at(k, ph.asof),
        }
    )
    rows: list[dict[str, Any]] = []
    if side in ("down", "up") and idx is not None:
        rows = sd.absorption_minutes(k, idx, ck.session_end, side, kb["high"], kb["low"], ck.open_at)
        s = sd.session_summary(rows, side, kb["high"], kb["low"])
        vals.update(
            {
                "dump_ms": int(k["t"][idx]),
                "dump_ext": s["ext"],
                "dump_depth_pct": s["depth_pct"],
                "final_state": s["final_state"],
                "first_absorbed_ms": s["first_absorbed_ms"],
            }
        )
    ph.factors.update({prefix + f: v for f, v in vals.items()})
    # Empty session cells with their reason (BACKLOG 21.12). No dump, a bar that broke both edges or no absorption is
    # a state, not a failed input: a ``_note`` key, which the post leaves out (its session line says it).
    if vals["price"] is None:
        ph.note(f"{prefix}price", "1m bars: no bar closed in the 5 minutes before asof", [f"{prefix}price"])
    if vals["price_open"] is None:
        ph.note(f"{prefix}price_open", "1m bars: no bar at 09:30 ET", [f"{prefix}price_open"])
    state = ("dump_ms", "dump_ext", "dump_depth_pct", "final_state", "first_absorbed_ms")
    if side is None:
        ph.note(
            f"{prefix}dump{sd.NOTE_SUFFIX}",
            "no dump: no bar of 09:30-10:00 ET traded beyond the block",
            [prefix + f for f in ("dump_side", *state)],
        )
    elif side == "both":
        ph.note(f"{prefix}dump{sd.NOTE_SUFFIX}", "the first bar beyond the block broke both edges: no state", [prefix + f for f in state])
    elif vals["first_absorbed_ms"] is None and vals["final_state"] is not None:
        ph.note(f"{prefix}absorbed{sd.NOTE_SUFFIX}", "not absorbed by 11:00 ET", [f"{prefix}first_absorbed_ms"])
    return rows


def session_factors(
    ph: Phase,
    ck: sd.SessionClock,
    k: Mapping[str, Any] | None,
    k_why: str | None,
    cg: CoinGlass,
    kp: Mapping[str, Any] | None = None,
    kp_why: str | None = "not fetched",
) -> list[dict[str, Any]]:
    """Spot (``k``) and USD-M perp (``kp``) dumps; the minute rows of both (perp columns ``perp_*``) with CoinGlass
    taker flow per minute."""
    rows = sd.merge_minutes(dump_factors(ph, ck, k, k_why), dump_factors(ph, ck, kp, kp_why, "perp_"))
    if not rows:
        return []
    recs, why = cg.records(ck.open_at - sd.BAR4H_MS, ck.session_end)
    obs = {name: sd.cg_running_obs(recs, key, TAKER_FIELDS) for name, key in CG_TAKER.items()} if not why else {}
    for r in rows:
        for name in CG_TAKER:
            r[f"{name}_delta_usd"] = minute_taker_delta(obs.get(name, {}), r["t"])
    if why:
        ph.missing["minutes_cg_taker"] = why
    return rows


# ---------------------------------------------------------------- network inputs


async def fetch_klines(rt: Any, start: int, end: int, now: int, market: str = "spot") -> tuple[dict[str, Any] | None, str | None]:
    """Closed 1m bars of BTCUSDT on Binance spot (``market`` 'spot') or USD-M (``'um'``), or (None, reason)."""
    if rt is None:
        return None, "network off (--no-net)"
    try:
        venue = rt.binance_spot if market == "spot" else rt.binance_futures
        f = await venue.klines_range(SYMBOL, "1m", start, end, max_pages=2)
    except Exception as e:  # ProviderError or anything else: the row is still written, with the reason
        return None, reason_of(e)
    k = sd.closed_klines(sd.parse_klines(f.data.get("rows", [])), now)
    if not k["t"].size:
        return None, "no closed 1m bars"
    return k, None


async def fetch_trades(rt: Any, start: int, end: int, market: str = "spot") -> tuple[dict[str, Any] | None, str | None, str | None]:
    """(trades, None, source) of the block, or (None, reason, None). The data.binance.vision archive first (one file,
    published the next day: the backfill), else (a failure, or no trade of the window in the answered file), for spot
    only, the REST ``aggTrades`` pages (live, about 60 requests a
    block). The USD-M perp (``market`` 'um') has no REST walk: its block holds about twice the spot trades (17.12: 755 k
    against 399 k in 4 h), about 170 pages of fapi weight 20 a block, over the 2400 weight a minute and the 90 s budget;
    live, its POC is from 1m bars. Any failure is a reason for the row, never an exception: the post still goes out
    with the 1m-bar POC."""
    if rt is None:
        return None, "network off (--no-net)", None
    try:
        f = await rt.binance_aggtrades.windows(market, SYMBOL, [(start, end)])
        trades = f.data[0]  # one dict per window by contract; an empty list is a reason, not a crash
        # An answered day with no trade in the window (review 2026-12-20 slice 3, item 6) is a reason too: try REST.
        why = None if len(trades["ts_ms"]) else "archive: no trades in the window"
    except Exception as e:  # as in fetch_klines
        why = f"archive: {reason_of(e)}"
    if why is None:
        return trades, None, f"aggtrades_{market}"
    if market != "spot":
        return None, f"{why}; no REST walk for USD-M", None
    try:
        f = await asyncio.wait_for(rt.binance_spot.agg_trades_range(SYMBOL, start, end), REST_BUDGET_S)
        return f.data, None, "aggtrades_spot_rest"
    except TimeoutError:  # a slow exchange: the 1m-bar POC, inside the unit's TimeoutStartSec
        return None, f"{why}; REST: TimeoutError: no whole block in {REST_BUDGET_S:g} s", None
    except Exception as e:  # as above
        return None, f"{why}; REST: {reason_of(e)}", None


# ---------------------------------------------------------------- C1 events of item 12 (forward (b), no R)


def _new_window() -> Any:
    """``scripts/verify_savage_new_window.py``, imported only when C1 events are written: its ``event_rows`` and
    ``releases`` are the registered code of item 12, reused as they are so the flags cannot drift from it."""
    import verify_savage_new_window as vnw  # noqa: PLC0415

    return vnw


def usd_releases(
    feed: Sequence[Mapping[str, Any]], seed: Sequence[Mapping[str, Any]], lo: int, hi: int
) -> tuple[list[tuple[int, str]], bool]:
    """(epoch minute, kind) of the USD high-impact releases in minutes [lo, hi] by the ``macro_calendar`` rules (the
    ForexFactory feed where its rows reach, the seed elsewhere), and whether the feed's span covers the whole of [lo, hi]."""
    res = build_macro_calendar(list(feed), list(seed), datetime.fromtimestamp(lo * 60, UTC), 1)
    out = []
    for e in res["events"]:
        m = int(datetime.fromisoformat(e["ts_utc"]).timestamp()) // 60
        if e["country"] == "USD" and lo <= m <= hi:
            out.append((m, e["kind"]))
    f = res["feed"]
    covered = bool(f["covers_from"]) and datetime.fromisoformat(f["covers_from"]).timestamp() <= lo * 60
    covered = covered and (hi + 1) * 60 <= datetime.fromisoformat(f["covers_to"]).timestamp()
    return sorted(out), covered


async def fetch_feed(rt: Any) -> tuple[list[dict[str, Any]], str | None]:
    """This week's ForexFactory rows (``rt.forexfactory``), or ([], reason)."""
    if rt is None:
        return [], "network off (--no-net)"
    try:
        f = await rt.forexfactory.this_week()
    except ProviderError as e:  # the seed fills the day; the detail's body (an HTML error page) is not kept
        return [], f"{e.reason}: {e.detail.split(':', 1)[0]}" if e.detail else e.reason
    except Exception as e:  # anything else: as above
        return [], reason_of(e)
    return [r for r in f.data if isinstance(r, dict)], None


async def c1_collect(day: date, now: int, rt: Any) -> dict[str, Any]:
    """C1 events of ET ``day`` for item 12б: the deduplicated C1 situations (``ssf.day_signals`` + ``ssf.dedup_events``,
    ET [06:30, 12:30)) of the USD-M 1m bars with the flags of ``verify_savage_new_window.event_rows`` (pos24, in_zone,
    day_sign, dist, dn, ``news`` on the events seed) plus ``news_cal`` (``nw.news_flag`` on the USD high-impact releases
    of the macro_calendar rules, their kinds and whether the feed covered the day). No exit, no R, no decision: pos24 is
    descriptive (H2 was killed on set (c)), the news flags are the observation of H3. An unknown flag is None, never 0:
    ``news`` after the seed's last event or with the seed unreadable, ``news_cal`` when neither the feed nor the seed
    covers the day or the calendar cannot be built from the feed (a corrupt row). Never raises: a failed input is a
    reason in ``missing`` and ``n`` is None when no event could be looked for."""
    vnw = _new_window()
    a, z = ssf.et_minute(day, 6, 30), ssf.et_minute(day, 12, 30)
    start = a - C1_LOOKBACK_MIN
    k, why = await fetch_klines(rt, start * sd.MIN_MS, z * sd.MIN_MS, now, "um")
    if k is None:
        return {"events": [], "n": None, "k1m_missing": None, "news_cal_feed": None, "missing": {"c1_bars": f"1m USD-M bars: {why}"}}
    o, h, lo_, c = ({int(t) // sd.MIN_MS: float(x) for t, x in zip(k["t"], k[col], strict=True)} for col in ("o", "h", "l", "c"))
    bars = ssf.Ohlc(o, h, lo_, c)
    missing: dict[str, str] = {}
    gaps = sum(1 for m in range(start, z) if m not in c)
    if gaps:
        missing["c1_bars"] = f"{gaps} of {z - start} 1m USD-M bars missing: an event near them may be absent or lack pos24 / dist"
    seed_rel: list[int] | None
    try:
        seed_rel = vnw.releases()
        seed = json.loads(vnw.SEED_EVENTS.read_text())["events"]
        seed_last = datetime.fromtimestamp(max(int(e["ts"]) for e in seed), ET).date()
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as e:
        seed_rel, seed, seed_last = None, [], None
        missing["news_seed"] = f"events seed: {reason_of(e)}; news unknown"
    seed_covers = seed_last is not None and day <= seed_last
    if seed_last is not None and not seed_covers:  # no release in the seed after its last event is not "no release"
        seed_rel = None
        missing["news_seed"] = f"the events seed ends {seed_last.isoformat()}; news unknown after it"
    feed, f_why = await fetch_feed(rt)
    try:
        cal, covered = usd_releases(feed, seed, a - nw.NEWS_BEFORE_MIN, z - 1 + nw.NEWS_AFTER_MIN)
        cal_known = covered or seed_covers
    except Exception as e:  # a corrupt feed row (a date at the edge of datetime: OverflowError) must not cost the events
        cal, covered, cal_known = [], False, False
        missing["news_cal"] = f"macro calendar from the ForexFactory feed: {reason_of(e)}; news_cal unknown"
    if not covered and "news_cal" not in missing:
        src = f"ForexFactory: {f_why}" if f_why else "the ForexFactory weekly feed does not cover the day"
        tail = "news_cal from the seed only (CPI / NFP / FOMC)" if seed_covers else "nor does the seed: news_cal unknown"
        missing["news_cal_feed"] = f"{src}; {tail}"
    events = []
    for ev in vnw.event_rows(bars, day, seed_rel or [], sd.HOLIDAYS):
        m = ev["minute"]
        kinds = sorted({kind for r, kind in cal if m - nw.NEWS_BEFORE_MIN <= r <= m + nw.NEWS_AFTER_MIN})
        events.append(
            {
                **ev,
                "news": ev["news"] if seed_rel is not None else None,
                "news_cal": nw.news_flag(m, [r for r, _ in cal]) if cal_known else None,
                "news_cal_kinds": ";".join(kinds) if cal_known else None,
                "news_cal_feed": covered,
            }
        )
    return {"events": events, "n": len(events), "k1m_missing": gaps, "news_cal_feed": covered, "missing": missing}


# ---------------------------------------------------------------- run


def phase_asof(ck: sd.SessionClock, phase: str) -> int:
    return {"pre_open": ck.pre_open, "session": ck.session_end, "evening": ck.evening}[phase]


def run_kind(asof: int, now: int) -> str:
    """'live' for a run within ``LIVE_LAG_MS`` after the phase's asof (the snapshot a post showed), else 'backfill'."""
    return "live" if now - asof <= LIVE_LAG_MS else "backfill"


def previous_session(today: date) -> date | None:
    """The last NYSE day strictly before ``today`` (New York date), None when the calendar ends first."""
    d = today - timedelta(days=1)
    for _ in range(10):  # the longest closure (weekend plus holidays) is far shorter
        if sd.is_nyse_day(d):
            return d
        d -= timedelta(days=1)
    return None


async def collect(
    day: date, phases: Sequence[str], now: int, rt: Any, db: Path, cg_dir: Path
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Phase records ``{phase: {"asof", "factors", "missing"}}`` and the minute rows of the session. Never raises on a
    missing input: each factor group records its reason."""
    ck = sd.session_clock(day)
    cg, store = CoinGlass(cg_dir), Store(db)
    out: dict[str, dict[str, Any]] = {}
    minutes: list[dict[str, Any]] = []
    try:
        end = min(max(phase_asof(ck, p) for p in phases), now)
        k, k_why = await fetch_klines(rt, ck.block_start, end, now)
        kp, kp_why = None, None
        if {"pre_open", "session"} & set(phases):
            kp, kp_why = await fetch_klines(rt, ck.block_start, min(ck.session_end, end), now, "um")
        for p in phases:
            ph = Phase(phase_asof(ck, p))
            if p == "pre_open":
                trades, t_why, t_source = await fetch_trades(rt, ck.block_start, ck.pre_open)
                ph.factors["price"] = sd.price_at(k, ph.asof) if k is not None else None
                if ph.factors["price"] is None:
                    ph.note("price", f"1m bars: {k_why or 'no bar closed in the 5 minutes before asof'}", ["price"])
                block_factors(ph, trades, t_why, k, ck.block_start, ck.pre_open, t_source, k_why=k_why)
                trades, t_why, t_source = await fetch_trades(rt, ck.block_start, ck.pre_open, "um")
                block_factors(ph, trades, t_why, kp, ck.block_start, ck.pre_open, t_source, prefix="perp_", k_why=kp_why)
                depth_factors(ph, cg, store)
                wall_factors(ph, store)
                flow_factors(ph, cg, (ck.block_start, ck.pre_open))
                stream_liq_factors(ph, store, now, run_kind(ph.asof, now) == "live")
            elif p == "session":
                minutes = session_factors(ph, ck, k, k_why, cg, kp, kp_why)
            else:
                price = sd.price_at(k, ph.asof) if k is not None else None
                i_open = k["t"] == ck.open_at if k is not None else None
                p_open = float(k["o"][i_open][0]) if k is not None and i_open is not None and i_open.any() else None
                ph.factors["price"] = price
                ph.factors["change_from_open"] = price / p_open - 1 if price is not None and p_open else None
                if price is None or p_open is None:
                    ph.note("price", f"1m bars: {k_why or 'no bar at 09:30 ET or at the close'}", ["price", "change_from_open"])
                depth_factors(ph, cg, store)
                wall_factors(ph, store)
                flow_factors(ph, cg, None)
                stream_liq_factors(ph, store, now, run_kind(ph.asof, now) == "live")
            ph.note(SCOPE_KEY, scope_note(p), ())
            ph.flag_unexplained()
            out[p] = {**ph.as_dict(), "run_kind": run_kind(ph.asof, now)}
    finally:
        store.close()
    return out, minutes


def cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return repr(round(v, 6))
    return str(v)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M")


def merge_csv(
    path: Path,
    rows: Sequence[Mapping[str, Any]],
    key: Sequence[str],
    *,
    tag: str,
    drop_date: str | None = None,
    added_key: Sequence[str] = (),
    drop_match: Mapping[str, str] | None = None,
) -> None:
    """Write ``rows`` into the CSV at ``path`` in one atomic UTF-8 write (``common_helpers.replace_text``), replacing
    the existing rows with the same ``key`` values and, with ``drop_date``, every existing row of that ``date`` (with
    ``drop_match``, every existing row whose cells equal all of its values); columns
    are the old header plus any new column (empty in old rows). ``added_key``: key columns a table from an older version
    may lack (its rows then have them empty and are kept). Nothing is written when there is neither a file nor a row. A
    UTF-8 BOM (Excel "CSV UTF-8") is accepted. An old file that does not parse (not UTF-8, a field over the csv limit, a
    row with extra fields, a header without the key columns, e.g. saved from a spreadsheet with semicolons) is renamed to
    ``<name>.corrupt-<tag>``, never deleted, and the table starts empty, with a warning on stderr."""
    old: list[dict[str, str]] = []
    header: list[str] = []
    if path.exists():
        try:
            with path.open(encoding="utf-8-sig", newline="") as fh:
                rd = csv.DictReader(fh)
                header = list(rd.fieldnames or [])
                old = list(rd)
            if (header and not set(key) - set(added_key) <= set(header)) or any(None in r for r in old):
                raise ValueError("header without the key columns or a row with extra fields")
        except (csv.Error, ValueError) as e:  # UnicodeDecodeError is a ValueError
            moved = path.with_name(f"{path.name}.corrupt-{tag}")
            path.replace(moved)
            print(f"warning: {path} unreadable ({reason_of(e)}); moved to {moved.name}, starting a new table", file=sys.stderr)
            header, old = [], []
    if not header and not rows:
        return
    new = [{c: cell(v) for c, v in r.items()} for r in rows]
    keys = {tuple(r.get(c, "") for c in key) for r in new}
    kept = [
        r
        for r in old
        if tuple(r.get(c, "") for c in key) not in keys
        and (drop_date is None or r.get("date") != drop_date)
        and not (drop_match and all(r.get(c) == v for c, v in drop_match.items()))
    ]
    for r in new:
        header += [c for c in r if c not in header]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, restval="", extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(kept + new)
    path.parent.mkdir(parents=True, exist_ok=True)
    cmn.replace_text(path, buf.getvalue(), encoding="utf-8")


def rows_of(path: Path, day: str, run_kind: str | None = None) -> list[dict[str, str]]:
    """The rows of the CSV at ``path`` whose ``date`` is ``day`` (and, if given, whose ``run_kind`` is ``run_kind``).
    A missing or unreadable file has none: in the second case ``merge_csv`` moves it aside whole, so writing new rows
    loses nothing."""
    try:
        with path.open(encoding="utf-8-sig", newline="") as fh:
            return [r for r in csv.DictReader(fh) if r.get("date") == day and run_kind in (None, r.get("run_kind"))]
    except (OSError, csv.Error, ValueError):
        return []


def has_rows_of(path: Path, day: str, run_kind: str | None = None) -> bool:
    """Whether ``rows_of`` finds any row."""
    return bool(rows_of(path, day, run_kind))


def c1_complete(rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether C1 rows (``c1_events.csv`` cells, or ``c1_collect`` with its ``k1m_missing`` / ``news_cal_feed``) had
    every 1m bar and the ForexFactory feed: ``k1m_missing`` 0 and ``news_cal_feed`` 1 on every row, and at least one."""
    return bool(rows) and all(cell(r.get("k1m_missing")) == "0" and cell(r.get("news_cal_feed")) == "1" for r in rows)


def c1_table_rows(day: date, run_kind: str, run: str, run_id: str, c1: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rows of ``c1_events.csv``: one per C1 event, or one with an empty ``t_utc`` when the day has none (``day_events``
    0) or none could be looked for (``day_events`` empty, the reason in ``missing``), so every NYSE day is in the table;
    that row still has the day's ``news_cal_feed`` when the feed was looked at."""
    head = {"date": day.isoformat(), "run_kind": run_kind, "run_utc": run, "run_id": run_id}
    tail = {
        "day_events": c1["n"],
        "k1m_missing": c1["k1m_missing"],
        "missing": "; ".join(f"{k}: {v}" for k, v in sorted(c1["missing"].items())),
    }
    rows = [
        {
            **head,
            "t_utc": iso(e["minute"] * sd.MIN_MS),
            "side": e["side"],
            "pos24": e["pos24"],
            "in_zone": e["zone"],
            **{col: e[col] for col in C1_COLS[4:]},
            **tail,
        }
        for e in c1["events"]
    ]
    return rows or [{**head, **dict.fromkeys(C1_COLS), "news_cal_feed": c1.get("news_cal_feed"), **tail}]


def write_tables(
    table_dir: Path,
    day: date,
    phases: Mapping[str, Mapping[str, Any]],
    minutes: Sequence[Mapping[str, Any]],
    c1: Mapping[str, Any] | None = None,
) -> None:
    """``minutes.csv`` and ``c1_events.csv`` (with ``c1``, the evening phase's C1 events) first, then ``factors.csv``:
    the phase row is the commit marker. A rerun replaces the C1 rows of the same date and ``run_kind``, except that one
    whose 1m bars failed keeps rows already there, and so does one with a defect (``k1m_missing`` > 0 or
    ``news_cal_feed`` 0) when the rows there have none. Every row carries ``run_utc``
    (the wall clock of this write, with seconds; not ``--now``, which a backfill repeats) and ``run_id`` (random per
    call, so two runs in the same second still differ). A crash between the two writes leaves minute rows whose
    ``run_id`` differs from the session row's, so the mismatch is visible."""
    run = datetime.fromtimestamp(time.time(), UTC).strftime("%Y-%m-%dT%H:%M:%S")
    run_id = secrets.token_hex(4)
    tag = f"{run.replace(':', '')}-{run_id}"
    if "session" in phases:
        mrows = [
            {
                "date": day.isoformat(),
                "t_utc": iso(r["t"]),
                "run_utc": run,
                "run_id": run_id,
                # A minute only the perp has (its dump came first) leaves the spot columns empty, and the other way round.
                **{c: r.get(c) for c in MINUTE_COLS if c != "t"},
                **{f"perp_{c}": r.get(f"perp_{c}") for c in MINUTE_COLS if c != "t"},
                **{c: v for c, v in r.items() if c.startswith("cg_")},
            }
            for r in minutes
        ]
        # A rerun replaces the whole day: its dump may now start at another minute, or not at all. A backfill keeps the
        # day's rows when it has no minute rows (no dump found) or when either market's 1m bars failed (``dump`` /
        # ``perp_dump`` in missing): the merged rows would then carry that market's columns empty, and the live ones
        # cannot be rebuilt (reviews 2026-12-20: slice 2 item 1, slice 4 item 1). It then writes no row, so the rows
        # stay as they are (an unreadable file is still moved aside). With no row of the day in the file there is nothing
        # to keep, so the answering market's minutes are written (review 2026-12-20 slice 4, item 10).
        miss = phases["session"].get("missing", {})
        keep = (
            phases["session"].get("run_kind") == "backfill"
            and (not mrows or "dump" in miss or "perp_dump" in miss)
            and has_rows_of(table_dir / "minutes.csv", day.isoformat())
        )
        merge_csv(table_dir / "minutes.csv", [] if keep else mrows, ("date", "t_utc"), tag=tag, drop_date=None if keep else day.isoformat())
    if c1 is not None and "evening" in phases:
        kind = phases["evening"]["run_kind"]
        path = table_dir / C1_TABLE
        # Keep the rows already there when this run found no event to look for, or when they are complete and this
        # run's are not: a manual rerun after a ForexFactory 429 or a REST gap must not degrade the live rows of H3
        # (review 12б, finding 4).
        old = rows_of(path, day.isoformat(), kind)
        keep = bool(old) and (c1["n"] is None or (c1_complete(old) and not c1_complete([c1])))
        merge_csv(
            path,
            [] if keep else c1_table_rows(day, kind, run, run_id, c1),
            ("date", "run_kind", "t_utc", "side"),
            tag=tag,
            drop_match=None if keep else {"date": day.isoformat(), "run_kind": kind},
        )
    rows = []
    for p, rec in phases.items():
        miss = "; ".join(f"{k}: {v}" for k, v in sorted(rec["missing"].items()))
        head = {"date": day.isoformat(), "phase": p, "run_kind": rec["run_kind"], "asof_utc": iso(rec["asof"])}
        rows.append({**head, "run_utc": run, "run_id": run_id, **rec["factors"], "missing": miss})
    # The live snapshot and the backfill are separate rows (review item 10); slice-1 tables have no run_kind column.
    merge_csv(table_dir / "factors.csv", rows, ("date", "phase", "run_kind"), tag=tag, added_key=("run_kind",))


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    when = p.add_mutually_exclusive_group()
    when.add_argument("--date", type=date.fromisoformat, help="NYSE session date (New York); default: today in New York")
    when.add_argument("--previous", action="store_true", help="the last NYSE session before today in New York (backfill)")
    p.add_argument("--phase", choices=(*PHASES, "all"), default="all")
    p.add_argument("--live", action="store_true", help=f"skip phases whose asof is over {LIVE_LAG_MS // 60_000} min ago (timers)")
    p.add_argument("--out", type=Path, help="also write the post text here")
    p.add_argument("--telegram", action="store_true", help="also send the post to the Telegram group (topic agents)")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument(
        "--coinglass-dir", type=Path, default=Path(os.environ.get(CG_ENV) or DEFAULT_CG), help=f"default ${CG_ENV} or {DEFAULT_CG}"
    )
    p.add_argument("--table-dir", type=Path, default=DEFAULT_TABLE)
    p.add_argument("--no-net", action="store_true", help="no provider calls (1m bars and aggTrades become missing)")
    p.add_argument("--now", help="ISO time with offset used as 'now' (tests and backfills)")
    a = p.parse_args(argv)
    now = int(datetime.fromisoformat(a.now).timestamp() * 1000) if a.now else int(time.time() * 1000)
    today = datetime.fromtimestamp(now / 1000, ET).date()
    day = a.date or (previous_session(today) if a.previous else today)
    if day is None or not sd.calendar_covers(day):
        year = day.year if day is not None else today.year
        print(f"{day or today}: календар NYSE не покриває {year} (додати свята в analytics/savage_detector.py), нічого не роблю")
        return 0
    if not sd.is_nyse_day(day):
        print(f"{day}: not an NYSE trading day, nothing to do")
        return 0
    ck = sd.session_clock(day)
    wanted = PHASES if a.phase == "all" else (a.phase,)
    phases = [x for x in wanted if phase_asof(ck, x) <= now]
    if a.live:
        late = [x for x in phases if run_kind(phase_asof(ck, x), now) != "live"]
        if late:
            print(f"{day}: {', '.join(late)} past by more than {LIVE_LAG_MS // 60_000} min, skipped (--live; the backfill covers it)")
        phases = [x for x in phases if x not in late]
    if not phases:
        print(f"{day}: {', '.join(wanted)} not reached yet or skipped")
        return 0
    recs, minutes, c1 = asyncio.run(_run(day, phases, now, a))
    # The post first: a table that cannot be written must not cost the post.
    text = sd.post_text(day.isoformat(), recs)
    print(text)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        cmn.replace_text(a.out, text + "\n")
    sent = True
    if a.telegram:
        from tg_send import md_to_html, send  # noqa: PLC0415 - only the timer runs need it

        try:
            sent = send(md_to_html(text), topic="agents", silent=True)
        except Exception as e:  # e.g. an OSError rewriting the settings file: the tables still get written
            print(f"telegram send failed: {reason_of(e)}", file=sys.stderr)
            sent = False
    try:
        write_tables(a.table_dir, day, recs, minutes, c1)
    except Exception as e:  # OSError or anything else: report it and fail the run, the post is already out
        print(f"tables not written to {a.table_dir}: {reason_of(e)}", file=sys.stderr)
        return 1
    return 0 if sent else 3


async def _run(
    day: date, phases: Sequence[str], now: int, a: argparse.Namespace
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Phase records, session minutes and, with the evening phase on a day from ``C1_FROM``, the C1 events."""
    rt = None
    if not a.no_net:
        from tradedesk.server import build_server

        _, rt = build_server()
    try:
        recs, minutes = await collect(day, phases, now, rt, a.db, a.coinglass_dir)
        c1 = None
        if "evening" in phases and day >= C1_FROM:
            why = None
            budget = asyncio.timeout(C1_BUDGET_S)
            try:
                async with budget:
                    c1 = await c1_collect(day, now, rt)
            except TimeoutError as e:  # a slow REST 1m walk or feed must not cost the post (review 12б, finding 5)
                # Only an expired budget gets the budget text; a socket/httpx timeout inside keeps its own reason.
                why = f"TimeoutError: no C1 events in {C1_BUDGET_S:g} s" if budget.expired() else reason_of(e)
            except Exception as e:  # e.g. the item-12 runner cannot be imported: the post and the other tables still go out
                why = reason_of(e)
            if why is not None:
                c1 = {"events": [], "n": None, "k1m_missing": None, "news_cal_feed": None, "missing": {"c1": why}}
        return recs, minutes, c1
    finally:
        if rt is not None:
            await rt.aclose()


if __name__ == "__main__":
    sys.exit(main())
