"""Binance COIN-M liquidations on the USD-M !forceOrder@arr stream (found live 2026-12-05).

Their q / l / z are contracts of a fixed USD face value (BTC 100, others 10); the parser used to store
notional = contracts x price. Fixed in the parser (exchangeInfo sizes) and corrected at read time for stored rows.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import ccxt
import pytest
from mcp import Client

import tradedesk.providers.liquidations as liq
from conftest import NOW, FakeEx, make_transports
from tradedesk.analytics.liquidation_rows import (
    BINANCE_COINM_CONTRACT_USD,
    binance_coinm_base,
    binance_coinm_note,
    correct_binance_coinm,
)
from tradedesk.collector import scheduler as sched_mod
from tradedesk.config import Settings
from tradedesk.providers.liquidations import binance_coinm_contract_sizes, parse_binance_force_order
from tradedesk.runtime import Runtime
from tradedesk.server import build_server

FIX = Path(__file__).parent / "fixtures"
INFO = json.loads((FIX / "binance_coinm_exchange_info_2026-12-05.json").read_text())
CAPTURE = json.loads((FIX / "binance_force_order_coinm_2026-12-05.json").read_text())
SIZES = binance_coinm_contract_sizes(INFO)


async def _call(server, name, **args):
    async with Client(server) as c:
        res = await c.call_tool(name, args)
    data = res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)
    return data["result"] if set(data) == {"result"} else data


# ---------- contract sizes (live exchangeInfo) ----------


def test_contract_sizes_from_live_exchange_info():
    assert len(SIZES) == 30
    assert SIZES["BTCUSD_PERP"] == SIZES["BTCUSD_261225"] == SIZES["BTCUSD_270326"] == 100.0
    assert SIZES["ETHUSD_PERP"] == SIZES["TRXUSD_PERP"] == SIZES["XRPUSD_270326"] == 10.0
    # The static table used for stored rows agrees with exchangeInfo for every listed symbol.
    for sym, size in SIZES.items():
        base = binance_coinm_base(sym)
        assert base is not None and BINANCE_COINM_CONTRACT_USD[base] == size, sym
    assert {binance_coinm_base(s) for s in SIZES} == set(BINANCE_COINM_CONTRACT_USD)


def test_contract_sizes_skip_bad_rows():
    assert binance_coinm_contract_sizes(None) == {} and binance_coinm_contract_sizes({"symbols": "x"}) == {}
    rows = [
        {"symbol": "AUSD_PERP", "quoteAsset": "USD", "contractSize": 10},
        {"symbol": "BUSD_PERP", "quoteAsset": "USDT", "contractSize": 10},  # not quoted in USD
        {"symbol": "CUSD_PERP", "quoteAsset": "USD", "contractSize": 0},
        {"symbol": "DUSD_PERP", "quoteAsset": "USD", "contractSize": True},  # JSON true is not 1 USD
        {"symbol": "EUSD_PERP", "quoteAsset": "USD", "contractSize": "inf"},
        {"symbol": None, "quoteAsset": "USD", "contractSize": 10},
        "junk",
    ]
    assert binance_coinm_contract_sizes({"symbols": rows}) == {"AUSD_PERP": 10.0}


def test_coinm_symbol_pattern_leaves_linear_symbols_alone():
    assert binance_coinm_base("BTCUSD_PERP") == "BTC" and binance_coinm_base("ETHUSD_261225") == "ETH"
    assert binance_coinm_base("1000SHIBUSD_PERP") == "1000SHIB"
    # USD-M: dated linear contracts, pairs quoted in USD1 / U, BTC-quoted pairs (all seen in the live table).
    for sym in ("BTCUSDT", "BTCUSDT_261225", "ETHUSDT_270326", "BTCUSD1", "BTCU", "ETHBTC", "BTCUSDC", "", None, 5):
        assert binance_coinm_base(sym) is None, sym


# ---------- parser on the live capture ----------


def _coinm_events() -> list[dict]:
    return copy.deepcopy(CAPTURE["coinm"])


def test_parse_live_coinm_converts_contracts_to_coins_and_usd():
    events = _coinm_events()
    rows = [parse_binance_force_order(e, SIZES) for e in events]
    assert all(r is not None for r in rows)
    for ev, row in zip(events, rows, strict=True):
        o = ev["o"]
        usd = float(o["z"]) * SIZES[o["s"]]
        assert row["notional_usd"] == pytest.approx(usd) and row["qty"] == pytest.approx(usd / float(o["ap"]))
        assert row["qty_src"] == "z:coinm" and row["price"] == pytest.approx(float(o["ap"])) and row["venue"] == "binanceusdm"
    big = rows[2]  # BTCUSD_PERP SELL z=1878 (l=355) at 44102.6
    assert big["symbol"] == "BTCUSD_PERP" and big["notional_usd"] == pytest.approx(187_800.0)
    assert big["qty"] == pytest.approx(187_800.0 / 44102.6)  # ~4.26 BTC; the old parse stored 1878 "BTC", $82.8M
    trx = rows[3]  # TRXUSD_PERP z=17 at 0.25416: the old parse gave $4.3, the true size is $170
    assert trx["notional_usd"] == pytest.approx(170.0)
    # q fallback (FILLED without z) is marked too.
    no_z = events[2]
    del no_z["o"]["z"]
    assert parse_binance_force_order(no_z, SIZES)["qty_src"] == "q:coinm"


def test_parse_coinm_without_exchange_info_takes_the_static_table():
    # Item 558: with no exchangeInfo sizes at all the static table by base converts them (557 dropped every one).
    for ev in _coinm_events():
        assert parse_binance_force_order(ev) == parse_binance_force_order(ev, SIZES)
        assert parse_binance_force_order(ev, {"BTCUSDT": 1.0}) == parse_binance_force_order(ev, SIZES)
    ev = _coinm_events()[2]
    ev["o"]["s"] = "BTCUSD_270924"  # a dated contract listed after the last exchangeInfo read: base BTC, 100 USD
    assert parse_binance_force_order(ev, SIZES)["notional_usd"] == pytest.approx(187_800.0)
    assert parse_binance_force_order(ev, {"BTCUSD_270924": 10.0})["notional_usd"] == pytest.approx(18_780.0)  # live first


def test_parse_coinm_drops_are_tallied_and_st2_alone_keeps_a_linear_row():
    tally: Counter = Counter()
    ev = _coinm_events()[0]
    ev["o"]["s"] = "NEWUSD_PERP"  # looks like COIN-M, base in neither exchangeInfo nor the static table
    assert parse_binance_force_order(ev, SIZES, tally) is None
    assert parse_binance_force_order(ev, SIZES, tally) is None
    huge = _coinm_events()[3]
    huge["o"]["z"] = "1e308"  # contracts x price (0.25) is finite, contracts x 10 USD overflows
    assert parse_binance_force_order(huge, SIZES, tally) is None
    # st == 2 on a symbol that is not COIN-M (557 dropped it silently): stored as a linear row, tallied for the log.
    lin = copy.deepcopy(CAPTURE["linear"][1])
    lin["o"]["st"] = 2
    row = parse_binance_force_order(lin, SIZES, tally)
    assert row == parse_binance_force_order(CAPTURE["linear"][1]) and row["qty_src"] == "z"
    assert row["notional_usd"] == pytest.approx(0.148 * 44320.8)
    assert tally == Counter(
        {("NEWUSD_PERP", liq.COINM_UNKNOWN_SIZE): 2, ("TRXUSD_PERP", liq.COINM_BAD_USD): 1, ("BTCUSDT", liq.ST2_LINEAR): 1}
    )
    # Good messages leave the tally alone.
    before = Counter(tally)
    for good in [*_coinm_events(), *CAPTURE["linear"]]:
        assert parse_binance_force_order(copy.deepcopy(good), SIZES, tally) is not None
    assert tally == before
    ev["o"]["s"] = "ODDNAME"  # in exchangeInfo under a name the pattern does not know: still converted
    row = parse_binance_force_order(ev, {"ODDNAME": 10.0})
    assert row["notional_usd"] == pytest.approx(180.0) and row["qty_src"] == "z:coinm"


def test_parse_linear_messages_unchanged_with_sizes():
    for ev in CAPTURE["linear"]:
        assert ev["o"]["st"] == 1
        plain, with_sizes = parse_binance_force_order(ev), parse_binance_force_order(ev, SIZES)
        assert plain == with_sizes and plain["qty_src"] == "z"
        assert plain["notional_usd"] == pytest.approx(float(ev["o"]["z"]) * float(ev["o"]["ap"]))
    dated = copy.deepcopy(CAPTURE["linear"][0])
    dated["o"]["s"] = "BTCUSDT_261225"
    row = parse_binance_force_order(dated, SIZES)
    assert row["qty"] == pytest.approx(float(dated["o"]["z"])) and row["qty_src"] == "z"


# ---------- read-time correction of stored rows ----------


def _stored(ev: dict, qty_src: str | None) -> dict:
    """The row the parser before 2026-12-05 stored for ``ev`` (qty = contracts, notional = contracts x ap)."""
    o = ev["o"]
    qty, price = float(o["z"]), float(o["ap"])
    return {"ts": o["T"] // 1000, "venue": "binanceusdm", "symbol": o["s"], "side": o["S"].lower(), "qty": qty, "price": price,
            "notional_usd": qty * price, "qty_src": qty_src}  # fmt: skip


def test_correction_of_old_rows_matches_the_fixed_parser():
    for src in ("z", "q", None):  # None: the `l` parser (before 2026-11-28); qty here is whatever it stored
        for ev in _coinm_events():
            fixed = parse_binance_force_order(ev, SIZES)
            res = correct_binance_coinm([_stored(ev, src)])
            assert res.corrected == 1 and res.dropped == 0
            (row,) = res.rows
            assert row["notional_usd"] == pytest.approx(fixed["notional_usd"]) and row["qty"] == pytest.approx(fixed["qty"])
            assert row["qty_src"] == src and row["coinm_corrected"] is True  # marker kept: `l` rows still flagged


def test_correction_never_applies_twice_and_leaves_other_rows_alone():
    evs = _coinm_events()
    new = parse_binance_force_order(evs[2], SIZES)  # fixed parser: 'z:coinm'
    old = _stored(evs[2], "z")
    linear = parse_binance_force_order(CAPTURE["linear"][0])
    dated = {**linear, "symbol": "BTCUSDT_261225"}
    others = [
        {**old, "venue": "okx", "symbol": "BTCUSD_PERP"},  # only Binance rows
        {**old, "venue": "bybit", "symbol": "BTCUSD", "qty_src": None},
    ]
    rows = [new, old, linear, dated, *others]
    once = correct_binance_coinm(rows)
    assert once.corrected == 1 and once.dropped == 0 and len(once.rows) == len(rows)
    assert once.rows[0] is new and once.rows[2] is linear and once.rows[3] is dated
    assert once.rows[4] is others[0] and once.rows[5] is others[1]
    assert once.rows[1]["notional_usd"] == pytest.approx(new["notional_usd"])
    twice = correct_binance_coinm(once.rows)
    assert twice.corrected == 0 and twice.rows == once.rows


def test_correction_drops_unknown_size_or_bad_numbers():
    old = _stored(_coinm_events()[2], "z")
    rows = [
        {**old, "symbol": "NEWUSD_PERP"},
        {**old, "qty": "abc"},
        {**old, "price": 0.0},
        {**old, "qty": float("inf")},
        {**old, "qty": True},
        old,
    ]
    res = correct_binance_coinm(rows)
    assert res.corrected == 1 and res.dropped == 5 and len(res.rows) == 1
    assert res.rows[0]["notional_usd"] == pytest.approx(187_800.0)
    note = binance_coinm_note(res.corrected, res.dropped)
    assert note.startswith("6 Binance COIN-M liquidation rows") and "5 of them" in note
    assert "left out" in binance_coinm_note() and not binance_coinm_note().startswith("0")


# ---------- consumers ----------


async def _rt(state, tmp_path, factory=FakeEx) -> Runtime:
    rt = Runtime(
        Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=str(tmp_path / "liq.sqlite")),
        transports=make_transports(state),
        exchange_factory=factory,
    )
    rt.now = lambda: NOW
    assert rt.store is not None
    await rt.store.init()
    return rt


def _at(row: dict, ts: int) -> dict:
    return {**row, "ts": ts}


async def test_liquidations_summary_corrects_old_coinm_rows(state, tmp_path):
    # Live 2026-12-05: the 24 h summary said $50.5B, $42.9B of it BTCUSD_PERP (contracts x price).
    rt = await _rt(state, tmp_path)
    now = int(NOW.timestamp())
    evs = _coinm_events()
    old_btc = _at(_stored(evs[2], "z"), now - 3000)  # 1878 contracts: stored as $82.8M, really $187,800
    old_trx = _at(_stored(evs[3], None), now - 2900)  # stored as $4.32, really $170 (17 x 10 USD)
    new_btc = _at(parse_binance_force_order(evs[1], SIZES), now - 60)  # 1 contract = $100
    linear = _at(parse_binance_force_order(CAPTURE["linear"][1]), now - 50)  # BTCUSDT 0.148 x 44320.8
    dated = _at({**linear, "symbol": "BTCUSDT_261225"}, now - 40)
    await rt.store.insert_liquidations([old_btc, old_trx, new_btc, linear, dated])
    srv, _ = build_server(rt)
    lin_usd = 0.148 * 44320.8
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=60, venue="binanceusdm")
        d = env["data"]
        assert env["ok"] is True and d["count"] == 5
        assert d["total_notional_usd"] == pytest.approx(187_800 + 170 + 100 + 2 * lin_usd, abs=1)
        assert d["sell_notional_usd"] == d["total_notional_usd"]
        per = {s["symbol"]: s["total_usd"] for s in d["per_symbol"]}
        assert per["BTCUSD_PERP"] == pytest.approx(187_900, abs=1) and per["TRXUSD_PERP"] == pytest.approx(170, abs=1)
        assert per["BTCUSDT_261225"] == pytest.approx(lin_usd, abs=1)
        top = d["top"][0]
        assert top["symbol"] == "BTCUSD_PERP" and top["qty"] == pytest.approx(187_800 / 44102.6, rel=1e-6)
        (w,) = [w for w in env["warnings"] if "COIN-M" in w]
        assert w.startswith("2 Binance COIN-M liquidation rows") and "corrected at read time" in w
        assert any("old parser" in w for w in env["warnings"])  # the TRX row (qty_src NULL) is also an `l` row
        recent = await _call(srv, "liquidations_summary", window_minutes=10)
        assert recent["data"]["count"] == 3 and not any("COIN-M" in w for w in recent["warnings"])
        assert recent["data"]["total_notional_usd"] == pytest.approx(100 + 2 * lin_usd, abs=1)
    finally:
        await rt.aclose()


async def test_liquidations_summary_only_unknown_coinm_rows_is_not_ok(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now = int(NOW.timestamp())
    old = _stored(_coinm_events()[2], "z")
    await rt.store.insert_liquidations([_at({**old, "symbol": "NEWUSD_PERP"}, now - 1800), _at({**old, "qty": 0.0}, now - 60)])
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=60)
        assert env["ok"] is False and env["missing"] and any("2 of them" in w for w in env["warnings"])
        # The count covers bad qty / price rows too (correct_binance_coinm's `dropped`), so the reason names both.
        assert env["missing"][0]["detail"] == (
            "all 2 rows in the window are COIN-M rows with an unknown contract size or a bad qty / price"
        )
        env = await _call(srv, "liquidations_summary", window_minutes=10)  # only the qty-0 row: known size, bad qty
        assert env["ok"] is False and "bad qty / price" in env["missing"][0]["detail"]
    finally:
        await rt.aclose()


async def test_rule_metrics_correct_old_coinm_rows(state, tmp_path):
    from tradedesk.rules.metrics import MetricContext, build_metrics  # noqa: PLC0415

    rt = await _rt(state, tmp_path)
    now = int(NOW.timestamp())
    evs = _coinm_events()
    sell = _at(_stored(evs[2], "z"), now - 600)  # $187,800 long liquidated
    buy = _at({**parse_binance_force_order(evs[1], SIZES), "side": "buy"}, now - 60)  # $100, fixed parser
    await rt.store.insert_liquidations([sell, buy])
    try:
        ctx = MetricContext(store=rt.store, now_ts=now)
        calls = build_metrics(ctx)
        assert await calls["liquidations_total"](60, "binanceusdm", "BTCUSD_PERP") == pytest.approx(187_900.0)
        assert await calls["liquidations_imbalance"](60) == pytest.approx((100 - 187_800) / 187_900)
        assert len(ctx.notes) == 2 and all("COIN-M" in n and "corrected at read time" in n for n in ctx.notes)
        ctx.notes.clear()
        assert await calls["liquidations_total"](5, "binanceusdm") == pytest.approx(100.0)  # fixed rows only
        assert ctx.notes == []
        await rt.store.insert_liquidations([_at({**sell, "symbol": "NEWUSD_PERP"}, now - 30)])
        assert await calls["liquidations_total"](1, symbol="NEWUSD_PERP") is None  # unknown size: no value, not 0
    finally:
        await rt.aclose()


# ---------- collector job ----------


class DapiEx(FakeEx):
    """FakeEx serving the live COIN-M exchangeInfo; ``down`` makes the endpoint fail, ``extra`` adds symbols, ``gate``
    (an Event) holds the answer until it is set."""

    down = False
    calls = 0
    extra: list = []
    gate: asyncio.Event | None = None

    async def dapiPublicGetExchangeInfo(self, params):  # noqa: N802 - ccxt implicit endpoint name
        DapiEx.calls += 1
        if DapiEx.gate is not None:
            await DapiEx.gate.wait()
        if self.down:
            raise ccxt.NetworkError("dapi down")
        info = copy.deepcopy(INFO)
        info["symbols"] += copy.deepcopy(DapiEx.extra)
        return info


# NEWUSD_PERP: a COIN-M symbol whose base is not in the static table, so only exchangeInfo can size it (10 USD here).
NEW_INFO = {"symbol": "NEWUSD_PERP", "quoteAsset": "USD", "contractSize": 10}


def _new_event() -> dict:
    ev = _coinm_events()[0]  # ETHUSD_PERP z=18 at 1397.11
    ev["o"]["s"] = "NEWUSD_PERP"
    return ev


@pytest.fixture
def replay(monkeypatch):
    events = [*CAPTURE["linear"], *CAPTURE["coinm"]]  # a test may append to it

    async def fake(url, subscribe, parser, *, max_seconds, **_):
        for ev in events:
            row = parser(copy.deepcopy(ev))
            if row:
                yield row

    monkeypatch.setattr(liq, "_ws_consume", fake)
    DapiEx.down, DapiEx.calls, DapiEx.extra, DapiEx.gate = False, 0, [], None
    yield events
    DapiEx.extra, DapiEx.gate = [], None


async def test_binance_job_stores_coinm_converted_and_marked(state, tmp_path, replay):
    rt = await _rt(state, tmp_path, DapiEx)
    rt.now = lambda: datetime.fromtimestamp(1_796_450_100, UTC)  # 2026-12-05, after the capture
    try:
        assert await sched_mod._collect_liquidations_binance(rt) == 7
        assert DapiEx.calls == 1
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, venue="binanceusdm")
        coinm = [r for r in rows if r["qty_src"] == "z:coinm"]
        assert sorted(r["symbol"] for r in coinm) == ["BTCUSD_PERP", "BTCUSD_PERP", "ETHUSD_PERP", "TRXUSD_PERP", "TRXUSD_PERP"]
        assert sum(r["notional_usd"] for r in coinm) == pytest.approx(180 + 100 + 187_800 + 170 + 50)
        srv, _ = build_server(rt)
        env = await _call(srv, "liquidations_summary", window_minutes=60)
        assert env["ok"] is True and env["data"]["count"] == 7
        assert not any("COIN-M" in w for w in env["warnings"])  # stored converted: nothing to correct
        assert env["data"]["total_notional_usd"] < 400_000  # the old parse gave ~$83M
    finally:
        await rt.aclose()


async def test_binance_job_without_exchange_info_uses_the_static_table(state, tmp_path, replay, caplog):
    # 557 dropped every COIN-M row when exchangeInfo failed; the static table sizes the known bases.
    rt = await _rt(state, tmp_path, DapiEx)
    DapiEx.down = True
    caplog.set_level(logging.WARNING, logger="tradedesk.collector")
    try:
        assert await sched_mod._collect_liquidations_binance(rt) == 7  # the run does not fail
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000)
        coinm = [r for r in rows if r["qty_src"] == "z:coinm"]
        assert len(coinm) == 5 and sum(r["notional_usd"] for r in coinm) == pytest.approx(180 + 100 + 187_800 + 170 + 50)
        msgs = [r.getMessage() for r in caplog.records]
        assert any("contract sizes unavailable, using the static table" in m for m in msgs)
        assert not any("dropped" in m for m in msgs)
    finally:
        await rt.aclose()


async def test_binance_job_keeps_the_last_known_sizes_when_exchange_info_fails(state, tmp_path, replay, caplog):
    rt = await _rt(state, tmp_path, DapiEx)
    DapiEx.extra = [NEW_INFO]
    sizes: dict[str, float] = {}  # the job's dict (build_scheduler keeps one per job)
    caplog.set_level(logging.WARNING, logger="tradedesk.collector")
    try:
        assert await sched_mod._collect_liquidations_binance(rt, coinm_sizes=sizes) == 7
        assert sizes["NEWUSD_PERP"] == 10.0 and len(sizes) == 31
        DapiEx.down = True  # the next run: dapi down, and NEWUSD_PERP (not in the static table) liquidates
        replay.append(_new_event())
        assert await sched_mod._collect_liquidations_binance(rt, coinm_sizes=sizes) == 8
        (row,) = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, symbol="NEWUSD_PERP")
        assert row["notional_usd"] == pytest.approx(180.0) and row["qty_src"] == "z:coinm"  # 18 contracts x 10 USD
        assert any("using last known sizes (31 symbols)" in r.getMessage() for r in caplog.records)
    finally:
        await rt.aclose()


async def test_binance_job_counts_and_logs_dropped_coinm_rows(state, tmp_path, replay, caplog):
    from tradedesk.collector.bad_rows import count_bad_rows  # noqa: PLC0415

    rt = await _rt(state, tmp_path, DapiEx)
    replay += [_new_event(), _new_event()]  # exchangeInfo does not list NEWUSD_PERP: dropped (557: silently)
    st2 = copy.deepcopy(CAPTURE["linear"][0])
    st2["o"]["st"] = 2  # ETHUSDT flagged st=2: stored as linear and logged (557: dropped silently)
    replay.append(st2)
    caplog.set_level(logging.WARNING, logger="tradedesk.collector")
    try:
        with count_bad_rows() as bad:
            assert await sched_mod._collect_liquidations_binance(rt) == 8
        assert bad.n == 2  # system_health -> collector[].last_rows_dropped
        msgs = [r.getMessage() for r in caplog.records]
        assert "Binance COIN-M liquidations dropped this window: 2: NEWUSD_PERP (unknown contract size) x2" in msgs
        (st2_msg,) = [m for m in msgs if "st=2" in m]
        assert st2_msg.endswith(f": 1: ETHUSDT ({liq.ST2_LINEAR}) x1")
        eth = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, symbol="ETHUSDT")
        assert len(eth) == 2 and {r["qty_src"] for r in eth} == {"z"}
    finally:
        await rt.aclose()


async def test_binance_job_does_not_wait_for_exchange_info(state, tmp_path, monkeypatch):
    # 557 awaited exchangeInfo (up to ~30 s of retries) before connecting. Here dapi answers only after the stream has
    # delivered a row: awaiting it first would deadlock (wait_for fails).
    DapiEx.down, DapiEx.calls, DapiEx.extra, DapiEx.gate = False, 0, [], asyncio.Event()
    seen: list = []

    async def fake(url, subscribe, parser, *, max_seconds, **_):
        for ev in [*CAPTURE["linear"], *CAPTURE["coinm"]]:
            row = parser(copy.deepcopy(ev))
            if row:
                seen.append(row)
                yield row
        DapiEx.gate.set()

    monkeypatch.setattr(liq, "_ws_consume", fake)
    rt = await _rt(state, tmp_path, DapiEx)
    sizes: dict[str, float] = {}
    try:
        assert await asyncio.wait_for(sched_mod._collect_liquidations_binance(rt, coinm_sizes=sizes), 5) == 7
        assert len(seen) == 7 and DapiEx.calls == 1 and len(sizes) == 30  # sized by the static table meanwhile
    finally:
        DapiEx.gate = None
        await rt.aclose()


@pytest.mark.parametrize("how", ["stream_fails", "job_cancelled"])
async def test_binance_job_cancels_the_pending_exchange_info_read(state, tmp_path, monkeypatch, caplog, how):
    # The stream ends abnormally while dapi exchangeInfo is still unanswered: the job's finally must cancel that read
    # (without refresh.cancel() the task stays pending forever) and still log the window's COIN-M drops.
    DapiEx.down, DapiEx.calls, DapiEx.extra, DapiEx.gate = False, 0, [], asyncio.Event()
    reading, streaming = asyncio.Event(), asyncio.Event()

    class ReadingEx(DapiEx):
        async def dapiPublicGetExchangeInfo(self, params):  # noqa: N802 - ccxt implicit endpoint name
            reading.set()
            return await super().dapiPublicGetExchangeInfo(params)

    async def fake(url, subscribe, parser, *, max_seconds, **_):
        await reading.wait()  # the read is in flight, held by the gate
        assert parser(_new_event()) is None  # NEWUSD_PERP, no size known yet: dropped and tallied
        yield parser(copy.deepcopy(CAPTURE["linear"][0]))
        streaming.set()
        if how == "stream_fails":
            raise RuntimeError("ws closed")
        await asyncio.Event().wait()  # until the job is cancelled

    def refresh_tasks() -> list[asyncio.Task]:
        return [t for t in asyncio.all_tasks() if getattr(t.get_coro(), "__name__", "") == "_refresh_coinm_sizes"]

    monkeypatch.setattr(liq, "_ws_consume", fake)
    caplog.set_level(logging.WARNING, logger="tradedesk.collector")
    rt = await _rt(state, tmp_path, ReadingEx)
    try:
        job = asyncio.create_task(sched_mod._collect_liquidations_binance(rt))
        await asyncio.wait_for(streaming.wait(), 5)
        (refresh,) = refresh_tasks()
        assert not refresh.done()
        if how == "job_cancelled":
            job.cancel()
        with pytest.raises(RuntimeError if how == "stream_fails" else asyncio.CancelledError):
            await asyncio.wait_for(job, 5)
        await asyncio.wait([refresh], timeout=1)  # cancel() takes effect on the next loop turn
        assert refresh.cancelled() and refresh_tasks() == []
        msgs = [r.getMessage() for r in caplog.records]
        assert "Binance COIN-M liquidations dropped this window: 1: NEWUSD_PERP (unknown contract size) x1" in msgs
        (row,) = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000)  # the buffer was flushed
        assert row["symbol"] == CAPTURE["linear"][0]["o"]["s"]
    finally:
        DapiEx.gate.set()  # releases a leaked read if the job did not cancel it
        DapiEx.gate = None
        await rt.aclose()
