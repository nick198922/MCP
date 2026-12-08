"""scripts/coinglass_pull.py on a fake CoinGlass: paging, time units, resume, failures. The answers follow the examples in
the official reference (github.com/coinglass-official/coinglass-api-skills, 2026-12-08); no live sample exists yet."""

from __future__ import annotations

import asyncio
import gzip
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import coinglass_pull as cg  # noqa: E402

from tradedesk.core.errors import ProviderError  # noqa: E402

DAY = cg.DAY_MS
NOW = 1_796_688_000_000 + DAY // 2  # the middle of a UTC day
TODAY = NOW - DAY // 2
DEPTH = cg.Series("depth", "/api/spot/orderbook/aggregated-ask-bids-history", {"symbol": "BTC"}, "1d")


def run(handler, coro):
    async def go():
        http = cg.client("k3y" * 8, transport=httpx.MockTransport(handler), rate=1e6, burst=1000, retries=0)
        try:
            return await coro(http)
        finally:
            await http.aclose()

    return asyncio.run(go())


def daily(n_days: int, calls: list, *, seconds: bool = False, honour_window: bool = True):
    times = [TODAY - i * DAY for i in range(n_days)][::-1]

    def handler(req: httpx.Request) -> httpx.Response:
        q = req.url.params
        calls.append(q)
        lo, hi = int(q["start_time"]), int(q["end_time"])
        got = [t for t in times if not honour_window or lo <= t <= hi][-int(q["limit"]) :]
        return httpx.Response(200, json={"code": "0", "data": [{"time": t // 1000 if seconds else t, "v": t} for t in got]})

    return handler


@pytest.mark.parametrize("seconds", [False, True])
def test_pages_back_to_the_start_and_drops_the_open_bar(seconds):
    calls: list = []
    rows = run(daily(1500, calls, seconds=seconds), lambda h: cg.fetch_series(h, DEPTH, NOW))
    assert [r["time"] for r in rows] == [TODAY - i * DAY for i in range(1499, 0, -1)]  # today's bar is not closed
    assert len(calls) == 3  # two pages with rows and one empty


def test_server_that_ignores_the_window_does_not_loop():
    calls: list = []
    rows = run(daily(1000, calls, honour_window=False), lambda h: cg.fetch_series(h, DEPTH, NOW))
    assert len(rows) == 999 and len(calls) == 2


def test_depth_is_one_request_for_the_whole_history():
    # Live 2026-12-08: a depth window that ends long ago gets "time error", one that ends now returns everything.
    calls: list = []
    times = [TODAY - i * DAY for i in range(2100)][::-1]

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.params)
        if int(req.url.params["end_time"]) < NOW - 700 * DAY:
            return httpx.Response(200, json={"code": "400", "msg": "time error"})
        return httpx.Response(200, json={"code": "0", "data": [{"time": t} for t in times]})

    s = next(s for s in cg.fixed_series() if s.name == "depth_futures_all_BTC_r1_1d")
    rows = run(handler, lambda h: cg.fetch_series(h, s, NOW))
    assert len(rows) == 2099 and len(calls) == 1 and int(calls[0]["start_time"]) == cg.FLOOR_MS
    with pytest.raises(ProviderError):  # paged, the same endpoint fails aloud instead of losing the older part
        run(handler, lambda h: cg.fetch_series(h, cg.Series("d", s.path, {}, "1d"), NOW))


def test_intraday_stays_inside_the_plan_history():
    calls: list = []
    s = cg.Series("d", DEPTH.path, {}, "4h")
    run(daily(400, calls), lambda h: cg.fetch_series(h, s, NOW))
    assert min(int(q["start_time"]) for q in calls) == NOW - 180 * DAY


def test_pull_saves_resumes_and_lists_failures(tmp_path):
    calls: list = []
    ok = daily(5, calls)

    def handler(req: httpx.Request) -> httpx.Response:
        if "premium" in req.url.path:
            return httpx.Response(200, json={"code": "401", "msg": "Upgrade plan"})
        return ok(req)

    series = [cg.Series("premium", "/api/coinbase-premium-index", {}, "1d"), DEPTH]
    saved, failed = run(handler, lambda h: cg.pull(h, series, tmp_path, NOW))
    assert saved == 1 and len(failed) == 1 and "provider_tier" in failed[0]
    with gzip.open(tmp_path / "depth.json.gz", "rt") as f:
        assert len(json.load(f)["rows"]) == 4
    assert not (tmp_path / "premium.json.gz").exists()
    n = len(calls)
    assert run(handler, lambda h: cg.pull(h, series, tmp_path, NOW))[0] == 0
    assert len(calls) == n  # the saved series is not requested again


def test_refused_key_stops_the_run_and_is_not_shown(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "401", "msg": f"bad key {req.headers['CG-API-KEY']}"})

    with pytest.raises(ProviderError) as e:
        run(handler, lambda h: cg.pull(h, [DEPTH], tmp_path, NOW))
    assert e.value.reason == "auth" and "k3y" not in str(e.value.detail)


def test_body_check_reads_the_live_invalid_key_answer():
    # Real answer of /api/user/account/subscription to a wrong key, 2026-12-08.
    assert cg.body_check({"code": "400", "msg": "Invalid API key provided"})[0] == "auth"
    assert cg.body_check({"code": "400", "msg": "bad symbol"})[0] == "backend_error"
    assert cg.body_check({"code": "0", "data": []}) is None


def test_unexpected_answer_is_a_failure_not_a_crash(tmp_path):
    handler = lambda req: httpx.Response(200, json={"code": "0", "data": [{"t": 1}]})  # noqa: E731
    saved, failed = run(handler, lambda h: cg.pull(h, [DEPTH], tmp_path, NOW))
    assert saved == 0 and "KeyError" in failed[0]


def test_borrow_coins_are_safe_file_names_and_series_are_unique():
    pairs = {"Binance": [{"base_asset": a} for a in ("BTC", "BTC", "1INCH", "../x", "币安", None)], "OKX": [{"base_asset": "ETH"}]}
    names = [s.name for s in cg.borrow_series(pairs)]
    assert names == [f"borrow_binance_{c}_{i}" for i in ("1d", "4h") for c in ("1INCH", "BTC")]
    assert cg.borrow_series(None) == []
    fixed = [s.name for s in cg.fixed_series()]
    assert len(fixed) == len(set(fixed))


def test_key_file_is_private(tmp_path, monkeypatch):
    monkeypatch.setattr(cg, "ENV_FILE", tmp_path / "c" / "coinglass.env")
    monkeypatch.delenv(cg.KEY_NAME, raising=False)
    assert cg.load_key() is None
    cg.store_key("abc123")
    assert cg.load_key() == "abc123" and cg.ENV_FILE.stat().st_mode & 0o777 == 0o600
