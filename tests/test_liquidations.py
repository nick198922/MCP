from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import itertools
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import ccxt
import pytest
from mcp import Client

import tradedesk.providers.liquidations as liq
from conftest import NOW, FakeEx, make_transports, wait_until
from tradedesk.analytics.liquidation_rows import binance_understated, binance_understated_note
from tradedesk.collector import scheduler as sched_mod
from tradedesk.collector.scheduler import build_default_scheduler
from tradedesk.config import Settings
from tradedesk.core.errors import ProviderError
from tradedesk.providers.liquidations import (
    StreamStats,
    backoff_delay,
    okx_contract_specs,
    parse_binance_force_order,
    parse_bybit_liquidation,
    parse_okx_liquidation,
)
from tradedesk.runtime import Runtime
from tradedesk.server import build_server


async def _call(server, name, **args):
    async with Client(server) as c:
        res = await c.call_tool(name, args)
    data = res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)
    if set(data) == {"result"}:
        data = data["result"]
    return data


# ---------- parser ----------


def _event(**overrides):
    base = {
        "e": "forceOrder",
        "E": 1_568_014_460_893,
        "o": {
            "s": "BTCUSDT",
            "S": "SELL",
            "o": "LIMIT",
            "f": "IOC",
            "q": "0.014",
            "p": "9910",
            "ap": "9910",
            "X": "FILLED",
            "l": "0.014",
            "z": "0.014",
            "T": 1_568_014_460_893,
        },
    }
    base["o"].update(overrides)
    return base


def test_parse_sell_is_long_liquidation():
    row = parse_binance_force_order(_event())
    assert row == {
        "ts": 1_568_014_460,
        "venue": "binanceusdm",
        "symbol": "BTCUSDT",
        "side": "sell",
        "qty": pytest.approx(0.014),
        "price": pytest.approx(9910.0),
        "notional_usd": pytest.approx(0.014 * 9910.0),
        "qty_src": "z",
    }


def test_parse_buy_maps_to_short_liquidation():
    row = parse_binance_force_order(_event(S="BUY"))
    assert row["side"] == "buy"


WS = json.loads((Path(__file__).parent / "fixtures" / "liquidations_ws_2026-10-28.json").read_text())


def _bybit_rows() -> list[dict]:
    return [r for m in WS["bybit_messages"] for r in parse_bybit_liquidation(m)]


def _okx_rows(specs) -> list[dict]:
    return [r for m in WS["okx_messages"] for r in parse_okx_liquidation(m, specs)]


def test_parse_bybit_documented_example_buy_is_long_liquidation():
    # Bybit docs: S is the position side, "Buy" = a long got liquidated -> our taker-side "sell".
    (row,) = parse_bybit_liquidation(WS["documented_bybit"])
    assert row == {
        "ts": 1_739_502_302,
        "venue": "bybit",
        "symbol": "ROSEUSDT",
        "side": "buy",  # S=Sell: a short got liquidated
        "qty": pytest.approx(20_000.0),
        "price": pytest.approx(0.04499),
        "notional_usd": pytest.approx(20_000 * 0.04499),
    }
    flipped = json.loads(json.dumps(WS["documented_bybit"]).replace('"S": "Sell"', '"S": "Buy"'))
    assert parse_bybit_liquidation(flipped)[0]["side"] == "sell"


def test_parse_bybit_live_sides_match_bankruptcy_price():
    # Live 2026-10-28: a liquidated long's bankruptcy price sits below the mark, a short's above. All 33 rows agree with
    # the side we store (26 S=Buy -> "sell" below the mark, 7 S=Sell -> "buy" above); the old mapping got all wrong.
    rows = _bybit_rows()
    assert len(rows) == 33
    assert sum(r["side"] == "sell" for r in rows) == 26
    marks = {k: float(v) for k, v in WS["bybit_marks"].items()}
    for r in rows:
        assert (r["price"] < marks[r["symbol"]]) == (r["side"] == "sell"), r
    btc = next(r for r in rows if r["symbol"] == "BTCUSDT")
    assert btc["qty"] == pytest.approx(0.001) and btc["notional_usd"] == pytest.approx(81.1109)  # v is in coins


def test_parse_bybit_ignores_other_topics():
    assert parse_bybit_liquidation({"topic": "trade.BTCUSDT", "data": [{}]}) == []
    assert parse_bybit_liquidation({"op": "subscribe", "success": True}) == []
    assert (
        parse_bybit_liquidation({"topic": "allLiquidation.BTCUSDT", "data": [{"T": 1, "s": "BTCUSDT", "S": "?", "v": "1", "p": "1"}]}) == []
    )


def test_okx_contract_specs_from_live_instruments():
    specs = okx_contract_specs(WS["okx_instruments"]["data"])
    assert specs["BTC-USDT-SWAP"] == (pytest.approx(0.01), False)
    assert specs["ETH-USDT-SWAP"] == (pytest.approx(0.1), False)
    assert specs["DOS-USDT-SWAP"] == (pytest.approx(10.0), False)
    assert specs["BTC-USD-SWAP"] == (pytest.approx(100.0), True)  # inverse: 100 USD per contract
    # ctMult multiplies; value currency other than base (linear) / USD (inverse) or no ctVal -> left out.
    odd = [
        {"instId": "X-USDT-SWAP", "ctType": "linear", "ctVal": "2", "ctMult": "5", "ctValCcy": "X"},
        {"instId": "Y-USDT-SWAP", "ctType": "linear", "ctVal": "1", "ctMult": "1", "ctValCcy": "USDT"},
        {"instId": "Z-USD-SWAP", "ctType": "inverse", "ctVal": "10", "ctMult": "1", "ctValCcy": "Z"},
        {"instId": "W-USDT", "ctType": "", "ctVal": "", "ctMult": "", "ctValCcy": ""},
        "garbage",
    ]
    assert okx_contract_specs(odd) == {"X-USDT-SWAP": (10.0, False)}


def test_parse_okx_live_sizes_are_contracts_times_ct_val():
    specs = okx_contract_specs(WS["okx_instruments"]["data"])
    rows = _okx_rows(specs)
    assert len(rows) == 10
    eth = next(r for r in rows if r["symbol"] == "ETH-USDT-SWAP")
    # sz 288 contracts x 0.1 ETH at 2345.12: 28.8 ETH, ~$67.5k (the old parser stored 288 ETH, ~$675k).
    assert eth["qty"] == pytest.approx(28.8) and eth["notional_usd"] == pytest.approx(28.8 * 2345.12)
    big = max((r for r in rows if r["symbol"] == "BTC-USDT-SWAP"), key=lambda r: r["qty"])
    assert big["qty"] == pytest.approx(0.13) and big["notional_usd"] == pytest.approx(0.13 * 80930.5)
    # Side = order side; every live detail is in hedge mode and agrees with posSide (short -> buy, long -> sell). OKX's
    # bkPx sits inside the minute's mark range (live 2026-10-28), so unlike Bybit it cannot check the side by itself.
    details = [d for m in WS["okx_messages"] if "data" in m for i in m["data"] for d in i["details"]]
    assert {(d["posSide"], d["side"]) for d in details} == {("short", "buy"), ("long", "sell")}
    assert [r["side"] for r in rows] == [d["side"] for d in details]


def test_parse_okx_documented_example_and_inverse():
    event = WS["documented_okx"]
    assert parse_okx_liquidation(event, {}) == []  # unknown instrument: dropped, never stored in contracts
    (row,) = parse_okx_liquidation(event, {"IOST-USDT-SWAP": (1000.0, False)})
    assert row["side"] == "buy" and row["ts"] == 1_692_266_434
    assert row["qty"] == pytest.approx(13_000.0) and row["notional_usd"] == pytest.approx(13_000 * 0.007831)
    inv = {
        "arg": {"channel": "liquidation-orders", "instType": "SWAP"},
        "data": [
            {"instId": "BTC-USD-SWAP", "details": [{"side": "sell", "posSide": "net", "sz": "5", "bkPx": "80000", "ts": "1793210146299"}]}
        ],
    }
    (row,) = parse_okx_liquidation(inv, {"BTC-USD-SWAP": (100.0, True)})
    assert row["notional_usd"] == pytest.approx(500.0) and row["qty"] == pytest.approx(500.0 / 80000)


def test_parse_okx_drops_bad_details():
    specs = {"BTC-USDT-SWAP": (0.01, False)}

    def ev(**d):
        base = {"side": "sell", "posSide": "long", "sz": "1", "bkPx": "80000", "ts": "1793210146299"}
        return {"arg": {"channel": "liquidation-orders"}, "data": [{"instId": "BTC-USDT-SWAP", "details": [{**base, **d}]}]}

    assert len(parse_okx_liquidation(ev(), specs)) == 1
    assert parse_okx_liquidation(ev(posSide="short"), specs) == []  # side and posSide disagree
    assert parse_okx_liquidation(ev(side=""), specs) == []
    assert parse_okx_liquidation(ev(sz="0"), specs) == []
    assert parse_okx_liquidation(ev(bkPx="x"), specs) == []
    assert parse_okx_liquidation({"arg": {"channel": "trades"}, "data": [{}]}, specs) == []
    assert parse_okx_liquidation(WS["okx_messages"][0], specs) == []  # port-8443 notice
    assert parse_okx_liquidation(WS["okx_messages"][1], specs) == []  # subscribe ack
    for d in ({"sz": "inf"}, {"bkPx": "Infinity"}, {"sz": "nan"}):
        assert parse_okx_liquidation(ev(**d), specs) == [], d
    raw = json.loads(json.dumps(ev()).replace('"ts": "1793210146299"', '"ts": Infinity'))
    assert parse_okx_liquidation(raw, specs) == []  # int(inf): OverflowError dropped, not raised


def test_parse_bybit_drops_non_finite():
    def ev(**d):
        item = {"T": 1_739_502_302_929, "s": "BTCUSDT", "S": "Buy", "v": "1", "p": "80000", **d}
        return {"topic": "allLiquidation.BTCUSDT", "data": [item]}

    assert len(parse_bybit_liquidation(ev())) == 1
    for d in ({"v": "inf"}, {"p": "Infinity"}, {"v": "nan"}, {"T": float("inf")}, {"T": float("nan")}):
        assert parse_bybit_liquidation(ev(**d)) == [], d


def test_parse_rejects_bad_events():
    assert parse_binance_force_order({"e": "trade"}) is None
    assert parse_binance_force_order({"e": "forceOrder", "o": {}}) is None
    # qty = 0
    bad = _event(l="0")
    bad["o"]["z"] = "0"
    bad["o"]["q"] = "0"
    assert parse_binance_force_order(bad) is None
    # unknown side
    assert parse_binance_force_order(_event(S="SIDE")) is None
    # not a dict / no order object: dropped, never a parser exception (that would fail the whole run)
    assert parse_binance_force_order([_event()]) is None  # type: ignore[arg-type]
    assert parse_binance_force_order({"e": "forceOrder", "o": ["x"]}) is None
    assert parse_binance_force_order(_event(z="nan")) is None
    assert parse_binance_force_order(_event(z="abc")) is None  # a bad z is not replaced by q or l
    # infinite qty / price never reach notional_usd (rule metrics sum it unchecked)
    for k in ("z", "ap"):
        for v in ("inf", "Infinity", "-inf"):
            assert parse_binance_force_order(_event(**{k: v})) is None, (k, v)
    assert parse_binance_force_order(_event(ap="", p="inf")) is None
    # JSON Infinity / NaN as a number in T or E: int(inf) raises OverflowError, which must not escape the parser
    raw = json.dumps(_event()).replace('"T": 1568014460893', '"T": Infinity')
    assert json.loads(raw)["o"]["T"] == float("inf")
    assert parse_binance_force_order(json.loads(raw)) is None
    raw = json.dumps(_event()).replace('"T": 1568014460893', '"T": null').replace('"E": 1568014460893', '"E": NaN')
    assert json.loads(raw)["o"]["T"] is None and json.loads(raw)["E"] != json.loads(raw)["E"]  # NaN
    assert parse_binance_force_order(json.loads(raw)) is None


BINANCE_LIVE = json.loads((Path(__file__).parent / "fixtures" / "binance_force_order_2026-11-28.json").read_text())


def _binance_live_events() -> list[dict]:
    # The capture kept the `o` fields and `E` only: wrapped back into the documented forceOrder envelope.
    return [{"e": "forceOrder", "E": m["E"], "o": {k: v for k, v in m.items() if k != "E"}} for m in BINANCE_LIVE["messages"]]


def test_parse_binance_live_takes_filled_qty_not_last_fill():
    # Live 2026-11-28: a FILLED force order whose last fill `l` is a sliver of the order (BTC SELL l=0.010, z=1.149).
    # The stored qty is z (= q for FILLED), the notional z x ap (avg price of all fills); the old parser stored l.
    events = _binance_live_events()
    rows = [parse_binance_force_order(e) for e in events]
    assert all(r is not None for r in rows)
    for ev, row in zip(events, rows, strict=True):
        o = ev["o"]
        assert row["qty"] == pytest.approx(float(o["z"])) and row["qty_src"] == "z"
        assert row["notional_usd"] == pytest.approx(float(o["z"]) * float(o["ap"]))
        assert row["price"] == pytest.approx(float(o["ap"])) and row["ts"] == o["T"] // 1000
        assert row["side"] == {"SELL": "sell", "BUY": "buy"}[o["S"]]
    btc_sell = rows[0]
    assert btc_sell["symbol"] == "BTCUSDT" and btc_sell["qty"] == pytest.approx(1.149)
    assert btc_sell["notional_usd"] == pytest.approx(1.149 * 60014.70)  # ~$69k; the `l` parse gave ~$600
    assert sum(float(e["o"]["l"]) != float(e["o"]["z"]) for e in events) == 4  # the SOL one has l == z


def test_parse_binance_qty_fallback_and_statuses():
    no_z = _event(q="0.5", l="0.1")
    del no_z["o"]["z"]
    row = parse_binance_force_order(no_z)
    assert row["qty"] == pytest.approx(0.5) and row["qty_src"] == "q" and row["notional_usd"] == pytest.approx(0.5 * 9910)
    assert parse_binance_force_order(_event(z="", q="0.5", l="0.1"))["qty_src"] == "q"
    no_qty = _event()
    for k in ("z", "q"):
        del no_qty["o"][k]
    assert parse_binance_force_order(no_qty) is None  # only `l` left: never stored
    # Still working (NEW / PARTIALLY_FILLED): the order's later final snapshot would count it again with z.
    for status in ("NEW", "PARTIALLY_FILLED"):
        assert parse_binance_force_order(_event(X=status, z="0.005", l="0.005")) is None, status
    # Final partial liquidation (IOC order, the rest went to the insurance fund / ADL): stored with z, never q.
    for status in ("EXPIRED", "CANCELED", "SOMETHING_NEW", None):
        row = parse_binance_force_order(_event(X=status, q="0.014", z="0.005", l="0.002"))
        assert row is not None, status
        assert row["qty"] == pytest.approx(0.005) and row["qty_src"] == "z", status
        assert row["notional_usd"] == pytest.approx(0.005 * 9910), status
    no_status = _event(z="0.005")
    del no_status["o"]["X"]
    assert parse_binance_force_order(no_status)["qty_src"] == "z"  # X missing altogether: same as any final status
    # Not FILLED: q is the original quantity and would overcount, so no z -> no row; z = 0 -> no row.
    for status in ("EXPIRED", "CANCELED", None):
        no_z = _event(X=status, q="0.014", l="0.002")
        del no_z["o"]["z"]
        assert parse_binance_force_order(no_z) is None, status
        assert parse_binance_force_order(_event(X=status, z="", q="0.014")) is None, status
        assert parse_binance_force_order(_event(X=status, z="0", q="0.014")) is None, status


def test_parse_binance_never_raises_on_absurd_values():
    for bad_status in (["FILLED"], {"X": "FILLED"}, 1):
        assert parse_binance_force_order(_event(X=bad_status)) is None, bad_status
    assert parse_binance_force_order(_event(z="1e200", ap="1e200")) is None  # finite factors, infinite notional
    assert parse_binance_force_order(_event(T=1e30)) is None  # would overflow SQLite's integer on insert
    assert parse_binance_force_order(_event()) is not None
    for bad_symbol in (None, ["BTCUSDT"], {"s": 1}, 5):  # null fails NOT NULL, list / dict fail binding: batch lost
        assert parse_binance_force_order(_event(s=bad_symbol)) is None, bad_symbol


_BYBIT_ITEM = {"T": 1_739_502_302_929, "s": "BTCUSDT", "S": "Buy", "v": "1", "p": "80000"}
_OKX_DETAIL = {"side": "sell", "posSide": "long", "sz": "1", "bkPx": "80000", "ts": "1793210146299"}
_OKX_SPECS = {"BTC-USDT-SWAP": (0.01, False), "BTC-USD-SWAP": (100.0, True)}


def _bybit_msg(*items, data=None):
    return {"topic": "allLiquidation.BTCUSDT", "data": list(items) if data is None else data}


def _okx_msg(*insts, data=None, arg=None):
    return {"arg": {"channel": "liquidation-orders"} if arg is None else arg, "data": list(insts) if data is None else data}


def _okx_inst(*details, inst_id="BTC-USDT-SWAP", raw_details=None):
    return {"instId": inst_id, "details": list(details) if raw_details is None else raw_details}


def test_parse_bybit_and_okx_never_raise_on_unexpected_shapes():
    # Each of these raised from the parser before 2026-12-04 (AttributeError / TypeError / unhashable), and a parser
    # exception fails the collector run, so the rest of its window was not collected.
    for ev in ([_bybit_msg(_BYBIT_ITEM)], "allLiquidation.BTCUSDT", 5, _bybit_msg(data=5)):
        assert parse_bybit_liquidation(ev) == [], ev
    for ev in (
        [_okx_msg(_okx_inst(_OKX_DETAIL))],
        "x",
        _okx_msg(arg="liquidation-orders"),
        _okx_msg(arg=["liquidation-orders"]),
        _okx_msg(data=5),
        _okx_msg(data="BTC-USDT-SWAP"),
        _okx_msg(data={"instId": "BTC-USDT-SWAP"}),
        _okx_msg(_okx_inst(raw_details=5)),
    ):
        assert parse_okx_liquidation(ev, _OKX_SPECS) == [], ev
    # A bad instrument or item next to a good one: only the bad one is dropped.
    (row,) = parse_okx_liquidation(
        _okx_msg(
            "x", None, _okx_inst(_OKX_DETAIL, inst_id=["BTC-USDT-SWAP"]), _okx_inst(_OKX_DETAIL, inst_id={"a": 1}), _okx_inst(_OKX_DETAIL)
        ),
        _OKX_SPECS,
    )
    assert row["symbol"] == "BTC-USDT-SWAP" and row["qty"] == pytest.approx(0.01)
    (row,) = parse_bybit_liquidation(_bybit_msg([1], 3, None, "s", _BYBIT_ITEM))
    assert row["symbol"] == "BTCUSDT" and row["notional_usd"] == pytest.approx(80_000.0)


def test_parse_bybit_and_okx_drop_rows_the_insert_would_reject():
    # Before 2026-12-04 these rows were returned; the insert then raised (SQLite integer overflow, NOT NULL, binding a
    # list) and the collector lost the whole batch, or (inf notional) one row made liquidations_total no value for the
    # window (tests/test_tool_failure_extra_7.py, liq_total_inf).
    for bad in ({"s": None}, {"s": ["BTCUSDT"]}, {"s": {"a": 1}}, {"T": 1e30}, {"T": "1" + "0" * 30}, {"v": "1e200", "p": "1e200"}):
        assert parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, **bad})) == [], bad
        (row,) = parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, **bad}, _BYBIT_ITEM))  # the good row stays
        assert row == parse_bybit_liquidation(_bybit_msg(_BYBIT_ITEM))[0]
    for bad, specs in (
        ({"ts": 1e30}, _OKX_SPECS),
        ({"ts": "1" + "0" * 30}, _OKX_SPECS),
        ({"sz": "1e307", "bkPx": "1e200"}, _OKX_SPECS),  # linear notional inf
        ({"sz": "1e308"}, {"BTC-USDT-SWAP": (100.0, False)}),  # linear qty inf
    ):
        assert parse_okx_liquidation(_okx_msg(_okx_inst({**_OKX_DETAIL, **bad})), specs) == [], bad
    assert parse_okx_liquidation(_okx_msg(_okx_inst({**_OKX_DETAIL, "sz": "1e307"}, inst_id="BTC-USD-SWAP")), _OKX_SPECS) == []
    (row,) = parse_okx_liquidation(_okx_msg(_okx_inst({**_OKX_DETAIL, "ts": 1e30}, _OKX_DETAIL)), _OKX_SPECS)
    assert row["ts"] == 1_793_210_146
    # A number as symbol is not rejected by the insert (TEXT affinity stores "5"), but it is not a symbol either.
    assert parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, "s": 5})) == []


def test_parse_drops_bool_timestamp_and_empty_symbol():
    # Before 2026-12-04 (item 535) a JSON `true` timestamp became int(True) = 1 ms, a stored row at ts 0 (1970), and an
    # empty symbol was stored as is (review docs/reviews/2026-12-04-liq-parsers-bounds.md, remarks 1-2).
    assert parse_binance_force_order(_event(T=True)) is None
    no_t = _event()
    del no_t["o"]["T"]
    no_t["E"] = True
    assert parse_binance_force_order(no_t) is None  # the fallback to the event time is checked too
    assert parse_binance_force_order(_event(s="")) is None
    good_bybit = parse_bybit_liquidation(_bybit_msg(_BYBIT_ITEM))[0]
    for bad in ({"T": True}, {"s": ""}):
        assert parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, **bad})) == [], bad
        assert parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, **bad}, _BYBIT_ITEM)) == [good_bybit], bad
    good_okx = parse_okx_liquidation(_okx_msg(_okx_inst(_OKX_DETAIL)), _OKX_SPECS)[0]
    assert parse_okx_liquidation(_okx_msg(_okx_inst({**_OKX_DETAIL, "ts": True})), _OKX_SPECS) == []
    # okx_contract_specs never yields an empty instId, but the parser must not rely on the caller's specs.
    specs = {**_OKX_SPECS, "": (0.01, False)}
    assert parse_okx_liquidation(_okx_msg(_okx_inst(_OKX_DETAIL, inst_id=""), _okx_inst(_OKX_DETAIL)), specs) == [good_okx]
    # Valid messages parse exactly as before, including a numeric timestamp and Binance's T -> E fallback.
    assert parse_binance_force_order(_event(T=False))["ts"] == 1_568_014_460
    assert good_bybit["ts"] == 1_739_502_302 and good_okx["ts"] == 1_793_210_146


# Implausibly old event times (ms): before 2026-12-04 (item 548) any 0 < T passed, so T = 1 stored a row in 1970 and
# one malformed message stretched the history range of the liquidations table (review 2026-12-04-liq-parsers-bounds).
# 1_700_000_000 is a seconds timestamp read as ms (1970-01-20); the last one is 1 ms before 2015-01-01 UTC.
_OLD_TS = (1, 999, "1", 1_700_000_000, liq.MIN_TS_MS - 1)
_BAD_TS = (True, *_OLD_TS)


def test_min_ts_ms_is_2015_and_below_every_recorded_timestamp():
    assert datetime.fromtimestamp(liq.MIN_TS_MS / 1000, UTC) == datetime(2015, 1, 1, tzinfo=UTC)
    # Every timestamp of the live captures and documented examples sits well above it (earliest: Binance docs, 2019).
    recorded = [m["T"] for m in BINANCE_LIVE["messages"]] + [_event()["o"]["T"], _BYBIT_ITEM["T"], int(_OKX_DETAIL["ts"])]
    recorded += [i["T"] for m in [*WS["bybit_messages"], WS["documented_bybit"]] for i in m.get("data") or []]
    recorded += [int(d["ts"]) for m in [*WS["okx_messages"], WS["documented_okx"]] for i in m.get("data") or [] for d in i["details"]]
    assert len(recorded) > 40 and min(recorded) > liq.MIN_TS_MS + 4 * 365 * 86_400_000


def test_parse_binance_drops_old_bool_timestamp_and_empty_symbol_only():
    good = parse_binance_force_order(_event())
    for ts in _BAD_TS:
        assert parse_binance_force_order(_event(T=ts)) is None, ts
        assert parse_binance_force_order(_event(T=ts, s="ETHUSDT", S="BUY")) is None, ts
    assert parse_binance_force_order(_event(s="")) is None
    # One event per message: a bad message never affects the next good one, and the lower bound itself is kept.
    events = [_event(), _event(T=1), _event(s=""), _event(T=True), _event(S="BUY")]
    rows = [parse_binance_force_order(e) for e in events]
    assert [r is not None for r in rows] == [True, False, False, False, True] and rows[0] == good
    assert parse_binance_force_order(_event(T=liq.MIN_TS_MS))["ts"] == liq.MIN_TS_MS // 1000
    no_t = _event()
    del no_t["o"]["T"]
    no_t["E"] = 1
    assert parse_binance_force_order(no_t) is None  # the fallback to the event time has the same lower bound


def test_parse_bybit_drops_old_bool_timestamp_and_empty_symbol_only():
    good = parse_bybit_liquidation(_bybit_msg(_BYBIT_ITEM))[0]
    eth = {**_BYBIT_ITEM, "s": "ETHUSDT"}
    for bad in [{"T": ts} for ts in _BAD_TS] + [{"s": ""}]:
        assert parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, **bad})) == [], bad
        rows = parse_bybit_liquidation(_bybit_msg(_BYBIT_ITEM, {**_BYBIT_ITEM, **bad}, eth))
        assert [r["symbol"] for r in rows] == ["BTCUSDT", "ETHUSDT"] and rows[0] == good, bad
    assert parse_bybit_liquidation(_bybit_msg({**_BYBIT_ITEM, "T": liq.MIN_TS_MS}))[0]["ts"] == liq.MIN_TS_MS // 1000


def test_parse_okx_drops_old_bool_timestamp_and_empty_symbol_only():
    good = parse_okx_liquidation(_okx_msg(_okx_inst(_OKX_DETAIL)), _OKX_SPECS)[0]
    for ts in _BAD_TS:
        bad = {**_OKX_DETAIL, "ts": ts}
        assert parse_okx_liquidation(_okx_msg(_okx_inst(bad)), _OKX_SPECS) == [], ts
        # A bad detail between good ones of the same instrument: only that detail is dropped.
        assert parse_okx_liquidation(_okx_msg(_okx_inst(_OKX_DETAIL, bad, _OKX_DETAIL)), _OKX_SPECS) == [good, good], ts
    specs = {**_OKX_SPECS, "": (0.01, False)}
    rows = parse_okx_liquidation(_okx_msg(_okx_inst(_OKX_DETAIL), _okx_inst(_OKX_DETAIL, inst_id=""), _okx_inst(_OKX_DETAIL)), specs)
    assert rows == [good, good]
    edge = parse_okx_liquidation(_okx_msg(_okx_inst({**_OKX_DETAIL, "ts": str(liq.MIN_TS_MS)})), _OKX_SPECS)
    assert edge[0]["ts"] == liq.MIN_TS_MS // 1000


# ---------- collector jobs ----------


def test_enabling_liquidations_without_venues_starts_all_three(state, tmp_path, monkeypatch):
    # Bybit (side) and OKX (contracts) parsers fixed 2026-10-28: a bare switch-on starts all three venues again.
    monkeypatch.delenv("TRADEDESK_COLLECT_LIQUIDATIONS_VENUES", raising=False)
    monkeypatch.setenv("TRADEDESK_COLLECT_LIQUIDATIONS_ENABLED", "1")
    s = Settings.from_env()
    assert Settings().collect_liquidations_venues == "binance,bybit,okx" and s.collect_liquidations_venues == "binance,bybit,okx"
    rt = Runtime(
        dataclasses.replace(s, collector_enabled=True, db_path=str(tmp_path / "liq.sqlite")),
        transports=make_transports(state),
        exchange_factory=FakeEx,
    )
    rt.now = lambda: NOW
    sched = build_default_scheduler(rt)
    assert sched is not None
    assert sorted(j.name for j in sched.jobs if j.name.startswith("liquidations")) == [
        "liquidations:binance",
        "liquidations:bybit",
        "liquidations:okx",
    ]


class InstrumentsEx(FakeEx):
    """FakeEx serving the live OKX SWAP instruments; ``down`` makes the endpoint fail."""

    down = False
    calls: list = []

    async def publicGetPublicInstruments(self, params):  # noqa: N802 - ccxt implicit endpoint name
        InstrumentsEx.calls.append(dict(params))
        if self.down:
            raise ccxt.NetworkError("okx instruments down")
        return copy.deepcopy(WS["okx_instruments"])


@pytest.fixture
def ws_replay(monkeypatch):
    """Replace the WebSocket with the recorded messages of the venue; records (url, subscribe)."""
    import tradedesk.providers.liquidations as liq  # noqa: PLC0415

    opened: list = []

    async def fake(url, subscribe, parser, *, max_seconds, **_):
        opened.append((url, subscribe))
        for msg in WS["okx_messages"] if "okx" in url else WS["bybit_messages"]:
            for row in parser(msg) or []:
                yield row

    monkeypatch.setattr(liq, "_ws_consume", fake)
    InstrumentsEx.down, InstrumentsEx.calls = False, []
    return opened


async def _job_rt(state, tmp_path) -> Runtime:
    rt = Runtime(
        Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=str(tmp_path / "liq.sqlite")),
        transports=make_transports(state),
        exchange_factory=InstrumentsEx,
    )
    rt.now = lambda: NOW  # the file holds late-2026 dates: no real clock (tests/test_clock_bombs.py)
    assert rt.store is not None
    await rt.store.init()
    return rt


async def test_okx_job_converts_contracts_with_instrument_specs(state, tmp_path, ws_replay):
    rt = await _job_rt(state, tmp_path)
    try:
        assert await sched_mod._collect_liquidations_okx(rt) == 10
        assert InstrumentsEx.calls == [{"instType": "SWAP"}]
        assert ws_replay == [
            ("wss://ws.okx.com:443/ws/v5/public", {"op": "subscribe", "args": [{"channel": "liquidation-orders", "instType": "SWAP"}]})
        ]
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, venue="okx")
        eth = next(r for r in rows if r["symbol"] == "ETH-USDT-SWAP")
        assert eth["qty"] == pytest.approx(28.8) and eth["notional_usd"] == pytest.approx(28.8 * 2345.12)
        assert sum(r["notional_usd"] for r in rows) < 100_000  # the old contracts-as-coins parse gave ~$2.1M
    finally:
        await rt.aclose()


async def test_okx_job_fails_without_contract_values(state, tmp_path, ws_replay):
    # Instruments unreachable: the run fails (the scheduler logs it and retries) and no WebSocket is opened, so no
    # liquidation is stored with its size in contracts.
    rt = await _job_rt(state, tmp_path)
    InstrumentsEx.down = True
    try:
        with pytest.raises(ProviderError):
            await sched_mod._collect_liquidations_okx(rt)
        assert ws_replay == []
        assert await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000) == []
    finally:
        await rt.aclose()


async def test_bybit_job_stores_flipped_sides(state, tmp_path, ws_replay):
    rt = await _job_rt(state, tmp_path)
    try:
        assert await sched_mod._collect_liquidations_bybit(rt) == 33
        assert ws_replay[0][1] == {
            "op": "subscribe",
            "args": ["allLiquidation.BTCUSDT", "allLiquidation.ETHUSDT", "allLiquidation.SOLUSDT"],
        }
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, venue="bybit")
        assert sum(r["side"] == "sell" for r in rows) == 26  # S=Buy (long liquidated) -> "sell"
    finally:
        await rt.aclose()


async def test_binance_job_stores_filled_qty_marked(state, tmp_path, monkeypatch):
    # The real parser on the live 2026-11-28 messages, through the collector into the store: qty = z, marked 'z', so
    # liquidations_summary does not flag these rows as written by the old `l` parser.
    async def fake(url, subscribe, parser, *, max_seconds, **_):
        for ev in _binance_live_events():
            row = parser(ev)
            if row:
                yield row

    monkeypatch.setattr(liq, "_ws_consume", fake)
    rt = await _job_rt(state, tmp_path)
    rt.now = lambda: datetime.fromtimestamp(1_795_834_020, UTC)  # 2026-11-28 02:47 UTC, all five within 60 min
    try:
        assert await sched_mod._collect_liquidations_binance(rt) == 5
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, venue="binanceusdm")
        assert [r["qty_src"] for r in rows] == ["z"] * 5
        assert sorted(r["qty"] for r in rows) == pytest.approx(sorted(float(m["z"]) for m in BINANCE_LIVE["messages"]))
        srv, _ = build_server(rt)
        env = await _call(srv, "liquidations_summary", window_minutes=60)
        assert env["ok"] is True and env["data"]["count"] == 5
        assert not any("old parser" in w for w in env["warnings"])
        assert any("lower bound" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_bybit_job_keeps_the_batch_when_one_row_is_absurd(state, tmp_path, monkeypatch):
    # Before 2026-12-04 a null symbol (NOT NULL) or T = 1e30 (SQLite integer overflow) reached the insert, which raised
    # on the whole batch: the good rows next to it were lost and the run failed.
    msgs = [
        _bybit_msg(_BYBIT_ITEM),
        _bybit_msg({**_BYBIT_ITEM, "s": None}),
        _bybit_msg({**_BYBIT_ITEM, "T": 1e30}),
        # Item 548: these were stored (ts 0, 1970, or an empty symbol) and stretched the table's history range.
        _bybit_msg({**_BYBIT_ITEM, "T": 1}, {**_BYBIT_ITEM, "T": True}, {**_BYBIT_ITEM, "s": ""}),
        _bybit_msg({**_BYBIT_ITEM, "s": "ETHUSDT"}),
    ]

    async def fake(url, subscribe, parser, *, max_seconds, **_):
        for m in msgs:
            for row in parser(m) or []:
                yield row

    monkeypatch.setattr(liq, "_ws_consume", fake)
    rt = await _job_rt(state, tmp_path)
    try:
        assert await sched_mod._collect_liquidations_bybit(rt) == 2
        rows = await rt.store.liquidations_in_window(since_ts=0, until_ts=2_000_000_000, venue="bybit")
        assert sorted(r["symbol"] for r in rows) == ["BTCUSDT", "ETHUSDT"]
        assert min(r["ts"] for r in rows) == _BYBIT_ITEM["T"] // 1000
    finally:
        await rt.aclose()


# ---------- stream reconnect (fake WebSocket, no network) ----------


class _FakeWS:
    """One connection: ``frames`` are returned by recv() in order (an exception is raised instead); then it is quiet."""

    def __init__(self, frames):
        self.frames, self.sent = list(frames), []

    async def send(self, msg):
        self.sent.append(msg)

    async def recv(self):
        if not self.frames:
            await asyncio.Event().wait()  # quiet stream: blocks until the consumer's own timeout
        f = self.frames.pop(0)
        if isinstance(f, BaseException):
            raise f
        return f if isinstance(f, str) else json.dumps(f)


class _FakeConnect:
    """Stands in for ``websockets.connect``: each call takes the next step of ``script`` (an exception = failed
    handshake, a list = the frames of an open connection); after the script, ``default``."""

    def __init__(self, script, default=()):
        self.script, self.default, self.opened, self.kwargs = list(script), default, [], []

    def __call__(self, url, **kw):
        self.kwargs.append(kw)
        return self._cm(self.script.pop(0) if self.script else self.default)

    @contextlib.asynccontextmanager
    async def _cm(self, step):
        if isinstance(step, BaseException):
            raise step
        ws = _FakeWS(step)
        self.opened.append(ws)
        yield ws


async def _drain(gen) -> list[dict]:
    return [row async for row in gen]


def test_backoff_delay_doubles_with_jitter_and_cap():
    assert backoff_delay(0, 0.9) == 0.0
    assert backoff_delay(1, 0.0) == pytest.approx(0.5) and backoff_delay(1, 0.999) == pytest.approx(1.0, abs=1e-3)
    assert backoff_delay(4, 0.0) == pytest.approx(4.0)  # 1 x 2^3 x 0.5
    assert backoff_delay(10, 0.0) == pytest.approx(30.0) and backoff_delay(10, 0.999) <= 60.0  # capped at 60 s
    assert backoff_delay(10_000, 0.5) == pytest.approx(45.0)  # no overflow on a long outage


async def test_stream_reconnects_and_resubscribes_after_drops():
    # Live 2026-11-07: keepalive timeouts, handshake timeouts and resets. A drop no longer ends the run: the consumer
    # backs off, reconnects, sends the subscription again and keeps the rows of every connection.
    sub = {"op": "subscribe", "args": ["allLiquidation.BTCUSDT"]}
    ack = {"success": True, "ret_msg": "", "op": "subscribe"}
    fake = _FakeConnect(
        [
            [ack, WS["documented_bybit"], ConnectionResetError("Connection reset by peer")],
            TimeoutError("timed out during opening handshake"),
            [ack, WS["documented_bybit"]],
        ]
    )
    ticks = itertools.count(1_000)
    st = StreamStats(clock=lambda: float(next(ticks)))  # the collector passes rt.now
    rows = await _drain(
        liq._ws_consume(
            liq.BYBIT_WS_URL,
            sub,
            parse_bybit_liquidation,
            max_seconds=0.3,
            stats=st,
            error_of=liq._bybit_error,
            connect=fake,
            backoff_base=0.01,
        )
    )
    assert len(rows) == 2 and all(r["venue"] == "bybit" for r in rows)
    assert [json.loads(ws.sent[0]) for ws in fake.opened] == [sub, sub]  # resubscribed on the new connection
    # The last connection lived to the end of the window, so the backoff count starts over for the next run.
    assert (st.connects, st.reconnects, st.failures, st.consecutive_failures) == (2, 1, 2, 0)
    assert "opening handshake" in st.last_failure and st.last_failure_ts is not None
    assert st.connected is False and st.last_row_ts is not None and st.last_message_ts >= st.last_row_ts
    assert st.last_connect_ts > st.last_failure_ts  # stamps come from the injected clock only
    assert StreamStats().stamp() is None and "clock" not in st.as_dict()
    kw = fake.kwargs[0]
    assert (kw["open_timeout"], kw["ping_interval"], kw["ping_timeout"]) == (10.0, 20.0, 30.0)


async def test_binance_stream_survives_infinite_values():
    # json.loads accepts Infinity: T = Infinity used to raise OverflowError in the parser, and a parser exception fails
    # the whole collector run. Now such frames (and "inf" quantities) are dropped and the run keeps the good rows.
    good = json.dumps(_event())
    frames = [
        good.replace('"T": 1568014460893', '"T": Infinity'),
        good.replace('"z": "0.014"', '"z": "inf"'),
        good.replace('"ap": "9910"', '"ap": "Infinity"'),
        good,
    ]
    assert len(set(frames)) == 4  # every replacement applied
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(liq.BINANCE_WS_URL, None, parse_binance_force_order, max_seconds=0.1, stats=st, connect=_FakeConnect([frames]))
    )
    assert [(r["qty"], r["qty_src"]) for r in rows] == [(pytest.approx(0.014), "z")]
    assert st.frames == 4 and st.rows == 1 and st.failures == 0


async def test_okx_and_bybit_streams_survive_unexpected_shapes():
    # Before 2026-12-04 each odd frame raised from the parser, which _ws_consume propagates (a parser bug fails the
    # run): the connection closed and the rest of the window was not collected.
    okx_frames = [[1], {"arg": "x"}, _okx_msg(data=5), _okx_msg(_okx_inst(_OKX_DETAIL, inst_id=["x"])), _okx_msg(_okx_inst(_OKX_DETAIL))]
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(
            liq.OKX_WS_URL,
            None,
            lambda ev: parse_okx_liquidation(ev, _OKX_SPECS),
            max_seconds=0.1,
            stats=st,
            connect=_FakeConnect([okx_frames]),
        )
    )
    assert [r["symbol"] for r in rows] == ["BTC-USDT-SWAP"] and st.frames == 5 and st.failures == 0
    bybit_frames = [json.dumps("allLiquidation.BTCUSDT"), [1], _bybit_msg(data=5), _bybit_msg(_BYBIT_ITEM)]
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(liq.BYBIT_WS_URL, None, parse_bybit_liquidation, max_seconds=0.1, stats=st, connect=_FakeConnect([bybit_frames]))
    )
    assert [r["symbol"] for r in rows] == ["BTCUSDT"] and st.frames == 4 and st.failures == 0


async def test_stream_skips_a_frame_nested_too_deep_for_json_loads():
    # json.loads raises RecursionError (not a ValueError) on deep nesting: such a frame from a venue or a proxy used to
    # escape _ws_consume as a "parser bug" and end the run. Now it is skipped like a non-JSON "pong".
    with pytest.raises(RecursionError):
        json.loads("[" * 100_000)
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(
            liq.BINANCE_WS_URL,
            None,
            parse_binance_force_order,
            max_seconds=0.1,
            stats=st,
            connect=_FakeConnect([["[" * 100_000, json.dumps(_event())]]),
        )
    )
    assert [(r["qty"], r["qty_src"]) for r in rows] == [(pytest.approx(0.014), "z")]
    assert st.frames == 2 and st.rows == 1 and st.failures == 0


async def test_every_stream_connects_over_ipv4(monkeypatch):
    # 2026-11-25: Bybit, OKX and Coinbase resolve to IPv6 first on the server and dropped together several times an
    # hour, Binance (IPv4 only) almost never; the IPv4 switch is the test of that. Each public stream asks for AF_INET.
    import socket

    import websockets

    from tradedesk.providers import orderbook_stream as obs

    fake = _FakeConnect([], default=[])
    monkeypatch.setattr(websockets, "connect", fake)
    await _drain(liq.binance_liquidation_stream(max_seconds=0.02))
    await _drain(liq.bybit_liquidation_stream(["BTCUSDT"], max_seconds=0.02))
    await _drain(liq.okx_liquidation_stream({}, max_seconds=0.02))
    await _drain(obs.coinbase_book_stream(["BTC-USD"], max_seconds=0.02, stats=obs.StreamGroup()))
    assert len(fake.kwargs) == 4
    assert [kw.get("family") for kw in fake.kwargs] == [socket.AF_INET] * 4


def test_the_socket_module_is_used_only_for_the_address_family_constant():
    # test_network_boundary.py allows `import socket` in this file for WS_FAMILY alone: no socket may be opened here.
    import inspect
    import re

    source = inspect.getsource(liq)
    assert set(re.findall(r"\bsocket\.(\w+)", source)) == {"AF_INET"}
    assert not re.search(r"^\s*from socket import", source, re.MULTILINE)


async def test_stream_stats_record_the_venue_address_of_the_connection():
    class _Addr(_FakeConnect):
        @contextlib.asynccontextmanager
        async def _cm(self, step):
            ws = _FakeWS(step)
            ws.remote_address = ("2600:9000::1", 443, 0, 0) if not self.opened else ("18.245.199.103", 443)
            self.opened.append(ws)
            yield ws

    class _Done(Exception):  # not a stream error: ends the run on the second connection, however slow the machine
        pass

    fake = _Addr([[ConnectionResetError("reset")], [_Done()]])
    st = StreamStats()
    with pytest.raises(_Done):  # a short window would expire before the reconnect on a loaded machine (2026-11-27)
        await _drain(liq._ws_consume(liq.BYBIT_WS_URL, None, lambda ev: [], max_seconds=60.0, stats=st, connect=fake, backoff_base=0.01))
    assert len(fake.opened) == 2 and st.peer == "18.245.199.103" and st.as_dict()["peer"] == "18.245.199.103"
    plain = StreamStats()  # a connection object without remote_address (the other fakes): no peer, no error
    await _drain(liq._ws_consume(liq.OKX_WS_URL, None, lambda ev: [], max_seconds=0.05, stats=plain, connect=_FakeConnect([[]])))
    assert plain.connects == 1 and plain.peer is None


async def test_stream_down_for_the_whole_window_fails_the_run_after_backing_off():
    fake = _FakeConnect([], default=TimeoutError("timed out during opening handshake"))
    st = StreamStats()
    with pytest.raises(TimeoutError, match="opening handshake"):
        await _drain(liq._ws_consume(liq.OKX_WS_URL, None, lambda ev: [], max_seconds=0.2, stats=st, connect=fake, backoff_base=0.02))
    # Backoff 0.02 x 2^(n-1) x [0.5, 1): a handful of attempts in 0.2 s, not a tight loop.
    assert 2 <= st.failures == len(fake.kwargs) <= 6
    assert st.connects == 0 and st.consecutive_failures == st.failures
    # The count carries over to the next run, whose first attempt waits (at most half the window) and still happens.
    fake.default = []
    assert await _drain(liq._ws_consume(liq.OKX_WS_URL, None, lambda ev: [], max_seconds=0.2, stats=st, connect=fake)) == []
    assert st.connects == 1 and st.reconnects == 1


async def test_stream_venue_error_message_counts_as_failure_and_reconnects():
    # A rejected Bybit subscription used to leave a silent connection for the whole window.
    bad = {"success": False, "ret_msg": "error:handler not found", "op": "subscribe"}
    fake = _FakeConnect([[bad], [{"success": True, "op": "subscribe"}, WS["documented_bybit"]]])
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(
            liq.BYBIT_WS_URL,
            {"op": "subscribe"},
            parse_bybit_liquidation,
            max_seconds=0.2,
            stats=st,
            error_of=liq._bybit_error,
            connect=fake,
            backoff_base=0.01,
        )
    )
    assert len(rows) == 1 and st.failures == 1 and st.reconnects == 1
    assert st.last_failure.startswith("StreamError: bybit subscribe: error:handler not found")
    assert liq._okx_error({"event": "error", "code": "60012", "msg": "Invalid request"}) == "okx error 60012: Invalid request"
    assert liq._okx_error(WS["okx_messages"][0]) is None  # the port notice is not an error


async def test_stream_sends_heartbeat_when_quiet_and_resets_backoff_once_stable():
    # OKX closes a connection that pushed nothing for 30 s unless it gets "ping"; its "pong" is not JSON.
    fake = _FakeConnect([ConnectionResetError("reset"), ["pong"]])
    st = StreamStats()
    rows = await _drain(
        liq._ws_consume(
            liq.OKX_WS_URL,
            {"op": "subscribe"},
            lambda ev: [],
            max_seconds=0.6,
            stats=st,
            heartbeat="ping",
            connect=fake,
            backoff_base=0.01,
            stable_seconds=0.05,
            heartbeat_seconds=0.03,
        )
    )
    ws = fake.opened[0]
    assert rows == [] and ws.sent[0] == '{"op": "subscribe"}' and ws.sent.count("ping") >= 2  # loose: xdist load stretches timers
    assert st.failures == 1 and st.consecutive_failures == 0  # the connection stayed up past stable_seconds


async def test_stream_up_to_the_end_of_a_short_window_resets_backoff():
    # Default window 60 s = STABLE_SECONDS: a connection never lives stable_seconds inside one run, so the count used
    # to stay >= 1 after the first failure and every later run began with a backoff pause and a phantom reconnect.
    fake = _FakeConnect([], default=[])
    st = StreamStats(consecutive_failures=3)
    for _ in range(2):
        await _drain(
            liq._ws_consume(
                liq.OKX_WS_URL, None, lambda ev: [], max_seconds=0.1, stats=st, connect=fake, backoff_base=0.01, stable_seconds=0.6
            )
        )
        assert st.consecutive_failures == 0
    assert (st.connects, st.reconnects, st.failures) == (2, 1, 0)  # only the first run followed a failure


async def test_stream_parser_bug_is_not_counted_as_a_dropped_link():
    def parser(ev):
        raise KeyError("bug")

    fake = _FakeConnect([[{"data": []}]])
    st = StreamStats()
    with pytest.raises(KeyError):
        await _drain(liq._ws_consume(liq.OKX_WS_URL, None, parser, max_seconds=0.2, stats=st, connect=fake))
    assert st.failures == 0 and st.connects == 1 and st.connected is False


# ---------- hourly connection journal (liquidation_stream_hour) ----------

H0 = 1_794_000_000 // 3600 * 3600  # a UTC hour start (2026-11)


class _Clock:
    """The injected clock (``rt.now`` in the collector), moved only by the fake stream below."""

    def __init__(self, t: float):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


class _TimedWS(_FakeWS):
    """Frames given as ``(seconds, frame)`` move the fake clock by ``seconds`` before recv() returns (or raises) them."""

    def __init__(self, frames, clock):
        super().__init__(frames)
        self.clock = clock

    async def recv(self):
        if self.frames and isinstance(self.frames[0], tuple):
            dt, frame = self.frames.pop(0)
            self.clock.t += dt
            self.frames.insert(0, frame)
        return await super().recv()


class _TimedConnect(_FakeConnect):
    """``(seconds, exc)`` = a handshake that fails after ``seconds`` of the fake clock; a list = a timed connection."""

    def __init__(self, script, clock):
        super().__init__(script)
        self.clock = clock

    @contextlib.asynccontextmanager
    async def _cm(self, step):
        if isinstance(step, tuple):
            self.clock.t += step[0]
            raise step[1]
        ws = _TimedWS(step, self.clock)
        self.opened.append(ws)
        yield ws


ACK = {"success": True, "ret_msg": "", "op": "subscribe"}


async def test_stream_hours_drop_mid_window_lands_in_its_hour():
    # Window from H0+50:00: up 500 s (2 frames, 1 row), reset at H0+58:20; the next handshake fails at H1+03:20; the
    # third connection opens then and gets one frame 600 s later before the window ends.
    clock = _Clock(H0 + 3000)
    fake = _TimedConnect(
        [
            [(100, ACK), (200, WS["documented_bybit"]), (200, ConnectionResetError("reset"))],
            (300, TimeoutError("timed out during opening handshake")),
            [(600, ACK)],
        ],
        clock,
    )
    st = StreamStats(clock=clock)
    rows = await _drain(
        liq._ws_consume(liq.BYBIT_WS_URL, None, parse_bybit_liquidation, max_seconds=3.0, stats=st, connect=fake, backoff_base=0.01)
    )  # real-time budget is generous: 0.3 s flaked on a loaded server (third connection not reached before the deadline)
    assert len(rows) == 1 and (st.frames, st.rows, st.failures, st.reconnects) == (3, 1, 2, 1)
    hours = st.take_hours()
    h1 = H0 + 3600
    assert hours[H0] == {"connected_s": 500, "frames": 2, "rows": 1, "failures": 1, "reconnects": 0}
    # The drop: H1 is connected only from 03:20 to 13:20 (600 s of 3600 = 17 %), with the failed handshake in it.
    assert hours[h1] == {"connected_s": 600, "frames": 1, "rows": 0, "failures": 1, "reconnects": 1}
    assert st.take_hours() == {} and st.connected_since is None  # taken once; nothing left open
    assert "hours" not in st.as_dict() and st.as_dict()["frames"] == 3  # system_health gets totals, not the tally


async def test_stream_hours_without_clock_stay_empty():
    fake = _FakeConnect([[ACK, WS["documented_bybit"]]])
    st = StreamStats()
    await _drain(liq._ws_consume(liq.BYBIT_WS_URL, None, parse_bybit_liquidation, max_seconds=0.1, stats=st, connect=fake))
    assert (st.frames, st.rows) == (2, 1) and st.take_hours() == {}


def test_stream_hours_open_connection_is_credited_up_to_now_once():
    clock = _Clock(H0 + 3500)
    st = StreamStats(clock=clock, connected_since=clock.t)
    clock.t += 200
    assert st.take_hours() == {
        H0: {"connected_s": 100, "frames": 0, "rows": 0, "failures": 0, "reconnects": 0},
        H0 + 3600: {"connected_s": 100, "frames": 0, "rows": 0, "failures": 0, "reconnects": 0},
    }
    clock.t += 50
    st.close_segment()  # the rest of the connection, not counted twice
    assert st.take_hours()[H0 + 3600]["connected_s"] == 50


async def _journal(rt, exchange="bybit") -> dict[int, tuple]:
    cur = await rt.store.conn.execute(
        "SELECT hour_ts, connected_s, frames, rows, failures, reconnects FROM liquidation_stream_hour WHERE exchange = ?", (exchange,)
    )
    return {r[0]: tuple(r[1:]) for r in await cur.fetchall()}


async def test_collector_journals_hours_split_at_the_boundary_and_adds_on_rerun(state, tmp_path, monkeypatch):
    clock = _Clock(H0 + 3500)
    fake = _TimedConnect([[(200, ACK)], [(200, ACK), (0, WS["documented_bybit"])]], clock)
    consume = liq._ws_consume
    monkeypatch.setattr(liq, "_ws_consume", lambda *a, **kw: consume(*a, **kw, connect=fake))
    rt = await _job_rt(state, tmp_path)
    rt.settings = dataclasses.replace(
        rt.settings,
        collector_enabled=True,
        collect_liquidations_enabled=True,
        collect_liquidations_venues="bybit",
        collect_liquidations_window_seconds=0.15,
    )
    rt.now = lambda: datetime.fromtimestamp(clock.t, UTC)
    try:
        job = next(j for j in build_default_scheduler(rt).jobs if j.name == "liquidations:bybit")
        # Run 1: open at H0+58:20, one frame at H1+01:40, quiet to the end: 100 s in each hour.
        assert await job.fn(rt) == 0
        assert await _journal(rt) == {H0: (100.0, 0, 0, 0, 0), H0 + 3600: (100.0, 1, 0, 0, 0)}
        # Run 2 in the same hour: added to the stored row, not written over it.
        assert await job.fn(rt) == 1
        assert await _journal(rt) == {H0: (100.0, 0, 0, 0, 0), H0 + 3600: (300.0, 3, 1, 0, 0)}
        assert job.metrics.stream.hours == {}
    finally:
        await rt.aclose()


async def test_store_sums_every_counter_of_a_rewritten_hour(state, tmp_path):
    rt = await _job_rt(state, tmp_path)
    first = {"connected_s": 100.5, "frames": 3, "rows": 2, "failures": 1, "reconnects": 1}
    second = {"connected_s": 200.25, "frames": 5, "rows": 7, "failures": 2, "reconnects": 3}
    try:
        assert await rt.store.add_liquidation_stream_hours("bybit", {H0: first}) == 1
        assert await rt.store.add_liquidation_stream_hours("bybit", {H0: second, H0 + 3600: second}) == 2
        assert await rt.store.add_liquidation_stream_hours("bybit", {}) == 0
        journal = await _journal(rt)
        assert journal[H0][0] == pytest.approx(300.75) and journal[H0][1:] == (8, 9, 3, 4)  # summed, not overwritten
        assert journal[H0 + 3600][1:] == (5, 7, 2, 3)
        assert await _journal(rt, "okx") == {}  # keyed by exchange too
    finally:
        await rt.aclose()


async def test_collector_journals_a_failed_run_and_keeps_tallies_when_the_write_fails(state, tmp_path, caplog):
    caplog.set_level("WARNING", logger="tradedesk.collector")
    rt = await _job_rt(state, tmp_path)
    clock = _Clock(H0 + 600)
    st = StreamStats(clock=clock)

    async def down(_rt, stats):  # the venue refused every connection in the window
        stats.failures += 2
        stats.count("failures", clock.t)
        stats.count("failures", clock.t + 30)
        raise TimeoutError("timed out during opening handshake")

    try:
        with pytest.raises(TimeoutError):
            await sched_mod._liquidation_window(rt, exchange="okx", fn=down, stats=st)
        assert await _journal(rt, "okx") == {H0: (0.0, 0, 0, 2, 0)}

        async def ok(_rt, stats):
            stats.count("frames", clock.t)
            return 0

        async def broken(*_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        real = rt.store.add_liquidation_stream_hours
        rt.store.add_liquidation_stream_hours = broken
        assert await sched_mod._liquidation_window(rt, exchange="okx", fn=ok, stats=st) == 0  # the run's result stands
        assert st.hours[H0]["frames"] == 1 and "journal okx not written" in caplog.text
        rt.store.add_liquidation_stream_hours = real
        await sched_mod._liquidation_window(rt, exchange="okx", fn=ok, stats=st)
        assert await _journal(rt, "okx") == {H0: (0.0, 2, 0, 2, 0)}  # the kept tally is written by the next run
    finally:
        await rt.aclose()


def test_venue_error_text_is_clipped():
    long = "x" * 5000
    assert len(liq._bybit_error({"success": False, "op": "subscribe", "ret_msg": long})) <= liq.ERROR_TEXT_MAX
    assert len(liq._okx_error({"event": "error", "code": "1", "msg": long})) <= liq.ERROR_TEXT_MAX


async def test_bybit_and_okx_streams_pass_heartbeat_and_error_check(monkeypatch):
    seen = {}

    async def fake(url, subscribe, parser, **kw):
        seen[url] = kw
        for row in ():
            yield row

    monkeypatch.setattr(liq, "_ws_consume", fake)
    st = StreamStats()
    await _drain(liq.bybit_liquidation_stream(["BTCUSDT"], stats=st))
    await _drain(liq.okx_liquidation_stream({}, stats=st))
    await _drain(liq.binance_liquidation_stream(stats=st))
    assert json.loads(seen[liq.BYBIT_WS_URL]["heartbeat"]) == {"op": "ping"} and seen[liq.BYBIT_WS_URL]["error_of"] is liq._bybit_error
    assert seen[liq.OKX_WS_URL]["heartbeat"] == "ping" and seen[liq.OKX_WS_URL]["error_of"] is liq._okx_error
    assert all(kw["stats"] is st for kw in seen.values()) and "heartbeat" not in seen[liq.BINANCE_WS_URL]


async def test_liquidation_jobs_get_their_stream_stats_in_system_health(state, tmp_path, monkeypatch):
    monkeypatch.delenv("TRADEDESK_COLLECT_LIQUIDATIONS_VENUES", raising=False)
    monkeypatch.setenv("TRADEDESK_COLLECT_LIQUIDATIONS_ENABLED", "1")
    rt = Runtime(
        dataclasses.replace(Settings.from_env(), collector_enabled=True, db_path=str(tmp_path / "liq.sqlite")),
        transports=make_transports(state),
        exchange_factory=FakeEx,
    )
    rt.now = lambda: NOW
    await rt.store.init()
    full = build_default_scheduler(rt)
    liq_jobs = [j for j in full.jobs if j.name.startswith("liquidations:")]
    assert len(liq_jobs) == 3 and len({id(j.metrics.stream) for j in liq_jobs}) == 3
    assert all(isinstance(j.metrics.stream, StreamStats) and j.fn.keywords["stats"] is j.metrics.stream for j in liq_jobs)
    assert all(j.metrics.stream.stamp() == NOW.timestamp() for j in liq_jobs)  # stamps follow rt.now
    # Only the bybit job is started (the real one would open a socket); its counters reach system_health.
    bybit = next(j for j in liq_jobs if j.name == "liquidations:bybit")
    bybit.metrics.stream.failures, bybit.metrics.stream.last_failure = 4, "ConnectionClosedError: keepalive ping timeout"

    async def quiet(_rt):
        return 0

    bybit.fn = quiet
    sched = sched_mod.Scheduler(rt, [bybit])
    monkeypatch.setattr("tradedesk.collector.build_default_scheduler", lambda _rt: sched)
    srv, _ = build_server(rt)
    try:
        data = await _call(srv, "system_health")
        rows = {j["name"]: j for j in data["data"]["collector"]}
        stream = rows["liquidations:bybit"]["stream"]
        assert stream["failures"] == 4 and "keepalive" in stream["last_failure"]
        assert {"connects", "reconnects", "consecutive_failures", "last_message_ts", "last_row_ts"} <= set(stream)
        assert "clock" not in stream
        # 2026-11-12 review: heartbeat replies refresh last_message_ts, so a fresh one is no proof of a live subscription.
        async with Client(srv) as c:
            desc = next(t.description for t in (await c.list_tools()).tools if t.name == "system_health")
        assert "is a quiet market" not in desc
        assert "silently stopped the subscription" in desc and "rejected subscribe is counted in failures" in desc
    finally:
        await sched.stop()
        await rt.aclose()


async def test_scheduler_survives_a_stray_cancelled_error(state, tmp_path):
    # A CancelledError raised inside a job (not a cancel of the job's task) used to end the loop for good, silently.
    rt = await _job_rt(state, tmp_path)
    outcomes: list = [asyncio.CancelledError("inner"), 3]

    async def job(_rt):
        out = outcomes.pop(0) if outcomes else 0
        if isinstance(out, BaseException):
            raise out
        return out

    sched = sched_mod.Scheduler(rt, [sched_mod.PeriodicJob(name="stray", period_seconds=0, fn=job)])
    try:
        await sched.start()
        await wait_until(lambda: sched.jobs[0].metrics.successes > 0)
        m = sched.jobs[0].metrics
        assert m.failures == 1 and m.last_failure == "CancelledError: inner" and m.stream is None
    finally:
        await sched.stop()  # a real cancel still stops it
        assert sched._tasks == []
        await rt.aclose()


@pytest.mark.parametrize("how", ["stop", "cancel"])
async def test_scheduler_cancel_while_a_job_is_running_exits_cleanly(state, tmp_path, how):
    # The cancel lands inside job.fn (a liquidation stream mid-window), not in the pause between runs.
    rt = await _job_rt(state, tmp_path)
    started = asyncio.Event()

    async def blocking(_rt):
        started.set()
        await asyncio.Event().wait()

    sched = sched_mod.Scheduler(rt, [sched_mod.PeriodicJob(name="blocking", period_seconds=0, fn=blocking)])
    try:
        await sched.start()
        await asyncio.wait_for(started.wait(), 5)
        if how == "stop":
            await asyncio.wait_for(sched.stop(), 5)
            assert sched._tasks == []
        else:  # a direct cancel of the task without _stop (event loop shutdown)
            task = sched._tasks[0]
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert task.cancelled()
        assert sched.jobs[0].metrics.failures == 0
    finally:
        await sched.stop()
        await rt.aclose()


# ---------- MCP summary tool ----------


async def _rt(state, tmp_path) -> Runtime:
    rt = Runtime(
        Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=str(tmp_path / "liq.sqlite")),
        transports=make_transports(state),
        exchange_factory=FakeEx,
    )
    rt.now = lambda: NOW
    assert rt.store is not None
    await rt.store.init()
    return rt


async def test_liquidations_summary_nothing_collected_is_not_ok(state, tmp_path):
    # BACKLOG 6.53: an empty store answered ok=true "count 0", the same as a quiet window. A row of another venue, one
    # stamped in the future (clock skew) and one with a text ts do not count as collected for the venue asked.
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10)
        assert env["ok"] is False and env["data"] is None
        (m,) = env["missing"]
        assert m["field"] == "liquidations" and m["reason"] == "data_unavailable"
        assert "nothing collected" in m["detail"] and "any venue" in m["detail"]
        await rt.store.init()  # the session's lifespan closed the store
        await rt.store.insert_liquidations([_liq_row(now_ts - 3600, "bybit"), _liq_row(now_ts + 600, "okx")])
        await rt.store.conn.execute(
            "INSERT INTO liquidations (ts, venue, symbol, side, qty, price, notional_usd) VALUES ('abc','okx','X','buy',1,1,1)"
        )
        await rt.store.conn.commit()
        okx = await _call(srv, "liquidations_summary", window_minutes=10, venue="okx")
        assert okx["ok"] is False and "venue 'okx'" in okx["missing"][0]["detail"]
        assert "collector off" in okx["missing"][0]["detail"]
        # An id no row is stored under ('binance' is the collector job's name; the filter is case-sensitive) is named as
        # unknown rather than blamed on the collector.
        for bad in ("binance", "Bybit"):
            env = await _call(srv, "liquidations_summary", window_minutes=10, venue=bad)
            (m,) = env["missing"]
            assert env["ok"] is False and m["detail"].startswith(f"unknown venue '{bad}'")
            assert "binanceusdm, bybit, okx" in m["detail"] and "collector off" not in m["detail"]
        bybit = await _call(srv, "liquidations_summary", window_minutes=10, venue="bybit", symbol="ETHUSDT")
        assert bybit["ok"] is True and bybit["data"]["count"] == 0 and bybit["data"]["last_stored_ts"] == now_ts - 3600
    finally:
        await rt.aclose()


async def _open_hour(rt, exchange: str, hour_ts: int, connected_s: float = 3000.0) -> None:
    await rt.store.add_liquidation_stream_hours(exchange, {hour_ts: {"connected_s": connected_s, "frames": 10}})


async def test_liquidations_summary_quiet_window_has_no_staleness_warning(state, tmp_path):
    # A Bybit row 40 min ago, the link open this hour: a normal quiet 10-minute window (Bybit's venue-wide gaps reached
    # 2.8 h in our store), so ok=true, count 0, the newest row's time and no warning.
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations([_liq_row(now_ts - 2400, "bybit"), _liq_row(now_ts - 30, "okx")])
    await _open_hour(rt, "bybit", now_ts // 3600 * 3600)
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10, venue="bybit")
        assert env["ok"] is True and env["missing"] == [] and env["warnings"] == []
        d = env["data"]
        assert d["count"] == 0 and d["imbalance"] is None and d["total_notional_usd"] == 0.0
        assert d["last_stored_ts"] == now_ts - 2400 and d["last_link_hour_ts"] == now_ts // 3600 * 3600
        # The symbol filter is ignored for the check: OKX has a row inside the window, only ETH is quiet.
        okx = await _call(srv, "liquidations_summary", window_minutes=10, venue="okx", symbol="ETH-USDT-SWAP")
        assert okx["ok"] is True and okx["data"]["last_stored_ts"] == now_ts - 30 and okx["warnings"] == []
        assert okx["data"]["last_link_hour_ts"] is None
    finally:
        await rt.aclose()


async def test_liquidations_summary_stale_feed_without_journal_warns(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations([_liq_row(now_ts - 3 * 86400, "binanceusdm"), _liq_row(now_ts - 5 * 3600, "bybit")])
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=60)
        assert env["ok"] is True and env["data"]["count"] == 0 and env["missing"] == []
        assert env["data"]["last_stored_ts"] == now_ts - 5 * 3600 and env["warnings"] == []  # 5 h: under the 6 h threshold
        old = await _call(srv, "liquidations_summary", window_minutes=60, venue="binanceusdm")
        assert old["ok"] is True and old["data"]["last_stored_ts"] == now_ts - 3 * 86400
        (w,) = old["warnings"]
        assert w.startswith("No liquidation stored for venue 'binanceusdm' for 3.0 days (newest row at 2026-10-07 13:07 UTC)")
        assert "cannot be told apart from rows alone" in w
    finally:
        await rt.aclose()


async def test_liquidations_summary_journal_tells_stopped_from_quiet(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    hour = now_ts // 3600 * 3600
    await rt.store.insert_liquidations([_liq_row(now_ts - 4 * 3600, "binanceusdm"), _liq_row(now_ts - 7 * 3600, "bybit")])
    await _open_hour(rt, "binance", hour - 4 * 3600)  # the link last open four hours ago: stopped
    await _open_hour(rt, "bybit", hour)  # open this hour, no row for 7 h: up, but nothing came
    await _open_hour(rt, "okx", hour + 7200)  # a future hour (clock skew, another writer) is not read
    await _open_hour(rt, "binance", hour, connected_s=0.0)  # failed connects only: not an open link
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=60, venue="binanceusdm")
        assert env["ok"] is True and env["data"]["last_link_hour_ts"] == hour - 4 * 3600
        (w,) = env["warnings"]
        assert "for 4.0 h" in w and "no open link after 2026-10-10 10:00 UTC" in w and "looks stopped" in w
        # A 24 h window with a symbol filter holds the venue's 4 h old row, but the link is down: part of it is uncovered.
        part = await _call(srv, "liquidations_summary", window_minutes=1440, venue="binanceusdm", symbol="ETHUSDT")
        assert part["ok"] is True and part["data"]["count"] == 0
        (w,) = part["warnings"]
        assert w.startswith("The window is not fully covered for venue 'binanceusdm'") and "looks stopped" in w
        # The stop note already names it, so no second coverage warning; the numbers are still there. The journal starts
        # in its first hour (09:00, 3,000 s connected) at 09:10; checked to 12:52.
        (c,) = part["data"]["link_coverage"]
        assert c["exchange"] == "binance" and c["connected_s"] == 3000 and c["not_connected_s"] == 3 * 3600 + 42 * 60 - 3000
        assert c["down_run_h"] == 2 and c["down_run_from_ts"] == hour - 3 * 3600
        up = await _call(srv, "liquidations_summary", window_minutes=60, venue="bybit")
        assert up["data"]["last_link_hour_ts"] == hour
        (w,) = up["warnings"]
        assert "for 7.0 h" in w and "link open in the hour from 2026-10-10 13:00 UTC" in w and "quiet market" in w
        assert "stream was up" not in w
        # Every venue: the newest row (Binance, 4 h) and the newest open hour of any job (Bybit's; OKX's is in the future).
        every = await _call(srv, "liquidations_summary", window_minutes=60)
        assert every["data"]["last_stored_ts"] == now_ts - 4 * 3600 and every["data"]["last_link_hour_ts"] == hour
        assert every["warnings"] == []
    finally:
        await rt.aclose()


@pytest.mark.parametrize("method", ["liquidations_last_ts", "liquidation_stream_last_hour"])
async def test_liquidations_summary_extra_read_failure_goes_to_missing(state, tmp_path, monkeypatch, method):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations([_liq_row(now_ts - 3600, "bybit")])

    async def boom(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(rt.store, method, boom)
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10)
        assert env["ok"] is True and env["data"]["count"] == 0
        (m,) = env["missing"]
        assert m["reason"] == "backend_error" and "disk I/O error" in m["detail"]
        assert len(env["warnings"]) == 1
        if method == "liquidations_last_ts":
            assert m["field"] == "last_stored_ts" and env["data"]["last_stored_ts"] is None
        else:
            assert m["field"] == "last_link_hour_ts" and env["data"]["last_stored_ts"] == now_ts - 3600
    finally:
        await rt.aclose()


async def _journal_day(rt, hour: int, down: dict[str, range] | None = None) -> None:
    """25 h of journal for every collector exchange up to the current hour (3,550 s each: an hourly restart), the current
    one (NOW is 13:07) written up to 13:04; hours in ``down`` (exchange -> hour starts) have no row."""
    down = down or {}
    for ex in ("binance", "bybit", "okx"):
        hours = {h: {"connected_s": 3550.0, "frames": 10} for h in range(hour - 25 * 3600, hour, 3600) if h not in down.get(ex, ())}
        hours[hour] = {"connected_s": 4 * 60.0, "frames": 1}
        await rt.store.add_liquidation_stream_hours(ex, hours)


async def test_liquidations_summary_empty_window_reports_link_coverage_per_exchange(state, tmp_path):
    # Item 565: Bybit's stream was down for 6 h inside a 24 h window and has come back. A symbol filter keeps the window
    # empty while the venues have recent rows, so the staleness note is silent; only the journal's coverage can tell that
    # Bybit's hours were not collected. Binance and OKX were up: one live exchange must not hide the dead one.
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    hour = now_ts // 3600 * 3600
    await rt.store.insert_liquidations([_liq_row(now_ts - 600, "binanceusdm"), _liq_row(now_ts - 900, "bybit")])
    await _journal_day(rt, hour, down={"bybit": range(hour - 9 * 3600, hour - 3 * 3600, 3600)})
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=1440, symbol="NOSUCHUSDT")
        assert env["ok"] is True and env["data"]["count"] == 0 and env["missing"] == []
        cov = {c["exchange"]: c for c in env["data"]["link_coverage"]}
        assert set(cov) == {"binance", "bybit", "okx"}
        assert cov["bybit"]["checked_s"] == 86_400 - 900 and cov["bybit"]["pending_s"] == 900 and cov["bybit"]["unknown_s"] == 0
        assert cov["bybit"]["not_connected_s"] >= 6 * 3600 and cov["binance"]["connected_fraction"] > 0.98
        (w,) = env["warnings"]
        assert "no open link for a material part of the window (bybit 6." in w and "binance" not in w and "okx" not in w
        # Per venue: Bybit warns, Binance does not, and only the venue's own exchange is reported.
        by = await _call(srv, "liquidations_summary", window_minutes=1440, venue="bybit", symbol="NOSUCHUSDT")
        assert [c["exchange"] for c in by["data"]["link_coverage"]] == ["bybit"] and len(by["warnings"]) == 1
        bn = await _call(srv, "liquidations_summary", window_minutes=1440, venue="binanceusdm", symbol="NOSUCHUSDT")
        assert [c["exchange"] for c in bn["data"]["link_coverage"]] == ["binance"] and bn["warnings"] == []
    finally:
        await rt.aclose()


async def test_liquidations_summary_names_one_exchange_down_4h_inside_a_day(state, tmp_path):
    # Review C of item 565, finding 1: OKX down 05:00-09:00 inside a 24 h window and back, the others up, no venue
    # filter. 4.2 h of 23.8 h is under the 20 % share, so only the run of whole hours under 30 min names it.
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    hour = now_ts // 3600 * 3600
    await rt.store.insert_liquidations([_liq_row(now_ts - 600, "binanceusdm"), _liq_row(now_ts - 900, "okx")])
    await _journal_day(rt, hour, down={"okx": range(hour - 8 * 3600, hour - 4 * 3600, 3600)})
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=1440, symbol="NOSUCHUSDT")
        okx = {c["exchange"]: c for c in env["data"]["link_coverage"]}["okx"]
        assert okx["not_connected_s"] == 15_300 and okx["not_connected_s"] < 0.2 * okx["checked_s"]
        (w,) = env["warnings"]
        assert "(okx 4.2 h of 23.8 h checked, 4 whole UTC hours in a row from 2026-10-10 05:00 UTC each under 30 min" in w
    finally:
        await rt.aclose()


async def test_liquidations_summary_all_exchanges_stopped_without_filter_warns_once(state, tmp_path):
    # Review C of item 565, finding 5: with no venue filter and every exchange down for 4 h, the stop note names it (the
    # newest connected hour of all exchanges is old) and the coverage warning is not repeated; its numbers stay.
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    hour = now_ts // 3600 * 3600
    await rt.store.insert_liquidations([_liq_row(now_ts - 5 * 3600, v) for v in ("binanceusdm", "bybit", "okx")])
    for ex in ("binance", "bybit", "okx"):
        hours = {h: {"connected_s": 3550.0, "frames": 10} for h in range(hour - 25 * 3600, hour - 4 * 3600, 3600)}
        await rt.store.add_liquidation_stream_hours(ex, hours)
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=1440, symbol="NOSUCHUSDT")
        assert env["ok"] is True and env["data"]["count"] == 0 and env["data"]["last_link_hour_ts"] == hour - 5 * 3600
        (w,) = env["warnings"]
        assert w.startswith("The window is not fully covered for any venue") and "looks stopped" in w
        assert "material part" not in w
        cov = env["data"]["link_coverage"]
        assert [c["exchange"] for c in cov] == ["binance", "bybit", "okx"]
        assert all(c["down_run_h"] == 3 and c["not_connected_s"] > 4 * 3600 for c in cov)
    finally:
        await rt.aclose()


async def test_liquidations_summary_healthy_journal_gives_no_coverage_warning(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations([_liq_row(now_ts - 600, "okx")])
    await _journal_day(rt, now_ts // 3600 * 3600)
    srv, _ = build_server(rt)
    try:
        for minutes in (10, 60, 360, 1440):
            env = await _call(srv, "liquidations_summary", window_minutes=minutes, symbol="NOSUCHUSDT")
            assert env["ok"] is True and env["warnings"] == [] and env["missing"] == []
            assert all(c["not_connected_s"] < 3600 for c in env["data"]["link_coverage"])
    finally:
        await rt.aclose()


async def test_liquidations_summary_coverage_read_failure_goes_to_missing(state, tmp_path, monkeypatch):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations([_liq_row(now_ts - 3600, "bybit")])
    await _journal_day(rt, now_ts // 3600 * 3600)

    async def boom(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rt.store, "liquidation_stream_window", boom)
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=1440, venue="bybit", symbol="NOSUCHUSDT")
        assert env["ok"] is True and env["data"]["count"] == 0
        assert env["data"]["link_coverage"] is None and env["data"]["last_stored_ts"] == now_ts - 3600
        assert env["data"]["last_link_hour_ts"] == now_ts // 3600 * 3600
        (m,) = env["missing"]
        assert m["field"] == "link_coverage" and m["reason"] == "backend_error" and "database is locked" in m["detail"]
        (w,) = env["warnings"]
        assert "could not be read" in w and "unknown" in w
    finally:
        await rt.aclose()


async def test_liquidations_summary_aggregates(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    # Three liquidations in the trailing 10 minutes: two longs flushed, one short squeezed.
    await rt.store.insert_liquidations(
        [
            {
                "ts": now_ts - 60,
                "venue": "binanceusdm",
                "symbol": "BTCUSDT",
                "side": "sell",
                "qty": 1.0,
                "price": 60_000.0,
                "notional_usd": 60_000.0,
            },
            {
                "ts": now_ts - 120,
                "venue": "binanceusdm",
                "symbol": "BTCUSDT",
                "side": "sell",
                "qty": 2.0,
                "price": 60_000.0,
                "notional_usd": 120_000.0,
            },
            {
                "ts": now_ts - 90,
                "venue": "binanceusdm",
                "symbol": "ETHUSDT",
                "side": "buy",
                "qty": 10.0,
                "price": 3_000.0,
                "notional_usd": 30_000.0,
            },
        ]
    )
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10, top_n=5)
        d = env["data"]
        assert d["count"] == 3
        assert d["total_notional_usd"] == 210_000
        assert d["sell_notional_usd"] == 180_000
        assert d["buy_notional_usd"] == 30_000
        # imbalance = (buy - sell) / total = -150000 / 210000 ≈ -0.7143
        assert d["imbalance"] == pytest.approx(-0.7143, abs=1e-4)
        syms = {s["symbol"] for s in d["per_symbol"]}
        assert syms == {"BTCUSDT", "ETHUSDT"}
        # Top entry should be the biggest sell print.
        assert d["top"][0]["symbol"] == "BTCUSDT" and d["top"][0]["notional_usd"] == 120_000
        assert any("lower bound" in w for w in env["warnings"])  # Binance: one liquidation per symbol per second
    finally:
        await rt.aclose()


async def test_liquidations_summary_warns_okx_lower_bound(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    row = {
        "ts": now_ts - 30,
        "venue": "okx",
        "symbol": "ETH-USDT-SWAP",
        "side": "buy",
        "qty": 28.8,
        "price": 2345.12,
        "notional_usd": 67_539.5,
    }
    await rt.store.insert_liquidations([row])
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10)
        assert env["data"]["count"] == 1 and env["data"]["buy_notional_usd"] == 67_540
        assert any("OKX" in w for w in env["warnings"]) and not any("Binance" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_liquidations_summary_filters_by_symbol(state, tmp_path):
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations(
        [
            {
                "ts": now_ts - 30,
                "venue": "binanceusdm",
                "symbol": "BTCUSDT",
                "side": "sell",
                "qty": 1.0,
                "price": 60_000.0,
                "notional_usd": 60_000.0,
            },
            {
                "ts": now_ts - 30,
                "venue": "binanceusdm",
                "symbol": "ETHUSDT",
                "side": "buy",
                "qty": 10.0,
                "price": 3_000.0,
                "notional_usd": 30_000.0,
            },
        ]
    )
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=10, symbol="BTCUSDT")
        d = env["data"]
        assert d["count"] == 1 and d["sell_notional_usd"] == 60_000
    finally:
        await rt.aclose()


def _liq_row(ts: int, venue: str = "binanceusdm", qty_src: str | None = None) -> dict:
    row = {"ts": ts, "venue": venue, "symbol": "BTCUSDT", "side": "sell", "qty": 1.0, "price": 60_000.0, "notional_usd": 60_000.0}
    return row if qty_src is None else {**row, "qty_src": qty_src}


async def test_liquidations_summary_flags_binance_rows_of_the_old_parser(state, tmp_path):
    # Binance rows without qty_src were written by the `l` parser (before 2026-11-28): the warning names how many, and
    # it is gone once the window holds only rows of the fixed parser. Unmarked Bybit / OKX rows are not flagged.
    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations(
        [_liq_row(now_ts - 3000), _liq_row(now_ts - 2900), _liq_row(now_ts - 60, qty_src="z"), _liq_row(now_ts - 30, "bybit")]
    )
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "liquidations_summary", window_minutes=60)
        assert env["ok"] is True and env["data"]["count"] == 4
        (w,) = [w for w in env["warnings"] if "old parser" in w]
        assert w.startswith("2 of 3 Binance liquidation rows") and "understated" in w and "shorts" in w
        recent = await _call(srv, "liquidations_summary", window_minutes=10)
        assert recent["data"]["count"] == 2 and not any("old parser" in w for w in recent["warnings"])
        bybit = await _call(srv, "liquidations_summary", window_minutes=60, venue="bybit")
        assert bybit["data"]["count"] == 1 and not any("old parser" in w for w in bybit["warnings"])
    finally:
        await rt.aclose()


def test_binance_understated_helpers_are_pure():
    rows = [_liq_row(1), _liq_row(2, qty_src="z"), _liq_row(3, qty_src="q"), _liq_row(4, "bybit"), _liq_row(5, "okx")]
    assert binance_understated(rows) == 1 and binance_understated([]) == 0
    note = binance_understated_note(1, 3)
    # Worded by parser, not by date: the old code keeps writing unmarked rows after 2026-11-28 until the deploy.
    assert note.startswith("1 of 3 Binance liquidation rows here were written by the old parser (before its 2026-11-28 fix was deployed")
    assert binance_understated_note().startswith("Binance liquidation rows here were written by the old parser")


async def test_liquidation_rule_metrics_note_old_binance_rows(state, tmp_path):
    from tradedesk.rules.metrics import MetricContext, build_metrics  # noqa: PLC0415

    rt = await _rt(state, tmp_path)
    now_ts = int(NOW.timestamp())
    await rt.store.insert_liquidations([_liq_row(now_ts - 3000), _liq_row(now_ts - 60, qty_src="z")])
    try:
        ctx = MetricContext(store=rt.store, now_ts=now_ts)
        calls = build_metrics(ctx)
        assert await calls["liquidations_total"](60, "binanceusdm", "BTCUSDT") == pytest.approx(120_000.0)
        assert await calls["liquidations_imbalance"](60, "binanceusdm") == pytest.approx(-1.0)
        assert len(ctx.notes) == 2 and ctx.notes[0].startswith("liquidations_total(60, 'binanceusdm', 'BTCUSDT'): ")
        assert all(": Binance liquidation rows here were written by the old parser" in n for n in ctx.notes)  # no counts: logged once
        ctx.notes.clear()
        assert await calls["liquidations_total"](10, "binanceusdm") == pytest.approx(60_000.0)  # fixed rows only
        assert await calls["liquidations_imbalance"](0.5) is None  # empty window
        assert ctx.notes == []
    finally:
        await rt.aclose()


async def test_migration_from_45_keeps_liquidation_rows_unmarked(tmp_path):
    from tradedesk.store import SCHEMA_VERSION, Store  # noqa: PLC0415
    from tradedesk.store.schema import MIGRATIONS  # noqa: PLC0415

    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")  # a throwaway file: no fsync per DDL statement
    for v in sorted(MIGRATIONS):
        if v <= 45:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute(
        "INSERT INTO liquidations (ts, venue, symbol, side, qty, price, notional_usd) VALUES (?,?,?,?,?,?,?)",
        (1_795_830_000, "binanceusdm", "BTCUSDT", "sell", 0.01, 60_000.0, 600.0),
    )
    con.execute("PRAGMA user_version = 45")
    con.commit()
    con.close()
    s = Store(path)
    try:
        await s.init()
        assert await s.version() == SCHEMA_VERSION >= 46
        await s.insert_liquidations([{**_liq_row(1_795_830_100), "qty_src": "z"}])
        rows = await s.liquidations_in_window(since_ts=0, until_ts=2_000_000_000)
        # The old row is kept as it was (not rewritten, not deleted) and stays unmarked: still flagged as understated.
        assert [(r["qty"], r["notional_usd"], r["qty_src"]) for r in rows] == [(0.01, 600.0, None), (1.0, 60_000.0, "z")]
        assert binance_understated(rows) == 1
    finally:
        await s.aclose()
