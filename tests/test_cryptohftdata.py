"""providers/cryptohftdata.py: CryptoHFTData hourly order-book files (item 1 of docs/ideas/IDEA-20261208-spot-book-history.md).

Fixture: 2567 rows cut from
https://api.cryptohftdata.com/download?file=binance_spot/2026-12-07/14/BTCUSDT_orderbook.parquet, downloaded 2026-12-08 from
the server (13.6 MB, plain Parquet, 3 050 073 rows): the 105 snapshot levels within +-0.02 % of its mid (46 619.145)
and the first 40 update events whole (2462 rows, update ids 104802104356..), original schema, rewritten with pyarrow.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow as pa  # dev extra: a missing pyarrow fails these tests instead of skipping them (CI runs them)
import pyarrow.parquet as pq
import pytest
import zstandard

from tradedesk.config import Settings
from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers import cryptohftdata as chd
from tradedesk.providers.cryptohftdata import CryptoHFTData
from tradedesk.runtime import Runtime

FIXTURE = Path(__file__).parent / "fixtures" / "cryptohftdata_binance_spot_BTCUSDT_2026-12-07T14_head40_2026-12-08.parquet"
FILE = "binance_spot/2026-12-07/14/BTCUSDT_orderbook.parquet"


def _provider(handler, retries: int = 2) -> CryptoHFTData:
    return CryptoHFTData(Http("cryptohftdata", chd.BASE_URL, retries=retries, backoff_base=0.0, transport=httpx.MockTransport(handler)))


def test_blob_kind_by_magic():
    assert chd.blob_kind(bytes.fromhex("28b52ffd") + b"rest") == "zstd"
    assert chd.blob_kind(b"PAR1....") == "parquet"
    assert chd.blob_kind(b"<html>") is None
    assert chd.blob_kind(b"") is None


def test_unwrap_plain_and_zstd():
    blob = FIXTURE.read_bytes()
    assert chd.unwrap(blob) == (blob, "parquet")
    wrapped = zstandard.ZstdCompressor().compress(blob)
    assert wrapped[:4] == chd.ZSTD_MAGIC
    assert chd.unwrap(wrapped) == (blob, "zstd")
    # a streamed frame carries no content size (as the service's files): still read whole
    streamed = zstandard.ZstdCompressor(write_content_size=False).compress(blob)
    assert chd.unwrap(streamed) == (blob, "zstd")


@pytest.mark.parametrize(
    "body",
    [
        b"",  # an empty 200 (what an unfollowed redirect gave)
        b'{"error": "not found"}',
        b"PAR1 truncated",  # no footer magic
        bytes.fromhex("28b52ffd") + b"garbage",  # not a zstd frame
    ],
)
def test_unwrap_rejects_non_parquet(body):
    with pytest.raises(ProviderError) as e:
        chd.unwrap(body)
    assert e.value.reason == "backend_error"


def test_unwrap_zstd_of_non_parquet_and_bomb():
    with pytest.raises(ProviderError) as e:
        chd.unwrap(zstandard.ZstdCompressor().compress(b"hello world, not parquet"))
    assert e.value.reason == "backend_error"
    bomb = zstandard.ZstdCompressor().compress(b"PAR1" + bytes(5_000_000) + b"PAR1")
    with pytest.raises(ProviderError) as e:
        chd.unwrap(bomb, limit=1_000_000)
    assert e.value.reason == "backend_error" and "past" in e.value.detail


async def test_provider_downloads_plain_and_zstd(tmp_path):
    blob = FIXTURE.read_bytes()
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        f = req.url.params.get("file", "")
        seen.append(f)
        if req.url.path == "/download" and f == FILE:
            return httpx.Response(200, content=blob)
        if req.url.path == "/download" and f == "binance_spot/2025-07-01/03/ETHUSDT_orderbook.parquet":
            return httpx.Response(200, content=zstandard.ZstdCompressor().compress(blob))
        return httpx.Response(404, text="Not Found")

    p = _provider(handler)
    dest = tmp_path / "a" / "BTC.parquet"
    f = await p.orderbook_hour("binance_spot", "BTCUSDT", "2026-12-07", 14, dest)
    assert f.evidence.provider == "cryptohftdata"
    assert f.evidence.args == {"exchange": "binance_spot", "symbol": "BTCUSDT", "day": "2026-12-07", "hour": 14}
    assert f.data["kind"] == "parquet" and f.data["bytes"] == len(blob) and f.data["path"] == str(dest)
    assert dest.read_bytes() == blob
    dest2 = tmp_path / "ETH.parquet"
    f = await p.orderbook_hour("binance_spot", "ETHUSDT", "2025-07-01", 3, dest2)
    assert f.data["kind"] == "zstd" and f.data["downloaded_bytes"] < f.data["bytes"] == len(blob)
    assert dest2.read_bytes() == blob  # stored as plain Parquet
    with pytest.raises(ProviderError) as e:
        await p.orderbook_hour("binance_spot", "BTCUSDT", "2025-01-01", 0, tmp_path / "missing.parquet")
    assert e.value.reason == "data_unavailable"
    assert not (tmp_path / "missing.parquet").exists()
    n = len(seen)
    for args in (
        ("binance_futures", "BTCUSDT", "2026-12-07", 14),
        ("binance_spot", "../x", "2026-12-07", 14),
        ("binance_spot", "BTCUSDT\n", "2026-12-07", 14),
        ("binance_spot", "BTCUSDT", "2026-02-30", 14),
        ("binance_spot", "BTCUSDT", "2026/12/07", 14),
        ("binance_spot", "BTCUSDT", "2026-12-07", 24),
        ("binance_spot", "BTCUSDT", "2026-12-07", "14"),
        ("binance_spot", "BTCUSDT", "2026-12-07", True),
    ):
        with pytest.raises(ProviderError) as e:
            await p.orderbook_hour(*args, tmp_path / "x.parquet")
        assert e.value.reason == "config"
    assert len(seen) == n  # bad arguments never reach the network
    await p.aclose()


async def test_provider_bad_body_leaves_no_file(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>rate limited</html>")

    p = _provider(handler)
    dest = tmp_path / "x.parquet"
    with pytest.raises(ProviderError) as e:
        await p.orderbook_hour("binance_spot", "BTCUSDT", "2026-12-07", 14, dest)
    assert e.value.reason == "backend_error"
    assert list(tmp_path.iterdir()) == []
    await p.aclose()


async def test_provider_failure_is_provider_error(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    p = _provider(handler, retries=0)
    with pytest.raises(ProviderError) as e:
        await p.orderbook_hour("binance_spot", "BTCUSDT", "2026-12-07", 14, tmp_path / "x.parquet")
    assert e.value.reason == "backend_error"
    await p.aclose()


async def test_runtime_wiring_follows_redirect_and_survives_aclose(tmp_path):
    # /download answers with a redirect to the file's storage (live 2026-12-08: without following it the body was empty)
    blob = FIXTURE.read_bytes()
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.host + req.url.path)
        if req.url.path == "/download":
            return httpx.Response(302, headers={"location": "https://storage.example/obj/BTCUSDT_orderbook.parquet"})
        return httpx.Response(200, content=blob)

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
    rt.now = lambda: datetime(2026, 12, 8, 12, tzinfo=UTC)  # the provider reads no clock; pinned all the same
    assert rt._cryptohftdata is None  # lazy: not built until a script asks
    p = rt.cryptohftdata
    assert p is rt.cryptohftdata and p.http._limiter.rate <= 1.0
    for i in range(2):  # a second session after aclose() works again
        f = await p.orderbook_hour("binance_spot", "BTCUSDT", "2026-12-07", 14, tmp_path / f"{i}.parquet")
        assert f.data["kind"] == "parquet" and (tmp_path / f"{i}.parquet").read_bytes() == blob
        await rt.aclose()
    assert hits == ["api.cryptohftdata.com/download", "storage.example/obj/BTCUSDT_orderbook.parquet"] * 2


def test_iter_orderbook_rows_reads_fixture(tmp_path):
    rows = list(chd.iter_orderbook_rows(FIXTURE, batch_rows=1000))
    assert len(rows) == 2567
    ts, kind, first, final, last, side, price, qty = rows[0]
    assert (kind, first, final, last, side) == ("snapshot", None, 104802104355, 104802104355, "bid")
    assert ts == 1_796_652_000_000_000_000  # 2026-12-07 14:00 UTC, ns
    assert isinstance(price, float) and isinstance(qty, float)
    upd = [r for r in rows if r[1] == "update"]
    assert upd[0][2] == 104802104356 and len({r[3] for r in upd}) == 40
    bad = tmp_path / "bad.parquet"
    bad.write_bytes(b"PAR1 not really PAR1")
    with pytest.raises(ProviderError) as e:
        list(chd.iter_orderbook_rows(bad))
    assert e.value.reason == "backend_error"


def test_iter_orderbook_rows_missing_column(tmp_path):
    path = tmp_path / "few.parquet"
    pq.write_table(pa.table({"received_time": [1], "price": ["1.0"]}), path)
    with pytest.raises(ProviderError) as e:
        list(chd.iter_orderbook_rows(path))
    assert e.value.reason == "backend_error" and "without columns" in e.value.detail
