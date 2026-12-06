"""providers/bybit_history.py: Bybit public order book files (item 3 of docs/ideas/IDEA-20261206-orderbook-research.md).

Fixture: the first 120 lines (byte-exact) of
https://quote-saver.bycsi.com/orderbook/linear/BTCUSDT/2026-12-01_BTCUSDT_ob200.data.zip, downloaded 2026-12-06 from the
server: one 200-level snapshot at 00:00:00.894 UTC and 119 deltas up to 00:00:12.695, update ids 10100144..10100263.
"""

from __future__ import annotations

import io
import json
import zipfile
from decimal import Decimal
from pathlib import Path

import httpx
import numpy as np
import pytest

from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers import bybit_history as bh
from tradedesk.providers.bybit_history import BybitHistory

FIXTURE = Path(__file__).parent / "fixtures" / "bybit_history_BTCUSDT_ob200_2026-12-01_head120_2026-12-06.zip"
DAY = "2026-12-01"
START = 1_796_083_200_000  # 2026-12-01 00:00 UTC


def _zip(lines: list[dict], name: str = "2026-12-01_BTCUSDT_ob200.data") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, "".join(json.dumps(x) + "\n" for x in lines))
    return buf.getvalue()


def _zip_raw(text: str, name: str = "2026-12-01_BTCUSDT_ob200.data") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, text)
    return buf.getvalue()


def _msg(kind: str, ts: int, u: int, b: list, a: list) -> dict:
    return {"topic": "orderbook.200.BTCUSDT", "type": kind, "ts": ts, "data": {"s": "BTCUSDT", "b": b, "a": a, "u": u}}


def _naive_top(lines: list[dict], until: int, n: int) -> tuple[list, list]:
    """Independent replay with exact decimals: top n bids / asks after every message with ts <= until."""
    bids: dict[Decimal, Decimal] = {}
    asks: dict[Decimal, Decimal] = {}
    for m in lines:
        if m["ts"] > until:
            break
        if m["type"] == "snapshot":
            bids, asks = {}, {}
        for side, key in ((bids, "b"), (asks, "a")):
            for p, q in m["data"][key]:
                if Decimal(q) == 0:
                    side.pop(Decimal(p), None)
                else:
                    side[Decimal(p)] = Decimal(q)
    top_b = sorted(bids.items(), reverse=True)[:n]
    top_a = sorted(asks.items())[:n]
    return top_b, top_a


def test_fixture_replay_matches_independent_book():
    blob = FIXTURE.read_bytes()
    lines = [json.loads(x) for x in zipfile.ZipFile(io.BytesIO(blob)).read("2026-12-01_BTCUSDT_ob200.data").splitlines()]
    r = bh.sample_book_zip(blob, start_ms=START, end_ms=START + 15_000, every_ms=1000, levels=50)
    assert (r["messages"], r["snapshots"], r["u_gaps"], r["ts_backwards"], r["crossed_rows"]) == (120, 1, 0, 0, 0)
    assert (r["first_ts"], r["last_ts"]) == (1_796_083_200_894, 1_796_083_212_695)
    assert r["ts"][0] == START and r["ts"].size == 15
    # 00:00:00 is before the snapshot (.894); 00:00:13 and :14 are after the last line: unknown, not invented
    assert r["unknown_rows"] == 3
    assert np.isnan(r["bid_px"][[0, 13, 14]]).all() and np.isnan(r["ask_qty"][[0, 13, 14]]).all()
    for row in range(1, 13):
        top_b, top_a = _naive_top(lines, START + row * 1000, 50)
        assert r["bid_px"][row].tolist() == [float(p) for p, _ in top_b]
        assert r["bid_qty"][row].tolist() == [float(q) for _, q in top_b]
        assert r["ask_px"][row].tolist() == [float(p) for p, _ in top_a]
        assert r["ask_qty"][row].tolist() == [float(q) for _, q in top_a]
        assert r["bid_px"][row, 0] < r["ask_px"][row, 0]  # not crossed
        assert (np.diff(r["bid_px"][row]) < 0).all() and (np.diff(r["ask_px"][row]) > 0).all()
    assert r["bid_px"][1, 0] == 59590.8  # best bid right after the snapshot (by hand from line 1 + line 2)


def test_gap_marks_book_unknown_until_next_snapshot_and_zero_deletes():
    lines = [
        _msg("snapshot", START + 100, 1, [["100.0", "1"], ["99.5", "2"]], [["100.5", "3"]]),
        _msg("delta", START + 600, 2, [["99.5", "0"], ["99.0", "4"]], [["101.0", "5"]]),
        _msg("delta", START + 1600, 4, [["100.0", "9"]], []),  # u 3 is missing
        _msg("delta", START + 2600, 5, [], []),
        _msg("snapshot", START + 3100, 6, [["98.0", "1"]], [["98.5", "1"]]),
    ]
    r = bh.sample_book_zip(_zip(lines), start_ms=START, end_ms=START + 4000, every_ms=1000, levels=3)
    assert (r["messages"], r["snapshots"], r["u_gaps"], r["unknown_rows"]) == (5, 2, 1, 3)
    assert np.isnan(r["bid_px"][0]).all()  # before the first snapshot
    np.testing.assert_array_equal(r["bid_px"][1], [100.0, 99.0, np.nan])  # 99.5 deleted by size "0"
    np.testing.assert_array_equal(r["bid_qty"][1], [1.0, 4.0, np.nan])
    np.testing.assert_array_equal(r["ask_px"][1], [100.5, 101.0, np.nan])
    assert np.isnan(r["bid_px"][2]).all() and np.isnan(r["bid_px"][3]).all()  # after the gap, until the snapshot
    r2 = bh.sample_book_zip(_zip(lines), start_ms=START, end_ms=START + 3101, every_ms=3100, levels=1)
    assert r2["bid_px"][1, 0] == 98.0 and r2["unknown_rows"] == 1  # a row exactly at the last message is known


def test_bad_archives_raise_backend_error():
    with pytest.raises(ProviderError) as e:
        bh.sample_book_zip(b"not a zip", start_ms=START, end_ms=START + 1000)
    assert e.value.reason == "backend_error"
    with pytest.raises(ProviderError, match="without a .data"):
        bh.sample_book_zip(_zip([], name="x.csv"), start_ms=START, end_ms=START + 1000)
    with pytest.raises(ProviderError, match="bad line 1"):
        bh.sample_book_zip(_zip([{"type": "snapshot"}]), start_ms=START, end_ms=START + 1000)
    with pytest.raises(ProviderError, match="bad level"):
        bh.sample_book_zip(_zip([_msg("snapshot", START, 1, [["x", "1"]], [])]), start_ms=START, end_ms=START + 1000)


def test_hostile_lines_raise_backend_error(monkeypatch):
    snap = json.dumps(_msg("snapshot", START, 1, [["100", "1"]], [["101", "1"]]))
    cases = {
        "deep nesting (RecursionError)": "[" * 200_000 + "]" * 200_000 + "\n",
        "ts Infinity": snap.replace(f'"ts": {START}', '"ts": Infinity') + "\n",
        "u 1e400": snap.replace('"u": 1', '"u": 1e400') + "\n",
        "fractional ts (was truncated)": snap.replace(f'"ts": {START}', f'"ts": {START}.7') + "\n",
        "string ts": snap.replace(f'"ts": {START}', f'"ts": "{START}"') + "\n",
        "bool u": snap.replace('"u": 1', '"u": true') + "\n",
    }
    for label, text in cases.items():
        with pytest.raises(ProviderError) as e:
            bh.sample_book_zip(_zip_raw(text), start_ms=START, end_ms=START + 1000)
        assert e.value.reason == "backend_error", label
    # line length is capped: a member without newlines is never read whole into memory
    monkeypatch.setattr(bh, "MAX_LINE", 1000)
    ok = bh.sample_book_zip(_zip_raw(snap + "\n" + snap + "\n"), start_ms=START, end_ms=START + 1000)
    assert ok["messages"] == 2
    for text in (snap + "\n" + "x" * 5000, " " * 5000 + "\n"):
        with pytest.raises(ProviderError, match="longer than 1000 bytes") as e:
            bh.sample_book_zip(_zip_raw(text), start_ms=START, end_ms=START + 1000)
        assert e.value.reason == "backend_error"


def test_bad_levels_rejected_and_crossed_and_backwards_counted():
    for b, a in (
        ([["nan", "5"]], []),
        ([["inf", "1"]], []),
        ([], [["-1", "3"]]),
        ([], [["0", "3"]]),
        ([["100", "-3"]], []),
        ([["100", "nan"]], []),
        ([["100", "1e400"]], []),
        (["15"], []),  # a 2-char string unpacked into price 1 / size 5
        ([[True, True]], []),
        ([[100, 1]], []),  # numbers, not the file's strings
        ([], [["100", "1", "2"]]),
        ([], [{"100": "1"}]),
    ):
        with pytest.raises(ProviderError, match="bad level") as e:
            bh.sample_book_zip(_zip([_msg("snapshot", START, 1, b, a)]), start_ms=START, end_ms=START + 1000)
        assert e.value.reason == "backend_error", (b, a)
    lines = [
        _msg("snapshot", START + 100, 1, [["100", "1"]], [["101", "1"]]),
        _msg("delta", START + 1100, 2, [["101.5", "2"]], []),  # bid above the ask: crossed, emitted as is
        _msg("delta", START + 1050, 3, [["101.5", "0"]], []),  # ts goes backwards
        _msg("delta", START + 2100, 4, [], []),
        _msg("delta", START + 3100, 5, [], []),
    ]
    r = bh.sample_book_zip(_zip(lines), start_ms=START, end_ms=START + 3100, every_ms=1000, levels=2)
    assert (r["ts_backwards"], r["crossed_rows"], r["unknown_rows"]) == (1, 0, 1)
    lines = [*lines[:2], _msg("delta", START + 2100, 3, [], []), _msg("delta", START + 3100, 4, [], [])]
    r = bh.sample_book_zip(_zip(lines), start_ms=START, end_ms=START + 3100, every_ms=1000, levels=2)
    assert (r["ts_backwards"], r["crossed_rows"], r["unknown_rows"]) == (0, 2, 1)
    assert r["bid_px"][2, 0] == 101.5 and r["ask_px"][2, 0] == 101.0


def test_grid_cap():
    assert -(-bh.DAY_MS // 1000) * 50 <= bh.MAX_CELLS  # the default grid fits
    with pytest.raises(ValueError, match="exceeds"):
        bh.replay_book(iter(()), start_ms=START, end_ms=START + bh.DAY_MS, every_ms=100, levels=200)
    for kw in (
        {"every_ms": 1000.5},
        {"every_ms": float("nan")},
        {"every_ms": float("inf")},
        {"every_ms": None},
        {"every_ms": True},
        {"levels": 50.5},
        {"levels": None},
    ):
        with pytest.raises(TypeError, match="must be int"):
            bh.replay_book(iter(()), start_ms=START, end_ms=START + 1000, **{"every_ms": 1000, "levels": 5, **kw})


def test_step_longer_than_span_is_value_error():
    # every_ms >= 2**63 raised a raw OverflowError in `every_ms * np.arange(n, dtype=np.int64)`
    for every_ms in (1001, 2**63, 10**30):
        with pytest.raises(ValueError, match="every_ms"):
            bh.replay_book(iter(()), start_ms=START, end_ms=START + 1000, every_ms=every_ms, levels=5)
    r = bh.replay_book(iter(()), start_ms=START, end_ms=START + 1000, every_ms=1000, levels=5)  # step == span: one row
    assert r["ts"].tolist() == [START] and r["unknown_rows"] == 1


def test_file_depth_switch():
    assert bh.file_depth("linear", "2025-08-20") == 500
    assert bh.file_depth("linear", "2025-08-21") == 200
    # inverse follows the linear switch by assumption only (inverse files were seen on 2026-12-01 only): not pinned here
    assert bh.file_depth("spot", "2025-05-01") == 200


async def test_provider_fetches_and_parses_day():
    blob = FIXTURE.read_bytes()
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/orderbook/linear/BTCUSDT/2026-12-01_BTCUSDT_ob200.data.zip":
            return httpx.Response(200, content=blob)
        return httpx.Response(404, text="<Error><Code>NoSuchKey</Code></Error>")

    p = BybitHistory(Http("bybit_history", bh.BASE_URL, transport=httpx.MockTransport(handler)))
    f = await p.orderbook_day("linear", "BTCUSDT", DAY, every_ms=60_000, levels=10)
    assert f.evidence.provider == "bybit_history"
    assert f.evidence.args == {"category": "linear", "symbol": "BTCUSDT", "day": DAY, "depth": 200, "every_ms": 60_000, "levels": 10}
    d = f.data
    assert d["ts"].size == 1440 and d["bid_px"].shape == (1440, 10)
    assert d["unknown_rows"] == 1440  # the fixture ends 12.7 s into the day: only row 00:00 exists, and it is before the snapshot
    assert d["messages"] == 120 and d["depth"] == 200
    # ob500 era: the default depth picks the other file name
    with pytest.raises(ProviderError) as e:
        await p.orderbook_day("linear", "BTCUSDT", "2025-01-01")
    assert e.value.reason == "data_unavailable"
    assert seen[-1] == "/orderbook/linear/BTCUSDT/2025-01-01_BTCUSDT_ob500.data.zip"
    n = len(seen)
    for args, kw in (
        (("futures", "BTCUSDT", DAY), {}),
        (("linear", "../x", DAY), {}),
        (("linear", "BTCUSDT", "2026/12/01"), {}),
        (("linear", "BTCUSDT", "2026-02-30"), {}),
        (("linear", "BTCUSDT", DAY), {"levels": 201}),
        (("linear", "BTCUSDT", DAY), {"every_ms": 10}),
        (("linear", "BTCUSDT", DAY), {"depth": 7}),
        (("linear", "BTCUSDT\n", DAY), {}),  # `$` in re.match matched before a final newline -> httpx.InvalidURL
        (("linear", "BTCUSDT", DAY + "\n"), {}),
        (("linear", "BTCUSDT", "２０２６-12-01"), {}),  # non-ASCII digits
        (("linear", "BTCUSDT", DAY), {"every_ms": 100, "levels": 200}),  # 172.8M cells (~5.5 GB): refused
        (("linear", "BTCUSDT", DAY), {"depth": 1000, "levels": 1000}),
        # non-int sizes: NaN slipped past `< 100` and the grid cap, floats failed in numpy after the download
        (("linear", "BTCUSDT", DAY), {"every_ms": None}),
        (("linear", "BTCUSDT", DAY), {"every_ms": 1000.5}),
        (("linear", "BTCUSDT", DAY), {"every_ms": 1e3}),
        (("linear", "BTCUSDT", DAY), {"every_ms": float("nan")}),
        (("linear", "BTCUSDT", DAY), {"every_ms": float("inf")}),
        (("linear", "BTCUSDT", DAY), {"every_ms": True}),
        (("linear", "BTCUSDT", DAY), {"levels": None}),
        (("linear", "BTCUSDT", DAY), {"levels": 50.5}),
        (("linear", "BTCUSDT", DAY), {"levels": True}),
        (("linear", "BTCUSDT", DAY), {"depth": 200.0}),  # was fetched as ..._ob200.0.data.zip -> 404 data_unavailable
        (("linear", "BTCUSDT", DAY), {"depth": True}),
        # step out of [100 ms, 1 day]: 10**30 and 2**63 passed the grid cap (one cell), downloaded the file and then
        # raised a raw OverflowError in replay_book
        (("linear", "BTCUSDT", DAY), {"every_ms": 10**30}),
        (("linear", "BTCUSDT", DAY), {"every_ms": 2**63}),
        (("linear", "BTCUSDT", DAY), {"every_ms": 99}),
        (("linear", "BTCUSDT", DAY), {"every_ms": bh.DAY_MS + 1}),
    ):
        with pytest.raises(ProviderError) as e:
            await p.orderbook_day(*args, **kw)
        assert e.value.reason == "config"
    assert len(seen) == n  # bad arguments never reach the network
    await p.aclose()


async def test_provider_failure_is_provider_error():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    p = BybitHistory(Http("bybit_history", bh.BASE_URL, retries=0, transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderError) as e:
        await p.orderbook_day("spot", "BTCUSDT", DAY)
    assert e.value.reason == "backend_error"
    await p.aclose()
