"""Order-book history of one Binance spot symbol from a recorded level-update stream (CryptoHFTData hourly files,
``providers/cryptohftdata.py``): rebuild the book, then the per-minute depth and the wall events with the collector's
own code and thresholds (``analytics/book_walls.py``: ``Book``, ``DiffSequencer``, ``WallTracker``, ``near_mid``,
``depth_bands``, ``min_qty_for``). Pure: no I/O; every time is the file's ``received_time`` (ns, the recorder's clock,
when the data became known), never the venue's ``event_time``.

Card: docs/ideas/IDEA-20261208-spot-book-history.md, item 1. Input rows (``Row``) are grouped into events: consecutive
rows with the same type, final update id and receive time. A snapshot (Binance ``lastUpdateId`` L) replaces the book;
an update (Binance ``U`` / ``u``) is sequenced exactly as the collector does it for spot (``DiffSequencer(spot=True)``:
stale events skipped, the first after a snapshot must cover L + 1, every later one must have ``U`` = previous ``u`` + 1).

* **Warm-up.** Many hours carry no snapshot (2025-07 .. 2026-08 in the card's sample). Then the book starts empty from
  the first update and fills as levels change (``source`` 'warm'): every level it holds is exact, the levels that have
  not changed since the start are missing, so depth is a lower bound. Minute rows and walls start only after
  ``min_warm_ms`` of warm-up (``WARM_MS``, provisional: card item 2b measures how long it must be).
* **Gaps.** An update whose ``U`` is not the previous ``u`` + 1 breaks the book: it is dropped and a new warm-up starts
  from that update (the tracker sees a feed break, ``WallTracker.depth_gap``), until ``min_warm_ms`` passes or a
  snapshot arrives. A malformed event (missing ids) is skipped, so the next update reads as a gap.
* **Wall scan window.** The full book (~99k levels for BTCUSDT) is kept, but the wall tracker scans every level of its
  book on each update, so it gets the part within ``FULL_BOOK_KEEP`` (+-2.5 %) of the mid, re-cut from the full book
  at the first update of each minute (the collector does the same with Coinbase's full snapshots). Walls are looked for
  within +-2 % (``BAND``); the collector's Binance spot book only reaches +-0.3-0.6 %, so compare the two inside that.
  That part is an ``IndexedBook``: the tracker's per-update best price and wall candidates come from an index, not a
  scan of all its levels (same results; a warm July-2025 hour folds in 11-14 s instead of 250-300 s, card item 3).
* **No trades** in these files: the tracker's trade feed is down from the start, so every wall has ``gaps`` >= 1 and
  ``traded`` = 0. A wall eaten by trades then closes as ``pulled_near`` (the mid is at its price), not ``consumed``:
  the cause cannot be told without a trade stream.

Each minute row is the collector's ``book_depth`` row (coins at +-0.5 / 1 / 2 %, spread, view, wall counts) plus the
depth in USD (quote value, price x size) at +-0.25 / 0.5 / 1 / 2 % (``bid_usd_025`` ... ``ask_usd_2``), ``source``
('snapshot' | 'warm') and ``warm_s`` (seconds since the warm-up began; None for a book from a snapshot).
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from .book_walls import (
    FULL_BOOK_KEEP,
    MINUTE_MS,
    Book,
    DiffSequencer,
    WallTracker,
    depth_bands,
    min_qty_for,
    near_mid,
)

VENUE = "binance_spot"
USD_BANDS = (0.0025, 0.005, 0.01, 0.02)
USD_KEYS = ("usd_025", "usd_05", "usd_1", "usd_2")
WARM_MS = 3_600_000  # provisional (card item 2b): one hour of warm-up before rows and walls count
# Version of the fold's output (rows, wall events, stats): bump it on any change that alters them (bands, warm-up rule,
# a trade feed for ``consumed``), so scripts/spot_book_fold.py never mixes hours folded by different code on resume.
FOLD_VERSION = 2  # 2: rows of a file that go backwards in time are re-sorted (see in_time_order)
STAT_KEYS = (
    "rows", "bad_rows", "events", "bad_events", "snapshots", "updates", "skipped", "gaps", "gap_ids", "warm_starts",
    "untrusted_events", "no_mid_cuts", "ts_backwards", "minute_rows", "walls", "resorted",
)  # fmt: skip

# (received_time ns, event_type 'snapshot' | 'update', first_update_id U, final_update_id u, last_update_id L,
#  side 'bid' | 'ask', price, quantity); ids may be None where the file has no value (U and L of the other type).
Row = tuple[int, str, int | None, int | None, int | None, str, float, float]


@dataclass
class Event:
    kind: str  # 'snapshot' | 'update'
    ts_ns: int
    first_id: int | None
    final_id: int | None
    last_id: int | None
    bids: list[tuple[float, float]] = field(default_factory=list)
    asks: list[tuple[float, float]] = field(default_factory=list)


def _ok_level(price: Any, qty: Any) -> bool:
    return isinstance(price, float | int) and isinstance(qty, float | int) and 0 < price < math.inf and 0 <= qty < math.inf


def iter_events(rows: Iterable[Row], stats: dict[str, int]) -> Iterator[Event]:
    """Group consecutive rows into events (same type, final update id, receive time; a snapshot's rows share L).
    A row with an unknown type or side, or a price / size that is not a finite number (price > 0, size >= 0), is
    dropped and counted in ``stats['bad_rows']``; ``stats['rows']`` counts every row."""
    cur: Event | None = None
    key: tuple[Any, ...] | None = None
    for ts, kind, first, final, last, side, price, qty in rows:
        stats["rows"] += 1
        # Hot loop (2.4M rows an hour, card item 3): the provider's floats take the inline check, anything else _ok_level
        if type(price) is float and type(qty) is float:
            ok_level = 0 < price < math.inf and 0 <= qty < math.inf
        else:
            ok_level = _ok_level(price, qty)
            if ok_level:
                price, qty = float(price), float(qty)
        if kind not in ("snapshot", "update") or side not in ("bid", "ask") or type(ts) is not int or not ok_level:
            stats["bad_rows"] += 1
            continue
        k = (kind, ts, final, last) if kind == "snapshot" else (kind, ts, first, final)
        if k != key:
            if cur is not None:
                yield cur
            cur, key = Event(kind, ts, first, final, last), k
        assert cur is not None
        (cur.bids if side == "bid" else cur.asks).append((price, qty))
    if cur is not None:
        yield cur


def in_time_order(rows: Iterable[Row], stats: dict[str, int] | None = None) -> Iterable[Row]:
    """Some hours (BTCUSDT 2025-06-30T13 … 07-03T18) hold rows ordered by side and price, not by time, so every row
    would read as its own event with a gap. A file whose receive times go backwards is stably re-sorted by
    (update id, snapshot before update, receive time): the ids follow the exchange's sequence, so a small time jitter
    does not break it. A sorted file is returned as is; ``stats['resorted']`` counts the re-sorted files (FOLD_VERSION 2)."""
    data = rows if isinstance(rows, list) else list(rows)
    prev = 0
    for r in data:
        t = r[0]
        if not isinstance(t, int) or t < prev:
            break
        prev = t
    else:
        return data
    if stats is not None:
        stats["resorted"] = stats.get("resorted", 0) + 1

    def key(r: Row) -> tuple[int, int, int]:
        ident = r[4] if r[1] == "snapshot" else r[3]
        return ident if isinstance(ident, int) else 0, r[1] != "snapshot", r[0] if isinstance(r[0], int) else -1

    return sorted(data, key=key)


def _apply(side: dict[float, float], levels: list[tuple[float, float]]) -> None:
    for p, q in levels:
        if q > 0:
            side[p] = q
        else:
            side.pop(p, None)


class IndexedBook(Book):
    """``Book(bounded=True)`` with the same answers, kept for a tracker that sees every update: ``best`` from a heap per
    side (lazy deletion) and ``at_least`` from an index of the levels of size >= ``big_qty``, instead of a scan of every
    level on each update. A warm BTCUSDT book holds up to ~20k levels within +-2.5 %, and those scans (``max``, ``min``
    and the wall candidates, 36k updates an hour) took 90 % of the fold's time (profile of 14 July-2025 hours, card
    item 3). ``at_least`` below ``big_qty`` falls back to the scan.

    The book's dicts must change only through ``reset`` / ``apply`` / ``clear``, so the index stays in step."""

    def __init__(self, big_qty: float) -> None:
        super().__init__(bounded=True)
        self.big_qty = big_qty
        self._heap: dict[str, list[float]] = {"bid": [], "ask": []}  # bids as -price, asks as price
        self._big: dict[str, dict[float, None]] = {"bid": {}, "ask": {}}  # ordered sets of prices with size >= big_qty

    def _index(self) -> None:
        self._heap = {"bid": [-p for p in self.bids], "ask": list(self.asks)}
        for h in self._heap.values():
            heapq.heapify(h)
        self._big = {
            "bid": {p: None for p, q in self.bids.items() if q >= self.big_qty},
            "ask": {p: None for p, q in self.asks.items() if q >= self.big_qty},
        }

    def reset(self, bids: Iterable[tuple[float, float]], asks: Iterable[tuple[float, float]]) -> None:
        super().reset(bids, asks)
        self._index()

    def clear(self) -> None:
        super().clear()
        self._index()

    def apply(self, bids: Iterable[tuple[float, float]], asks: Iterable[tuple[float, float]]) -> None:
        """``Book.apply`` of a bounded book (updates beyond the snapshot's floor / cap dropped), keeping the index."""
        lo = self.bid_floor if self.bid_floor is not None else -math.inf
        hi = self.ask_cap if self.ask_cap is not None else math.inf
        for side, levels, book, sign in (("bid", bids, self.bids, -1.0), ("ask", asks, self.asks, 1.0)):
            heap, big, big_qty = self._heap[side], self._big[side], self.big_qty
            for p, q in levels:
                if (p < lo) if sign < 0 else (p > hi):
                    continue
                if q > 0:
                    if p not in book:
                        heapq.heappush(heap, sign * p)
                    book[p] = q
                    if q >= big_qty:
                        big[p] = None
                    else:
                        big.pop(p, None)
                else:
                    book.pop(p, None)
                    big.pop(p, None)
            if len(heap) > 2 * len(book) + 1024:  # deleted prices pile up below the top: rebuild now and then
                heap[:] = [sign * p for p in book]
                heapq.heapify(heap)

    def _top(self, side: str) -> float:
        heap, book = self._heap[side], self.bids if side == "bid" else self.asks
        sign = -1.0 if side == "bid" else 1.0
        while sign * heap[0] not in book:  # a deleted price: drop it (every price in the book is in the heap)
            heapq.heappop(heap)
        return sign * heap[0]

    def best(self) -> tuple[float, float] | None:
        if not self.bids or not self.asks:
            return None
        b, a = self._top("bid"), self._top("ask")
        return (b, a) if b < a else None

    def at_least(self, side: str, qty: float) -> Iterable[tuple[float, float]]:
        if qty < self.big_qty:
            return super().at_least(side, qty)
        levels = self.bids if side == "bid" else self.asks
        return [(p, q) for p in self._big[side] if (q := levels[p]) >= qty]


class SpotBookFold:
    """State of one symbol across consecutive hourly files: feed each file's rows in time order with ``feed``; it
    returns that file's minute rows and the wall events closed in it (a wall may open in one hour and close in a
    later one). ``stats`` holds the counters of ``STAT_KEYS`` over the whole run."""

    def __init__(self, symbol: str, *, venue: str = VENUE, min_warm_ms: int = WARM_MS, keep: float = FULL_BOOK_KEEP) -> None:
        min_qty = min_qty_for(symbol, venue)
        if min_qty is None:
            raise ValueError(f"no wall coin minimum for {symbol} (analytics/book_walls.MIN_QTY)")
        if min_warm_ms < 0 or not 0 < keep < 1:
            raise ValueError("min_warm_ms must be >= 0 and 0 < keep < 1")
        self.symbol, self.min_warm_ms, self.keep = symbol, min_warm_ms, keep
        self.tracker = WallTracker(venue, symbol, min_qty)
        self.tracker.trades_feed(up=False)  # no trade stream in these files: ``traded`` is a lower bound (0)
        self.bids: dict[float, float] = {}  # the full book
        self.asks: dict[float, float] = {}
        self.near = IndexedBook(min_qty)  # the part the tracker scans (re-cut each minute)
        self.seq = DiffSequencer(spot=True)
        self.source: str | None = None  # 'snapshot' | 'warm'; None before the first event
        self.warm_from_ms: int | None = None
        self.cut_minute: int | None = None
        self.tracking = False  # the tracker has seen the current book
        self.last_ms: int | None = None
        self.stats = dict.fromkeys(STAT_KEYS, 0)

    def feed(self, rows: Iterable[Row]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(minute rows, wall events) from ``rows`` (one hour, in file order)."""
        out_rows: list[dict[str, Any]] = []
        out_events: list[dict[str, Any]] = []
        rows = in_time_order(rows, self.stats)
        for ev in iter_events(rows, self.stats):
            self._event(ev, out_rows, out_events)
        self.stats["minute_rows"] += len(out_rows)
        self.stats["walls"] += len(out_events)
        return out_rows, out_events

    def _warm(self, ts_ms: int, first_id: int) -> None:
        """Start an empty book at the update that begins with ``first_id`` (its ``U``)."""
        self.bids, self.asks = {}, {}
        self.near.clear()
        self.seq.snapshot(first_id - 1)  # the update then reads as the first one after a snapshot at U - 1
        self.source, self.warm_from_ms, self.cut_minute = "warm", ts_ms, None
        self.stats["warm_starts"] += 1

    def _event(self, ev: Event, rows: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
        st = self.stats
        st["events"] += 1
        ts = ev.ts_ns // 1_000_000
        if self.last_ms is not None and ts < self.last_ms:
            st["ts_backwards"] += 1
        self.last_ms = ts if self.last_ms is None else max(ts, self.last_ms)
        if ev.kind == "snapshot":
            if ev.last_id is None:
                st["bad_events"] += 1
                return
            st["snapshots"] += 1
            self.bids, self.asks = {}, {}
            _apply(self.bids, ev.bids)
            _apply(self.asks, ev.asks)
            self.seq.snapshot(ev.last_id)
            self.source, self.warm_from_ms, self.cut_minute = "snapshot", None, None
        else:
            if ev.first_id is None or ev.final_id is None:
                st["bad_events"] += 1  # skipped: the next update reads as a gap
                return
            if not self.seq.synced:
                self._warm(ts, ev.first_id)  # a start without a snapshot
            verdict = self.seq.check(ev.first_id, ev.final_id, None)
            if verdict == "skip":
                st["skipped"] += 1
                return
            if verdict == "gap":
                assert self.seq.last is not None
                st["gaps"] += 1
                st["gap_ids"] += max(0, ev.first_id - self.seq.last - 1)
                if self.tracking:
                    self.tracker.depth_gap()
                    self.tracking = False
                self._warm(ts, ev.first_id)
                verdict = self.seq.check(ev.first_id, ev.final_id, None)
            if verdict != "apply":  # U > u: malformed, nothing to apply
                st["bad_events"] += 1
                return
            st["updates"] += 1
            _apply(self.bids, ev.bids)
            _apply(self.asks, ev.asks)
            self.near.apply(ev.bids, ev.asks)
        self._observe(ts, rows, events)

    def _observe(self, ts: int, rows: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
        if self.source == "warm" and ts - (self.warm_from_ms or 0) < self.min_warm_ms:
            self.stats["untrusted_events"] += 1
            return
        minute = ts // MINUTE_MS
        if minute != self.cut_minute:
            self.cut_minute = minute
            cut = near_mid(list(self.bids.items()), list(self.asks.items()), self.keep)
            if cut is None:  # a side empty or crossed: no book for the tracker until the next cut
                self.stats["no_mid_cuts"] += 1
                self.near.clear()
                if self.tracking:
                    self.tracker.depth_gap()
                    self.tracking = False
                return
            self.near.reset(*cut)
        if not self.near.ready:
            return
        self.tracking = True
        evs, row = self.tracker.on_book(ts, self.near)
        events += evs
        if row is not None:
            row.update(depth_bands(self.near, row["mid"], USD_BANDS, USD_KEYS, usd=True))
            row["source"] = self.source
            row["warm_s"] = None if self.warm_from_ms is None else (ts - self.warm_from_ms) // 1000
            rows.append(row)
