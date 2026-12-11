"""Real Hyperliquid positions -> liquidation map (analytics/hl_liq_map.py) and the position parser of the provider."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tradedesk.analytics import hl_liq_map as lm
from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers import hyperliquid as hl

FIX = Path(__file__).parent / "fixtures"


def state() -> dict:
    return json.loads((FIX / "hyperliquid_clearinghouse_btc_liq_2026-12-11.json").read_text())["state"]


def test_parse_position_rows_real_sample() -> None:
    rows = hl.parse_position_rows(state(), ("BTC", "ETH", "SOL"))
    assert [r["coin"] for r in rows] == ["BTC", "ETH", "SOL"]
    btc = rows[0]
    assert btc["side"] == "short" and btc["size"] == pytest.approx(434.94111) and btc["lev_type"] == "cross" and btc["lev"] == 20
    assert btc["liq_px"] == pytest.approx(111887.7469749876) and btc["margin_used"] == pytest.approx(1016653.097569)
    assert len(hl.parse_position_rows(state())) == 4  # no coin filter
    with pytest.raises(ProviderError):
        hl.parse_position_rows(["not", "a", "state"])


def test_parse_position_rows_older_sample_null_liq() -> None:
    raw = json.loads((FIX / "hyperliquid_clearinghouse_state_2026-10-15.json").read_text())
    btc = hl.parse_position_rows(raw, ("BTC",))[0]
    assert btc["liq_px"] is None and btc["side"] == "long"


def rows() -> list[dict]:
    return [
        {"addr": "a", "coin": "BTC", "side": "long", "size": 2.0, "liq_px": 99_050.0, "value_usd": 200_000.0},
        {"addr": "b", "coin": "BTC", "side": "long", "size": 1.0, "liq_px": 99_099.0, "value_usd": 100_000.0},
        {"addr": "c", "coin": "BTC", "side": "short", "size": 1.0, "liq_px": 101_000.0, "value_usd": 100_000.0},
        {"addr": "d", "coin": "BTC", "side": "short", "size": 3.0, "liq_px": None, "value_usd": 300_000.0},
        {"addr": "e", "coin": "BTC", "side": "long", "size": 1.0, "liq_px": 50_000.0, "value_usd": 100_000.0},
        {"addr": "f", "coin": "ETH", "side": "long", "size": 10.0, "liq_px": 3_000.0, "value_usd": 30_000.0},
    ]


def test_liq_map_bins_safe_and_edges() -> None:
    m = lm.liq_map(rows(), "BTC", 100_000.0)
    by = {b["k"]: b for b in m["bins"]}
    assert by[-10]["long_usd"] == pytest.approx(2 * 99_050 + 99_099)  # [99 000, 99 100)
    assert by[10]["short_usd"] == pytest.approx(101_000)
    assert by[-10]["lo"] == pytest.approx(99_000) and by[-10]["hi"] == pytest.approx(99_100)
    assert m["safe_short_usd"] == pytest.approx(300_000) and m["safe_long_usd"] == 0
    assert m["beyond_below"][0] == pytest.approx(50_000) and m["positions"] == 5
    assert lm.top_bins(m, 1)[0]["k"] == -10
    with pytest.raises(ValueError):
        lm.liq_map(rows(), "BTC", 0.0)


def test_coverage_and_core_accounts() -> None:
    c = lm.coverage(rows(), "BTC", 4.0)
    assert c["long_share"] == pytest.approx(1.0) and c["short_share"] == pytest.approx(1.0)
    core = lm.core_accounts(rows(), ("BTC", "ETH"), {"BTC": 100_000.0, "ETH": 3_000.0}, share=0.5)
    assert core == ["a", "d", "f"]  # BTC: d (3 of 8) then a (5 of 8 >= half); ETH: f alone
    assert lm.core_accounts([], ("BTC",), {"BTC": 1.0}) == []


async def test_provider_failure_is_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "down"})

    h = hl.Hyperliquid(Http("hyperliquid", hl.BASE_URL, retries=0, transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderError):
        await h.clearinghouse_state("0x" + "0" * 40)
    await h.aclose()


async def test_provider_happy_path_real_sample() -> None:
    body = state()

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"type": "clearinghouseState", "user": "0x" + "1" * 40}
        return httpx.Response(200, json=body)

    h = hl.Hyperliquid(Http("hyperliquid", hl.BASE_URL, transport=httpx.MockTransport(handler)))
    got = hl.parse_position_rows((await h.clearinghouse_state("0x" + "1" * 40)).data, ("BTC",))
    assert got[0]["liq_px"] == pytest.approx(111887.7469749876)
    await h.aclose()


def test_meta_sample_open_interest() -> None:
    raw = json.loads((FIX / "hyperliquid_meta_btc_eth_sol_2026-12-11.json").read_text())["raw"]
    ctx = {r["coin"]: r for r in hl.parse_asset_contexts(raw)}
    assert set(ctx) == {"BTC", "ETH", "SOL"} and ctx["BTC"]["open_interest"] > 0
