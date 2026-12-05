"""Binance COIN-M liquidations on the USD-M !forceOrder@arr stream (found live 2026-12-05).

Their q / l / z are contracts of a fixed USD face value (BTC 100, others 10); the parser used to store
notional = contracts x price. Fixed in the parser (exchangeInfo sizes) and corrected at read time for stored rows.
"""

from __future__ import annotations

import copy
import json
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


def test_parse_coinm_without_a_known_size_is_dropped():
    for ev in _coinm_events():
        assert parse_binance_force_order(ev) is None  # no sizes at all (exchangeInfo unavailable)
        assert parse_binance_force_order(ev, {"BTCUSDT": 1.0}) is None
    ev = _coinm_events()[0]
    ev["o"]["s"] = "NEWUSD_PERP"  # looks like COIN-M, not in exchangeInfo
    assert parse_binance_force_order(ev, SIZES) is None
    ev["o"]["s"] = "NEWCOIN"  # unknown name format, but st == 2 (COIN-M on the live stream)
    assert parse_binance_force_order(ev, SIZES) is None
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
    await rt.store.insert_liquidations([_at({**_stored(_coinm_events()[2], "z"), "symbol": "NEWUSD_PERP"}, now - 60)])
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10)
        assert env["ok"] is False and env["missing"] and any("1 of them" in w for w in env["warnings"])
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
    """FakeEx serving the live COIN-M exchangeInfo; ``down`` makes the endpoint fail."""

    down = False
    calls = 0

    async def dapiPublicGetExchangeInfo(self, params):  # noqa: N802 - ccxt implicit endpoint name
        DapiEx.calls += 1
        if self.down:
            raise ccxt.NetworkError("dapi down")
        return copy.deepcopy(INFO)


@pytest.fixture
def replay(monkeypatch):
    async def fake(url, subscribe, parser, *, max_seconds, **_):
        for ev in [*CAPTURE["linear"], *CAPTURE["coinm"]]:
            row = parser(copy.deepcopy(ev))
            if row:
                yield row

    monkeypatch.setattr(liq, "_ws_consume", fake)
    DapiEx.down, DapiEx.calls = False, 0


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


async def test_binance_job_without_contract_sizes_keeps_linear_and_drops_coinm(state, tmp_path, replay, caplog):
    rt = await _rt(state, tmp_path, DapiEx)
    DapiEx.down = True
    try:
        assert await sched_mod._collect_liquidations_binance(rt) == 2  # the run does not fail
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000)
        assert sorted(r["symbol"] for r in rows) == ["BTCUSDT", "ETHUSDT"] and {r["qty_src"] for r in rows} == {"z"}
        assert any("COIN-M liquidations dropped" in r.getMessage() for r in caplog.records)
    finally:
        await rt.aclose()
