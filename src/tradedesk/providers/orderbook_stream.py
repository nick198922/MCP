"""Public order-book and trade streams for the book-walls collector (collector/book_walls.py): Binance USD-M and Bybit
linear perps, Binance, Coinbase, Bybit and OKX spot. No key; read-only.

Endpoints (checked live 2026-11-18 from the server, samples in tests/fixtures/book_walls_live_2026-11-18.json):

* Binance USD-M diff depth ``<symbol>@depth@<speed>`` is served on the ``/public/`` path only; ``aggTrade`` on
  ``/market/`` only (the same combined-stream URL on the other path connects and stays silent for that stream). So
  Binance takes two connections, merged here into one row stream. The diffs must be sequenced against a REST snapshot
  (``GET /fapi/v1/depth``, ``providers.binance_futures.BinanceFutures.depth``; analytics.book_walls.DiffSequencer).
* Bybit v5 linear ``orderbook.<depth>.<symbol>`` (a ``snapshot`` then ``delta`` messages; ``u`` = 1 or a new snapshot
  resets the book) and ``publicTrade.<symbol>`` on one connection. Depth 1000 (pushed every 200 ms), not 200: on
  2026-11-18 the 200-level book reached only +-0.045 % (BTC) / +-0.12 % (ETH) from the mid, the 1000-level book
  +-0.3-0.4 % / +-0.9-1.0 %.

Spot (checked live 2026-11-18 from the server, samples in tests/fixtures/book_walls_spot_live_2026-11-18.json):

* Binance spot ``<symbol>@depth@1000ms`` and ``<symbol>@aggTrade`` on one combined-stream connection
  (``stream.binance.com:9443``). Spot diffs have no ``pu``: they chain by ``U`` = previous ``u`` + 1
  (``DiffSequencer(spot=True)``), seeded by ``GET /api/v3/depth`` (``providers.binance_spot.BinanceSpot.depth``;
  1000 levels reached -0.33 % / +0.64 % of the BTCUSDT mid).
* Coinbase: the Exchange feed's ``level2`` channel needs a key ("level2, level3, and full channels now require
  authentication"), so the public Advanced Trade feed is used: ``level2`` (a full-book ``snapshot`` per product, then
  ``update``s; asks are ``side: "offer"``), ``market_trades`` and ``heartbeats``, one subscribe message per channel.
  Every message of a connection carries ``sequence_num`` counting from 0; a skipped number, or an ``l2_data`` message
  the parser would drop, ends the connection (``CoinbaseSequence``), so the next one sends a fresh snapshot. The snapshot is the whole book (4.2 MB for BTC-USD),
  hence a larger frame cap (``COINBASE_MAX_FRAME``).

More spot (checked live 2026-12-30 from the server, samples in tests/fixtures/book_walls_spot2_live_2026-12-30.json;
IDEA-20261219-savage-system item 17, our own aggregated spot depth):

* Bybit spot: the same v5 ``orderbook.1000`` + ``publicTrade`` messages as linear on ``/v5/public/spot``
  (``parse_bybit``). The 1000-level book reached -1.3 % / +2.0 % (BTCUSDT) and -1.6 % / +2.4 % (ETHUSDT) of the mid.
* OKX spot: ``books`` (400 levels, a ``snapshot`` then ``update``s every 100 ms; each level is [px, sz, "0", orders])
  and ``trades`` (``side`` is the taker side) on the public v5 endpoint. Each book message carries ``seqId`` and
  ``prevSeqId``: an update whose ``prevSeqId`` is not the previous ``seqId`` of its instrument, or a book message
  the parser would drop, fails the connection (``OkxBookSequence``), so the next one sends a fresh snapshot (``checksum`` came as 0 on 2026-12-30, so it is not
  checked). The 400 levels reach only -0.27 % / +0.31 % (BTC-USDT), -0.42 % / +0.54 % (ETH-USDT): the +-0.5 / 1 / 2 %
  depth bands of this venue are cut at that view (``book_depth_minute.bid_view`` / ``ask_view`` say so).

Rows (all prices / sizes floats, sizes in coins, ``ts`` = venue time in ms):

* ``{"kind": "depth", "symbol", "ts", "U", "u", "pu", "bids", "asks"}`` (Binance diff; ``pu`` None on spot);
* ``{"kind": "snapshot" | "delta", "symbol", "ts", "u", "bids", "asks"}`` (Bybit linear and spot; Coinbase and OKX
  with ``u`` None, symbol = product id 'BTC-USD' / instrument id 'BTC-USDT');
* ``{"kind": "trade", "symbol", "ts", "price", "qty", "side"}``, ``side`` = taker side 'buy' | 'sell' (Binance
  ``m`` = buyer is the maker -> a taker sell; Bybit ``S`` and OKX ``side`` are the taker side; Coinbase ``side`` is the
  maker side: live 2026-11-18, 1766 'SELL' prints at or above the best ask against 552 at or below the best bid);
* ``{"kind": "_open" | "_drop", "feed"}`` connection life cycle (providers.liquidations._ws_consume ``lifecycle``).

Malformed messages are dropped and counted (collector.bad_rows).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..analytics.book_walls import levels_of
from ..collector.bad_rows import note_bad_rows
from . import liquidations as ws_mod
from .liquidations import StreamStats

log = logging.getLogger("tradedesk.collector")

BINANCE_DEPTH_WS = "wss://fstream.binance.com/public/stream?streams="
BINANCE_TRADE_WS = "wss://fstream.binance.com/market/stream?streams="
BYBIT_WS_URL = ws_mod.BYBIT_WS_URL
# 500 ms diffs, not 100 ms: the 100 ms feed carried ~13k levels a second for BTC + ETH (live trial 2026-11-18, most of
# them far outside the book we keep) and parsing them was the collector's largest CPU cost; a wall that matters to us
# lives for seconds.
BINANCE_DEPTH_SPEED = "500ms"
BYBIT_BOOK_DEPTH = 1000
QUEUE_MAX = 10_000  # rows waiting for the consumer (a REST snapshot fetch pauses it); then the feeds wait too
BINANCE_SPOT_WS = "wss://stream.binance.com:9443/stream?streams="
BINANCE_SPOT_DEPTH_SPEED = "1000ms"  # spot offers 1000 or 100 ms; 1 s is enough for walls that live seconds
COINBASE_WS = "wss://advanced-trade-ws.coinbase.com"
COINBASE_MAX_FRAME = 32 * 2**20  # the level2 snapshot is the whole book (4.2 MB for BTC-USD); websockets' cap is 1 MiB
BYBIT_SPOT_WS = "wss://stream.bybit.com/v5/public/spot"
OKX_WS = ws_mod.OKX_WS_URL
OKX_BOOK_DEPTH = 400  # levels per side of the public 'books' channel


@dataclass
class StreamGroup:
    """The connections of one collector job, by feed name; ``system_health`` shows ``as_dict()`` in
    ``collector[].stream``."""

    feeds: dict[str, StreamStats] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {name: st.as_dict() for name, st in self.feeds.items()}


def binance_depth_url(symbols: list[str]) -> str:
    return BINANCE_DEPTH_WS + "/".join(f"{s.lower()}@depth@{BINANCE_DEPTH_SPEED}" for s in symbols)


def binance_trade_url(symbols: list[str]) -> str:
    return BINANCE_TRADE_WS + "/".join(f"{s.lower()}@aggTrade" for s in symbols)


def _bad() -> None:
    note_bad_rows(1)


def parse_binance_depth(msg: Any) -> dict[str, Any] | None:
    """A combined-stream ``depthUpdate`` -> depth row; None for anything else."""
    d = msg.get("data") if isinstance(msg, dict) else None
    if not isinstance(d, dict) or d.get("e") != "depthUpdate":
        return None
    bids, asks = levels_of(d.get("b")), levels_of(d.get("a"))
    try:
        row = {
            "kind": "depth",
            "symbol": str(d["s"]),
            "ts": int(d.get("T") or d["E"]),
            "U": int(d["U"]),
            "u": int(d["u"]),
            "pu": int(d["pu"]) if d.get("pu") is not None else None,
        }
    except (KeyError, TypeError, ValueError):
        row = None
    if row is None or bids is None or asks is None:
        _bad()
        return None
    return row | {"bids": bids, "asks": asks}


def parse_binance_agg_trade(msg: Any) -> dict[str, Any] | None:
    """A combined-stream ``aggTrade`` -> trade row; None for anything else."""
    d = msg.get("data") if isinstance(msg, dict) else None
    if not isinstance(d, dict) or d.get("e") != "aggTrade":
        return None
    try:
        row = {
            "kind": "trade",
            "symbol": str(d["s"]),
            "ts": int(d["T"]),
            "price": float(d["p"]),
            "qty": float(d["q"]),
            "side": "sell" if d["m"] is True else "buy" if d["m"] is False else None,
        }
    except (KeyError, TypeError, ValueError):
        row = None
    if row is None or row["side"] is None or not (row["price"] > 0 and row["qty"] > 0):
        _bad()
        return None
    return row


def parse_bybit(msg: Any) -> list[dict[str, Any]]:
    """A Bybit v5 linear ``orderbook.*`` or ``publicTrade.*`` message -> rows; [] for acks, pongs, other topics."""
    topic = msg.get("topic") if isinstance(msg, dict) else None
    if not isinstance(topic, str):
        return []
    data = msg.get("data")
    if topic.startswith("orderbook."):
        if not isinstance(data, dict):
            _bad()
            return []
        bids, asks = levels_of(data.get("b")), levels_of(data.get("a"))
        try:
            u, ts, symbol = int(data["u"]), int(msg.get("cts") or msg["ts"]), str(data["s"])
        except (KeyError, TypeError, ValueError):
            u = None
        if u is None or bids is None or asks is None or msg.get("type") not in ("snapshot", "delta"):
            _bad()
            return []
        kind = "snapshot" if msg.get("type") == "snapshot" or u == 1 else "delta"  # u = 1: snapshot after a restart (docs)
        return [{"kind": kind, "symbol": symbol, "ts": ts, "u": u, "bids": bids, "asks": asks}]
    if topic.startswith("publicTrade."):
        rows: list[dict[str, Any]] = []
        for t in data if isinstance(data, list) else []:
            try:
                row = {
                    "kind": "trade",
                    "symbol": str(t["s"]),
                    "ts": int(t["T"]),
                    "price": float(t["p"]),
                    "qty": float(t["v"]),
                    "side": {"Buy": "buy", "Sell": "sell"}.get(t["S"]),
                }
            except (KeyError, TypeError, ValueError):
                row = None
            if row is None or row["side"] is None or not (row["price"] > 0 and row["qty"] > 0):
                _bad()
                continue
            rows.append(row)
        return rows
    return []


async def merge_streams(primary: AsyncIterator[dict[str, Any]], *others: AsyncIterator[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    """Rows of several streams in arrival order. Ends when all have ended, or as soon as the ``primary`` stream fails,
    re-raising its error (no book = a failed run; the other feeds are not waited for, which could take the rest of the
    window). The others' errors are not raised: wrap them in ``secondary_feed`` so they are logged and end with a
    ``_drop`` row. Closing the merge closes every feed before it returns (sockets, connection counters)."""
    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=QUEUE_MAX)
    done = object()

    async def pump(gen: AsyncIterator[dict[str, Any]]) -> None:
        # ``done`` only when the feed ended by itself (or failed): a cancelled pump must not wait on a full queue that
        # nobody reads any more, or aclose() hangs (2026-11-18 review).
        try:
            async for row in gen:
                await queue.put(row)
        except asyncio.CancelledError:
            # Close the feed now (its socket, its StreamStats segment), not when the garbage collector finds it.
            aclose = getattr(gen, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()
            raise
        except BaseException:
            await queue.put(done)
            raise
        await queue.put(done)

    gens = (primary, *others)
    tasks = [asyncio.create_task(pump(g)) for g in gens]

    def primary_error() -> BaseException | None:
        p = tasks[0]
        return p.exception() if p.done() and not p.cancelled() else None

    try:
        left = len(tasks)
        while left:
            item = await queue.get()
            if item is done:
                left -= 1
                if primary_error() is not None:
                    break  # the pump puts ``done`` and raises in one step, so its task is already finished here
                continue
            yield item
        exc = primary_error()
        if exc is not None:
            raise exc
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


async def secondary_feed(gen: AsyncIterator[dict[str, Any]], feed: str) -> AsyncIterator[dict[str, Any]]:
    """A feed whose failure must not end the run (trades next to the book): its error (a venue down for the whole window,
    or a bug such as a parser error, which ``_ws_consume`` does not count) is logged and ends the feed with a ``_drop``
    row, so the consumer marks the trade counts of open walls as a lower bound instead of losing them silently."""
    try:
        async with contextlib.aclosing(gen) as rows:  # closed with this feed, see binance_book_stream
            async for row in rows:
                yield row
    except Exception as e:  # noqa: BLE001
        log.warning("book stream %s ended early for this run: %s: %s", feed, type(e).__name__, e)
        yield {"kind": "_drop", "feed": feed, "error": f"{type(e).__name__}: {e}"}


async def binance_book_stream(symbols: list[str], *, max_seconds: float, stats: StreamGroup) -> AsyncIterator[dict[str, Any]]:
    """Depth diffs (``/public/``) and aggTrades (``/market/``) of the symbols for at most ``max_seconds``; the feeds'
    connection counters go to ``stats.feeds['depth']`` / ``['trades']``."""
    depth = stats.feeds.setdefault("depth", StreamStats())
    trades = stats.feeds.setdefault("trades", StreamStats())
    merged = merge_streams(
        ws_mod._ws_consume(
            binance_depth_url(symbols),
            None,
            parse_binance_depth,
            max_seconds=max_seconds,
            stats=depth,
            lifecycle="depth",
            label="book binance:depth",
        ),
        secondary_feed(
            ws_mod._ws_consume(
                binance_trade_url(symbols),
                None,
                parse_binance_agg_trade,
                max_seconds=max_seconds,
                stats=trades,
                lifecycle="trades",
                label="book binance:trades",
            ),
            "trades",
        ),
    )
    # ``aclosing``: ``async for`` alone leaves the inner generator to the garbage collector, so the job's
    # ``stream.aclose()`` would return with the sockets open and the last connection segment not yet in StreamStats
    # (the hourly journal is written right after it). The same in the one-connection streams below.
    async with contextlib.aclosing(merged) as rows:
        async for row in rows:
            yield row


async def bybit_book_stream(
    symbols: list[str],
    *,
    max_seconds: float,
    stats: StreamGroup,
    depth: int = BYBIT_BOOK_DEPTH,
    url: str = BYBIT_WS_URL,
    label: str = "book bybit:book",
) -> AsyncIterator[dict[str, Any]]:
    """``orderbook.<depth>`` and ``publicTrade`` of the symbols on one connection (feed name 'book'); linear by
    default, spot with ``url`` = ``BYBIT_SPOT_WS`` (``bybit_spot_book_stream``)."""
    sub = {"op": "subscribe", "args": [f"orderbook.{depth}.{s}" for s in symbols] + [f"publicTrade.{s}" for s in symbols]}
    feed = ws_mod._ws_consume(
        url,
        sub,
        parse_bybit,
        max_seconds=max_seconds,
        stats=stats.feeds.setdefault("book", StreamStats()),
        heartbeat=json.dumps({"op": "ping"}),
        error_of=ws_mod._bybit_error,
        lifecycle="book",
        label=label,
    )
    async with contextlib.aclosing(feed) as rows:
        async for row in rows:
            yield row


# ---------- spot ----------


def binance_spot_url(symbols: list[str]) -> str:
    streams = [f"{s.lower()}@depth@{BINANCE_SPOT_DEPTH_SPEED}" for s in symbols] + [f"{s.lower()}@aggTrade" for s in symbols]
    return BINANCE_SPOT_WS + "/".join(streams)


def parse_binance_spot(msg: Any) -> dict[str, Any] | None:
    """A spot combined-stream ``depthUpdate`` (``pu`` None) or ``aggTrade`` -> row; None for anything else."""
    return parse_binance_depth(msg) or parse_binance_agg_trade(msg)


async def binance_spot_book_stream(symbols: list[str], *, max_seconds: float, stats: StreamGroup) -> AsyncIterator[dict[str, Any]]:
    """Spot depth diffs and aggTrades of the symbols on one connection (feed name 'book')."""
    feed = ws_mod._ws_consume(
        binance_spot_url(symbols),
        None,
        parse_binance_spot,
        max_seconds=max_seconds,
        stats=stats.feeds.setdefault("book", StreamStats()),
        lifecycle="book",
        label="book binance_spot:book",
    )
    async with contextlib.aclosing(feed) as rows:
        async for row in rows:
            yield row


def coinbase_product(symbol: str) -> str:
    """The Coinbase product of a collector symbol: 'BTCUSDT' -> 'BTC-USD' (USD, not USDT, is Coinbase's main book)."""
    s = symbol.upper()
    return s if "-" in s else s.removesuffix("USDT") + "-USD"


def iso_ms(s: Any) -> int:
    """Coinbase time '2026-11-18T19:05:57.103389162Z' -> epoch ms (UTC; the fraction, of any length, cut to ms).
    Raises ValueError / TypeError on anything else."""
    if not isinstance(s, str) or not s.endswith("Z"):
        raise ValueError(f"not a UTC time: {s!r}")
    base, _, frac = s[:-1].partition(".")
    sec = datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC).timestamp()
    if frac and not frac.isdigit():
        raise ValueError(f"bad fraction in {s!r}")
    return int(sec) * 1000 + (int((frac + "00")[:3]) if frac else 0)


_COINBASE_KIND = {"snapshot": "snapshot", "update": "delta"}
_COINBASE_TAKER = {"BUY": "sell", "SELL": "buy"}  # ``side`` is the maker's: a resting buy was hit by a taker sell


def _coinbase_l2_entry(msg: dict[str, Any], ev: Any) -> dict[str, Any] | None:
    """One event of a Coinbase ``l2_data`` message -> book row; None when malformed (unknown ``type``, no
    ``product_id`` / ``updates``, a bad side, level or time). ``parse_coinbase`` and ``CoinbaseSequence`` share it, so
    every event the parser drops also fails the connection (a lost diff must not stay out of the book until the next
    snapshot)."""
    try:
        kind, symbol, ups = _COINBASE_KIND[ev["type"]], str(ev["product_id"]), ev["updates"]
        raw: dict[str, list[tuple[Any, Any]]] = {"bid": [], "offer": []}
        for u in ups:
            raw[u["side"]].append((u["price_level"], u["new_quantity"]))
        ts = iso_ms(ups[0]["event_time"] if ups else msg["timestamp"])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    bids, asks = levels_of(raw["bid"]), levels_of(raw["offer"])
    if bids is None or asks is None:
        return None
    return {"kind": kind, "symbol": symbol, "ts": ts, "u": None, "bids": bids, "asks": asks}


def parse_coinbase(msg: Any) -> list[dict[str, Any]]:
    """An Advanced Trade ``l2_data`` or ``market_trades`` message -> rows; [] for subscriptions, heartbeats, the
    ``snapshot`` of recent trades (older than the book) and other channels."""
    channel = msg.get("channel") if isinstance(msg, dict) else None
    events = msg.get("events") if isinstance(msg, dict) else None
    if channel not in ("l2_data", "market_trades"):
        return []
    if not isinstance(events, list):
        _bad()
        return []
    rows: list[dict[str, Any]] = []
    for ev in events:
        if channel == "l2_data":
            row = _coinbase_l2_entry(msg, ev)
            if row is None:
                _bad()
                continue
            rows.append(row)
            continue
        if not isinstance(ev, dict) or ev.get("type") != "update":
            continue
        for t in ev.get("trades") if isinstance(ev.get("trades"), list) else []:
            try:
                row = {
                    "kind": "trade",
                    "symbol": str(t["product_id"]),
                    "ts": iso_ms(t["time"]),
                    "price": float(t["price"]),
                    "qty": float(t["size"]),
                    "side": _COINBASE_TAKER.get(t["side"]),
                }
            except (KeyError, TypeError, ValueError):
                row = None
            if row is None or row["side"] is None or not (0 < row["price"] < math.inf and 0 < row["qty"] < math.inf):
                _bad()
                continue
            rows.append(row)
    return rows


class CoinbaseSequence:
    """``error_of`` of the Coinbase connection: an ``error`` message, or a ``sequence_num`` that is not the previous
    one + 1 (it numbers every message of a connection from 0), fails the connection. ``_ws_consume`` then reconnects
    and the new subscription sends a fresh snapshot, the only way back for a book that lost an update. An ``l2_data``
    message that ``parse_coinbase`` would drop, wholly or in part (``events`` not a list, an event that
    ``_coinbase_l2_entry`` rejects), fails the connection too: its diff is lost, so the book must resync. A bad
    ``market_trades`` message does not: the parser drops just that trade and the book does not depend on it.

    The book rows of an ``l2_data`` message that passes are kept, and ``parse`` (the connection's parser, called by
    ``_ws_consume`` right after this check on the same object) returns them instead of parsing the message again (a
    snapshot is the whole book). Any other message goes to ``parse_coinbase``."""

    def __init__(self) -> None:
        self.last: int | None = None
        self._l2: tuple[Any, list[dict[str, Any]]] | None = None  # (message, its rows); the message by reference

    def parse(self, msg: Any) -> list[dict[str, Any]]:
        """``parse_coinbase(msg)``, reusing the rows this check built when ``msg`` is the message it just passed."""
        cached, self._l2 = self._l2, None
        if cached is not None and cached[0] is msg:
            return cached[1]
        return parse_coinbase(msg)

    def __call__(self, event: Any) -> str | None:
        self._l2 = None
        if not isinstance(event, dict):
            return None
        if event.get("type") == "error":
            return ws_mod._clip(f"coinbase error: {event.get('message')}: {event.get('reason')}")
        n = event.get("sequence_num")
        if isinstance(n, int) and not isinstance(n, bool):
            prev, self.last = self.last, n
            if not (n == 0 or prev is None or n == prev + 1):  # 0: a new connection
                return f"coinbase sequence_num {prev} -> {n}"
        if event.get("channel") != "l2_data":
            return None
        events = event.get("events")
        rows: list[dict[str, Any]] = []
        for ev in events if isinstance(events, list) else [None]:
            row = _coinbase_l2_entry(event, ev)
            if row is None:
                product = ev.get("product_id") if isinstance(ev, dict) else None
                return ws_mod._clip(f"coinbase l2_data {product} malformed message (sequence_num {n})")
            rows.append(row)
        self._l2 = (event, rows)
        return None


async def coinbase_book_stream(products: list[str], *, max_seconds: float, stats: StreamGroup) -> AsyncIterator[dict[str, Any]]:
    """Advanced Trade ``level2`` + ``market_trades`` (+ ``heartbeats``, which keep a quiet subscription open) of the
    products ('BTC-USD') on one connection (feed name 'book')."""
    subs: list[dict[str, Any]] = [{"type": "subscribe", "product_ids": products, "channel": c} for c in ("level2", "market_trades")]
    subs.append({"type": "subscribe", "channel": "heartbeats"})
    seq = CoinbaseSequence()  # the check and the parser share it: each l2_data message is parsed once
    feed = ws_mod._ws_consume(
        COINBASE_WS,
        subs,
        seq.parse,
        max_seconds=max_seconds,
        stats=stats.feeds.setdefault("book", StreamStats()),
        error_of=seq,
        max_size=COINBASE_MAX_FRAME,
        lifecycle="book",
        label="book coinbase:book",
    )
    async with contextlib.aclosing(feed) as rows:
        async for row in rows:
            yield row


async def bybit_spot_book_stream(symbols: list[str], *, max_seconds: float, stats: StreamGroup) -> AsyncIterator[dict[str, Any]]:
    """Bybit spot ``orderbook.1000`` + ``publicTrade`` of the symbols ('BTCUSDT') on one connection (feed name 'book')."""
    feed = bybit_book_stream(symbols, max_seconds=max_seconds, stats=stats, url=BYBIT_SPOT_WS, label="book bybit_spot:book")
    async with contextlib.aclosing(feed) as rows:
        async for row in rows:
            yield row


def okx_inst(symbol: str) -> str:
    """The OKX spot instrument of a collector symbol: 'BTCUSDT' -> 'BTC-USDT' (an id with a dash is kept)."""
    s = symbol.upper()
    return s if "-" in s else s.removesuffix("USDT") + "-USDT"


def _okx_levels(raw: Any) -> list[tuple[float, float]] | None:
    """OKX book levels [px, sz, "0", orders] -> (price, size); None when malformed (``levels_of``)."""
    if not isinstance(raw, list) or not all(isinstance(lv, list) and len(lv) >= 2 for lv in raw):
        return None
    return levels_of([lv[:2] for lv in raw])


_OKX_KIND = {"snapshot": "snapshot", "update": "delta"}


def _okx_book_entry(msg: dict[str, Any], d: Any) -> tuple[dict[str, Any], int, int] | None:
    """One element of the ``data`` of an OKX ``books`` push -> (book row, seqId, prevSeqId); None when malformed.
    ``parse_okx`` and ``OkxBookSequence`` share it, so every entry the parser drops also breaks the sequence (a lost
    diff must not chain on: its level would stay in the book until the next snapshot)."""
    try:
        kind, symbol, ts = _OKX_KIND[msg["action"]], str(msg["arg"]["instId"]), int(d["ts"])
        seq, prev = d["seqId"], d["prevSeqId"]
        bids, asks = _okx_levels(d["bids"]), _okx_levels(d["asks"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if bids is None or asks is None or not all(isinstance(x, int) and not isinstance(x, bool) for x in (seq, prev)):
        return None
    return {"kind": kind, "symbol": symbol, "ts": ts, "u": None, "bids": bids, "asks": asks}, seq, prev


def parse_okx(msg: Any) -> list[dict[str, Any]]:
    """An OKX v5 ``books`` or ``trades`` push -> rows; [] for subscribe acks and other channels (errors, and ``books``
    pushes this drops, are raised by ``OkxBookSequence``)."""
    arg = msg.get("arg") if isinstance(msg, dict) else None
    if not isinstance(arg, dict) or "event" in msg or arg.get("channel") not in ("books", "trades"):
        return []
    data = msg.get("data")
    if not isinstance(data, list):
        _bad()
        return []
    rows: list[dict[str, Any]] = []
    if arg["channel"] == "books":
        for d in data:
            entry = _okx_book_entry(msg, d)
            if entry is None:
                _bad()
                continue
            rows.append(entry[0])
        return rows
    for t in data:
        try:
            row = {
                "kind": "trade",
                "symbol": str(t["instId"]),
                "ts": int(t["ts"]),
                "price": float(t["px"]),
                "qty": float(t["sz"]),
                "side": t["side"] if t["side"] in ("buy", "sell") else None,
            }
        except (KeyError, TypeError, ValueError):
            row = None
        if row is None or row["side"] is None or not (0 < row["price"] < math.inf and 0 < row["qty"] < math.inf):
            _bad()
            continue
        rows.append(row)
    return rows


class OkxBookSequence:
    """``error_of`` of the OKX connection: an ``error`` event, or a ``books`` update whose ``prevSeqId`` is not the
    last ``seqId`` of its instrument, fails the connection; ``_ws_consume`` reconnects and the new subscription sends
    a fresh snapshot. A snapshot (``prevSeqId`` -1) starts the instrument over. An unchanged book is pushed with
    ``prevSeqId`` = ``seqId`` (docs), which chains as well. A ``books`` push that ``parse_okx`` would drop (bad
    action, ids, ts or levels; ``_okx_book_entry``) fails the connection too: its diff is lost, so the book must
    resync. Either failure forgets every instrument, as the reconnect resets all books."""

    def __init__(self) -> None:
        self.last: dict[str, int] = {}

    def __call__(self, event: Any) -> str | None:
        err = ws_mod._okx_error(event)
        if err is not None or not isinstance(event, dict):
            return err
        arg, data = event.get("arg"), event.get("data")
        if not isinstance(arg, dict) or "event" in event or arg.get("channel") != "books":
            return None
        inst = str(arg.get("instId"))
        for d in data if isinstance(data, list) else [None]:
            entry = _okx_book_entry(event, d)
            if entry is None:
                self.last.clear()
                return f"okx books {inst} malformed message"
            _, seq, prev = entry
            if event["action"] == "snapshot":
                self.last[inst] = seq
                continue
            last = self.last.get(inst)
            if last is None or prev != last:
                self.last.clear()
                return f"okx books {inst} prevSeqId {prev} after seqId {last}"
            self.last[inst] = seq
        return None


async def okx_book_stream(insts: list[str], *, max_seconds: float, stats: StreamGroup) -> AsyncIterator[dict[str, Any]]:
    """OKX spot ``books`` (400 levels) + ``trades`` of the instruments ('BTC-USDT') on one connection (feed name
    'book'); the text "ping" after a quiet spell keeps it open (OKX drops a connection silent for 30 s)."""
    sub = {"op": "subscribe", "args": [{"channel": c, "instId": i} for c in ("books", "trades") for i in insts]}
    feed = ws_mod._ws_consume(
        OKX_WS,
        sub,
        parse_okx,
        max_seconds=max_seconds,
        stats=stats.feeds.setdefault("book", StreamStats()),
        heartbeat="ping",
        error_of=OkxBookSequence(),
        lifecycle="book",
        label="book okx_spot:book",
    )
    async with contextlib.aclosing(feed) as rows:
        async for row in rows:
            yield row
