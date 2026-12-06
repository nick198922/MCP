from __future__ import annotations

import json
import re

import pytest
from mcp import Client

from conftest import NOW, FakeEx, make_transports
from tradedesk.analytics.portfolio import aggregate_greeks, quote_of, scenario_pnl, spot_basis, underlying_of
from tradedesk.config import Settings
from tradedesk.runtime import Runtime
from tradedesk.server import build_server


async def _call(server, name, **args):
    async with Client(server) as c:
        res = await c.call_tool(name, args)
    data = res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)
    if set(data) == {"result"}:
        data = data["result"]
    return data


# ---------- pure helpers ----------


def test_aggregate_greeks_signs_short_correctly():
    pos = [
        {"side": "long", "size": 1.0, "delta": 0.5, "gamma": 0.0001, "vega": 100.0, "theta": -10.0, "mark": 1000.0, "instrument": "A"},
        {"side": "short", "size": 2.0, "delta": 0.4, "gamma": 0.0002, "vega": 50.0, "theta": -5.0, "mark": 500.0, "instrument": "B"},
    ]
    out = aggregate_greeks(pos)["totals"]
    # long contributes +, short contributes - size * greek
    assert out["delta"] == pytest.approx(1 * 0.5 - 2 * 0.4)  # -0.3
    assert out["gamma"] == pytest.approx(1 * 0.0001 - 2 * 0.0002)  # -0.0003
    assert out["vega"] == pytest.approx(1 * 100.0 - 2 * 50.0)  # 0
    assert out["theta"] == pytest.approx(1 * -10.0 - 2 * -5.0)  # 0
    # notional uses raw size (always positive), not signed
    assert out["notional_usd"] == pytest.approx(1 * 1000.0 + 2 * 500.0)
    assert out["count"] == 2


def test_aggregate_greeks_ignores_bad_rows():
    pos = [
        {"side": "neutral", "size": 1.0, "delta": 1.0},  # bad side
        {"side": "long", "size": 0, "delta": 1.0},  # zero size
        {"side": "long", "size": -1, "delta": 1.0},  # negative size
        {"side": "long", "size": 1.0, "delta": 0.3},  # good
    ]
    out = aggregate_greeks(pos)["totals"]
    assert out["count"] == 1
    assert out["delta"] == pytest.approx(0.3)


def test_scenario_pnl_uses_reference_spot_for_dspot():
    pos = [
        # long call: delta=0.5, gamma=0.0001, vega=200, theta=-20, mark=1000
        {"side": "long", "size": 1.0, "delta": 0.5, "gamma": 0.0001, "vega": 200.0, "theta": -20.0, "mark": 1000.0, "instrument": "C"},
    ]
    # +10% spot → dSpot = 10000. PnL = 0.5*10000 + 0.5*0.0001*10000^2 = 5000 + 5000 = 10000
    res = scenario_pnl(pos, d_spot_pct=0.10, reference_spot=100_000.0)
    assert res["d_spot_abs"] == pytest.approx(10_000.0)
    assert res["total_pnl"] == pytest.approx(10_000.0)

    # +5 vol-points → +1000; +0.5 days → -10
    res2 = scenario_pnl(pos, d_vol_points=5.0, days=0.5)
    assert res2["total_pnl"] == pytest.approx(5.0 * 200.0 - 20.0 * 0.5)


def test_scenario_pnl_without_spot_is_null_not_a_mark_or_zero_move():
    # Item 513: the first mark (here an option premium) used to be the spot; with no mark the move was silently 0.
    opt = {"side": "long", "size": 1.0, "delta": 0.5, "gamma": 0.0001, "vega": 200.0, "mark": 1000.0, "instrument": "BTC-30OCT26-82000-C"}
    vega_only = {"side": "long", "size": 2.0, "vega": 10.0, "instrument": "ETH-30OCT26-3000-C"}
    res = scenario_pnl([opt, vega_only], d_spot_pct=0.10, d_vol_points=1.0)
    assert res["total_pnl"] is None and res["d_spot_abs"] is None
    assert [leg["pnl"] for leg in res["per_leg"]] == [None, pytest.approx(20.0)]  # no delta / gamma: no spot needed
    nomark = scenario_pnl([{**opt, "mark": None}], d_spot_pct=-0.05)
    assert nomark["total_pnl"] is None
    assert scenario_pnl([vega_only], d_spot_pct=0.10, d_vol_points=1.0)["total_pnl"] == pytest.approx(20.0)


def _leg(instrument, kind, mark=None, delta=1.0):
    return {"side": "long", "size": 1.0, "instrument": instrument, "kind": kind, "mark": mark, "delta": delta}


@pytest.mark.parametrize(
    "legs, spot, problem",
    [
        # a linear mark of the same underlying is its price
        ([_leg("BTC-30OCT26-82000-C", "option", 0.07), _leg("BTC/USDT:USDT", "perp", 83000.0)], 83000.0, None),
        ([_leg("BTC-PERPETUAL", "perp", 83100.0)], 83100.0, None),
        ([_leg("BTC_USDC-PERPETUAL", "perp", 83200.0, delta=0.0), _leg("BTC-27NOV26", "future", 83300.0)], 83200.0, None),
        # an option mark is a premium, never the spot
        ([_leg("BTC-30OCT26-82000-C", "option", 83000.0)], None, "no perp / future / spot position on BTC"),
        # no mark at all
        ([_leg("BTC/USDT:USDT", "perp")], None, "no perp / future / spot position on BTC"),
        # a perp mark of another underlying is not this one's spot
        ([_leg("ETH/USDT:USDT", "perp", 3000.0, delta=0.0), _leg("BTC-30OCT26-82000-C", "option", 0.07)], None, "on BTC"),
        # two underlyings with delta: one spot cannot serve both
        ([_leg("BTC/USDT:USDT", "perp", 83000.0), _leg("ETH/USDT:USDT", "perp", 3000.0)], None, "several underlyings (BTC, ETH)"),
        # Hyperliquid HIP-3: one dex lists many assets; xyz:TSLA and xyz:NVDA are two underlyings, not one "XYZ"
        ([_leg("xyz:TSLA", "perp", 400.0), _leg("xyz:NVDA", "perp", 180.0)], None, "several underlyings (XYZ:NVDA, XYZ:TSLA)"),
        ([_leg("xyz:NVDA", "perp", 180.0, delta=0.0), _leg("xyz:TSLA", "perp")], None, "on XYZ:TSLA"),
        ([_leg("xyz:TSLA", "perp", 400.0)], 400.0, None),
        # ccxt spells the same HIP-3 perp XYZ-TSLA/USDC:USDC
        ([_leg("xyz:TSLA", "perp"), _leg("XYZ-TSLA/USDC:USDC", "perp", 401.0, delta=0.0)], 401.0, None),
        # a pair quoted in another coin is not a USD price; a stablecoin quote is
        ([_leg("ETH-30OCT26-3000-C", "option", 0.05), _leg("ETH/BTC", "spot", 0.035, delta=0.0)], None, "carries a mark in USD"),
        ([_leg("ETH-30OCT26-3000-C", "option", 0.05), _leg("ETH_BTC", "spot", 0.035, delta=0.0)], None, "carries a mark in USD"),
        ([_leg("ETH-30OCT26-3000-C", "option", 0.05), _leg("ETH/BTC", "spot", 0.035), _leg("ETH/USDC", "spot", 3000.0)], 3000.0, None),
        ([_leg("ETH_USDC-PERPETUAL", "perp", 3001.0)], 3001.0, None),
        # item 515: spot before perp before future, whatever the order (a dated future's mark carries its basis)
        ([_leg("BTC-27MAR26", "future", 84000.0), _leg("BTC/USDT:USDT", "perp", 83000.0)], 83000.0, None),
        ([_leg("BTC/USDT:USDT", "perp", 83000.0), _leg("BTC/USDC", "spot", 82900.0)], 82900.0, None),
        ([_leg("BTC-27MAR26", "future", 90000.0), _leg("BTC-30OCT26-82000-C", "option", 0.07)], 90000.0, None),
        # item 515: USDT0 (Hyperliquid's bridged USDT) is a USD quote
        ([_leg("HYPE-30OCT26-40-C", "option", 1.2), _leg("HYPE/USDT0", "spot", 40.0, delta=0.0)], 40.0, None),
        ([_leg("CASH-TSLA/USDT0:USDT0", "perp", 400.0)], 400.0, None),
    ],
)
def test_spot_basis_derives_spot_only_from_a_linear_mark_of_one_underlying(legs, spot, problem):
    out = spot_basis(legs)
    assert out["spot"] == spot and out["warning"] is None
    assert (out["problem"] is None) if problem is None else (problem in out["problem"])


def test_spot_basis_explicit_spot_over_several_underlyings_warns():
    legs = [_leg("BTC-30OCT26-82000-C", "option", 0.07), _leg("ETH-30OCT26-3000-C", "option", 0.05)]
    out = spot_basis(legs, 83000.0)
    assert out["spot"] == 83000.0 and out["source"] == "reference_spot" and out["problem"] is None
    assert "several underlyings (BTC, ETH)" in out["warning"]
    assert spot_basis(legs[:1], 83000.0)["warning"] is None
    hip3 = [_leg("xyz:TSLA", "perp", 400.0), _leg("xyz:NVDA", "perp", 180.0)]
    assert "several underlyings (XYZ:NVDA, XYZ:TSLA)" in spot_basis(hip3, 400.0)["warning"]


def test_spot_basis_legs_without_delta_are_named_not_zero():
    # Item 515: a leg with no delta (None) moved by 0 in every spot scenario, without a word.
    perp = {**_leg("BTC/USDT:USDT", "perp", 83000.0, delta=None), "id": 7}
    opt = {**_leg("BTC-30OCT26-82000-C", "option", 0.07, delta=None), "vega": 100.0, "id": 8}
    for spot in (None, 83000.0):  # no delta: a given spot does not help
        out = spot_basis([perp, opt], spot)
        assert out["problem_field"] == "delta" and out["partial"] is None
        assert "no open position has a delta stored (BTC/USDT:USDT (id 7), BTC-30OCT26-82000-C (id 8))" in out["problem"]
        assert out["no_delta"] == ["BTC/USDT:USDT", "BTC-30OCT26-82000-C"]
    # some legs have a delta: spot scenarios run, the others are named
    out = spot_basis([_leg("BTC/USDT:USDT", "perp", 83000.0), opt])
    assert out["spot"] == 83000.0 and out["problem"] is None and out["problem_field"] is None
    assert out["partial"].startswith("1 of 2 open positions have no delta stored (BTC-30OCT26-82000-C (id 8))")
    # an explicit delta of 0 is a stated value, not a missing one
    zero = spot_basis([_leg("BTC/USDT:USDT", "perp", 83000.0, delta=0.0)])
    assert zero["problem"] is None and zero["partial"] is None and zero["no_delta"] == []
    # names are capped at ten
    many = spot_basis([_leg("BTC/USDT:USDT", "perp", 83000.0)] + [{**opt, "id": i} for i in range(12)])
    assert "and 2 more" in many["partial"] and "(id 9)" in many["partial"] and "(id 10)" not in many["partial"]
    assert "original opened_ts" in many["partial"]


def test_spot_basis_only_zero_delta_legs_beside_legs_without_delta_is_unknown():
    # Review 515, remark 1: a spot leg with delta 0 beside a 5 BTC perp without delta gave total_pnl 0.0 for -10 %.
    spot = _leg("BTC/USDC", "spot", 80000.0, delta=0.0)
    perp = {**_leg("BTC/USDT:USDT", "perp", 80000.0, delta=None), "size": 5.0, "id": 2}
    for ref in (None, 80000.0):
        out = spot_basis([spot, perp], ref)
        assert out["problem_field"] == "delta" and out["partial"] is None
        assert out["problem"].startswith("1 of 2 open positions have no delta stored (BTC/USDT:USDT (id 2)) and the others")
        assert "original opened_ts" in out["problem"]
    # a gamma on the leg with a delta is a spot exposure: partial, not unknown
    out = spot_basis([{**spot, "gamma": 0.001}, perp])
    assert out["problem"] is None and out["partial"] is not None


def _short(leg, size=1.0):
    return {**leg, "side": "short", "size": size}


def test_spot_basis_hedged_pair_beside_a_leg_without_delta_is_unknown():
    # Item 519 (review 517, remark 1): spot long + perp short (delta 1 each) + a leg without delta gave 0.0 at -10 %.
    spot = _leg("BTC/USDC", "spot", 80000.0)
    perp = _short(_leg("BTC/USDT:USDT", "perp", 80000.0))
    opt = {**_leg("BTC-30OCT26-82000-C", "option", 0.07, delta=None), "id": 3}
    for ref in (None, 80000.0):
        out = spot_basis([spot, perp, opt], ref)
        assert out["problem_field"] == "delta" and out["partial"] is None
        assert out["problem"].startswith("1 of 3 open positions have no delta stored (BTC-30OCT26-82000-C (id 3))")
        assert "net to 0 (they hedge each other)" in out["problem"]
    # float noise is zero: 0.1 + 0.2 long against 0.3 short nets to 5.6e-17, not 0
    split = [{**spot, "size": 0.1}, {**spot, "size": 0.2}, _short(perp, 0.3), opt]
    assert spot_basis(split)["problem_field"] == "delta"
    # gamma is netted too: short options whose gammas cancel a long one's
    g = {**_leg("BTC-30OCT26-90000-C", "option", 0.03, delta=0.3), "gamma": 2e-5}
    gamma_flat = [g, _short(g, 0.5), _short(g, 0.5), opt]
    assert spot_basis(gamma_flat, 80000.0)["problem_field"] == "delta"


def test_spot_basis_net_exposure_or_full_cover_is_not_flagged():
    # No false positives: a real net exposure beside a leg without delta stays partial, and a fully covered hedged book
    # (no leg without delta) has a known spot PnL of 0.
    spot = _leg("BTC/USDC", "spot", 80000.0)
    perp = _short(_leg("BTC/USDT:USDT", "perp", 80000.0))
    opt = _leg("BTC-30OCT26-82000-C", "option", 0.07, delta=None)
    near = spot_basis([spot, _short(perp, 0.999), opt])  # net delta 0.001 BTC
    assert near["problem"] is None and near["partial"] is not None
    gamma_left = spot_basis([spot, {**perp, "gamma": 1e-5}, opt])  # delta nets out, gamma does not
    assert gamma_left["problem"] is None and gamma_left["partial"] is not None
    full = spot_basis([spot, perp])
    assert full["problem"] is None and full["partial"] is None and full["spot"] == 80000.0
    assert scenario_pnl([spot, perp], d_spot_pct=-0.10, reference_spot=full["spot"])["total_pnl"] == 0.0
    # a net in coins means nothing across underlyings: BTC long against ETH short is an exposure, not a hedge
    cross = spot_basis([spot, _short(_leg("ETH/USDT:USDT", "perp", 3000.0)), opt], 80000.0)
    assert cross["problem"] is None and cross["partial"] is not None


def test_spot_basis_warns_when_stored_linear_marks_diverge():
    # Review 515, remark 2: an old spot mark of 40000 beat a perp marked 83000 without a word.
    legs = [_leg("BTC/USDC", "spot", 40000.0, delta=0.0), _leg("BTC/USDT:USDT", "perp", 83000.0)]
    out = spot_basis(legs)
    assert out["spot"] == 40000.0 and out["source"] == "mark of BTC/USDC (spot)"  # the order is unchanged
    assert "differ by 107.5% (BTC/USDC 40000, BTC/USDT:USDT 83000)" in out["warning"]
    assert spot_basis(legs, 83000.0)["warning"] is None  # an explicit spot does not use the marks
    near = [_leg("BTC/USDC", "spot", 80000.0, delta=0.0), _leg("BTC/USDT:USDT", "perp", 84000.0)]  # exactly 5 %
    assert spot_basis(near)["warning"] is None
    # only USD marks of the same underlying count: an ETH/BTC mark or an ETH perp is not compared with a BTC spot
    other = [
        _leg("BTC/USDT:USDT", "perp", 83000.0),
        _leg("ETH/BTC", "spot", 0.035, delta=0.0),
        _leg("ETH/USDT:USDT", "perp", 3000.0, delta=0.0),
    ]
    assert spot_basis(other)["warning"] is None


@pytest.mark.parametrize(
    "name, und, quote",
    [
        ("BTC-30OCT26-82000-C", "BTC", None),
        ("BTC-PERPETUAL", "BTC", None),
        ("BTC_USDC-PERPETUAL", "BTC", "USDC"),
        ("BTC/USDT:USDT", "BTC", "USDT"),
        ("ETH/BTC", "ETH", "BTC"),
        ("ETH_BTC", "ETH", "BTC"),
        # Item 523: a joined Binance / Bybit name ending in USDT / USDC gives its base and that quote
        ("BTCUSDT", "BTC", "USDT"),
        ("btcusdc", "BTC", "USDC"),
        ("1000PEPEUSDT", "1000PEPE", "USDT"),
        ("USDCUSDT", "USDC", "USDT"),
        # an '_' blocks the joined reading: Deribit / Gate BTC_USDC keeps the base BTC, not BTC_
        ("BTC_USDC", "BTC", "USDC"),
        ("BTC_USDT", "BTC", "USDT"),
        # nothing else is guessed: a bare quote, other quotes, dated and option names keep their old results
        ("USDT", "USDT", None),
        ("USDC", "USDC", None),
        ("ETHBTC", "ETHBTC", None),
        ("BTCUSD", "BTCUSD", None),
        ("BTCUSDT-26DEC26", "BTCUSDT", None),
        ("BTC-26DEC26-80000-C-USDT", "BTC", None),
        # Item 526: a Binance USD-M dated future <joined name>_<6 digits> reads as its joined name
        ("BTCUSDT_261226", "BTC", "USDT"),
        ("ethusdc_270326", "ETH", "USDC"),
        ("1000PEPEUSDT_261226", "1000PEPE", "USDT"),
        # ... and only that shape: COIN-M (inverse, in contracts), other quotes, other suffixes keep their old results
        ("BTCUSD_261226", "BTCUSD", "261226"),
        ("ETHBTC_261226", "ETHBTC", "261226"),
        ("USDT_261226", "USDT", "261226"),
        ("BTCUSDT_26122", "BTCUSDT", "26122"),
        ("BTCUSDT_2612260", "BTCUSDT", "2612260"),
        ("BTCUSDT_26DEC26", "BTCUSDT", "26DEC26"),
        ("BTCUSDT_261226-C", "BTCUSDT", "261226"),
        ("BTC_USDT_261226", "BTC", "USDT_261226"),
        ("BTC-USDT_261226", "BTC", None),
        ("xyz:TSLA", "XYZ:TSLA", None),
        ("xyz:NVDA", "XYZ:NVDA", None),
        ("XYZ-TSLA/USDC:USDC", "XYZ:TSLA", "USDC"),
        ("CASH-TSLA/USDT0:USDT0", "CASH:TSLA", "USDT0"),
    ],
)
def test_underlying_and_quote_of_names(name, und, quote):
    assert underlying_of(name) == und and quote_of(name) == quote


def test_spot_basis_binance_dated_future_is_the_underlying_and_ranks_after_the_perp():
    # Item 526 (review 2026-12-03, remark 4): BTCUSDT_261226 read as asset BTCUSDT quoted in 261226, so beside a BTC
    # option it made two underlyings and its mark was never a spot.
    option = {"side": "long", "size": 1.0, "instrument": "BTC-26DEC26-80000-C", "kind": "option", "mark": 0.05, "delta": 0.5}
    alone = spot_basis([option, _leg("BTCUSDT_261226", "future", 81000.0)])
    assert alone["underlyings"] == ["BTC"] and alone["problem"] is None
    assert alone["spot"] == 81000.0 and alone["source"] == "mark of BTCUSDT_261226 (future)"
    # a perp mark beats the dated future's (which carries its basis); 81000 vs 80000 is within MARK_DIVERGENCE
    both = spot_basis([option, _leg("BTCUSDT_261226", "future", 81000.0), _leg("BTC/USDT:USDT", "perp", 80000.0)])
    assert both["spot"] == 80000.0 and both["source"] == "mark of BTC/USDT:USDT (perp)" and both["warning"] is None
    # COIN-M BTCUSD_261226 is not read: it stays its own underlying, so a spot still needs reference_spot
    coin_m = spot_basis([option, _leg("BTCUSD_261226", "future", 81000.0)])
    assert coin_m["spot"] is None and coin_m["problem_field"] == "reference_spot"
    assert coin_m["underlyings"] == ["BTC", "BTCUSD"]


# ---------- MCP tools round-trip ----------


async def _rt(state, tmp_path) -> Runtime:
    rt = Runtime(
        Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=str(tmp_path / "positions.sqlite")),
        transports=make_transports(state),
        exchange_factory=FakeEx,
    )
    rt.now = lambda: NOW
    assert rt.store is not None
    await rt.store.init()
    return rt


async def test_positions_add_list_close(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        a = await _call(
            srv,
            "positions_add",
            instrument="BTC-30OCT26-82000-C",
            kind="option",
            side="long",
            size=5.0,
            entry=0.07,
            mark=83000.0,
            delta=0.52,
            gamma=0.00003,
            vega=120.0,
            theta=-55.0,
            tags=["btc", "atm"],
        )
        assert a["data"]["id"] == 1
        lst = (await _call(srv, "positions_list", status="open"))["data"]
        assert lst["count"] == 1 and lst["positions"][0]["instrument"] == "BTC-30OCT26-82000-C"

        closed = (await _call(srv, "positions_close", id=1, note="early exit"))["data"]
        assert closed["status"] == "closed" and closed["note"] == "early exit"

        # Second close must fail
        again = await _call(srv, "positions_close", id=1)
        assert again["ok"] is False
    finally:
        await rt.aclose()


async def test_positions_risk_runs_default_scenarios(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        # long call + short put against the same spot: creates non-trivial net greeks.
        await _call(
            srv,
            "positions_add",
            instrument="BTC-30OCT26-82000-C",
            kind="option",
            side="long",
            size=10.0,
            mark=83000.0,
            delta=0.52,
            gamma=0.00003,
            vega=120.0,
            theta=-55.0,
        )
        await _call(
            srv,
            "positions_add",
            instrument="BTC-30OCT26-80000-P",
            kind="option",
            side="short",
            size=5.0,
            mark=83000.0,
            delta=-0.38,
            gamma=0.00002,
            vega=90.0,
            theta=-42.0,
        )
        # Option marks are premiums, not the BTC price, so the spot comes from reference_spot (item 513).
        risk = (await _call(srv, "positions_risk", reference_spot=83000.0))["data"]
        g = risk["net_greeks"]
        # long call +5.2 delta, short put adds +1.9 delta (short * -delta_put = -(5)*(-0.38) = 1.9)
        assert g["delta"] == pytest.approx(10 * 0.52 - 5 * (-0.38))
        # Default scenario set has 7 rows
        assert len(risk["scenarios"]) == 7
        # +10% spot scenario must appear with a positive pnl (we're net long delta / long gamma)
        up = next(s for s in risk["scenarios"] if s["d_spot_pct"] == 0.10 and s["d_vol_points"] == 0.0)
        assert up["pnl_usd"] > 0
    finally:
        await rt.aclose()


async def test_positions_risk_default_vol_scenarios_are_five_vol_points(state, tmp_path):
    # vega is USD per 1 vol point (analytics/options.py divides by 100), so the ±5 vol-point defaults must give
    # PnL = vega * 5; they used to be ±0.05 and gave vega * 0.05 (item 387).
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=2.0, mark=83000.0, vega=120.0)
        risk = (await _call(srv, "positions_risk"))["data"]
        vol = {s["d_vol_points"]: s["pnl_usd"] for s in risk["scenarios"] if s["d_spot_pct"] == 0.0}
        assert vol == {5.0: pytest.approx(2 * 120.0 * 5), -5.0: pytest.approx(-2 * 120.0 * 5)}
        crash = next(s for s in risk["scenarios"] if s["d_spot_pct"] == -0.10 and s["d_vol_points"] != 0.0)
        # No delta stored: the -10 % leg of the crash is unknown, not zero (item 515; it used to give vega * 5 alone).
        assert crash["d_vol_points"] == 5.0 and crash["pnl_usd"] is None
    finally:
        await rt.aclose()


async def test_positions_risk_user_scenario_uses_vol_points_as_given(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(
            srv,
            "positions_add",
            instrument="BTC-30OCT26-82000-C",
            kind="option",
            side="short",
            size=3.0,
            mark=83000.0,
            delta=0.5,
            vega=100.0,
            theta=-40.0,
        )
        scen = [{"d_spot_pct": 0.02, "d_vol_points": -2.5, "days": 1.0}]
        risk = (await _call(srv, "positions_risk", scenarios=scen, reference_spot=80000.0))["data"]
        assert len(risk["scenarios"]) == 1
        s = risk["scenarios"][0]
        assert s["d_vol_points"] == -2.5 and s["days"] == 1.0
        # short 3: -3 * (0.5 * 1600 + 100 * -2.5 + -40 * 1) = -3 * (800 - 250 - 40) = -1530
        assert s["pnl_usd"] == pytest.approx(-3 * (0.5 * 0.02 * 80000.0 + 100.0 * -2.5 - 40.0 * 1.0))
    finally:
        await rt.aclose()


OPT = {"instrument": "BTC-30OCT26-82000-C", "kind": "option", "side": "long", "size": 2.0, "mark": 0.07, "delta": 0.5, "vega": 100.0}


def _spot_rows(risk):
    return {(s["d_spot_pct"], s["d_vol_points"]): s["pnl_usd"] for s in risk["scenarios"]}


@pytest.mark.parametrize(
    "extra",
    [
        [],  # options only: the option mark (0.07 BTC premium) used to be the spot
        [{"instrument": "BTC/USDT:USDT", "kind": "perp", "side": "long", "size": 1.0, "delta": 1.0}],  # perp without a mark
        [{"instrument": "ETH/USDT:USDT", "kind": "perp", "side": "short", "size": 1.0, "mark": 3000.0, "delta": 1.0}],
    ],
    ids=["option-mark", "no-mark", "two-underlyings"],
)
async def test_positions_risk_without_trusted_spot_nulls_spot_scenarios(state, tmp_path, extra):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        for p in [OPT, *extra]:
            await _call(srv, "positions_add", **p)
        env = await _call(srv, "positions_risk")
        assert env["ok"] is True
        risk = env["data"]
        rows = _spot_rows(risk)
        assert all(rows[k] is None for k in rows if k[0] != 0.0)
        assert rows[(0.0, 5.0)] == pytest.approx(2 * 100.0 * 5) and rows[(0.0, -5.0)] == pytest.approx(-2 * 100.0 * 5)
        assert risk["reference_spot"] is None and risk["reference_spot_source"] is None
        assert [m["field"] for m in env["missing"]] == ["reference_spot"]
        assert any("pnl_usd null" in w and "reference_spot" in w for w in env["warnings"])
        # scenarios without a spot move need no spot: no missing entry, no warning
        vol_only = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": 0.0, "d_vol_points": 1.0}])
        assert vol_only["missing"] == [] and vol_only["warnings"] == []
        assert vol_only["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(200.0)
    finally:
        await rt.aclose()


async def test_positions_risk_spot_from_the_perp_mark_of_the_same_underlying(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", **OPT)
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="short", size=1.0, mark=80000.0, delta=1.0)
        env = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": 0.10, "d_vol_points": 0.0}])
        assert env["ok"] is True and env["missing"] == [] and env["warnings"] == []
        assert env["data"]["reference_spot"] == 80000.0 and env["data"]["reference_spot_source"] == "mark of BTC/USDT:USDT (perp)"
        # net delta 2 * 0.5 - 1 = 0 coins: +10 % of 80000 moves nothing
        assert env["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(0.0)
    finally:
        await rt.aclose()


async def test_positions_risk_hip3_assets_of_one_dex_are_separate_underlyings(state, tmp_path):
    # Review 03.12: splitting on ':' read xyz:TSLA and xyz:NVDA as one "XYZ", and TSLA's mark became NVDA's spot.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    scen = [{"d_spot_pct": 0.10, "d_vol_points": 0.0}]
    try:
        await _call(srv, "positions_add", instrument="xyz:TSLA", kind="perp", side="long", size=2.0, mark=400.0, delta=1.0)
        one = await _call(srv, "positions_risk", scenarios=scen)
        assert one["missing"] == [] and one["warnings"] == []
        assert one["data"]["reference_spot"] == 400.0 and one["data"]["reference_spot_source"] == "mark of xyz:TSLA (perp)"
        assert one["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(2 * 1.0 * 40.0)
        await _call(srv, "positions_add", instrument="xyz:NVDA", kind="perp", side="long", size=1.0, mark=180.0, delta=1.0)
        two = await _call(srv, "positions_risk", scenarios=scen)
        assert two["ok"] is True and two["data"]["scenarios"][0]["pnl_usd"] is None
        assert two["data"]["reference_spot"] is None and [m["field"] for m in two["missing"]] == ["reference_spot"]
        assert any("several underlyings (XYZ:NVDA, XYZ:TSLA)" in w for w in two["warnings"])
    finally:
        await rt.aclose()


SPOT_UP = [{"d_spot_pct": 0.10, "d_vol_points": 0.0}]


@pytest.mark.parametrize("ref", [None, 80000.0])
async def test_positions_risk_no_delta_anywhere_is_null_not_zero(state, tmp_path, ref):
    # Item 515: a perp with a mark and an option, both without delta, gave pnl_usd 0 for every spot move.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="long", size=1.0, mark=80000.0)
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=2.0, mark=0.07, vega=100.0)
        args = {} if ref is None else {"reference_spot": ref}
        env = await _call(srv, "positions_risk", **args)
        assert env["ok"] is True
        rows = _spot_rows(env["data"])
        assert all(rows[k] is None for k in rows if k[0] != 0.0)
        assert rows[(0.0, 5.0)] == pytest.approx(2 * 100.0 * 5)  # vol-only scenarios as before
        assert [m["field"] for m in env["missing"]] == ["delta"]
        assert any("pnl_usd null" in w and "no open position has a delta stored" in w and "(id 1)" in w for w in env["warnings"])
        # vol-only scenarios need no delta: no missing entry, no warning
        vol_only = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": 0.0, "d_vol_points": 1.0}], **args)
        assert vol_only["missing"] == [] and vol_only["warnings"] == []
        assert vol_only["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(200.0)
    finally:
        await rt.aclose()


async def test_positions_risk_some_legs_without_delta_are_named(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="long", size=2.0, mark=80000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=2.0, mark=0.07, vega=100.0)
        env = await _call(srv, "positions_risk", scenarios=SPOT_UP)
        assert env["ok"] is True and env["missing"] == []
        assert env["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(2 * 1.0 * 8000.0)  # the perp only
        assert any("1 of 2 open positions have no delta stored (BTC-30OCT26-82000-C (id 2))" in w for w in env["warnings"])
        # Review 515, remark 4: scenarios without a spot move do not use the delta, so no partial warning
        vol_only = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": 0.0, "d_vol_points": 1.0}])
        assert vol_only["missing"] == [] and vol_only["warnings"] == []
        assert vol_only["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(200.0)
    finally:
        await rt.aclose()


async def test_positions_risk_partial_cover_over_two_underlyings_warns_twice(state, tmp_path):
    # Review 515, remark 4: partial delta cover and a reference_spot over BTC and ETH must both be warned about.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="long", size=1.0, mark=80000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="ETH/USDT:USDT", kind="perp", side="long", size=1.0, mark=3000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=1.0, mark=0.07, vega=100.0)
        env = await _call(srv, "positions_risk", reference_spot=80000.0, scenarios=SPOT_UP)
        assert env["ok"] is True and env["missing"] == []
        assert env["data"]["scenarios"][0]["pnl_usd"] == pytest.approx(2 * 8000.0)
        assert any("several underlyings (BTC, ETH)" in w for w in env["warnings"])
        assert any("1 of 3 open positions have no delta stored (BTC-30OCT26-82000-C (id 3))" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_positions_risk_zero_delta_legs_beside_legs_without_delta_is_null(state, tmp_path):
    # Review 515, remark 1: this book answered pnl_usd 0.0 for a -10 % move, with only a "partial" warning.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", instrument="BTC/USDC", kind="spot", side="long", size=1.0, mark=80000.0, delta=0.0)
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="long", size=5.0, mark=80000.0)
        env = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": -0.10, "d_vol_points": 0.0}])
        assert env["ok"] is True and env["data"]["scenarios"][0]["pnl_usd"] is None
        assert [m["field"] for m in env["missing"]] == ["delta"]
        assert any("pnl_usd null" in w and "the others have delta and gamma 0" in w and "(id 2)" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_positions_risk_hedged_pair_beside_a_leg_without_delta_is_null(state, tmp_path):
    # Item 519 (review 517, remark 1): a carry book (spot long, perp short) plus an option without delta answered
    # pnl_usd 0.0 at -10 % with only a "partial" warning.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    down = [{"d_spot_pct": -0.10, "d_vol_points": 0.0}]
    try:
        await _call(srv, "positions_add", instrument="BTC/USDC", kind="spot", side="long", size=1.0, mark=80000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="short", size=1.0, mark=80000.0, delta=1.0)
        hedged = await _call(srv, "positions_risk", scenarios=down)  # fully covered: a known 0, no caveat
        assert hedged["ok"] is True and hedged["missing"] == [] and hedged["warnings"] == []
        assert hedged["data"]["scenarios"][0]["pnl_usd"] == 0.0
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=1.0, mark=0.07, vega=100.0)
        for args in ({}, {"reference_spot": 80000.0}):
            env = await _call(srv, "positions_risk", scenarios=down, **args)
            assert env["ok"] is True and env["data"]["scenarios"][0]["pnl_usd"] is None
            assert [m["field"] for m in env["missing"]] == ["delta"]
            assert any("pnl_usd null" in w and "net to 0 (they hedge each other)" in w and "(id 3)" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_positions_risk_joined_spot_symbol_is_the_same_asset_as_the_perp(state, tmp_path):
    # Item 523 (review of item 519, remark 3): a spot BTCUSDT long and a BTC/USDT:USDT short read as two underlyings,
    # so the pair needed a reference_spot and was not seen as a hedge.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    down = [{"d_spot_pct": -0.10, "d_vol_points": 0.0}]
    try:
        await _call(srv, "positions_add", instrument="BTCUSDT", kind="spot", side="long", size=1.0, mark=80000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="short", size=1.0, mark=80000.0, delta=1.0)
        hedged = await _call(srv, "positions_risk", scenarios=down)
        assert hedged["ok"] is True and hedged["missing"] == [] and hedged["warnings"] == []
        assert hedged["data"]["reference_spot"] == 80000.0 and hedged["data"]["reference_spot_source"] == "mark of BTCUSDT (spot)"
        assert hedged["data"]["scenarios"][0]["pnl_usd"] == 0.0
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=1.0, mark=0.07, vega=100.0)
        env = await _call(srv, "positions_risk", scenarios=down)
        assert env["data"]["scenarios"][0]["pnl_usd"] is None and [m["field"] for m in env["missing"]] == ["delta"]
        assert any("net to 0 (they hedge each other)" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_positions_risk_binance_dated_future_nets_with_the_perp(state, tmp_path):
    # Item 526: a calendar spread (BTCUSDT_261226 long, BTC/USDT:USDT short) read as two underlyings, so a spot move
    # returned pnl_usd null asking for reference_spot instead of 0.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    down = [{"d_spot_pct": -0.10, "d_vol_points": 0.0}]
    try:
        await _call(srv, "positions_add", instrument="BTCUSDT_261226", kind="future", side="long", size=1.0, mark=81000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="short", size=1.0, mark=80000.0, delta=1.0)
        env = await _call(srv, "positions_risk", scenarios=down)
        assert env["ok"] is True and env["missing"] == [] and env["warnings"] == []
        assert env["data"]["reference_spot"] == 80000.0 and env["data"]["reference_spot_source"] == "mark of BTC/USDT:USDT (perp)"
        assert env["data"]["scenarios"][0]["pnl_usd"] == 0.0
    finally:
        await rt.aclose()


@pytest.mark.parametrize(
    "legs",
    [
        [("long", 1.0, 1e308), ("long", 1.0, 1e308)],  # the gross |delta| overflows (fsum: OverflowError)
        [("long", 1e200, 1e200), ("short", 1e200, 1e200)],  # size * delta is +inf and -inf (fsum: ValueError)
        [("long", 1e200, 1e200)],  # one leg with size * delta = inf must not read as hedged
    ],
)
async def test_positions_risk_overflowing_covered_legs_beside_a_leg_without_delta_is_invalid_input(state, tmp_path, legs):
    # Review of item 519, blocker 1: the hedged-pair check raised out of the tool instead of returning an envelope.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        for side, size, delta in legs:
            await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side=side, size=size, mark=80000.0, delta=delta)
        await _call(srv, "positions_add", instrument="BTC-30OCT26-82000-C", kind="option", side="long", size=1.0, mark=0.07, vega=100.0)
        env = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": -0.10, "d_vol_points": 0.0}])
        assert env["ok"] is False and env["data"] is None
        assert [(m["field"], m["reason"]) for m in env["missing"]] == [("result", "invalid_input")]
    finally:
        await rt.aclose()


async def test_positions_risk_warns_when_stored_linear_marks_diverge(state, tmp_path):
    # Review 515, remark 2: an old spot holding marked 40000 set the spot beside a perp marked 83000, without a word.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", instrument="BTC/USDC", kind="spot", side="long", size=1.0, mark=40000.0, delta=1.0)
        await _call(srv, "positions_add", instrument="BTC/USDT:USDT", kind="perp", side="short", size=1.0, mark=83000.0, delta=1.0)
        env = await _call(srv, "positions_risk", scenarios=SPOT_UP)
        assert env["ok"] is True and env["missing"] == []
        assert env["data"]["reference_spot"] == 40000.0 and env["data"]["reference_spot_source"] == "mark of BTC/USDC (spot)"
        assert any("differ by 107.5%" in w and "pass reference_spot" in w for w in env["warnings"])
        given = await _call(srv, "positions_risk", reference_spot=83000.0, scenarios=SPOT_UP)
        assert given["warnings"] == []
        vol_only = await _call(srv, "positions_risk", scenarios=[{"d_spot_pct": 0.0, "d_vol_points": 1.0}])
        assert vol_only["warnings"] == []
    finally:
        await rt.aclose()


async def test_positions_risk_spot_prefers_the_perp_mark_to_a_newer_future(state, tmp_path):
    # Review 03.12, remark 3: the newest linear leg won, so a dated future's mark (with its basis) beat the perp.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    now = int(NOW.timestamp())
    try:
        await _call(
            srv,
            "positions_add",
            instrument="BTC/USDT:USDT",
            kind="perp",
            side="long",
            size=1.0,
            mark=83000.0,
            delta=1.0,
            opened_ts=now - 100,
        )
        await _call(
            srv, "positions_add", instrument="BTC-27MAR26", kind="future", side="short", size=1.0, mark=90000.0, delta=0.5, opened_ts=now
        )
        env = await _call(srv, "positions_risk", scenarios=SPOT_UP)
        assert env["data"]["reference_spot"] == 83000.0 and env["data"]["reference_spot_source"] == "mark of BTC/USDT:USDT (perp)"
        assert env["data"]["scenarios"][0]["pnl_usd"] == pytest.approx((1.0 - 0.5) * 8300.0)
    finally:
        await rt.aclose()


async def test_morning_briefing_runs_positions_risk_per_underlying_with_real_arguments(state, tmp_path):
    # Review 03.12, remark 4: the prompt called positions_risk() with no arguments, which is null for options only or
    # for BTC with ETH. Every argument it names must exist on the tool.
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        async with Client(srv) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            texts = [
                (await c.get_prompt("morning_briefing", {})).messages[0].content.text,
                (await c.get_prompt("pre_trade_checklist", {"symbol": "BTC/USDT:USDT"})).messages[0].content.text,
            ]
    finally:
        await rt.aclose()
    params = set(tools["positions_risk"].input_schema["properties"])
    assert {"tag", "instrument_filter", "reference_spot"} <= params
    morning = texts[0]
    assert "positions_risk()" not in morning
    calls = re.findall(r"positions_risk\(([^)]*)\)", morning)
    assert calls and all({"tag", "reference_spot"} <= set(re.findall(r"(\w+)=", call)) <= params for call in calls)
    for text in texts:
        after = text.split("positions_risk", 1)[1][:600]
        assert all(re.search(rf"[`(, ]{name}[`=]", after) for name in ("tag", "instrument_filter", "reference_spot")), text[:80]


async def test_positions_risk_reference_spot_over_two_underlyings_warns(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        await _call(srv, "positions_add", **OPT)
        await _call(srv, "positions_add", instrument="ETH-30OCT26-3000-C", kind="option", side="long", size=1.0, mark=0.05, delta=0.4)
        env = await _call(srv, "positions_risk", reference_spot=80000.0, scenarios=[{"d_spot_pct": 0.10, "d_vol_points": 0.0}])
        assert env["ok"] is True and env["missing"] == []
        assert env["data"]["reference_spot"] == 80000.0 and env["data"]["reference_spot_source"] == "reference_spot"
        assert env["data"]["scenarios"][0]["pnl_usd"] == pytest.approx((2 * 0.5 + 0.4) * 8000.0)
        assert any("several underlyings (BTC, ETH)" in w for w in env["warnings"])
    finally:
        await rt.aclose()


async def test_positions_risk_no_open_positions(state, tmp_path):
    rt = await _rt(state, tmp_path)
    srv, _ = build_server(rt)
    try:
        env = await _call(srv, "positions_risk")
        assert env["ok"] is False
        assert any(m["field"] == "positions" for m in env["missing"])
    finally:
        await rt.aclose()
