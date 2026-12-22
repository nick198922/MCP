"""Bybit public trade archive listing (`public.bybit.com/trading/`), no key.

The directory ``/trading/`` (a plain "Directory listing for /trading/" page) lists one folder per USDT linear contract
that ever traded on Bybit, delisted ones included (measured 22.12.2026 from this server: 1 181 undated ``*USDT``
folders, one-character bases such as ``4USDT``, ``AUSDT``, ``SUSDT`` among them; ``FTTUSDT`` and ``SRMUSDT`` end on
2022-12-12, ``BTCUSDT`` starts on 2020-03-25). The page also has ``*PERP`` (USDC) folders and dated futures folders
(``BTCUSDT-26DEC25/``); both are skipped. Each folder lists one ``<SYMBOL><YYYY-MM-DD>.csv.gz`` file per UTC day with
trades, so the first file is the first trading day in the archive. Used by research scripts to list Bybit USDT
contracts without the survivorship of the v5 ``instruments-info`` endpoint (live contracts only); daily candles of a
delisted contract still come from v5 ``/market/kline`` through ``Exchanges.public_get``. Not used by MCP tools.

Caveats for a research universe: the folder list is raw tickers. Stock and FX tokens (``AALUSDT``, ``4STOCKUSDT``,
``EURUSDUSDT``) and assets that Binance lists under another ticker (``PUMPFUN``/``PUMP``) are in it; filtering and
cross-venue matching are the caller's job. A few folders (``ANTOLDUSDT``, ``DATAOLD01USDT``) have no day files.

All I/O goes through ``core.http.Http``; the HTML listing is untrusted text, so only names that match a strict
pattern are returned.
"""

from __future__ import annotations

import re

from ..core.envelope import Fetched
from ..core.errors import ProviderError
from ..core.http import Http

BASE_URL = "https://public.bybit.com"
# No published limit (static listing behind a CDN); one request per symbol folder, so a gentle bucket.
RATE_PER_SECOND = 4.0
BURST = 4
TIMEOUT_S = 60.0
_NAME = "bybit_public"
# Base of 1..30 characters: one-character bases (4USDT, AUSDT, SUSDT) are real contracts.
_DIR = re.compile(r'href="([A-Z0-9]{1,30}USDT)/"')
_SYMBOL = re.compile(r"[A-Z0-9]{1,30}USDT")


def parse_dirs(html: str) -> list[str]:
    """Sorted unique ``*USDT`` folder names in a ``/trading/`` listing page."""
    return sorted(set(_DIR.findall(html)))


def parse_days(html: str, symbol: str) -> list[str]:
    """Sorted unique ``YYYY-MM-DD`` days of ``<symbol><day>.csv.gz`` files in a symbol folder page."""
    pat = re.compile(r'href="' + re.escape(symbol) + r'([0-9]{4}-[0-9]{2}-[0-9]{2})\.csv\.gz"')
    return sorted(set(pat.findall(html)))


class BybitPublic:
    def __init__(self, http: Http) -> None:
        self.http = http

    async def aclose(self) -> None:
        await self.http.aclose()

    async def trading_symbols(self) -> Fetched:
        """Every USDT linear contract folder in the trade archive (live and delisted)."""
        f = await self.http.get_bytes("/trading/", tool="bybit_public.trading_symbols")
        return Fetched(parse_dirs(_text(f.data)), f.evidence)

    async def trading_days(self, symbol: str) -> Fetched:
        """UTC days with a trade file for ``symbol`` (sorted); the first one is the first trading day in the archive."""
        if not _SYMBOL.fullmatch(symbol):
            raise ProviderError(_NAME, "config", f"not a USDT contract name: {symbol!r}")
        f = await self.http.get_bytes(f"/trading/{symbol}/", tool="bybit_public.trading_days")
        return Fetched(parse_days(_text(f.data), symbol), f.evidence)


def _text(data: object) -> str:
    if isinstance(data, bytes | bytearray):
        return bytes(data).decode("utf-8", "replace")
    raise ProviderError(_NAME, "backend_error", f"expected bytes, got {type(data).__name__}")
