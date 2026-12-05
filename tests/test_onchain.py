"""dex_pairs (DexScreener) and chain_metrics (DefiLlama): real samples from 2026-10-17 behind MockTransport."""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from mcp import Client

from tradedesk.analytics.chain_metrics import overview_summary, resolve_chain, tvl_summary
from tradedesk.analytics.dex import likely_fake, summarise_pairs, valid_addresses
from tradedesk.config import Settings
from tradedesk.runtime import Runtime
from tradedesk.server import build_server

FIX = Path(__file__).parent / "fixtures"
DEX = json.loads((FIX / "dexscreener_tokens_fartcoin_2026-10-17.json").read_text())
LLAMA = json.loads((FIX / "defillama_solana_2026-10-17.json").read_text())
FART = "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"
NOW = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)

FAKE_SOL = {
    "chainId": "solana",
    "dexId": "raydium",
    "pairAddress": "392Yvfy6iJB5GHkZEFoF5bYtzXZffKVFz4fdmi26vVkw",
    "baseToken": {"address": "5Sqq3NWD98JkcirdDBKRxZFsoZ8f1qqpFp6DSZkoTsHd", "name": "Solana", "symbol": "SOL"},
    "quoteToken": {"address": "So11111111111111111111111111111111111111112", "name": "Wrapped SOL", "symbol": "SOL"},
    "priceUsd": "110.21",
    "volume": {"h24": 347776.17},
    "liquidity": {"usd": 2314314671.08},
    "fdv": 2314591244,
}


async def call(server, name, **args):
    async with Client(server) as c:
        res = await c.call_tool(name, args)
    data = res.structured_content
    if data is None:
        data = json.loads(res.content[0].text)
    return data["result"] if set(data) == {"result"} else data


def make_server(dex_handler=None, llama_handler=None):
    def default_dex(req):
        body = copy.deepcopy(DEX)
        body["pairs"] = [FAKE_SOL, *body["pairs"]]
        return httpx.Response(200, json=body)

    def default_llama(req):
        p = req.url.path
        if p.startswith("/v2/historicalChainTvl/"):
            return httpx.Response(200, json=LLAMA["tvl"])
        if p.startswith("/overview/dexs/"):
            return httpx.Response(200, json=LLAMA["dexs"])
        if p.startswith("/overview/fees/"):
            return httpx.Response(200, json=LLAMA["fees"])
        return httpx.Response(404, text="not mocked")

    tr = {
        "dexscreener": httpx.MockTransport(dex_handler or default_dex),
        "defillama": httpx.MockTransport(llama_handler or default_llama),
    }
    rt = Runtime(Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0), transports=tr)
    rt.now = lambda: NOW
    srv, _ = build_server(rt)
    return srv


async def test_dex_pairs_happy():
    env = await call(make_server(), "dex_pairs", addresses=[FART], limit=5)
    assert env["ok"] is True
    d = env["data"]
    assert d["pairs_total"] == 9 and d["pairs_returned"] == 5
    liqs = [p["liquidity_usd"] for p in d["pairs"]]
    assert liqs == sorted(liqs, reverse=True)
    assert d["pairs"][0]["base_token"]["symbol"] == "SOL" and d["pairs"][0]["likely_fake"] is True
    assert d["likely_fake_count"] == 1 and d["likely_fake_unverifiable_count"] == 0
    real = d["pairs"][1]
    assert real["base_token"]["symbol"] == "Fartcoin"  # trailing space trimmed
    assert isinstance(real["price_usd"], float) and isinstance(real["liquidity_usd"], float)
    assert real["likely_fake"] is False and real["age_days"] > 300
    assert abs(real["price_change_24h"]) < 1  # decimal, not percent
    assert any("fake" in w for w in env["warnings"])
    assert env["evidence"][0]["provider"] == "dexscreener"


async def test_dex_pairs_chain_filter_and_empty():
    srv = make_server()
    env = await call(srv, "dex_pairs", addresses=[FART], chain="ethereum")
    assert env["ok"] is False and env["missing"][0]["reason"] == "data_unavailable"
    env = await call(srv, "dex_pairs", addresses=[FART], chain="Solana")
    assert env["ok"] is True and all(p["chain"] == "solana" for p in env["data"]["pairs"])


async def test_dex_pairs_invalid_address():
    env = await call(make_server(), "dex_pairs", addresses=["bad address/../x"])
    assert env["ok"] is False and env["missing"][0]["reason"] == "invalid_argument"


async def test_dex_pairs_provider_failure():
    srv = make_server(dex_handler=lambda req: httpx.Response(503, text="down"))
    env = await call(srv, "dex_pairs", addresses=[FART])
    assert env["ok"] is False
    assert any(m["provider"] == "dexscreener" for m in env["missing"])


async def test_chain_metrics_happy():
    env = await call(make_server(), "chain_metrics", chain="sol")
    assert env["ok"] is True
    d = env["data"]
    assert d["chain"] == "Solana"
    assert d["tvl"]["usd"] == pytest.approx(5903214861, rel=1e-9)
    assert d["dex_volume_24h"]["usd_24h"] == pytest.approx(2168129752.12)
    # Exact values recomputed by hand from the saved payload (fixture 2026-10-17).
    assert d["tvl"]["change_7d"] == pytest.approx(-0.041617, abs=1e-6)
    assert d["tvl"]["change_30d"] == pytest.approx(0.025422, abs=1e-6)
    dv, fe = d["dex_volume_24h"], d["fees_24h"]
    assert dv["change_1d"] == pytest.approx(2168129752.12 / 2799858606.03 - 1, abs=1e-6)
    assert dv["change_7d"] == pytest.approx(0.096043, abs=1e-6)
    assert dv["change_30d"] == pytest.approx(-0.225829, abs=1e-6)
    assert dv["week_over_week"] == pytest.approx(0.012476, abs=1e-6)
    assert dv["usd_7d_sum"] == pytest.approx(14378281859.72)
    assert fe["change_1d"] == pytest.approx(12431928.33 / 12784889.89 - 1, abs=1e-6)
    assert fe["change_7d"] == pytest.approx(-0.106792, abs=1e-6)
    assert fe["week_over_week"] == pytest.approx(84185669.18 / 107734276.19 - 1, abs=1e-6)
    assert fe["usd_7d_sum"] == pytest.approx(84185669.18)
    assert {e["provider"] for e in env["evidence"]} == {"defillama"} and len(env["evidence"]) == 3


# SYNTHETIC overview bodies (not a real DefiLlama response): round totals chosen so that every change differs, and
# upstream-style change_* fields written by hand as DefiLlama formats them (percent, rounded to 2 dp). The real
# 2026-10-17 fixture was saved without change_*. The field mapping and units were checked live on 2026-11-02 against
# /overview/{dexs,fees}/{Solana,Ethereum}: all 16 fields matched our recomputation to DefiLlama's rounding.
LLAMA_UP = {
    "dexs": {
        "chain": "Synthetic",
        "total24h": 1100.0,
        "total48hto24h": 1000.0,  # +10 %
        "total7d": 7000.0,
        "total14dto7d": 8000.0,  # -12.5 %
        "total30d": 30000.0,
        "total60dto30d": 31000.0,
        "total7DaysAgo": 900.0,  # +22.2222 %
        "total30DaysAgo": 2000.0,  # -45 %
        "change_1d": 10.0,
        "change_7d": 22.22,
        "change_1m": -45.0,
        "change_7dover7d": -12.5,
    },
    "fees": {
        "chain": "Synthetic",
        "total24h": 50.0,
        "total48hto24h": 60.0,  # -16.6667 %
        "total7d": 330.0,
        "total14dto7d": 300.0,  # +10 %
        "total30d": 1500.0,
        "total60dto30d": 1400.0,
        "total7DaysAgo": 45.0,  # +11.1111 %
        "total30DaysAgo": 40.0,  # +25 %
        "change_1d": -16.67,
        "change_7d": 11.11,
        "change_1m": 25.0,
        "change_7dover7d": 10.0,
    },
}
# DefiLlama change field (percent, 2 dp) -> our overview_summary field (decimal)
UPSTREAM_MAP = {"change_1d": "change_1d", "change_7d": "change_7d", "change_1m": "change_30d", "change_7dover7d": "week_over_week"}


async def test_overview_changes_match_defillama_upstream():
    def handler(req):
        kind = "dexs" if req.url.path.startswith("/overview/dexs/") else "fees"
        return httpx.Response(200, json={**LLAMA_UP[kind], "protocols": [{"name": "dropped"}]})

    rt = Runtime(Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0), transports={"defillama": httpx.MockTransport(handler)})
    rt.now = lambda: NOW
    try:
        bodies = {"dexs": (await rt.defillama.dex_overview("Solana")).data, "fees": (await rt.defillama.fees_overview("Solana")).data}
    finally:
        await rt.aclose()
    for kind, body in bodies.items():
        assert "protocols" not in body and all(body[k] == LLAMA_UP[kind][k] for k in UPSTREAM_MAP)
        ours = overview_summary(body)
        for up, mine in UPSTREAM_MAP.items():
            # upstream is percent rounded to 0.01 pp -> decimal tolerance 0.5e-4 (+ float slack)
            assert ours[mine] == pytest.approx(body[up] / 100, abs=6e-5), (kind, up)


async def test_chain_metrics_partial_and_total_failure():
    def partial(req):
        if req.url.path.startswith("/overview/fees/"):
            return httpx.Response(500, text="boom")
        return make_server_default(req)

    def make_server_default(req):
        p = req.url.path
        if p.startswith("/v2/historicalChainTvl/"):
            return httpx.Response(200, json=LLAMA["tvl"])
        return httpx.Response(200, json=LLAMA["dexs"])

    env = await call(make_server(llama_handler=partial), "chain_metrics", chain="Solana")
    assert env["ok"] is True and env["data"]["fees_24h"] is None and env["data"]["tvl"] is not None
    assert any(m["field"] == "fees_24h" for m in env["missing"])

    env = await call(make_server(llama_handler=lambda req: httpx.Response(503, text="down")), "chain_metrics", chain="Solana")
    assert env["ok"] is False and len(env["missing"]) == 3


async def test_chain_metrics_invalid_chain():
    env = await call(make_server(), "chain_metrics", chain="../etc")
    assert env["ok"] is False and env["missing"][0]["reason"] == "invalid_argument"


# Real sample (2026-12-04): DefiLlama's chain is "Hyperliquid L1"; raw "HyperEVM" gave 404 (TVL) / 500 (overview) live.
LLAMA_HL = json.loads((FIX / "defillama_hyperliquid_l1_2026-12-04.json").read_text())
HL_PATHS = {"/v2/historicalChainTvl/Hyperliquid%20L1", "/overview/dexs/Hyperliquid%20L1", "/overview/fees/Hyperliquid%20L1"}


@pytest.mark.parametrize("alias", ["hyperliquid", "HyperEVM"])
async def test_chain_metrics_hyperliquid_alias_real_sample(alias):
    seen = []

    def handler(req):
        path = req.url.raw_path.split(b"?")[0].decode()
        seen.append(path)
        kind = {"/v2/historicalChainTvl/": "tvl", "/overview/dexs/": "dexs", "/overview/fees/": "fees"}
        for prefix, key in kind.items():
            if path in HL_PATHS and path.startswith(prefix):
                return httpx.Response(200, json=LLAMA_HL[key])
        return httpx.Response(404, text="not mocked")

    rt = Runtime(Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0), transports={"defillama": httpx.MockTransport(handler)})
    rt.now = lambda: datetime(2026, 12, 4, 4, 21, tzinfo=UTC)
    srv, _ = build_server(rt)
    env = await call(srv, "chain_metrics", chain=alias)
    assert sorted(seen) == sorted(HL_PATHS)  # one request per endpoint, one name for all three
    assert env["ok"] is True and env["missing"] == []
    d = env["data"]
    assert d["chain"] == "Hyperliquid L1"
    assert d["tvl"]["usd"] == pytest.approx(2254242307) and d["tvl"]["stale"] is False
    assert d["dex_volume_24h"]["usd_24h"] == pytest.approx(1042938425.61)
    assert d["fees_24h"]["usd_24h"] == pytest.approx(14362907.84)
    # Our recomputed changes agree with DefiLlama's own change_* (percent, 2 dp) on the real sample.
    for panel, kind in (("dex_volume_24h", "dexs"), ("fees_24h", "fees")):
        for up, mine in UPSTREAM_MAP.items():
            assert d[panel][mine] == pytest.approx(LLAMA_HL[kind][up] / 100, abs=6e-5), (panel, up)


WSOL = "So11111111111111111111111111111111111111112"
USDC_ETH = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"


def test_canonical_tokens_never_flagged():
    # Real wSOL / USDC with thin turnover: not fake. Same symbol at an unknown address: fake.
    assert likely_fake("SOL", 2.3e9, 3.5e5, chain="solana", address=WSOL)[0] is False
    assert likely_fake("SOL", 2.3e9, 3.5e5, chain="solana", address="5Sqq3NWD98JkcirdDBKRxZFsoZ8f1qqpFp6DSZkoTsHd")[0] is True
    assert likely_fake("USDC", 3e8, 2e6, chain="ethereum", address=USDC_ETH)[0] is False
    assert likely_fake("USDC", 3e8, 2e6, chain="ethereum", address=USDC_ETH.lower())[0] is False
    assert likely_fake("USDC", 3e8, 2e6, chain="ethereum", address="0x" + "ab" * 20)[0] is True
    assert likely_fake("USDC", 3e8, 2e6, chain="base", address=USDC_ETH)[0] is True  # right address, wrong chain
    # case-sensitive on Solana: a case-altered base58 string is a different token
    assert likely_fake("SOL", 2.3e9, 3.5e5, chain="solana", address=WSOL.lower())[0] is True


# Live DexScreener response for wSOL, 2026-11-19 (10 of 30 pairs, upstream fields; see `_source` in the file).
DEX_WSOL = json.loads((FIX / "dexscreener_tokens_wsol_2026-11-19.json").read_text())
STABLES_SOL = {"USDC": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "USDT": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
UNKNOWN_SOL_ADDR = "5Sqq3NWD98JkcirdDBKRxZFsoZ8f1qqpFp6DSZkoTsHd"


async def test_dex_pairs_live_wsol_pools_not_flagged():
    srv = make_server(dex_handler=lambda req: httpx.Response(200, json=DEX_WSOL))
    env = await call(srv, "dex_pairs", addresses=[WSOL], limit=20)
    assert env["ok"] is True
    d = env["data"]
    assert d["pairs_total"] == 10 and d["likely_fake_count"] == 0
    assert all(p["likely_fake"] is False and p["likely_fake_reason"] is None for p in d["pairs"])
    assert all(p["chain"] == "solana" and (p["base_token"]["symbol"], p["base_token"]["address"]) == ("SOL", WSOL) for p in d["pairs"])
    quotes = {p["quote_token"]["symbol"]: p["quote_token"]["address"] for p in d["pairs"]}
    assert {k: quotes[k] for k in STABLES_SOL} == STABLES_SOL and "USD1" in quotes
    assert d["pairs"][0]["liquidity_usd"] == pytest.approx(18393486.79) and d["pairs"][0]["dex"] == "orca"
    assert not any("look like fake-ticker pools" in w for w in env["warnings"])  # the generic heuristic caveat stays


def test_wsol_fixture_canonical_exemption_and_impostor():
    from tradedesk.analytics.dex import MAX_TURNOVER, MIN_LIQUIDITY_USD

    deep = [p for p in DEX_WSOL["pairs"] if p["liquidity"]["usd"] >= MIN_LIQUIDITY_USD]
    assert len(deep) == 8
    # On the live sample every deep wSOL pool turns over >= 5 % a day (orca EGZ7 is the thinnest, 5.1 %), so a SOL
    # impostor with these exact numbers would NOT be flagged: the heuristic needs thin turnover, not just a new address.
    turnovers = [p["volume"]["h24"] / p["liquidity"]["usd"] for p in deep]
    assert min(turnovers) == pytest.approx(124074.49 / 2414497.8, abs=1e-9) and min(turnovers) > 5 * MAX_TURNOVER
    for p in deep:
        liq, vol = p["liquidity"]["usd"], p["volume"]["h24"]
        assert likely_fake("SOL", liq, vol, chain="solana", address=UNKNOWN_SOL_ADDR)[0] is False
        # Scam profile on the same pool: real liquidity, 24h volume cut to 0.5 % of it.
        thin = 0.005 * liq
        assert likely_fake(p["baseToken"]["symbol"], liq, thin, chain=p["chainId"], address=p["baseToken"]["address"])[0] is False
        fake, reason = likely_fake(p["baseToken"]["symbol"], liq, thin, chain=p["chainId"], address=UNKNOWN_SOL_ADDR)
        assert fake is True and "SOL" in reason
        q = p["quoteToken"]
        if q["symbol"] in STABLES_SOL:
            assert likely_fake(q["symbol"], liq, thin, chain="solana", address=q["address"])[0] is False
            assert likely_fake(q["symbol"], liq, thin, chain="solana", address=UNKNOWN_SOL_ADDR)[0] is True

    # Through summarise_pairs: the live pools plus one spoof (copy of the thinnest deep pool, base moved to an unknown
    # address, volume cut to the scam profile) -> only the spoof is flagged.
    spoof = copy.deepcopy(next(p for p in deep if p["pairAddress"].startswith("EGZ7")))
    spoof["pairAddress"] = "SpoofPair1111111111111111111111111111111111"
    spoof["baseToken"]["address"] = UNKNOWN_SOL_ADDR
    spoof["volume"]["h24"] = 0.005 * spoof["liquidity"]["usd"]
    out = summarise_pairs([*DEX_WSOL["pairs"], spoof])
    assert out["pairs_total"] == 11 and out["likely_fake_count"] == 1
    flagged = [p for p in out["pairs"] if p["likely_fake"]]
    assert flagged[0]["pair_address"] == spoof["pairAddress"] and flagged[0]["base_token"]["address"] == UNKNOWN_SOL_ADDR


def _pair(base_sym, base_addr, quote_sym, quote_addr, liq=2.3e9, vol=3.5e5):
    return {
        "chainId": "solana",
        "baseToken": {"address": base_addr, "symbol": base_sym},
        "quoteToken": {"address": quote_addr, "symbol": quote_sym},
        "liquidity": {"usd": liq},
        "volume": {"h24": vol},
    }


def test_fake_checked_on_quote_side_and_real_pool_not_flagged():
    fake_addr = "5Sqq3NWD98JkcirdDBKRxZFsoZ8f1qqpFp6DSZkoTsHd"
    out = summarise_pairs(
        [
            _pair("SOL", WSOL, "USDC", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"),  # real, thin turnover
            _pair("FOO", "FooAddr1", "SOL", fake_addr, liq=5e6, vol=1e3),  # fake SOL as quote
        ]
    )
    real, fake = [p for p in out["pairs"] if p["base_token"]["symbol"] == "SOL"][0], out["pairs"][1]
    assert real["likely_fake"] is False
    assert fake["likely_fake"] is True and fake["likely_fake_reason"].startswith("quote token:")


def test_clean_text_strips_invisible_unicode():
    from tradedesk.analytics.dex import clean_text

    assert clean_text("S​O‮L﻿") == "SOL"
    assert likely_fake(clean_text("S​OL"), 2.3e9, 1.0, chain="solana", address="x")[0] is True


def test_dot_segments_rejected():
    assert valid_addresses([".."])[1] is not None
    assert valid_addresses(["a.b"])[1] is not None


def test_tvl_gap_and_staleness():
    day = 86400
    t0 = 1_700_000_000
    # 15-day hole covering the target (day 23): nearest earlier point is 14 days away -> change_7d is None
    rows = [{"date": t0 + i * day, "tvl": 100.0 + i} for i in range(0, 10)]
    rows += [{"date": t0 + i * day, "tvl": 100.0 + i} for i in range(25, 31)]
    s = tvl_summary(rows)
    assert s["change_7d"] is None
    # a reference exactly 7 days earlier is used; one 1.5 days older than target is still accepted
    full = [{"date": t0 + i * day, "tvl": 100.0 + i} for i in range(0, 31)]
    assert tvl_summary(full)["change_7d"] == pytest.approx(130.0 / 123.0 - 1, abs=1e-6)
    near = [r for r in full if r["date"] != t0 + 23 * day]  # drop the exact day; day 22 is 1 day older
    assert tvl_summary(near)["change_7d"] == pytest.approx(130.0 / 122.0 - 1, abs=1e-6)
    # staleness
    last = t0 + 30 * day
    assert tvl_summary(full, last + 3600)["stale"] is False
    st = tvl_summary(full, last + 5 * day)
    assert st["stale"] is True and st["age_days"] == 5.0


# Polygon has no CANONICAL_TOKENS list, so the address value does not matter for the verdict (Polygon native USDC).
POLY_USDC = "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359"


def test_unlisted_chain_thin_major_pool_is_unverifiable_not_fake():
    # USDC on polygon, $300M liquidity, $2M volume (0.67 % turnover): the fake-ticker pattern, but no list to check.
    fake, reason = likely_fake("USDC", 3e8, 2e6, chain="polygon", address=POLY_USDC)
    assert fake is None
    assert "no canonical token list for chain 'polygon'" in reason and "verify it by hand" in reason
    assert likely_fake("WETH", 3e8, 2e6, chain=" Polygon ", address="0x" + "ab" * 20)[0] is None  # chain case/space
    assert likely_fake("USDC", 3e8, 2e6, chain="hyperevm", address="")[0] is None  # no address either
    # Outside the pattern nothing changes on an unlisted chain.
    assert likely_fake("USDC", 3e8, 1e7, chain="polygon", address=POLY_USDC) == (False, None)  # 3.3 % turnover
    assert likely_fake("USDC", 5e5, 0.0, chain="polygon", address=POLY_USDC) == (False, None)  # under $1M
    assert likely_fake("PEPE", 3e8, 1.0, chain="polygon", address=POLY_USDC) == (False, None)  # not a major ticker
    # Listed chains keep the verdict: an impostor is still True, and an empty chain keeps the bare rule (True).
    assert likely_fake("USDC", 3e8, 2e6, chain="ethereum", address="0x" + "ab" * 20)[0] is True
    assert likely_fake("USDC", 3e8, 2e6, chain="", address=POLY_USDC)[0] is True


def test_listed_chain_ticker_without_canonical_address_is_unverifiable_not_fake():
    """Review 2026-12-04 dex-pairs-unlisted-chain, finding 2: a listed chain whose list has no address for the ticker
    cannot check it either, so a thin pool there is null (was true: a genuine LINK or DAI pool was called fake)."""
    imp = "0x" + "ab" * 20
    fake, reason = likely_fake("LINK", 3e8, 2e6, chain="ethereum", address=imp)
    assert fake is None
    assert "no canonical address for LINK on chain 'ethereum'" in reason and "verify it by hand" in reason
    assert reason.startswith("symbol LINK matches a major asset but 24h volume is 0.6667%")
    for sym, chain in [
        ("DAI", "base"),
        ("USDT", "base"),
        ("BTC", "base"),  # base lists cbBTC only, which is not a BTC/WBTC contract
        ("WBTC", "base"),
        ("DOGE", "ethereum"),
        ("WETH", "bsc"),  # bsc lists the "ETH" peg, no WETH contract
        ("WBTC", "bsc"),  # bsc lists BTCB, no WBTC contract
        ("HYPE", "arbitrum"),
        ("DAI", "solana"),
    ]:
        assert likely_fake(sym, 3e8, 2e6, chain=chain, address=imp)[0] is None, (sym, chain)
    assert likely_fake("link ", 3e8, 2e6, chain=" Ethereum ", address=imp)[0] is None  # symbol/chain case and space
    assert likely_fake("LINK", 3e8, 2e6, chain="ethereum", address="")[0] is None  # no address either
    # Outside the pattern nothing changes.
    assert likely_fake("LINK", 3e8, 1e7, chain="ethereum", address=imp) == (False, None)  # 3.3 % turnover
    assert likely_fake("LINK", 5e5, 0.0, chain="ethereum", address=imp) == (False, None)  # under $1M
    # Tickers the chain's list covers keep True at a non-canonical address (natural equivalents included).
    for sym, chain in [
        ("ETH", "ethereum"),
        ("WETH", "ethereum"),
        ("DAI", "ethereum"),
        ("BTC", "ethereum"),
        ("ETH", "base"),
        ("USDC", "base"),
        ("BNB", "bsc"),
        ("WBNB", "bsc"),
        ("ETH", "bsc"),
        ("BTC", "bsc"),
        ("USDT", "arbitrum"),
        ("WBTC", "arbitrum"),
        ("SOL", "solana"),
        ("WSOL", "solana"),
    ]:
        fake, reason = likely_fake(sym, 3e8, 2e6, chain=chain, address=imp)
        assert fake is True and reason.endswith("; verify the token address"), (sym, chain)
    assert likely_fake("USDC", 3e8, 2e6, chain="ethereum", address="")[0] is True  # covered ticker, empty address
    assert likely_fake("LINK", 3e8, 2e6)[0] is True  # empty chain: the bare rule, as before
    # The canonical-address exemption is untouched.
    assert likely_fake("WETH", 3e8, 2e6, chain="base", address="0x4200000000000000000000000000000000000006") == (False, None)


def test_canonical_symbols_match_lists_and_major_symbols():
    from tradedesk.analytics.dex import CANONICAL_SYMBOLS, CANONICAL_TOKENS, MAJOR_SYMBOLS

    assert set(CANONICAL_SYMBOLS) == set(CANONICAL_TOKENS)
    for chain, syms in CANONICAL_SYMBOLS.items():
        assert syms <= MAJOR_SYMBOLS, (chain, syms - MAJOR_SYMBOLS)
        assert syms, chain
    # Conservative coverage: base lists WETH, USDC and cbBTC only; bsc has no WETH or WBTC contract.
    assert CANONICAL_SYMBOLS["base"] == {"ETH", "WETH", "USDC"}
    assert not {"WETH", "WBTC"} & CANONICAL_SYMBOLS["bsc"]
    # No list covers a ticker for which no list has an address at all.
    covered = set().union(*CANONICAL_SYMBOLS.values())
    assert not {"LINK", "DOGE", "XRP", "ADA", "AVAX", "TRX", "TON", "MATIC", "POL", "SUI", "HYPE"} & covered


# Live DexScreener Uniswap v4 pools with the native coin at the zero address, 2026-12-05 (see `_source` in the file).
DEX_NATIVE0 = json.loads((FIX / "dexscreener_native_zero_address_2026-12-05.json").read_text())
ZERO = "0x0000000000000000000000000000000000000000"


def _native0(prefix: str) -> dict:
    return copy.deepcopy(next(p for p in DEX_NATIVE0["pairs"] if p["pairAddress"].startswith(prefix)))


def test_native_zero_address_fixture_shape():
    """What the live sample shows: 0x0 under "ETH" on ethereum and base, "BNB" on bsc, and the chain-blind label on
    avalanche ("ETH" at ~$5, i.e. native AVAX); no zero-address pool that day met the >= $1M / < 1 % pattern."""
    from tradedesk.analytics.dex import MAX_TURNOVER, MIN_LIQUIDITY_USD

    native = {}
    for p in DEX_NATIVE0["pairs"]:
        side = p["baseToken"] if p["baseToken"]["address"] == ZERO else p["quoteToken"]
        assert side["address"] == ZERO and "v4" in p["labels"]
        native.setdefault(p["chainId"], set()).add(side["symbol"])
        assert not (p["liquidity"]["usd"] >= MIN_LIQUIDITY_USD and p["volume"]["h24"] / p["liquidity"]["usd"] < MAX_TURNOVER)
    assert native == {"ethereum": {"ETH"}, "base": {"ETH"}, "bsc": {"BNB"}, "avalanche": {"ETH"}}
    assert float(_native0("0x6874d3d2b9")["priceUsd"]) < 10  # avalanche "ETH" is AVAX-priced
    assert summarise_pairs(DEX_NATIVE0["pairs"])["likely_fake_count"] == 0


def test_native_coin_at_zero_address_is_not_fake():
    """Review 2026-12-04 dex-unlisted-symbol, remark 2: the real native coin at 0x0 got likely_fake True once its pool
    was quiet and >= $1M. Live thin pools (weETH/ETH 0.13 %, base ETH/USDC 0.0002 % turnover) scaled to $2M liquidity
    at the same turnover: the native side is not flagged (was True)."""
    for prefix, chain in (("0xa2aa16b458", "ethereum"), ("0xfead056987", "base"), ("0xa77d89e40d", "bsc")):
        p = _native0(prefix)
        turnover = p["volume"]["h24"] / p["liquidity"]["usd"]
        p["liquidity"]["usd"] = 2e6
        p["volume"]["h24"] = 2e6 * min(turnover, 0.005)
        out = summarise_pairs([p])
        assert out["pairs"][0]["chain"] == chain
        assert out["pairs"][0]["likely_fake"] is False and out["likely_fake_count"] == 0, prefix
    assert likely_fake("ETH", 3e8, 2e6, chain="ethereum", address=ZERO) == (False, None)
    assert likely_fake(" eth", 3e8, 2e6, chain=" Base ", address=f" {ZERO} ") == (False, None)  # case and space
    assert likely_fake("BNB", 3e8, 2e6, chain="bsc", address=ZERO) == (False, None)


def test_zero_address_exemption_is_native_ticker_and_listed_chain_only():
    # Any other ticker at 0x0 is checked as before: True where the chain's list covers it, null where it does not.
    for sym, chain in [("USDC", "ethereum"), ("WETH", "ethereum"), ("USDT", "ethereum"), ("WETH", "base"), ("USDC", "base")]:
        assert likely_fake(sym, 3e8, 2e6, chain=chain, address=ZERO)[0] is True, (sym, chain)
    assert likely_fake("WBNB", 3e8, 2e6, chain="bsc", address=ZERO)[0] is True
    assert likely_fake("ETH", 3e8, 2e6, chain="bsc", address=ZERO)[0] is True  # bsc's native is BNB
    assert likely_fake("BNB", 3e8, 2e6, chain="ethereum", address=ZERO)[0] is None  # not covered on ethereum
    # Chains left out keep the old verdict: arbitrum (no zero-address pool seen) True, avalanche (no list) null.
    assert likely_fake("ETH", 3e8, 2e6, chain="arbitrum", address=ZERO)[0] is True
    assert likely_fake("ETH", 3e8, 2e6, chain="avalanche", address=ZERO)[0] is None
    assert likely_fake("ETH", 3e8, 2e6, address=ZERO)[0] is True  # no chain: the bare rule
    # A near-zero address is an ordinary contract address, not the native coin.
    assert likely_fake("ETH", 3e8, 2e6, chain="ethereum", address="0x" + "0" * 39 + "1")[0] is True
    # A pool with real native ETH can still be flagged through its other side.
    p = _native0("0xa2aa16b458")  # weETH / ETH(0x0)
    p["baseToken"] = {"address": "0x" + "ab" * 20, "symbol": "USDC", "name": "USD Coin"}
    p["liquidity"]["usd"], p["volume"]["h24"] = 2e6, 1e3
    row = summarise_pairs([p])["pairs"][0]
    assert row["likely_fake"] is True and row["likely_fake_reason"].startswith("symbol USDC")


async def test_dex_pairs_native_zero_address_tool():
    pools = [_native0("0xa2aa16b458"), _native0("0x6874d3d2b9")]
    for p in pools:
        p["liquidity"]["usd"], p["volume"]["h24"] = 2e6, 1e3
    env = await call(make_server(dex_handler=lambda req: httpx.Response(200, json={"pairs": pools})), "dex_pairs", addresses=[ZERO])
    assert env["ok"] is True
    by_chain = {p["chain"]: p for p in env["data"]["pairs"]}
    assert by_chain["ethereum"]["likely_fake"] is False  # native ETH at 0x0 on ethereum
    assert by_chain["avalanche"]["likely_fake"] is None  # no list for avalanche: unchanged
    assert env["data"]["likely_fake_count"] == 0 and env["data"]["likely_fake_unverifiable_count"] == 1
    assert not any("look like fake-ticker pools" in w for w in env["warnings"])


def test_parse_pair_listed_chain_uncovered_side_and_precedence():
    link = "0x" + "1" * 40  # stands in for any LINK address: ethereum's list has none to compare with
    weth = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    out = summarise_pairs(
        [
            _poly_pair("LINK", link, "WETH", weth, chain="ethereum"),  # LINK unverifiable, WETH canonical -> null
            _poly_pair("ETH", "0x" + "e" * 40, "LINK", link, liq=2e8, vol=1e6, chain="ethereum", pair_addr="0x" + "2" * 40),
        ]
    )
    unver, mixed = out["pairs"]
    assert unver["likely_fake"] is None and "no canonical address for LINK on chain 'ethereum'" in unver["likely_fake_reason"]
    assert mixed["likely_fake"] is True and mixed["likely_fake_reason"].startswith("symbol ETH")  # true beats null
    assert out["likely_fake_count"] == 1 and out["likely_fake_unverifiable_count"] == 1


async def test_dex_pairs_uncovered_ticker_on_listed_chain_is_null():
    link = "0x514910771af9ca656af840dff83e8264ecf986ca"
    pool = _poly_pair("LINK", link, "WETH", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", chain="ethereum")
    env = await call(make_server(dex_handler=lambda req: httpx.Response(200, json={"pairs": [pool]})), "dex_pairs", addresses=[link])
    assert env["ok"] is True
    p = env["data"]["pairs"][0]
    assert p["likely_fake"] is None and env["data"]["likely_fake_count"] == 0
    assert env["data"]["likely_fake_unverifiable_count"] == 1
    assert not any("look like fake-ticker pools" in w for w in env["warnings"])
    assert any("the list does not cover the ticker" in w and "could not be checked" in w for w in env["warnings"])


def _poly_pair(base_sym, base_addr, quote_sym, quote_addr, liq=3e8, vol=2e6, chain="polygon", pair_addr="0x" + "1" * 40):
    return {
        "chainId": chain,
        "dexId": "uniswap",
        "pairAddress": pair_addr,
        "baseToken": {"address": base_addr, "symbol": base_sym},
        "quoteToken": {"address": quote_addr, "symbol": quote_sym},
        "liquidity": {"usd": liq},
        "volume": {"h24": vol},
    }


def test_parse_pair_unverifiable_side_and_precedence():
    weth = "0x" + "7" * 40
    out = summarise_pairs(
        [
            _poly_pair("WETH", weth, "USDC", POLY_USDC),  # both sides unverifiable -> base reason
            _poly_pair("FOO", "0x" + "f" * 40, "USDC", POLY_USDC, liq=2e8, vol=1e6, pair_addr="0x" + "2" * 40),  # quote only, 0.5 %
            _poly_pair("FOO", "0x" + "f" * 40, "USDC", POLY_USDC, liq=1e8, vol=5e6, pair_addr="0x" + "3" * 40),  # 5 %
        ]
    )
    both, quote_only, busy = out["pairs"]
    assert both["likely_fake"] is None and both["likely_fake_reason"].startswith("symbol WETH")
    assert quote_only["likely_fake"] is None and quote_only["likely_fake_reason"].startswith("quote token: symbol USDC")
    assert busy["likely_fake"] is False and busy["likely_fake_reason"] is None
    assert out["likely_fake_count"] == 0 and out["likely_fake_unverifiable_count"] == 2


async def test_dex_pairs_counts_and_warns_unverifiable_apart_from_fake():
    """Polygon USDC/WETH thin pool (null) next to the solana fake SOL (true): two counts and two distinct warnings."""

    def handler(req):
        return httpx.Response(200, json={"pairs": [FAKE_SOL, _poly_pair("WETH", "0x" + "7" * 40, "USDC", POLY_USDC)]})

    env = await call(make_server(dex_handler=handler), "dex_pairs", addresses=[POLY_USDC])
    assert env["ok"] is True
    d = env["data"]
    by_chain = {p["chain"]: p for p in d["pairs"]}
    assert by_chain["solana"]["likely_fake"] is True and by_chain["polygon"]["likely_fake"] is None
    assert d["likely_fake_count"] == 1 and d["likely_fake_unverifiable_count"] == 1
    fake_w = [w for w in env["warnings"] if "look like fake-ticker pools" in w]
    unver_w = [w for w in env["warnings"] if "could not be checked" in w]
    assert fake_w == ["1 pair(s) look like fake-ticker pools; do not treat their liquidity as real."]
    assert len(unver_w) == 1 and unver_w[0].startswith("1 pair(s) match the fake-ticker pattern where no canonical address")
    assert "no list for the chain, or the list does not cover the ticker" in unver_w[0]
    assert "neither a fake verdict nor a sign the pool is real" in unver_w[0]
    # The general heuristic warning names the null case too (review 2026-12-04 dex-pairs-unlisted-chain, remark 3).
    gen_w = [w for w in env["warnings"] if w.startswith("likely_fake is a heuristic")]
    assert len(gen_w) == 1 and "gets null, not true, where no canonical address is listed for that ticker" in gen_w[0]
    # Filtered to polygon only: no fake-ticker warning at all, only the unverifiable one.
    env = await call(make_server(dex_handler=handler), "dex_pairs", addresses=[POLY_USDC], chain="polygon")
    assert env["data"]["likely_fake_count"] == 0 and env["data"]["likely_fake_unverifiable_count"] == 1
    assert not any("look like fake-ticker pools" in w for w in env["warnings"])
    assert any("could not be checked" in w for w in env["warnings"])


def test_likely_fake_rules():
    assert likely_fake("SOL", 2.3e9, 3.5e5)[0] is True
    assert likely_fake("sol ", 2.3e9, None)[0] is True
    assert likely_fake("SOL", 5e7, 1.2e8)[0] is False  # genuine turnover
    assert likely_fake("SOL", 5e5, 10.0)[0] is False  # below liquidity floor
    assert likely_fake("PEPE", 5e9, 1.0)[0] is False  # not a major ticker
    assert likely_fake("SOL", None, None)[0] is False


def test_summarise_pairs_robust_to_junk():
    out = summarise_pairs([None, 5, {"baseToken": "x", "liquidity": {"usd": "abc"}}, {"liquidity": {"usd": "10"}}])
    assert out["pairs_total"] == 2 and out["pairs"][0]["liquidity_usd"] == 10.0
    assert valid_addresses([" a ", "a", "b"]) == (["a", "b"], None)
    assert valid_addresses([])[1] is not None
    assert valid_addresses([str(i) for i in range(31)])[1] is not None


def test_chain_summaries_edge_cases():
    assert tvl_summary([]) is None
    assert overview_summary({}) is None
    assert resolve_chain("ETH") == "Ethereum" and resolve_chain("Mantle") == "Mantle"
    only = tvl_summary([{"date": 1000, "tvl": 5}])
    assert only["usd"] == 5 and only["change_7d"] is None
