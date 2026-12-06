from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics.flow_snapshot import levels as book_levels
from ..analytics.liquidity_map import liquidity_map
from ..analytics.orderbook import book_stats, walk_book
from ..analytics.trades import summarise as summarise_trades
from ..core.envelope import Builder
from ..runtime import Runtime
from ._util import MAX_BAR_PRICE, MAX_BAR_VOLUME, READ_ONLY, bar_rows, json_num, r, store_num, timeframe_seconds

EX = Annotated[str, Field(description="ccxt exchange id: binance, binanceusdm (USDT perps), bybit, okx, kraken, coinbase ...")]
SYM = Annotated[str, Field(description="ccxt unified symbol. Spot 'BTC/USDT'; linear perp 'BTC/USDT:USDT'")]
MarketType = Literal["spot", "swap", "future", "option", "any"]
MARKETS_COMPACT_ROWS = 10  # market_markets full rows in the default (compact) answer
OHLCV_COMPACT_ROWS = 10  # market_ohlcv: the latest candles in the default (compact) answer
TICKERS_COMPACT_ROWS = 10  # market_tickers full rows (top by quote volume) in the default (compact) answer
# market_liquidity_map: the deepest public REST book of each venue (live 2026-12-06: Binance USD-M rejects a limit
# outside 5/10/20/50/100/500/1000; Bybit answers 1000 levels a side for spot and linear alike).
LiqExchange = Literal["binance", "binanceusdm", "bybit"]
LIQ_BOOK_LIMIT: dict[str, int] = {"binance": 5000, "binanceusdm": 1000, "bybit": 1000}
USD_QUOTES = frozenset({"USDT", "USDC", "USD", "FDUSD"})


def _level_ok(lv: Any) -> bool:
    """A book level [price, size, ...] with a price in (0, MAX_BAR_PRICE] and a size in [0, MAX_BAR_VOLUME]."""
    if not isinstance(lv, (list, tuple)) or len(lv) < 2:
        return False
    price, size = store_num(lv[0]), store_num(lv[1])
    return price is not None and size is not None and 0 < price <= MAX_BAR_PRICE and 0 <= size <= MAX_BAR_VOLUME


def _liq_refusal(exchange: str, symbol: str, market: Any) -> str | None:
    """Why market_liquidity_map cannot read this market as coins at a quote price, or None. Sizes must be in the base
    asset: an inverse contract or a contract size != 1 would be multiplied by the price as if it were coins."""
    if not isinstance(market, dict):
        hint = " (binanceusdm lists perps only; use binance for spot)" if exchange == "binanceusdm" else ""
        return f"{symbol}: not a market on {exchange}{hint}; use the ccxt unified symbol (market_markets lists them)"
    kind = market.get("type")
    if market.get("option") or kind == "option":
        return f"{symbol}: options are not supported (book in premium, shallow); use the option tools"
    if exchange == "binance" and kind != "spot":
        return f"{symbol}: exchange 'binance' here is Binance spot; for USDT-margined perps use exchange='binanceusdm'"
    if market.get("inverse"):
        return f"{symbol}: inverse contracts (sizes in contracts, not coins) are not supported"
    size = market.get("contractSize")
    if size is not None and size != 1:
        return f"{symbol}: contract size {size} (not 1 coin) is not supported"
    return None


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,
        description=(
            "OHLCV candles (oldest first, columns: ts_ms, open, high, low, close, volume) plus summary over every fetched "
            "candle: period return, annualised close-to-close realised volatility, window high / low and first / last "
            "candle time. timeframe like 1m,5m,1h,4h,1d. "
            "By default the answer is compact: `rows` holds only the latest 10 candles (the summary still covers all "
            "`limit` of them); include_series=true returns every candle. "
            "Units: ts_ms is Unix epoch milliseconds (UTC); prices (and first_close/last_close) are in the symbol's quote "
            "currency; volume is ccxt's unified bar volume, in base-asset units (e.g. BTC for BTC/USDT:USDT; ccxt's "
            "parse_ohlcv picks the base-volume column on binance/bybit/okx perps), though another venue may report "
            "contracts or quote volume; never converted to USD. "
            "summary.return_pct is in percent (first to last close; 1.5 = 1.5 %); summary.realized_vol_annualized is a "
            "decimal (0.45 = 45 %): stdev of close-to-close log-returns scaled by sqrt(365 days / candle size), "
            "present only with at least 10 closes. A candle with a timestamp, price or volume that is not a finite number "
            "in range is dropped (named in `warnings`). "
            "When to pick it: the latest live candles (up to 1000, one request) on any ccxt venue; for longer series "
            "stored by our collector use ohlcv_history; for Hyperliquid coins (prices in USDC) use hyperliquid_candles."
        ),
    )
    async def market_ohlcv(
        exchange: EX,
        symbol: SYM,
        timeframe: Annotated[str, Field(description="Candle size as a ccxt timeframe: 1m, 5m, 15m, 1h, 4h, 1d, ...")] = "1h",
        limit: Annotated[
            int,
            Field(ge=2, le=1000, description="Most recent candles to fetch in one request; a venue with a lower cap returns fewer."),
        ] = 200,
        include_series: Annotated[
            bool,
            Field(
                description=(
                    "Return every fetched candle in `rows`; false (default) = a compact answer: the latest 10 candles "
                    "only. `summary` is computed over every fetched candle either way."
                )
            ),
        ] = False,
    ) -> dict[str, Any]:
        b = Builder()
        try:
            tf_sec = timeframe_seconds(timeframe)
        except ValueError as e:
            b.miss("timeframe", "tradedesk", "config", str(e))
            return b.build(None, ok=False)
        raw = await b.guard("ohlcv", f"ccxt:{exchange}", rt.exchanges.ohlcv(exchange, symbol, timeframe, limit))
        if not raw:
            if raw is not None:
                b.miss("ohlcv", f"ccxt:{exchange}", "data_unavailable", "empty result")
            return b.build(None, ok=False)
        # A candle whose timestamp or price is not a finite number in range (None, a string, NaN / inf, 1e308) is left
        # out of rows and summary: before, it raised out of the tool (log of a negative or infinite close) or showed up
        # in the reply as NaN / Infinity.
        rows, dropped = bar_rows(raw)
        if not rows:
            b.miss("ohlcv", f"ccxt:{exchange}", "data_unavailable", "no numeric close")
            return b.build(None, ok=False)
        if dropped:
            b.warn(f"{dropped} malformed candles (a timestamp, price or volume that is not a finite number in range) dropped")
        closes = [c[4] for c in rows]
        summary: dict[str, Any] = {"candles": len(rows), "first_close": closes[0], "last_close": closes[-1]}
        summary["return_pct"] = r((closes[-1] / closes[0] - 1) * 100, 3)
        if len(closes) >= 10:
            lr = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
            mean = sum(lr) / len(lr)
            var = sum((x - mean) ** 2 for x in lr) / (len(lr) - 1)
            summary["realized_vol_annualized"] = r(math.sqrt(var) * math.sqrt(365 * 86400 / tf_sec), 4)
        # window extent, so the compact answer (latest candles only) still tells the range of the whole fetch
        summary.update(high=max(c[2] for c in rows), low=min(c[3] for c in rows), first_ts_ms=rows[0][0], last_ts_ms=rows[-1][0])
        if not include_series and len(rows) > OHLCV_COMPACT_ROWS:
            b.warn(
                f"compact answer: the latest {OHLCV_COMPACT_ROWS} of {len(rows)} candles in `rows` (summary covers all); "
                "include_series=true for every candle"
            )
            rows = rows[-OHLCV_COMPACT_ROWS:]
        return b.build({"columns": ["ts_ms", "open", "high", "low", "close", "volume"], "rows": rows, "summary": summary})

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Order book snapshot: top levels, mid, spread (bps), bid/ask depth imbalance within 0.1/0.5/1 % of mid. "
            "If notional_usd is given, also estimates average fill price and slippage (bps vs mid) for a market buy and sell of that size."
        ),
    )
    async def market_orderbook(
        exchange: EX,
        symbol: SYM,
        depth: Annotated[
            int,
            Field(
                ge=5,
                le=500,
                description="Book levels per side to request; venues may return fewer. Impact estimates use only these levels.",
            ),
        ] = 100,
        notional_usd: Annotated[float | None, Field(gt=0, description="Order size in quote currency (USD/USDT)")] = None,
    ) -> dict[str, Any]:
        b = Builder()
        ob = await b.guard("orderbook", f"ccxt:{exchange}", rt.exchanges.order_book(exchange, symbol, depth))
        if ob is None:
            return b.build(None, ok=False)
        if not isinstance(ob, dict):
            b.miss("orderbook", f"ccxt:{exchange}", "data_unavailable", f"unexpected response type {type(ob).__name__}")
            return b.build(None, ok=False)
        # A level whose price or size is not a finite number in range is dropped: None (ccxt leaves it for a field the
        # venue omitted), a string, NaN / inf or 1e308 (before, NaN / Infinity reached mid and depth, and an integer
        # beyond the float range raised out of the tool).
        sent = [x if isinstance(x := ob.get(side), list | tuple) else [] for side in ("bids", "asks")]
        bids, asks = ([lv for lv in levels if _level_ok(lv)] for levels in sent)
        if dropped := len(sent[0]) + len(sent[1]) - len(bids) - len(asks):
            b.warn(f"{dropped} malformed book levels (a price or size that is not a finite number in range) dropped")
        if (sent[0] and not bids) or (sent[1] and not asks):
            b.miss("orderbook", f"ccxt:{exchange}", "data_unavailable", "no valid level on one side of the book")
            return b.build(None, ok=False)
        stats = book_stats(bids, asks)
        data: dict[str, Any] = {
            "symbol": symbol,
            "stats": stats,
            "bids_top": bids[:10],
            "asks_top": asks[:10],
            "levels_loaded": [len(bids), len(asks)],
        }
        if notional_usd and stats["mid"]:
            data["impact"] = {
                "buy": walk_book(asks, notional_usd, stats["mid"], "buy"),
                "sell": walk_book(bids, notional_usd, stats["mid"], "sell"),
            }
            if data["impact"]["buy"]["unfilled_usd"] > 0 or data["impact"]["sell"]["unfilled_usd"] > 0:
                b.warn(f"only {len(bids)}/{len(asks)} levels loaded; raise `depth` to size this order")
        return b.build(data)

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Liquidity map of a live Binance or Bybit order book (spot or USDT/USDC-margined linear perp) and the cost of "
            "a market order of a given size. Fetches the deepest public REST book: Binance spot 5000 levels a side, "
            "Binance USD-M 1000, Bybit 1000. Returns mid, best bid / ask, spread_bps; `reach` = how far from the mid the "
            "fetched levels go on each side (decimal, 0.01 = 1 %); `loaded` = levels, base size and USD notional fetched "
            "per side; `bands` at +-1 / 2 / 5 % of the mid: base-asset size (`*_base`) and USD notional (`*_usd`, price x "
            "size) resting on each side, imbalance = (bid - ask) / (bid + ask) in [-1, 1]. A band beyond a side's reach is "
            "null, never a partial sum: live 2026-12-06 the BTC books reached ~4-5 % on Binance spot, ~2-2.5 % on Bybit "
            "spot, ~0.5-0.7 % on Bybit perp and only ~0.3 % on Binance USD-M (all bands null there; coins with coarser "
            "ticks reach further). `walls`: up to 5 per side, the largest single levels (by USD) at least 10x the median "
            "size of their 10 neighbouring levels on each side, nearest first; distance is decimal, usd_before = depth "
            "between the touch and the wall. `voids`: up to 3 per side, thin zones where at least 2 consecutive buckets "
            "(void_bucket_bps wide: the shorter reach, capped at 5 %, split into 40) each hold <= 25 % of the side's median "
            "bucket notional; from/to distance (decimal) and price, USD inside; null on a side whose book is too sparse "
            "(median bucket empty: tick coarser than a bucket). With notional_usd: for a market buy and "
            "sell, avg_price, slippage_bps_vs_mid (average fill vs mid), impact_bps (worst level touched vs mid), "
            "levels_used, and unfilled_usd > 0 when the fetched book is too shallow for the size. Caveats: one snapshot; "
            "displayed size only (iceberg / hidden orders unseen); walls can be pulled before price reaches them "
            "(spoofing); fees not included; USD = the quote currency (USDT read as USD). Refused with missing reason "
            "config (no book request): venue ids instead of unified symbols, options, inverse contracts, contract size "
            "!= 1, perps on exchange='binance' (use binanceusdm). For Hyperliquid use "
            "hyperliquid_book; for any other ccxt venue market_orderbook."
        ),
    )
    async def market_liquidity_map(
        exchange: Annotated[
            LiqExchange,
            Field(
                description="binance = Binance spot, binanceusdm = Binance USDT-margined perps, bybit = Bybit spot or linear perp (by symbol)"
            ),
        ],
        symbol: Annotated[
            str,
            Field(
                description="ccxt unified symbol (not the venue id): spot 'BTC/USDT'; linear perp 'BTC/USDT:USDT'. "
                "Inverse contracts, options and contract size != 1 are refused."
            ),
        ],
        notional_usd: Annotated[
            float | None, Field(gt=0, description="Market order size in quote currency (USD/USDT) to price as a buy and a sell")
        ] = None,
    ) -> dict[str, Any]:
        b = Builder()
        provider = f"ccxt:{exchange}"
        if "/" not in symbol:  # a venue id ('BTCUSD' on Bybit is the inverse perp): refuse before any request
            why = f"{symbol}: use the ccxt unified symbol, e.g. 'BTC/USDT' or 'BTC/USDT:USDT', not the venue id"
            b.miss("symbol", "tradedesk", "config", why)
            return b.build(None, ok=False)
        mk = await b.guard("markets", provider, rt.exchanges.markets(exchange))
        if mk is None:
            return b.build(None, ok=False)
        market = mk.get(symbol) if isinstance(mk, dict) else None
        if why := _liq_refusal(exchange, symbol, market):
            b.miss("symbol", "tradedesk", "config", why)
            return b.build(None, ok=False)
        quote = str(market.get("quote") or "")
        ob = await b.guard("orderbook", provider, rt.exchanges.order_book(exchange, symbol, LIQ_BOOK_LIMIT[exchange]))
        if ob is None:
            return b.build(None, ok=False)
        if not isinstance(ob, dict):
            b.miss("orderbook", provider, "data_unavailable", f"unexpected response type {type(ob).__name__}")
            return b.build(None, ok=False)
        sent = [x if isinstance(x := ob.get(side), list | tuple) else [] for side in ("bids", "asks")]
        bids, asks = book_levels(list(sent[0])), book_levels(list(sent[1]))
        if dropped := len(sent[0]) + len(sent[1]) - len(bids) - len(asks):
            b.warn(f"{dropped} book levels with a price or size that is not a positive finite number in range dropped")
        lm = liquidity_map(bids, asks, notional_usd=notional_usd)
        if lm is None:
            b.miss("orderbook", provider, "data_unavailable", "empty or crossed book")
            return b.build(None, ok=False)
        short = [f"{row['band'] * 100:g} % {side}" for row in lm["bands"] for side in ("bid", "ask") if row[f"{side}_usd"] is None]
        if short:
            b.warn(
                f"bands beyond the fetched book are null ({', '.join(short)}): {len(bids)}/{len(asks)} levels reach "
                f"{lm['reach']['bid'] * 100:.2f} % / {lm['reach']['ask'] * 100:.2f} % of the mid (bid/ask); `loaded` has the depth fetched"
            )
        if sparse := [side for side in ("bid", "ask") if lm["voids"][side] is None]:
            b.warn(
                f"voids not computed on the {' / '.join(sparse)} side: the price tick is coarser than a "
                f"{lm['void_bucket_bps']:g} bps bucket, so most buckets are empty"
            )
        imp = lm.get("impact", {})
        if any(x["unfilled_usd"] > 0 for x in imp.values()):
            b.warn("the fetched book does not hold the whole size on a side: see unfilled_usd; the true cost is higher")
        if quote and quote.upper() not in USD_QUOTES:
            b.warn(f"USD figures are in the quote currency {quote}, not converted")
        b.warn("one snapshot of displayed size: walls can be pulled before price reaches them, hidden orders are unseen; fees not included")
        ts = ob.get("timestamp")
        data = {"exchange": exchange, "symbol": symbol, "book_ts_ms": ts if isinstance(ts, int) and not isinstance(ts, bool) else None}
        return b.build({**data, **lm})

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Tickers for one or several symbols on one exchange (via ccxt): last price, bid / ask, 24h high / low, "
            "baseVolume (base currency), quoteVolume (quote currency, USDT for linear perps), percentage = 24h change in "
            "percent (1.5 = 1.5 %), timestamp in Unix ms, and spread_bps ((ask - bid) / mid in basis points) when bid and "
            "ask are present. Prices are in the symbol's quote currency. One symbol (a string or a one-item list) is "
            "fetched with fetch_ticker, which also works on venues without batch tickers; several symbols, or none for the "
            "venue's full default set, with one fetch_tickers call (some venues reject that: the error is in `missing`). "
            "Rows are sorted by 24h quote volume (desc) and cut to `limit`; `count` is the number before the cut, "
            "`returned` the number after it; `top_movers` = the 3 largest 24h moves by |percentage| among all `count` "
            "rows. By default the answer is compact: `symbols` lists every returned ticker (in volume order) and "
            "`tickers` holds full rows for the top 10 by quote volume only; include_details=true returns a full row for "
            "every returned ticker (no `symbols`). Rows are the same either way. For one symbol read data.tickers[0]."
        ),
    )
    async def market_tickers(
        exchange: EX,
        symbols: Annotated[
            list[str] | str | None,
            Field(
                description="ccxt unified symbol(s), e.g. 'BTC/USDT:USDT' or ['BTC/USDT:USDT', 'ETH/USDT:USDT']. "
                "Omit for the venue's full default set."
            ),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Max rows kept after sorting by quote volume.")] = 50,
        include_details: Annotated[
            bool,
            Field(
                description=(
                    "Return a full row for every returned ticker in `tickers`; false (default) = a compact answer: the "
                    "symbols of every returned ticker in `symbols`, full rows for the top 10 by quote volume only."
                )
            ),
        ] = False,
    ) -> dict[str, Any]:
        b = Builder()
        wanted = list(dict.fromkeys([symbols] if isinstance(symbols, str) else symbols or []))
        if len(wanted) == 1:  # the single-symbol path (the former market_ticker): fetch_ticker works on every venue
            t = await b.guard("ticker", f"ccxt:{exchange}", rt.exchanges.ticker(exchange, wanted[0]))
            if t is None:
                return b.build(None, ok=False)
            if not isinstance(t, dict):
                b.miss("ticker", f"ccxt:{exchange}", "data_unavailable", f"unexpected response type {type(t).__name__}")
                return b.build(None, ok=False)
            named = t.get("symbol")
            tk: Any = {named if isinstance(named, str) and named else wanted[0]: t}
        else:
            tk = await b.guard("tickers", f"ccxt:{exchange}", rt.exchanges.tickers(exchange, wanted or None))
            if not tk:
                if tk is not None:
                    b.miss("tickers", f"ccxt:{exchange}", "data_unavailable", "empty result")
                return b.build(None, ok=False)
            if not isinstance(tk, dict):
                b.miss("tickers", f"ccxt:{exchange}", "data_unavailable", f"unexpected response type {type(tk).__name__}")
                return b.build(None, ok=False)
        rows: list[dict[str, Any]] = []
        for sym, t in tk.items():
            if not isinstance(t, dict):
                continue
            bid, ask = t.get("bid"), t.get("ask")
            nbid, nask = json_num(bid), json_num(ask)  # ccxt hands out numbers: anything else gives no spread
            row = {
                "symbol": sym,
                "last": t.get("last"),
                "bid": bid,
                "ask": ask,
                "high": t.get("high"),
                "low": t.get("low"),
                "baseVolume": t.get("baseVolume"),
                "quoteVolume": t.get("quoteVolume"),
                "percentage": t.get("percentage"),
                "timestamp": t.get("timestamp"),
            }
            if nbid and nask:
                row["spread_bps"] = r((nask - nbid) / ((nask + nbid) / 2) * 1e4, 3)
            rows.append(row)
        rows.sort(key=lambda x: json_num(x.get("quoteVolume")) or 0.0, reverse=True)
        with_pct = [x for x in rows if isinstance(x.get("percentage"), (int, float))]
        top_movers = sorted(with_pct, key=lambda x: abs(x["percentage"]), reverse=True)[:3]
        shown = rows[:limit]
        movers = [{"symbol": x["symbol"], "percentage": x["percentage"], "last": x["last"]} for x in top_movers]
        if include_details:
            return b.build({"count": len(rows), "returned": len(shown), "tickers": shown, "top_movers": movers})
        if len(shown) > TICKERS_COMPACT_ROWS:
            b.warn(
                f"compact answer: full rows for the top {TICKERS_COMPACT_ROWS} of {len(shown)} returned tickers (by quote "
                "volume), every returned symbol in `symbols`; include_details=true for every row"
            )
        return b.build(
            {
                "count": len(rows),
                "returned": len(shown),
                "symbols": [x["symbol"] for x in shown],
                "tickers": shown[:TICKERS_COMPACT_ROWS],
                "top_movers": movers,
            }
        )

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Search tradable markets on one exchange (ccxt load_markets). Filter by substring (`query`, case-insensitive on symbol/id/base/quote), "
            "`market_type` (spot/swap/future/option/any), and `active_only`. Returns slim rows: symbol, type, base, quote, settle, linear/inverse, "
            "contractSize, active, plus expiry/strike/optionType when the venue lists them. Markets rarely change (cached ~1h). "
            "By default the answer is compact: `symbols` lists every returned match (up to `limit`, sorted by symbol) and "
            "`markets` holds full rows for the first 10 of them; `include_details=true` returns full rows for all."
        ),
    )
    async def market_markets(
        exchange: EX,
        query: Annotated[str | None, Field(description="Substring match on symbol/id/base/quote (case-insensitive).")] = None,
        market_type: Annotated[
            MarketType, Field(description="ccxt market type: spot, swap (perpetual), future (dated), option, or any.")
        ] = "any",
        active_only: Annotated[bool, Field(description="Skip markets the venue flags as inactive (delisted or suspended).")] = True,
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=1000,
                description="Max matches returned, sorted by symbol (as `symbols`, or as full rows with include_details); "
                "a warning reports the full match count.",
            ),
        ] = 100,
        include_details: Annotated[
            bool,
            Field(
                description=(
                    "Return a full row for every returned match in `markets`; false (default) = a compact answer: the "
                    "symbols of every returned match in `symbols`, full rows for the first 10 only. Rows are the same either way."
                )
            ),
        ] = False,
    ) -> dict[str, Any]:
        b = Builder()
        mk = await b.guard("markets", f"ccxt:{exchange}", rt.exchanges.markets(exchange))
        if not mk:
            if mk is not None:
                b.miss("markets", f"ccxt:{exchange}", "data_unavailable", "empty result")
            return b.build(None, ok=False)
        q = (query or "").lower().strip() or None
        picked: list[dict[str, Any]] = []
        for sym, m in mk.items():
            if not isinstance(m, dict):
                continue
            if active_only and m.get("active") is False:
                continue
            if market_type != "any" and m.get("type") != market_type:
                continue
            if q:
                hay = " ".join(str(m.get(k) or "") for k in ("symbol", "id", "base", "quote")).lower()
                if q not in hay:
                    continue
            row = {
                "symbol": m.get("symbol") or sym,
                "id": m.get("id"),
                "type": m.get("type"),
                "base": m.get("base"),
                "quote": m.get("quote"),
                "settle": m.get("settle"),
                "linear": m.get("linear"),
                "inverse": m.get("inverse"),
                "contractSize": m.get("contractSize"),
                "active": m.get("active"),
            }
            if m.get("expiry"):
                row["expiry"] = m.get("expiry")
                row["expiryDatetime"] = m.get("expiryDatetime")
            if m.get("strike") is not None:
                row["strike"] = m.get("strike")
            if m.get("optionType"):
                row["optionType"] = m.get("optionType")
            picked.append(row)
        picked.sort(key=lambda x: str(x["symbol"]))
        if len(picked) > limit:
            b.warn(f"matched {len(picked)} markets; returning first {limit}. Narrow `query` or raise `limit`.")
        shown = picked[:limit]
        if include_details:
            return b.build({"total_markets": len(mk), "matched": len(picked), "markets": shown})
        if len(shown) > MARKETS_COMPACT_ROWS:
            b.warn(
                f"compact answer: full rows for the first {MARKETS_COMPACT_ROWS} of {len(shown)} returned markets, every "
                "returned symbol in `symbols`; include_details=true for every row"
            )
        return b.build(
            {
                "total_markets": len(mk),
                "matched": len(picked),
                "symbols": [x["symbol"] for x in shown],
                "markets": shown[:MARKETS_COMPACT_ROWS],
            }
        )

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Recent public trades (ccxt fetch_trades) with aggressor-signed flow: buy/sell counts and notional, delta, "
            "imbalance in [-1, 1] (positive = net taker buys), VWAP for all / buys / sells, cumulative delta end value, "
            "and the largest `top_n` prints. `side` from ccxt is the taker side; venues that do not expose it are reported in `warnings`."
        ),
    )
    async def market_trades(
        exchange: EX,
        symbol: SYM,
        limit: Annotated[
            int, Field(ge=1, le=1000, description="Recent trades to fetch in one request; a venue with a lower cap returns fewer.")
        ] = 200,
        top_n: Annotated[int, Field(ge=1, le=50, description="Largest prints by notional (price × amount, quote currency) to list.")] = 5,
    ) -> dict[str, Any]:
        b = Builder()
        trades = await b.guard("trades", f"ccxt:{exchange}", rt.exchanges.trades(exchange, symbol, limit))
        if not trades:
            if trades is not None:
                b.miss("trades", f"ccxt:{exchange}", "data_unavailable", "empty result")
            return b.build(None, ok=False)
        with_side = sum(1 for t in trades if isinstance(t, dict) and t.get("side"))
        summary = summarise_trades(trades, top_n=top_n)
        if summary.get("count", 0) == 0:
            b.miss("trades", f"ccxt:{exchange}", "data_unavailable", "no usable trades (missing price/amount/side)")
            return b.build(None, ok=False)
        if with_side < len(trades):
            b.warn(f"{len(trades) - with_side}/{len(trades)} trades had no aggressor side and were skipped")
        if (bad := with_side - summary["count"]) > 0:  # NaN / inf / 1e308 / text in a print: no NaN or exception now
            b.warn(f"{bad} trades with a price or amount that is not a finite number in range were skipped")
        return b.build({"symbol": symbol, "fetched": len(trades), "summary": summary})
