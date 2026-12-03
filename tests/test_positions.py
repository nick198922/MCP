from __future__ import annotations

import json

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


@pytest.mark.parametrize(
    "name, und, quote",
    [
        ("BTC-30OCT26-82000-C", "BTC", None),
        ("BTC-PERPETUAL", "BTC", None),
        ("BTC_USDC-PERPETUAL", "BTC", "USDC"),
        ("BTC/USDT:USDT", "BTC", "USDT"),
        ("ETH/BTC", "ETH", "BTC"),
        ("ETH_BTC", "ETH", "BTC"),
        ("BTCUSDT", "BTCUSDT", None),
        ("xyz:TSLA", "XYZ:TSLA", None),
        ("xyz:NVDA", "XYZ:NVDA", None),
        ("XYZ-TSLA/USDC:USDC", "XYZ:TSLA", "USDC"),
    ],
)
def test_underlying_and_quote_of_names(name, und, quote):
    assert underlying_of(name) == und and quote_of(name) == quote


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
        assert crash["d_vol_points"] == 5.0 and crash["pnl_usd"] == pytest.approx(2 * 120.0 * 5)  # no delta / gamma stored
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
