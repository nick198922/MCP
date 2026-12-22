"""Wires settings, cache, health and providers together."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from .config import Settings
from .core.cache import TTLCache
from .core.envelope import utcnow
from .core.health import HealthRegistry
from .core.http import Http
from .providers import alternative_me as altme_mod
from .providers import binance_futures as binance_mod
from .providers import binance_spot as binance_spot_mod
from .providers import binance_vision as vision_mod
from .providers import bybit as bybit_mod
from .providers import clevelandfed as clevelandfed_mod
from .providers import coinalyze as coinalyze_mod
from .providers import coinbase as coinbase_mod
from .providers import coingecko as cg_mod
from .providers import defillama as llama_mod
from .providers import deribit as deribit_mod
from .providers import dexscreener as dexs_mod
from .providers import etherscan as etherscan_mod
from .providers import forexfactory as ff_mod
from .providers import goplus as goplus_mod
from .providers import honeypot_is as honeypot_mod
from .providers import hyperliquid as hl_mod
from .providers import mempool as mempool_mod
from .providers import pendle as pendle_mod
from .providers import polymarket as poly_mod
from .providers import thegraph as graph_mod
from .providers import wikimedia as wiki_mod
from .providers.alternative_me import AlternativeMe
from .providers.binance_futures import BinanceFutures
from .providers.binance_spot import BinanceSpot
from .providers.binance_vision import BinanceVision
from .providers.bybit import Bybit
from .providers.clevelandfed import ClevelandFed
from .providers.coinalyze import Coinalyze
from .providers.coinbase import Coinbase
from .providers.coingecko import CoinGecko
from .providers.defillama import DefiLlama
from .providers.deribit import Deribit
from .providers.dexscreener import DexScreener
from .providers.etherscan import Etherscan
from .providers.exchanges import Exchanges
from .providers.forexfactory import ForexFactory
from .providers.goplus import GoPlus
from .providers.honeypot_is import HoneypotIs
from .providers.hyperliquid import Hyperliquid
from .providers.mempool import Mempool
from .providers.pendle import Pendle
from .providers.polymarket import Polymarket
from .providers.thegraph import TheGraph
from .providers.wikimedia import Wikimedia
from .store import Store


class Runtime:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transports: dict[str, httpx.AsyncBaseTransport] | None = None,
        exchange_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        s = self.settings
        self.now: Callable[[], datetime] = utcnow  # overridable clock (tests, replay)
        self.health = HealthRegistry()
        # Last announced provider-health states (alerts/health.py); None until the alerts job loads them from the store.
        # Kept here, not in the job, because the scheduler is rebuilt on every MCP lifespan while health is not.
        self.health_watch: dict[str, Any] | None = None
        self.cache = TTLCache()
        tr = transports or {}

        def http(name: str, base: str, rate: float, burst: int, retries: int | None = None, headers: dict[str, str] | None = None) -> Http:
            return Http(
                name,
                base,
                rate=rate,
                burst=burst,
                timeout=s.http_timeout,
                retries=s.http_retries if retries is None else retries,
                backoff_base=s.http_retry_backoff,
                headers=headers,
                cache=self.cache,
                cache_scale=s.cache_scale,
                health=self.health,
                transport=tr.get(name),
            )

        # ~1 request/s per IP since 2026-11-20 (providers/deribit.py RATE_PER_SECOND); every caller in this process queues here.
        self.deribit = Deribit(http("deribit", deribit_mod.BASE_URL, rate=deribit_mod.RATE_PER_SECOND, burst=deribit_mod.BURST))
        # Archive host for historical trades of expired instruments (research scripts, not tools).
        self.deribit_history = Deribit(http("deribit_history", deribit_mod.HISTORY_URL, rate=5, burst=5))
        self.hyperliquid = Hyperliquid(
            http("hyperliquid", hl_mod.BASE_URL, rate=5, burst=8), stats=http("hyperliquid:stats", hl_mod.STATS_URL, rate=1, burst=2)
        )
        self.binance_futures = BinanceFutures(http("binance_futures", binance_mod.BASE_URL, rate=20, burst=40))
        self.bybit = Bybit(http("bybit", bybit_mod.BASE_URL, rate=20, burst=40))
        # Klines with the taker-buy split (market_flow: spot CVD). Spot weight 2 per kline call vs 6000/min per IP.
        self.binance_spot = BinanceSpot(
            http("binance_spot", binance_spot_mod.BASE_URL, rate=10, burst=20),
            # Margin borrow / repay statistics (margin_borrow_scan, collector job margin_borrow): the website's undocumented
            # endpoint without a published limit, recomputed every 5 min, so a slow bucket; a generic client name.
            web=http("binance_spot:web", binance_spot_mod.WEB_URL, rate=0.5, burst=2, headers={"User-Agent": "python-httpx"}),
        )
        # Candles for the Coinbase premium (market_flow). Public limit is ~10 requests/s per IP; we stay well below.
        self.coinbase = Coinbase(http("coinbase", coinbase_mod.BASE_URL, rate=3, burst=6))
        # Public archive incl. delisted symbols (research scripts; daily metrics also for the liquidation_map tool).
        self.binance_vision = BinanceVision(
            files=http("binance_vision", vision_mod.FILES_URL, rate=20, burst=40),
            listing=http("binance_vision:s3", vision_mod.LISTING_URL, rate=5, burst=10),
        )
        self._tr = tr
        self._bybit_history: Any = None
        self._bybit_public: Any = None
        self._cryptohftdata: Any = None
        self._binance_aggtrades: Any = None
        self.alternative_me = AlternativeMe(http("alternative_me", altme_mod.BASE_URL, rate=2, burst=4))
        self.forexfactory = ForexFactory(http("forexfactory", ff_mod.BASE_URL, rate=0.5, burst=2))
        # Cleveland Fed inflation nowcast files (collector job pm_cpi_snapshot, no tool): two ~7.7 MB files a few times a
        # working day, so a slow bucket and a timeout of its own (the default 10 s is short for that body).
        self.clevelandfed = ClevelandFed(
            Http(
                "clevelandfed",
                clevelandfed_mod.BASE_URL,
                rate=clevelandfed_mod.RATE_PER_SECOND,
                burst=clevelandfed_mod.BURST,
                timeout=max(s.http_timeout, clevelandfed_mod.TIMEOUT_S),
                retries=s.http_retries,
                backoff_base=s.http_retry_backoff,
                cache=self.cache,
                cache_scale=s.cache_scale,
                health=self.health,
                transport=tr.get("clevelandfed"),
            )
        )
        self.dexscreener = DexScreener(http("dexscreener", dexs_mod.BASE_URL, rate=4, burst=8))
        # Free tier without a key. Its request limit is not published in a source we verified (GoPlus answers
        # code 4029 when it is hit), so 0.2/s = 12 per minute is a conservative guess; one call per contract_risk.
        self.goplus = GoPlus(
            http("goplus", goplus_mod.BASE_URL, rate=0.2, burst=2),
            health=self.health,
            ttl=goplus_mod.TTL_SECONDS * s.cache_scale,
        )
        # Second source of contract_risk (buy/sell simulation), free without a key. Its answer says x-ratelimit-limit: 50
        # with an undocumented window, so 0.5/s (30 a minute) stays below it; one call per contract_risk.
        self.honeypot_is = HoneypotIs(http("honeypot_is", honeypot_mod.BASE_URL, rate=honeypot_mod.RATE_PER_SECOND, burst=2))
        self.defillama = DefiLlama(
            http("defillama", llama_mod.BASE_URL, rate=4, burst=8),
            # Stablecoin supply (stablecoin_supply): daily data, two requests per call and cached for 10 min.
            stablecoins=http("defillama:stablecoins", llama_mod.STABLECOINS_URL, rate=1, burst=2),
            # Yield pools (yield_pools, yield_pool_history). No published limit for the free API: 1 req/s is a guess;
            # the pool list is one large body, cached as slimmed rows in the provider for 10 min.
            yields=http("defillama:yields", llama_mod.YIELDS_URL, rate=1, burst=2),
            pools_ttl=llama_mod.POOLS_TTL_SECONDS * s.cache_scale,
        )
        self.pendle = Pendle(http("pendle", pendle_mod.BASE_URL, rate=2, burst=4))
        # Bitcoin network data (btc_* tools). mempool.space publishes no fixed limit for its public API (429 when hit):
        # 1 req/s is a conservative guess; btc_latest_block makes two requests, the other btc_* tools one.
        self.mempool = Mempool(http("mempool", mempool_mod.BASE_URL, rate=1, burst=4))
        # EVM chains through Etherscan V2 (onchain_* tools). Free key: 3 req/s per key, shared with research scripts, so
        # 2 req/s without a burst. The key rides in the query string: a secret of this Http (scrubbed from error text).
        self.etherscan = Etherscan(
            Http(
                "etherscan",
                etherscan_mod.BASE_URL,
                rate=etherscan_mod.RATE_PER_SECOND,
                burst=1,
                timeout=s.http_timeout,
                retries=s.http_retries,
                backoff_base=s.http_retry_backoff,
                secrets=(s.etherscan_api_key,) if s.etherscan_api_key else (),
                cache=self.cache,
                cache_scale=s.cache_scale,
                health=self.health,
                transport=tr.get("etherscan"),
            ),
            api_key=s.etherscan_api_key,
        )
        # Article pageviews + en.wikipedia page metadata (research scripts, not tools). Pageviews allows ~100 req/s per
        # client; we stay far below. Wikimedia asks for a descriptive User-Agent.
        wiki_ua = {"User-Agent": wiki_mod.user_agent()}
        self.wikimedia = Wikimedia(
            http("wikimedia", wiki_mod.PAGEVIEWS_URL, rate=5, burst=10, headers=wiki_ua),
            http("wikimedia:enwiki", wiki_mod.ENWIKI_URL, rate=2, burst=4, headers=wiki_ua),
        )
        self.coinalyze = Coinalyze(
            Http(
                "coinalyze",
                coinalyze_mod.BASE_URL,
                rate=coinalyze_mod.RATE_PER_SECOND,
                burst=5,
                timeout=s.http_timeout,
                retries=s.http_retries,
                backoff_base=s.http_retry_backoff,
                headers=coinalyze_mod.auth_header(s.coinalyze_api_key),
                cache=self.cache,
                cache_scale=s.cache_scale,
                health=self.health,
                transport=tr.get("coinalyze"),
            ),
            has_key=bool(s.coinalyze_api_key),
        )
        self.polymarket = Polymarket(
            gamma=http("polymarket:gamma", poly_mod.GAMMA_URL, rate=5, burst=10),
            clob=http("polymarket:clob", poly_mod.CLOB_URL, rate=5, burst=10),
            # Trade prints (research scripts, not tools).
            data=http("polymarket:data", poly_mod.DATA_URL, rate=3, burst=5),
        )
        # GraphQL subgraphs (research scripts, not tools). Free tier 100k queries a month: slow bucket, at most one retry,
        # a daily budget and a cache of successful answers in the provider (providers/thegraph.py).
        self.thegraph = TheGraph(
            Http(
                "thegraph",
                graph_mod.BASE_URL,
                rate=graph_mod.RATE_PER_SECOND,
                burst=graph_mod.BURST,
                timeout=s.http_timeout,
                retries=min(s.http_retries, 1),
                backoff_base=s.http_retry_backoff,
                headers=graph_mod.headers(s.graph_api_key),
                secrets=(s.graph_api_key,) if s.graph_api_key else (),
                cache=self.cache,
                cache_scale=s.cache_scale,
                health=self.health,
                transport=tr.get("thegraph"),
            ),
            has_key=bool(s.graph_api_key),
            key_problem=graph_mod.key_problem(s.graph_api_key),
            pnl_subgraph_id=s.graph_pnl_subgraph_id,
            health=self.health,
            ttl=graph_mod.TTL_SECONDS * s.cache_scale,
        )
        self.store: Store | None = Store(s.db_path) if s.db_path else None
        self.scheduler: Any | None = None  # built after providers below (see server.lifespan)
        cg_rate = 5.0 if (s.coingecko_api_key or s.coingecko_plan == "pro") else 0.5
        self.coingecko = CoinGecko(
            Http(
                "coingecko",
                cg_mod.base_url(s.coingecko_plan),
                rate=cg_rate,
                burst=max(2, int(cg_rate * 2)),
                timeout=s.http_timeout,
                retries=s.http_retries,
                backoff_base=s.http_retry_backoff,
                headers=cg_mod.auth_header(s.coingecko_plan, s.coingecko_api_key),
                cache=self.cache,
                cache_scale=s.cache_scale,
                health=self.health,
                transport=tr.get("coingecko"),
            )
        )
        self.exchanges = Exchanges(
            self.health,
            cache=self.cache,
            cache_scale=s.cache_scale,
            factory=exchange_factory,
            timeout_ms=int(s.http_timeout * 1000),
            retries=min(s.http_retries, 1),  # one retry after a timeout / connection error (TRADEDESK_HTTP_RETRIES=0 turns it off)
            retry_backoff=s.http_retry_backoff,
        )

    @property
    def bybit_history(self) -> Any:
        """Bybit order book history files (research scripts, not tools): 0.1-0.5 GB per symbol-day, so a slow bucket and
        a generous timeout of its own (httpx applies it to each phase, not to the whole body: no overall cap on a
        download). Built lazily with a local import: the pm-cpi scanner's CODE_PATHS (a registered forward) lists every
        module that `runtime` imports at load time, and this provider is not one of them. Since `Http` registers in
        `health` when constructed, `bybit_history` shows up in `system_health` only after a script has used it."""
        if self._bybit_history is None:
            from .providers import bybit_history as mod

            s = self.settings
            self._bybit_history = mod.BybitHistory(
                Http(
                    "bybit_history",
                    mod.BASE_URL,
                    rate=mod.RATE_PER_SECOND,
                    burst=mod.BURST,
                    timeout=max(s.http_timeout, mod.TIMEOUT_S),
                    retries=s.http_retries,
                    backoff_base=s.http_retry_backoff,
                    cache=self.cache,
                    cache_scale=s.cache_scale,
                    health=self.health,
                    transport=self._tr.get("bybit_history"),
                )
            )
        return self._bybit_history

    @property
    def bybit_public(self) -> Any:
        """Bybit public trade archive listing (research scripts, not tools): the survivorship-free list of USDT linear
        contracts and their trading days. Lazy with a local import, like ``bybit_history``."""
        if self._bybit_public is None:
            from .providers import bybit_public as mod

            s = self.settings
            self._bybit_public = mod.BybitPublic(
                Http(
                    "bybit_public",
                    mod.BASE_URL,
                    rate=mod.RATE_PER_SECOND,
                    burst=mod.BURST,
                    timeout=max(s.http_timeout, mod.TIMEOUT_S),
                    retries=s.http_retries,
                    backoff_base=s.http_retry_backoff,
                    cache=self.cache,
                    cache_scale=s.cache_scale,
                    health=self.health,
                    transport=self._tr.get("bybit_public"),
                )
            )
        return self._bybit_public

    @property
    def cryptohftdata(self) -> Any:
        """CryptoHFTData order-book history, one Parquet file per hour (research scripts, not tools; card
        IDEA-20261208-spot-book-history). Built lazily with a local import, like ``bybit_history``: the MCP server path
        never loads it, and it shows up in ``system_health`` only after a script has used it."""
        if self._cryptohftdata is None:
            from .providers import cryptohftdata as mod

            s = self.settings
            self._cryptohftdata = mod.CryptoHFTData(
                Http(
                    "cryptohftdata",
                    mod.BASE_URL,
                    rate=mod.RATE_PER_SECOND,
                    burst=mod.BURST,
                    timeout=max(s.http_timeout, mod.TIMEOUT_S),
                    retries=s.http_retries,
                    backoff_base=s.http_retry_backoff,
                    cache=self.cache,
                    cache_scale=s.cache_scale,
                    health=self.health,
                    transport=self._tr.get("cryptohftdata"),
                    follow_redirects=True,  # /download answers with a redirect to the file's storage
                )
            )
        return self._cryptohftdata

    @property
    def binance_aggtrades(self) -> Any:
        """Binance aggTrades windows from data.binance.vision with a 2-hour block cache outside git (research scripts,
        not tools; card IDEA-20261219-savage-system, item 2). Lazy with a local import, like ``cryptohftdata``: its own
        slow bucket and long timeout (a day file is tens to hundreds of MB)."""
        if self._binance_aggtrades is None:
            from .providers import binance_aggtrades as mod

            s = self.settings
            self._binance_aggtrades = mod.BinanceAggTrades(
                Http(
                    "binance_aggtrades",
                    mod.BASE_URL,
                    rate=mod.RATE_PER_SECOND,
                    burst=mod.BURST,
                    timeout=max(s.http_timeout, mod.TIMEOUT_S),
                    retries=s.http_retries,
                    backoff_base=s.http_retry_backoff,
                    cache=self.cache,
                    cache_scale=s.cache_scale,
                    health=self.health,
                    transport=self._tr.get("binance_aggtrades"),
                )
            )
        return self._binance_aggtrades

    async def aclose(self) -> None:
        await self.deribit.http.aclose()
        await self.deribit_history.http.aclose()
        await self.hyperliquid.aclose()
        await self.binance_futures.http.aclose()
        await self.bybit.http.aclose()
        await self.binance_spot.aclose()
        await self.coinbase.http.aclose()
        await self.binance_vision.aclose()
        if self._bybit_history is not None:
            await self._bybit_history.aclose()
        if self._bybit_public is not None:
            await self._bybit_public.aclose()
        if self._cryptohftdata is not None:
            await self._cryptohftdata.aclose()
        if self._binance_aggtrades is not None:
            await self._binance_aggtrades.aclose()
        await self.alternative_me.http.aclose()
        await self.forexfactory.http.aclose()
        await self.clevelandfed.http.aclose()
        await self.dexscreener.http.aclose()
        await self.goplus.http.aclose()
        await self.honeypot_is.http.aclose()
        await self.defillama.aclose()
        await self.pendle.http.aclose()
        await self.mempool.http.aclose()
        await self.etherscan.http.aclose()
        await self.wikimedia.aclose()
        await self.coinalyze.http.aclose()
        await self.polymarket.aclose()
        await self.thegraph.aclose()
        await self.coingecko.http.aclose()
        await self.exchanges.aclose()
        if self.store is not None:
            await self.store.aclose()
