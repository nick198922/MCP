"""Order-book walls collector, OKX spot and Bybit spot (IDEA-20261219-savage-system item 17: our own aggregated spot
depth): parsers and the OKX sequence check on live samples (tests/fixtures/book_walls_spot2_live_2026-12-30.json), the
stream plumbing with fake sockets, and the two jobs with fake streams. No network."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import tradedesk.providers.liquidations as liq
import tradedesk.providers.orderbook_stream as obs
from test_book_walls import BTC_ASKS, BTC_BIDS, T0, _drain, _rt
from test_book_walls_spot import _fake_stream, _RecConnect
from tradedesk.analytics import book_walls as bw
from tradedesk.collector.bad_rows import count_bad_rows
from tradedesk.collector.book_walls import VENUE_ID, BookWallsJob
from tradedesk.collector.scheduler import build_default_scheduler
from tradedesk.config import Settings
from tradedesk.providers.liquidations import StreamStats

FX = json.loads((Path(__file__).parent / "fixtures" / "book_walls_spot2_live_2026-12-30.json").read_text())
OKX = FX["okx"]
BYB = FX["bybit_spot"]


def _copy(x):
    return json.loads(json.dumps(x))


# ---------- names ----------


def test_okx_instruments_minimums_and_venue_ids():
    assert obs.okx_inst("BTCUSDT") == "BTC-USDT" and obs.okx_inst("eth-usdt") == "ETH-USDT"
    assert bw.min_qty_for("BTC-USDT") == bw.MIN_QTY["BTC"] and bw.min_qty_for("ETH-USDT") == bw.MIN_QTY["ETH"]
    assert bw.min_qty_for("BTC-USD") == bw.MIN_QTY["BTC"] and bw.min_qty_for("SOL-USDT") is None
    assert VENUE_ID["okx_spot"] == "okx" and VENUE_ID["bybit_spot"] == "bybit_spot"
    assert len(set(VENUE_ID.values())) == len(VENUE_ID)  # (venue, symbol, ts) keys never collide across jobs


# ---------- parsers on the live samples ----------


def test_parse_okx_live():
    (snap,) = obs.parse_okx(OKX["books:snapshot"])
    assert (snap["kind"], snap["symbol"], snap["ts"], snap["u"]) == ("snapshot", "BTC-USDT", 1798653386103, None)
    assert snap["bids"][0] == (48445.5, 0.00258007) and snap["asks"][0] == (48445.6, 0.21961267) and len(snap["asks"]) == 5
    (upd,) = obs.parse_okx(OKX["books:update"])
    assert upd["kind"] == "delta" and upd["asks"][0] == (48445.6, 0.0) and upd["bids"][0] == (48446.9, 0.31300091)
    (buy,) = obs.parse_okx(OKX["trades:buy"])
    assert buy == {"kind": "trade", "symbol": "ETH-USDT", "ts": 1798653386184, "price": 1558.97, "qty": 0.011674, "side": "buy"}
    assert obs.parse_okx(OKX["trades:sell"])[0]["side"] == "sell"  # OKX side = the taker's
    assert obs.parse_okx(OKX["subscribe"]) == [] and obs.parse_okx("pong") == []
    assert obs.parse_okx({"arg": {"channel": "tickers", "instId": "BTC-USDT"}, "data": [{}]}) == []


def test_parse_okx_drops_and_counts_malformed_messages():
    short_level = _copy(OKX["books:update"])
    short_level["data"][0]["bids"][0] = ["48446.9"]
    neg = _copy(OKX["books:snapshot"])
    neg["data"][0]["asks"][0][1] = "-1"
    bad_action = _copy(OKX["books:update"])
    bad_action["action"] = "partial"
    bad_trade = _copy(OKX["trades:buy"])
    bad_trade["data"][0]["side"] = "hold"
    no_data = {"arg": {"channel": "books", "instId": "BTC-USDT"}, "action": "update"}
    with count_bad_rows() as n:
        for m in (short_level, neg, bad_action, bad_trade, no_data):
            assert obs.parse_okx(m) == []
    assert n.n == 5


def test_parse_bybit_spot_live():
    (snap,) = obs.parse_bybit(BYB["orderbook:snapshot"])
    assert (snap["kind"], snap["symbol"], snap["u"], snap["ts"]) == ("snapshot", "BTCUSDT", 2790809, 1798653384571)  # cts
    assert snap["bids"][0] == (48445.6, 0.382613) and snap["asks"][0] == (48445.7, 0.871427)
    (delta,) = obs.parse_bybit(BYB["orderbook:delta"])
    assert delta["kind"] == "delta" and delta["u"] == snap["u"] + 1 and (48426.2, 0.0) in delta["bids"]
    (t,) = obs.parse_bybit(BYB["publicTrade"])
    assert t == {"kind": "trade", "symbol": "ETHUSDT", "ts": 1798653386184, "price": 1559.02, "qty": 0.01425, "side": "buy"}
    assert obs.parse_bybit(BYB["subscribe"]) == []


def test_okx_book_sequence_on_live_ids():
    seq = obs.OkxBookSequence()
    snap, upd, upd2 = OKX["books:snapshot"], OKX["books:update"], OKX["books:update2"]
    assert [seq(m) for m in (OKX["subscribe"], snap, upd, upd2, OKX["trades:buy"], "pong")] == [None] * 6
    err = seq(upd)  # prevSeqId 88549591850 again: an update was replayed or missed
    assert err == "okx books BTC-USDT prevSeqId 88549591850 after seqId 88549592423"
    assert seq(upd2) is not None  # the instrument waits for a snapshot
    assert seq(snap) is None and seq(upd) is None  # a snapshot starts it over
    quiet = _copy(upd2)
    quiet["data"][0]["seqId"] = quiet["data"][0]["prevSeqId"] = 88549592252  # unchanged book: prevSeqId = seqId
    assert seq(quiet) is None
    other = _copy(upd)
    other["arg"]["instId"] = "ETH-USDT"
    assert seq(other).startswith("okx books ETH-USDT prevSeqId")  # no snapshot of ETH yet
    assert seq({"event": "error", "code": "60018", "msg": "channel doesn't exist"}) == "okx error 60018: channel doesn't exist"


def _broken_books():
    """``books`` messages that ``parse_okx`` rejects, one per way to break them."""
    upd = OKX["books:update"]
    out = {}
    for name, edit in {
        "size_x": lambda m: m["data"][0]["bids"][0].__setitem__(1, "x"),
        "short_level": lambda m: m["data"][0]["asks"].__setitem__(0, ["48445.6"]),
        "asks_not_list": lambda m: m["data"][0].__setitem__("asks", "x"),
        "no_action": lambda m: m.pop("action"),
        "bad_action": lambda m: m.__setitem__("action", "partial"),
        "no_seq": lambda m: m["data"][0].pop("seqId"),
        "seq_str": lambda m: m["data"][0].__setitem__("seqId", "88549592423"),
        "prev_bool": lambda m: m["data"][0].__setitem__("prevSeqId", True),
        "bad_ts": lambda m: m["data"][0].__setitem__("ts", "soon"),
        "no_ts": lambda m: m["data"][0].pop("ts"),
        "entry_not_dict": lambda m: m["data"].__setitem__(0, "x"),
        "data_not_list": lambda m: m.__setitem__("data", {"x": 1}),
        "no_inst": lambda m: m["arg"].pop("instId"),
    }.items():
        m = _copy(upd)
        edit(m)
        out[name] = m
    return out


@pytest.mark.parametrize("name", list(_broken_books()))
def test_okx_book_sequence_breaks_on_a_message_the_parser_rejects(name):
    """Review 30.12, finding 1: a dropped update used to advance ``last``, so the next update chained and the book
    lived without that diff (a phantom level, a false wall) until the end of the run."""
    msg = _broken_books()[name]
    with count_bad_rows() as n:
        assert obs.parse_okx(msg) == [] and n.n >= 1  # the parser rejects it ...
    seq = obs.OkxBookSequence()
    assert seq(OKX["books:snapshot"]) is None
    err = seq(msg)  # a broken copy of the update that chains to this snapshot
    assert err is not None and err.startswith("okx books ") and "malformed" in err  # ... so the stream resyncs
    assert seq.last == {} and seq(OKX["books:update2"]) is not None  # and nothing chains until a snapshot


def test_okx_book_sequence_lets_through_what_the_parser_accepts_or_ignores():
    seq = obs.OkxBookSequence()
    empty = {"arg": {"channel": "books", "instId": "BTC-USDT"}, "action": "update", "data": []}
    with count_bad_rows() as n:
        assert obs.parse_okx(empty) == [] and n.n == 0
    assert seq(empty) is None and seq(OKX["subscribe"]) is None  # a subscribe ack (has "event", no "data")
    assert seq({"arg": {"channel": "books", "instId": "BTC-USDT"}, "event": "subscribe"}) is None


# ---------- stream plumbing (fake sockets, no network) ----------


def _seq_msg(msg, seq, prev):
    m = _copy(msg)
    m["data"][0]["seqId"], m["data"][0]["prevSeqId"] = seq, prev
    return m


async def test_okx_sequence_gap_drops_the_connection_and_resubscribes():
    snap, upd = OKX["books:snapshot"], OKX["books:update"]
    first = [_seq_msg(snap, 10, -1), _seq_msg(upd, 11, 10), _seq_msg(upd, 13, 12), _seq_msg(upd, 14, 13)]
    fake = _RecConnect([first, [_seq_msg(snap, 20, -1)]])
    sub = {"op": "subscribe", "args": [{"channel": "books", "instId": "BTC-USDT"}]}
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(
            "wss://okx",
            sub,
            obs.parse_okx,
            max_seconds=0.3,
            stats=st,
            error_of=obs.OkxBookSequence(),
            connect=fake,
            backoff_base=0.01,
            lifecycle="book",
            label="book okx_spot:book",
        )  # fmt: skip
    )
    assert [r["kind"] for r in rows] == ["_open", "snapshot", "delta", "_drop", "_open", "snapshot"]
    assert "prevSeqId 12 after seqId 11" in rows[3]["error"] and st.failures == 1 and st.reconnects == 1
    assert fake.sent == [sub, sub]


async def test_okx_malformed_update_drops_the_connection_and_resyncs():
    snap, upd = OKX["books:snapshot"], OKX["books:update"]
    bad = _seq_msg(upd, 12, 11)
    bad["data"][0]["bids"][0][1] = "x"  # the parser drops it; the diff is lost
    first = [_seq_msg(snap, 10, -1), _seq_msg(upd, 11, 10), bad, _seq_msg(upd, 13, 12)]
    fake = _RecConnect([first, [_seq_msg(snap, 20, -1), _seq_msg(upd, 21, 20)]])
    sub = {"op": "subscribe", "args": [{"channel": "books", "instId": "BTC-USDT"}]}
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(
            "wss://okx",
            sub,
            obs.parse_okx,
            max_seconds=0.3,
            stats=st,
            error_of=obs.OkxBookSequence(),
            connect=fake,
            backoff_base=0.01,
            lifecycle="book",
            label="book okx_spot:book",
        )  # fmt: skip
    )
    # seqId 13 chains to the dropped 12 but is never applied: the book restarts from the new snapshot
    assert [r["kind"] for r in rows] == ["_open", "snapshot", "delta", "_drop", "_open", "snapshot", "delta"]
    assert "okx books BTC-USDT malformed" in rows[3]["error"] and st.failures == 1 and st.reconnects == 1


async def test_new_spot_streams_subscribe_and_name_their_feeds(monkeypatch):
    seen = []

    async def fake(url, subscribe, parser, **kw):
        seen.append((url, subscribe, parser, kw))
        yield {"kind": "_open", "feed": kw["lifecycle"]}

    monkeypatch.setattr(liq, "_ws_consume", fake)
    g = obs.StreamGroup()
    await _drain(obs.okx_book_stream(["BTC-USDT", "ETH-USDT"], max_seconds=1, stats=g))
    url, sub, parser, kw = seen.pop()
    assert url == "wss://ws.okx.com:443/ws/v5/public" and parser is obs.parse_okx and kw["label"] == "book okx_spot:book"
    assert sub == {"op": "subscribe", "args": [
        {"channel": "books", "instId": "BTC-USDT"}, {"channel": "books", "instId": "ETH-USDT"},
        {"channel": "trades", "instId": "BTC-USDT"}, {"channel": "trades", "instId": "ETH-USDT"},
    ]}  # fmt: skip
    assert kw["heartbeat"] == "ping" and isinstance(kw["error_of"], obs.OkxBookSequence) and "max_size" not in kw
    await _drain(obs.bybit_spot_book_stream(["BTCUSDT"], max_seconds=1, stats=g))
    url, sub, parser, kw = seen.pop()
    assert url == "wss://stream.bybit.com/v5/public/spot" and parser is obs.parse_bybit and kw["label"] == "book bybit_spot:book"
    assert sub == {"op": "subscribe", "args": ["orderbook.1000.BTCUSDT", "publicTrade.BTCUSDT"]}
    await _drain(obs.bybit_book_stream(["BTCUSDT"], max_seconds=1, stats=g))  # linear unchanged
    url, _, _, kw = seen.pop()
    assert url == "wss://stream.bybit.com/v5/public/linear" and kw["label"] == "book bybit:book"
    assert set(g.feeds) == {"book"}


# ---------- collector jobs (fake streams) ----------


async def test_okx_job_stores_a_wall_and_depth_rows(state, tmp_path, monkeypatch):
    wall = (62_850.0, 40.0)  # 0.25 % below the mid 63005
    snap = {"kind": "snapshot", "symbol": "BTC-USDT", "ts": T0, "u": None, "bids": [*BTC_BIDS, wall], "asks": BTC_ASKS}
    rows = [
        {"kind": "_open", "feed": "book"},
        snap,
        {"kind": "trade", "symbol": "BTC-USDT", "ts": T0 + 100, "price": 62_850.0, "qty": 25.0, "side": "sell"},
        {"kind": "delta", "symbol": "BTC-USDT", "ts": T0 + 7_000, "u": None, "bids": [(62_850.0, 0.0)], "asks": []},
        {"kind": "delta", "symbol": "BTC-USDT", "ts": T0 + 61_000, "u": None, "bids": [], "asks": [(63_010.0, 2.0)]},
    ]
    _fake_stream(monkeypatch, "okx_book_stream", rows)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("okx_spot", ["BTCUSDT", "ETHUSDT", "DOGEUSDT"])
    assert job.symbols == ["BTC-USDT", "ETH-USDT"]  # instruments; no coin minimum for DOGE
    book = job.books["BTC-USDT"]
    assert (book.bounded, book.depth) == (False, obs.OKX_BOOK_DEPTH)  # OKX keeps its own top 400
    try:
        assert await job(rt) == 3  # 1 wall + 2 minute rows
        (e,) = await rt.store.book_wall_events()
        assert (e["venue"], e["symbol"], e["reason"], e["traded"]) == ("okx", "BTC-USDT", "consumed", 25.0)
        depth = await rt.store.book_depth_rows()
        assert [(d["venue"], d["symbol"], d["ts"]) for d in depth] == [
            ("okx", "BTC-USDT", T0 // 1000),
            ("okx", "BTC-USDT", T0 // 1000 + 60),
        ]
        assert depth[0]["bid_view"] == pytest.approx((63_005 - 62_710) / 63_005) and job.resyncs == 0
    finally:
        await rt.aclose()


async def test_bybit_spot_job_writes_its_own_venue_and_restarts_on_a_break(state, tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")
    rows = [
        {"kind": "_open", "feed": "book"},
        {"kind": "snapshot", "symbol": "BTCUSDT", "ts": T0, "u": 10, "bids": BTC_BIDS, "asks": BTC_ASKS},
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 1_000, "u": 12, "bids": [], "asks": []},  # u 11 missed
        {"kind": "delta", "symbol": "BTCUSDT", "ts": T0 + 61_000, "u": 13, "bids": [], "asks": []},  # not reached
    ]
    _fake_stream(monkeypatch, "bybit_spot_book_stream", rows)
    rt = await _rt(state, tmp_path)
    job = BookWallsJob("bybit_spot", ["BTCUSDT"])
    assert (job.books["BTCUSDT"].bounded, job.books["BTCUSDT"].depth) == (False, obs.BYBIT_BOOK_DEPTH)
    try:
        assert await job(rt) == 1  # the snapshot's minute row; the run ends at the break
        (d,) = await rt.store.book_depth_rows()
        assert (d["venue"], d["symbol"]) == ("bybit_spot", "BTCUSDT") and job.resyncs == 1 and job.restart
        assert "book walls bybit_spot BTCUSDT: book resync" in caplog.text
    finally:
        await rt.aclose()


@pytest.mark.parametrize(("venue", "stream"), [("okx_spot", "okx_book_stream"), ("bybit_spot", "bybit_spot_book_stream")])
async def test_new_spot_job_run_fails_when_its_stream_is_down(state, tmp_path, monkeypatch, venue, stream):
    async def down(symbols, *, max_seconds, stats):
        raise TimeoutError("timed out during opening handshake")
        yield  # pragma: no cover

    monkeypatch.setattr(obs, stream, down)
    rt = await _rt(state, tmp_path)
    try:
        with pytest.raises(TimeoutError):  # the scheduler counts a failed run; no tool is involved
            await BookWallsJob(venue, ["BTCUSDT"])(rt)
        assert await rt.store.book_depth_rows() == []
    finally:
        await rt.aclose()


def test_all_six_venues_by_default_still_off():
    s = Settings()
    assert s.collect_book_walls_enabled is False
    assert s.collect_book_walls_venues == "binance,bybit,binance_spot,coinbase,okx_spot,bybit_spot"
    base = dataclasses.replace(Settings(), collector_enabled=True)
    rt = SimpleNamespace(settings=dataclasses.replace(base, collect_book_walls_enabled=True), store=object())
    jobs = [j for j in build_default_scheduler(rt).jobs if j.name.startswith("book_walls")]
    assert [j.name for j in jobs][-2:] == ["book_walls:okx_spot", "book_walls:bybit_spot"]
    assert [set(j.metrics.stream.as_dict()) for j in jobs[-2:]] == [{"book"}, {"book"}]
    # the common coin minimum on both (not calibrated per venue)
    assert {sym: t.min_qty for sym, t in jobs[-2].fn.trackers.items()} == {"BTC-USDT": 25.0, "ETH-USDT": 750.0}
    assert {sym: t.min_qty for sym, t in jobs[-1].fn.trackers.items()} == {"BTCUSDT": 25.0, "ETHUSDT": 750.0}
