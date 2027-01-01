"""HIP-4 collector job `hip4` (collector/hip4.py; standing card item 660, IDEA-20261029-hip4-btc-daily-binary-vs-deribit
step 1): one row per recurring priceBinary 1d series per run on the live outcomeMeta / l2Book sample of 2026-11-26,
provider failures as `missing` without losing the row, the 05:50 UTC candle, the tables (schema 52) and the switch."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from conftest import State, make_transports, option_book, wait_until
from tradedesk.analytics.hip4 import deribit_digital
from tradedesk.analytics.options import build_chain, build_smile, group_by_expiry
from tradedesk.analytics.pm_gap import model_probability
from tradedesk.analytics.pm_threshold import digital_above
from tradedesk.collector import hip4 as hip4_job
from tradedesk.collector.hip4 import collect_hip4
from tradedesk.collector.scheduler import PeriodicJob, Scheduler, build_default_scheduler
from tradedesk.config import Settings
from tradedesk.core.ratelimit import TokenBucket
from tradedesk.features import allowed
from tradedesk.runtime import Runtime
from tradedesk.store import SCHEMA_VERSION, Store
from tradedesk.store.schema import MIGRATIONS

# live api.hyperliquid.xyz 2026-11-26 ~17:47 UTC (see `_source`): outcomeMeta with the 4 recurring binaries, the BTC Yes book
FIX = json.loads((Path(__file__).parent / "fixtures" / "hip4_outcomes_2026-11-26.json").read_text())
NOW = datetime(2026, 11, 26, 17, 47, tzinfo=UTC)
TS = int(NOW.timestamp())
EXPIRY_MS = 1_795_759_200_000  # 2026-11-27 06:00 UTC
CANDLE_0550 = 1_795_672_200_000  # 2026-11-26 05:50 UTC
SERIES = [(47948, "BTC"), (47949, "ETH"), (47950, "SOL"), (47951, "HYPE")]
# Synthetic marks (the sample holds no perp contexts); only their passage to the row is tested.
MARKS = {"BTC": "61010.0", "ETH": "1721.5", "SOL": "71.2", "HYPE": "61.3"}


def _ctx() -> list:
    names = list(MARKS)
    meta = {"universe": [{"name": n, "szDecimals": 2, "maxLeverage": 10} for n in names]}
    return [
        meta,
        [{"markPx": MARKS[n], "oraclePx": MARKS[n], "funding": "0.00001", "openInterest": "1", "prevDayPx": MARKS[n]} for n in names],
    ]


def _rt(tmp_path, *, opts: dict | None = None, **kw) -> tuple[Runtime, list, State]:
    """Fake Hyperliquid /info serving the sample (every outcome coin gets the live BTC Yes book) and the conftest Deribit
    (BTC-27NOV26 08:00 among its expiries). ``opts["down"]``: request types or coins answering HTTP 500; ``opts["meta"]``,
    ``opts["ctx"]``, ``opts["books"]`` (coin -> l2Book) and ``opts["deribit_result"]``: answers replacing the sample."""
    calls: list = []
    opts = opts if opts is not None else {}
    opts.setdefault("down", set())

    def hl(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        t = body["type"]
        key = body.get("coin") or (body.get("req") or {}).get("coin")
        calls.append((t, key))
        if t in opts["down"] or (t == "l2Book" and key in opts["down"]):
            return httpx.Response(500, text="down")
        if t == "outcomeMeta":
            return httpx.Response(200, json=opts.get("meta", FIX["outcomeMeta"]))
        if t == "l2Book":
            return httpx.Response(200, json=opts.get("books", {}).get(key, dict(FIX["l2Book_479480"], coin=key)))
        if t == "metaAndAssetCtxs":
            return httpx.Response(200, json=opts.get("ctx", _ctx()))
        if t == "candleSnapshot":
            r = body["req"]
            p = float(MARKS[r["coin"]])
            row = {"t": r["startTime"], "T": r["startTime"] + 59_999, "s": r["coin"], "i": r["interval"],
                   "o": str(p), "h": str(p * 1.001), "l": str(p * 0.999), "c": str(p), "v": "3.5", "n": 42}  # fmt: skip
            return httpx.Response(200, json=[row])
        return httpx.Response(422, text="unknown type")

    state = State()
    tr = make_transports(state)
    tr["hyperliquid"] = httpx.MockTransport(hl)
    if "deribit_result" in opts:
        tr["deribit"] = httpx.MockTransport(lambda req: httpx.Response(200, json={"jsonrpc": "2.0", "result": opts["deribit_result"]}))
    rt = Runtime(Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=str(tmp_path / "x.sqlite"), **kw), transports=tr)
    rt.now = lambda: NOW
    rt.hyperliquid.http._backoff = 0.0
    rt.deribit.http._backoff = 0.0
    rt.hyperliquid.http._limiter = TokenBucket(1_000.0, 1_000)  # the 5 req/s production limit only slows the test
    return rt, calls, state


def _expected_btc_digital() -> dict:
    """The same number computed straight from the conftest option book (BTC-27NOV26 08:00 smile)."""
    by_exp = group_by_expiry(build_chain(option_book(), NOW))
    exp = datetime(2026, 11, 27, 8, tzinfo=UTC)
    return deribit_digital(build_smile(by_exp[exp]), 60789.0, TS, EXPIRY_MS // 1000)


async def test_job_stores_both_books_mark_digital_and_the_candle(tmp_path):
    rt, calls, _ = _rt(tmp_path)
    try:
        assert await collect_hip4(rt) == 4
        rows = await rt.store.hip4_rows()
        assert [(r["outcome"], r["underlying"]) for r in rows] == SERIES and {r["ts"] for r in rows} == {TS}
        btc = rows[0]
        assert (btc["expiry_ms"], btc["target"]) == (EXPIRY_MS, 60789.0)
        # both books are requested and stored separately (the No book is not derived from the Yes one)
        assert ("l2Book", "#479480") in calls and ("l2Book", "#479481") in calls
        for side in ("yes", "no"):
            assert (btc[f"{side}_bid"], btc[f"{side}_ask"]) == (0.32195, 0.33796)
            assert btc[f"{side}_time_ms"] == 1795715212436
            assert btc[f"{side}_levels"]["bids"][0] == [0.32195, 100.0] and len(btc[f"{side}_levels"]["asks"]) == 3
            assert btc[f"{side}_bid_band_usd"] > 0 and btc[f"{side}_ask_band_usd"] > 0
        assert btc["mark"] == 61010.0 and rows[2]["mark"] == 71.2
        want = _expected_btc_digital()
        assert btc["deribit_expiry"] == "2026-11-27T08:00:00+00:00"
        assert btc["deribit_prob"] == pytest.approx(want["prob"]) and btc["deribit_iv"] == pytest.approx(want["iv"])
        assert btc["deribit_forward"] == pytest.approx(want["forward"]) and btc["deribit_covered"] == 1
        assert btc["deribit_prob_flat"] == pytest.approx(want["prob_flat"])
        assert isinstance(btc["deribit_ts"], int) and btc["deribit_ts"] > 0  # evidence.fetched_at (real clock, not pinned)
        assert btc["missing"] == {} and rows[1]["missing"] == {}
        for r in rows[2:]:  # SOL, HYPE: HIP-4 book only, the reason in missing
            assert r["deribit_prob"] is None and set(r["missing"]) == {"deribit"} and "only the BTC and ETH" in r["missing"]["deribit"]
            assert r["deribit_ts"] is None and r["deribit_prob_flat"] is None
            assert r["yes_bid"] == 0.32195
        candles = await rt.store.hip4_candles()
        assert [(c["underlying"], c["open_ms"]) for c in candles] == [(u, CANDLE_0550) for u in sorted(MARKS)]
        assert candles[0]["close"] == 61010.0 and candles[0]["trades"] == 42 and candles[0]["fetched_ts"] == TS
        # the MCP lifespan closes the clients after each connection: the next run must still work
        await rt.hyperliquid.aclose()
        await rt.deribit.http.aclose()
        rt.now = lambda: NOW + timedelta(minutes=30)
        n_candle = sum(1 for t, _ in calls if t == "candleSnapshot")
        assert await collect_hip4(rt) == 4
        assert len(await rt.store.hip4_rows()) == 8
        assert sum(1 for t, _ in calls if t == "candleSnapshot") == n_candle  # the day's candle is stored: not asked again
    finally:
        await rt.aclose()


async def test_provider_failures_go_to_missing_and_rows_are_still_written(tmp_path, caplog):
    # the ETH Yes book, the perp contexts and Deribit all fail; every series still gets its row
    rt, _, state = _rt(tmp_path, opts={"down": {"#479490", "metaAndAssetCtxs"}})
    state.deribit_status = 500
    try:
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_hip4(rt) == 4
        rows = {r["underlying"]: r for r in await rt.store.hip4_rows()}
        eth = rows["ETH"]
        assert eth["yes_bid"] is None and eth["yes_levels"] is None and "backend_error" in eth["missing"]["yes_book"]
        assert eth["no_bid"] == 0.32195  # the other side of the same series is kept
        assert rows["BTC"]["yes_bid"] == 0.32195 and "yes_book" not in rows["BTC"]["missing"]  # other series untouched
        for u in ("BTC", "ETH"):
            assert rows[u]["deribit_prob"] is None and rows[u]["missing"]["deribit"].startswith("deribit backend_error")
        assert all(r["mark"] is None and "backend_error" in r["missing"]["mark"] for r in rows.values())
        assert "hip4: partial snapshot" in caplog.text and "ETH.yes_book" in caplog.text
        assert len(await rt.store.hip4_candles()) == 4  # the candle step does not depend on the failed parts
    finally:
        await rt.aclose()


BTC_DESC = "class:priceBinary|underlying:BTC|expiry:20261127-0600|targetPrice:60789|period:1d"


def _meta(extra: list | None = None, btc_target: str | None = None) -> dict:
    """The live outcomeMeta sample plus untrusted ``extra`` entries, or with the BTC series' targetPrice replaced."""
    meta = json.loads(json.dumps(FIX["outcomeMeta"]))
    for o in meta["outcomes"]:
        if btc_target is not None and o.get("outcome") == 47948:
            o["description"] = BTC_DESC.replace("60789", btc_target)
    meta["outcomes"] += extra or []
    return meta


def _eth_yes_book(**kw) -> dict:
    return {"#479490": dict(json.loads(json.dumps(FIX["l2Book_479480"])), coin="#479490", **kw)}


async def test_stored_digital_is_the_skew_aware_pm_gap_probability(tmp_path):
    # a near-the-money target on the skewed conftest smile (the sample's 60789 is deep in the money there: both 1.0)
    rt, _, _ = _rt(tmp_path, opts={"meta": _meta(btc_target="83000")})
    try:
        assert await collect_hip4(rt) == 4
        btc = (await rt.store.hip4_rows(underlying="BTC"))[0]
        smile = build_smile(group_by_expiry(build_chain(option_book(), NOW))[datetime(2026, 11, 27, 8, tzinfo=UTC)])
        want = model_probability(smile, "above", 83000.0, TS, EXPIRY_MS // 1000)  # what polymarket_options_gap stores
        assert btc["deribit_prob"] == pytest.approx(want["prob"]) and btc["deribit_iv"] == pytest.approx(want["iv"])
        tau = (EXPIRY_MS // 1000 - TS) / (365 * 86400)
        assert btc["deribit_prob_flat"] == pytest.approx(digital_above(btc["deribit_forward"], 83000.0, want["iv"], tau))
        assert btc["deribit_prob"] - btc["deribit_prob_flat"] > 0.002  # the put skew lifts P(above): not plain N(d2)
    finally:
        await rt.aclose()


@pytest.mark.parametrize("bad", [-1, True, 2**59, 2**63, 10**30])
async def test_untrusted_outcome_ids_do_not_stop_the_run(tmp_path, bad):
    # before the fix: -1 raised ValueError in encoding() and no series was written; True became series 1 ("#10");
    # >= 2**63 raised OverflowError in executemany and lost the whole batch
    rt, calls, _ = _rt(tmp_path, opts={"meta": _meta([{"outcome": bad, "description": BTC_DESC}])})
    try:
        assert await collect_hip4(rt) == 4
        assert [(r["outcome"], r["underlying"]) for r in await rt.store.hip4_rows()] == SERIES
        assert all(k not in ("#10", "#11") for t, k in calls if t == "l2Book")
    finally:
        await rt.aclose()


@pytest.mark.parametrize("target", ["1e400", "inf"])
async def test_non_finite_target_drops_that_series_only_and_is_logged(tmp_path, caplog, target):
    # before the fix: inf passed daily_binaries and deribit_digital raised "math domain error": all 4 rows lost
    rt, _, _ = _rt(tmp_path, opts={"meta": _meta(btc_target=target)})
    try:
        with caplog.at_level(logging.INFO, logger="tradedesk.collector"):
            assert await collect_hip4(rt) == 3
        assert [r["underlying"] for r in await rt.store.hip4_rows()] == ["ETH", "SOL", "HYPE"]
        assert "skipped priceBinary 1d outcomes" in caplog.text and "47948" in caplog.text
    finally:
        await rt.aclose()


async def test_out_of_range_book_time_is_null_and_the_batch_is_kept(tmp_path):
    rt, _, _ = _rt(tmp_path, opts={"books": _eth_yes_book(time=2**63)})
    try:
        assert await collect_hip4(rt) == 4  # before the fix: OverflowError in executemany, nothing written
        rows = {r["underlying"]: r for r in await rt.store.hip4_rows()}
        assert rows["ETH"]["yes_time_ms"] is None and rows["ETH"]["yes_bid"] == 0.32195
        assert rows["ETH"]["no_time_ms"] == rows["BTC"]["yes_time_ms"] == 1795715212436
    finally:
        await rt.aclose()


async def test_infinite_price_level_is_left_out_and_json_stays_standard(tmp_path):
    book = _eth_yes_book()
    book["#479490"]["levels"][0][0]["px"] = "inf"
    rt, _, _ = _rt(tmp_path, opts={"books": book})
    try:
        assert await collect_hip4(rt) == 4
        eth = next(r for r in await rt.store.hip4_rows() if r["underlying"] == "ETH")
        assert eth["yes_bid"] == 0.32176 and eth["yes_levels"]["bids"][0] == [0.32176, 131.0]
        raw = sqlite3.connect(tmp_path / "x.sqlite").execute("SELECT yes_levels FROM hip4_snapshot WHERE outcome = 47949").fetchone()[0]
        assert "Infinity" not in raw and json.loads(raw)["bids"][0] == [0.32176, 131.0]
    finally:
        await rt.aclose()


@pytest.mark.parametrize(
    "ctx",
    [
        [{"universe": ["BTC"]}, [{}]],  # universe item not a dict: AttributeError in parse_asset_contexts
        [{"universe": [{}]}, [{}]],  # no name: KeyError
        [{"universe": [{"name": "BTC"}]}, ["x"]],  # ctx item not a dict: AttributeError
    ],
)
async def test_malformed_asset_contexts_go_to_missing(tmp_path, ctx):
    rt, _, _ = _rt(tmp_path, opts={"ctx": ctx})
    try:
        assert await collect_hip4(rt) == 4
        rows = await rt.store.hip4_rows()
        assert all(r["mark"] is None and "metaAndAssetCtxs malformed answer" in r["missing"]["mark"] for r in rows)
        assert rows[0]["yes_bid"] == 0.32195 and rows[0]["deribit_prob"] is not None  # the other parts are kept
    finally:
        await rt.aclose()


@pytest.mark.parametrize("result", [["x"], {"a": 1}])
async def test_malformed_deribit_book_goes_to_missing(tmp_path, result):
    rt, _, _ = _rt(tmp_path, opts={"deribit_result": result})
    try:
        assert await collect_hip4(rt) == 4
        rows = {r["underlying"]: r for r in await rt.store.hip4_rows()}
        for u in ("BTC", "ETH"):
            assert rows[u]["deribit_prob"] is None and rows[u]["missing"]["deribit"].startswith("deribit malformed answer")
            assert rows[u]["yes_bid"] == 0.32195 and rows[u]["mark"] is not None
    finally:
        await rt.aclose()


async def test_one_broken_series_keeps_its_row_and_the_others(tmp_path, monkeypatch):
    real = hip4_job._book

    def broken(prefix, raw, why, miss):
        if isinstance(raw, dict) and raw.get("coin") == "#479490":
            raise RuntimeError("boom")
        return real(prefix, raw, why, miss)

    monkeypatch.setattr(hip4_job, "_book", broken)
    rt, _, _ = _rt(tmp_path)
    try:
        assert await collect_hip4(rt) == 4
        rows = {r["underlying"]: r for r in await rt.store.hip4_rows()}
        assert rows["ETH"]["missing"] == {"row": "series collection failed: RuntimeError: boom"}
        assert rows["ETH"]["target"] == 1694.0 and rows["ETH"]["yes_bid"] is None
        assert rows["BTC"]["missing"] == {} and rows["SOL"]["yes_bid"] == 0.32195
    finally:
        await rt.aclose()


@pytest.mark.parametrize(("after_open_ms", "stored_open_ms"), [(149_999, CANDLE_0550 - 86_400_000), (150_000, CANDLE_0550)])
async def test_candle_is_read_only_90_s_after_its_minute_closed(tmp_path, after_open_ms, stored_open_ms):
    rt, _, _ = _rt(tmp_path)
    rt.now = lambda: datetime.fromtimestamp((CANDLE_0550 + after_open_ms) / 1000, tz=UTC)
    try:
        assert await collect_hip4(rt) == 4
        assert {c["open_ms"] for c in await rt.store.hip4_candles()} == {stored_open_ms}
    finally:
        await rt.aclose()


async def _one_scheduled_run(rt: Runtime) -> PeriodicJob:
    job = PeriodicJob(name="hip4", period_seconds=3600, fn=collect_hip4)
    sched = Scheduler(rt, [job])
    await sched.start()
    try:
        await wait_until(lambda: job.metrics.runs >= 1)
    finally:
        await sched.stop()
    return job


@pytest.mark.parametrize(
    ("opts", "reason"),
    [
        ({"down": {"outcomeMeta"}}, "hyperliquid backend_error"),
        ({"meta": ["not", "a", "dict"]}, "without an outcomes list"),
        ({"meta": {"outcomes": "x"}}, "without an outcomes list"),
    ],
)
async def test_failed_or_unusable_outcome_meta_fails_the_run_and_writes_nothing(tmp_path, opts, reason):
    rt, _, _ = _rt(tmp_path, opts=opts)
    try:
        with pytest.raises(RuntimeError, match="hip4: no current priceBinary 1d series") as e:
            await collect_hip4(rt)
        assert reason in str(e.value)
        assert await rt.store.hip4_rows() == []
        # in the scheduler that is a recorded failure (system_health shows it), not a crash of the loop
        job = await _one_scheduled_run(rt)
        assert job.metrics.failures == 1 and "no current priceBinary 1d series" in job.metrics.last_error
    finally:
        await rt.aclose()


async def test_answer_with_only_expired_series_returns_zero_and_logs_it(tmp_path, caplog):
    # the daily window between the 06:00 UTC expiry and the next listing: before item 665 a RuntimeError, i.e. a false
    # failure in system_health every day
    rt, calls, _ = _rt(tmp_path)
    rt.now = lambda: datetime(2026, 11, 27, 6, tzinfo=UTC)
    try:
        with caplog.at_level(logging.INFO, logger="tradedesk.collector"):
            assert await collect_hip4(rt) == 0
        assert "hip4: outcomeMeta lists no current priceBinary 1d series" in caplog.text
        assert await rt.store.hip4_rows() == [] and await rt.store.hip4_candles() == []
        assert [t for t, _ in calls] == ["outcomeMeta"]  # nothing else is asked
        job = await _one_scheduled_run(rt)
        assert job.metrics.failures == 0 and job.metrics.last_error is None
    finally:
        await rt.aclose()


async def test_series_on_a_non_plain_ticker_is_skipped_and_logged_at_info(tmp_path, caplog):
    # HL lists lower-case tickers such as kPEPE; _TICKER leaves them out, and the skip must be visible (review 31.12 p. 6)
    desc = BTC_DESC.replace("underlying:BTC", "underlying:kPEPE")
    rt, calls, _ = _rt(tmp_path, opts={"meta": _meta([{"outcome": 47999, "description": desc}])})
    try:
        with caplog.at_level(logging.INFO, logger="tradedesk.collector"):
            assert await collect_hip4(rt) == 4
        assert [(r["outcome"], r["underlying"]) for r in await rt.store.hip4_rows()] == SERIES
        assert ("l2Book", "#479990") not in calls
        skipped = [r for r in caplog.records if "skipped priceBinary 1d outcomes" in r.getMessage()]
        assert len(skipped) == 1 and skipped[0].levelno == logging.INFO and "47999" in skipped[0].getMessage()
    finally:
        await rt.aclose()


def _drifted_meta() -> dict:
    """The live sample with ``targetPrice`` renamed in every description: a format change that drops all series."""
    meta = json.loads(json.dumps(FIX["outcomeMeta"]))
    for o in meta["outcomes"]:
        o["description"] = o["description"].replace("targetPrice:", "strike:")
    return meta


async def test_format_drift_dropping_every_current_series_is_a_warning(tmp_path, caplog):
    # item 666: before it the skip was at info and the job silently returned 0 every day
    rt, calls, _ = _rt(tmp_path, opts={"meta": _drifted_meta()})
    try:
        with caplog.at_level(logging.INFO, logger="tradedesk.collector"):
            assert await collect_hip4(rt) == 0
        skipped = [r for r in caplog.records if "skipped priceBinary 1d outcomes" in r.getMessage()]
        assert len(skipped) == 1 and skipped[0].levelno == logging.WARNING
        assert all(str(o) in skipped[0].getMessage() for o, _ in SERIES)
        assert [t for t, _ in calls] == ["outcomeMeta"]
    finally:
        await rt.aclose()


@pytest.mark.parametrize(
    ("meta", "kept", "now_ms", "level"),
    [
        (_drifted_meta(), set(), TS * 1000, logging.WARNING),  # all current series dropped: format drift
        (FIX["outcomeMeta"], set(), EXPIRY_MS, None),  # only expired series listed: the daily window, no skip line
        (FIX["outcomeMeta"], {47949, 47950, 47951}, TS * 1000, logging.INFO),  # BTC dropped, the others kept
    ],
    ids=["drift", "only-expired", "some-kept"],
)
def test_log_skipped_level(caplog, meta, kept, now_ms, level):
    with caplog.at_level(logging.INFO, logger="tradedesk.collector"):
        hip4_job._log_skipped(meta, kept, now_ms)
    assert [r.levelno for r in caplog.records] == ([] if level is None else [level])


async def test_candle_failure_is_logged_and_retried(tmp_path, caplog):
    opts: dict = {"down": {"candleSnapshot"}}
    rt, _, _ = _rt(tmp_path, opts=opts)
    try:
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_hip4(rt) == 4
        assert await rt.store.hip4_candles() == [] and "1m candle at 1795672200000 not stored" in caplog.text
        opts["down"] = set()
        rt.now = lambda: NOW + timedelta(minutes=30)
        assert await collect_hip4(rt) == 4
        assert len(await rt.store.hip4_candles()) == 4
    finally:
        await rt.aclose()


async def test_no_store_never_raises(tmp_path):
    rt, calls, _ = _rt(tmp_path)
    try:
        rt.store = None
        assert await collect_hip4(rt) == 0 and calls == []
    finally:
        await rt.aclose()


async def test_store_is_idempotent_and_decodes_json(tmp_path):
    s = Store(tmp_path / "x.sqlite")
    await s.init()
    try:
        row = {"outcome": 47948, "underlying": "BTC", "expiry_ms": EXPIRY_MS, "target": 60789.0, "yes_bid": 0.32,
               "yes_levels": {"bids": [[0.32, 100.0]], "asks": []}, "missing": {"mark": "x"}}  # fmt: skip
        assert await s.insert_hip4_snapshot(TS, [row, {"outcome": 1, "underlying": "ETH"}]) == 1  # no expiry / target: dropped
        huge = dict(row, outcome=10**20)
        assert await s.insert_hip4_snapshot(TS + 1, [huge, dict(huge, outcome=True), dict(row, outcome=-1)]) == 0  # not a batch crash
        assert await s.insert_hip4_snapshot(TS, [dict(row, yes_bid=0.9)]) == 0  # first one kept
        got = await s.hip4_rows()
        assert len(got) == 1 and got[0]["yes_bid"] == 0.32 and got[0]["no_levels"] is None
        assert got[0]["yes_levels"] == {"bids": [[0.32, 100.0]], "asks": []} and got[0]["missing"] == {"mark": "x"}
        assert await s.hip4_rows(underlying="ETH") == []
        c = {"open_ms": CANDLE_0550, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": None, "trades": 3}
        assert not await s.hip4_candle_has("BTC", CANDLE_0550)
        assert await s.insert_hip4_candle("BTC", TS, c) == 1 and await s.insert_hip4_candle("BTC", TS + 1, c) == 0
        assert await s.hip4_candle_has("BTC", CANDLE_0550)
        assert await s.hip4_candles("BTC") == [{"underlying": "BTC", **c, "fetched_ts": TS}]
    finally:
        await s.aclose()


async def test_store_nulls_a_bad_numeric_field_and_keeps_the_batch(tmp_path):
    s = Store(tmp_path / "x.sqlite")
    await s.init()
    try:
        row = {"outcome": 1, "underlying": "BTC", "expiry_ms": EXPIRY_MS, "target": 60789.0, "yes_time_ms": 1, "yes_bid": 0.32}
        batch = [
            row,
            dict(row, outcome=2, yes_time_ms=2**63, no_time_ms=-(2**63) - 1, deribit_ts=-(2**63)),  # outside INTEGER
            dict(row, outcome=3, yes_bid=math.inf, no_ask=-math.inf, mark=math.nan),  # not finite
            dict(row, outcome=4, deribit_covered=True, yes_ask={"px": 1}, no_bid="0.5"),  # not a number
            dict(row, outcome=5, expiry_ms=2**64),  # NOT NULL column made NULL: row dropped as before
            dict(row, outcome=6, target=math.nan),
        ]
        assert await s.insert_hip4_snapshot(TS, batch) == 4
        got = {r["outcome"]: r for r in await s.hip4_rows()}
        assert sorted(got) == [1, 2, 3, 4]
        assert got[1]["yes_time_ms"] == 1 and got[1]["yes_bid"] == 0.32
        assert got[2]["yes_time_ms"] is None and got[2]["no_time_ms"] is None and got[2]["deribit_ts"] == -(2**63)
        assert got[3]["yes_bid"] is None and got[3]["no_ask"] is None and got[3]["mark"] is None
        assert got[4]["deribit_covered"] is None and got[4]["yes_ask"] is None and got[4]["no_bid"] is None
        assert all(r["target"] == 60789.0 and r["expiry_ms"] == EXPIRY_MS and r["underlying"] == "BTC" for r in got.values())
    finally:
        await s.aclose()


async def test_migration_52_adds_the_tables_to_a_v51_store(tmp_path):
    path = tmp_path / "v51.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")
    for v in sorted(MIGRATIONS):
        if v <= 51:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute("PRAGMA user_version = 51")
    con.commit()
    con.close()
    s = Store(path)
    await s.init()
    try:
        assert await s.version() == SCHEMA_VERSION >= 52
        cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(hip4_snapshot)")]
        assert cols == ["ts", "outcome", *Store.HIP4_COLUMNS]
        cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(hip4_candle)")]
        assert cols == ["underlying", "open_ms", *Store.HIP4_CANDLE_COLUMNS, "fetched_ts"]
        row = {"outcome": 47948, "underlying": "BTC", "expiry_ms": EXPIRY_MS, "target": 60789.0}
        assert await s.insert_hip4_snapshot(TS, [row]) == 1
    finally:
        await s.aclose()


def test_job_off_by_default_and_switch_allow_listed(tmp_path, monkeypatch):
    s = Settings()
    assert s.collect_hip4_enabled is False and s.collect_hip4_seconds == 1800
    assert allowed("TRADEDESK_COLLECT_HIP4_ENABLED") and allowed("TRADEDESK_COLLECT_HIP4_SECONDS")
    monkeypatch.setenv("TRADEDESK_COLLECT_HIP4_ENABLED", "1")
    assert Settings.from_env().collect_hip4_enabled is True
    off, _, _ = _rt(tmp_path, collector_enabled=True)
    on, _, _ = _rt(tmp_path, collector_enabled=True, collect_hip4_enabled=True)
    names = lambda rt: {j.name for j in build_default_scheduler(rt).jobs}  # noqa: E731
    assert "hip4" not in names(off) and "hip4" in names(on)
    job = next(j for j in build_default_scheduler(on).jobs if j.name == "hip4")
    assert job.period_seconds == 1800 and job.fn is collect_hip4
    assert "pm_gap" not in names(on)  # the pm_gap loop is a separate switch, untouched
    env = (Path(__file__).parents[1] / "deploy" / "features.env").read_text(encoding="utf-8")
    assert "\nTRADEDESK_COLLECT_HIP4_ENABLED=1\n" in env
