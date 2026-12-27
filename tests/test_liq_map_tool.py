"""liquidation_map tool: modelled map from the Binance metrics archive + the collector's Hyperliquid map."""

from __future__ import annotations

import io
import json
import math
import sqlite3
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from conftest import FakeEx
from test_server import call
from tradedesk.analytics import liq_map_model as lm
from tradedesk.config import Settings
from tradedesk.runtime import Runtime
from tradedesk.server import build_server
from tradedesk.store.db import Store

# Real BTCUSDT 2025-10-10 rows 18:00-23:55 UTC of both archive versions (first version downloaded 2026-10-24, reissued
# 2026-12-22) and the 1m closes of that day, served as archive zips below.
REISSUE_FIX = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2025-10-10_18-24_old-vs-reissued_2026-12-24.json"
DAY_PATH = "/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-10-10.zip"
K1M_PATH = "/data/futures/um/daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-10-10.zip"
RUN_TS = 1_760_131_000  # 2025-10-10 21:16:40 UTC, a collector run 2 h 38 min before the map time
AT_TS = 1_760_140_500  # last snapshot of the reissued file: created 23:55, observed 23:55 (stamp lag 0)
AT_TS_OLD = 1_760_140_800  # last snapshot of the first-version file: created 23:55, observed 24:00 (stamp lag 5 min)
POINTS = 72


def _zip(name: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, text)
    return buf.getvalue()


def _metrics_rows(version: str) -> list[list[float]]:
    return json.loads(REISSUE_FIX.read_text())[f"metrics_{version}"]


def _metrics_zip(version: str, shift_ms: int = 0) -> bytes:
    """``shift_ms`` moves every stamp (e.g. -86 400 000: the same real rows served as the day before)."""
    lines = ["create_time,symbol,sum_open_interest,sum_open_interest_value"]
    for t, oi, val in _metrics_rows(version):
        stamp = datetime.fromtimestamp((t + shift_ms) / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S")
        lines.append(f"{stamp},BTCUSDT,{oi!r},{val!r}")
    return _zip("BTCUSDT-metrics-2025-10-10.csv", "\n".join(lines) + "\n")


def _k1m_zip(shift_ms: int = 0) -> bytes:
    # The fixture keeps [open_ms, close]; open / high / low repeat the close (stamp_lag reads closes only).
    rows = json.loads(REISSUE_FIX.read_text())["k1m"]
    lines = []
    for t, c in rows:
        t = int(t) + shift_ms
        lines.append(f"{t},{c!r},{c!r},{c!r},{c!r},1.0,{t + 59_999},{c!r},1,0,0,0")
    return _zip("BTCUSDT-1m-2025-10-10.csv", "\n".join(lines) + "\n")


def _archive(seen: list[str], version: str = "reissued", k1m: int = 200):
    blobs = {DAY_PATH: _metrics_zip(version), K1M_PATH: _k1m_zip()}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == K1M_PATH and k1m != 200:
            return httpx.Response(k1m, text="maintenance")
        if req.url.path in blobs:
            return httpx.Response(200, content=blobs[req.url.path])
        return httpx.Response(404, text="<Error><Code>NoSuchKey</Code></Error>")

    return handler


def _rt(handler, db_path: str = "") -> Runtime:
    rt = Runtime(
        Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0, db_path=db_path),
        transports={"binance_vision": httpx.MockTransport(handler)},
        exchange_factory=FakeEx,
    )
    rt.now = lambda: datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    return rt


async def _seed_hl(path: Path) -> None:
    store = Store(path)
    await store.init()
    a, b, gone = "0x" + "a" * 40, "0x" + "b" * 40, "0x" + "c" * 40
    old = RUN_TS - 86400
    await store.start_trader_polls(old, "hyperliquid", [a, b, gone])
    pos_a = [
        {"market": "BTC", "side": "long", "size": 2.0, "value_usd": 222_000.0, "liq_px": 105_000.0},
        {"market": "ETH", "side": "short", "size": 10.0, "value_usd": 40_000.0, "liq_px": 5_000.0},
    ]
    await store.record_trader_positions(old, "hyperliquid", a, pos_a)
    await store.record_trader_positions(old, "hyperliquid", b, [{"market": "BTC", "side": "long", "size": 1.0, "value_usd": 1.0}])
    await store.record_trader_positions(old, "hyperliquid", gone, [{"market": "BTC", "side": "long", "size": 9.0, "liq_px": 110_000.0}])
    for acc in (a, b, gone):
        await store.set_trader_poll_ok(old, "hyperliquid", acc)
    # the run before the map time: `a` unchanged (no new row, its BTC row is a day old), `b` turned short, `gone` not polled
    await store.start_trader_polls(RUN_TS, "hyperliquid", [a, b])
    await store.record_trader_positions(RUN_TS, "hyperliquid", a, pos_a)
    await store.record_trader_positions(
        RUN_TS, "hyperliquid", b, [{"market": "BTC", "side": "short", "size": 1.0, "value_usd": 111_000.0, "liq_px": 115_000.0}]
    )
    await store.set_trader_poll_ok(RUN_TS, "hyperliquid", a)
    await store.set_trader_poll_ok(RUN_TS, "hyperliquid", b)
    await store.aclose()


async def test_happy_path_model_on_real_sample_and_hyperliquid_from_the_store(migrated_db):
    await _seed_hl(migrated_db)
    seen: list[str] = []
    rt = _rt(_archive(seen), str(migrated_db))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", coin="btc", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is True and env["missing"] == [], env["missing"]
    assert seen == [DAY_PATH, K1M_PATH]
    d = env["data"]
    assert d["coin"] == "BTC" and d["symbol"] == "BTCUSDT" and d["date"] == "2025-10-10" and d["days_loaded"] == 1
    # the reissued file's own stamp lag (0) times its rows: the first-version rule would put at_ts 5 min later
    rows = _metrics_rows("reissued")
    ts, oi, px = lm.series_from_metrics(rows, lag_ms=0)
    assert d["at_ts"] == AT_TS == int(ts[-1]) and lm.series_from_metrics(rows)[0][-1] == AT_TS + 300
    expect = lm.model_map(ts, oi, px, now=AT_TS)
    assert d["price"] == pytest.approx(px[-1], abs=0.01)
    m = d["model"]
    assert m["points"] == POINTS and m["start_ts"] == int(ts[0])
    assert m["total_long_usd"] == pytest.approx(expect["total_long_usd"], abs=1)
    assert m["total_short_usd"] == pytest.approx(expect["total_short_usd"], abs=1)
    assert [x["k"] for x in m["bins"]] == [x["k"] for x in expect["bins"]]
    assert [x["long_usd"] for x in m["bins"]] == pytest.approx([x["long_usd"] for x in expect["bins"]], abs=1)
    assert m["top"] and m["top"][0]["long_usd"] + m["top"][0]["short_usd"] == max(x["long_usd"] + x["short_usd"] for x in m["bins"])
    assert m["leverage_weights"] == {"5x": 0.15, "10x": 0.25, "25x": 0.35, "50x": 0.15, "100x": 0.1}
    assert m["untracked_share"] == pytest.approx(expect["untracked_share"], abs=1e-4)
    # Hyperliquid: `a`'s day-old long and `b`'s new short, binned on the model's price; `gone` was not polled at the run
    h = d["hyperliquid"]
    assert h["run_ts"] == RUN_TS and h["accounts"] == 2 and h["intended"] == 2 and h["positions"] == 2
    assert h["oldest_row_ts"] == RUN_TS - 86400
    by_k = {x["k"]: x for x in h["bins"]}
    k_long = math.floor((105_000.0 / px[-1] - 1) / lm.BIN_FRAC + 1e-12)
    k_short = math.floor((115_000.0 / px[-1] - 1) / lm.BIN_FRAC + 1e-12)
    assert by_k[k_long]["long_usd"] == pytest.approx(2 * 105_000.0) and by_k[k_short]["short_usd"] == pytest.approx(115_000.0)
    assert set(by_k) == {k_long, k_short} and h["safe_long_usd"] == 0
    text = " ".join(env["warnings"])
    assert "Modelled, not observed" in text and "not calibrated" in text and "Binance USD-M only" in text
    assert "small part of Hyperliquid" in text
    day_args = {"symbol": "BTCUSDT", "day": "2025-10-10"}
    assert [(e["provider"], e["tool"], e["args"]) for e in env["evidence"]] == [
        ("binance_vision", "um_metrics_daily", day_args),
        ("binance_vision", "um_klines_daily", day_args),
    ]
    assert not any("did not answer" in w for w in env["warnings"])


async def test_each_file_is_timed_by_its_own_stamp_lag():
    """Item 625: the first-version file (lag 5 min) and the reissued one (lag 0) of the same day hold the same snapshots
    stamped 5 min apart. Each timed by its own measured lag, the map time is the observation time of its last row, and
    on the common times the two series carry the same OI (the bug: the first-version rule put every reissued row 5 min
    late, so at_ts / start_ts of new days were 5 min late)."""
    out = {}
    for version in ("old", "reissued"):
        rt = _rt(_archive([], version))
        srv, _ = build_server(rt)
        out[version] = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
        await rt.aclose()
    old, new = out["old"]["data"], out["reissued"]["data"]
    assert out["old"]["ok"] and out["reissued"]["ok"]
    assert old["at_ts"] == AT_TS_OLD and new["at_ts"] == AT_TS
    assert old["model"]["start_ts"] == 1_760_119_500 and new["model"]["start_ts"] == 1_760_119_200  # 18:05 vs 18:00
    ts_o, oi_o, _ = lm.series_from_metrics(_metrics_rows("old"), lag_ms=300_000)
    ts_n, oi_n, _ = lm.series_from_metrics(_metrics_rows("reissued"), lag_ms=0)
    a, b = dict(zip(ts_o, oi_o, strict=True)), dict(zip(ts_n, oi_n, strict=True))
    common = sorted(set(a) & set(b))
    assert len(common) == POINTS - 1 and sum(a[t] == b[t] for t in common) / len(common) > 0.95


DAY = 86_400_000
DAY9_PATH = DAY_PATH.replace("10-10", "10-09")
K1M9_PATH = K1M_PATH.replace("10-10", "10-09")


def _utc(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("day9", "day10", "start_ts", "at_ts"),
    [
        # 2025-10-09 first version (created 18:00, observed 18:05), 2025-10-10 reissued (last row observed 23:55)
        ("old", "reissued", "2025-10-09 18:05", "2025-10-10 23:55"),
        # the reverse pair: 2025-10-09 reissued (observed 18:00), 2025-10-10 first version (last row observed 24:00)
        ("reissued", "old", "2025-10-09 18:00", "2025-10-11 00:00"),
    ],
)
async def test_two_archive_versions_in_one_call_are_each_timed_by_their_own_lag(day9, day10, start_ts, at_ts):
    """Review 2026-12-27 finding 2: days of different archive versions in one lookback. The real rows and 1m closes are
    served once as 2025-10-10 and once shifted back a day as 2025-10-09; if every day were timed by one file's lag (the
    last, say), start_ts or at_ts would be 5 min off."""
    blobs = {
        DAY9_PATH: _metrics_zip(day9, -DAY),
        K1M9_PATH: _k1m_zip(-DAY),
        DAY_PATH: _metrics_zip(day10),
        K1M_PATH: _k1m_zip(),
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=blobs[req.url.path]) if req.url.path in blobs else httpx.Response(404)

    rt = _rt(handler)
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=2)
    await rt.aclose()
    assert env["ok"] is True and [m["field"] for m in env["missing"]] == ["store"], env["missing"]  # db_path "": no store
    d = env["data"]
    assert d["days_loaded"] == 2 and d["model"]["start_ts"] == _utc(start_ts) and d["at_ts"] == _utc(at_ts)
    assert _utc(at_ts) in (AT_TS, AT_TS_OLD) and d["model"]["points"] == 2 * POINTS


async def test_klines_404_is_missing_but_not_a_health_failure():
    """Review 2026-12-27 finding 1: yesterday's metrics can be out before its 1m klines. The klines 404 stays in
    `missing`, but is not a binance_vision failure in system_health (as for metrics, review 2026-12-11 finding 5);
    a klines 503 still is (test_klines_failure_leaves_the_day_out_and_never_raises)."""
    seen: list[str] = []
    rt = _rt(_archive(seen, k1m=404))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is False and env["data"] is None
    assert [(m["field"], m["provider"], m["reason"]) for m in env["missing"]] == [
        ("klines_1m", "binance_vision", "data_unavailable"),
        ("model", "binance_vision", "data_unavailable"),
    ]
    assert seen == [DAY_PATH, K1M_PATH]  # no retry of the 404
    h = rt.health.snapshot()["providers"]["binance_vision"]
    assert (h["calls"], h["failures"], h["consecutive_failures"], h["status"]) == (2, 0, 0, "ok")


@pytest.mark.parametrize("bad_row", ["1760054400000,,,,,,,,,,,", "1760054400000,abc,1,1,1,1,0,1,1,0,0,0"])
async def test_malformed_klines_row_is_missing_not_an_exception(bad_row):
    """Review 2026-12-27-2 blocker: a bad price field in the 1m klines csv must be a ProviderError (-> `missing`)."""
    blobs = {DAY_PATH: _metrics_zip("reissued"), K1M_PATH: _zip("k.csv", bad_row + "\n")}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=blobs[req.url.path]) if req.url.path in blobs else httpx.Response(404)

    rt = _rt(handler)
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is False and env["data"] is None
    assert ("klines_1m", "binance_vision", "backend_error") in [(m["field"], m["provider"], m["reason"]) for m in env["missing"]]


async def test_klines_failure_leaves_the_day_out_and_never_raises():
    seen: list[str] = []
    rt = _rt(_archive(seen, k1m=503))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is False and env["data"] is None
    assert [(m["field"], m["provider"], m["reason"]) for m in env["missing"]] == [
        ("klines_1m", "binance_vision", "backend_error"),
        ("model", "binance_vision", "data_unavailable"),
    ]
    assert "1 day(s) 2025-10-10" in env["missing"][0]["detail"] and "1m klines unavailable" in env["missing"][1]["detail"]
    assert K1M_PATH in seen
    assert rt.health.snapshot()["providers"]["binance_vision"]["failures"] == 1  # a 503, unlike a 404, is a failure


async def test_earlier_day_without_klines_is_left_out_but_the_map_is_built():
    """A lookback day whose 1m klines fail is left out (named in `missing`); the map at the end of the last day stays."""
    day9 = DAY_PATH.replace("10-10", "10-09")
    blobs = {DAY_PATH: _metrics_zip("reissued"), day9: _metrics_zip("reissued"), K1M_PATH: _k1m_zip()}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path in blobs:
            return httpx.Response(200, content=blobs[req.url.path])
        return httpx.Response(503, text="maintenance")  # the 2025-10-09 klines

    rt = _rt(handler)
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=2)
    await rt.aclose()
    assert env["ok"] is True and env["data"]["days_loaded"] == 1 and env["data"]["at_ts"] == AT_TS
    miss = {m["field"]: m for m in env["missing"]}
    assert "1 day(s) 2025-10-09" in miss["klines_1m"]["detail"] and "model" not in miss
    assert any("1 of 2 archive days are missing" in w for w in env["warnings"])


async def test_undecided_stamp_lag_leaves_the_day_out():
    """Ten rows give too few votes: the lag is undecided and the day is left out, never timed by the first-version
    rule (``lag_ms=None``)."""
    rows = _metrics_rows("reissued")[:10]
    lines = ["create_time,symbol,sum_open_interest,sum_open_interest_value"] + [
        f"{datetime.fromtimestamp(t / 1000, UTC):%Y-%m-%d %H:%M:%S},BTCUSDT,{oi!r},{val!r}" for t, oi, val in rows
    ]
    blobs = {DAY_PATH: _zip("m.csv", "\n".join(lines)), K1M_PATH: _k1m_zip()}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=blobs[req.url.path]) if req.url.path in blobs else httpx.Response(404)

    rt = _rt(handler)
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is False and env["data"] is None
    assert [(m["field"], m["provider"]) for m in env["missing"]] == [("stamp_lag", "tradedesk"), ("model", "tradedesk")]
    assert "1 day(s) 2025-10-10" in env["missing"][0]["detail"] and "lag undecided" in env["missing"][1]["detail"]


async def test_archive_failure_lands_in_missing_and_never_raises():
    def down(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="maintenance")

    rt = _rt(down)
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", coin="ETH", date_utc="2025-10-10", lookback_days=3)
    await rt.aclose()
    assert env["ok"] is False and env["data"] is None
    fields = [m["field"] for m in env["missing"]]
    assert fields == ["metrics", "model"]
    assert env["missing"][0]["provider"] == "binance_vision" and "3 day(s) 2025-10-08..2025-10-10" in env["missing"][0]["detail"]


async def test_missing_earlier_day_warns_and_store_off_is_named():
    seen: list[str] = []
    rt = _rt(_archive(seen))  # db_path "": no store, the Hyperliquid block is named in missing
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", coin="BTC", date_utc="2025-10-10", lookback_days=2)
    await rt.aclose()
    assert env["ok"] is True and env["data"]["days_loaded"] == 1 and env["data"]["hyperliquid"] is None
    assert len(seen) == 3  # two metrics days, 1m klines for the one loaded
    miss = {m["field"]: m for m in env["missing"]}
    assert miss["metrics"]["reason"] == "data_unavailable" and "2025-10-09" in miss["metrics"]["detail"]
    assert miss["store"]["reason"] == "config"
    assert any("1 of 2 archive days are missing" in w for w in env["warnings"])


async def test_archive_404_days_are_missing_but_not_health_failures():
    """Item 609 (review 2026-12-11, finding 5): days outside the archive answer 404. They stay in `missing` with the
    model built from the days there are, but binance_vision is not a failure in system_health: before, a 30-day
    lookback before ETH / SOL metrics start logged up to 30 failures per call. A 503 still counts as a failure."""
    seen: list[str] = []
    rt = _rt(_archive(seen))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", coin="BTC", date_utc="2025-10-10", lookback_days=5)
    # one request per day plus the 1m klines of the loaded day: no retry
    assert env["ok"] is True and env["data"]["days_loaded"] == 1 and len(seen) == 6
    miss = {m["field"]: m for m in env["missing"]}
    assert miss["metrics"]["provider"] == "binance_vision" and miss["metrics"]["reason"] == "data_unavailable"
    assert "4 day(s) 2025-10-06..2025-10-09" in miss["metrics"]["detail"]
    assert any("4 of 5 archive days are missing" in w for w in env["warnings"])
    h = rt.health.snapshot()["providers"]["binance_vision"]
    assert (h["calls"], h["failures"], h["consecutive_failures"], h["status"]) == (6, 0, 0, "ok")

    health = await call(srv, "system_health", include_details=True)
    assert health["data"]["health"]["providers"]["binance_vision"]["status"] == "ok"

    def down(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="maintenance")

    rt2 = _rt(down)
    srv2, _ = build_server(rt2)
    env2 = await call(srv2, "liquidation_map", coin="BTC", date_utc="2025-10-10", lookback_days=2)
    await rt.aclose()
    await rt2.aclose()
    assert env2["ok"] is False
    assert rt2.health.snapshot()["providers"]["binance_vision"]["failures"] == 2


async def test_no_hyperliquid_poll_near_the_map_time(migrated_db):
    rt = _rt(_archive([]), str(migrated_db))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is True and env["data"]["hyperliquid"] is None
    assert [(m["field"], m["reason"]) for m in env["missing"]] == [("hyperliquid", "data_unavailable")]


A, B, C, D = ("0x" + ch * 40 for ch in "abcd")


async def _polls(store: Store, ts: int, accounts: list[str], ok: list[str]) -> None:
    await store.start_trader_polls(ts, "hyperliquid", accounts)
    for acc in ok:
        await store.set_trader_poll_ok(ts, "hyperliquid", acc)


async def test_partial_last_run_loses_to_a_full_one_in_the_window(migrated_db):
    """Review 2026-12-11 item 1: a run cut short (1 of 3 ok) 10 min before must not replace the full one an hour before."""
    store = Store(migrated_db)
    await store.init()
    full, cut = AT_TS - 3600, AT_TS - 600
    await _polls(store, full, [A, B, C], [A, B, C])
    for acc in (A, B, C):
        await store.record_trader_positions(full, "hyperliquid", acc, [{"market": "BTC", "side": "long", "size": 1.0, "liq_px": 1.0}])
    await _polls(store, cut, [A, B, C], [A])
    got = await store.trader_positions_as_of("hyperliquid", ["BTC"], AT_TS, 3 * 3600)
    assert (got["run_ts"], got["accounts"], got["intended"], len(got["rows"])) == (full, 3, 3, 3)
    # only partial runs in the window: the one with the most ok accounts, and `intended` tells how many it meant to poll
    await _polls(store, AT_TS - 300, [A, B, C, D], [A, B])
    got = await store.trader_positions_as_of("hyperliquid", ["BTC"], AT_TS, 900)
    assert (got["run_ts"], got["accounts"], got["intended"]) == (AT_TS - 300, 2, 4)
    assert {x["account"] for x in got["rows"]} == {A, B}
    # markets=[] is no SQL error (`IN ()`), just no rows
    assert (await store.trader_positions_as_of("hyperliquid", [], AT_TS, 900))["rows"] == []
    await store.aclose()


async def test_rows_before_the_change_log_do_not_stay_open(migrated_db):
    """Review 2026-12-11 item 2: before schema 12 every (account, ts) group was a full snapshot without 'closed' rows."""
    store = Store(migrated_db)
    await store.init()
    await store.aclose()
    t1, t2, t3, t4 = RUN_TS - 4 * 86400, RUN_TS - 3 * 86400, RUN_TS - 2 * 86400, RUN_TS - 86400
    rows = [
        # pre-v12 snapshots: A held BTC and ETH, then only ETH (BTC dropped out with no 'closed' row); C held BTC
        (t1, A, "BTC", "long", 15.0, 50_000.0),
        (t1, A, "ETH", "long", 10.0, 1_000.0),
        (t1, C, "BTC", "long", 3.0, 60_000.0),
        (t2, A, "ETH", "long", 10.0, 1_000.0),
        (t2, D, "BTC", "short", 2.0, 150_000.0),
        # t3: first v12 run, baselines (A: ETH; D: BTC short unchanged since; C flat, so no row); t4: B closes BTC
        (t3, A, "ETH", "long", 10.0, 1_000.0),
        (t3, B, "BTC", "long", 1.0, 90_000.0),
        (t3, D, "BTC", "short", 2.0, 150_000.0),
        (t4, B, "BTC", "closed", 0.0, None),
    ]
    with sqlite3.connect(migrated_db) as conn:
        conn.executemany(
            "INSERT INTO trader_positions (ts, venue, account, market, side, size, liq_px) VALUES (?, 'hyperliquid', ?, ?, ?, ?, ?)",
            rows,
        )
    store = Store(migrated_db)
    await store.init()
    await _polls(store, RUN_TS, [A, B, C, D], [A, B, C, D])
    got = await store.trader_positions_as_of("hyperliquid", ["BTC", "ETH"], AT_TS, 3 * 3600)
    await store.aclose()
    assert sorted((x["account"], x["market"], x["side"], x["ts"]) for x in got["rows"]) == [(A, "ETH", "long", t3), (D, "BTC", "short", t3)]


async def test_latest_full_run_wins_over_an_older_full_run_with_more_accounts(migrated_db):
    """Review 2026-12-11 item 8 (live: a newer run 165/165 against an older 166/166): among runs with >= min_share of
    their markers ok the latest one is taken, not the one with the most ok accounts."""
    store = Store(migrated_db)
    await store.init()
    older, newer = AT_TS - 3600, AT_TS - 600
    await _polls(store, older, [A, B, C, D], [A, B, C, D])
    for acc in (A, B, C, D):
        await store.record_trader_positions(older, "hyperliquid", acc, [{"market": "BTC", "side": "long", "size": 1.0, "liq_px": 1.0}])
    await _polls(store, newer, [A, B, C], [A, B, C])
    await _polls(store, AT_TS - 60, [A, B, C, D], [A])  # a newer partial run still loses
    got = await store.trader_positions_as_of("hyperliquid", ["BTC"], AT_TS, 3 * 3600)
    await store.aclose()
    assert (got["run_ts"], got["accounts"], got["intended"]) == (newer, 3, 3)
    assert {x["account"] for x in got["rows"]} == {A, B, C}


async def test_change_log_cutover_is_scanned_once_and_rescanned_when_the_table_changes(migrated_db):
    """Review 2026-12-11 item 7: the first-'closed'-row scan reads the whole table; it runs once per connection, and
    again only when the rows it rests on are gone, after a write before the cutover, or on a new connection."""
    t1, t2, t3 = RUN_TS - 3 * 86400, RUN_TS - 2 * 86400, RUN_TS - 86400
    store = Store(migrated_db)
    await store.init()
    # t1: A holds BTC (pre-v12 snapshot, no 'closed' row will follow it); t2: B's baseline; t3: B closes BTC
    await store.record_trader_positions(t1, "hyperliquid", A, [{"market": "BTC", "side": "long", "size": 5.0, "liq_px": 1.0}])
    await store.record_trader_positions(t2, "hyperliquid", B, [{"market": "BTC", "side": "long", "size": 1.0, "liq_px": 2.0}])
    await store.record_trader_positions(t3, "hyperliquid", B, [])
    await _polls(store, RUN_TS, [A, B], [A, B])
    try:
        await _check_cutover_cache(store, t1, t2, t3)
    finally:
        await store.aclose()  # a failed assert must not leave aiosqlite's thread running (pytest would not exit)


async def _check_cutover_cache(store: Store, t1: int, t2: int, t3: int) -> None:
    scans: list[str] = []

    async def watch() -> None:
        await store.conn.set_trace_callback(lambda sql: scans.append(sql) if "side = 'closed'" in sql and "MIN(ts)" in sql else None)

    async def rows() -> list[tuple[str, int]]:
        got = await store.trader_positions_as_of("hyperliquid", ["BTC"], AT_TS, 3 * 3600)
        return [(x["account"], x["ts"]) for x in got["rows"]]

    await watch()
    for _ in range(3):  # cutover = t2 (last row before the first 'closed'): A's t1 snapshot does not count
        assert await rows() == []
    assert len(scans) == 1
    assert (await store.trader_positions_as_of("hyperliquid", [], AT_TS, 3 * 3600))["rows"] == []  # no markets: no scan
    assert len(scans) == 1

    # the 'closed' row removed under the same connection: scanned again, no cutover, A's old snapshot stays open
    await store.conn.execute("DELETE FROM trader_positions WHERE side = 'closed'")
    await store.conn.commit()
    assert await rows() == [(A, t1), (B, t2)] and len(scans) == 2
    assert await rows() == [(A, t1), (B, t2)] and len(scans) == 3  # no 'closed' row is never kept

    # B's 'closed' row back at t3 (cutover t2 again), then this instance writes a row before it: the cutover moves to
    # that row's time
    await store.conn.execute(
        "INSERT INTO trader_positions (ts, venue, account, market, side, size) VALUES (?, 'hyperliquid', ?, 'BTC', 'closed', 0)", (t3, B)
    )
    await store.conn.commit()
    assert await rows() == [] and len(scans) == 4
    assert await rows() == [] and len(scans) == 4
    await store.record_trader_positions(t3 - 60, "hyperliquid", C, [{"market": "ETH", "side": "long", "size": 1.0}])
    assert await rows() == [] and len(scans) == 5
    assert store._delta_starts["hyperliquid"] == (t3, t3 - 60)

    # a new connection starts without the cached cutover
    await store.aclose()
    await store.init()
    scans.clear()
    await watch()
    assert await rows() == [] and await rows() == [] and len(scans) == 1


async def test_partial_run_is_warned_in_the_tool(migrated_db):
    store = Store(migrated_db)
    await store.init()
    await _polls(store, RUN_TS, [A, B, C], [A])
    await store.record_trader_positions(RUN_TS, "hyperliquid", A, [{"market": "BTC", "side": "long", "size": 1.0, "liq_px": 105_000.0}])
    await store.aclose()
    rt = _rt(_archive([]), str(migrated_db))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    h = env["data"]["hyperliquid"]
    assert env["ok"] is True and (h["accounts"], h["intended"], h["positions"]) == (1, 3, 1)
    assert any("2 of the 3 accounts" in w and "this is the run with the most" in w for w in env["warnings"]), env["warnings"]


async def test_store_query_error_keeps_the_model(migrated_db):
    rt = _rt(_archive([]), str(migrated_db))

    async def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    srv, _ = build_server(rt)
    await rt.store.init()
    rt.store.trader_positions_as_of = broken
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is True and env["data"]["model"]["points"] == POINTS and env["data"]["hyperliquid"] is None
    assert [(m["field"], m["reason"], m["detail"]) for m in env["missing"]] == [
        ("store", "backend_error", "OperationalError: disk I/O error")
    ]


async def test_corrupt_store_file_keeps_the_model(tmp_path):
    """The store sweeps (test_tools_corrupt_store.py) fail every provider, so this tool never opens the store there."""
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"not sqlite " * 500)
    rt = _rt(_archive([]), str(bad))
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is True and env["data"]["model"]["points"] == POINTS and env["data"]["hyperliquid"] is None
    assert [m["field"] for m in env["missing"]] == ["store"] and "file is not a database" in env["missing"][0]["detail"]


async def test_bad_archive_lands_in_missing():
    def junk(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not a zip")

    rt = _rt(junk)
    srv, _ = build_server(rt)
    env = await call(srv, "liquidation_map", date_utc="2025-10-10", lookback_days=1)
    await rt.aclose()
    assert env["ok"] is False
    assert [(m["field"], m["reason"]) for m in env["missing"]] == [("metrics", "backend_error"), ("model", "data_unavailable")]
    assert "bad zip" in env["missing"][0]["detail"]


async def test_bad_arguments_are_rejected_without_requests():
    seen: list[str] = []
    rt = _rt(_archive(seen))
    srv, _ = build_server(rt)
    bad_coin = await call(srv, "liquidation_map", coin="XRP")
    today = await call(srv, "liquidation_map", date_utc="2026-12-11")
    garbage = await call(srv, "liquidation_map", date_utc="10/10/2025")
    ancient = await call(srv, "liquidation_map", date_utc="0001-01-01", lookback_days=60)
    await rt.aclose()
    assert not ancient["ok"] and ancient["missing"][0]["field"] == "date_utc"
    assert seen == []
    assert not bad_coin["ok"] and bad_coin["missing"][0]["field"] == "coin"
    assert not today["ok"] and today["missing"][0]["field"] == "date_utc" and "before today" in today["missing"][0]["detail"]
    assert not garbage["ok"] and garbage["missing"][0]["field"] == "date_utc"
