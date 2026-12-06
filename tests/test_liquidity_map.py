"""market_liquidity_map and analytics/liquidity_map.py (IDEA-20261206-orderbook-research, item 3a).

Analytic reference books built by hand, a real Bybit spot / Binance USD-M BTC snapshot (tests/fixtures/
liquidity_map_books_btc_2026-12-06.json, live 2026-12-06 from the server) and the tool through the MCP client.
"""

from __future__ import annotations

import json
from pathlib import Path

import ccxt
import pytest

from conftest import NOW, FakeEx, make_transports
from test_server import call
from tradedesk.analytics.flow_snapshot import levels
from tradedesk.analytics.liquidity_map import liquidity_map
from tradedesk.analytics.orderbook import walk_book
from tradedesk.config import Settings
from tradedesk.runtime import Runtime
from tradedesk.server import build_server

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "liquidity_map_books_btc_2026-12-06.json").read_text(encoding="utf-8"))
BYBIT = FIXTURE["books"]["bybit BTC/USDT"]
BINANCE_UM = FIXTURE["books"]["binanceusdm BTC/USDT:USDT"]


def _ref_book(wall: bool = True, hole: range = range(0)) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Mid 100; bids every 0.1 down to 94.0 (reach 6 %), asks every 0.1 up to 103.0 (reach 3 %), size 1 each; with
    ``wall`` the bid at 98.0 (2 % away) holds 50; the bids at steps ``hole`` are left out."""
    bids = [(round(100 - 0.1 * k, 1), 50.0 if wall and k == 20 else 1.0) for k in range(1, 61) if k not in hole]
    asks = [(round(100 + 0.1 * k, 1), 1.0) for k in range(1, 31)]
    return bids, asks


# ----------------------------------------------------------------------------- analytic reference


def test_bands_reach_and_imbalance_on_a_reference_book():
    m = liquidity_map(*_ref_book())
    assert m["mid"] == pytest.approx(100.0) and m["spread_bps"] == pytest.approx(20.0)
    assert m["reach"] == {"bid": pytest.approx(0.06), "ask": pytest.approx(0.03)}
    b1, b2, b5 = m["bands"]
    assert (b1["band"], b2["band"], b5["band"]) == (0.01, 0.02, 0.05)
    # 1 %: bids 99.9 .. 99.0 and asks 100.1 .. 101.0, ten levels of 1 each
    assert b1["bid_base"] == pytest.approx(10) and b1["bid_usd"] == pytest.approx(994.5)
    assert b1["ask_base"] == pytest.approx(10) and b1["ask_usd"] == pytest.approx(1005.5)
    assert b1["imbalance"] == pytest.approx((994.5 - 1005.5) / 2000, abs=1e-4)
    # 2 %: 19 bids of 1 plus the wall of 50 at 98.0
    assert b2["bid_base"] == pytest.approx(69) and b2["bid_usd"] == pytest.approx(1881 + 4900)
    # 5 %: the asks reach only 3 % -> null on that side, never a partial sum; the bids reach it
    assert b5["ask_base"] is None and b5["ask_usd"] is None and b5["imbalance"] is None
    assert b5["bid_base"] == pytest.approx(99)
    assert m["loaded"]["bid"]["levels"] == 60 and m["loaded"]["ask"]["base"] == pytest.approx(30)


def test_the_one_wall_is_found_with_its_multiple_and_depth_before_it():
    m = liquidity_map(*_ref_book())
    assert m["walls"]["ask"] == []
    (w,) = m["walls"]["bid"]
    assert w["price"] == 98.0 and w["distance"] == pytest.approx(0.02) and w["size_base"] == 50
    assert w["multiple"] == pytest.approx(50) and w["usd"] == pytest.approx(4900)
    assert w["usd_before"] == pytest.approx(1881)  # bids 99.9 .. 98.1 trade first
    assert liquidity_map(*_ref_book(wall=False))["walls"] == {"bid": [], "ask": []}
    assert liquidity_map(*_ref_book(), wall_multiple=60)["walls"]["bid"] == []  # 50x is under a 60x bar


def test_a_hole_in_the_bids_is_the_one_void():
    uniform = liquidity_map(*_ref_book(wall=False))
    assert uniform["voids"] == {"bid": [], "ask": []}  # single empty buckets between levels are not a void
    m = liquidity_map(*_ref_book(wall=False, hole=range(5, 9)))  # bids 99.5 .. 99.2 removed
    assert m["void_bucket_bps"] == pytest.approx(7.5)  # the shorter reach, 3 %, split into 40
    (v,) = m["voids"]["bid"]
    assert v["usd"] == 0 and v["buckets"] >= 4
    assert v["from_distance"] <= 0.005 and v["to_distance"] >= 0.008  # covers 99.5 .. 99.2
    assert v["from_price"] >= 99.5 and v["to_price"] <= 99.2
    assert m["voids"]["ask"] == []


def test_a_hole_beyond_the_shorter_reach_is_not_a_void():
    # the asks reach 3 %, so the common span stops there: bids 96.5 .. 95.5 (3.5-4.5 %) missing is outside it
    m = liquidity_map(*_ref_book(wall=False, hole=range(35, 46)))
    assert m["void_bucket_bps"] == pytest.approx(7.5) and m["voids"] == {"bid": [], "ask": []}


def test_a_sparse_book_gives_no_voids_rather_than_one_per_gap():
    # a 50 bps tick against 12.5 bps buckets: three of four buckets are empty, the median bucket is 0
    bids = [(100 - 0.5 * k, 1.0) for k in range(1, 21)]
    asks = [(100 + 0.5 * k, 1.0) for k in range(1, 21)]
    m = liquidity_map(bids, asks)
    assert m["void_bucket_bps"] == pytest.approx(12.5) and m["voids"] == {"bid": None, "ask": None}


def test_a_wall_is_measured_against_its_neighbours_without_itself():
    # 10 neighbours of 1 nearer, 10 of 3 farther: their median is 2 (12.5x); with the wall itself it would be 3 (8.3x)
    bids = [(round(100 - 0.1 * k, 1), 25.0 if k == 15 else 1.0 if k < 15 else 3.0) for k in range(1, 41)]
    asks = [(round(100 + 0.1 * k, 1), 1.0) for k in range(1, 41)]
    (w,) = liquidity_map(bids, asks)["walls"]["bid"]
    assert w["price"] == 98.5 and w["multiple"] == pytest.approx(12.5)


def test_impact_of_a_market_buy_by_hand():
    m = liquidity_map(*_ref_book(), notional_usd=300.0)
    buy = m["impact"]["buy"]
    qty = 1 + 1 + (300 - 100.1 - 100.2) / 100.3  # two whole levels, then part of 100.3
    assert buy["avg_price"] == pytest.approx(300 / qty)
    assert buy["slippage_bps_vs_mid"] == pytest.approx((300 / qty - 100) / 100 * 1e4, abs=1e-3)
    assert buy["worst_price"] == 100.3 and buy["impact_bps"] == pytest.approx(30.0) and buy["levels_used"] == 3
    assert buy["unfilled_usd"] == 0 and buy["filled_usd"] == pytest.approx(300)
    sell = m["impact"]["sell"]
    # 99.9 + 99.8 + 99.7 = 299.4 < 300: the sell reaches a fourth level
    assert sell["worst_price"] == 99.6 and sell["impact_bps"] == pytest.approx(40.0) and sell["levels_used"] == 4


def test_a_size_beyond_the_book_is_unfilled():
    m = liquidity_map(*_ref_book(), notional_usd=1e6)
    buy = m["impact"]["buy"]
    total = sum(round(100 + 0.1 * k, 1) for k in range(1, 31))
    assert buy["filled_usd"] == pytest.approx(total) and buy["unfilled_usd"] == pytest.approx(1e6 - total)
    assert buy["worst_price"] == 103.0 and buy["levels_used"] == 30


@pytest.mark.parametrize(
    ("bids", "asks"),
    [([], [(101.0, 1.0)]), ([(99.0, 1.0)], []), ([(101.0, 1.0)], [(100.0, 1.0)]), ([(100.0, 1.0)], [(100.0, 1.0)])],
)
def test_an_empty_side_or_a_crossed_book_gives_none(bids, asks):
    assert liquidity_map(bids, asks) is None


def test_no_impact_block_without_a_size():
    assert "impact" not in liquidity_map(*_ref_book())


# ----------------------------------------------------------------------------- real snapshot (2026-12-06)


def test_real_bybit_spot_book():
    bids, asks = levels(BYBIT["bids"]), levels(BYBIT["asks"])
    m = liquidity_map(bids, asks, notional_usd=1_000_000)
    assert len(bids) == len(asks) == 1000
    assert 0.02 < m["reach"]["bid"] < 0.05 and 0.02 < m["reach"]["ask"] < 0.05
    b1, b2, b5 = m["bands"]
    mid = m["mid"]
    assert b1["bid_usd"] == pytest.approx(sum(p * q for p, q in bids if p >= mid * 0.99), abs=0.01)
    assert b1["ask_base"] == pytest.approx(sum(q for p, q in asks if p <= mid * 1.01), abs=1e-7)
    assert b1["bid_usd"] < b2["bid_usd"] <= m["loaded"]["bid"]["usd"]
    assert all(b5[k] is None for k in ("bid_usd", "ask_usd", "bid_base", "ask_base", "imbalance"))
    for side in ("bid", "ask"):
        walls = m["walls"][side]
        assert 1 <= len(walls) <= 5
        assert all(w["multiple"] >= 10 for w in walls)
        assert [w["distance"] for w in walls] == sorted(w["distance"] for w in walls)
        assert all(w["usd_before"] <= m["loaded"][side]["usd"] for w in walls)
        for v in m["voids"][side]:
            assert v["buckets"] >= 2 and v["from_distance"] < v["to_distance"] <= 0.05
    buy, sell = m["impact"]["buy"], m["impact"]["sell"]
    assert m["best_ask"] <= buy["avg_price"] <= buy["worst_price"] and sell["worst_price"] <= sell["avg_price"] <= m["best_bid"]
    for x in (buy, sell):
        assert 0 < x["slippage_bps_vs_mid"] <= x["impact_bps"] and x["unfilled_usd"] == 0
    # the same fill as orderbook.walk_book (market_orderbook / hyperliquid_book)
    ref = walk_book([list(a) for a in sorted(asks)], 1_000_000, mid, "buy")
    assert buy["avg_price"] == pytest.approx(ref["avg_price"]) and buy["slippage_bps_vs_mid"] == pytest.approx(
        ref["slippage_bps_vs_mid"], abs=1e-3
    )


def test_real_binance_usdm_book_reaches_no_band():
    m = liquidity_map(levels(BINANCE_UM["bids"]), levels(BINANCE_UM["asks"]), notional_usd=1_000_000)
    assert m["reach"]["bid"] < 0.01 and m["reach"]["ask"] < 0.01
    assert all(b["bid_usd"] is None and b["ask_usd"] is None for b in m["bands"])
    assert m["loaded"]["bid"]["usd"] > 1e6 and m["impact"]["sell"]["unfilled_usd"] == 0


# ----------------------------------------------------------------------------- the tool


class _FixtureEx(FakeEx):
    """FakeEx whose order book is the captured Bybit spot snapshot; records the requested limits."""

    limits: list[int] = []

    async def load_markets(self):
        opt = "BTC/USDC:USDC-261226-100000-C"
        extra = {
            "ETH/BTC": {"symbol": "ETH/BTC", "quote": "BTC", "type": "spot", "inverse": None, "contractSize": None},
            "BTC/USD:BTC": {"symbol": "BTC/USD:BTC", "quote": "USD", "type": "swap", "inverse": True, "contractSize": 1.0},
            opt: {"symbol": opt, "quote": "USDC", "type": "option", "option": True, "inverse": False, "contractSize": 1.0},
            "XYZ/USDT:USDT": {"symbol": "XYZ/USDT:USDT", "quote": "USDT", "type": "swap", "inverse": False, "contractSize": 10.0},
        }
        return {**await super().load_markets(), **extra}

    async def fetch_order_book(self, symbol, limit=100):
        type(self).limits.append(limit)
        return {"bids": BYBIT["bids"], "asks": BYBIT["asks"], "timestamp": BYBIT["timestamp"], "symbol": symbol}


class _DownEx(FakeEx):
    async def fetch_order_book(self, symbol, limit=100):
        raise ccxt.ExchangeNotAvailable("bybit 503")


def _server(state, factory):
    rt = Runtime(
        Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0), transports=make_transports(state), exchange_factory=factory
    )
    rt.now = lambda: NOW
    return build_server(rt)[0]


async def test_tool_on_the_real_bybit_book(state):
    _FixtureEx.limits = []
    env = await call(_server(state, _FixtureEx), "market_liquidity_map", exchange="bybit", symbol="BTC/USDT", notional_usd=1_000_000)
    assert env["ok"] is True and not env["missing"]
    d = env["data"]
    assert _FixtureEx.limits == [1000]  # Bybit's deepest REST book
    assert (d["exchange"], d["symbol"], d["book_ts_ms"]) == ("bybit", "BTC/USDT", BYBIT["timestamp"])
    assert d["bands"][0]["bid_usd"] is not None and d["bands"][2]["bid_usd"] is None
    assert d["impact"]["buy"]["slippage_bps_vs_mid"] > 0 and d["walls"]["bid"]
    assert any("bands beyond the fetched book are null (5 % bid, 5 % ask)" in w for w in env["warnings"])
    assert any("walls can be pulled" in w for w in env["warnings"])
    assert not any("unfilled_usd" in w for w in env["warnings"])


async def test_tool_happy_path_on_the_fake_binance_spot_book(server):
    env = await call(server, "market_liquidity_map", exchange="binance", symbol="BTC/USDT", notional_usd=500_000)
    assert env["ok"] is True
    d = env["data"]
    assert d["loaded"]["bid"]["levels"] == d["loaded"]["ask"]["levels"] == 5000  # Binance spot: limit 5000
    # FakeEx: bids 82750 - 5 i, asks 82751 + 5 i, 2 BTC each; 166 levels a side within 1 % of the mid 82750.5
    assert d["bands"][0]["bid_base"] == pytest.approx(332) and d["bands"][0]["ask_base"] == pytest.approx(332)
    assert all(b["imbalance"] is not None for b in d["bands"])
    assert d["walls"] == {"bid": [], "ask": []} and d["voids"] == {"bid": [], "ask": []}
    assert d["impact"]["buy"]["levels_used"] == 4 and d["impact"]["buy"]["unfilled_usd"] == 0
    assert not any("bands beyond" in w for w in env["warnings"])


async def test_tool_venue_down_goes_to_missing(state):
    env = await call(_server(state, _DownEx), "market_liquidity_map", exchange="bybit", symbol="BTC/USDT:USDT", notional_usd=100_000)
    assert env["ok"] is False and env["data"] is None
    assert [m["provider"] for m in env["missing"]] == ["ccxt:bybit"]


@pytest.mark.parametrize(
    ("exchange", "symbol", "says"),
    [
        ("bybit", "BTCUSD", "unified symbol"),  # Bybit's id of the inverse perp: sizes in USD contracts (review 06.12, item 1)
        ("bybit", "BTC/USD:BTC", "inverse"),
        ("bybit", "BTC/USDC:USDC-261226-100000-C", "options"),
        ("bybit", "XYZ/USDT:USDT", "contract size 10"),
        ("bybit", "NOPE/USDT", "not a market on bybit"),
        ("binance", "BTC/USDT:USDT", "use exchange='binanceusdm'"),
    ],
)
async def test_tool_refuses_a_market_it_cannot_size_without_a_book_call(state, exchange, symbol, says):
    _FixtureEx.limits = []
    env = await call(_server(state, _FixtureEx), "market_liquidity_map", exchange=exchange, symbol=symbol, notional_usd=1e5)
    assert env["ok"] is False and env["data"] is None and _FixtureEx.limits == []
    (m,) = env["missing"]
    assert m["reason"] == "config" and says in m["detail"]


async def test_tool_markets_down_goes_to_missing_without_a_book_call(state):
    class _NoMarkets(_FixtureEx):
        async def load_markets(self):
            raise ccxt.ExchangeNotAvailable("bybit 503")

    _FixtureEx.limits = []
    env = await call(_server(state, _NoMarkets), "market_liquidity_map", exchange="bybit", symbol="BTC/USDT")
    assert env["ok"] is False and [m["provider"] for m in env["missing"]] == ["ccxt:bybit"] and _FixtureEx.limits == []


async def test_tool_names_a_non_usd_quote(state):
    env = await call(_server(state, _FixtureEx), "market_liquidity_map", exchange="bybit", symbol="ETH/BTC")
    assert env["ok"] is True and any("quote currency BTC" in w for w in env["warnings"])


async def test_tool_null_band_warning_follows_the_bands(state):
    # the asks end 0.99996 % from the mid: `reach` rounds to 0.01, yet the 1 % ask band is null and must be named
    class _JustShort(_FixtureEx):
        async def fetch_order_book(self, symbol, limit=100):
            return {"bids": [[100 - 0.1 * k, 1.0] for k in range(1, 60)], "asks": [[100.1, 1.0], [100.99996, 1.0]], "timestamp": 1}

    env = await call(_server(state, _JustShort), "market_liquidity_map", exchange="bybit", symbol="BTC/USDT")
    d = env["data"]
    assert d["reach"]["ask"] == 0.01 and d["bands"][0]["ask_usd"] is None
    assert any("(1 % ask, 2 % ask, 5 % ask)" in w for w in env["warnings"])


async def test_tool_names_a_sparse_side_without_voids(state):
    class _Sparse(_FixtureEx):
        async def fetch_order_book(self, symbol, limit=100):
            return {"bids": [[100 - 0.5 * k, 1.0] for k in range(1, 21)], "asks": [[100 + 0.5 * k, 1.0] for k in range(1, 21)]}

    env = await call(_server(state, _Sparse), "market_liquidity_map", exchange="bybit", symbol="BTC/USDT")
    assert env["ok"] is True and env["data"]["voids"] == {"bid": None, "ask": None}
    assert any(w.startswith("voids not computed on the bid / ask side") for w in env["warnings"])


async def test_tool_drops_a_bad_level_and_says_so(state):
    class _BadLevel(_FixtureEx):
        async def fetch_order_book(self, symbol, limit=100):
            ob = await super().fetch_order_book(symbol, limit)
            return {**ob, "bids": [[float("nan"), 1.0], [None, 2.0], *ob["bids"]]}

    env = await call(_server(state, _BadLevel), "market_liquidity_map", exchange="bybit", symbol="BTC/USDT")
    assert env["ok"] is True and env["data"]["loaded"]["bid"]["levels"] == 1000
    assert any(w.startswith("2 book levels") for w in env["warnings"])
