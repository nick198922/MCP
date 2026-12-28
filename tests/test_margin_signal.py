"""Live margin-borrow scanner (card IDEA-20261227-savage-margin-shorts, item 4): the pure rule and short result
(analytics/margin_borrow.py), the table margin_signal_event, the collector job `margin_signal` and the tool
`margin_borrow_events`."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import ccxt
import pytest

from conftest import FakeEx, State, make_transports
from test_server import call
from test_tools_no_store import _QueryFailingStore
from tradedesk.analytics import collector_health as ch
from tradedesk.analytics.margin_borrow import (
    SIGNAL_DEDUP_HOURS,
    SIGNAL_MIN_NET_USD,
    SIGNAL_MIN_RATIO,
    SIGNAL_STRONG_NET_USD,
    SIGNAL_TAKER_FEE,
    bar_open_at,
    short_net_return,
    signal_events,
)
from tradedesk.collector.margin_signal import BORROW_COST_MISSING, collect_margin_signal
from tradedesk.collector.scheduler import build_default_scheduler
from tradedesk.config import Settings
from tradedesk.features import allowed
from tradedesk.runtime import Runtime
from tradedesk.server import build_server
from tradedesk.store import SCHEMA_VERSION, Store
from tradedesk.store.schema import MIGRATIONS

# Real stored snapshot of 2026-12-27 12:04:59 UTC (our margin_borrow_snapshot), trimmed from 513 assets to 15.
SAMPLE = json.loads((Path(__file__).parent / "fixtures" / "margin_borrow_snapshot_2026-12-27T1205.json").read_text(encoding="utf-8"))
TS = SAMPLE["ts"]  # 1798373099
ROWS = [{"ts": TS, **row, "fetched_ts": SAMPLE["fetched_ts"]} for row in SAMPLE["rows"]]
NOW = datetime(2026, 12, 27, 12, 13, 20, tzinfo=UTC)  # the scanner's tick after the 12:10:40 fetch
ENTRY_MS = int(datetime(2026, 12, 27, 12, 14, tzinfo=UTC).timestamp()) * 1000  # the first minute opening after the tick
DAY_MS = 86_400_000


# ----------------------------------------------------------------------------- pure functions


def test_rule_constants_are_the_authors_thresholds():
    assert (SIGNAL_MIN_RATIO, SIGNAL_MIN_NET_USD, SIGNAL_STRONG_NET_USD, SIGNAL_DEDUP_HOURS, SIGNAL_TAKER_FEE) == (
        3.0,
        100_000.0,
        500_000.0,
        24,
        0.0007,
    )


def test_signal_events_on_the_real_27_12_snapshot():
    """The card's example: GALA 7.0 +$214k, ORCA 9.6 +$123k, GPS 8.0 +$103k pass; near misses do not (NOT: ratio 3.18
    but net $84k; LTC / FET: net > $100k but ratio 2.3 / 2.5; BTC and U are hidden; EUL: nothing repaid but net $5k)."""
    ev = signal_events(ROWS, TS, {})
    assert [e["asset"] for e in ev] == ["GALA", "ORCA", "GPS"]
    got = {e["asset"]: (round(e["ratio"], 1), round(e["net_usd"] / 1000)) for e in ev}
    assert got == {"GALA": (7.0, 214), "ORCA": (9.6, 123), "GPS": (8.0, 103)}
    assert not any(e["strong"] for e in ev)
    gala = ev[0]
    assert gala["borrow_usd"] == pytest.approx(249_082.04, abs=0.01) and gala["repay_usd"] == pytest.approx(35_434.67, abs=0.01)


def test_signal_events_edges():
    def row(asset, borrow, repay):
        return {"asset": asset, "borrow_usd": borrow, "repay_usd": repay}

    rows = [
        row("AAA", 300_000.0, 100_000.0),  # ratio exactly 3, net 200k: passes
        row("BBB", 600_000.0, 0.0),  # nothing repaid: passes, ratio None, strong
        row("CCC", 199_999.0, 100_000.0),  # net 99,999: no
        row("ETH", 9e6, 1.0),  # a major: hidden
        row("USDC", 9e6, 1.0),  # a stablecoin: hidden
        row("DDD", "abc", 0.0),  # another writer's text: skipped
        row("EEE", float("nan"), 0.0),
        {"asset": None, "borrow_usd": 9e6, "repay_usd": 0.0},
    ]
    ev = signal_events(rows, TS, {})
    assert [(e["asset"], e["ratio"], e["strong"]) for e in ev] == [("BBB", None, True), ("AAA", 3.0, False)]


def test_signal_events_dedup_one_per_asset_per_24h():
    hours = SIGNAL_DEDUP_HOURS * 3600
    assert [e["asset"] for e in signal_events(ROWS, TS, {"GALA": TS - hours + 1})] == ["ORCA", "GPS"]
    assert [e["asset"] for e in signal_events(ROWS, TS, {"GALA": TS - hours})] == ["GALA", "ORCA", "GPS"]
    assert [e["asset"] for e in signal_events(ROWS, TS, {"GALA": TS, "GPS": TS + 3600})] == ["ORCA"]  # same or later


def test_short_net_return_after_fees():
    # price falls 10 %: 0.10 - 0.0007 * 1.9
    assert short_net_return(100.0, 90.0) == pytest.approx(0.1 - 0.0007 * 1.9)
    assert short_net_return(100.0, 100.0) == pytest.approx(-0.0014)  # flat: two fees
    assert short_net_return(2.0, 3.0, fee_side=0.0) == pytest.approx(-0.5)
    for bad in ((None, 1.0), (0.0, 1.0), (1.0, -1.0), (float("inf"), 1.0), ("1", 1.0), (1.0, True)):
        assert short_net_return(*bad) is None


def test_bar_open_at():
    t = ENTRY_MS
    bars = [[t - 60_000, 9.0, 9, 9, 9, 1], [t + 120_000, 0.0, 1, 1, 1, 1], [t + 180_000, 10.5, 11, 10, 10, 1]]
    assert bar_open_at(bars, t, 300_000) == (t + 180_000, 10.5)  # before the target and a zero open are skipped
    assert bar_open_at(bars, t, 180_000) is None  # outside the window
    assert bar_open_at(None, t, 60_000) is None and bar_open_at([["x", 1.0], [t, None]], t, 60_000) is None


# ----------------------------------------------------------------------------- job


class PriceEx(FakeEx):
    """Binance spot 1m bars honouring `since`: GALA and ORCA quoted (GALA falls 1 % a day), GPS has no USDT pair, BAD
    fails with a network error. Bars exist only up to the runtime's clock."""

    clock_ms = ENTRY_MS
    calls: list[tuple[str, int]] = []

    async def fetch_ohlcv(self, symbol, timeframe="1h", limit=100, since=None, params=None):
        PriceEx.calls.append((symbol, since))
        if symbol == "GPS/USDT":
            raise ccxt.BadSymbol("binance does not have market symbol GPS/USDT")
        if symbol == "BAD/USDT":
            raise ccxt.NetworkError("binance timeout")
        base = {"GALA/USDT": 0.0100, "ORCA/USDT": 1.50}[symbol]
        out = []
        t = since
        while len(out) < limit and t <= PriceEx.clock_ms:
            days = (t - ENTRY_MS) / DAY_MS
            px = base * (1 - 0.01 * days) if symbol == "GALA/USDT" else base
            out.append([t, px, px, px, px, 1.0])
            t += 60_000
        return out


def _rt(tmp_path, **kw) -> Runtime:
    kw = {"db_path": str(tmp_path / "x.sqlite"), **kw}
    rt = Runtime(
        Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0, **kw),
        transports=make_transports(State()),
        exchange_factory=PriceEx,
    )
    rt.now = lambda: NOW
    PriceEx.clock_ms = int(NOW.timestamp() * 1000)
    PriceEx.calls = []
    return rt


def _at(rt: Runtime, when: datetime) -> None:
    rt.now = lambda: when
    PriceEx.clock_ms = int(when.timestamp() * 1000)


async def _events(store: Store) -> dict[str, dict]:
    cur = await store.conn.execute("SELECT * FROM margin_signal_event ORDER BY asset")
    return {r["asset"]: dict(r) for r in await cur.fetchall()}


async def test_job_records_events_and_fills_results_after_costs(tmp_path):
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        # 3 events; no price yet: the entry is the open of the next minute (12:14), which has not begun
        assert await collect_margin_signal(rt) == 3 and PriceEx.calls == []
        _at(rt, NOW + timedelta(minutes=10))
        assert await collect_margin_signal(rt) == 3  # GALA and ORCA got their entry, GPS gave up
        assert PriceEx.calls[0] == ("GALA/USDT", ENTRY_MS)
        ev = await _events(rt.store)
        assert set(ev) == {"GALA", "ORCA", "GPS"}
        gala = ev["GALA"]
        assert (gala["snapshot_ts"], gala["entry_ts"], gala["entry_px"], gala["entry_px_ts"]) == (
            TS,
            int(NOW.timestamp()),
            0.01,
            ENTRY_MS // 1000,
        )
        assert gala["ratio"] == pytest.approx(7.03, abs=0.01) and gala["net_usd"] == pytest.approx(213_647.38, abs=0.01)
        assert gala["px_1d"] is None and gala["done"] == 0
        assert json.loads(gala["missing"]) == {"borrow_cost": BORROW_COST_MISSING}
        gps = ev["GPS"]
        assert gps["done"] == 1 and gps["entry_px"] is None
        missing = json.loads(gps["missing"])
        assert set(missing) == {"borrow_cost", "entry_px", "px_1d", "px_3d", "px_7d"}
        assert missing["entry_px"].startswith("ccxt:binance data_unavailable") and missing["px_7d"] == "no entry price"

        # 10 min later: the same snapshot, nothing due: no new event, no request
        PriceEx.calls = []
        _at(rt, NOW + timedelta(minutes=20))
        assert await collect_margin_signal(rt) == 0 and PriceEx.calls == []

        # +1 day: the 1d prices (due at 12:14); the next snapshot with the same flows is deduplicated
        await rt.store.insert_margin_borrow(TS + 3600 * 23, SAMPLE["fetched_ts"] + 3600 * 23, SAMPLE["rows"])
        _at(rt, NOW + timedelta(days=1))
        assert await collect_margin_signal(rt) == 0 and PriceEx.calls == []  # 12:13:20: the 1d minute has not begun
        _at(rt, NOW + timedelta(days=1, minutes=10))
        assert await collect_margin_signal(rt) == 2
        ev = await _events(rt.store)
        assert len(ev) == 3 and ev["GALA"]["px_1d"] == pytest.approx(0.0099)
        assert ev["GALA"]["ret_1d"] == pytest.approx(short_net_return(0.01, 0.0099)) == pytest.approx(0.01 - 0.0007 * 1.99)
        assert ev["ORCA"]["ret_1d"] == pytest.approx(-0.0014)  # flat: the two fees

        # +7 days: 3d and 7d at once, then done (no snapshot within 2 h: no detection)
        _at(rt, NOW + timedelta(days=7, minutes=1))
        assert await collect_margin_signal(rt) == 2
        ev = await _events(rt.store)
        assert ev["GALA"]["ret_7d"] == pytest.approx(short_net_return(0.01, 0.0093)) and ev["GALA"]["done"] == 1
        assert ev["ORCA"]["done"] == 1 and await rt.store.margin_signal_pending() == []
    finally:
        await rt.aclose()


async def test_job_retries_a_failure_then_gives_up_and_never_raises(tmp_path, caplog):
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        rows = [{"asset": "BAD", "borrow": 1.0, "repay": 0.0, "borrow_usd": 200_000.0, "repay_usd": 0.0}]
        await rt.store.insert_margin_borrow(TS, TS, rows)
        assert await collect_margin_signal(rt) == 1  # the event; its entry minute has not begun
        _at(rt, NOW + timedelta(minutes=10))
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_signal(rt) == 0  # the price failed and is retried
        assert "BAD/USDT price" in caplog.text and "retried on the next tick" in caplog.text
        assert (await _events(rt.store))["BAD"]["entry_px"] is None
        _at(rt, NOW + timedelta(days=2, minutes=1))
        assert await collect_margin_signal(rt) == 1  # two days after the minute: given up
        bad = (await _events(rt.store))["BAD"]
        assert bad["done"] == 1 and json.loads(bad["missing"])["entry_px"].startswith("ccxt:binance network")
    finally:
        await rt.aclose()


async def test_job_skips_a_stale_snapshot_and_runs_without_a_store(tmp_path):
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        _at(rt, datetime.fromtimestamp(TS + 2 * 3600 + 60, UTC))  # the newest snapshot is over 2 h old
        assert await collect_margin_signal(rt) == 0 and await _events(rt.store) == {}
        rt.store, store = None, rt.store
        assert await collect_margin_signal(rt) == 0
        rt.store = store
    finally:
        await rt.aclose()


async def test_job_skips_a_corrupt_row_and_keeps_the_others(tmp_path, caplog):
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        await collect_margin_signal(rt)
        await rt.store.conn.execute("UPDATE margin_signal_event SET entry_ts = 'x', missing = '[' WHERE asset = 'GALA'")
        await rt.store.conn.commit()
        _at(rt, NOW + timedelta(days=1, minutes=10))
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_signal(rt) == 2  # ORCA's entry and 1d price; GPS gave up
        assert "'GALA'" in caplog.text and "skipped" in caplog.text
        assert (await _events(rt.store))["ORCA"]["px_1d"] == 1.5
    finally:
        await rt.aclose()


@pytest.mark.parametrize("bad", ["-1e999", "1e300", "4e18", "'x'", "1798373600.5"])
async def test_job_skips_an_unusable_entry_ts_and_fills_the_others(tmp_path, caplog, bad):
    """An entry_ts no minute can be computed from (-inf / huge REAL, an integer after the clock, text, a fraction)
    sorts first or last under ORDER BY entry_ts: either way the other events still get their prices."""
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        await collect_margin_signal(rt)
        await rt.store.conn.execute(f"UPDATE margin_signal_event SET entry_ts = {bad} WHERE asset = 'GALA'")
        await rt.store.conn.commit()
        _at(rt, NOW + timedelta(days=1, minutes=10))
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_signal(rt) == 2  # ORCA's entry and 1d price; GPS gave up
        ev = await _events(rt.store)
        assert ev["ORCA"]["px_1d"] == 1.5 and ev["GPS"]["done"] == 1
        assert ev["GALA"]["entry_px"] is None and ev["GALA"]["done"] == 0
        assert "'GALA'" in caplog.text and "skipped" in caplog.text
        assert not any(s == "GALA/USDT" for s, _ in PriceEx.calls)
    finally:
        await rt.aclose()


async def test_job_text_snapshot_ts_of_an_old_event_does_not_stop_detection_or_prices(tmp_path, caplog):
    """MAX(snapshot_ts) over mixed types is the text: the dedup read must keep integer rows only, and the other events
    must still get their prices (critic's probe 2)."""
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        await collect_margin_signal(rt)
        # GALA has a later integer row and a text one: the dedup must see the integer
        await rt.store.insert_margin_signal_events(TS + 3600 * 30, TS + 3600 * 30, signal_events(ROWS, TS, {})[:1], "{}")
        await rt.store.conn.execute(
            "UPDATE margin_signal_event SET snapshot_ts = 'x' WHERE asset IN ('GPS', 'GALA') AND snapshot_ts = ?", (TS,)
        )
        await rt.store.conn.commit()
        last, bad = await rt.store.margin_signal_last_ts(TS + 3600 * 48)
        assert last == {"GALA": TS + 3600 * 30, "ORCA": TS} and bad == 2
        await rt.store.insert_margin_borrow(TS + 3600 * 48, SAMPLE["fetched_ts"] + 3600 * 48, SAMPLE["rows"])
        _at(rt, NOW + timedelta(days=2))
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            await collect_margin_signal(rt)
        assert "2 stored event(s) with a non-integer or future snapshot_ts" in caplog.text
        ev = await rt.store.margin_signal_events(0)
        new = sorted(e["asset"] for e in ev if e["snapshot_ts"] == TS + 3600 * 48)
        assert new == ["GPS", "ORCA"]  # GALA's integer event 18 h before deduplicates it
        orca = next(e for e in ev if e["asset"] == "ORCA" and e["snapshot_ts"] == TS)
        assert orca["px_1d"] == 1.5
    finally:
        await rt.aclose()


async def test_future_snapshot_ts_is_left_out_of_the_dedup(tmp_path, caplog):
    """An integer snapshot_ts after the clock (only hand-written SQL makes one) must not silence the coin for 24 h:
    it counts in `bad`, an earlier valid row of the same asset still dedups, a coin with only a future row fires."""
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        await collect_margin_signal(rt)
        future = TS + 86_400 * 365
        await rt.store.insert_margin_signal_events(future, future, signal_events(ROWS, TS, {})[:1], "{}")  # GALA
        later = TS + 3600 * 10
        last, bad = await rt.store.margin_signal_last_ts(later)
        assert last == {"GALA": TS, "ORCA": TS, "GPS": TS} and bad == 1
        # GPS keeps only a future row: nothing valid dedups it any more
        await rt.store.conn.execute("UPDATE margin_signal_event SET snapshot_ts = ? WHERE asset = 'GPS'", (future + 1,))
        await rt.store.conn.commit()
        assert await rt.store.margin_signal_last_ts(later) == ({"GALA": TS, "ORCA": TS}, 2)
        await rt.store.insert_margin_borrow(later, SAMPLE["fetched_ts"] + 3600 * 10, SAMPLE["rows"])
        _at(rt, NOW + timedelta(hours=10))
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            await collect_margin_signal(rt)
        assert "2 stored event(s) with a non-integer or future snapshot_ts" in caplog.text
        new = sorted(e["asset"] for e in await rt.store.margin_signal_events(0) if e["snapshot_ts"] == later)
        assert new == ["GPS"]  # GALA and ORCA: their valid events 10 h before deduplicate them
    finally:
        await rt.aclose()


async def test_job_detection_failure_does_not_stop_the_prices(tmp_path, caplog, monkeypatch):
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
        await collect_margin_signal(rt)

        async def broken(now_ts: int) -> None:
            raise sqlite3.DatabaseError("database disk image is malformed")

        monkeypatch.setattr(rt.store, "margin_signal_last_ts", broken)
        await rt.store.insert_margin_borrow(TS + 3600, SAMPLE["fetched_ts"] + 3600, SAMPLE["rows"])
        _at(rt, NOW + timedelta(minutes=10))
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_signal(rt) == 3  # the three entries (GPS given up)
        assert "detection failed" in caplog.text and "DatabaseError" in caplog.text
    finally:
        await rt.aclose()


async def test_entry_is_never_before_the_decision_and_a_future_snapshot_opens_nothing(tmp_path, caplog):
    rt = _rt(tmp_path)
    await rt.store.init()
    try:
        # entry_ts is whole seconds (the decision may be up to 1 s later): even a tick exactly on a minute enters at the
        # NEXT minute's open, so the entry bar always opens after the decision
        for second in (0, 59):
            await rt.store.conn.execute("DELETE FROM margin_signal_event")
            await rt.store.conn.commit()
            await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
            tick = datetime(2026, 12, 27, 12, 13, second, tzinfo=UTC)
            _at(rt, tick)
            await collect_margin_signal(rt)
            _at(rt, tick + timedelta(minutes=10))
            await collect_margin_signal(rt)
            ev = await _events(rt.store)
            want = int(datetime(2026, 12, 27, 12, 14, tzinfo=UTC).timestamp())
            for e in ev.values():
                if e["entry_px"] is not None:
                    assert e["entry_px_ts"] > e["entry_ts"] and e["entry_px_ts"] == want
            assert ev["GALA"]["entry_px"] is not None

        # a newest snapshot after the clock (skew, another writer) opens no event: its entry would precede the data
        await rt.store.conn.execute("DELETE FROM margin_signal_event")
        await rt.store.conn.execute("DELETE FROM margin_borrow_snapshot")
        await rt.store.conn.commit()
        _at(rt, NOW)
        await rt.store.insert_margin_borrow(int(NOW.timestamp()) + 3000, SAMPLE["fetched_ts"], SAMPLE["rows"])
        with caplog.at_level(logging.WARNING, logger="tradedesk.collector"):
            assert await collect_margin_signal(rt) == 0
        assert await _events(rt.store) == {} and "after the clock" in caplog.text
    finally:
        await rt.aclose()


def test_job_off_by_default_switch_allow_listed_and_health_says_why(tmp_path, monkeypatch):
    s = Settings()
    assert (s.collect_margin_signal_enabled, s.collect_margin_signal_seconds) == (False, 600)
    assert allowed("TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED") and allowed("TRADEDESK_COLLECT_MARGIN_SIGNAL_SECONDS")
    monkeypatch.setenv("TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED", "1")
    assert Settings.from_env().collect_margin_signal_enabled is True
    jobs = lambda **kw: {j.name: j for j in build_default_scheduler(_rt(tmp_path, collector_enabled=True, **kw)).jobs}  # noqa: E731
    assert "margin_signal" not in jobs()
    job = jobs(collect_margin_signal_enabled=True)["margin_signal"]
    assert job.period_seconds == 600 and job.fn is collect_margin_signal
    assert "event-driven" in ch.NOT_CHECKED["TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED"]


async def test_migration_49_adds_the_table_to_a_v48_store(tmp_path):
    path = tmp_path / "v48.sqlite"
    con = sqlite3.connect(path)
    for v in sorted(MIGRATIONS):
        if v <= 48:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute("PRAGMA user_version = 48")
    con.commit()
    con.close()
    s = Store(path)
    await s.init()
    try:
        assert await s.version() == SCHEMA_VERSION >= 49
        ev = signal_events(ROWS, TS, {})
        assert await s.insert_margin_signal_events(TS, TS + 600, ev, "{}") == 3
        assert await s.insert_margin_signal_events(TS, TS + 1200, ev, "{}") == 0  # idempotent per (asset, snapshot_ts)
        assert await s.margin_signal_last_ts(TS + 600) == ({"GALA": TS, "ORCA": TS, "GPS": TS}, 0)
    finally:
        await s.aclose()


# ----------------------------------------------------------------------------- tool


async def test_tool_happy_path(tmp_path):
    rt = _rt(tmp_path)
    await rt.store.init()
    await rt.store.insert_margin_borrow(TS, SAMPLE["fetched_ts"], SAMPLE["rows"])
    await collect_margin_signal(rt)
    _at(rt, NOW + timedelta(days=1, minutes=5))
    await collect_margin_signal(rt)
    srv = build_server(rt)[0]
    env = await call(srv, "margin_borrow_events")
    d = env["data"]
    assert env["ok"] and env["missing"] == [] and d["matched"] == d["returned"] == 3
    assert [e["asset"] for e in d["events"]] == ["GALA", "ORCA", "GPS"]
    gala = d["events"][0]
    assert gala == {
        "asset": "GALA",
        "snapshot_time": "2026-12-27T12:04:59+00:00",
        "entry_time": "2026-12-27T12:13:20+00:00",
        "borrow_usd": 249_082.0,
        "repay_usd": 35_435.0,
        "net_usd": 213_647.0,
        "borrow_repay_ratio": 7.029,
        "strong": False,
        "entry_px": 0.01,
        "px_1d": pytest.approx(0.0099),
        "px_3d": None,
        "px_7d": None,
        "ret_1d": 0.0086,
        "ret_3d": None,
        "ret_7d": None,
        "done": False,
        "missing": {"borrow_cost": BORROW_COST_MISSING},
    }
    assert d["summary"] == {
        "1d": {"n": 2, "mean_ret": 0.0036, "n_given_up": 0},
        "3d": {"n": 0, "mean_ret": None, "n_given_up": 0},
        "7d": {"n": 0, "mean_ret": None, "n_given_up": 0},
    }
    assert d["rule"]["min_net_usd"] == 100_000.0
    text = " ".join(env["warnings"])
    assert "not a tested signal" in text and "borrow interest is not included" in text and "given up" not in text
    one = await call(srv, "margin_borrow_events", asset=" orca ", limit=1)
    assert [e["asset"] for e in one["data"]["events"]] == ["ORCA"]
    strong = await call(srv, "margin_borrow_events", strong_only=True)
    assert strong["ok"] and strong["data"]["events"] == [] and any("No scanner event" in w for w in strong["warnings"])
    await rt.aclose()


async def test_tool_counts_given_up_exits_apart_from_the_mean(tmp_path):
    """An exit given up after an entry (delisting, halt) is out of mean_ret and counted in n_given_up; an event that never
    had an entry (no USDT pair) is not a trade and is not counted."""
    rt = _rt(tmp_path)
    await rt.store.init()
    await rt.store.insert_margin_signal_events(TS, int(NOW.timestamp()), signal_events(ROWS, TS, {}), "{}")
    entry = ENTRY_MS // 1000
    gone = json.dumps({"px_3d": "no Binance ORCA/USDT 1m bar opened within 5 min after the minute"})
    for asset, values, missing in (
        ("GALA", {"entry_px": 0.01, "entry_px_ts": entry, "px_1d": 0.0099, "ret_1d": 0.0086, "px_3d": 0.0097, "ret_3d": 0.0286}, "{}"),
        ("ORCA", {"entry_px": 1.5, "entry_px_ts": entry, "px_1d": 1.5, "ret_1d": -0.0014}, gone),
        ("GPS", {}, json.dumps({"entry_px": "no pair", "px_1d": "no entry price", "px_3d": "no entry price", "px_7d": "no entry price"})),
    ):
        await rt.store.update_margin_signal(asset, TS, values, missing, False)
    env = await call(build_server(rt)[0], "margin_borrow_events")
    s = env["data"]["summary"]
    assert s["3d"] == {"n": 1, "mean_ret": 0.0286, "n_given_up": 1} and s["1d"]["n_given_up"] == s["7d"]["n_given_up"] == 0
    given_up = [w for w in env["warnings"] if "given up" in w]
    assert len(given_up) == 1 and "3d: 1" in given_up[0] and "left out of mean_ret" in given_up[0]
    await rt.aclose()


@pytest.mark.parametrize("mode", ["off", "query_error", "corrupt_row"])
async def test_tool_store_failure_goes_to_missing(tmp_path, mode):
    rt = _rt(tmp_path, db_path="" if mode == "off" else str(tmp_path / "x.sqlite"))
    if mode != "off":
        await rt.store.init()
        await rt.store.insert_margin_signal_events(TS, int(NOW.timestamp()), signal_events(ROWS, TS, {}), "{}")
    srv = build_server(rt)[0]
    if mode == "query_error":
        rt.store = _QueryFailingStore(rt.store)
    elif mode == "corrupt_row":
        await rt.store.conn.execute("UPDATE margin_signal_event SET net_usd = 'abc' WHERE asset = 'GALA'")
        await rt.store.conn.commit()
    env = await call(srv, "margin_borrow_events")
    if mode == "corrupt_row":
        assert env["ok"] and [e["asset"] for e in env["data"]["events"]] == ["ORCA", "GPS"]
        assert any("1 stored margin_signal_event rows skipped" in w for w in env["warnings"])
    else:
        assert env["ok"] is False and env["data"] is None
        reason = "config" if mode == "off" else "backend_error"
        assert [(m["field"], m["reason"]) for m in env["missing"]] == [("store", reason)]
    await rt.aclose()
