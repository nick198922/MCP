"""Order-book walls collector (IDEA-20261114-book-walls item 1): one job per venue holds the book and trade streams of
BTC / ETH (perps and spot) for a run window, keeps a local L2 book per symbol and stores closed walls
(``book_wall_event``) and one depth row per symbol and minute (``book_depth_minute``); the analysis is pure
(analytics/book_walls.py).

* ``book_walls:binance``: USD-M depth diffs + aggTrades (two connections, providers/orderbook_stream.py). The book is
  seeded with a REST snapshot of 1000 levels (``BinanceFutures.depth``) and re-seeded every ``RESNAPSHOT_MS``, because
  levels outside the snapshot stay unknown and the visible range (+-0.2 % for BTC on 2026-11-18) drifts off with the
  price. A sequence gap (``pu`` != previous ``u``) clears the book until the next snapshot; snapshots are fetched at
  most once per ``SNAPSHOT_RETRY_MS`` per symbol, and a re-seed older than the book is discarded.
* ``book_walls:bybit``: linear ``orderbook.1000`` + ``publicTrade`` on one connection; the venue sends the snapshot. A
  break in the delta ``u`` sequence ends the run early, so the next run reconnects and gets a new snapshot.
* ``book_walls:binance_spot``: spot depth diffs + aggTrades on one connection, seeded and re-seeded from
  ``GET /api/v3/depth`` (``BinanceSpot.depth``) like USD-M; spot diffs chain by ``U`` = previous ``u`` + 1.
* ``book_walls:coinbase``: Advanced Trade ``level2`` + ``market_trades`` on one connection, products 'BTC-USD' /
  'ETH-USD' (the job's USDT symbols mapped, ``coinbase_product``). The venue sends the whole book as the snapshot;
  it is cut to ``FULL_BOOK_KEEP`` of the mid (``near_mid``) and kept as a bounded book, so later updates further out
  are dropped; a snapshot without a mid (a side empty or crossed) is refused and counted as a bad row. A skipped ``sequence_num`` fails the connection in the stream, which reconnects with a new snapshot.
* ``book_walls:bybit_spot``: spot ``orderbook.1000`` + ``publicTrade``, handled as Bybit linear (venue id
  ``bybit_spot`` in the tables: ccxt has one id for both Bybit markets, and the key is (venue, symbol, ts)).
* ``book_walls:okx_spot``: OKX spot ``books`` (400 levels) + ``trades``, instruments 'BTC-USDT' / 'ETH-USDT'
  (``okx_inst``); a ``seqId`` break fails the connection in the stream, as on Coinbase. Venue id ``okx``.

The two later spot venues (2026-12-30, IDEA-20261219-savage-system item 17) are there for the aggregated spot depth
(analytics/agg_spot_depth.py); their walls use the common coin minimum, not calibrated per venue.

The job object (books, open walls, connection counters) lives as long as the process: a run ends every
``collect_book_walls_window_seconds`` and the next one reconnects, which the walls see as a feed break (``gaps``).
Breaks are logged (``tradedesk.collector``), counted per connection in ``system_health`` (``collector[].stream``),
per hour in ``book_stream_hour`` (written with every batch of minute rows and at the end of the run) and per minute in
``book_depth_minute.gaps``. Walls still open when the process stops never get a ``book_wall_event`` row.

With every minute row go the walls open at that book state (``book_wall_open``, item 634 of the standing card: one row
per ``WallTracker.open`` entry, ``open_wall_rows``, at the first book state of the minute like the minute row), so the
open walls of minute m are known without data from later (from m + 60 s on: that state can be anywhere inside the
minute; each row's ``state_ms``, item 637, is the venue ms of that state, the ``ts_ms`` given to ``on_book``), and the
last snapshot before a restart stays in the table. They are written in the minute row's transaction,
so a killed process leaves both or neither, under a savepoint: a failed snapshot statement is logged and dropped, the
walls and minute rows are still written, and the run then ends with an error naming it (``system_health``
``collector[].last_error`` / ``last_failure``; ``last_rows_written`` then still shows the previous run). The run's row
count (``last_rows_written``) is walls + minute rows, snapshot rows not included. No key, read-only.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..analytics.book_walls import (
    FULL_BOOK_KEEP,
    Book,
    DiffSequencer,
    WallTracker,
    levels_of,
    min_qty_for,
    near_mid,
    walls_summary,
)
from ..core.errors import ProviderError
from .bad_rows import note_bad_rows

if TYPE_CHECKING:  # avoid import cycle
    from ..runtime import Runtime

log = logging.getLogger("tradedesk.collector")

# Job venue -> ccxt id stored in the tables (as in the liquidations table): USD-M perps, Bybit linear, Binance spot,
# Coinbase (Advanced Trade), OKX spot; Bybit spot is 'bybit_spot' (ccxt's 'bybit' is taken by the linear rows).
VENUE_ID = {
    "binance": "binanceusdm", "bybit": "bybit", "binance_spot": "binance", "coinbase": "coinbase",
    "okx_spot": "okx", "bybit_spot": "bybit_spot",
}  # fmt: skip
VENUES = tuple(VENUE_ID)
SNAPSHOT_LIMIT = 1000  # Binance REST depth levels per side (weight 20 on USD-M, 50 on spot)
# Re-seed the Binance books every minute: 2 symbols x weight 20 = 40 of the 2400 a minute (USD-M); 2 x 50 = 100 of
# the 6000 a minute (spot).
RESNAPSHOT_MS = 60_000
# At most one snapshot fetch per symbol this often, whatever the outcome: after a sequence break a snapshot that is
# always older than the stream would otherwise be fetched on every 500 ms diff (weight 20 each, 2400 a minute per IP,
# shared with every Binance collector; 2026-11-18 review).
SNAPSHOT_RETRY_MS = 5_000
FLUSH_EVENTS = 100


def open_wall_rows(tracker: WallTracker, book: Book, ts: int, state_ms: int | None = None) -> list[dict[str, Any]]:
    """One ``book_wall_open`` row per wall open in ``tracker`` (``ts`` = unix s of the minute row, ``state_ms`` = the
    venue ms given to that ``on_book``, NULL in the table when None). Call it right after the ``on_book`` that returned
    the minute row, on the same ``book``: every wall still open then passed that book state, so its size on ``book`` is
    its current size and ``dist_last`` its distance from that book's mid."""
    rows = []
    for (side, price), w in tracker.open.items():
        levels = book.bids if side == "bid" else book.asks
        rows.append(
            {
                "venue": tracker.venue, "symbol": tracker.symbol, "ts": ts, "side": side, "price": price,
                "open_ms": w.open_ms, "size_open": w.size_open, "size_max": w.size_max,
                "size_now": levels.get(price, 0.0), "threshold": w.threshold, "dist_now": w.dist_last, "gaps": w.gaps,
                "state_ms": state_ms,
            }
        )  # fmt: skip
    return rows


class BookWallsJob:
    """Callable collector job for one venue (``await job(rt)`` = one run window)."""

    def __init__(self, venue: str, symbols: list[str], *, clock: Callable[[], float] | None = None) -> None:
        from ..providers.liquidations import StreamStats  # noqa: PLC0415
        from ..providers.orderbook_stream import (  # noqa: PLC0415
            BYBIT_BOOK_DEPTH,
            OKX_BOOK_DEPTH,
            StreamGroup,
            coinbase_product,
            okx_inst,
        )

        if venue not in VENUE_ID:
            raise ValueError(f"book walls: unknown venue {venue!r}")
        self.venue = venue
        if venue == "coinbase":
            symbols = list(dict.fromkeys(coinbase_product(s) for s in symbols))
        elif venue == "okx_spot":
            symbols = list(dict.fromkeys(okx_inst(s) for s in symbols))
        self.symbols = [s for s in symbols if min_qty_for(s) is not None]
        skipped = [s for s in symbols if s not in self.symbols]
        if skipped:
            log.warning("book walls %s: no coin minimum for %s (analytics/book_walls.MIN_QTY), skipped", venue, ",".join(skipped))
        self.stats = StreamGroup()
        for feed in ("depth", "trades") if venue == "binance" else ("book",):
            self.stats.feeds[feed] = StreamStats(clock=clock)
        # Bybit (linear, spot) and OKX keep their own top N (a level leaving it is deleted); the others are a snapshot
        # plus diffs, bounded by the snapshot's range.
        own = {"bybit": BYBIT_BOOK_DEPTH, "bybit_spot": BYBIT_BOOK_DEPTH, "okx_spot": OKX_BOOK_DEPTH}.get(venue)
        self.books = {s: Book(bounded=own is None, depth=own) for s in self.symbols}
        self.seq = {s: DiffSequencer(spot=venue == "binance_spot") for s in self.symbols}
        self.trackers = {s: WallTracker(VENUE_ID[venue], s, min_qty_for(s, venue) or 0.0) for s in self.symbols}
        self.snapshot_ms: dict[str, int | None] = dict.fromkeys(self.symbols)
        self.retry_ms: dict[str, int] = dict.fromkeys(self.symbols, 0)
        self.last_u: dict[str, int | None] = dict.fromkeys(self.symbols)
        self.state_ms: dict[str, int | None] = dict.fromkeys(self.symbols)  # ts_ms of the last on_book (book_wall_open)
        self.resyncs = 0
        self.stale_snapshots = 0  # Binance re-seeds discarded as older than the book
        self.restart = False
        self.open_failures = 0  # book_wall_open writes that failed in the current run ...
        self.open_error: str | None = None  # ... and the last reason

    # ---- one run ----

    def _stream(self, window: float):
        from ..providers import orderbook_stream as obs  # noqa: PLC0415

        fn = {
            "binance": obs.binance_book_stream,
            "bybit": obs.bybit_book_stream,
            "binance_spot": obs.binance_spot_book_stream,
            "coinbase": obs.coinbase_book_stream,
            "okx_spot": obs.okx_book_stream,
            "bybit_spot": obs.bybit_spot_book_stream,
        }[self.venue]
        return fn(self.symbols, max_seconds=window, stats=self.stats)

    async def __call__(self, rt: "Runtime") -> int:
        if not self.symbols:
            return 0
        assert rt.store is not None
        events: list[dict[str, Any]] = []
        depth: list[dict[str, Any]] = []
        walls_open: list[dict[str, Any]] = []
        written = 0
        stored: list[dict[str, Any]] = []
        self.restart = False
        self.open_failures, self.open_error = 0, None
        stream = self._stream(float(rt.settings.collect_book_walls_window_seconds))
        try:
            async for row in stream:
                ev, dr = await self._handle(rt, row)
                events += ev
                if dr is not None:
                    depth.append(dr)
                    sym = dr["symbol"]  # no await since the on_book that made the row: the book is still that state
                    walls_open += open_wall_rows(self.trackers[sym], self.books[sym], dr["ts"], self.state_ms[sym])
                if depth or len(events) >= FLUSH_EVENTS:  # a minute row is due: write what we have
                    had_depth = bool(depth)
                    written += await self._flush(rt, events, depth, stored, walls_open)  # empties the buffers
                    if had_depth:
                        # The hourly journal goes with the minute rows: a process killed mid-window (SIGKILL, OOM)
                        # loses at most a minute of it, not the window (item 534). take_hours moves the tallies out,
                        # so nothing is counted twice.
                        await self._journal(rt)
                if self.restart:
                    break
        finally:
            try:
                await stream.aclose()
            except Exception as e:  # noqa: BLE001 - the last write below must still happen
                log.warning("book walls %s: closing the stream failed: %s", self.venue, e)
            written += await self._flush(rt, events, depth, stored, walls_open)
            await self._journal(rt)
        if stored:
            log.info("book walls %s: %d walls stored %s", self.venue, len(stored), walls_summary(stored))
        if self.open_failures:
            # Everything else of the run is written: fail it only now, so the reason shows in system_health.
            raise RuntimeError(
                f"book walls {self.venue}: open-walls snapshot (book_wall_open) not written {self.open_failures} time(s)"
                f" this run, walls and minute rows were; last: {self.open_error}"
            )
        return written

    async def _flush(
        self,
        rt: "Runtime",
        events: list[dict[str, Any]],
        depth: list[dict[str, Any]],
        stored: list[dict[str, Any]],
        walls_open: list[dict[str, Any]],
    ) -> int:
        """Walls, then the minute rows with their open-walls snapshot. Each buffer is emptied in place as soon as its
        insert returns (the walls move to ``stored``), so a cancel or an error in the minute write, or in any later await,
        never makes the run's finally insert the same walls again (book_wall_event has no unique key, item 537); walls
        whose insert failed stay buffered for that retry. Minute rows are keyed (venue, symbol, ts); a second row for a
        stored minute adds its counters (a restart inside the minute), so a cancel landing in either commit itself could
        count a minute's tallies twice or store walls twice (rare, shutdown only).

        Minute rows and snapshot are one transaction (``Store.insert_book_minutes``): a cancel or an error rolls back
        both and both stay buffered for the run's finally (keyed snapshot rows: a repeat is ignored). A failed snapshot
        statement alone is rolled back to its savepoint: it is dropped (counted, the run fails at its end) and the
        minute rows are still written. Snapshot rows are not in the count.
        """
        assert rt.store is not None
        n = await rt.store.insert_book_wall_events(events)
        stored.extend(events)
        events.clear()
        written, error = await rt.store.insert_book_minutes(depth, walls_open)
        if error is not None:
            self.open_failures += 1
            self.open_error = f"{type(error).__name__}: {error}"
            log.warning("book walls %s: open-walls snapshot of %d rows not written: %s", self.venue, len(walls_open), self.open_error)
        depth.clear()
        walls_open.clear()
        return n + written

    async def _journal(self, rt: "Runtime") -> None:
        """Hourly connection tallies of each feed into ``book_stream_hour``; kept for the next write if this one fails."""
        for feed, st in self.stats.feeds.items():
            hours = st.take_hours()
            if not hours or rt.store is None:
                continue
            try:
                await rt.store.add_book_stream_hours(f"{self.venue}:{feed}", hours)
            except asyncio.CancelledError:
                # Stopped mid-write: _write rolls back, so the run's finally writes these tallies (a cancel landing in
                # the commit itself could count them twice; rare, and only on shutdown).
                st.put_back_hours(hours)
                raise
            except Exception as e:  # noqa: BLE001
                st.put_back_hours(hours)
                log.warning("book stream journal %s:%s not written: %s", self.venue, feed, e)

    # ---- rows ----

    async def _handle(self, rt: "Runtime", row: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        kind = row.get("kind")
        if kind in ("_open", "_drop"):
            self._feed_event(str(row.get("feed")), up=kind == "_open")
            return [], None
        sym = row.get("symbol")
        tracker = self.trackers.get(sym)  # type: ignore[arg-type]
        if tracker is None:
            return [], None
        if kind == "trade":
            return tracker.on_trade(row["ts"], row["price"], row["qty"], row["side"]), None
        book = self.books[sym]
        if kind == "depth":
            return await self._binance_depth(rt, sym, row, book, tracker)
        if kind == "snapshot":
            bids, asks = row["bids"], row["asks"]
            if self.venue == "coinbase":  # the whole book: only the part around the mid can hold a wall
                cut = near_mid(bids, asks, FULL_BOOK_KEEP)
                if cut is None:
                    # No mid (a side empty or crossed): kept whole, 13k / 25k levels would be scanned on every update
                    # until the next connection (2026-11-18 review, finding 2). Refused instead: the book stays not
                    # ready until a fresh snapshot (a sequence_num break or the next run reconnects).
                    note_bad_rows(1)
                    if book.ready:
                        book.clear()
                        tracker.depth_gap()
                    self.last_u[sym] = None
                    log.warning("book walls %s %s: snapshot without a mid refused, book waits for the next one", self.venue, sym)
                    return [], None
                bids, asks = cut
            book.reset(bids, asks)
            self.last_u[sym] = row["u"]
            return self._on_book(sym, row["ts"], book, tracker)
        if kind == "delta":
            if not book.ready:
                return [], None
            prev = self.last_u[sym]
            self.last_u[sym] = row["u"]
            # Bybit's ``u``; Coinbase and OKX rows carry none (their sequence is checked in the stream, which reconnects
            # on a gap)
            if prev is not None and row["u"] is not None and row["u"] != prev + 1:
                self._resync(sym, f"bybit update id {prev} -> {row['u']}")
                self.restart = True  # Bybit sends a snapshot only on (re)subscribe: end the run, the next one reconnects
                return [], None
            book.apply(row["bids"], row["asks"])
            return self._on_book(sym, row["ts"], book, tracker)
        return [], None

    def _on_book(self, sym: str, ts_ms: int, book: Book, tracker: WallTracker) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """``tracker.on_book`` with its ``ts_ms`` kept as the state time of the snapshot rows (``book_wall_open.state_ms``)."""
        self.state_ms[sym] = int(ts_ms)
        return tracker.on_book(ts_ms, book)

    def _feed_event(self, feed: str, *, up: bool) -> None:
        """A connection opened or dropped: the book (depth feeds) is unknown until the next snapshot; trades may be missed."""
        for sym in self.symbols:
            if feed in ("depth", "book"):
                self.books[sym].clear()
                self.seq[sym].reset()
                self.last_u[sym] = None
                self.snapshot_ms[sym] = None
                self.trackers[sym].depth_gap()
            if feed in ("trades", "book"):
                self.trackers[sym].trades_feed(up)

    def _resync(self, sym: str, why: str) -> None:
        self.resyncs += 1
        self.books[sym].clear()
        self.seq[sym].reset()
        self.snapshot_ms[sym] = None
        self.trackers[sym].depth_gap()
        log.warning("book walls %s %s: book resync (%s), %d so far", self.venue, sym, why, self.resyncs)

    async def _binance_depth(
        self, rt: "Runtime", sym: str, row: dict[str, Any], book: Book, tracker: WallTracker
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        ts, seq = int(row["ts"]), self.seq[sym]
        last = self.snapshot_ms[sym]
        due = not seq.synced or (last is not None and ts - last >= RESNAPSHOT_MS)
        if due and ts >= self.retry_ms[sym]:
            await self._snapshot(rt, sym, ts)
        verdict = seq.check(row["U"], row["u"], row["pu"])
        if verdict == "apply":
            book.apply(row["bids"], row["asks"])
            return self._on_book(sym, ts, book, tracker)
        if verdict == "gap":
            self._resync(sym, f"diff U={row['U']} pu={row['pu']} after {seq.last}")
        return [], None

    async def _snapshot(self, rt: "Runtime", sym: str, ts: int) -> None:
        """Seed (or re-seed) the book from REST, at most once per SNAPSHOT_RETRY_MS per symbol. A failure keeps the old
        book; so does a re-seed older than the update the book already holds (it would read as a sequence gap)."""
        self.retry_ms[sym] = ts + SNAPSHOT_RETRY_MS
        fetch = rt.binance_spot.depth if self.venue == "binance_spot" else rt.binance_futures.depth
        try:
            d = (await fetch(sym, SNAPSHOT_LIMIT)).data
            bids, asks, last_id = levels_of(d.get("bids")), levels_of(d.get("asks")), int(d["lastUpdateId"])
        except (ProviderError, KeyError, TypeError, ValueError) as e:
            log.warning("book walls %s %s: depth snapshot failed: %s", self.venue, sym, e)
            return
        if bids is None or asks is None:
            note_bad_rows(1)
            log.warning("book walls %s %s: malformed depth snapshot dropped", self.venue, sym)
            return
        seq = self.seq[sym]
        if seq.last is not None and last_id <= seq.last:
            # A re-seed not newer than the book: an older one is discarded (the next re-seed is due in RESNAPSHOT_MS),
            # one at exactly the last applied update replaces the levels and keeps the sequence going.
            if last_id < seq.last:
                self.snapshot_ms[sym] = ts
                self.stale_snapshots += 1
                log.info("book walls %s %s: snapshot %d older than the book (%d), kept the book", self.venue, sym, last_id, seq.last)
                return
            self.books[sym].reset(bids, asks)
            self.snapshot_ms[sym] = ts
            return
        self.books[sym].reset(bids, asks)
        seq.snapshot(last_id)
        self.snapshot_ms[sym] = ts
