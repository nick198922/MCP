"""Bybit public trade archive listing (providers/bybit_public.py).

Fixtures are GENUINE verbatim excerpts of the served pages (fetched 2026-12-22 through core.http.Http); edge cases the
real page does not show (a duplicate entry, a look-alike file name) are inline strings labelled synthetic.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers import bybit_public as bp
from tradedesk.providers.bybit_public import BybitPublic, parse_days, parse_dirs

FIX = Path(__file__).parent / "fixtures"
PAGE = (FIX / "bybit_public_trading_2026-12-22.html").read_text()
SRM_PAGE = (FIX / "bybit_public_trading_SRMUSDT_2026-12-22.html").read_text()

# Synthetic (not served by Bybit): a repeated folder, a look-alike file of another name, unsorted days.
SYNTHETIC = """<ul>
<li><a href="SRMUSDT/">SRMUSDT/</a></li>
<li><a href="SRMUSDT/">SRMUSDT/</a></li>
<li><a href="SRMUSDT2022-01-19.csv.gz">SRMUSDT2022-01-19.csv.gz</a></li>
<li><a href="SRMUSDT2021-10-11.csv.gz">SRMUSDT2021-10-11.csv.gz</a></li>
<li><a href="SRMUSDTX2022-01-01.csv.gz">SRMUSDTX2022-01-01.csv.gz</a></li>
</ul>"""


def test_real_page_header():
    assert "<title>Directory listing for /trading/</title>" in PAGE


def test_parse_dirs_real_page_keeps_undated_usdt_folders_incl_one_char():
    assert parse_dirs(PAGE) == [
        "0GUSDT",
        "10000000AIDOGEUSDT",
        "1000000BABYDOGEUSDT",
        "4STOCKUSDT",
        "4USDT",
        "A2ZUSDT",
        "AUSDT",
        "BTCUSDT",
        "FTTUSDT",
        "SRMUSDT",
        "SUPERUSDT",
        "SUSDT",
        "SUSHIUSDT",
        "ZROUSDT",
        "ZRXUSDT",
        "ZSUSDT",
    ]  # 1000BONKPERP/, BTCPERP/ and dated BTCUSDT-01AUG25/ folders are skipped


def test_parse_days_real_folder():
    assert parse_days(SRM_PAGE, "SRMUSDT") == [
        "2021-10-11",
        "2021-10-12",
        "2021-10-13",
        "2022-11-13",
        "2022-11-14",
        "2022-11-15",
        "2022-12-12",
    ]
    assert parse_days(SRM_PAGE, "FTTUSDT") == []


def test_parse_synthetic_duplicate_and_look_alike():
    assert parse_dirs(SYNTHETIC) == ["SRMUSDT"]
    # SRMUSDTX... is another name and must not leak into SRMUSDT's days; output is sorted
    assert parse_days(SYNTHETIC, "SRMUSDT") == ["2021-10-11", "2022-01-19"]


def test_one_char_symbol_days():
    page = '<li><a href="SUSDT2025-01-15.csv.gz">x</a></li><li><a href="SUSHIUSDT2020-09-01.csv.gz">x</a></li>'
    assert parse_days(page, "SUSDT") == ["2025-01-15"]  # synthetic: SUSHIUSDT files do not leak into SUSDT


async def test_provider_paths_and_evidence():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/trading/":
            return httpx.Response(200, text=PAGE)
        if req.url.path == "/trading/SRMUSDT/":
            return httpx.Response(200, text=SRM_PAGE)
        if req.url.path == "/trading/SUSDT/":
            return httpx.Response(200, text='<li><a href="SUSDT2025-01-15.csv.gz">SUSDT2025-01-15.csv.gz</a></li>')
        return httpx.Response(404, text="not found")

    p = BybitPublic(Http("bybit_public", bp.BASE_URL, transport=httpx.MockTransport(handler)))
    f = await p.trading_symbols()
    assert "SRMUSDT" in f.data and "SUSDT" in f.data and f.evidence.provider == "bybit_public"
    d = await p.trading_days("SRMUSDT")
    assert d.data[0] == "2021-10-11" and d.data[-1] == "2022-12-12"
    s = await p.trading_days("SUSDT")  # one-character base is a valid contract name
    assert s.data == ["2025-01-15"]
    assert seen == ["/trading/", "/trading/SRMUSDT/", "/trading/SUSDT/"]


async def test_provider_failure_and_bad_symbol():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    p = BybitPublic(Http("bybit_public", bp.BASE_URL, retries=0, transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderError) as e:
        await p.trading_days("NOPEUSDT")
    assert e.value.reason == "data_unavailable"
    for bad in ("../etc", "USDT", "BTCUSDT-26DEC25"):
        with pytest.raises(ProviderError) as e2:
            await p.trading_days(bad)
        assert e2.value.reason == "config"
