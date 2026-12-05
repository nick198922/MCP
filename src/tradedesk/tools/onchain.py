from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics import contract_risk as cr
from ..analytics.chain_metrics import overview_summary, resolve_chain, stablecoin_asset, stablecoin_total, tvl_summary
from ..analytics.dex import summarise_pairs, valid_addresses
from ..core.envelope import Builder
from ..runtime import Runtime
from ._util import READ_ONLY

_CHAIN_OK = re.compile(r"^[A-Za-z0-9 _-]{1,40}$")  # no '.': blocks '..' path segments


def _explain_no_goplus_data(b: Builder, rows: list[Any] | None, dex_chain: str) -> None:
    """GoPlus answered without data (empty result, Solana code 7012): say what that most likely means.

    Live 2026-11-20: the empty answers recorded for PEPE (2026-10-23) and BONK (2026-11-19) came from mistyped
    addresses; with the right addresses GoPlus answers in full. DexScreener (already fetched) tells the two cases apart.
    """
    if not any(m.provider == "goplus" and m.reason == "data_unavailable" for m in b.missing):
        return
    if rows is None:
        b.warn(
            f"GoPlus has no data for this address on {dex_chain} and DexScreener did not answer, so it is unknown whether "
            "the address is a traded token there; check the address first. The contract is not checked, which is not a pass."
        )
        return
    n = summarise_pairs(rows, chain=dex_chain, limit=1)["pairs_total"]
    if n == 0:
        b.warn(
            f"GoPlus has no data for this address on {dex_chain} and DexScreener lists no pool for it there either: the "
            "address is most likely mistyped, on another chain, or not a traded token. Check it against the project's "
            "official source before reading this as 'GoPlus does not cover the token'."
        )
        return
    second = (
        "check by hand (no second source for Solana)"
        if dex_chain == cr.SOLANA
        else "honeypot.is (buy/sell simulation; ethereum, bsc and base only) is not scored here without GoPlus, check it by hand"
    )
    b.warn(
        f"GoPlus has no data for this token although DexScreener lists {n} pool(s) for it on {dex_chain}: GoPlus does not "
        f"cover it (or not yet; retry later). The contract is not checked, which is not a pass; {second}."
    )


def _warn_unverifiable_liquidity(b: Builder, n: int) -> None:
    """contract_risk: pools left out of liquidity_to_mcap because likely_fake is None (no canonical address listed)."""
    if n:
        b.warn(
            f"{n} pair(s) match the fake-ticker pattern where no canonical address is listed for that ticker on this "
            "chain (no list for the chain, or the list does not cover the ticker), so their quote/base "
            "addresses could not be checked; they are excluded from liquidity_to_mcap, which uses only the pools the "
            "pattern did not flag (their addresses are not verified on this chain either). It reads unknown if those "
            "give no liquidity or no market cap; otherwise it can pass or fail, and a fail may be caused by the "
            "exclusion. The check stays as reported until the excluded pools are verified by hand."
        )


async def _contract_risk_solana(rt: Runtime, b: Builder, address: str) -> dict[str, Any]:
    """contract_risk for an SPL mint: GoPlus solana/token_security + DexScreener liquidity (no honeypot.is)."""
    mint, err = cr.valid_solana_address(address)
    if mint is None:
        b.miss("address", "goplus", "invalid_argument", err or "invalid address")
        return b.build(None, ok=False)
    sec, rows = await asyncio.gather(
        b.guard("contract_risk", "goplus", rt.goplus.solana_token_security(mint)),
        b.guard("liquidity_to_mcap", "dexscreener", rt.dexscreener.token_pairs([mint])),
    )
    if sec is None:
        _explain_no_goplus_data(b, rows, cr.SOLANA)
        return b.build(None, ok=False)
    liq, mcap, n_fake, n_unverifiable = (None, None, 0, 0)
    if rows is not None:
        liq, mcap, n_fake, n_unverifiable = cr.liquidity_from_pairs(summarise_pairs(rows, chain=cr.SOLANA, limit=100)["pairs"], mint)
    data = cr.assess_solana(sec["token"], liquidity_usd=liq, market_cap_usd=mcap)
    data["chain"] = cr.SOLANA
    data["address"] = mint
    b.miss(
        "honeypot",
        "honeypot_is",
        "data_unavailable",
        "no buy/sell simulation for Solana: honeypot.is covers ethereum, bsc and base only, GoPlus Solana has no honeypot flag",
    )
    b.miss("evm_only_checks", "goplus", "data_unavailable", "EVM checks with no field in the GoPlus Solana schema; see data.not_checked")
    b.warn(
        "Heuristic from one checker (GoPlus) that can lag or be wrong; pass is not proof of safety and not advice; the "
        "filter only cuts the worst (-100 %) outcomes."
    )
    b.warn(
        "Solana: no buy/sell simulation, so honeypot is always unknown and overall cannot be pass; check that the "
        "token can be sold by hand. The token-program powers that can block a sale (non-transferable, frozen by "
        "default, freeze authority, transfer hook, permanent delegate) are read from GoPlus fields; a Token-2022 "
        "pause or a pool-program block is not visible."
    )
    if sec["code"] != 1:
        b.warn("GoPlus returned partial data (code 2); some checks may be unknown.")
    if n_fake:
        b.warn(f"{n_fake} pair(s) look like fake-ticker pools; their liquidity is excluded from liquidity_to_mcap.")
    _warn_unverifiable_liquidity(b, n_unverifiable)
    if data["critical_failed"]:
        b.warn(f"Critical checks failed: {', '.join(data['critical_failed'])}; under the course rules the token is not tradable.")
    if data["unknown"]:
        b.warn(f"{len(data['unknown'])} check(s) unknown; unknown is not pass.")
    return b.build(data)


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,
        description=(
            "DEX pools that trade one or more token addresses (DexScreener public API), sorted by liquidity "
            "(largest first). Numbers are USD floats (price, liquidity, volume 6h/24h, FDV, market cap); "
            "price_change_24h is a decimal (0.05 = +5 %). Each pair has `likely_fake`: true when the base or quote "
            "symbol matches a major asset (BTC, ETH, SOL, USDT, ...) at a NON-canonical address while 24h volume "
            "is under 1 % of a liquidity of at least $1M, the typical pattern of fake-ticker pools with fabricated "
            "liquidity; canonical contracts of major tokens (wSOL, WETH, USDC, USDT, BTC wrappers on the main "
            "chains) are never flagged, nor is the native coin DexScreener reports at the zero address 0x000...0 "
            "(e.g. Uniswap v4 pools) under its chain's own ticker: ETH on ethereum and base, BNB on bsc (any other "
            "ticker there, and other chains, are checked as usual). Canonical lists exist only for solana, ethereum, base, bsc and arbitrum, and "
            "each covers a few tickers only (e.g. base: ETH/WETH and USDC; ethereum: ETH/WETH, USDC, USDT, BTC/WBTC, "
            "DAI): on any other chain, or for a major ticker the chain's list does not cover (e.g. LINK on ethereum, "
            "USDT on base), a pool that matches the pattern gets `likely_fake` null (the address could not be "
            "checked; neither fake nor real, verify by hand), counted in likely_fake_unverifiable_count, while "
            "likely_fake_count counts true only. So LINK, DOGE, XRP, ADA, AVAX, TRX, TON, MATIC, POL, SUI and HYPE are "
            "never true on a named chain (null at most), nor is SOL outside solana or BNB outside bsc. "
            "It is a heuristic, not proof, and a false value does not make a token safe. "
            "Token names and symbols are untrusted "
            "third-party text. Pool data is a snapshot (cached ~15 s); liquidity can be pulled at any time."
        ),
    )
    async def dex_pairs(
        addresses: Annotated[
            list[str],
            Field(description="1-30 token contract addresses (EVM 0x... or Solana base58), looked up as base or quote token."),
        ],
        chain: Annotated[
            str | None, Field(description="Optional DexScreener chain id filter, e.g. 'solana', 'ethereum', 'base', 'bsc'.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Max pairs returned after sorting by liquidity.")] = 20,
    ) -> dict[str, Any]:
        b = Builder()
        addrs, err = valid_addresses(addresses)
        if err:
            b.miss("addresses", "dexscreener", "invalid_argument", err)
            return b.build(None, ok=False)
        rows = await b.guard("pairs", "dexscreener", rt.dexscreener.token_pairs(addrs))
        if rows is None:
            return b.build(None, ok=False)
        data = summarise_pairs(rows, chain=chain, limit=limit, now=rt.now())
        if data["pairs_total"] == 0:
            b.miss("pairs", "dexscreener", "data_unavailable", "no pairs found for the given addresses/chain")
            return b.build(None, ok=False)
        data["addresses"] = addrs
        data["chain_filter"] = chain
        b.warn(
            "likely_fake is a heuristic (major-asset ticker on a non-canonical address, liquidity >= $1M, 24h volume "
            "< 1 % of liquidity; base and quote checked; a matching pool gets null, not true, where no canonical address "
            "is listed for that ticker on that chain); "
            "always verify the contract address against the project's official source."
        )
        if data["likely_fake_count"]:
            b.warn(f"{data['likely_fake_count']} pair(s) look like fake-ticker pools; do not treat their liquidity as real.")
        if data["likely_fake_unverifiable_count"]:
            b.warn(
                f"{data['likely_fake_unverifiable_count']} pair(s) match the fake-ticker pattern where no canonical "
                "address is listed for that ticker on that chain (no list for the chain, or the list does not cover "
                "the ticker), so their token addresses could not be checked (likely_fake is null): this is "
                "neither a fake verdict nor a sign the pool is real; verify those addresses by hand before relying on "
                "their liquidity."
            )
        return b.build(data)

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Token contract safety filter for one token address; EVM part (GoPlus Security token_security, free tier, "
            "cross-checked with honeypot.is and Etherscan; liquidity and market cap from DexScreener). Each check returns verdict pass / fail / unknown with its "
            "value and threshold: honeypot, cannot_sell_all, cannot_buy, selfdestruct, buy_tax, sell_tax and "
            "transfer_tax (decimals, 0.05 = 5 %; > 0.05 fails), tax_modifiable, open_source, proxy, hidden_owner, "
            "mintable, pausable, blacklist, whitelist, owner_change_balance, external_call, trading_cooldown, "
            "anti_whale_modifiable, same_creator_honeypot (GoPlus honeypot_with_same_creator), airdrop_scam and "
            "fake_token (only when GoPlus returns them), ownership_renounced (unknown when GoPlus reports no "
            "owner_address: that means the contract has no owner() function or GoPlus could not detect it, which "
            "is common for legitimate tokens and is not an alarm by itself, but it is not a pass either), "
            "lp_locked (share of the V2-style LP token burned or locked for more than 30 days, >= 0.95 = our own "
            "threshold; a lock without a readable end time is not counted as locked; pass also needs V2-style "
            "pools to hold >= 0.90 of the token's DEX liquidity, because locks of V3/V4 positions are not visible; "
            "unknown when GoPlus lists too few LP holders to decide or the liquidity is mainly V3/V4), "
            "top10_holders (share of non-burned supply, DEX pools excluded, <= 0.30 = our own threshold; unknown "
            "without usable holder shares) and liquidity_to_mcap (DEX liquidity on the chain / market cap, "
            "likely-fake pairs and pairs whose fake-ticker check could not be done (no canonical address listed "
            "for that ticker on the chain) excluded, < 0.10 fails; unknown without both numbers; tokens traded mainly on CEX "
            "fail it by design). Severity is 'critical' (honeypot, cannot sell, cannot buy, selfdestruct, closed "
            "source) or 'red_flag' (acceptable "
            "only with a stated reason). Missing data is always unknown, never pass; `overall` is pass only when "
            "every check passed. Second source: honeypot.is (free buy/sell simulation, ethereum, bsc and base only) "
            "is checked for honeypot, cannot_sell_all, buy_tax and sell_tax; each of these takes the worse verdict "
            "of the two (fail > unknown > pass, taxes as the higher decimal), shows both in `sources`, and a "
            "disagreement (pass vs fail, or taxes more than 0.02 = 2 percentage points apart, our threshold) is "
            "listed in `second_source.disagreements` and `warnings`; `value` and `detail` come from the source that "
            "decided the verdict, and `detail` names it. holder_sell_fail_rate is a honeypot.is-only check of its "
            "holder sell fail-rate flags (share of sampled holders whose simulated sell failed, e.g. blacklist, "
            "wallet limits or cooldowns; not compared with GoPlus): high_fail_rate fails as critical, "
            "medium_fail_rate fails as a red flag, no flag after a successful simulation passes. When honeypot.is "
            "gives no answer (outage, token not found, or a chain it does not cover) these five checks cannot pass, "
            "so `overall` cannot be pass on arbitrum, polygon, optimism or avalanche. honeypot.is simulates on a "
            "pair it picks itself, not necessarily the pool you would trade in. open_source is cross-checked with "
            "Etherscan V2 verified source (contract/getsourcecode, all seven EVM chains, needs ETHERSCAN_API_KEY in "
            "the server environment) under the same rule: the worse verdict wins, Etherscan's explicit 'not "
            "verified' fails, a pass vs fail split is listed in `source_verification.disagreements` and `warnings`. "
            "That 'not verified' reflects only Etherscan's own verification database (Etherscan-family explorers): "
            "a contract verified only elsewhere (e.g. Sourcify, Blockscout or Routescan) may still fail here, and "
            "`warnings` then say to check other verifiers by hand. "
            "It covers the queried address only: for a proxy (source_verification.proxy, implementation) the "
            "implementation's source is not checked. Without an Etherscan answer (no key or a failed request, "
            "shown in `missing`) open_source keeps the GoPlus verdict alone and sources.etherscan is unknown. "
            "Caveats: heuristics from third-party checkers that can lag "
            "or all be wrong, not advice and not proof of safety; it reduces the -100 % tail, it is not a trading "
            "signal. Top-10 holders without wallet clustering understate concentration. Token name and symbol are "
            "untrusted third-party text. "
            "Chains: ethereum, bsc, base, arbitrum, polygon, optimism, avalanche, solana. "
            "Solana (GoPlus solana/token_security, other schema, GoPlus only, no second source and no buy/sell "
            "simulation): honeypot is always unknown (critical; no sell simulation, and Token-2022 pause or "
            "pool-program blocks are not visible to GoPlus), so `overall` cannot be pass on solana and a sale must "
            "be checked by hand; the other checks are non_transferable and default_account_frozen (critical: new token accounts "
            "start frozen), freezable (freeze authority, the usual Solana honeypot), transfer_hook (a custom program "
            "on every transfer), transfer_tax (Token-2022 transfer fee, the worse of the current and scheduled rate, "
            "> 0.05 fails), tax_modifiable (fee authority), mintable, owner_change_balance (permanent delegate), "
            "closable, upgradable (hook or default-state authority), lp_locked (pool-liquidity-weighted GoPlus "
            "burn_percent of the listed pools, >= 0.95; liquidity outside them or without burn_percent is unknown; "
            "lock end times not reported), top10_holders (Raydium pool authorities excluded; unknown when GoPlus "
            "reports zero supply or only zero shares) and liquidity_to_mcap. EVM-only checks (buy/sell tax, open_source, "
            "ownership, ...) are listed in `not_checked` and `missing`, not scored; a GoPlus answer without data "
            "(empty result or code 7012) is ok=false, never safe. In that case `warnings` say whether DexScreener "
            "lists a pool for the address on that chain: no pool usually means a mistyped address or the wrong chain "
            "(the earlier empty answers for PEPE and BONK were mistyped addresses); pools without GoPlus data mean "
            "GoPlus does not cover the token, and the contract is not checked."
        ),
    )
    async def contract_risk(
        chain: Annotated[
            str,
            Field(
                description="Chain: ethereum, bsc, base, arbitrum, polygon, optimism, avalanche or solana "
                "(aliases eth, bnb, arb, sol, ...)."
            ),
        ],
        address: Annotated[
            str,
            Field(
                description="Token address: EVM 0x followed by 40 hex characters, or a Solana SPL mint in base58 "
                "(32-44 characters, case-sensitive)."
            ),
        ],
    ) -> dict[str, Any]:
        b = Builder()
        resolved = cr.resolve_chain(chain)
        if resolved is None:
            b.miss("chain", "goplus", "invalid_argument", f"unsupported chain; use one of: {', '.join(cr.SUPPORTED)}")
            return b.build(None, ok=False)
        dex_chain, chain_id = resolved
        if dex_chain == cr.SOLANA:
            return await _contract_risk_solana(rt, b, address)
        addr, err = cr.valid_evm_address(address)
        if addr is None:
            b.miss("address", "goplus", "invalid_argument", err or "invalid address")
            return b.build(None, ok=False)
        # Etherscan without ETHERSCAN_API_KEY raises a `config` ProviderError before any request: guard records it.
        sec, rows, hp_body, es_item = await asyncio.gather(
            b.guard("contract_risk", "goplus", rt.goplus.token_security(chain_id, addr)),
            b.guard("liquidity_to_mcap", "dexscreener", rt.dexscreener.token_pairs([addr])),
            b.guard("honeypot_is", "honeypot_is", rt.honeypot_is.token_check(chain_id, addr)),
            b.guard("open_source", "etherscan", rt.etherscan.source_code(int(chain_id), addr)),
        )
        if sec is None:
            _explain_no_goplus_data(b, rows, dex_chain)
            return b.build(None, ok=False)
        liq, mcap, n_fake, n_unverifiable = (None, None, 0, 0)
        if rows is not None:
            liq, mcap, n_fake, n_unverifiable = cr.liquidity_from_pairs(summarise_pairs(rows, chain=dex_chain, limit=100)["pairs"], addr)
        hp = cr.parse_honeypot_is(hp_body) if hp_body is not None else None
        es = cr.parse_etherscan_source(es_item) if es_item is not None else None
        data = cr.cross_check(cr.assess(sec["token"], now=rt.now(), liquidity_usd=liq, market_cap_usd=mcap), hp)
        data = cr.cross_check_source(data, es)
        data["chain"] = dex_chain
        data["address"] = addr
        b.warn(
            "Heuristic from third-party checkers (GoPlus flags, honeypot.is buy/sell simulation, Etherscan verified "
            "source) that lag and can all be wrong; "
            "pass is not proof of safety and not advice; the filter only cuts the worst (-100 %) outcomes."
        )
        if hp is None:
            b.warn(
                "honeypot.is gave no answer (see missing): honeypot, cannot_sell_all, buy_tax and sell_tax rest on GoPlus "
                "alone, so none of them can pass, and holder_sell_fail_rate is unknown."
            )
        elif hp["simulation_success"] is not True:
            b.warn(
                "honeypot.is could not simulate a buy and sell of this token, so its verdicts are unknown; a failed "
                "simulation often means trading is restricted, but can also mean no usable pool."
            )
        if hp is not None and hp["risk"] in ("high", "very_high") and hp["is_honeypot"] is not True:
            b.warn(
                f"honeypot.is rates the token's overall risk as {hp['risk']} (see second_source.risk and flags) "
                "although it does not flag a honeypot; treat that as a red flag and check why before trading."
            )
        for d in data["second_source"]["disagreements"]:
            b.warn(
                f"GoPlus and honeypot.is disagree on {d['check']} (GoPlus {d['goplus'][0]}, value {d['goplus'][1]}; "
                f"honeypot.is {d['honeypot_is'][0]}, value {d['honeypot_is'][1]}); the worse verdict is kept."
            )
        if es is None:
            b.warn(
                "Etherscan gave no answer (see missing: no ETHERSCAN_API_KEY or the request failed): open_source rests "
                "on GoPlus alone, without the verified-source cross-check."
            )
        else:
            if es["verified"] is None:
                b.warn("Etherscan's source answer was not recognised, so its open_source verdict is unknown.")
            elif es["verified"] is False:
                b.warn(
                    "Etherscan answered 'not verified', so open_source fails; that reflects only Etherscan's own "
                    "verification database: a contract verified only on another verifier (e.g. Sourcify, Blockscout "
                    "or Routescan) may still show as not verified here. Check other verifiers by hand before "
                    "rejecting the token on open_source alone; if no verifier has the source, treat the code as closed."
                )
            if es["proxy"] is True:
                b.warn(
                    "Etherscan detects a proxy: open_source covers the proxy's own code only; the implementation's "
                    "source is not checked here (onchain_contract_source on the implementation address)."
                )
        for d in data["source_verification"]["disagreements"]:
            b.warn(
                f"GoPlus and Etherscan disagree on open_source (GoPlus {d['goplus'][0]}, value {d['goplus'][1]}; "
                f"Etherscan {d['etherscan'][0]}, verified {d['etherscan'][1]}); the worse verdict is kept."
            )
        if sec["code"] != 1:
            b.warn("GoPlus returned partial data (code 2); some checks may be unknown.")
        if n_fake:
            b.warn(f"{n_fake} pair(s) look like fake-ticker pools; their liquidity is excluded from liquidity_to_mcap.")
        _warn_unverifiable_liquidity(b, n_unverifiable)
        if data["critical_failed"]:
            b.warn(f"Critical checks failed: {', '.join(data['critical_failed'])}; under the course rules the token is not tradable.")
        if data["unknown"]:
            b.warn(f"{len(data['unknown'])} check(s) unknown; unknown is not pass.")
        return b.build(data)

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Chain-level DeFi activity from DefiLlama: TVL (USD), DEX volume 24h (USD) and protocol fees 24h (USD), "
            "each with changes as decimals (0.10 = +10 %). TVL changes compare the latest daily point with 7 and 30 "
            "days earlier. Volume/fees `change_7d` and `change_30d` compare the latest 24h with the single day 7/30 "
            "days ago (noisy); `week_over_week` compares the last 7 days with the 7 days before (steadier). "
            "TVL includes tokens' own price moves, and DefiLlama's definition of fees and volume depends on which "
            "protocols it tracks. Chain names are DefiLlama's (Solana, Ethereum, BSC, Arbitrum, Base, ...); common "
            "aliases such as sol, eth, bnb, arb are accepted."
        ),
    )
    async def chain_metrics(
        chain: Annotated[str, Field(description="Chain name, e.g. 'Solana', 'Ethereum', 'Base', or an alias like 'sol'.")],
    ) -> dict[str, Any]:
        b = Builder()
        if not _CHAIN_OK.match(chain or ""):
            b.miss("chain", "defillama", "invalid_argument", "chain must be a plain name like 'Solana'")
            return b.build(None, ok=False)
        name = resolve_chain(chain)
        # One request each; guard() records failures per panel, so a partial answer is still returned.
        tvl_rows, dex_body, fees_body = await asyncio.gather(
            b.guard("tvl", "defillama", rt.defillama.chain_tvl(name)),
            b.guard("dex_volume_24h", "defillama", rt.defillama.dex_overview(name)),
            b.guard("fees_24h", "defillama", rt.defillama.fees_overview(name)),
        )
        data: dict[str, Any] = {"chain": name}
        data["tvl"] = tvl_summary(tvl_rows, rt.now().timestamp()) if tvl_rows is not None else None
        if data["tvl"] and data["tvl"]["stale"]:
            b.warn(f"TVL series is stale: latest point is {data['tvl']['age_days']} days old.")
        data["dex_volume_24h"] = overview_summary(dex_body) if dex_body is not None else None
        data["fees_24h"] = overview_summary(fees_body) if fees_body is not None else None
        for key, raw in (("tvl", tvl_rows), ("dex_volume_24h", dex_body), ("fees_24h", fees_body)):
            if raw is not None and data[key] is None:
                b.miss(key, "defillama", "data_unavailable", f"no usable {key} data for chain {name}")
        if all(data[k] is None for k in ("tvl", "dex_volume_24h", "fees_24h")):
            return b.build(None, ok=False)
        b.warn("Daily volume and fees are single-day figures; prefer week_over_week for trend. DefiLlama coverage varies by chain.")
        return b.build(data)

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Stablecoin supply from DefiLlama (stablecoins.llama.fi) as descriptive liquidity context, not a trading "
            "signal. `total.usd` is the USD value of every stablecoin DefiLlama tracks (all peg types summed, daily "
            "series), with change_7d / change_30d against the daily point 7 / 30 days earlier, plus age_days and "
            "stale (latest point older than 2 days). `usdt` and `usdc` give circulating supply in USD (tokens counted "
            "at the $1 peg; `price` is DefiLlama's market price) with change_1d / change_7d / change_30d against "
            "DefiLlama's own snapshots 1, 7 and 30 days ago. Changes are decimals (0.01 = +1 %). Caveats: supply is "
            "tokens issued, not tokens on exchanges or deployed as margin; issuer mints and redemptions move it in "
            "lumps; DefiLlama coverage can be revised; the total (last daily point) and USDT / USDC (current) are not "
            "on the same timestamp. No backtest here links supply changes to prices or funding (the related USDe "
            "supply vs next-week funding test was rejected)."
        ),
    )
    async def stablecoin_supply() -> dict[str, Any]:
        b = Builder()
        src = "defillama:stablecoins"
        chart, assets = await asyncio.gather(
            b.guard("total", src, rt.defillama.stablecoin_chart_all()),
            b.guard("usdt_usdc", src, rt.defillama.stablecoin_assets()),
        )
        data: dict[str, Any] = {"total": None, "usdt": None, "usdc": None}
        if chart is not None:
            data["total"] = stablecoin_total(chart, rt.now().timestamp())
            if data["total"] is None:
                b.miss("total", src, "data_unavailable", "no usable points in stablecoincharts/all")
            elif data["total"]["stale"]:
                b.warn(f"Total supply series is stale: latest point is {data['total']['age_days']} days old.")
        if assets is not None:
            for key in ("usdt", "usdc"):
                data[key] = stablecoin_asset(assets, key.upper())
                if data[key] is None:
                    b.miss(key, src, "data_unavailable", f"{key.upper()} not found among DefiLlama stablecoins")
        if all(v is None for v in data.values()):
            return b.build(None, ok=False)
        b.warn(
            "Descriptive liquidity context, not a signal: no backtest in this project ties stablecoin supply changes to "
            "returns or funding (USDe supply growth vs next-week BTC/ETH funding: rejected, r -0.11, 95 % CI "
            "[-0.27, +0.04], n 143 weeks). Supply counts tokens issued, not exchange balances."
        )
        return b.build(data)
