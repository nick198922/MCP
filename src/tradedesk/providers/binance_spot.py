"""Binance spot public market data (no key): klines with the taker-buy split; the depth snapshot that seeds the spot
book of the book-walls collector (``depth``); market-wide margin borrow / repay flows of the last 24 h from the website
(``margin_borrow_repay``, another host: ``WEB_URL``).

ccxt's unified OHLCV drops the taker-buy columns that spot CVD needs, so `/api/v3/klines` is read directly through
our own `Http` (retries, rate limit, cache, health, `Evidence`). Rows are Binance's as-is:
``[open_ms, open, high, low, close, base_volume, close_ms, quote_volume, trades, taker_buy_base, taker_buy_quote,
ignore]`` with numbers as strings. One request returns at most 1000 klines; `klines_range` walks longer windows.
`walk_klines` is shared with the USD-M klines of `providers.binance_futures` (same row shape, 1500 per request).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ..core.envelope import Evidence, Fetched
from ..core.errors import ProviderError
from ..core.http import Http

BASE_URL = "https://api.binance.com"
WEB_URL = "https://www.binance.com"
MARGIN_PATH = "/bapi/margin/v1/public/margin/statistics/24h-borrow-and-repay"
MARGIN_FIELDS = ("asset", "totalBorrow", "totalRepay", "totalBorrowInUsdt", "totalRepayInUsdt")
MIN_CALC_MS, MAX_CALC_MS = 1_577_836_800_000, 4_102_444_800_000  # 2020-01-01 .. 2100-01-01: unix ms, not seconds or garbage
KLINES_PAGE = 1000
INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


def check_interval(provider: str, interval: str) -> int:
    if interval not in INTERVAL_MS:
        raise ProviderError(provider, "data_unavailable", f"interval must be one of {tuple(INTERVAL_MS)}, got {interval!r}")
    return INTERVAL_MS[interval]


async def walk_klines(
    provider: str,
    tool: str,
    page_fn: Callable[[int, int, int], Awaitable[Fetched]],
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    page: int,
    max_pages: int,
) -> Fetched:
    """Klines with open time in [start_ms, end_ms), oldest first, walked forward page by page.

    ``page_fn(start, end_inclusive, limit)`` fetches one page. A short page or an empty one ends the walk. Returns
    ``{"rows": [...], "complete": bool}``; ``complete`` is False when ``max_pages`` was hit before ``end_ms`` or a later
    page failed (rows fetched so far are kept). A failure on the first page raises.
    """
    step = INTERVAL_MS[interval]
    rows: dict[int, list[Any]] = {}
    since, pages, latency, cached, complete = start_ms, 0, 0, True, True
    while since < end_ms:
        if pages >= max_pages:
            complete = False
            break
        try:
            f = await page_fn(since, end_ms - 1, page)
        except ProviderError:
            if pages == 0:
                raise
            complete = False
            break
        pages += 1
        latency += f.evidence.latency_ms or 0
        cached = cached and f.evidence.cached
        batch = []
        for x in f.data:
            try:
                t = int(x[0])
            except (KeyError, TypeError, ValueError, IndexError, OverflowError):
                continue
            if start_ms <= t < end_ms:
                batch.append((t, x))
        for t, x in batch:
            rows[t] = x
        if not batch or len(f.data) < page:
            break
        nxt = max(t for t, _ in batch) + step
        if nxt <= since:
            break
        since = nxt
    ev = Evidence(
        provider=provider,
        tool=tool,
        args={"symbol": symbol, "interval": interval, "start_ms": start_ms, "end_ms": end_ms, "pages": pages},
        latency_ms=latency,
        cached=cached and pages > 0,
    )
    return Fetched({"rows": [rows[k] for k in sorted(rows)], "complete": complete}, ev)


def margin_body_problem(body: Any) -> tuple[str, str] | None:
    """Why the margin statistics answer is not usable (an HTTP 200 body), or None. The endpoint is undocumented, so a code
    other than "000000", an absent field (top level or in any coin row) or another shape is a failure of the provider,
    never a guess. Field values are checked by `analytics.margin_borrow.parse_snapshot`, row by row."""
    if not isinstance(body, dict):
        return "backend_error", f"unexpected margin statistics shape: {type(body).__name__}"
    if body.get("code") != "000000":
        return "backend_error", f"margin statistics code {str(body.get('code'))[:20]}: {str(body.get('message'))[:120]}"
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("coins"), list):
        return "backend_error", "unexpected margin statistics shape: no data.coins list"
    calc = data.get("calculationTime")
    if not isinstance(calc, int) or isinstance(calc, bool) or not MIN_CALC_MS <= calc <= MAX_CALC_MS:
        return "backend_error", "unexpected margin statistics shape: calculationTime is not unix ms"
    for row in data["coins"]:
        absent = [k for k in MARGIN_FIELDS if k not in row] if isinstance(row, dict) else list(MARGIN_FIELDS)
        if absent:
            return "backend_error", f"unexpected margin statistics shape: a coin row without {', '.join(absent)}"
    return None


class BinanceSpot:
    name = "binance_spot"

    def __init__(self, http: Http, web: Http | None = None) -> None:
        self.http = http
        self.web = web  # www.binance.com host

    async def aclose(self) -> None:
        await self.http.aclose()
        if self.web is not None:
            await self.web.aclose()

    async def margin_borrow_repay(self) -> Fetched:
        """Margin borrowing and repayment of the trailing 24 h per asset, all Binance margin users: ``{"calculationTime":
        unix ms, "coins": [{"asset", "totalBorrow", "totalRepay" (coins), "totalBorrowInUsdt", "totalRepayInUsdt"}]}``.
        Gross flows, not outstanding loans. The website's own endpoint, not part of the documented API: no key, ~70 KB,
        ~510 assets, recomputed every 5 min, 2-5 min behind the clock (checked live 2026-12-07); it has no history."""
        if self.web is None:
            raise ProviderError(self.name, "config", "www.binance.com client not configured")
        f = await self.web.get_json(MARGIN_PATH, ttl=60, tool="margin/24h-borrow-and-repay", args={}, check=margin_body_problem)
        return Fetched(f.data["data"], f.evidence)

    async def klines(self, symbol: str, interval: str, start_ms: int, end_ms: int, limit: int = KLINES_PAGE) -> Fetched:
        """One page of `/api/v3/klines` with open time in [start_ms, end_ms] (both inclusive), at most 1000 rows."""
        check_interval(self.name, interval)
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": int(start_ms),
            "endTime": int(end_ms),
            "limit": min(int(limit), KLINES_PAGE),
        }
        f = await self.http.get_json("/api/v3/klines", params=params, ttl=300, tool="api/v3/klines", args=params)
        if not isinstance(f.data, list):
            raise ProviderError(self.name, "backend_error", "unexpected response shape at /api/v3/klines")
        return f

    async def depth(self, symbol: str, limit: int = 1000) -> Fetched:
        """Order-book snapshot ``{"lastUpdateId", "bids": [[price, qty], ...], "asks": [...]}`` (strings), the nearest
        ``limit`` levels per side (weight 50 at 1000, of 6000 a minute per IP; checked live 2026-11-18). Not cached: it
        seeds a local book from the diff stream (collector/book_walls.py), which must start from the latest state."""
        params = {"symbol": symbol, "limit": int(limit)}
        f = await self.http.get_json("/api/v3/depth", params=params, ttl=0, tool="api/v3/depth", args=params)
        d = f.data
        if not isinstance(d, dict) or not isinstance(d.get("bids"), list) or not isinstance(d.get("asks"), list) or "lastUpdateId" not in d:
            raise ProviderError(self.name, "backend_error", "unexpected response shape at /api/v3/depth")
        return f

    async def klines_range(self, symbol: str, interval: str, start_ms: int, end_ms: int, *, max_pages: int = 6) -> Fetched:
        """Spot klines with open time in [start_ms, end_ms): ``{"rows": [...], "complete": bool}`` (see `walk_klines`)."""
        check_interval(self.name, interval)
        return await walk_klines(
            self.name,
            "api/v3/klines",
            lambda s, e, n: self.klines(symbol, interval, s, e, n),
            symbol,
            interval,
            start_ms,
            end_ms,
            KLINES_PAGE,
            max_pages,
        )
