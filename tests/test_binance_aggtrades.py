"""providers/binance_aggtrades.py: Binance aggTrades windows from data.binance.vision (item 2 of
docs/ideas/IDEA-20261219-savage-system.md).

Fixtures: the first 400 CSV lines, byte for byte, of the real BTCUSDT day files for 2026-12-17, downloaded 2026-12-19
from this server through the project's Http and re-zipped (the originals: USD-M
https://data.binance.vision/data/futures/um/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-17.zip, 32.8 MB,
2 706 143 rows; spot .../data/spot/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-17.zip, 21.7 MB, 1 509 514 rows).
USD-M: header row, ms times, ``true``/``false``; spot: no header, microsecond times, ``True``/``False``, 8 columns.
"""

from __future__ import annotations

import asyncio
import fcntl
import importlib.util
import io
import os
import sys
import threading
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest

from tradedesk.config import Settings
from tradedesk.core.errors import ProviderError
from tradedesk.core.health import HealthRegistry
from tradedesk.core.http import Http
from tradedesk.providers import binance_aggtrades as agg
from tradedesk.providers.binance_aggtrades import BinanceAggTrades
from tradedesk.runtime import Runtime

FIX = Path(__file__).parent / "fixtures"
UM = FIX / "binance_vision_BTCUSDT-aggTrades-2026-12-17_um_head400_2026-12-19.zip"
SPOT = FIX / "binance_vision_BTCUSDT-aggTrades-2026-12-17_spot_head400_2026-12-19.zip"
DAY0 = 1_797_465_600_000  # 2026-12-17 00:00 UTC
UM_PATH = "/data/futures/um/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-17.zip"
SPOT_PATH = "/data/spot/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-17.zip"


def _zip(name: str, text: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, text)
    return buf.getvalue()


def _provider(handler, tmp_path: Path, retries: int = 2) -> BinanceAggTrades:
    http = Http("binance_aggtrades", agg.BASE_URL, retries=retries, backoff_base=0.0, transport=httpx.MockTransport(handler))
    return BinanceAggTrades(http, cache_dir=tmp_path / "cache")


def test_day_path_and_bad_arguments():
    assert agg.day_path("um", "BTCUSDT", "2026-12-17") == UM_PATH
    assert agg.day_path("spot", "BTCUSDT", "2026-12-17") == SPOT_PATH
    for args in (("cm", "BTCUSDT", "2026-12-17"), ("um", "../x", "2026-12-17"), ("um", "btcusdt", "2026-12-17"),
                 ("um", "BTCUSDT", "2026-02-30"), ("um", "BTCUSDT", "2026/12/17"), ("um", "BTCUSDT", None)):  # fmt: skip
        with pytest.raises(ProviderError) as e:
            agg.day_path(*args)
        assert e.value.reason == "config"


def test_default_cache_dir_outside_git(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADEDESK_AGENTS_CACHE_DIR", raising=False)
    assert agg.default_cache_dir() == Path.home() / ".cache" / "tradedesk-agents" / "aggtrades"
    monkeypatch.setenv("TRADEDESK_AGENTS_CACHE_DIR", str(tmp_path))
    assert agg.default_cache_dir() == tmp_path / "aggtrades"


def test_parse_real_um_sample():
    t = agg.parse_agg_trades(UM.read_bytes())
    assert len(t["ts_ms"]) == 399  # 400 lines minus the header
    assert t["ts_ms"].dtype == np.int64 and t["is_buyer_maker"].dtype == bool
    # first row: 3633148471,44020.3,0.004,8536272298,8536272298,1797465600003,true
    assert (int(t["ts_ms"][0]), t["price"][0], t["qty"][0], bool(t["is_buyer_maker"][0])) == (1_797_465_600_003, 44020.3, 0.004, True)
    assert int(t["ts_ms"][1]) == 1_797_465_600_104 and not t["is_buyer_maker"][1]
    assert int(t["ts_ms"][-1]) == 1_797_465_611_457 and (np.diff(t["ts_ms"]) >= 0).all()
    assert int(t["is_buyer_maker"].sum()) == 252 and t["qty"].sum() == pytest.approx(51.579)


def test_parse_real_spot_sample_microseconds():
    t = agg.parse_agg_trades(SPOT.read_bytes())
    assert len(t["ts_ms"]) == 400  # no header in spot files
    # first row: 4171068438,44038.32000000,0.00013000,7041966109,7041966109,1797465601040411,False,True
    assert (int(t["ts_ms"][0]), t["price"][0], t["qty"][0], bool(t["is_buyer_maker"][0])) == (1_797_465_601_040, 44038.32, 0.00013, False)
    assert int(t["ts_ms"][-1]) == 1_797_465_617_045 and int(t["is_buyer_maker"].sum()) == 162


def test_chunked_parse_equals_whole_and_window_filter():
    blob = UM.read_bytes()
    whole = agg.parse_agg_trades(blob)
    for size in (100, 997, 4096):  # chunk edges fall inside rows (the header is 89 bytes); rows are stitched back
        parts = agg.concat_trades(agg.iter_agg_chunks(blob, chunk_bytes=size))
        for c in agg.COLUMNS:
            assert np.array_equal(parts[c], whole[c])
    w = agg.parse_agg_trades(blob, DAY0 + 1000, DAY0 + 2000)
    m = (whole["ts_ms"] >= DAY0 + 1000) & (whole["ts_ms"] < DAY0 + 2000)
    assert len(w["ts_ms"]) == int(m.sum()) > 0 and np.array_equal(w["price"], whole["price"][m])
    assert len(agg.parse_agg_trades(blob, None, DAY0)["ts_ms"]) == 0


@pytest.mark.parametrize(
    "body",
    [
        b"<html>not a zip</html>",
        _zip("x.txt", b"1,2,3"),  # no csv inside
        _zip("a.csv", b"1,abc,0.1,1,1,1797465600003,true\n"),  # price not a number
        _zip("a.csv", b"1,100,0.1,1,1,1797465600003,maybe\n"),  # side not a boolean
        _zip("a.csv", b"1,100,0.1\n"),  # too few columns
        _zip("a.csv", b"1,nan,0.1,1,1,1797465600003,true\n"),  # NaN price would reach volume_profile's floor()
        _zip("a.csv", b"1,100,inf,1,1,1797465600003,true\n"),
        _zip("a.csv", b"1,100,-5,1,1,1797465600003,true\n"),  # negative quantity
        _zip("a.csv", b"1,0,0.1,1,1,1797465600003,true\n"),  # zero price
        _zip("a.csv", b"1,100,0.1,1,1,nan,true\n"),  # garbage times: int64 cast would give -2**63
        _zip("a.csv", b"1,100,0.1,1,1,1e30,true\n"),
        _zip("a.csv", b"1,100,0.1,1,1,-5,true\n"),
    ],
    ids=[f"broken-{i}" for i in range(12)],  # stable ids: zip bytes carry a timestamp, xdist needs identical ids
)
def test_parse_rejects_broken_files(body):
    with pytest.raises(ProviderError) as e:
        agg.parse_agg_trades(body)
    assert e.value.reason == "backend_error"


def test_parse_rejects_line_without_newline():
    with pytest.raises(ProviderError) as e:
        list(agg.iter_agg_chunks(_zip("a.csv", b"1" * 5000), chunk_bytes=1000))
    assert e.value.reason == "backend_error" and "longer" in e.value.detail


def test_blocks_for():
    assert agg.blocks_for(DAY0 + 1, DAY0 + 2) == [DAY0]
    assert agg.blocks_for(DAY0 + 3_600_000, DAY0 + 5 * 3_600_000) == [DAY0, DAY0 + agg.BLOCK_MS, DAY0 + 2 * agg.BLOCK_MS]
    assert agg.blocks_for(DAY0, DAY0 + agg.BLOCK_MS) == [DAY0]  # half-open
    assert agg.block_name("BTCUSDT", DAY0 + agg.BLOCK_MS) == "BTCUSDT-2026-12-17-02.npz"


async def test_windows_download_once_then_cache(tmp_path):
    blob = UM.read_bytes()
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=blob) if req.url.path == UM_PATH else httpx.Response(404, text="Not Found")

    p = _provider(handler, tmp_path)
    whole = agg.parse_agg_trades(blob)
    wins = [(DAY0 + 1000, DAY0 + 3000), (DAY0 + 5000, DAY0 + 2 * 3_600_000 + 60_000)]  # second one reaches block 02-04
    f = await p.windows("um", "BTCUSDT", wins)
    assert seen == [UM_PATH]  # one download for both windows of the day
    assert f.evidence.provider == "binance_aggtrades" and not f.evidence.cached
    assert f.evidence.args == {"market": "um", "symbol": "BTCUSDT", "windows": 2}
    for (a, z), w in zip(wins, f.data, strict=True):
        m = (whole["ts_ms"] >= a) & (whole["ts_ms"] < z)
        assert (w["start_ms"], w["end_ms"]) == (a, z) and len(w["ts_ms"]) == int(m.sum()) > 0
        assert np.array_equal(w["qty"], whole["qty"][m]) and np.array_equal(w["is_buyer_maker"], whole["is_buyer_maker"][m])
        assert (w["blocks_downloaded"], w["blocks_cached"]) == (2, 0)
    files = sorted(x.name for x in (tmp_path / "cache" / "v1" / "um" / "BTCUSDT").iterdir())
    assert files == ["BTCUSDT-2026-12-17-00.npz", "BTCUSDT-2026-12-17-02.npz"]  # only the touched blocks, no zip / .part
    # again: all from the cache, no request
    f2 = await p.window("um", "BTCUSDT", DAY0, DAY0 + 20_000)
    assert seen == [UM_PATH] and f2.evidence.cached
    assert len(f2.data["ts_ms"]) == 399 and (f2.data["blocks_downloaded"], f2.data["blocks_cached"]) == (0, 1)
    await p.aclose()


async def test_window_across_days_and_missing_day(tmp_path):
    blob = UM.read_bytes()
    seen: list[str] = []
    next_path = UM_PATH.replace("2026-12-17", "2026-12-18")

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=blob) if req.url.path == UM_PATH else httpx.Response(404, text="Not Found")

    p = _provider(handler, tmp_path)
    with pytest.raises(ProviderError) as e:  # 2026-12-17 23:00 .. 2026-12-18 01:00: the second day is not there
        await p.window("um", "BTCUSDT", DAY0 + 23 * 3_600_000, DAY0 + 25 * 3_600_000)
    assert e.value.reason == "data_unavailable"
    assert seen == [UM_PATH, next_path]
    # the first day's block was kept (empty: the sample has no trades at 22-24 h)
    t = agg._load_block(tmp_path / "cache" / "v1" / "um" / "BTCUSDT" / "BTCUSDT-2026-12-17-22.npz")
    assert t is not None and len(t["ts_ms"]) == 0
    await p.aclose()


async def test_skip_missing_keeps_the_rest_of_the_batch(tmp_path):
    blob = UM.read_bytes()
    seen: list[str] = []
    next_path = UM_PATH.replace("2026-12-17", "2026-12-18")

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=blob) if req.url.path == UM_PATH else httpx.Response(404, text="Not Found")

    p = _provider(handler, tmp_path)
    wins = [
        (DAY0, DAY0 + 20_000),  # 2026-12-17: in the archive
        (DAY0 + agg.DAY_MS, DAY0 + agg.DAY_MS + 60_000),  # 2026-12-18: not published
        (DAY0 + 23 * 3_600_000, DAY0 + 25 * 3_600_000),  # spans both days: dropped whole, never partial
    ]
    f = await p.windows("um", "BTCUSDT", wins, skip_missing=True)
    assert sorted(seen) == sorted([UM_PATH, next_path])
    ok, gone, spans = f.data
    assert ok["missing"] == [] and len(ok["ts_ms"]) == 399
    assert gone["missing"] == ["2026-12-18"] and spans["missing"] == ["2026-12-18"]
    for w in (gone, spans):
        assert all(len(w[c]) == 0 for c in agg.COLUMNS) and w["ts_ms"].dtype == np.int64
    assert ok["blocks_downloaded"] == 2  # 00-02 and 22-24 of 2026-12-17, both cached for later calls
    # the default stays strict: the same batch fails whole
    with pytest.raises(ProviderError) as e:
        await p.windows("um", "BTCUSDT", wins)
    assert e.value.reason == "data_unavailable"
    await p.aclose()


async def test_skip_missing_all_days_absent_is_not_cached(tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(404, text="Not Found")

    p = _provider(handler, tmp_path)
    wins = [(DAY0, DAY0 + 60_000), (DAY0 + agg.DAY_MS, DAY0 + agg.DAY_MS + 60_000)]
    f = await p.windows("um", "BTCUSDT", wins, skip_missing=True)
    assert sorted(seen) == sorted([UM_PATH, UM_PATH.replace("2026-12-17", "2026-12-18")])
    assert [w["missing"] for w in f.data] == [["2026-12-17"], ["2026-12-18"]]
    # requests were made and nothing came from the cache: the evidence must not claim a cache hit
    assert f.evidence.cached is False and f.evidence.args == {"market": "um", "symbol": "BTCUSDT", "windows": 2}
    assert (f.data[0]["blocks_downloaded"], f.data[0]["blocks_cached"]) == (0, 0)
    await p.aclose()


async def test_skip_missing_still_raises_other_failures(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    p = _provider(handler, tmp_path, retries=0)
    with pytest.raises(ProviderError) as e:
        await p.windows("um", "BTCUSDT", [(DAY0, DAY0 + 60_000)], skip_missing=True)
    assert e.value.reason == "backend_error"
    await p.aclose()


async def test_cancel_waits_for_the_day_parse_before_releasing_the_locks(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    real_split = agg._split_day

    def slow_split(blob, blocks):
        started.set()
        release.wait(10)
        return real_split(blob, blocks)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=UM.read_bytes())

    monkeypatch.setattr(agg, "_split_day", slow_split)
    p = _provider(handler, tmp_path)
    task = asyncio.create_task(p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000))
    try:
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        await asyncio.sleep(0.1)
        # the parse thread still runs: the call has not ended and both locks are still held
        assert not task.done() and p._lock.locked()
        fd = os.open(tmp_path / "cache" / ".lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not p._lock.locked() and not list((tmp_path / "cache").rglob("*.npz"))  # a cancelled parse is dropped
    fd = os.open(tmp_path / "cache" / ".lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released now
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    await p.aclose()


async def test_spot_window(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=SPOT.read_bytes()) if req.url.path == SPOT_PATH else httpx.Response(404)

    p = _provider(handler, tmp_path)
    f = await p.window("spot", "BTCUSDT", DAY0, DAY0 + 10_000)
    assert len(f.data["ts_ms"]) > 0 and f.data["ts_ms"].max() < DAY0 + 10_000 and f.data["ts_ms"].min() >= DAY0
    await p.aclose()


async def test_provider_failure_is_provider_error_and_caches_nothing(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    p = _provider(handler, tmp_path, retries=0)
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "backend_error"
    assert not list((tmp_path / "cache").rglob("*.npz"))
    await p.aclose()


async def test_bad_body_is_backend_error(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>rate limited</html>")

    p = _provider(handler, tmp_path)
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "backend_error"
    assert not list((tmp_path / "cache").rglob("*.npz"))
    await p.aclose()


async def test_bad_windows_never_reach_network(tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(404)

    p = _provider(handler, tmp_path)
    for market, symbol, wins in (
        ("cm", "BTCUSDT", [(DAY0, DAY0 + 1)]),
        ("um", "BTC/USDT", [(DAY0, DAY0 + 1)]),
        ("um", "BTCUSDT", []),
        ("um", "BTCUSDT", [(DAY0 + 1, DAY0)]),
        ("um", "BTCUSDT", [(0, 5)]),
        ("um", "BTCUSDT", [(DAY0, DAY0 + agg.MAX_WINDOW_MS + 1)]),  # longer than a day: not an archive sweep
        ("um", "BTCUSDT", [(DAY0,)]),
        ("um", "BTCUSDT", [("x", DAY0)]),
        # memory caps: 25 distinct blocks (tiny windows), and 3 overlapping one-day windows (72 h > 48 h, 12 blocks)
        ("um", "BTCUSDT", [(DAY0 + i * agg.BLOCK_MS, DAY0 + i * agg.BLOCK_MS + 1) for i in range(agg.MAX_BLOCKS_PER_CALL + 1)]),
        ("um", "BTCUSDT", [(DAY0, DAY0 + agg.DAY_MS)] * 3),
    ):
        with pytest.raises(ProviderError) as e:
            await p.windows(market, symbol, wins)
        assert e.value.reason == "config"
    assert "split into calls" in e.value.detail
    assert seen == [] and not (tmp_path / "cache").exists()
    await p.aclose()


async def test_memory_caps_are_inclusive(tmp_path, monkeypatch):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=UM.read_bytes())

    monkeypatch.setattr(agg, "MAX_BLOCKS_PER_CALL", 2)
    monkeypatch.setattr(agg, "MAX_SPAN_MS_PER_CALL", 3_600_000)
    p = _provider(handler, tmp_path)
    ok = [(DAY0, DAY0 + 1_800_000), (DAY0 + agg.BLOCK_MS, DAY0 + agg.BLOCK_MS + 1_800_000)]  # 2 blocks, 1 h in total
    f = await p.windows("um", "BTCUSDT", ok)
    assert len(f.data) == 2 and f.data[0]["blocks_downloaded"] == 2
    for wins in ([*ok, (DAY0 + 2 * agg.BLOCK_MS, DAY0 + 2 * agg.BLOCK_MS + 1)], [(DAY0, DAY0 + 3_600_001)]):
        with pytest.raises(ProviderError) as e:
            await p.windows("um", "BTCUSDT", wins)
        assert e.value.reason == "config" and "split into calls" in e.value.detail
    await p.aclose()


async def test_second_process_is_refused_while_one_downloads(tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    p = _provider(handler, tmp_path)
    (tmp_path / "cache").mkdir()
    fd = os.open(tmp_path / "cache" / ".lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another process holds the download lock (flock is per open file description)
    try:
        with pytest.raises(ProviderError) as e:
            await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
        assert e.value.reason == "rate_limited" and "one at a time" in e.value.detail
        assert seen == []
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)  # released: works
    assert len(f.data["ts_ms"]) == 399
    await p.aclose()


def _npz(**cols) -> bytes:
    buf = io.BytesIO()
    np.savez(buf, **cols)
    return buf.getvalue()


@pytest.mark.parametrize(
    "content",
    [
        b"",  # zero length: what a crash can leave without fsync; np.load raises EOFError
        b"not an npz",
        b"PK\x03\x04garbage",
        _npz(ts_ms=np.array([DAY0, DAY0 + 1]), price=np.array([1.0]), qty=np.array([1.0, 2.0]), is_buyer_maker=np.array([True, False])),
        _npz(ts_ms=np.array([DAY0]), price=np.array([1.0])),  # columns missing
        # right columns and lengths, wrong dtypes (a string ts_ms made slice_trades raise UFuncTypeError later)
        _npz(ts_ms=np.array([str(DAY0)]), price=np.array([1.0]), qty=np.array([1.0]), is_buyer_maker=np.array([True])),
        _npz(ts_ms=np.array([DAY0], dtype=np.float64), price=np.array([1.0]), qty=np.array([1.0]), is_buyer_maker=np.array([True])),
        _npz(ts_ms=np.array([DAY0]), price=np.array([1]), qty=np.array([1.0]), is_buyer_maker=np.array([True])),
        _npz(ts_ms=np.array([DAY0]), price=np.array([1.0]), qty=np.array([1.0]), is_buyer_maker=np.array([1.0])),
    ],
    ids=["empty", "not-npz", "pk-garbage", "unequal-columns", "missing-columns", "str-ts", "float-ts", "int-price", "float-side"],
)
async def test_broken_cache_file_is_fetched_again(tmp_path, content):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    p = _provider(handler, tmp_path)
    path = tmp_path / "cache" / "v1" / "um" / "BTCUSDT" / "BTCUSDT-2026-12-17-00.npz"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    assert agg._load_block(path) is None
    f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert seen == [UM_PATH] and len(f.data["ts_ms"]) == 399
    t = agg._load_block(path)
    assert t is not None and np.array_equal(t["ts_ms"], f.data["ts_ms"])
    f2 = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)  # repaired: served from the cache now
    assert seen == [UM_PATH] and len(f2.data["ts_ms"]) == 399
    assert sorted(x.name for x in path.parent.iterdir()) == [path.name]  # no temp file left
    await p.aclose()


def test_save_block_uses_unique_fsynced_temp_file(tmp_path, monkeypatch):
    synced: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(agg.os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    path = tmp_path / "x" / "B.npz"
    part = path.parent / "B.npz.part"  # the old fixed temp name: another writer's file must not be touched
    path.parent.mkdir()
    part.write_bytes(b"someone else's")
    t = agg.parse_agg_trades(UM.read_bytes())
    agg._save_block(path, t)
    assert len(synced) == 1 and part.read_bytes() == b"someone else's"
    assert np.array_equal(agg._load_block(path)["price"], t["price"])
    assert sorted(x.name for x in path.parent.iterdir()) == ["B.npz", "B.npz.part"]


@pytest.mark.parametrize("umask", [0o002, 0o022, 0o077])
def test_saved_block_has_the_mode_of_a_new_lock_file(tmp_path, umask):
    p = _provider(lambda req: httpx.Response(500), tmp_path)
    path = tmp_path / "x" / "B.npz"
    old = os.umask(umask)
    try:
        assert agg._umask() == umask  # read without changing it (worker threads save blocks)
        agg._save_block(path, agg.parse_agg_trades(UM.read_bytes()))
        fd = p._acquire_file_lock()
    finally:
        os.umask(old)
    try:
        lock_mode = (tmp_path / "cache" / ".lock").stat().st_mode & 0o777
        assert path.stat().st_mode & 0o777 == lock_mode == 0o664 & ~umask  # not the temp file's 600 (item 623)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_umask_falls_back_to_022_without_proc(monkeypatch):
    def no_proc(*a, **k):
        raise FileNotFoundError("/proc/self/status")

    monkeypatch.setattr(agg, "open", no_proc, raising=False)
    assert agg._umask() == 0o022


def test_umask_falls_back_to_022_without_umask_line(monkeypatch):
    # kernels before 4.7 have /proc/self/status but no "Umask:" line
    monkeypatch.setattr(agg, "open", lambda *a, **k: io.StringIO("Name:\tpython\nState:\tR (running)\n"), raising=False)
    assert agg._umask() == 0o022


def test_import_umask_and_save_block_never_call_os_umask(tmp_path, monkeypatch):
    # os.umask sets the mask process-wide even to read it: a file another thread creates meanwhile gets mode 666
    def no_umask(*a, **k):
        raise AssertionError("os.umask called")

    monkeypatch.setattr(os, "umask", no_umask)
    spec = importlib.util.spec_from_file_location("tradedesk.providers._binance_aggtrades_import_probe", agg.__file__)
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, fresh)
    spec.loader.exec_module(fresh)  # a fresh import of the module source, agg itself untouched
    for mod in (fresh, agg):
        assert mod._umask() & ~0o777 == 0
        path = tmp_path / mod.__name__ / "B.npz"
        mod._save_block(path, mod.parse_agg_trades(UM.read_bytes()))
        assert path.stat().st_mode & 0o777 == 0o664 & ~mod._umask()


def test_block_chmod_failure_is_config_error_and_leaves_no_temp_file(tmp_path, monkeypatch):
    def boom(fd: int, mode: int) -> None:
        raise PermissionError("chmod refused")

    monkeypatch.setattr(agg.os, "fchmod", boom)
    path = tmp_path / "x" / "B.npz"
    with pytest.raises(ProviderError) as e:
        agg._save_block(path, agg.parse_agg_trades(UM.read_bytes()))
    assert e.value.reason == "config" and e.value.detail == "cannot write B.npz: PermissionError"
    assert list(path.parent.iterdir()) == []  # no block, no .part


async def test_row_outside_the_files_day_is_backend_error(tmp_path):
    rows = b"1,100,0.1,1,1,1797465600003,true\n2,100,0.1,2,2,1797552000000,false\n"  # 2nd: 2026-12-18 00:00

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_zip("a.csv", rows))

    p = _provider(handler, tmp_path)
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "backend_error" and "2026-12-17" in e.value.detail
    assert not list((tmp_path / "cache").rglob("*.npz"))
    await p.aclose()


async def test_unwritable_cache_dir_is_config_error(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=UM.read_bytes())

    (tmp_path / "file").write_text("not a dir")
    http = Http("binance_aggtrades", agg.BASE_URL, retries=0, transport=httpx.MockTransport(handler))
    p = BinanceAggTrades(http, cache_dir=tmp_path / "file")
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "config" and "not a directory" in e.value.detail
    await p.aclose()


_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0  # root ignores file modes: the permission tests mean nothing


def _foreign_lock(cache: Path) -> None:
    """A cache ``.lock`` this process cannot open, like the one another user created with mode 600 (item 621)."""
    cache.mkdir(parents=True, exist_ok=True)
    (cache / ".lock").write_text("")
    (cache / ".lock").chmod(0)


@pytest.mark.skipif(_ROOT, reason="root opens any file")
async def test_foreign_lock_file_falls_back_to_a_per_user_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    _foreign_lock(tmp_path / "cache")
    p = _provider(handler, tmp_path)
    try:
        f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
        assert seen == [UM_PATH] and len(f.data["ts_ms"]) == 399 and f.data["blocks_downloaded"] == 1
        locks = list(agg.user_lock_dir().glob("*.lock"))
        assert len(locks) == 1  # the lock moved to this user's own directory, not into the foreign cache
        assert (tmp_path / "cache" / "v1" / "um" / "BTCUSDT" / "BTCUSDT-2026-12-17-00.npz").exists()
    finally:
        (tmp_path / "cache" / ".lock").chmod(0o600)
    await p.aclose()


@pytest.mark.skipif(_ROOT, reason="root opens any file")
async def test_per_user_lock_still_lets_one_process_download_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    _foreign_lock(tmp_path / "cache")
    p = _provider(handler, tmp_path)
    other = _provider(handler, tmp_path)  # a second process of the same user on the same cache: the same lock path
    fd = other._acquire_file_lock()
    try:
        assert len(list(agg.user_lock_dir().glob("*.lock"))) == 1
        with pytest.raises(ProviderError) as e:
            await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
        assert e.value.reason == "rate_limited" and "one at a time" in e.value.detail
        assert seen == []
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        (tmp_path / "cache" / ".lock").chmod(0o600)
    f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)  # released: works
    assert len(f.data["ts_ms"]) == 399
    await p.aclose()
    await other.aclose()


def test_new_lock_file_is_group_writable_and_world_readable(tmp_path):
    p = _provider(lambda req: httpx.Response(500), tmp_path)
    old = os.umask(0o002)  # the usual umask of a user with a private group; 022 would give 644, still readable
    try:
        fd = p._acquire_file_lock()
    finally:
        os.umask(old)
    try:
        assert (tmp_path / "cache" / ".lock").stat().st_mode & 0o777 == 0o664  # other users can open it (item 622)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.skipif(_ROOT, reason="root opens any file")
async def test_read_only_lock_file_is_shared_across_users_not_per_user(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / ".lock").write_text("")
    (cache / ".lock").chmod(0o444)  # another user's lock, readable by this one but not writable
    owner = os.open(cache / ".lock", os.O_RDONLY)
    fcntl.flock(owner, fcntl.LOCK_EX)  # that user's process is downloading
    p = _provider(handler, tmp_path)
    try:
        with pytest.raises(ProviderError) as e:  # the same lock, not a per-user one beside it
            await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
        assert e.value.reason == "rate_limited" and seen == []
        fcntl.flock(owner, fcntl.LOCK_UN)
        f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)  # released: this user downloads under that lock
        assert len(f.data["ts_ms"]) == 399 and seen == [UM_PATH]
        assert not agg.user_lock_dir().exists()
    finally:
        os.close(owner)
        (cache / ".lock").chmod(0o600)
    await p.aclose()


@pytest.mark.skipif(_ROOT, reason="root opens any file")
async def test_fallback_lock_without_home_is_config_error(tmp_path, monkeypatch):
    def no_home(cls):
        raise RuntimeError("Could not determine home directory.")  # Path.home() without HOME and a passwd entry

    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    _foreign_lock(tmp_path / "cache")
    p = _provider(handler, tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(no_home))
    try:
        with pytest.raises(ProviderError) as e:
            await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
        assert e.value.reason == "config" and "RuntimeError" in e.value.detail and seen == []
    finally:
        (tmp_path / "cache" / ".lock").chmod(0o600)
    await p.aclose()


async def test_fifo_lock_file_is_config_error_not_a_hang(tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    cache = tmp_path / "cache"
    cache.mkdir()
    fifo = cache / ".lock"
    os.mkfifo(fifo)
    fifo.chmod(0o444)  # anyone who writes the cache dir can put it there; O_RDWR is refused, O_RDONLY would block
    p = _provider(handler, tmp_path)
    # in a thread so that a blocking open fails the test after 5 s instead of hanging the run (a blocked open in the
    # event loop itself could not be cancelled)
    try:
        with pytest.raises(ProviderError) as e:
            await asyncio.wait_for(asyncio.to_thread(p._acquire_file_lock), 5)
    except TimeoutError:
        fifo.chmod(0o644)
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))  # a writer appears: the blocked open returns
        pytest.fail("opening a FIFO .lock blocked")
    assert e.value.reason == "config" and "not a regular file" in e.value.detail
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "config" and seen == []
    await p.aclose()


async def test_symlink_lock_file_is_config_error_and_its_target_is_not_created(tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    cache = tmp_path / "cache"
    cache.mkdir()
    victim = tmp_path / "victim"
    (cache / ".lock").symlink_to(victim)  # a co-writer of the cache points the lock at another user's file
    p = _provider(handler, tmp_path)
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "config" and seen == []
    assert not victim.exists() and not victim.is_symlink()  # never created (it would be 664 and this user's)
    await p.aclose()


async def test_blocks_are_saved_compressed_and_old_uncompressed_blocks_still_read(tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    p = _provider(handler, tmp_path)
    f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    block = tmp_path / "cache" / "v1" / "um" / "BTCUSDT" / "BTCUSDT-2026-12-17-00.npz"
    with zipfile.ZipFile(block) as zf:
        assert {i.compress_type for i in zf.infolist()} == {zipfile.ZIP_DEFLATED}
    cols = {c: f.data[c] for c in agg.COLUMNS}
    assert block.stat().st_size < len(_npz(**cols))
    # a block written by the previous code (np.savez, stored) under the same CACHE_VERSION: read, not fetched again
    old = block.with_name("BTCUSDT-2026-12-17-02.npz")
    part = {**cols, "ts_ms": cols["ts_ms"] + agg.BLOCK_MS}  # the same rows moved into block 02-04
    old.write_bytes(_npz(**part))
    with zipfile.ZipFile(old) as zf:
        assert {i.compress_type for i in zf.infolist()} == {zipfile.ZIP_STORED}
    f2 = await p.window("um", "BTCUSDT", DAY0 + agg.BLOCK_MS, DAY0 + agg.BLOCK_MS + 60_000)
    assert seen == [UM_PATH] and f2.data["blocks_cached"] == 1
    assert np.array_equal(f2.data["price"], f.data["price"]) and np.array_equal(f2.data["ts_ms"], part["ts_ms"])
    await p.aclose()


@pytest.mark.skipif(_ROOT, reason="root writes anywhere")
async def test_read_only_foreign_cache_serves_cached_blocks_and_names_the_problem(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    p = _provider(handler, tmp_path)
    await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)  # block 00-02 is in the cache now
    assert seen == [UM_PATH]
    cache = tmp_path / "cache"
    _foreign_lock(cache)
    dirs = [cache, *(d for d in cache.rglob("*") if d.is_dir())]
    for d in dirs:
        d.chmod(0o555)  # readable, not writable: a cache another user made
    try:
        f = await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)  # cached: read without any lock
        assert len(f.data["ts_ms"]) == 399 and f.data["blocks_cached"] == 1 and seen == [UM_PATH]
        with pytest.raises(ProviderError) as e:  # a block not in the cache: cannot be saved, said before any request
            await p.window("um", "BTCUSDT", DAY0 + agg.BLOCK_MS, DAY0 + agg.BLOCK_MS + 60_000)
        assert e.value.reason == "config" and "not writable" in e.value.detail
        assert "TRADEDESK_AGENTS_CACHE_DIR" in e.value.detail and seen == [UM_PATH]
    finally:
        for d in dirs:
            d.chmod(0o755)
        (cache / ".lock").chmod(0o600)
    await p.aclose()


async def test_missing_day_is_not_a_health_failure(tmp_path):
    health = HealthRegistry()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    http = Http("binance_aggtrades", agg.BASE_URL, retries=2, health=health, transport=httpx.MockTransport(handler))
    p = BinanceAggTrades(http, cache_dir=tmp_path / "cache")
    with pytest.raises(ProviderError) as e:
        await p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000)
    assert e.value.reason == "data_unavailable"
    h = health.snapshot()["providers"]["binance_aggtrades"]
    assert (h["calls"], h["failures"], h["consecutive_failures"]) == (1, 0, 0)  # answered once, not retried
    await p.aclose()


async def test_concurrent_calls_download_a_shared_day_once(tmp_path):
    seen: list[str] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        await asyncio.sleep(0.05)  # the second call reaches the locks while the first downloads
        return httpx.Response(200, content=UM.read_bytes())

    p = _provider(handler, tmp_path)
    f1, f2 = await asyncio.gather(p.window("um", "BTCUSDT", DAY0, DAY0 + 60_000), p.window("um", "BTCUSDT", DAY0, DAY0 + 30_000))
    assert seen == [UM_PATH]
    assert (f1.data["blocks_downloaded"], f1.data["blocks_cached"]) == (1, 0)
    assert (f2.data["blocks_downloaded"], f2.data["blocks_cached"]) == (0, 1) and f2.evidence.cached
    assert np.array_equal(f2.data["ts_ms"], f1.data["ts_ms"][f1.data["ts_ms"] < DAY0 + 30_000])
    await p.aclose()


async def test_runtime_wiring_lazy_and_survives_aclose(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADEDESK_AGENTS_CACHE_DIR", str(tmp_path))
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.path)
        return httpx.Response(200, content=UM.read_bytes())

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"binance_aggtrades": httpx.MockTransport(handler)})
    rt.now = lambda: datetime(2026, 12, 19, 12, tzinfo=UTC)  # the provider reads no clock; pinned all the same
    assert rt._binance_aggtrades is None  # lazy: not built until a script asks
    p = rt.binance_aggtrades
    assert p is rt.binance_aggtrades and p.http._limiter.rate <= 1.0 and p.cache_dir == tmp_path / "aggtrades"
    for i in range(2):  # a second session after aclose() works again (a new block each time: no cache hit)
        f = await p.window("um", "BTCUSDT", DAY0 + i * agg.BLOCK_MS, DAY0 + i * agg.BLOCK_MS + 60_000)
        assert f.data["start_ms"] == DAY0 + i * agg.BLOCK_MS
        await rt.aclose()
    assert hits == [UM_PATH, UM_PATH]
