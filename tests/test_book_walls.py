"""Order-book walls collector (IDEA-20261114-book-walls item 1): pure wall analytics on synthetic sequences, the stream
parsers on live samples, the stream plumbing with fake sockets, the store and the collector job with fake streams."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import tradedesk.providers.liquidations as liq
import tradedesk.providers.orderbook_stream as obs
from conftest import FakeEx, make_transports
from tradedesk.analytics import book_walls as bw
from tradedesk.analytics.book_walls import Book, DiffSequencer, WallTracker
from tradedesk.collector.bad_rows import count_bad_rows
from tradedesk.collector.book_walls import BookWallsJob, open_wall_rows
from tradedesk.collector.scheduler import _retention_sweep, build_default_scheduler
from tradedesk.config import Settings
from tradedesk.core.envelope import Evidence, Fetched
from tradedesk.core.errors import ProviderError
from tradedesk.features import allowed
from tradedesk.providers.liquidations import StreamStats
from tradedesk.runtime import Runtime
from tradedesk.store import SCHEMA_VERSION, Store
from tradedesk.store.schema import MIGRATIONS

FX = json.loads((Path(__file__).parent / "fixtures" / "book_walls_live_2026-11-18.json").read_text())
T0 = 1_795_012_200_000  # ms, a minute boundary (1_795_012_200 s = 29_916_870 minutes)


# ---------- synthetic book: mid 100, 20 levels of size 1 per side at x.x5 (no level on a band edge) ----------


def _levels(side: str, n: int = 20) -> list[tuple[float, float]]:
    return [(round(99.95 - 0.1 * i, 2), 1.0) if side == "bid" else (round(100.05 + 0.1 * i, 2), 1.0) for i in range(n)]


def _book(extra_bids=(), extra_asks=(), bounded=False) -> Book:
    b = Book(bounded=bounded)
    bids = dict(_levels("bid"))
    bids.update(dict(extra_bids))
    asks = dict(_levels("ask"))
    asks.update(dict(extra_asks))
    b.reset(bids.items(), asks.items())
    return b


def _tracker(**kw) -> WallTracker:
    return WallTracker("bybit", "BTCUSDT", 10.0, k=5.0, **kw)  # bar = max(5 x median 1.0, 10) = 10


def _run_out(t: WallTracker, book: Book, ts: int) -> list[dict]:
    """Book updates past the grace period, so every closed wall is decided."""
    ev, _ = t.on_book(ts + bw.GRACE_MS + 1, book)
    return ev


def test_book_reset_apply_best_and_view():
    b = _book()
    assert b.ready and b.best() == (99.95, 100.05) and b.view() == (98.05, 101.95)
    b.apply([(99.95, 0.0), (99.97, 2.0)], [(100.05, 3.0)])
    assert b.best() == (99.97, 100.05) and b.asks[100.05] == 3.0 and 99.95 not in b.bids
    b.apply([(100.10, 1.0)], [])  # crossed
    assert b.best() is None
    b.clear()
    assert not b.ready and b.view() is None


def test_bounded_book_drops_updates_outside_the_snapshot():
    b = _book(bounded=True)
    b.apply([(90.0, 5.0), (98.05, 0.0)], [(150.0, 5.0)])  # far diffs: their neighbours are unknown
    assert 90.0 not in b.bids and 150.0 not in b.asks and 98.05 not in b.bids
    assert b.view() == (98.05, 101.95)  # the snapshot's range, not the deepest level left


def test_diff_sequencer_follows_binance_rules():
    s = DiffSequencer()
    assert s.check(1, 2, None) == "unsynced"
    s.snapshot(100)
    assert s.check(90, 95, 89) == "skip"  # already in the snapshot
    assert s.check(96, 105, 95) == "apply"  # U <= 100 <= u
    assert s.check(106, 110, 105) == "apply"  # pu == previous u
    assert s.check(112, 115, 111) == "gap"
    s.snapshot(200)
    assert s.check(201, 210, 200) == "gap"  # first event after the snapshot starts past it: snapshot too old
    s.reset()
    assert not s.synced


def test_threshold_distance_classify_and_levels():
    assert bw.wall_threshold([1, 2, 3], 5.0, 4.0) == 10.0 and bw.wall_threshold([0.01] * 50, 50.0, 25.0) == 25.0
    assert bw.wall_threshold([], 5.0, 4.0) == 4.0
    assert bw.distance("bid", 99.0, 100.0) == pytest.approx(0.01) and bw.distance("ask", 101.0, 100.0) == pytest.approx(0.01)
    assert bw.classify(traded=6, size_max=10, dist_close=0.5, technical="gap") == "consumed"
    assert bw.classify(traded=4, size_max=10, dist_close=0.5, technical="gap") == "gap"
    assert bw.classify(traded=0, size_max=10, dist_close=0.0005, technical=None) == "pulled_near"
    assert bw.classify(traded=0, size_max=10, dist_close=0.002, technical=None) == "withdrawn"
    assert bw.levels_of([["1.5", "2"], [3, 0]]) == [(1.5, 2.0), (3.0, 0.0)]
    for bad in ([["nan", "1"]], [["1", "-1"]], [["1"]], [{"p": 1}], "x", [["1", "inf"]]):
        assert bw.levels_of(bad) is None
    assert bw.min_qty_for("BTCUSDT") == bw.MIN_QTY["BTC"] and bw.min_qty_for("SOLUSDT") is None


def test_venue_minimums_override_the_common_one():
    # calibration 2026-11-25: only Binance spot ETH has its own bar; Bybit and Coinbase stay on the common one on purpose
    assert bw.MIN_QTY_VENUE == {"binance_spot": {"ETH": 375.0}}
    assert bw.min_qty_for("ETHUSDT", "binance_spot") == 375.0 and bw.min_qty_for("BTCUSDT", "binance_spot") == 25.0
    assert bw.min_qty_for("BTCUSDT", "bybit") == bw.min_qty_for("BTC-USD", "coinbase") == bw.MIN_QTY["BTC"]
    assert bw.min_qty_for("ETHUSDT", "binance") == bw.MIN_QTY["ETH"] == bw.min_qty_for("ETHUSDT")
    assert bw.min_qty_for("SOLUSDT", "binance_spot") is None  # no common minimum: still skipped
    assert BookWallsJob("binance_spot", ["ETHUSDT"]).trackers["ETHUSDT"].min_qty == 375.0  # the job passes its venue
    assert BookWallsJob("binance", ["ETHUSDT"]).trackers["ETHUSDT"].min_qty == bw.MIN_QTY["ETH"]


def test_withdrawn_wall_far_from_the_mid():
    t, book = _tracker(), _book(extra_bids=[(99.05, 20.0)])
    ev, row = t.on_book(T0, book)
    assert ev == [] and list(t.open) == [("bid", 99.05)] and row is not None and row["walls_bid"] == 1
    book.apply([(99.05, 0.0)], [])
    assert t.on_book(T0 + 6_000, book)[0] == []  # closed, waiting out the grace period
    (e,) = _run_out(t, book, T0 + 6_000)
    assert e["reason"] == "withdrawn" and e["open_ms"] == T0 and e["close_ms"] == T0 + 6_000
    assert (e["size_open"], e["size_max"], e["size_end"], e["threshold"], e["traded"], e["gaps"]) == (20.0, 20.0, 0.0, 10.0, 0.0, 0)
    assert e["dist_close"] == pytest.approx(0.0095) and e["mid_close"] == pytest.approx(100.0)
    assert set(e) == set(bw.EVENT_KEYS)


def test_pulled_near_when_the_mid_came_close():
    t, book = _tracker(), _book(extra_bids=[(99.55, 20.0)])
    t.on_book(T0, book)
    book.apply([(lv[0], 0.0) for lv in _levels("bid")[:4]], [(99.65, 1.0)] + [(p, 0.0) for p, _ in _levels("ask")[:3]])
    t.on_book(T0 + 3_000, book)  # mid now (99.55 + 99.65) / 2 = 99.60
    assert t.open[("bid", 99.55)].dist_min == pytest.approx(0.05 / 99.60)
    book.apply([(99.55, 0.0)], [])
    t.on_book(T0 + 6_000, book)
    (e,) = _run_out(t, book, T0 + 6_000)
    assert e["reason"] == "pulled_near" and e["dist_close"] <= bw.NEAR_DIST


def test_consumed_wall_counts_hits_on_its_side_and_late_trades():
    t, book = _tracker(), _book(extra_bids=[(99.55, 20.0)])
    t.on_book(T0, book)
    t.on_trade(T0 - 50, 99.55, 5.0, "sell")  # before the wall was seen: not its fill
    t.on_trade(T0 + 100, 99.55, 4.0, "buy")  # a taker buy cannot hit a bid
    t.on_trade(T0 + 200, 99.55, 6.0, "sell")
    t.on_trade(T0 + 300, 99.45, 6.0, "sell")  # another price
    book.apply([(99.55, 3.0)], [])  # 3 < 0.5 x 10: no longer a wall
    t.on_book(T0 + 1_000, book)
    t.on_trade(T0 + 1_500, 99.55, 5.0, "sell")  # the trade feed lags the depth feed: still counted
    (e,) = _run_out(t, book, T0 + 1_000)
    assert e["reason"] == "consumed" and e["traded"] == pytest.approx(11.0) and e["size_end"] == 3.0
    # Lived 1 s (< MIN_LIFE_MS) but was consumed: stored.


def test_a_trade_is_credited_once_when_a_wall_reopens_on_its_price():
    t, book = _tracker(), _book(extra_bids=[(99.55, 20.0)])
    t.on_book(T0, book)
    book.apply([(99.55, 2.0)], [])
    t.on_book(T0 + 6_000, book)  # closed (2 < 5), in its grace period
    book.apply([(99.55, 30.0)], [])
    t.on_book(T0 + 6_200, book)  # a new wall on the same price
    t.on_trade(T0 + 6_100, 99.55, 1.0, "sell")  # before the new one opened: the old one's
    t.on_trade(T0 + 6_300, 99.55, 4.0, "sell")  # the new one's only
    (old,) = _run_out(t, book, T0 + 6_000)
    assert old["traded"] == 1.0 and t.open[("bid", 99.55)].traded == 4.0


def test_hold_fraction_keeps_a_trimmed_wall_and_short_walls_are_only_counted():
    t, book = _tracker(), _book(extra_bids=[(99.05, 20.0)], extra_asks=[(101.05, 30.0)])
    t.on_book(T0, book)
    book.apply([(99.05, 6.0)], [(101.05, 0.0)])  # bid trimmed to 6 >= 5 stays; ask gone after 0.5 s
    t.on_book(T0 + 500, book)
    assert ("bid", 99.05) in t.open and ("ask", 101.05) not in t.open
    assert _run_out(t, book, T0 + 500) == []  # the short ask is not stored ...
    _, row = t.on_book(T0 + 60_000, book)
    assert row["short_walls"] == 1 and row["walls_bid"] == 1 and row["walls_ask"] == 0  # ... only counted
    assert t.on_book(T0 + 60_500, book)[1] is None  # one depth row per minute


def test_a_short_pulled_near_wall_is_stored():
    # The best bid is the wall (5 bp from the mid); pulled after 1 s, well under MIN_LIFE_MS: the spoof-like event of H1.
    t, book = _tracker(), _book(extra_bids=[(99.95, 20.0)])
    t.on_book(T0, book)
    book.apply([(99.95, 0.0)], [])
    t.on_book(T0 + 1_000, book)
    (e,) = _run_out(t, book, T0 + 1_000)
    assert e["reason"] == "pulled_near" and e["close_ms"] - e["open_ms"] == 1_000 < bw.MIN_LIFE_MS
    _, row = t.on_book(T0 + 60_000, book)
    assert row["short_walls"] == 0


def test_unbounded_book_trims_to_its_depth():
    b = Book(bounded=False, depth=3)
    b.reset([(99.0, 1.0), (98.0, 1.0), (97.0, 1.0)], [(101.0, 1.0), (102.0, 1.0)])
    b.apply([(99.5, 2.0), (96.0, 1.0)], [(100.5, 1.0), (103.0, 1.0)])
    assert sorted(b.bids) == [98.0, 99.0, 99.5] and sorted(b.asks) == [100.5, 101.0, 102.0] and b.view() == (98.0, 102.0)
    free = _book()
    free.apply([(90.0, 1.0)], [])
    assert 90.0 in free.bids  # no depth given: the venue's own deletes only


def test_walls_are_looked_for_inside_the_band_and_the_visible_book():
    # View reaches 1.95 % below the mid; walls only within 80 % of it (1.56 %): 98.55 yes, 98.25 no.
    t = _tracker()
    t.on_book(T0, _book(extra_bids=[(98.55, 50.0), (98.25, 50.0)]))
    assert list(t.open) == [("bid", 98.55)]
    wide = WallTracker("bybit", "BTCUSDT", 10.0, k=5.0, band=0.005)
    wide.on_book(T0, _book(extra_bids=[(98.55, 50.0), (99.65, 50.0)]))
    assert list(wide.open) == [("bid", 99.65)]


def test_out_of_view_when_the_level_leaves_the_venues_book():
    t, book = _tracker(), _book(extra_bids=[(98.55, 50.0)])
    t.on_book(T0, book)
    book.apply([(p, 0.0) for p, _ in _levels("bid") if p < 98.6] + [(98.55, 0.0)], [])  # venue trims its top-N
    t.on_book(T0 + 600, book)
    (e,) = _run_out(t, book, T0 + 600)
    assert e["reason"] == "out_of_view"  # kept even though it lived < MIN_LIFE_MS: not a cancel


def test_depth_gap_survivor_victim_and_long_gap():
    t, book = _tracker(), _book(extra_bids=[(99.05, 20.0), (99.25, 20.0)])
    t.on_book(T0, book)
    t.depth_gap()
    t.depth_gap()  # the _drop and the _open of one reconnect: one gap per wall
    survivor = _book(extra_bids=[(99.05, 20.0)])  # 99.25 vanished during the gap
    (e,), row = t.on_book(T0 + 60_000, survivor)  # closed at its last sighting, so already past the grace period
    assert e["reason"] == "gap" and e["price"] == 99.25 and e["close_ms"] == T0 and e["size_end"] is None and e["gaps"] == 1
    assert ("bid", 99.05) in t.open and t.open[("bid", 99.05)].gaps == 1 and not t.open[("bid", 99.05)].gap_pending
    assert row["gaps"] == 2  # break notices since the previous row
    t.depth_gap()
    (e2,) = _run_out(t, survivor, T0 + 60_000 + bw.MAX_GAP_MS)  # down longer than MAX_GAP_MS: closed though present
    assert e2["reason"] == "gap" and e2["price"] == 99.05 and e2["gaps"] == 2 and e2["close_ms"] == T0 + 60_000


def test_trade_feed_breaks_mark_traded_as_a_lower_bound():
    t, book = _tracker(), _book(extra_bids=[(99.05, 20.0)])
    t.trades_feed(True)  # first connect
    t.on_book(T0, book)
    assert t.open[("bid", 99.05)].gaps == 0
    t.trades_feed(False)
    t.trades_feed(True)  # one break: drop + reconnect
    assert t.open[("bid", 99.05)].gaps == 1
    t.trades_feed(False)
    book.apply([], [(101.05, 30.0)])
    t.on_book(T0 + 100, book)
    assert t.open[("ask", 101.05)].gaps == 1  # opened while trades were down
    t.trades_feed(True)
    t.trades_feed(True)  # a clean reconnect between runs is a break too
    assert t.open[("bid", 99.05)].gaps == 3


def test_depth_row_sums_the_visible_bands():
    t, book = _tracker(), _book(extra_bids=[(99.65, 20.0)])
    _, row = t.on_book(T0 + 12_345, book)
    assert row["ts"] == T0 // 1000 and row["mid"] == pytest.approx(100.0) and row["spread"] == pytest.approx(0.001)
    # 99.95..99.55 (99.65 holds 20) / 100.05..100.45; 99.95..99.05; the whole visible book
    assert row["bid_05"] == pytest.approx(24.0) and row["ask_05"] == pytest.approx(5.0)
    assert row["bid_1"] == pytest.approx(29.0) and row["bid_2"] == pytest.approx(39.0) and row["ask_2"] == pytest.approx(20.0)
    assert row["bid_view"] == pytest.approx(0.0195) and row["ask_view"] == pytest.approx(0.0195)


def test_tracker_ignores_a_book_that_is_not_ready():
    t = _tracker()
    assert t.on_book(T0, Book(bounded=True)) == ([], None)


# ---------- parsers on the live samples ----------


def test_parse_binance_depth_and_agg_trade_live():
    d = obs.parse_binance_depth(FX["binance_depth"][0])
    assert d["kind"] == "depth" and d["symbol"] == "ETHUSDT" and d["ts"] == 1795012197770
    assert (d["U"], d["u"], d["pu"]) == (12155391125705, 12155391131808, 12155391125622)
    assert d["bids"][1] == (1288.0, 179.204) and d["asks"][0] == (1793.01, 320.78)
    a, b = (obs.parse_binance_agg_trade(m) for m in FX["binance_agg_trade"])
    assert a == {"kind": "trade", "symbol": "ETHUSDT", "ts": 1795012205201, "price": 1792.41, "qty": 0.013, "side": "sell"}
    assert b["side"] == "buy"  # m = false: the buyer took liquidity
    assert obs.parse_binance_depth(FX["binance_agg_trade"][0]) is None and obs.parse_binance_agg_trade({"x": 1}) is None


def test_parse_bybit_live():
    snap, delta, ack, trade = FX["bybit"]
    (s,) = obs.parse_bybit(snap)
    assert s["kind"] == "snapshot" and s["symbol"] == "ETHUSDT" and s["u"] == 3053380 and s["asks"][0] == (1793.44, 39.06)
    (d,) = obs.parse_bybit(delta)
    assert d["kind"] == "delta" and d["u"] == 3053381 and d["bids"][0] == (1793.43, 0.0) and d["ts"] == 1795012211709
    assert obs.parse_bybit(ack) == []
    (t,) = obs.parse_bybit(trade)
    assert t == {"kind": "trade", "symbol": "ETHUSDT", "ts": 1795012213317, "price": 1793.92, "qty": 1.39, "side": "buy"}
    restart = json.loads(json.dumps(delta))
    restart["data"]["u"] = 1
    assert obs.parse_bybit(restart)[0]["kind"] == "snapshot"  # u = 1: the venue restarted, a full book


def test_parsers_drop_and_count_malformed_messages():
    bad_depth = json.loads(json.dumps(FX["binance_depth"][0]))
    bad_depth["data"]["b"] = [["x", "1"]]
    bad_trade = json.loads(json.dumps(FX["bybit"][3]))
    bad_trade["data"][0]["S"] = "Hold"
    bad_book = json.loads(json.dumps(FX["bybit"][0]))
    del bad_book["data"]["u"]
    with count_bad_rows() as n:
        assert obs.parse_binance_depth(bad_depth) is None
        assert obs.parse_bybit(bad_trade) == [] and obs.parse_bybit(bad_book) == []
        assert obs.parse_binance_agg_trade({"data": {"e": "aggTrade", "s": "X", "T": 1, "p": "1", "q": "1", "m": "yes"}}) is None
    assert n.n == 4


# ---------- stream plumbing (fake sockets, no network) ----------


class _FakeWS:
    def __init__(self, frames):
        self.frames, self.sent = list(frames), []

    async def send(self, msg):
        self.sent.append(msg)

    async def recv(self):
        if not self.frames:
            await asyncio.Event().wait()
        f = self.frames.pop(0)
        if isinstance(f, BaseException):
            raise f
        return json.dumps(f)


class _FakeConnect:
    def __init__(self, script):
        self.script = list(script)

    def __call__(self, url, **kw):
        return self._cm(self.script.pop(0) if self.script else [])

    @contextlib.asynccontextmanager
    async def _cm(self, step):
        if isinstance(step, BaseException):
            raise step
        yield _FakeWS(step)


async def _drain(gen) -> list[dict]:
    return [row async for row in gen]


async def test_ws_consume_lifecycle_rows_mark_opens_and_drops():
    fake = _FakeConnect([[{"k": 1}, ConnectionResetError("reset")], [{"k": 2}]])
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume("wss://x", None, lambda ev: ev, max_seconds=0.3, stats=st, connect=fake, backoff_base=0.01, lifecycle="book")
    )
    assert [r.get("kind", r.get("k")) for r in rows] == ["_open", 1, "_drop", "_open", 2]
    assert rows[2]["feed"] == "book" and "reset" in rows[2]["error"] and st.rows == 2  # markers are not rows
    plain = await _drain(liq._ws_consume("wss://x", None, lambda ev: ev, max_seconds=0.1, connect=_FakeConnect([[{"k": 3}]])))
    assert plain == [{"k": 3}]  # liquidations: unchanged


async def test_ws_consume_logs_failures_under_its_label(caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")

    def fake():
        return _FakeConnect([[{"k": 1}, ConnectionResetError("reset")], [{"k": 2}]])

    await _drain(liq._ws_consume("wss://x", None, lambda ev: ev, max_seconds=0.2, connect=fake(), backoff_base=0.01))
    assert "liquidation stream wss://x failed (1 in a row): ConnectionResetError: reset" in caplog.messages
    caplog.clear()
    await _drain(
        liq._ws_consume(
            "wss://x", None, lambda ev: ev, max_seconds=0.2, connect=fake(), backoff_base=0.01, lifecycle="book", label="book bybit:book"
        )
    )
    assert caplog.messages == ["book bybit:book stream wss://x failed (1 in a row): ConnectionResetError: reset"]
    assert "liquidation stream" not in caplog.text


async def test_merge_streams_aclose_does_not_hang_on_a_full_queue(monkeypatch):
    monkeypatch.setattr(obs, "QUEUE_MAX", 3)

    async def endless(tag):
        i = 0
        while True:
            i += 1
            yield (tag, i)

    merged = obs.merge_streams(endless("a"), endless("b"))
    assert (await anext(merged))[1] == 1
    await asyncio.sleep(0.05)  # the consumer stalls (a REST fetch, a slow write): both pumps block on the full queue
    # A task + wait, not wait_for: the merge's cleanup swallows the cancel wait_for sends, so a regression would hang
    # the test run instead of failing it (2026-11-18 review R1).
    closing = asyncio.create_task(merged.aclose())
    finished, _ = await asyncio.wait({closing}, timeout=2)
    assert finished, "merge_streams.aclose() hangs on a full queue"


async def test_merge_streams_stops_at_once_on_a_primary_error():
    async def endless_trades():
        while True:
            await asyncio.sleep(0.01)
            yield {"kind": "trade"}

    async def depth_bug():
        yield {"kind": "_open", "feed": "depth"}
        raise KeyError("parser bug")  # not a dropped link: _ws_consume lets it through

    async def drain():
        return await _drain(obs.merge_streams(depth_bug(), endless_trades()))

    run = asyncio.create_task(drain())
    finished, _ = await asyncio.wait({run}, timeout=2)  # the trade feed would go on to the end of the window
    assert finished, "merge_streams waits for the other feeds after the book failed"
    with pytest.raises(KeyError):
        run.result()


async def test_closing_a_book_stream_closes_its_feeds_before_it_returns(monkeypatch):
    closed = []

    async def fake(url, subscribe, parser, **kw):
        try:
            while True:
                await asyncio.sleep(0)
                yield {"kind": "_open", "feed": kw["lifecycle"]}
        finally:
            closed.append(kw["lifecycle"])  # _ws_consume's finally: socket closed, StreamStats segment ended

    monkeypatch.setattr(liq, "_ws_consume", fake)
    monkeypatch.setattr(obs, "QUEUE_MAX", 1)  # Binance: the pumps are cancelled while blocked on put, feeds at a yield
    for stream, feeds in (
        (obs.binance_book_stream, ["depth", "trades"]),
        (obs.bybit_book_stream, ["book"]),
        (obs.binance_spot_book_stream, ["book"]),
        (obs.coinbase_book_stream, ["book"]),
    ):
        closed.clear()
        s = stream(["BTCUSDT"], max_seconds=1, stats=obs.StreamGroup())
        await anext(s)
        await asyncio.sleep(0.01)  # Binance: both pumps running, rows waiting in the queue
        await s.aclose()
        # not left to the garbage collector: the job writes the hourly journal right after aclose()
        assert sorted(closed) == feeds, stream.__name__


async def test_secondary_feed_logs_its_error_and_ends_with_a_drop_row(caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")

    async def trades():
        yield {"kind": "_open", "feed": "trades"}
        raise KeyError("parser bug")

    rows = await _drain(obs.secondary_feed(trades(), "trades"))
    assert [r["kind"] for r in rows] == ["_open", "_drop"] and rows[1]["feed"] == "trades" and "KeyError" in rows[1]["error"]
    assert "book stream trades ended early" in caplog.text

    async def depth():
        yield {"kind": "_open", "feed": "depth"}

    async def broken_trades():
        raise ValueError("bad aggTrade")
        yield  # pragma: no cover

    got = await _drain(obs.merge_streams(depth(), obs.secondary_feed(broken_trades(), "trades")))
    assert sorted(r["feed"] for r in got) == ["depth", "trades"]  # the run goes on, the trades break is visible


async def test_merge_streams_raises_only_the_primary_error():
    async def gen(rows, exc=None):
        for r in rows:
            await asyncio.sleep(0)
            yield r
        if exc is not None:
            raise exc

    got = await _drain(obs.merge_streams(gen([1, 2]), gen([3], OSError("trades down"))))
    assert sorted(got) == [1, 2, 3]
    with pytest.raises(TimeoutError):
        await _drain(obs.merge_streams(gen([1], TimeoutError("depth down")), gen([2, 3])))


async def test_book_streams_subscribe_and_name_their_feeds(monkeypatch):
    seen = []

    async def fake(url, subscribe, parser, **kw):
        seen.append((url, subscribe, parser, kw))
        yield {"kind": "_open", "feed": kw["lifecycle"]}

    monkeypatch.setattr(liq, "_ws_consume", fake)
    g = obs.StreamGroup()
    rows = await _drain(obs.binance_book_stream(["BTCUSDT", "ETHUSDT"], max_seconds=1, stats=g))
    assert sorted(r["feed"] for r in rows) == ["depth", "trades"] and set(g.feeds) == {"depth", "trades"}
    urls = {kw["lifecycle"]: url for url, _, _, kw in seen}
    assert urls["depth"] == "wss://fstream.binance.com/public/stream?streams=btcusdt@depth@500ms/ethusdt@depth@500ms"
    assert urls["trades"] == "wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade/ethusdt@aggTrade"
    assert sorted(kw["label"] for *_, kw in seen) == ["book binance:depth", "book binance:trades"]
    seen.clear()
    await _drain(obs.bybit_book_stream(["BTCUSDT"], max_seconds=1, stats=g))
    (url, sub, parser, kw) = seen[0]
    assert url == liq.BYBIT_WS_URL and sub["args"] == ["orderbook.1000.BTCUSDT", "publicTrade.BTCUSDT"]
    assert kw["label"] == "book bybit:book"  # not the liquidation log line (scripts/liquidation_gaps_vs_log.py)
    assert parser is obs.parse_bybit and kw["error_of"] is liq._bybit_error and json.loads(kw["heartbeat"]) == {"op": "ping"}
    assert set(g.as_dict()) == {"depth", "trades", "book"} and "clock" not in g.as_dict()["book"]


async def test_binance_depth_snapshot_endpoint_on_the_live_sample():
    from tradedesk.core.cache import TTLCache  # noqa: PLC0415
    from tradedesk.core.http import Http  # noqa: PLC0415
    from tradedesk.providers.binance_futures import BinanceFutures  # noqa: PLC0415

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        return httpx.Response(200, json=FX["binance_rest_depth"])

    bf = BinanceFutures(Http("binance_futures", "https://fapi.binance.com", cache=TTLCache(), transport=httpx.MockTransport(handler)))
    f = await bf.depth("ETHUSDT")
    assert f.data["lastUpdateId"] == 12155391035403 and seen["url"].endswith("/fapi/v1/depth?symbol=ETHUSDT&limit=1000")

    def broken(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": -1121, "msg": "Invalid symbol."})

    bad = BinanceFutures(Http("binance_futures", "https://fapi.binance.com", cache=TTLCache(), transport=httpx.MockTransport(broken)))
    with pytest.raises(ProviderError):
        await bad.depth("NOPE")


# ---------- store ----------


async def _store(tmp_path) -> Store:
    s = Store(tmp_path / "walls.sqlite")
    await s.init()
    return s


def _event(**kw) -> dict:
    base = dict.fromkeys(bw.EVENT_KEYS, 1.0) | {"venue": "bybit", "symbol": "BTCUSDT", "side": "bid", "reason": "withdrawn"}
    return base | {"open_ms": T0, "close_ms": T0 + 6000, "gaps": 0, "size_end": None} | kw


async def test_store_writes_and_reads_walls_depth_and_stream_hours(tmp_path):
    s = await _store(tmp_path)
    try:
        assert await s.insert_book_wall_events([_event(), _event(venue="binanceusdm", close_ms=T0 + 9000)]) == 2
        assert await s.insert_book_wall_events([]) == 0
        got = await s.book_wall_events(venue="bybit")
        assert len(got) == 1 and got[0]["size_end"] is None and got[0]["reason"] == "withdrawn"
        assert [e["venue"] for e in await s.book_wall_events(since_ms=T0 + 7000)] == ["binanceusdm"]
        row = dict.fromkeys(Store.BOOK_DEPTH_COLUMNS, 0.0) | {"venue": "bybit", "symbol": "BTCUSDT", "ts": T0 // 1000, "mid": 100.0}
        await s.insert_book_depth([row | {"gaps": 3, "short_walls": 7}])
        # The collector restarted inside the minute: the first book state stays, the counters add up (critic bench
        # 06.12: REPLACE turned gaps 3 / short_walls 7 into 1 / 0).
        await s.insert_book_depth([row | {"mid": 101.0, "gaps": 1, "short_walls": 0}])
        (d,) = await s.book_depth_rows()
        assert (d["mid"], d["gaps"], d["short_walls"]) == (100.0, 4, 7)
        none = row | {"symbol": "ETHUSDT", "gaps": None, "short_walls": None}
        await s.insert_book_depth([none])
        await s.insert_book_depth([none])
        e = [r for r in await s.book_depth_rows() if r["symbol"] == "ETHUSDT"][0]
        assert (e["gaps"], e["short_walls"]) == (None, None)  # unknown stays unknown, not 0
        h = {T0 // 1000: {"connected_s": 10.0, "frames": 3, "rows": 2, "failures": 1, "reconnects": 0}}
        assert await s.add_book_stream_hours("bybit:book", h) == 1
        await s.add_book_stream_hours("bybit:book", h)
        cur = await s.conn.execute("SELECT connected_s, frames, failures FROM book_stream_hour WHERE stream = 'bybit:book'")
        assert tuple(await cur.fetchone()) == (20.0, 6, 2)  # summed
    finally:
        await s.aclose()


async def test_migration_41_adds_the_tables_to_a_v40_store(tmp_path):
    path = tmp_path / "v40.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")
    for v in sorted(MIGRATIONS):
        if v <= 40:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute("PRAGMA user_version = 40")
    con.commit()
    con.close()
    s = Store(path)
    await s.init()
    try:
        assert await s.version() == SCHEMA_VERSION >= 41
        assert await s.insert_book_wall_events([_event()]) == 1 and len(await s.book_wall_events()) == 1
    finally:
        await s.aclose()


# ---------- collector job (fake streams) ----------


async def _rt(state, tmp_path, **kw) -> Runtime:
    rt = Runtime(
        dataclasses.replace(Settings(), db_path=str(tmp_path / "bw.sqlite"), http_retries=0, cache_scale=0.0, **kw),
        transports=make_transports(state),
        exchange_factory=FakeEx,
    )
    rt.now = lambda: datetime.fromtimestamp(T0 / 1000, UTC)
    await rt.store.init()
    return rt


def _wire(levels):
    return [(float(p), float(q)) for p, q in levels]


# 63000 .. 62710: view 0.47 % below the mid; median size 0.1, so the bar is the 25 BTC minimum
BTC_BIDS = [(round(63_000 - 10 * i, 1), 0.1) for i in range(30)]
BTC_ASKS = [(round(63_010 + 10 * i, 1), 0.1) for i in range(30)]


def _fake_stream(monkeypatch, name: str, rows: list[dict]):
    async def fake(symbols, *, max_seconds, stats):
        for r in rows:
            yield r

    monkeypatch.setattr(obs, name, fake)


async def test_bybit_job_stores_a_wall_and_depth_rows(state, tmp_path, monkeypatch):
    wall = (62_850.0, 40.0)  # 40 BTC >= 25: a wall, 0.25 % below the mid
    rows = [
        {"kind": "_open", "feed": "book"},
        {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": [*BTC_BIDS, wall], "asks": BTC_ASKS},
        {"kind": "trade", "symbol": "BTCUSDT", "ts": T0 + 100, "price": 62_850.0, "qty": 2.0, "side": "sell"},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 7_000, "u": 11, "bids": [(62_850.0, 0.0)], "asks": []},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 12, "bids": [], "asks": [(63_010.0, 2.0)]},
        {"kind": "trade", "symbol": "SOLUSDT", "ts": T0, "price": 1.0, "qty": 1.0, "side": "buy"},  # not tracked
    ]
    _fake_stream(monkeypatch, "bybit_book_stream", rows)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT", "ETHUSDT", "DOGEUSDT"])
    assert job.symbols == ["BTCUSDT", "ETHUSDT"]  # no coin minimum for DOGE
    try:
        assert await job(rt) == 3  # 1 wall + 2 minute rows
        (e,) = await rt.store.book_wall_events()
        assert (e["venue"], e["side"], e["price"], e["reason"], e["traded"], e["gaps"]) == ("bybit", "bid", 62_850.0, "withdrawn", 2.0, 0)
        assert e["close_ms"] - e["open_ms"] == 7_000 and e["threshold"] == 25.0
        depth = await rt.store.book_depth_rows()
        assert [d["ts"] for d in depth] == [T0 // 1000, T0 // 1000 + 60] and depth[0]["walls_bid"] == 1
        assert depth[0]["gaps"] == 1  # the connect itself: the book before it is unknown
    finally:
        await rt.aclose()


async def test_job_still_writes_walls_and_journal_when_closing_the_stream_fails(state, tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")
    wall = (62_850.0, 40.0)
    rows = [
        {"kind": "_open", "feed": "book"},
        {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": [*BTC_BIDS, wall], "asks": BTC_ASKS},
        {"kind": "trade", "symbol": "BTCUSDT", "ts": T0 + 100, "price": 62_850.0, "qty": 2.0, "side": "sell"},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 7_000, "u": 11, "bids": [(62_850.0, 0.0)], "asks": []},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 12, "bids": [], "asks": [(63_010.0, 2.0)]},
    ]

    class BadClose:
        def __init__(self):
            self._rows = iter(rows)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._rows)
            except StopIteration:
                raise StopAsyncIteration from None

        async def aclose(self):
            raise OSError("socket close failed")

    monkeypatch.setattr(obs, "bybit_book_stream", lambda symbols, *, max_seconds, stats: BadClose())
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"])
    journaled = []

    async def journal(_rt):
        journaled.append(True)

    monkeypatch.setattr(job, "_journal", journal)
    try:
        assert await job(rt) >= 1  # the wall is still stored
        (e,) = await rt.store.book_wall_events()
        assert e["price"] == 62_850.0 and e["reason"] == "withdrawn"
        assert journaled == [True] * 3  # with each of the 2 minute rows, and once more after the failed close
        assert "closing the stream failed" in caplog.text
    finally:
        await rt.aclose()


async def test_bybit_job_ends_the_run_on_an_update_id_gap(state, tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")
    rows = [
        {"kind": "_open", "feed": "book"},
        {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": BTC_BIDS, "asks": BTC_ASKS},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 200, "u": 12, "bids": [], "asks": []},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 400, "u": 13, "bids": [], "asks": []},
    ]
    consumed = []

    async def fake(symbols, *, max_seconds, stats):
        for r in rows:
            consumed.append(r)
            yield r

    monkeypatch.setattr(obs, "bybit_book_stream", fake)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"])
    try:
        assert await job(rt) == 1  # the first minute row only
        assert len(consumed) == 3 and job.resyncs == 1 and not job.books["BTCUSDT"].ready
        assert "book resync (bybit update id 10 -> 12)" in caplog.text
    finally:
        await rt.aclose()


async def test_binance_job_seeds_from_rest_and_survives_a_failed_snapshot(state, tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")
    snap = {
        "lastUpdateId": 100,
        "bids": [[str(p), str(q)] for p, q in [*BTC_BIDS, (62_950.0, 40.0)]],
        "asks": [[str(p), str(q)] for p, q in BTC_ASKS],
    }
    calls = []

    async def depth(symbol, limit=1000):
        calls.append(symbol)
        if len(calls) == 1:
            raise ProviderError("binance_futures", "network", "timed out")
        return Fetched(snap, Evidence(provider="binance_futures", tool="fapi/v1/depth"))

    def diff(ts, first, last, prev, bids=()):
        return {"kind": "depth", "symbol": "BTCUSDT", "ts": ts, "U": first, "u": last, "pu": prev, "bids": list(bids), "asks": []}

    rows = [
        {"kind": "_open", "feed": "depth"},
        {"kind": "_open", "feed": "trades"},
        diff(T0, 90, 95, 89),  # snapshot fetch fails: retried 5 s later
        diff(T0 + 1_000, 96, 99, 95),  # too early to retry: nothing applied
        diff(T0 + 5_000, 99, 101, 99),  # seeded (L = 100): U <= 100 <= u -> applied
        {"kind": "trade", "symbol": "BTCUSDT", "ts": T0 + 5_100, "price": 62_950.0, "qty": 30.0, "side": "sell"},
        diff(T0 + 6_000, 102, 103, 101, bids=[(62_950.0, 0.0)]),
        diff(T0 + 8_000, 105, 106, 104),  # pu != 103: resync
        diff(T0 + 9_000, 107, 108, 106),  # 4 s after the last fetch: no new one yet
        diff(T0 + 10_000, 109, 110, 108),  # re-seeded (L = 100 again): first event U > L -> gap again
        {"kind": "trade", "symbol": "BTCUSDT", "ts": T0 + 10_500, "price": 1.0, "qty": 1.0, "side": "buy"},  # grace over
    ]
    _fake_stream(monkeypatch, "binance_book_stream", rows)
    rt = await _rt(state, tmp_path)
    monkeypatch.setattr(rt.binance_futures, "depth", depth)
    job = BookWallsJob("binance", ["BTCUSDT"])
    try:
        await job(rt)
        assert calls == ["BTCUSDT"] * 3 and "depth snapshot failed" in caplog.text and job.resyncs == 2
        (e,) = await rt.store.book_wall_events()
        assert e["venue"] == "binanceusdm" and e["reason"] == "consumed" and e["traded"] == 30.0
        assert "pu=104" in caplog.text
    finally:
        await rt.aclose()


def _diff(ts, first, last, prev, bids=()):
    return {"kind": "depth", "symbol": "BTCUSDT", "ts": ts, "U": first, "u": last, "pu": prev, "bids": list(bids), "asks": []}


def _snap(last_id, extra_bids=()):
    return {
        "lastUpdateId": last_id,
        "bids": [[str(p), str(q)] for p, q in [*BTC_BIDS, *extra_bids]],
        "asks": [[str(p), str(q)] for p, q in BTC_ASKS],
    }


async def test_binance_snapshots_are_spaced_after_a_sequence_break(state, tmp_path, monkeypatch):
    # The REST snapshot is always older than the stream (L < U of every diff): each one ends in a gap. One fetch per
    # SNAPSHOT_RETRY_MS per symbol, not one per 500 ms diff.
    calls = []

    async def depth(symbol, limit=1000):
        calls.append(symbol)
        return Fetched(_snap(50), Evidence(provider="binance_futures", tool="fapi/v1/depth"))

    rows = [{"kind": "_open", "feed": "depth"}] + [_diff(T0 + 500 * i, 1000 + 10 * i, 1009 + 10 * i, 999 + 10 * i) for i in range(41)]
    _fake_stream(monkeypatch, "binance_book_stream", rows)
    rt = await _rt(state, tmp_path)
    monkeypatch.setattr(rt.binance_futures, "depth", depth)
    job = BookWallsJob("binance", ["BTCUSDT"])
    try:
        await job(rt)
        assert len(calls) == 5 and job.resyncs == 5  # at T0, +5 s, +10 s, +15 s, +20 s over 20 s of diffs
    finally:
        await rt.aclose()


async def test_binance_reseed_older_than_the_book_is_discarded(state, tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="tradedesk.collector")
    wall = (62_950.0, 40.0)
    snaps = [_snap(100, [wall]), _snap(150, [wall]), _snap(210, [wall])]
    calls = []

    async def depth(symbol, limit=1000):
        calls.append(symbol)
        return Fetched(snaps[len(calls) - 1], Evidence(provider="binance_futures", tool="fapi/v1/depth"))

    rows = [
        {"kind": "_open", "feed": "depth"},
        _diff(T0, 99, 101, 98),  # seeded (L = 100), applied
        _diff(T0 + 30_000, 102, 200, 101),
        _diff(T0 + 60_000, 201, 210, 200),  # re-seed due: L = 150 < 200 -> discarded, the diff goes on the old book
        _diff(T0 + 120_000, 211, 220, 210),  # re-seed due: L = 210 = the book's last update -> levels refreshed, in sequence
        _diff(T0 + 121_000, 221, 230, 220),
    ]
    _fake_stream(monkeypatch, "binance_book_stream", rows)
    rt = await _rt(state, tmp_path)
    monkeypatch.setattr(rt.binance_futures, "depth", depth)
    job = BookWallsJob("binance", ["BTCUSDT"])
    try:
        await job(rt)
        assert len(calls) == 3 and job.resyncs == 0 and job.stale_snapshots == 1 and job.seq["BTCUSDT"].last == 230
        w = job.trackers["BTCUSDT"].open[("bid", 62_950.0)]
        assert w.open_ms == T0 and w.gaps == 0 and job.books["BTCUSDT"].ready  # the open wall was not marked as a gap
        assert "snapshot 150 older than the book (200)" in caplog.text and await rt.store.book_wall_events() == []
        # item 637 on the Binance diff path: each minute's first applied diff (T0, +60 s, +120 s) is the state time
        assert [(r["ts"] * 1000, r["state_ms"]) for r in await _open_rows(rt)] == [(T0 + d, T0 + d) for d in (0, 60_000, 120_000)]
    finally:
        await rt.aclose()


async def test_job_journals_stream_hours_and_keeps_them_when_the_write_fails(state, tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")
    _fake_stream(monkeypatch, "bybit_book_stream", [])
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"], clock=lambda: 3600.0 * 500_000)
    hour = 3600 * 500_000
    try:
        job.stats.feeds["book"].count("failures", hour + 5)
        real = rt.store.add_book_stream_hours

        async def broken(*_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        rt.store.add_book_stream_hours = broken
        assert await job(rt) == 0
        assert "book stream journal bybit:book not written" in caplog.text and job.stats.feeds["book"].hours[hour]["failures"] == 1
        rt.store.add_book_stream_hours = real
        await job(rt)
        cur = await rt.store.conn.execute("SELECT stream, hour_ts, failures FROM book_stream_hour")
        assert [tuple(r) for r in await cur.fetchall()] == [("bybit:book", hour, 1)]
    finally:
        await rt.aclose()


async def test_job_journals_with_the_minute_rows_so_a_killed_process_keeps_them(state, tmp_path, monkeypatch):
    # Item 534: a restart that ends in SIGKILL runs no finally; the journal must already hold the run up to the last
    # minute row, and the end-of-run write must not count that part again.
    hour = 3600 * 500_000
    now = [hour + 10.0]
    blocked = asyncio.Event()
    release = asyncio.Event()

    async def fake(symbols, *, max_seconds, stats):
        st = stats.feeds["book"]
        st.connected_since = now[0]  # what _ws_consume does on connect
        yield {"kind": "_open", "feed": "book"}
        yield {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": BTC_BIDS, "asks": BTC_ASKS}
        now[0] = hour + 70.0
        st.count("frames", now[0])
        yield {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 11, "bids": [], "asks": [(63_010.0, 2.0)]}
        blocked.set()  # mid-window: the process could be killed here
        await release.wait()
        now[0] = hour + 100.0
        st.close_segment()  # the window ends: _ws_consume's finally

    monkeypatch.setattr(obs, "bybit_book_stream", fake)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"], clock=lambda: now[0])

    async def journal():
        cur = await rt.store.conn.execute("SELECT hour_ts, connected_s, frames FROM book_stream_hour WHERE stream = 'bybit:book'")
        return [tuple(r) for r in await cur.fetchall()]

    run = asyncio.create_task(job(rt))
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        assert len(await rt.store.book_depth_rows()) == 2
        assert await journal() == [(hour, 60.0, 1)]  # before the fix: [] until the window ended
        release.set()
        await asyncio.wait_for(run, 2)
        assert await journal() == [(hour, 90.0, 1)]  # 10 -> 100 s once, not 60 + 90
    finally:
        release.set()
        await asyncio.wait({run}, timeout=2)  # the run's last writes before the store closes
        await rt.aclose()


async def test_job_cancelled_while_journaling_stores_each_wall_once_and_keeps_the_tallies(state, tmp_path, monkeypatch):
    # Scheduler.stop() cancels the run; if that lands in the journal write after a minute row, finally must not insert
    # the same walls again (book_wall_event has no unique key) and the taken tallies must still reach the journal.
    hour = 3600 * 500_000
    now = [hour + 10.0]
    wall = (62_850.0, 40.0)

    async def fake(symbols, *, max_seconds, stats):
        stats.feeds["book"].connected_since = now[0]  # what _ws_consume does on connect
        yield {"kind": "_open", "feed": "book"}
        yield {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": [*BTC_BIDS, wall], "asks": BTC_ASKS}
        yield {"kind": "trade", "symbol": "BTCUSDT", "ts": T0 + 100, "price": 62_850.0, "qty": 2.0, "side": "sell"}
        yield {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 7_000, "u": 11, "bids": [(62_850.0, 0.0)], "asks": []}
        now[0] = hour + 70.0
        yield {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 12, "bids": [], "asks": [(63_010.0, 2.0)]}
        await asyncio.Event().wait()  # not reached: the run is cancelled in the journal write above

    monkeypatch.setattr(obs, "bybit_book_stream", fake)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"], clock=lambda: now[0])
    real = rt.store.add_book_stream_hours
    in_write = asyncio.Event()

    async def hanging_after_the_wall(stream, hours):
        if not in_write.is_set() and await rt.store.book_wall_events():  # the journal write that follows the wall
            in_write.set()
            await asyncio.Event().wait()  # cancelled here
        return await real(stream, hours)

    monkeypatch.setattr(rt.store, "add_book_stream_hours", hanging_after_the_wall)
    run = asyncio.create_task(job(rt))
    try:
        await asyncio.wait_for(in_write.wait(), 2)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
        assert len(await rt.store.book_wall_events()) == 1  # before the fix: 2, finally flushed the buffer again
        cur = await rt.store.conn.execute("SELECT hour_ts, connected_s FROM book_stream_hour WHERE stream = 'bybit:book'")
        assert [tuple(r) for r in await cur.fetchall()] == [(hour, 60.0)]  # put back on cancel, written by finally
    finally:
        run.cancel()
        await asyncio.wait({run}, timeout=2)
        await rt.aclose()


def _wall_then_minute_stream(monkeypatch):
    """Bybit rows: a wall that closes, then the second minute row, so walls and depth go in the same flush."""
    wall = (62_850.0, 40.0)

    async def fake(symbols, *, max_seconds, stats):
        yield {"kind": "_open", "feed": "book"}
        yield {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": [*BTC_BIDS, wall], "asks": BTC_ASKS}
        yield {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 7_000, "u": 11, "bids": [(62_850.0, 0.0)], "asks": []}
        yield {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 12, "bids": [], "asks": [(63_010.0, 2.0)]}
        await asyncio.Event().wait()  # not reached: the depth write above fails or is cancelled

    monkeypatch.setattr(obs, "bybit_book_stream", fake)


async def test_job_cancelled_while_writing_depth_stores_each_wall_once(state, tmp_path, monkeypatch):
    # Item 537: Scheduler.stop() lands in the minute write after the walls of the same flush committed; finally must
    # not insert them again (book_wall_event has no unique key), and it still writes the minute row.
    _wall_then_minute_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"])
    real = rt.store.insert_book_minutes
    in_write = asyncio.Event()

    async def hanging_after_the_wall(rows, walls_open):
        if not in_write.is_set() and await rt.store.book_wall_events():  # the depth write that follows the wall
            in_write.set()
            await asyncio.Event().wait()  # cancelled here
        return await real(rows, walls_open)

    monkeypatch.setattr(rt.store, "insert_book_minutes", hanging_after_the_wall)
    run = asyncio.create_task(job(rt))
    try:
        await asyncio.wait_for(in_write.wait(), 2)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
        assert len(await rt.store.book_wall_events()) == 1  # before the fix: 2, finally flushed the buffer again
        assert [d["ts"] for d in await rt.store.book_depth_rows()] == [T0 // 1000, T0 // 1000 + 60]  # retried by finally
    finally:
        run.cancel()
        await asyncio.wait({run}, timeout=2)
        await rt.aclose()


async def test_job_failing_to_write_depth_stores_each_wall_once(state, tmp_path, monkeypatch):
    # Item 537: a plain error in the minute write after the walls committed: finally retries the minute row only.
    _wall_then_minute_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"])
    real = rt.store.insert_book_minutes
    failed = []

    async def failing_after_the_wall(rows, walls_open):
        if not failed and await rt.store.book_wall_events():
            failed.append(True)
            raise sqlite3.OperationalError("database is locked")
        return await real(rows, walls_open)

    monkeypatch.setattr(rt.store, "insert_book_minutes", failing_after_the_wall)
    try:
        with pytest.raises(sqlite3.OperationalError):
            await job(rt)
        assert failed == [True]
        assert len(await rt.store.book_wall_events()) == 1  # before the fix: 2
        assert [d["ts"] for d in await rt.store.book_depth_rows()] == [T0 // 1000, T0 // 1000 + 60]
    finally:
        await rt.aclose()


async def test_job_failing_to_write_walls_retries_them_once_in_finally(state, tmp_path, monkeypatch):
    # The other side of item 537: walls whose insert did not happen stay buffered, finally writes them exactly once.
    _wall_then_minute_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit", ["BTCUSDT"])
    real = rt.store.insert_book_wall_events
    calls = []

    async def failing_once(rows):
        if rows:
            calls.append(len(rows))
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
        return await real(rows)

    monkeypatch.setattr(rt.store, "insert_book_wall_events", failing_once)
    try:
        with pytest.raises(sqlite3.OperationalError):
            await job(rt)
        assert calls == [1, 1]  # failed in the loop, written by finally
        assert len(await rt.store.book_wall_events()) == 1
    finally:
        await rt.aclose()


# ---------- open-walls snapshot (book_wall_open, item 634) ----------


async def _open_rows(rt) -> list[dict]:
    cur = await rt.store.conn.execute(
        "SELECT venue, symbol, ts, side, price, open_ms, size_open, size_max, size_now, threshold, dist_now, gaps, state_ms"
        " FROM book_wall_open ORDER BY ts, side, price"
    )
    return [dict(r) for r in await cur.fetchall()]


def _two_walls_stream(monkeypatch):
    """Bybit rows: a bid and an ask wall at T0 (minute 1), the bid trimmed and the ask pulled in minute 1, minute 2."""
    bids, asks = [*BTC_BIDS, (62_850.0, 40.0)], [*BTC_ASKS, (63_100.0, 30.0)]
    rows = [
        {"kind": "_open", "feed": "book"},
        {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": bids, "asks": asks},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 20_000, "u": 11, "bids": [(62_850.0, 18.0)], "asks": []},  # 18 >= 12.5: open
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 30_000, "u": 12, "bids": [], "asks": [(63_100.0, 0.0)]},  # closed
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 13, "bids": [], "asks": [(63_010.0, 2.0)]},
    ]
    _fake_stream(monkeypatch, "bybit_book_stream", rows)


def test_open_wall_rows_read_the_tracker_and_the_book():
    t, book = _tracker(), _book(extra_bids=[(99.05, 20.0)], extra_asks=[(101.05, 30.0)])
    _, row = t.on_book(T0, book)
    rows = open_wall_rows(t, book, row["ts"], T0)
    assert [(r["side"], r["price"], r["open_ms"], r["size_now"]) for r in rows] == [("bid", 99.05, T0, 20.0), ("ask", 101.05, T0, 30.0)]
    assert all(r["state_ms"] == T0 for r in rows) and open_wall_rows(t, book, row["ts"])[0]["state_ms"] is None
    assert all(r["ts"] == T0 // 1000 and r["venue"] == "bybit" and r["symbol"] == "BTCUSDT" for r in rows)
    assert rows[0]["dist_now"] == pytest.approx(0.0095) and rows[0]["threshold"] == 10.0 and rows[0]["gaps"] == 0
    assert len(rows) == row["walls_bid"] + row["walls_ask"]


async def test_job_snapshots_the_open_walls_with_each_minute_row(state, tmp_path, monkeypatch):
    _two_walls_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    try:
        assert await BookWallsJob("bybit", ["BTCUSDT"])(rt) == 3  # 1 wall + 2 minute rows; snapshot rows not counted
        m1, m2 = T0 // 1000, T0 // 1000 + 60
        got = await _open_rows(rt)
        assert [(r["ts"], r["side"], r["price"], r["open_ms"], r["size_now"]) for r in got] == [
            (m1, "ask", 63_100.0, T0, 30.0),
            (m1, "bid", 62_850.0, T0, 40.0),
            (m2, "bid", 62_850.0, T0, 18.0),  # trimmed but open; the pulled ask is not in minute 2
        ]
        # item 637: the venue time of the book state each minute row was read at (minute 2: the delta at T0 + 61 s)
        assert [r["state_ms"] for r in got] == [T0, T0, T0 + 61_000]
        bid2 = got[2]
        assert (bid2["venue"], bid2["symbol"], bid2["threshold"]) == ("bybit", "BTCUSDT", 25.0)
        assert (bid2["size_open"], bid2["size_max"]) == (40.0, 40.0)
        mid2 = (63_000.0 + 63_010.0) / 2
        assert bid2["dist_now"] == pytest.approx((mid2 - 62_850.0) / mid2)
        depth = {d["ts"]: d["walls_bid"] + d["walls_ask"] for d in await rt.store.book_depth_rows()}
        assert depth == {m1: 2, m2: 1}  # the counts of the same book state
        (e,) = await rt.store.book_wall_events()
        assert e["side"] == "ask" and e["price"] == 63_100.0
    finally:
        await rt.aclose()


async def _break_snapshots(store: Store) -> None:
    """Make every book_wall_open insert fail inside the minute transaction (a real statement error, the table stays)."""
    await store.conn.execute("CREATE TRIGGER break_open BEFORE INSERT ON book_wall_open BEGIN SELECT RAISE(ABORT, 'snapshot broken'); END")
    await store.conn.commit()


async def test_snapshot_write_failure_keeps_walls_and_minute_rows_and_fails_the_run(state, tmp_path, monkeypatch, caplog):
    # The snapshot statement fails inside the transaction that also writes the minute row: only its savepoint is
    # rolled back, the minute rows and the wall are written.
    caplog.set_level("WARNING", logger="tradedesk.collector")
    _two_walls_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    await _break_snapshots(rt.store)
    real = rt.store.insert_book_minutes
    calls = []

    async def counting(rows, walls_open):
        calls.append(len(walls_open))
        return await real(rows, walls_open)

    monkeypatch.setattr(rt.store, "insert_book_minutes", counting)
    try:
        with pytest.raises(RuntimeError, match=r"book_wall_open\) not written 2 time\(s\).*IntegrityError: snapshot broken"):
            await BookWallsJob("bybit", ["BTCUSDT"])(rt)
        assert calls == [2, 1, 0]  # each minute tried once and dropped; finally has nothing left
        depth = await rt.store.book_depth_rows()
        assert [d["ts"] for d in depth] == [T0 // 1000, T0 // 1000 + 60] and depth[0]["walls_bid"] + depth[0]["walls_ask"] == 2
        assert len(await rt.store.book_wall_events()) == 1 and await _open_rows(rt) == []
        assert "open-walls snapshot of 2 rows not written" in caplog.text
        assert not rt.store.conn.in_transaction  # the savepoint was released and the transaction committed
    finally:
        await rt.aclose()


async def test_snapshot_failure_shows_in_job_health_and_clears_on_the_next_run(state, tmp_path, monkeypatch):
    from tradedesk.collector.scheduler import PeriodicJob, Scheduler  # noqa: PLC0415

    _two_walls_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    await _break_snapshots(rt.store)
    walls = BookWallsJob("bybit", ["BTCUSDT"])
    job = PeriodicJob(name="book_walls:bybit", period_seconds=3600, fn=walls)
    sched = Scheduler(rt, [job])
    try:
        await sched.start()
        for _ in range(100):
            if job.metrics.runs:
                break
            await asyncio.sleep(0.01)
        await sched.stop()
        assert job.metrics.failures == 1 and "snapshot broken" in job.metrics.last_error and "book_wall_open" in job.metrics.last_failure
        await rt.store.conn.execute("DROP TRIGGER break_open")
        await rt.store.conn.commit()
        await walls(rt)  # the next run (no minute row: the same minutes again) starts clean, no error carried over
        assert walls.open_failures == 0 and walls.open_error is None
    finally:
        await sched.stop()
        await rt.aclose()


def _row_open(price: float, ts: int = 120) -> dict:
    return {
        "venue": "bybit", "symbol": "BTCUSDT", "ts": ts, "side": "bid", "price": price, "open_ms": ts * 1000,
        "size_open": 30.0, "size_max": 30.0, "size_now": 30.0, "threshold": 25.0, "dist_now": 0.001, "gaps": 0,
    }  # fmt: skip


def _row_depth(walls_bid: int, ts: int = 120) -> dict:
    return dict.fromkeys(Store.BOOK_DEPTH_COLUMNS, 0.0) | {
        "venue": "bybit", "symbol": "BTCUSDT", "ts": ts, "mid": 100.0, "walls_bid": walls_bid, "walls_ask": 0, "gaps": 0,
    }  # fmt: skip


class _Killed(BaseException):
    """The process dies here (SIGKILL / OOM): nothing after this statement runs."""


async def test_a_kill_between_snapshot_and_minute_row_cannot_mix_two_book_states(tmp_path, monkeypatch):
    # Critic probe 634 (review 2026-12-29, blocker 1): process 1 wrote the snapshot of minute 120 (walls 100, 101) and
    # died before the depth row; process 2 restarted inside that minute with walls 100 and 102. With two commits the
    # probe printed "snapshot rows of minute 120: [100.0, 101.0, 102.0]; depth row walls: 2".
    path = tmp_path / "kill.sqlite"
    p1 = Store(path)
    await p1.init()
    real = p1.conn.executemany
    seen = []

    async def killed_at_the_depth_row(sql, params):
        if "INTO book_depth_minute" in sql:
            # What a restarted process would read at this instant: the snapshot statement has run, nothing is committed.
            with contextlib.closing(sqlite3.connect(path)) as other:
                seen.append(other.execute("SELECT price FROM book_wall_open").fetchall())
            raise _Killed
        return await real(sql, params)

    monkeypatch.setattr(p1.conn, "executemany", killed_at_the_depth_row)
    try:
        with pytest.raises(_Killed):
            await p1.insert_book_minutes([_row_depth(2)], [_row_open(100.0), _row_open(101.0)])
        assert seen == [[]]  # before the fix: [(100.0,), (101.0,)], already committed
    finally:
        await p1.aclose()
    p2 = Store(path)
    await p2.init()
    try:
        assert await p2.insert_book_minutes([_row_depth(2)], [_row_open(100.0), _row_open(102.0)]) == (1, None)
        cur = await p2.conn.execute("SELECT price FROM book_wall_open WHERE ts = 120 ORDER BY price")
        prices = [r[0] for r in await cur.fetchall()]
        (d,) = await p2.book_depth_rows()
        assert prices == [100.0, 102.0] and d["walls_bid"] + d["walls_ask"] == len(prices)
    finally:
        await p2.aclose()


async def test_snapshot_error_that_rolled_back_the_transaction_surfaces_not_the_lost_savepoint(tmp_path, monkeypatch):
    # Review 2026-12-29, finding 6: a failure that rolls back the whole transaction (disk full) also drops the savepoint,
    # so ROLLBACK TO fails with "no such savepoint"; that error hid the real cause from system_health.last_error.
    s = Store(tmp_path / "full.sqlite")
    await s.init()
    real_execute, real_many = s.conn.execute, s.conn.executemany
    disk_full = sqlite3.OperationalError("database or disk is full")

    async def snapshot_fails(sql, params):
        if "INTO book_wall_open" in sql:
            raise disk_full
        return await real_many(sql, params)

    async def savepoint_gone(sql, *args):
        if sql.startswith(("ROLLBACK TO", "RELEASE")):
            raise sqlite3.OperationalError("no such savepoint: book_wall_open")
        return await real_execute(sql, *args)

    monkeypatch.setattr(s.conn, "executemany", snapshot_fails)
    monkeypatch.setattr(s.conn, "execute", savepoint_gone)
    try:
        with pytest.raises(sqlite3.OperationalError, match="disk is full") as info:
            await s.insert_book_minutes([_row_depth(1)], [_row_open(100.0)])
        assert info.value is disk_full and "no such savepoint" in str(info.value.__cause__)
        monkeypatch.setattr(s.conn, "executemany", real_many)
        monkeypatch.setattr(s.conn, "execute", real_execute)
        assert await s.book_depth_rows() == [] and not s.conn.in_transaction  # nothing half-written
    finally:
        await s.aclose()


async def test_snapshot_trigger_rollback_surfaces_its_own_error(tmp_path):
    # The same on a real database: RAISE(ROLLBACK) ends the whole transaction, as a disk-full error does.
    s = Store(tmp_path / "rollback.sqlite")
    await s.init()
    try:
        await s.conn.execute("CREATE TRIGGER gone BEFORE INSERT ON book_wall_open BEGIN SELECT RAISE(ROLLBACK, 'whole tx gone'); END")
        await s.conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="whole tx gone"):
            await s.insert_book_minutes([_row_depth(1)], [_row_open(100.0)])
        assert await s.book_depth_rows() == [] and not s.conn.in_transaction
        assert await s.insert_book_minutes([_row_depth(0, ts=180)], []) == (1, None)  # the next write goes through
    finally:
        await s.aclose()


async def test_job_killed_in_the_minute_write_then_restarted_in_that_minute_keeps_one_state(state, tmp_path, monkeypatch):
    # The same at the job level: the first process dies in the minute write of minute 1, a new one starts inside minute
    # 1 with another wall; minute 1 holds exactly the new state's walls, as many as its depth row counts.
    _two_walls_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    real = rt.store.conn.executemany

    async def killed(sql, params):
        if "INTO book_depth_minute" in sql:
            raise _Killed
        return await real(sql, params)

    try:
        monkeypatch.setattr(rt.store.conn, "executemany", killed)
        with pytest.raises(_Killed):
            await BookWallsJob("bybit", ["BTCUSDT"])(rt)
        monkeypatch.setattr(rt.store.conn, "executemany", real)
        assert await _open_rows(rt) == [] and await rt.store.book_depth_rows() == []
        other = (62_900.0, 50.0)
        _fake_stream(
            monkeypatch,
            "bybit_book_stream",
            [
                {"kind": "_open", "feed": "book"},
                {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0 + 5_000, "u": 1, "bids": [*BTC_BIDS, other], "asks": BTC_ASKS},
            ],
        )
        await BookWallsJob("bybit", ["BTCUSDT"])(rt)  # the restarted process, inside minute 1
        assert [(r["ts"], r["price"], r["open_ms"], r["state_ms"]) for r in await _open_rows(rt)] == [
            (T0 // 1000, 62_900.0, T0 + 5_000, T0 + 5_000)
        ]
        (d,) = await rt.store.book_depth_rows()
        assert d["walls_bid"] + d["walls_ask"] == 1
    finally:
        await rt.aclose()


async def test_snapshot_of_a_minute_stored_before_a_restart_is_not_mixed(state, tmp_path, monkeypatch):
    # A new process inside a stored minute: its depth row keeps the first book state, so the snapshot does too.
    _two_walls_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    try:
        await BookWallsJob("bybit", ["BTCUSDT"])(rt)
        other = (62_900.0, 50.0)
        _fake_stream(
            monkeypatch,
            "bybit_book_stream",
            [
                {"kind": "_open", "feed": "book"},
                {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0 + 65_000, "u": 1, "bids": [*BTC_BIDS, other], "asks": BTC_ASKS},
            ],
        )
        await BookWallsJob("bybit", ["BTCUSDT"])(rt)  # the restarted process: minute 2 again, another wall
        m2 = [r for r in await _open_rows(rt) if r["ts"] == T0 // 1000 + 60]
        assert [(r["price"], r["size_now"]) for r in m2] == [(62_850.0, 18.0)]
    finally:
        await rt.aclose()


async def test_snapshot_cancelled_mid_write_is_written_once_by_finally(state, tmp_path, monkeypatch):
    _wall_then_minute_stream(monkeypatch)
    rt = await _rt(state, tmp_path)
    real = rt.store.insert_book_minutes
    in_write = asyncio.Event()
    calls = []

    async def hanging_once(rows, walls_open):
        calls.append(len(walls_open))
        if not in_write.is_set():
            in_write.set()
            await asyncio.Event().wait()  # cancelled here
        return await real(rows, walls_open)

    monkeypatch.setattr(rt.store, "insert_book_minutes", hanging_once)
    run = asyncio.create_task(BookWallsJob("bybit", ["BTCUSDT"])(rt))
    try:
        await asyncio.wait_for(in_write.wait(), 2)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
        assert calls == [1, 1]  # both buffers kept, written by finally in one transaction
        assert [(r["ts"], r["price"]) for r in await _open_rows(rt)] == [(T0 // 1000, 62_850.0)]
        assert [d["ts"] for d in await rt.store.book_depth_rows()] == [T0 // 1000]
    finally:
        run.cancel()
        await asyncio.wait({run}, timeout=2)
        await rt.aclose()


async def test_migration_50_adds_book_wall_open_to_a_v49_store(tmp_path):
    path = tmp_path / "v49.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")
    for v in sorted(MIGRATIONS):
        if v <= 49:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute("INSERT INTO book_depth_minute (venue, symbol, ts, mid, spread) VALUES ('bybit', 'BTCUSDT', 60, 100.0, 0.001)")
    con.execute("PRAGMA user_version = 49")
    con.commit()
    con.close()
    s = Store(path)
    await s.init()
    try:
        assert await s.version() == SCHEMA_VERSION >= 50
        assert len(await s.book_depth_rows()) == 1  # kept
        row = dict.fromkeys(Store.BOOK_WALL_OPEN_COLUMNS, 1.0) | {"venue": "bybit", "symbol": "BTCUSDT", "side": "bid", "gaps": 0}
        assert await s.insert_book_minutes([], [row | {"ts": 120}, row | {"ts": 120}, row | {"ts": 60}]) == (0, None)
        cur = await s.conn.execute("SELECT ts FROM book_wall_open")
        assert [r[0] for r in await cur.fetchall()] == [120]  # duplicate ignored; minute 60 already had its depth row
        cur = await s.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'book_wall_open'")
        assert "WITHOUT ROWID" in (await cur.fetchone())[0]
    finally:
        await s.aclose()


async def test_migration_51_adds_state_ms_to_book_wall_open_old_rows_null(tmp_path):
    # item 637: a v50 store with snapshot rows gets the column; the old rows keep NULL, new rows carry the state time.
    path = tmp_path / "v50.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")
    for v in sorted(MIGRATIONS):
        if v <= 50:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute(
        "INSERT INTO book_wall_open (venue, symbol, ts, side, price, open_ms, size_open, size_max, size_now, threshold,"
        " dist_now, gaps) VALUES ('bybit', 'BTCUSDT', 60, 'bid', 100.0, 60000, 30.0, 30.0, 30.0, 25.0, 0.001, 0)"
    )
    con.execute("PRAGMA user_version = 50")
    con.commit()
    con.close()
    s = Store(path)
    await s.init()
    try:
        assert await s.version() == SCHEMA_VERSION >= 51
        new = _row_open(100.0, ts=120) | {"state_ms": 120_000 + 12_345}
        assert await s.insert_book_minutes([_row_depth(1, ts=120)], [new, _row_open(101.0, ts=120)]) == (1, None)
        cur = await s.conn.execute("SELECT ts, price, state_ms FROM book_wall_open ORDER BY ts, price")
        assert [tuple(r) for r in await cur.fetchall()] == [(60, 100.0, None), (120, 100.0, 132_345), (120, 101.0, None)]
        cur = await s.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'book_wall_open'")
        assert "WITHOUT ROWID" in (await cur.fetchone())[0]
    finally:
        await s.aclose()


async def test_open_walls_retention_is_off_by_default_and_prunes_by_ts_when_set(state, tmp_path, monkeypatch):
    # item 635: TRADEDESK_RETENTION_BOOK_WALL_OPEN_DAYS, 0 = never pruned; old rows go, fresh rows and depth rows stay.
    assert Settings().retention_book_wall_open_days == 0 and allowed("TRADEDESK_RETENTION_BOOK_WALL_OPEN_DAYS")
    monkeypatch.setenv("TRADEDESK_RETENTION_BOOK_WALL_OPEN_DAYS", "30")
    assert Settings.from_env().retention_book_wall_open_days == 30
    now = T0 // 1000  # _rt pins rt.now to T0
    old, edge, fresh = now - 31 * 86_400 - 60, now - 30 * 86_400, now - 60  # edge: exactly at the cutoff, kept (ts < cutoff goes)
    base = dict.fromkeys(Store.BOOK_WALL_OPEN_COLUMNS, 1.0) | {"venue": "bybit", "symbol": "BTCUSDT", "side": "bid", "gaps": 0}
    for days, left in ((0, [old, edge, fresh]), (30, [edge, fresh])):
        sub = tmp_path / f"d{days}"
        sub.mkdir()
        rt = await _rt(state, sub, retention_book_wall_open_days=days)
        try:
            depth = {"venue": "bybit", "symbol": "BTCUSDT", "ts": old, "mid": 100.0, "spread": 0.001}
            assert await rt.store.insert_book_minutes([], [base | {"ts": ts} for ts in (old, edge, fresh)]) == (0, None)
            assert await rt.store.insert_book_minutes([depth], []) == (1, None)
            deleted = await _retention_sweep(rt)
            assert sorted({r["ts"] for r in await _open_rows(rt)}) == left
            assert deleted == 3 - len(left)
            assert [d["ts"] for d in await rt.store.book_depth_rows()] == [old]  # depth rows are not pruned
        finally:
            await rt.aclose()


async def test_job_run_fails_when_the_book_stream_is_down(state, tmp_path, monkeypatch):
    async def down(symbols, *, max_seconds, stats):
        raise TimeoutError("timed out during opening handshake")
        yield  # pragma: no cover

    monkeypatch.setattr(obs, "binance_book_stream", down)
    rt = await _rt(state, tmp_path)
    try:
        with pytest.raises(TimeoutError):
            await BookWallsJob("binance", ["ETHUSDT"])(rt)
    finally:
        await rt.aclose()


def test_job_is_off_by_default_and_switches_are_allow_listed(monkeypatch):
    s = Settings()
    assert s.collect_book_walls_enabled is False
    assert s.collect_book_walls_venues == "binance,bybit,binance_spot,coinbase,okx_spot,bybit_spot"
    for name in ("ENABLED", "VENUES", "SYMBOLS", "WINDOW_SECONDS", "RESTART_SECONDS"):
        assert allowed(f"TRADEDESK_COLLECT_BOOK_WALLS_{name}")
    monkeypatch.setenv("TRADEDESK_COLLECT_BOOK_WALLS_ENABLED", "1")
    monkeypatch.setenv("TRADEDESK_COLLECT_BOOK_WALLS_VENUES", "bybit")
    env = Settings.from_env()
    assert env.collect_book_walls_enabled and env.collect_book_walls_venues == "bybit"
    base = dataclasses.replace(Settings(), collector_enabled=True)
    off = build_default_scheduler(SimpleNamespace(settings=base, store=object()))
    assert not any(j.name.startswith("book_walls") for j in off.jobs)
    rt = SimpleNamespace(settings=dataclasses.replace(base, collect_book_walls_enabled=True), store=object())
    jobs = [j for j in build_default_scheduler(rt).jobs if j.name.startswith("book_walls")]
    assert [j.name for j in jobs][:2] == ["book_walls:binance", "book_walls:bybit"]  # + spot: test_book_walls_spot.py
    assert all(isinstance(j.metrics.stream, obs.StreamGroup) and j.metrics.stream is j.fn.stats for j in jobs)
    assert all(j.period_seconds == 2 for j in jobs)
    assert set(jobs[0].metrics.stream.as_dict()) == {"depth", "trades"} and set(jobs[1].metrics.stream.as_dict()) == {"book"}
