from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics.coinalyze_series import FUNDING_PCT_TO_DECIMAL, long_short_series, ohlc_series, sum_histories
from ..analytics.liquidations_agg import (
    EXCHANGE_CODES,
    aggregated_symbol,
    api_interval,
    binance_step_warning,
    exchange_symbol,
    parse_exchanges,
    summarise,
)
from ..core.envelope import Builder, Fetched
from ..runtime import Runtime
from ._util import READ_ONLY

HOURLY_CAP_DAYS = 30
BINANCE_ONLY = (
    "Binance only (suffix '.A' = Binance in Coinalyze; verified against Binance OI/funding/long-short, not an "
    "all-exchange sum); the current (last) interval is still open."
)
ALLOWED_EXCHANGES = "allowed: 'binance' (code '.A') and 'bybit' (code '.6', USDT-margined only)"
USD_NOTE = (
    "USD values are Coinalyze's own conversion: coins x the close of the interval (checked on daily liquidations "
    "2026-10-25: coins x the day's Binance USD-M close), not each value at its own price, so on crash days the USD "
    "figures are shifted against the coin counts. Each liquidation at its own price: liquidations_summary (our own "
    "live stream, last 24 h; its Binance rows written by the old parser, before the 2026-11-28 fix was deployed, are "
    "understated several times)."
)

Interval = Annotated[Literal["daily", "hourly"], Field(description="Bucket size (UTC-aligned).")]
Days = Annotated[int, Field(ge=1, le=365, description="Look-back window in days (hourly is capped at 30 days).")]
Margin = Annotated[Literal["usdt", "usd"], Field(description="'usdt' = USDT-margined perps (default), 'usd' = coin-margined perps.")]
Symbol = Annotated[str, Field(description="Base asset ticker, e.g. 'BTC', 'ETH', 'SOL'.")]
Exchanges = Annotated[
    list[str] | None,
    Field(
        description=(
            "Exchanges to sum, by name or Coinalyze code: 'binance' / '.A' (default when omitted) and 'bybit' / '.6' "
            "(USDT-margined only). Any other value is rejected (no request is made)."
        )
    ),
]


def _exchange_symbols(b: Builder, field: str, symbol: str, margin: str, exchanges: Sequence[str] | None) -> list[tuple[str, str]] | None:
    """[(exchange, coinalyze symbol)] for the validated whitelist, or None after recording `missing`."""
    names, bad = parse_exchanges(exchanges)
    if bad or not names:
        head = f"unknown exchange(s) {bad[:3]}" if bad else "no exchange given"
        b.miss("exchanges", "coinalyze", "invalid_argument", f"{head}; {ALLOWED_EXCHANGES}")
        return None
    pairs: list[tuple[str, str]] = []
    for ex in names:
        sym = exchange_symbol(symbol, margin, ex)
        if sym is None:
            b.miss(f"{field}.{ex}", "coinalyze", "invalid_argument", f"no verified Coinalyze symbol on {ex} for margin='{margin}'")
            continue
        pairs.append((ex, sym))
    return pairs or None


async def _summed(
    b: Builder,
    field: str,
    label: str,
    pairs: list[tuple[str, str]],
    fetch: Callable[[str], Awaitable[Fetched]],
    parse: Callable[[list[Any]], dict[str, Any] | None],
    keys: tuple[str, ...],
) -> dict[str, Any] | None:
    """Fetch every (exchange, symbol), parse each, sum across the exchanges that returned data.

    A failed or empty exchange goes to `missing` and the rest is summed; None (after `missing`) if nothing is left.
    Adds `symbol` (comma-joined symbols used) and `exchanges` (one entry per exchange used) to the data.
    """
    raws = await asyncio.gather(*(b.guard(f"{field}.{ex}", "coinalyze", fetch(sym)) for ex, sym in pairs))
    used: list[tuple[str, str, list[Any], dict[str, Any]]] = []
    for (ex, sym), rows in zip(pairs, raws, strict=True):
        if rows is None:
            continue
        one = parse(rows)
        if one is None:
            b.miss(f"{field}.{ex}", "coinalyze", "data_unavailable", f"no {label} history for {sym} in the range")
            continue
        used.append((ex, sym, rows, one))
    if not used:
        return None
    names = [u[0] for u in used]
    if len(used) == 1:
        data = used[0][3]
    else:
        merged, dropped = sum_histories([u[2] for u in used], keys)
        data = parse(merged)
        if data is None:
            b.miss(field, "coinalyze", "data_unavailable", f"no {label} interval common to {', '.join(names)}")
            return None
        if dropped:
            b.warn(f"{dropped} interval(s) left out of the sum: not present on every selected exchange.")
    lost = [ex for ex, _ in pairs if ex not in names]
    if lost:
        b.warn(f"partial sum: {', '.join(lost)} returned no data (see missing); figures cover {', '.join(names)} only.")
    if names == ["binance"]:
        b.warn(BINANCE_ONLY)
    else:
        b.warn(
            f"Sum of {', '.join(names)} only, not a market-wide total (other venues are not included); the current "
            "(last) interval is still open."
        )
    data["symbol"] = ",".join(u[1] for u in used)
    data["exchanges"] = [
        {"exchange": ex, "code": EXCHANGE_CODES[ex], "symbol": sym, "intervals": len(one["rows"])} for ex, sym, _, one in used
    ]
    return data


def _window(b: Builder, rt: Runtime, symbol: str, margin: str, interval: str, days: int) -> tuple[str, int, int, int] | None:
    """(coinalyze symbol, span_days, aligned start, end) or None after recording `missing` for a bad symbol."""
    sym = aggregated_symbol(symbol, margin)
    if sym is None:
        b.miss("symbol", "coinalyze", "invalid_argument", "symbol must be a plain ticker like 'BTC'")
        return None
    span_days = HOURLY_CAP_DAYS if interval == "hourly" and days > HOURLY_CAP_DAYS else days
    if span_days != days:
        b.warn(f"hourly history is capped at {HOURLY_CAP_DAYS} days; days was reduced to {HOURLY_CAP_DAYS}.")
    step = 3600 if interval == "hourly" else 86_400
    end = int(rt.now().timestamp())
    start = end - span_days * 86_400
    return sym, span_days, start // step * step, end


def _gap_warning(b: Builder, gaps: int) -> None:
    if gaps:
        b.warn(f"{gaps} gap(s) in the series (missing intervals); stats cover only returned rows.")


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Historical long/short liquidations of a perpetual from Coinalyze (needs the COINALYZE_API_KEY setting), "
            "on Binance by default or summed over the selected exchanges: exchanges = 'binance' (Coinalyze code "
            "'.A') and/or 'bybit' ('.6', USDT-margined only); no other codes are accepted. Each code is one "
            "exchange, not an all-exchanges aggregate; the response lists the exchanges used, and an exchange that "
            "fails or has no data goes to `missing` while the rest is summed (only intervals present on every used "
            "exchange are summed). Per interval: long (forced sells of longs), short (forced buys of shorts), "
            "total, net = long - short, long_share in [0, 1]; plus totals and the peak interval. Units: USD by "
            "default, or base-asset coins with in_usd=false. USD in Coinalyze = coins x the close of the day "
            "(interval), not each liquidation at its own price, so on crash days the USD sums are shifted (long "
            "liquidations fill above the close, so they are understated); USD of each liquidation at its own price "
            "comes from liquidations_summary (our own live-collected stream, same public venue feeds, so also a lower "
            "bound on Binance; its Binance rows written by the old parser, before the 2026-11-28 fix was deployed, are "
            "understated several times). Intervals are UTC-aligned daily or hourly. "
            "Coinalyze keeps hourly data only for a limited recent window (older ranges come back empty). "
            "Liquidation counts are exchange-reported and understate forced closes on venues that publish only the "
            "largest order per second. Do not read the totals as market-wide liquidations. "
            "Level breaks in the series (found post hoc for Binance; cause not proven for either): Binance '.A' steps "
            "up at ~2026-04-13 (cause not verified; measured on BTC and ETH only), so levels and sums across that date may not be comparable (a "
            "warning says when the window crosses it); Bybit '.6' days before 2025-03-07 are not comparable with "
            "later ones (level break ~2025-02-20) nor with each other across ~2024-10-31 (another step up; both "
            "outside this tool's 365-day reach, matter for stored history). "
            "When to pick it: history beyond the last 24 hours (up to 365 days daily, 30 days hourly); for the last "
            "minutes to 24 hours with each liquidation's own USD and Binance / Bybit / OKX use liquidations_summary."
        ),
    )
    async def liquidations_history(
        symbol: Symbol,
        interval: Interval = "daily",
        days: Days = 30,
        margin: Margin = "usdt",
        in_usd: Annotated[bool, Field(description="Convert quantities to USD (true) or return base-asset units (false).")] = True,
        exchanges: Exchanges = None,
    ) -> dict[str, Any]:
        b = Builder()
        w = _window(b, rt, symbol, margin, interval, days)
        if w is None:
            return b.build(None, ok=False)
        _, span_days, start, end = w
        pairs = _exchange_symbols(b, "liquidations", symbol, margin, exchanges)
        if pairs is None:
            return b.build(None, ok=False)
        api_iv = api_interval(interval)
        data = await _summed(
            b,
            "liquidations",
            "liquidation",
            pairs,
            lambda sym: rt.coinalyze.liquidation_history(sym, api_iv, start, end, convert_to_usd=in_usd),
            lambda rows: summarise(rows, interval),
            ("l", "s"),
        )
        if data is None:
            return b.build(None, ok=False)
        data.update({"interval": interval, "unit": "USD" if in_usd else symbol.upper(), "days": span_days})
        if data["totals"]["gaps"]:
            b.warn(f"{data['totals']['gaps']} gap(s) in the series (missing intervals); totals cover only returned rows.")
        if in_usd:
            b.warn(USD_NOTE + " Long liquidations of a crash day fill above its close, so their USD is understated.")
        step = binance_step_warning([e["exchange"] for e in data["exchanges"]], start, end)
        if step:
            b.warn(step)
        b.warn("Not a trading signal by itself: no backtest of liquidation spikes is attached to this tool.")
        return b.build(data)


# The former coinalyze_oi_history / coinalyze_funding_history / coinalyze_long_short_history tools (merged 2026-11-18
# into perps_oi_history / perps_funding_history / perps_long_short_ratio with source="coinalyze"); bodies unchanged,
# the caller passes its Builder so it can add its own warnings first.


async def oi_history(
    b: Builder, rt: Runtime, symbol: str, interval: str, days: int, margin: str, in_usd: bool, exchanges: Sequence[str] | None
) -> dict[str, Any]:
    """Coinalyze OI history (OHLC per interval), Binance by default or summed over the whitelisted exchanges."""
    w = _window(b, rt, symbol, margin, interval, days)
    if w is None:
        return b.build(None, ok=False)
    _, span_days, start, end = w
    pairs = _exchange_symbols(b, "open_interest", symbol, margin, exchanges)
    if pairs is None:
        return b.build(None, ok=False)
    api_iv = api_interval(interval)
    data = await _summed(
        b,
        "open_interest",
        "open-interest",
        pairs,
        lambda sym: rt.coinalyze.open_interest_history(sym, api_iv, start, end, convert_to_usd=in_usd),
        lambda rows: ohlc_series(rows, interval),
        ("o", "h", "l", "c"),
    )
    if data is None:
        return b.build(None, ok=False)
    data.update({"interval": interval, "unit": "USD" if in_usd else symbol.upper(), "days": span_days})
    _gap_warning(b, data["stats"]["gaps"])
    if margin == "usd" and not in_usd:
        b.warn("coin-margined OI without USD conversion: the native unit (coins or contracts) is not verified.")
    if in_usd:
        b.warn(USD_NOTE)
    b.warn("Timestamps are interval starts.")
    return b.build(data)


async def funding_history(b: Builder, rt: Runtime, symbol: str, interval: str, days: int, margin: str) -> dict[str, Any]:
    """Coinalyze funding-rate history (OHLC per interval) of the Binance perp, decimals per funding interval."""
    w = _window(b, rt, symbol, margin, interval, days)
    if w is None:
        return b.build(None, ok=False)
    sym, span_days, start, end = w
    rows = await b.guard("funding", "coinalyze", rt.coinalyze.funding_rate_history(sym, api_interval(interval), start, end))
    if rows is None:
        return b.build(None, ok=False)
    data = ohlc_series(rows, interval, scale=FUNDING_PCT_TO_DECIMAL, with_pct_change=False)
    if data is None:
        b.miss("funding", "coinalyze", "data_unavailable", f"no funding history for {sym} in the range")
        return b.build(None, ok=False)
    data.update({"symbol": sym, "interval": interval, "unit": "decimal per funding interval", "days": span_days})
    _gap_warning(b, data["stats"]["gaps"])
    b.warn(BINANCE_ONLY + " Rates are per funding interval, not annualised.")
    b.warn(
        "Use close (last settlement of the bar; for BTC and ETH daily closes matched every Binance and Bybit "
        "settlement day 2022-10-30..2026-11-26, 1489 days; other symbols not checked). open, high and "
        "low may carry the previous bar's last rate (BTC/ETH daily Binance bars: open on 6-7 % of days, high and low "
        "on 1-2 %, nearly all in 2026; when carried, high was above the day's largest settlement and low below its "
        "smallest), so high is the largest settlement only when no carried rate beats it. The mean of closes is not "
        "the average rate or the sum of payments: not a carry basis."
    )
    if interval == "hourly":
        b.warn(
            "Hourly bars repeat the last settled rate (checked 2026-12-04 for BTC and ETH, Binance 8 h funding, 30 days "
            "2026-11-04..2026-12-04, against Binance settlements): the bar starting at a settlement hour closed at the "
            "settled rate (90/90 per symbol), every other closed bar repeated the last settled rate with open = high = low = "
            "close (630/630 per symbol; none showed the next rate early), no hour was missing; the open of a settlement "
            "bar held the previous rate on about half of them. The same held on 2026-12-06 for 4 h and 1 h symbols "
            "(HYPE, STRK, BTW at 4 h; EVAA, MEME, BULLA, which switched from 4 h to 1 h; 1 h covers only the last "
            "1.6-3.6 days of the 30-day window 2026-11-06..2026-12-06; only 4 h -> 1 h switches were measured; "
            "interval read from the settlement stamps): every settlement bar closed at the "
            "settled rate (4 h: 1038/1038, 1 h: 171/171), every 4 h fill bar repeated it flat (3096/3096), no hour "
            "missing, no bar showed the next rate early. At 1 h every bar is a payment. So mean, stdev and z-score over "
            "hourly closes are time-weighted repeats of the settled rates (an 8 h rate counts 8 times, a 4 h rate 4, a "
            "1 h rate once), intervals and gaps count hours, not payments, and the series is not a carry basis. Rates "
            "stay per funding interval: when a symbol's interval changes inside the window (Binance switches 4 h <-> "
            "1 h), the closes mix rates per 4 h and per 1 h, so their mean, stdev and z-score are not comparable "
            "across the switch. Other symbols and other windows not checked."
        )
    return b.build(data)


async def long_short_history(b: Builder, rt: Runtime, symbol: str, interval: str, days: int, margin: str) -> dict[str, Any]:
    """Coinalyze long/short account-ratio history of the Binance perp, shares as fractions."""
    w = _window(b, rt, symbol, margin, interval, days)
    if w is None:
        return b.build(None, ok=False)
    sym, span_days, start, end = w
    rows = await b.guard("long_short_ratio", "coinalyze", rt.coinalyze.long_short_ratio_history(sym, api_interval(interval), start, end))
    if rows is None:
        return b.build(None, ok=False)
    data = long_short_series(rows, interval)
    if data is None:
        b.miss("long_short_ratio", "coinalyze", "data_unavailable", f"no long/short history for {sym} in the range")
        return b.build(None, ok=False)
    data.update({"symbol": sym, "interval": interval, "unit": "ratio; shares as fractions", "days": span_days})
    _gap_warning(b, data["stats"]["gaps"])
    b.warn(BINANCE_ONLY + " Accounts, not notional.")
    return b.build(data)
