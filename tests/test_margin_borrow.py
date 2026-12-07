"""Binance margin borrow / repay of the trailing 24 h: the provider's shape check (an undocumented endpoint), the pure
rows and ranking (analytics/margin_borrow.py), the table margin_borrow_snapshot, the collector job `margin_borrow` and
the tool `margin_borrow_scan`."""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import ccxt
import httpx
import pytest

from conftest import FakeEx, State, make_transports
from test_server import call
from test_tools_no_store import _QueryFailingStore
from tradedesk.analytics.margin_borrow import HIDDEN, parse_snapshot, scan, usd_volumes
from tradedesk.collector.bad_rows import count_bad_rows
from tradedesk.collector.margin_borrow import collect_margin_borrow
from tradedesk.collector.scheduler import _retention_sweep, build_default_scheduler
from tradedesk.config import Settings
from tradedesk.core.errors import ProviderError
from tradedesk.core.ratelimit import TokenBucket
from tradedesk.features import allowed
from tradedesk.runtime import Runtime
from tradedesk.server import build_server
from tradedesk.store import SCHEMA_VERSION, Store
from tradedesk.store.schema import MIGRATIONS

# Live answer of 2026-12-07 trimmed to 22 of 511 coins (see `_source`), calculationTime 17:29:59 UTC.
SAMPLE = json.loads((Path(__file__).parent / "fixtures" / "binance_margin_borrow_repay_2026-12-07.json").read_text(encoding="utf-8"))
CALC = 1796664599
N = len(SAMPLE["data"]["coins"])
NOW = datetime(2026, 12, 7, 17, 35, tzinfo=UTC)
TICKERS = {
    "STRK/USDT": {"quoteVolume": 70_000_000.0},
    "STRK/USDC": {"quoteVolume": 8_000_000.0},
    "STRK/BTC": {"quoteVolume": 50.0},  # not dollars: left out
    "STRK/USDT:USDT": {"quoteVolume": 9e9},  # a perp: left out
    "LINEA/USDT": {"quoteVolume": 2_000_000.0},
    "ALGO/USDT": {"quoteVolume": float("nan")},
    "ZEC/USDT": None,
}


class SpotEx(FakeEx):
    async def fetch_tickers(self, symbols=None):
        return copy.deepcopy(TICKERS)


class DownEx(FakeEx):
    async def fetch_tickers(self, symbols=None):
        raise ccxt.ExchangeNotAvailable("binance is down")


def _body(calc: int = CALC, scale: float = 1.0) -> dict:
    """The sample calculated at ``calc`` (unix s) with every flow in coins and USD times ``scale``."""
    body = copy.deepcopy(SAMPLE)
    body["data"]["calculationTime"] = calc * 1000
    for c in body["data"]["coins"]:
        for k in ("totalBorrow", "totalRepay", "totalBorrowInUsdt", "totalRepayInUsdt"):
            c[k] *= scale
    return body


def _rt(tmp_path, opts: dict, factory=SpotEx, **kw) -> tuple[Runtime, list[str]]:
    """``opts`` (read on every request): "status" (default 200), "body" (default the sample)."""
    calls: list[str] = []

    def web(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.url.host}{req.url.path}")
        if opts.get("status", 200) != 200:
            return httpx.Response(opts["status"], text="down")
        return httpx.Response(200, json=opts.get("body", SAMPLE))

    tr = {**make_transports(State()), "binance_spot:web": httpx.MockTransport(web)}
    kw = {"db_path": str(tmp_path / "x.sqlite"), **kw}
    rt = Runtime(Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0, **kw), transports=tr, exchange_factory=factory)
    rt.now = lambda: NOW
    rt.binance_spot.web._limiter = TokenBucket(1_000.0, 1_000)
    return rt, calls


async def _stamps(store: Store) -> list[tuple[int, int]]:
    cur = await store.conn.execute("SELECT ts, COUNT(*) FROM margin_borrow_snapshot GROUP BY ts ORDER BY ts")
    return [tuple(r) for r in await cur.fetchall()]


# ----------------------------------------------------------------------------- provider


async def test_provider_returns_the_data_block_with_evidence(tmp_path):
    rt, calls = _rt(tmp_path, {})
    f = await rt.binance_spot.margin_borrow_repay()
    assert f.data == SAMPLE["data"] and f.evidence.provider == "binance_spot:web"
    assert calls == ["www.binance.com/bapi/margin/v1/public/margin/statistics/24h-borrow-and-repay"]
    await rt.aclose()
    assert (await rt.binance_spot.margin_borrow_repay()).data == SAMPLE["data"]  # survives aclose (invariant 7)
    await rt.aclose()


def _without(*path):
    body = copy.deepcopy(SAMPLE)
    node = body
    for k in path[:-1]:
        node = node[k]
    del node[path[-1]]
    return body


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({**SAMPLE, "code": "100001", "message": "system busy"}, "code 100001: system busy"),
        (_without("code"), "code None"),
        (_without("data"), "no data.coins list"),
        (_without("data", "coins"), "no data.coins list"),
        (_without("data", "calculationTime"), "calculationTime is not unix ms"),
        ({**SAMPLE, "data": {**SAMPLE["data"], "calculationTime": CALC}}, "calculationTime is not unix ms"),  # seconds
        (_without("data", "coins", 3, "totalRepayInUsdt"), "a coin row without totalRepayInUsdt"),
        ({**SAMPLE, "data": {**SAMPLE["data"], "coins": ["BTC"]}}, "a coin row without asset"),
        ([SAMPLE], "shape: list"),
    ],
)
async def test_a_changed_answer_is_a_provider_error_counted_in_health(tmp_path, body, detail):
    rt, _ = _rt(tmp_path, {"body": body})
    with pytest.raises(ProviderError) as e:
        await rt.binance_spot.margin_borrow_repay()
    assert e.value.reason == "backend_error" and detail in e.value.detail
    await rt.aclose()
    env = await call(build_server(rt)[0], "margin_borrow_scan")
    assert env["ok"] is False and env["data"] is None
    health = rt.health.snapshot()["providers"]["binance_spot:web"]
    assert health["failures"] == health["calls"] == 2


# ----------------------------------------------------------------------------- pure functions


def test_parse_snapshot_on_the_live_sample():
    ts, rows, dropped = parse_snapshot(SAMPLE["data"])
    assert (ts, len(rows), dropped) == (CALC, N, 0)
    by = {r["asset"]: r for r in rows}
    assert list(by) == sorted(by) and "币安人生" in by  # Chinese tickers are real assets
    assert by["BTC"]["borrow"] == pytest.approx(1618.56530477) and by["BTC"]["borrow_usd"] == pytest.approx(76_445_210.55, abs=0.01)
    assert by["WBTC"] == {"asset": "WBTC", "borrow": 0.0, "repay": 0.0, "borrow_usd": 0.0, "repay_usd": 0.0}  # listed, no flow


@pytest.mark.parametrize("bad", [None, "1.5", True, -1.0, float("nan"), float("inf"), 1e308, 10**400, []])
def test_parse_snapshot_drops_only_the_malformed_rows(bad):
    data = copy.deepcopy(SAMPLE["data"])
    data["coins"][5]["totalBorrow"] = bad  # STRK
    data["coins"][8]["asset"] = None  # ALGO
    data["coins"].append(dict(data["coins"][2], totalBorrow=1.0))  # BTC again: the first row is kept
    _, rows, dropped = parse_snapshot(data)
    by = {r["asset"]: r for r in rows}
    assert dropped == 3 and len(rows) == N - 2 and not {"STRK", "ALGO"} & set(by)
    assert by["BTC"]["borrow"] == pytest.approx(1618.56530477)


def test_usd_volumes_sum_dollar_spot_pairs_only():
    assert usd_volumes(TICKERS) == {"STRK": 78_000_000.0, "LINEA": 2_000_000.0}
    assert usd_volumes(None) == usd_volumes([]) == {}


def _row(asset: str, borrow: float, repay: float, price: float = 1.0) -> dict:
    return {"asset": asset, "borrow": borrow, "repay": repay, "borrow_usd": borrow * price, "repay_usd": repay * price}


def test_scan_ranks_by_each_key():
    rows = [_row("AAA", 100, 50), _row("BBB", 300, 290), _row("CCC", 40, 0), _row("DDD", 0, 0), _row("USDT", 900, 1), _row("BTC", 800, 1)]
    vol = {"AAA": 1000.0, "BBB": 30_000.0, "CCC": 0.0}
    order = lambda **kw: [r["asset"] for r in scan(rows, volumes=vol, **kw)]  # noqa: E731
    assert order(sort_by="borrow") == ["BBB", "AAA", "CCC", "DDD"]
    assert order(sort_by="net") == ["AAA", "CCC", "BBB", "DDD"]  # 50, 40, 10, 0
    assert order(sort_by="ratio") == ["CCC", "AAA", "BBB", "DDD"]  # nothing repaid first, no flow at all last
    assert order(sort_by="volume_share") == ["AAA", "BBB", "CCC", "DDD"]  # 0.1, 0.01, no volume
    assert order(sort_by="borrow", hide_majors=False, min_borrow_usd=300) == ["USDT", "BTC", "BBB"]
    aaa = scan(rows, volumes=vol, min_borrow_usd=100)[1]
    assert aaa == {"asset": "AAA", "borrow_usd": 100, "repay_usd": 50, "net_usd": 50, "borrow_repay_ratio": 2.0,
                   "volume_24h_usd": 1000.0, "borrow_to_volume": 0.1}  # fmt: skip


def test_scan_change_is_in_coins_not_in_usd():
    now, before = [_row("AAA", 150, 50, price=2.0), _row("NEW", 10, 0)], {"AAA": _row("AAA", 100, 80, price=1.0)}
    aaa, new = scan(now, previous=before)
    assert (aaa["prev_borrow_usd"], aaa["prev_net_usd"]) == (100, 20)
    assert aaa["borrow_change"] == pytest.approx(0.5)  # 100 -> 150 coins, though USD tripled
    assert new["prev_borrow_usd"] is new["prev_net_usd"] is new["borrow_change"] is None


# ----------------------------------------------------------------------------- collector


async def test_job_stores_one_snapshot_per_hour_of_the_calculation_time(tmp_path):
    opts: dict = {}
    rt, calls = _rt(tmp_path, opts)
    try:
        assert await collect_margin_borrow(rt) == N and len(calls) == 1
        assert await _stamps(rt.store) == [(CALC, N)]
        strk = next(r for r in await rt.store.margin_borrow_near(CALC, 0) if r["asset"] == "STRK")
        raw = next(c for c in SAMPLE["data"]["coins"] if c["asset"] == "STRK")
        assert strk == {"ts": CALC, "asset": "STRK", "borrow": raw["totalBorrow"], "repay": raw["totalRepay"], "fetched_ts": int(NOW.timestamp()),
                        "borrow_usd": raw["totalBorrowInUsdt"], "repay_usd": raw["totalRepayInUsdt"]}  # fmt: skip
        rt.now = lambda: NOW + timedelta(minutes=10)  # the hour is stored: no request
        assert await collect_margin_borrow(rt) == 0 and len(calls) == 1
        # 18:02: Binance still serves 17:54:59, the hour 17 is stored, so nothing is written
        rt.now = lambda: datetime(2026, 12, 7, 18, 2, tzinfo=UTC)
        opts["body"] = _body(CALC + 25 * 60)
        assert await collect_margin_borrow(rt) == 0 and len(calls) == 2
        # 18:12: 18:04:59 is the hour's snapshot
        rt.now = lambda: datetime(2026, 12, 7, 18, 12, tzinfo=UTC)
        opts["body"] = _body(CALC + 35 * 60)
        assert await collect_margin_borrow(rt) == N
        assert await _stamps(rt.store) == [(CALC, N), (CALC + 35 * 60, N)]
        # 20:01 after an hour without a run: the answer of 19:54:59 fills hour 19
        rt.now = lambda: datetime(2026, 12, 7, 20, 1, tzinfo=UTC)
        opts["body"] = _body(CALC + 145 * 60)
        assert await collect_margin_borrow(rt) == N
        # the same calculationTime again, now in the next tick: no duplicate rows
        assert await collect_margin_borrow(rt) == 0 and len(await _stamps(rt.store)) == 3
    finally:
        await rt.aclose()


async def test_a_repeated_calculation_time_never_duplicates_rows(tmp_path):
    s = Store(tmp_path / "x.sqlite")
    await s.init()
    try:
        assert await s.insert_margin_borrow(CALC, CALC + 60, [_row("AAA", 1, 2)]) == 1
        assert await s.insert_margin_borrow(CALC, CALC + 900, [_row("AAA", 9, 9), _row("BBB", 3, 4)]) == 1  # AAA: the first kept
        assert [(r["asset"], r["borrow"], r["fetched_ts"]) for r in await s.margin_borrow_near(CALC, 0)] == [
            ("AAA", 1.0, CALC + 60),
            ("BBB", 3.0, CALC + 900),
        ]
        assert await s.insert_margin_borrow(CALC, CALC, []) == 0
    finally:
        await s.aclose()


@pytest.mark.parametrize(
    ("opts", "why"),
    [
        ({"status": 500}, "backend_error HTTP 500"),
        ({"status": 403}, "auth HTTP 403"),
        ({"body": {"code": "100001", "message": "busy", "data": None}}, "backend_error margin statistics code 100001: busy"),
        ({"body": {**SAMPLE, "data": {**SAMPLE["data"], "coins": []}}}, "data_unavailable no usable coin row"),
        ({"body": _body(CALC + 86_400)}, "is ahead of the clock"),
    ],
)
async def test_failure_records_nothing_never_raises_and_recovers(tmp_path, caplog, opts, why):
    rt, _ = _rt(tmp_path, opts)
    try:
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_borrow(rt) == 0
        assert "not recorded (retried on the next tick)" in caplog.text and why in caplog.text
        assert await _stamps(rt.store) == []
        opts.clear()
        assert await collect_margin_borrow(rt) == N
    finally:
        await rt.aclose()


async def test_job_counts_dropped_rows_and_keeps_the_rest(tmp_path, caplog):
    body = _body()
    body["data"]["coins"][5]["totalBorrow"], body["data"]["coins"][6]["totalRepay"] = None, "abc"
    rt, _ = _rt(tmp_path, {"body": body})
    try:
        with count_bad_rows() as c, caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_borrow(rt) == N - 2
        assert c.n == 2 and "2 malformed or repeated coin row(s) dropped" in caplog.text
        rt.store, store = None, rt.store
        assert await collect_margin_borrow(rt) == 0  # no store: logged, never raises
        rt.store = store
    finally:
        await rt.aclose()


async def test_retention_is_off_by_default_and_prunes_when_set(tmp_path):
    for days, left in ((0, 2), (30, 1)):
        rt, _ = _rt(tmp_path, {}, db_path=str(tmp_path / f"r{days}.sqlite"), retention_margin_borrow_days=days)
        await rt.store.init()
        try:
            for ts in (CALC - 31 * 86_400, CALC):
                await rt.store.insert_margin_borrow(ts, ts, [_row("AAA", 1, 1)])
            await _retention_sweep(rt)
            assert len(await _stamps(rt.store)) == left
        finally:
            await rt.aclose()


def test_job_off_by_default_and_switch_allow_listed(tmp_path, monkeypatch):
    s = Settings()
    assert (s.collect_margin_borrow_enabled, s.collect_margin_borrow_seconds, s.retention_margin_borrow_days) == (False, 600, 0)
    assert all(
        allowed(f"TRADEDESK_{n}")
        for n in ("COLLECT_MARGIN_BORROW_ENABLED", "COLLECT_MARGIN_BORROW_SECONDS", "RETENTION_MARGIN_BORROW_DAYS")
    )
    monkeypatch.delenv("TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED", raising=False)
    assert Settings.from_env().collect_margin_borrow_enabled is False
    monkeypatch.setenv("TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED", "1")
    assert Settings.from_env().collect_margin_borrow_enabled is True
    jobs = lambda **kw: {j.name: j for j in build_default_scheduler(_rt(tmp_path, {}, collector_enabled=True, **kw)[0]).jobs}  # noqa: E731
    assert "margin_borrow" not in jobs()
    job = jobs(collect_margin_borrow_enabled=True)["margin_borrow"]
    assert job.period_seconds == 600 and job.fn is collect_margin_borrow


async def test_migration_48_adds_the_table_to_a_v47_store(tmp_path):
    path = tmp_path / "v47.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")
    for v in sorted(MIGRATIONS):
        if v <= 47:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute("PRAGMA user_version = 47")
    con.commit()
    con.close()
    s = Store(path)
    await s.init()
    try:
        assert await s.version() == SCHEMA_VERSION >= 48
        assert await s.insert_margin_borrow(CALC, CALC, [_row("AAA", 1, 2)]) == 1
    finally:
        await s.aclose()


# ----------------------------------------------------------------------------- tool


async def test_tool_happy_path_without_history(tmp_path):
    rt, _ = _rt(tmp_path, {})
    env = await call(build_server(rt)[0], "margin_borrow_scan")
    d = env["data"]
    assert env["ok"] and d["calculation_time"] == "2026-12-07T17:29:59+00:00" and d["age_minutes"] == 5.0
    assert d["assets_total"] == N and d["hidden_majors"] == sum(c["asset"] in HIDDEN for c in SAMPLE["data"]["coins"])
    assert [x["asset"] for x in d["rows"]] == ["STRK", "ALGO", "ZEC", "PEPE", "NEAR", "LINEA", "ARB", "TRUMP", "币安人生"]
    assert d["matched"] == d["returned"] == 9 and d["compared_with"] is None
    assert d["rows"][0] == {"asset": "STRK", "borrow_usd": 7_807_371.0, "repay_usd": 7_650_452.0, "net_usd": 156_919.0,
                            "borrow_repay_ratio": 1.021, "volume_24h_usd": 78_000_000.0, "borrow_to_volume": 0.1001}  # fmt: skip
    assert d["rows"][1]["borrow_to_volume"] is None and d["rows"][1]["volume_24h_usd"] is None  # ALGO: a NaN volume
    assert [(m["field"], m["reason"]) for m in env["missing"]] == [("previous_snapshot", "data_unavailable")]
    text = " ".join(env["warnings"])
    assert "not outstanding loans" in text and "Undocumented endpoint" in text and "not a tested signal" in text
    assert {e["provider"] for e in env["evidence"]} == {"binance_spot:web", "ccxt:binance"}


async def test_tool_filters_and_sorts(tmp_path):
    srv = build_server(_rt(tmp_path, {})[0])[0]
    top = lambda env: [x["asset"] for x in env["data"]["rows"]]  # noqa: E731
    assert top(await call(srv, "margin_borrow_scan", hide_majors=False, limit=3)) == ["USDT", "USDC", "BTC"]
    assert top(await call(srv, "margin_borrow_scan", sort_by="net", limit=2)) == ["ARB", "LINEA"]
    assert top(await call(srv, "margin_borrow_scan", sort_by="ratio", limit=2)) == ["TRUMP", "ARB"]
    assert top(await call(srv, "margin_borrow_scan", sort_by="volume_share", limit=3)) == ["LINEA", "STRK", "ALGO"]
    env = await call(srv, "margin_borrow_scan", min_borrow_usd=1e12)
    assert env["ok"] and env["data"]["matched"] == 0 and env["data"]["rows"] == []


async def test_tool_compares_with_the_stored_snapshot(tmp_path):
    opts = {"body": _body(CALC - 86_400 + 1200, scale=0.5)}  # 23 h 40 min before the live one, half of every flow
    rt, _ = _rt(tmp_path, opts)
    rt.now = lambda: NOW - timedelta(days=1) + timedelta(minutes=20)
    assert await collect_margin_borrow(rt) == N
    opts.clear()
    rt.now = lambda: NOW
    srv = build_server(rt)[0]
    env = await call(srv, "margin_borrow_scan", limit=1)
    assert env["missing"] == [] and env["data"]["compared_with"] == {
        "calculation_time": "2026-12-06T17:49:59+00:00",
        "hours_earlier": 23.67,
    }
    strk = env["data"]["rows"][0]
    assert strk["prev_borrow_usd"] == pytest.approx(7_807_371 / 2, abs=1) and strk["prev_net_usd"] == pytest.approx(156_919 / 2, abs=1)
    assert strk["borrow_change"] == 1.0
    near = await call(srv, "margin_borrow_scan", limit=1, compare_hours=4)  # nothing stored about 4 h earlier
    assert near["ok"] and near["data"]["compared_with"] is None and near["missing"][0]["field"] == "previous_snapshot"


@pytest.mark.parametrize(("status", "reason"), [(500, "backend_error"), (403, "auth"), (429, "rate_limited")])
async def test_tool_reports_a_provider_failure(tmp_path, status, reason):
    rt, _ = _rt(tmp_path, {"status": status})
    env = await call(build_server(rt)[0], "margin_borrow_scan")
    assert env["ok"] is False and env["data"] is None
    assert [(m["field"], m["provider"], m["reason"]) for m in env["missing"]] == [("margin_borrow", "binance_spot:web", reason)]


async def test_tool_answers_without_volume_store_or_fresh_data(tmp_path):
    rt, _ = _rt(tmp_path, {"body": _body(CALC - 7200)}, factory=DownEx, db_path="")
    env = await call(build_server(rt)[0], "margin_borrow_scan", sort_by="volume_share", limit=2)
    assert env["ok"] and [x["asset"] for x in env["data"]["rows"]] == ["STRK", "ALGO"]  # the order by borrow
    assert all(x["volume_24h_usd"] is None and x["borrow_to_volume"] is None for x in env["data"]["rows"])
    assert {m["field"] for m in env["missing"]} == {"volume_24h_usd", "store"}
    text = " ".join(env["warnings"])
    assert "falls back to the order by borrow" in text and "125 min old" in text


@pytest.mark.parametrize("mode", ["query_error", "not_a_database", "corrupt_row"])
async def test_tool_keeps_the_live_answer_when_the_store_is_broken(tmp_path, mode):
    """The sweeps over the store tools (test_tools_no_store.py, test_tools_corrupt_store.py) fail every provider too, so
    this tool never reaches the store there: here the live answer is fine and only the store is broken."""
    rt, _ = _rt(tmp_path, {})
    await rt.store.init()
    srv = build_server(rt)[0]
    if mode == "query_error":
        rt.store = _QueryFailingStore(rt.store)
    elif mode == "not_a_database":
        (tmp_path / "bad.sqlite").write_bytes(b"not sqlite " * 500)
        rt.store = Store(tmp_path / "bad.sqlite")
    else:
        await rt.store.insert_margin_borrow(CALC - 86_400, CALC, [_row("STRK", 1, 1), _row("ALGO", 1, 1)])
        await rt.store.conn.execute("UPDATE margin_borrow_snapshot SET borrow = 'abc' WHERE asset = 'STRK'")
        await rt.store.conn.commit()
    env = await call(srv, "margin_borrow_scan", limit=2)
    assert env["ok"] and [x["asset"] for x in env["data"]["rows"]] == ["STRK", "ALGO"]
    if mode == "corrupt_row":  # the bad row is skipped with a warning, the other one is compared
        assert env["missing"] == [] and env["data"]["rows"][0]["borrow_change"] is None and env["data"]["rows"][1]["borrow_change"] > 0
        assert any("1 stored margin_borrow_snapshot rows skipped" in w for w in env["warnings"])
    else:
        assert [(m["field"], m["reason"]) for m in env["missing"]] == [("store", "backend_error")]
        assert env["data"]["compared_with"] is None
