"""scripts/savage_daily_recon.py: Savage item 7 daily recon (item 669 of IDEA-20261102-standing-improvements).

Pure helpers on synthetic bars, the read-only file / store readers on temporary files, pagination and a provider
failure with a fake exchange, and one real sample: Binance 1m BTCUSDT spot 2027-01-01 17:54-18:18 UTC, the segment of
the 'day 19' note (#2574), whose open / close / return the script must reproduce.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import savage_daily_recon as r  # noqa: E402

from tradedesk.core.errors import ProviderError  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "binance_spot_klines_1m_btcusdt_2027-01-01T1754.json"
M = r.MINUTE_MS
T0 = int(datetime(2027, 1, 1, 12, 0, tzinfo=UTC).timestamp() * 1000)


def bar(i: int, o: float, h: float, lo: float, c: float, v: float = 1.0, d: float = 0.0) -> list[float]:
    return [T0 + i * M, o, h, lo, c, v, d]


def raw(i: int, o: float, h: float, lo: float, c: float, v: float, taker_buy: float) -> list:
    t = T0 + i * M
    return [t, str(o), str(h), str(lo), str(c), str(v), t + M - 1, "0", 1, str(taker_buy), "0", "0"]


# ---------------------------------------------------------------- arguments and time


def test_parse_utc_accepts_common_forms_and_floors_to_the_minute():
    want = int(datetime(2027, 1, 1, 17, 55, tzinfo=UTC).timestamp() * 1000)
    for s in ("2027-01-01T17:55", "2027-01-01 17:55", "2027-01-01T17:55:42Z", "2027-01-01T19:55:00+02:00"):
        assert r.parse_utc(s) == want


def test_last_closed_end_drops_the_open_minute():
    now = datetime(2027, 1, 1, 18, 19, 37, tzinfo=UTC).timestamp()
    assert r.last_closed_end(now) == int(datetime(2027, 1, 1, 18, 19, tzinfo=UTC).timestamp() * 1000)


def test_parse_levels_and_zone():
    assert r.parse_levels("49100, 45000 49000;45000") == [45000.0, 49000.0, 49100.0]
    assert r.parse_levels("# plan levels\n44000\n45_000  # zone top\n\n49147.5,50000\n") == [44000.0, 45000.0, 49147.5, 50000.0]
    assert r.parse_zone("45000-44000") == (44000.0, 45000.0)


# ---------------------------------------------------------------- market, synthetic bars


def test_parse_klines_keeps_the_window_and_derives_delta_from_taker_buys():
    rows = [raw(-1, 1, 1, 1, 1, 5, 1), raw(0, 100, 110, 95, 105, 10, 7), raw(1, 105, 106, 100, 101, 4, 1), raw(2, 1, 1, 1, 1, 1, 1)]
    bars = r.parse_klines(rows, T0, T0 + 2 * M)
    assert [b[0] for b in bars] == [T0, T0 + M]
    assert bars[0] == [T0, 100.0, 110.0, 95.0, 105.0, 10.0, 4.0]  # 2 * 7 - 10
    assert bars[1][6] == pytest.approx(-2.0)


def test_summarize_synthetic():
    bars = [bar(0, 100, 104, 99, 103, 2, 1), bar(1, 103, 108, 101, 107, 3, -2), bar(2, 107, 107, 97, 98, 5, 3)]
    s = r.summarize(bars)
    assert (s["open"], s["close"], s["n"]) == (100, 98, 3)
    assert (s["high"], s["high_ms"]) == (108, T0 + M)
    assert (s["low"], s["low_ms"]) == (97, T0 + 2 * M)
    assert s["ret"] == pytest.approx(-0.02)
    assert s["volume"] == pytest.approx(10)
    assert s["delta"] == pytest.approx(2)
    assert s["buy_share"] == pytest.approx(0.6)  # (10 + 2) / 2 / 10
    assert r.summarize([]) is None
    assert r.summarize([bar(0, 1, 1, 1, 1, 0, 0)])["buy_share"] is None


def test_windows_are_aligned_on_start_and_survive_gaps():
    bars = [bar(i, 100 + i, 101 + i, 99 + i, 100.5 + i, 1, 1) for i in (0, 1, 2, 9, 10, 11, 25)]
    ws = r.windows(bars, T0, minutes=10)
    assert [w["from_ms"] for w in ws] == [T0, T0 + 10 * M, T0 + 20 * M]
    assert [w["n"] for w in ws] == [4, 2, 1]
    assert ws[1]["open"] == 110 and ws[1]["close"] == 111.5
    assert ws[0]["volume"] == pytest.approx(4) and ws[0]["delta"] == pytest.approx(4)


def test_top_delta_picks_largest_absolute_in_time_order():
    bars = [bar(i, 1, 1, 1, 1, 10, d) for i, d in enumerate([1, -9, 2, 8, -3, 0.5])]
    assert [b[6] for b in r.top_delta(bars, k=3)] == [-9, 8, -3]


def test_level_touches_and_zone_touch():
    bars = [bar(0, 100, 102, 99, 101), bar(1, 101, 105, 100, 104), bar(2, 104, 104, 95, 96)]
    t = {x["level"]: (x["first_ms"], x["bars"]) for x in r.level_touches(bars, [90.0, 100.0, 103.0, 105.0])}
    assert t == {90.0: (None, 0), 100.0: (T0, 3), 103.0: (T0 + M, 2), 105.0: (T0 + M, 1)}
    assert r.zone_touch(bars, (90.0, 96.0)) == T0 + 2 * M
    assert r.zone_touch(bars, (80.0, 94.9)) is None
    assert r.zone_touch(bars, (105.0, 110.0)) == T0 + M  # a touch of the zone edge counts


def test_gaps_reports_leading_inner_and_trailing_runs():
    bars = [bar(i, 1, 1, 1, 1) for i in (1, 2, 5, 6)]
    assert r.gaps(bars, T0, T0 + 9 * M) == [(T0, T0 + M), (T0 + 3 * M, T0 + 5 * M), (T0 + 7 * M, T0 + 9 * M)]
    assert r.gaps([bar(i, 1, 1, 1, 1) for i in range(3)], T0, T0 + 3 * M) == []


def _quiet_state() -> dict:
    return {
        "detector": {"factors": {"written_since_start": 0}, "minutes": {"written_since_start": 0}},
        "channel": {"public_live": {"new": []}, "trades": {"new": []}, "library": {"new": []}},
        "market": {"body": {"n": 24}, "zone_touch_ms": None, "error": None},
    }


def test_new_events_no_when_nothing_happened():
    assert r.new_events(_quiet_state()) == (False, [])


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (lambda s: s["detector"]["factors"].update(written_since_start=2), "factors.csv +2 rows"),
        (lambda s: s["detector"]["minutes"].update(error="OSError: x"), "minutes.csv unreadable"),
        (lambda s: s["channel"]["public_live"].update(new=[{"post": "8898"}]), "new posts 1"),
        (lambda s: s["channel"]["trades"].update(new=[{}, {}]), "new trades 2"),
        (lambda s: s["channel"]["library"].update(new=["LIB-20270101-x.md"]), "new LIB-20270101-x.md"),
        (lambda s: s["market"].update(zone_touch_ms=T0), "zone touched 01.01 12:00"),
        (lambda s: s["market"].update(error="ccxt:binance: network"), "market data missing"),
        (lambda s: s["market"].update(body=None), "market data missing"),
    ],
)
def test_new_events_yes_reasons(patch, reason):
    s = _quiet_state()
    patch(s)
    assert r.new_events(s) == (True, [reason])


# ---------------------------------------------------------------- real sample (day 19 note, #2574)


def _fixture_bars():
    fx = json.loads(FIXTURE.read_text())
    return fx, r.parse_klines(fx["rows"], fx["start_ms"] - M, fx["end_ms"])


def test_real_sample_reproduces_the_day19_note():
    fx, bars = _fixture_bars()
    m = r.market_state(bars, fx["start_ms"], fx["end_ms"], [49000.0, 49050.0, 49180.0], r.DEFAULT_ZONE, 49182.6)
    body = m["body"]
    assert body["n"] == 24 and m["gaps"] == []
    # note: shared 17:54 bar close 49 182.6, 49 182.6 -> 49 070.5 (-0.23 %), level 49 000 not touched
    assert m["prev_bar"][4] == pytest.approx(49182.59) and abs(m["prev_close_diff"]) < 0.05
    assert round(body["open"], 1) == 49182.6 and round(body["close"], 1) == 49070.5
    assert round(m["close_to_close"], 4) == -0.0023 and round(body["ret"], 4) == -0.0023
    assert (round(body["low"], 2), body["low_ms"]) == (49044.16, fx["start_ms"] + 22 * M)  # 18:17
    assert (round(body["high"], 2), body["high_ms"]) == (49208.25, fx["start_ms"] + 6 * M)  # 18:01
    assert body["volume"] == pytest.approx(109.40725, abs=1e-6)
    assert body["delta"] == pytest.approx(2.82327, abs=1e-6)
    assert body["buy_share"] == pytest.approx(0.51290, abs=1e-5)
    touches = {x["level"]: x["first_ms"] for x in m["levels"]}
    assert touches[49000.0] is None and touches[49050.0] == fx["start_ms"] + 20 * M and touches[49180.0] == fx["start_ms"]
    assert m["zone_touch_ms"] is None
    assert [w["n"] for w in m["windows"]] == [10, 10, 4]
    assert [w["delta"] for w in m["windows"]] == pytest.approx([2.22549, 0.89711, -0.29933], abs=1e-6)
    assert [b[0] for b in m["top_delta"]] == [fx["start_ms"] + k * M for k in (1, 14, 18, 19)]


# ---------------------------------------------------------------- files (read only)


def test_csv_state_counts_rows_dated_and_written_since_start(tmp_path):
    start = int(datetime(2027, 1, 1, 17, 55, tzinfo=UTC).timestamp() * 1000)
    p = tmp_path / "factors.csv"
    p.write_text(
        "date,phase,run_kind,run_utc,run_id,price\n"
        "2026-12-31,evening,backfill,2027-01-01T13:00:35,a1,49000\n"
        "2027-01-01,open,live,2027-01-01T14:31:00,b2,\n"
        "2027-01-01,evening,live,2027-01-01T18:05:00,c3,49100\n"
    )
    s = r.csv_state(p, start)
    assert (s["rows"], s["lines"], s["dated_from_start_day"], s["written_since_start"]) == (3, 4, 2, 1)
    assert s["last"]["run_id"] == "c3" and s["new_rows"] == [
        {"date": "2027-01-01", "phase": "evening", "run_kind": "live", "run_utc": "2027-01-01T18:05:00", "run_id": "c3", "price": "49100"}
    ]
    assert "error" in r.csv_state(tmp_path / "missing.csv", start)


def test_channel_readers(tmp_path):
    start = int(datetime(2027, 1, 1, 17, 55, tzinfo=UTC).timestamp() * 1000)
    pub = tmp_path / "public-live.jsonl"
    posts = [
        {"post": "8897", "date": "2026-12-31T15:37:25+00:00", "seen": "2026-12-31T15:40:14+00:00", "text": "old"},
        {"post": "8898", "date": "2027-01-01T17:50:00+00:00", "seen": "2027-01-01T17:58:00+00:00", "text": "x" * 900, "charts": [1]},
    ]
    pub.write_text("\n".join(json.dumps(p) for p in posts) + "\n")
    s = r.public_live_state(pub, start)
    assert s["posts"] == 2 and s["last"]["post"] == "8898"
    assert [p["post"] for p in s["new"]] == ["8898"]  # seen after start, though dated before
    assert len(s["new"][0]["text"]) == r.TEXT_CHARS and s["new"][0]["charts"] == 1

    trx = tmp_path / "trades.jsonl"
    trx.write_text(
        json.dumps({"id": "a", "uploaded": "2026-12-08T14:35:00Z"})
        + "\n\n"
        + json.dumps({"id": "b", "uploaded": "2027-01-01T18:00:00Z"})
        + "\n"
    )
    t = r.trades_state(trx, start)
    assert t["rows"] == 2 and t["max_uploaded"] == "2027-01-01T18:00:00Z" and [x["id"] for x in t["new"]] == ["b"]
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n")
    assert "error" in r.trades_state(bad, start) and "error" in r.public_live_state(tmp_path / "nope", start)

    # valid JSON that is not an object (null, a list): the section is unreadable, never an AttributeError
    for body in ("null\n", json.dumps({"id": "a"}) + "\n[]\n"):
        odd = tmp_path / "odd.jsonl"
        odd.write_text(body)
        assert "ValueError" in r.trades_state(odd, start)["error"]
        assert "ValueError" in r.public_live_state(odd, start)["error"]

    calls = tmp_path / "calls.csv"
    calls.write_text("# header comment\nX-1,2026-12-01\nSAV-BTC-LONG-44500,2026-12-10\nOTHER,1\nSAV-BTC-LONG-44-45-1221,2026-12-21\n")
    c = r.sav_calls(calls)
    assert c["lines"] == [3, 5] and c["ids"] == ["SAV-BTC-LONG-44500", "SAV-BTC-LONG-44-45-1221"]

    lib = tmp_path / "library"
    lib.mkdir()
    for name, mtime in (
        ("LIB-20261231-a.md", start - 10**6),
        ("LIB-20270101-b.md", start - 10**6),
        ("LIB-20270101-c.md", start + 10**6),
        ("README.md", start + 10**6),
    ):
        (lib / name).write_text("x")
        os.utime(lib / name, (mtime / 1000, mtime / 1000))
    assert r.library_state(lib, start) == {
        "path": str(lib),
        "dated_from_start_day": ["LIB-20270101-b.md", "LIB-20270101-c.md"],
        "new": ["LIB-20270101-c.md"],
    }

    ids = tmp_path / "ids.txt"
    ids.write_text("a\nb\n")
    assert r.ids_state(ids)["lines"] == 2 and "error" in r.ids_state(tmp_path / "none.txt")


# ---------------------------------------------------------------- store (read only)


def _db(path: Path, start_ms: int) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE book_wall_event (venue, symbol, side, price, open_ms, close_ms, size_max, traded, reason)")
    con.execute("CREATE TABLE liquidations (ts, venue, symbol, side, qty, price, notional_usd)")
    walls = [
        ("bybit", "BTCUSDT", "ask", 49300.0, start_ms, start_ms + 5 * M, 250.0, 0.0, "withdrawn"),  # counted
        ("bybit", "BTCUSDT", "ask", 49300.0, start_ms, start_ms + 5 * M, 150.0, 0.0, "withdrawn"),  # too small
        ("binance", "BTCUSDT", "bid", 39000.0, start_ms, start_ms + 5 * M, 900.0, 0.0, "withdrawn"),  # out of band
        ("binance", "BTCUSDT", "bid", 45000.0, start_ms, start_ms - M, 900.0, 0.0, "traded"),  # closed before start
        ("binance", "BTCUSDT", "bid", 45000.0, start_ms, None, 900.0, 0.0, None),  # still open
    ]
    con.executemany("INSERT INTO book_wall_event VALUES (?,?,?,?,?,?,?,?,?)", walls)
    s = start_ms // 1000
    liqs = [
        (s + 10, "binanceusdm", "BTCUSDT", "sell", 1.0, 49000.0, 49000.0),
        (s + 20, "binanceusdm", "BTCUSDT", "sell", 0.5, 49100.0, 24550.0),
        (s + 30, "okx", "BTC-USDT-SWAP", "buy", 0.1, 49200.0, 4920.0),
        (s + 40, "bybit", "ETHUSDT", "sell", 10.0, 3000.0, 30000.0),  # not BTC
        (s - 5, "binanceusdm", "BTCUSDT", "sell", 9.0, 49000.0, 441000.0),  # before start
    ]
    con.executemany("INSERT INTO liquidations VALUES (?,?,?,?,?,?,?)", liqs)
    con.commit()
    con.close()


def test_db_state_filters_walls_and_aggregates_btc_liquidations(tmp_path):
    start = T0
    path = tmp_path / "td.sqlite"
    _db(path, start)
    d = r.db_state(path, start, start + 10 * M)
    assert [(w["side"], w["size_max"]) for w in d["walls"]] == [("ask", 250.0)]
    assert d["liq_by_side"] == [{"side": "buy", "n": 1, "notional_usd": 4920.0}, {"side": "sell", "n": 2, "notional_usd": 73550.0}]
    top = d["liq_by_venue"][0]
    assert (top["venue"], top["n"], top["qty"], top["price_min"], top["price_max"]) == ("binanceusdm", 2, 1.5, 49000.0, 49100.0)
    assert d["liq_biggest"][0]["notional_usd"] == 49000.0
    assert d["liq_last_ts"] == start // 1000 + 40 and d["liq_lagging"] is True  # last row before --end
    assert r.db_state(path, start, start + 40_000)["liq_lagging"] is False  # last row at --end


def test_db_queries_search_the_live_store_indexes_instead_of_scanning():
    # 02.01: full scans of liquidations (4.8 M rows) and book_wall_event (2.4 M) stalled the agents' step at MemoryHigh.
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE book_wall_event (venue, symbol, side, price, open_ms, close_ms, size_max, traded, reason)")
    con.execute("CREATE TABLE liquidations (ts, venue, symbol, side, qty, price, notional_usd)")
    con.execute("CREATE INDEX book_wall_event_close ON book_wall_event (venue, symbol, close_ms)")  # as in store/schema.py
    con.execute("CREATE INDEX liquidations_venue_ts ON liquidations (venue, ts)")
    con.execute("CREATE INDEX liquidations_symbol_ts ON liquidations (symbol, ts)")

    def plan(sql: str, n: int) -> str:
        return " | ".join(row[-1] for row in con.execute("EXPLAIN QUERY PLAN " + sql, (None,) * n))

    checks = [
        (r.SQL_WALLS, 7),
        (r.SQL_LIQ_LAST, 0),
        ("SELECT min(venue) FROM book_wall_event WHERE venue > ?", 1),
        ("SELECT min(symbol) FROM book_wall_event WHERE venue = ? AND symbol > ?", 2),
        ("SELECT min(symbol) FROM liquidations WHERE symbol > ?", 1),
        *[(sql, 3 + 2) for sql in r.liq_sql(3).values()],
    ]
    for sql, n in checks:
        p = plan(sql, n)
        assert "SCAN book_wall_event" not in p and "SCAN liquidations" not in p, (sql, p)


def test_btc_symbols_matches_like_btc_prefix(tmp_path):
    path = tmp_path / "td.sqlite"
    _db(path, T0)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO liquidations VALUES (1, 'x', 'btcusd', 'buy', 1, 1, 1)")  # LIKE was case-insensitive
    assert r.btc_symbols(con) == ["BTC-USDT-SWAP", "BTCUSDT", "btcusd"]


def test_db_state_is_read_only_and_reports_missing(tmp_path):
    path = tmp_path / "td.sqlite"
    _db(path, T0)
    before = path.read_bytes()
    r.db_state(path, T0, T0 + M)
    assert path.read_bytes() == before
    assert r.db_state(tmp_path / "none.sqlite", T0, T0 + M)["error"] == "missing"
    broken = tmp_path / "empty.sqlite"
    sqlite3.connect(broken).close()
    assert "OperationalError" in r.db_state(broken, T0, T0 + M)["error"]  # no such table: reported, no exception


# ---------------------------------------------------------------- network through the provider


class FakeEx:
    def __init__(self, rows: list, page: int = 2, fail: bool = False):
        self.rows, self.page, self.fail, self.calls = rows, page, fail, []

    async def public_get(self, ex_id, endpoint, params, ttl=0):
        self.calls.append((ex_id, endpoint, dict(params)))
        if self.fail:
            raise ProviderError("ccxt:binance", "network", "timeout")
        got = [x for x in self.rows if params["startTime"] <= x[0] <= params["endTime"]][: self.page]
        return SimpleNamespace(data=got)


async def test_fetch_bars_paginates_until_end():
    rows = [raw(i, 100, 101, 99, 100, 2, 1) for i in range(7)]
    ex = FakeEx(rows, page=3)
    bars = await r.fetch_bars(ex, T0, T0 + 5 * M)
    assert [b[0] for b in bars] == [T0 + i * M for i in range(5)]
    assert [c[2]["startTime"] for c in ex.calls] == [T0, T0 + 3 * M]
    assert all(c[:2] == ("binance", "publicGetKlines") and c[2]["endTime"] == T0 + 5 * M - 1 for c in ex.calls)


async def test_fetch_bars_stops_on_an_empty_page():
    ex = FakeEx([raw(0, 1, 1, 1, 1, 1, 1)], page=1000)
    assert len(await r.fetch_bars(ex, T0, T0 + 60 * M)) == 1
    assert len(ex.calls) == 2


async def test_fetch_market_provider_failure_returns_the_reason(monkeypatch):
    import tradedesk.server as srv

    closed = []

    async def aclose():
        closed.append(True)

    rt = SimpleNamespace(exchanges=FakeEx([], fail=True), aclose=aclose)
    monkeypatch.setattr(srv, "build_server", lambda: (None, rt))
    bars, err = await r.fetch_market(T0, T0 + M)
    assert bars == [] and err == "ccxt:binance: network timeout" and closed == [True]


class OddEx(FakeEx):
    async def public_get(self, ex_id, endpoint, params, ttl=0):
        self.calls.append((ex_id, endpoint, dict(params)))
        return SimpleNamespace(data={"code": -1, "msg": "x"})  # an error body instead of kline rows


async def test_fetch_market_non_list_klines_returns_an_error(monkeypatch):
    import tradedesk.server as srv

    with pytest.raises(ValueError, match="dict"):
        r.parse_klines({"code": -1}, T0, T0 + M)
    closed = []

    async def aclose():
        closed.append(True)

    monkeypatch.setattr(srv, "build_server", lambda: (None, SimpleNamespace(exchanges=OddEx([]), aclose=aclose)))
    bars, err = await r.fetch_market(T0, T0 + M)
    assert bars == [] and err.startswith("ValueError") and closed == [True]


async def test_fetch_market_build_server_failure_returns_an_error(monkeypatch):
    import tradedesk.server as srv

    def boom():
        raise RuntimeError("bad config")

    monkeypatch.setattr(srv, "build_server", boom)
    assert await r.fetch_market(T0, T0 + M) == ([], "RuntimeError: bad config")


class FailOnPageEx(FakeEx):
    """Serves pages normally, raises ProviderError on the call number ``fail_on`` (1-based)."""

    def __init__(self, rows: list, page: int, fail_on: int):
        super().__init__(rows, page)
        self.fail_on = fail_on

    async def public_get(self, ex_id, endpoint, params, ttl=0):
        if len(self.calls) + 1 == self.fail_on:
            self.calls.append((ex_id, endpoint, dict(params)))
            raise ProviderError("ccxt:binance", "network", "timeout")
        return await super().public_get(ex_id, endpoint, params, ttl)


def _patch_runtime(monkeypatch, ex) -> list:
    import tradedesk.server as srv

    closed: list = []

    async def aclose():
        closed.append(True)

    monkeypatch.setattr(srv, "build_server", lambda: (None, SimpleNamespace(exchanges=ex, aclose=aclose)))
    return closed


async def test_fetch_market_keeps_bars_fetched_before_a_page_2_failure(monkeypatch):
    rows = [raw(i, 100, 101, 99, 100, 2, 1) for i in range(6)]
    closed = _patch_runtime(monkeypatch, FailOnPageEx(rows, page=3, fail_on=2))
    bars, err = await r.fetch_market(T0, T0 + 6 * M)
    assert [b[0] for b in bars] == [T0 + i * M for i in range(3)]
    assert err == "ccxt:binance: network timeout" and closed == [True]


async def test_fetch_market_failure_on_page_1_returns_no_bars(monkeypatch):
    rows = [raw(i, 100, 101, 99, 100, 2, 1) for i in range(6)]
    _patch_runtime(monkeypatch, FailOnPageEx(rows, page=3, fail_on=1))
    assert await r.fetch_market(T0, T0 + 6 * M) == ([], "ccxt:binance: network timeout")


def test_new_events_yes_when_market_data_is_truncated_without_an_error():
    s = _quiet_state()
    s["market"].update(truncated="last fetched bar 01.01 12:02, then x")
    assert r.new_events(s) == (True, ["market data truncated"])
    s["market"].update(zone_touch_ms=T0)  # a touch in the fetched part does not hide the truncation
    assert r.new_events(s) == (True, ["zone touched 01.01 12:00", "market data truncated"])


def _quiet_sources(monkeypatch, tmp_path: Path, start_ms: int) -> None:
    """Every non-market source reads fine and reports nothing new (as in the quiet 'no' test)."""
    (tmp_path / "f.csv").write_text("date,run_utc\n2026-12-31,2027-01-01T13:00:35\n")
    (tmp_path / "p.jsonl").write_text(
        json.dumps({"post": "8897", "date": "2026-12-31T15:37:25+00:00", "seen": "2026-12-31T15:40:14+00:00", "text": ""}) + "\n"
    )
    (tmp_path / "t.jsonl").write_text(json.dumps({"id": "a", "uploaded": "2026-12-08T14:35:00Z"}) + "\n")
    for name, f in (("FACTORS", "f.csv"), ("MINUTES", "f.csv"), ("PUBLIC_LIVE", "p.jsonl"), ("TRADES", "t.jsonl")):
        monkeypatch.setattr(r, name, tmp_path / f)
    monkeypatch.setattr(r, "STREAM_IDS", tmp_path / "ids.txt")
    monkeypatch.setattr(r, "CALLS", tmp_path / "calls.csv")
    monkeypatch.setattr(r, "LIBRARY", tmp_path)
    db = tmp_path / "td.sqlite"
    _db(db, start_ms)
    monkeypatch.setattr(r, "DB", db)


def test_main_truncation_alone_makes_new_events_yes(monkeypatch, tmp_path, capsys):
    fx, bars = _fixture_bars()
    _quiet_sources(monkeypatch, tmp_path, fx["start_ms"])
    part = bars[:10]

    async def fake_market(start_ms, end_ms):
        return part, "ccxt:binance: network timeout"

    monkeypatch.setattr(r, "fetch_market", fake_market)
    assert r.main(["--start", "2027-01-01T17:55", "--end", "2027-01-01T18:19"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-1] == "NEW_EVENTS: yes (market data truncated)"


def test_main_prev_bar_only_is_still_market_error(monkeypatch, tmp_path, capsys):
    fx, bars = _fixture_bars()
    _point_paths(monkeypatch, tmp_path)

    async def fake_market(start_ms, end_ms):
        return bars[:1], "ccxt:binance: network timeout"  # only the shared previous bar

    monkeypatch.setattr(r, "fetch_market", fake_market)
    out = tmp_path / "recon.json"
    assert r.main(["--start", "2027-01-01T17:55", "--end", "2027-01-01T18:19", "--json-out", str(out)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert "market ERROR ccxt:binance: network timeout" in lines
    assert any(x.startswith(f"shared bar {r.ts(bars[0][0])}") for x in lines)  # the prev bar alone is still shown
    # an empty body is not a partial result: no TRUNCATED marker, the error is kept, NEW_EVENTS says "missing"
    assert not any(x.startswith("market TRUNCATED") for x in lines)
    assert lines[-1].endswith("market data missing)") and "market data truncated" not in lines[-1]
    mkt = json.loads(out.read_text())["market"]
    assert mkt["error"] == "ccxt:binance: network timeout" and "truncated" not in mkt and mkt["bars"] == []


def test_main_marks_truncation_and_keeps_new_events_yes(monkeypatch, tmp_path, capsys):
    fx, bars = _fixture_bars()
    _point_paths(monkeypatch, tmp_path)
    part = bars[:10]

    async def fake_market(start_ms, end_ms):
        return part, "ccxt:binance: network timeout"

    monkeypatch.setattr(r, "fetch_market", fake_market)
    out = tmp_path / "recon.json"
    assert r.main(["--start", "2027-01-01T17:55", "--end", "2027-01-01T18:19", "--json-out", str(out)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    trunc = [x for x in lines if x.startswith("market TRUNCATED")]
    assert len(trunc) == 1 and f"last fetched bar {r.ts(part[-1][0])}" in trunc[0] and "network timeout" in trunc[0]
    assert not any(x.startswith("market ERROR") for x in lines)
    assert any(x.startswith("gaps ") and x != "gaps none" for x in lines)
    assert lines[-1].startswith("NEW_EVENTS: yes") and "market data missing" not in lines[-1]
    assert len(json.loads(out.read_text())["market"]["bars"]) == 9  # the shared bar is not part of the body


def test_main_page_1_failure_is_still_market_missing(monkeypatch, tmp_path, capsys):
    _point_paths(monkeypatch, tmp_path)

    async def fake_market(start_ms, end_ms):
        return [], "ccxt:binance: network timeout"

    monkeypatch.setattr(r, "fetch_market", fake_market)
    assert r.main(["--start", "2027-01-01T17:55", "--end", "2027-01-01T18:19"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert "market ERROR ccxt:binance: network timeout" in lines
    assert lines[-1].startswith("NEW_EVENTS: yes") and lines[-1].endswith("market data missing)")


def _point_paths(monkeypatch, tmp_path: Path) -> None:
    for name in ("FACTORS", "MINUTES", "PUBLIC_LIVE", "TRADES", "STREAM_IDS", "CALLS"):
        monkeypatch.setattr(r, name, tmp_path / f"{name.lower()}.txt")  # missing files
    monkeypatch.setattr(r, "LIBRARY", tmp_path)
    monkeypatch.setattr(r, "DB", tmp_path / "none.sqlite")


def test_main_end_to_end_on_the_real_sample(monkeypatch, tmp_path, capsys):
    fx, bars = _fixture_bars()
    _point_paths(monkeypatch, tmp_path)
    (tmp_path / "factors.txt").write_text("date,run_utc\n2026-12-31,2027-01-01T13:00:35\n")
    monkeypatch.setattr(r, "FACTORS", tmp_path / "factors.txt")

    async def fake_market(start_ms, end_ms):
        assert (start_ms, end_ms) == (fx["start_ms"] - M, fx["end_ms"])  # the shared bar is fetched too
        return bars, None

    monkeypatch.setattr(r, "fetch_market", fake_market)
    out = tmp_path / "recon.json"
    levels = tmp_path / "levels.txt"
    levels.write_text("# test\n49000\n49050\n")
    rc = r.main(
        [
            "--start",
            "2027-01-01T17:55",
            "--end",
            "2027-01-01T18:19",
            "--levels",
            f"@{levels}",
            "--prev-close",
            "49182.6",
            "--json-out",
            str(out),
        ]
    )
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert any(x.startswith("BODY: o 49182.6@01.01 17:55") and "c 49070.5@01.01 18:18 (-0.23%)" in x for x in lines)
    assert any(x.startswith("shared bar 01.01 17:54 close 49182.59") for x in lines)
    assert "  touch 49000 - bars 0" in lines
    assert any(x.startswith("db ERROR missing") for x in lines)
    # minutes.csv and the channel files are missing in this sandbox: reported as unreadable, not silently "no"
    assert lines[-1].startswith("NEW_EVENTS: yes (minutes.csv unreadable; public_live unreadable; trades unreadable")
    state = json.loads(out.read_text())
    assert state["args"]["levels"] == [49000.0, 49050.0] and len(state["market"]["bars"]) == 24
    assert state["detector"]["factors"]["written_since_start"] == 0


def test_main_prints_new_events_when_the_runtime_cannot_be_built(monkeypatch, tmp_path, capsys):
    import tradedesk.server as srv

    _point_paths(monkeypatch, tmp_path)
    (tmp_path / "public_live.txt").write_text("null\n")  # valid JSON, not an object

    def boom():
        raise RuntimeError("bad config")

    monkeypatch.setattr(srv, "build_server", boom)
    assert r.main(["--start", "2027-01-01T17:55", "--end", "2027-01-01T18:19"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert "market ERROR RuntimeError: bad config" in lines
    assert lines[-1].startswith("NEW_EVENTS: yes (") and "public_live unreadable" in lines[-1]
    assert lines[-1].endswith("market data missing)")


def test_main_prints_no_when_everything_is_quiet(monkeypatch, tmp_path, capsys):
    fx, bars = _fixture_bars()
    start = fx["start_ms"]
    (tmp_path / "f.csv").write_text("date,run_utc\n2026-12-31,2027-01-01T13:00:35\n")
    (tmp_path / "p.jsonl").write_text(
        json.dumps({"post": "8897", "date": "2026-12-31T15:37:25+00:00", "seen": "2026-12-31T15:40:14+00:00", "text": ""}) + "\n"
    )
    (tmp_path / "t.jsonl").write_text(json.dumps({"id": "a", "uploaded": "2026-12-08T14:35:00Z"}) + "\n")
    for name, f in (("FACTORS", "f.csv"), ("MINUTES", "f.csv"), ("PUBLIC_LIVE", "p.jsonl"), ("TRADES", "t.jsonl")):
        monkeypatch.setattr(r, name, tmp_path / f)
    monkeypatch.setattr(r, "STREAM_IDS", tmp_path / "ids.txt")
    monkeypatch.setattr(r, "CALLS", tmp_path / "calls.csv")
    monkeypatch.setattr(r, "LIBRARY", tmp_path)
    db = tmp_path / "td.sqlite"
    _db(db, start)
    monkeypatch.setattr(r, "DB", db)

    async def fake_market(start_ms, end_ms):
        return bars, None

    monkeypatch.setattr(r, "fetch_market", fake_market)
    assert r.main(["--start", "2027-01-01T17:55", "--end", "2027-01-01T18:19", "--levels", "49000"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-1] == "NEW_EVENTS: no"
    assert "closed walls >= 200 BTC in 40000-56000 (segment): 1" in lines
