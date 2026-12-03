"""scripts/verify_demo_vs_placebo.py: offline parts (DB loader, pool, deltas, report) on synthetic rows."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_demo_vs_placebo as M  # noqa: E402

DAY = M.DAY_MS


def _pl(r: float | None, status: str = "ok") -> dict:
    return {"coin": "X", "1.0": {"r": r, "status": status}, "1.5": {"r": None if r is None else r - 0.05, "status": status}}


def _row(i: int, setup: str, r_demo: float, pls: list[dict], symbol: str = "AAA/USDT:USDT") -> dict:
    return {
        "link_id": f"l{i}",
        "setup": setup,
        "symbol": symbol,
        "side": "short",
        "tf": "4h",
        "signal_ts": i * DAY,
        "day": i,
        "version": "v5",
        "r_demo": r_demo,
        "status": "ok",
        "sim_signal": {"1.0": {"r": r_demo, "status": "ok"}, "1.5": {"r": r_demo - 0.05, "status": "ok"}},
        "placebo": pls,
        "placebo_ng": pls,
        "pool_n": 97,
        "pool_gold": 0,
    }


def _db(tmp_path: Path, rows: list[tuple], name: str = "w.sqlite") -> str:
    db = tmp_path / name
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE demo_trade (link_id TEXT, setup TEXT, status TEXT, signal_ts INTEGER, closed_ts INTEGER, "
        "timeframe TEXT, version TEXT, r_multiple REAL)"
    )
    con.executemany("INSERT INTO demo_trade VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    return str(db)


def test_deltas_mean_of_available_first_k_and_skip_open() -> None:
    rows = [_row(1, "S38", 1.0, [_pl(0.5), _pl(None, "gap"), _pl(-0.5, "open"), _pl(9.0)])]
    ((d, day, _),) = M.deltas(rows, 3)
    assert d == pytest.approx(1.0) and day == 1  # the 4th placebo (K = 10 only) is not used
    assert M.deltas(rows, 3, skip_open=True) == []
    assert M.deltas(rows, 4)[0][0] == pytest.approx(1.0 - 3.0)
    assert M.deltas(rows, 3, "1.5", sim=True)[0][0] == pytest.approx(0.95 - (0.45 - 0.55) / 2)
    assert M.deltas([{**rows[0], "status": "no_signal_atr"}], 3) == []


def test_pool_excludes_signal_coin_and_uses_previous_day() -> None:
    perps = [("A/USDT:USDT", ""), ("B/USDT:USDT", ""), ("C/USDT:USDT", "innovation")]
    turn = {"A/USDT:USDT": {9 * DAY: 9e6}, "B/USDT:USDT": {9 * DAY: 6e6, 10 * DAY: 1e9}, "C/USDT:USDT": {9 * DAY: 1e6}}
    assert M.pool_for(10 * DAY, perps, turn, "A/USDT:USDT") == ["B/USDT:USDT"]


def test_cochran_and_report_smoke() -> None:
    assert M.cochran({"A": [1.0, 2.0, 3.0]}) is None
    q, df, i2 = M.cochran({"A": [1.0, 2.0, 3.0], "B": [-3.0, -2.0, -1.0]})
    assert df == 1 and q > 0 and 0 <= i2 <= 1
    rows = [_row(i, "S38", (-1) ** i * 1.0, [_pl(0.1 * (i % 3)), _pl(-0.2), _pl(0.3)], f"C{i % 4}/USDT:USDT") for i in range(32)]
    rows += [_row(40 + i, "S39", 0.5, [_pl(0.0)] * 3) for i in range(3)]
    txt = "\n".join(M.report(rows, {"perps": 3}, 100 * DAY))
    assert "S38" in txt and "Вердикти" in txt and "S39 descriptive" in txt and "S40 descriptive" in txt


def test_load_trades_read_only(tmp_path: Path) -> None:
    db = tmp_path / "d.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE demo_trade (link_id TEXT, setup TEXT, status TEXT, signal_ts INTEGER, closed_ts INTEGER)")
    con.executemany(
        "INSERT INTO demo_trade VALUES (?, ?, ?, ?, ?)",
        [("a", "S38", "closed", 1, 5), ("b", "S38", "closed", 1, 50), ("c", "S39", "open", 2, None), ("d", "S3", "closed", 1, 5)],
    )
    con.commit()
    con.close()
    closed, status = M.load_trades(str(db), 10)
    assert [r["link_id"] for r in closed] == ["a"]
    assert status[("S38", "closed")] == 2 and status[("S39", "open")] == 1 and ("S3", "closed") not in status


def test_window_v2_by_signal_ts_and_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "d.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE demo_trade (link_id TEXT, setup TEXT, status TEXT, signal_ts INTEGER, closed_ts INTEGER)")
    con.executemany(
        "INSERT INTO demo_trade VALUES (?, ?, ?, ?, ?)",
        [("a", "S39", "closed", 1, 500), ("b", "S39", "missed", 2, None), ("c", "S39", "open", 20, None), ("d", "S38", "open", 1, None)],
    )
    con.commit()
    con.close()
    rows = M.window_rows(str(db), ("S39",), 10)  # closed long after the boundary still counts: selection is by signal_ts
    assert rows is not None and [r["link_id"] for r in rows] == ["a"]
    assert M.window_rows(str(db), ("S39",), 21) is None and "refused" in capsys.readouterr().out
    future = 4_102_444_800_000  # 2100-01-01 UTC
    assert M.run_v2(str(db), ("S39",), 10, tmp_path, future, tmp_path / "o") == 2  # --now-ms in the future


def test_report_v2_smoke() -> None:
    rows = [
        {**_row(i, "S39", (-1) ** i * 1.0, [_pl(0.1 * (i % 3))] * 10, f"C{i % 4}/USDT:USDT"), "closed_ts_raw": i * DAY} for i in range(32)
    ]
    txt = "\n".join(M.report_v2(rows, {"perps": 3}, 100 * DAY, "test", ("S39",)))
    assert "K main 10" in txt and "S39 ◯" in txt and "t_week" in txt and "family 1" in txt and "без одного дня" in txt
    few = [{**r, "day": r["day"] % 5} for r in rows]  # 5 day clusters: no CI, verdict ◯ by the cluster gate
    txt = "\n".join(M.report_v2(few, {"perps": 3}, 100 * DAY, "test", ("S39",)))
    assert "(< 10 днів: без CI)" in txt and "S39 ◯" in txt
    assert "listed perps at run 3; placebo pool per trade 97 … 97" in txt


def test_report_v2_single_day_leave_one_out() -> None:
    rows = [{**_row(i, "S39", 1.0, [_pl(0.0)] * 10), "day": 7, "closed_ts_raw": 7 * DAY} for i in range(31)]
    txt = "\n".join(M.report_v2(rows, {"perps": 3}, 100 * DAY, "test", ("S39",)))  # must not fail on min() of nothing
    assert "S39 без одного дня: днів 1 — рядка нема" in txt and "S39 ◯" in txt
    two = [{**r, "day": 7 + (i % 2)} for i, r in enumerate(rows)]
    assert "S39 без одного дня: Δ від +1.000 до +1.000" in "\n".join(M.report_v2(two, {"perps": 3}, 100 * DAY, "test", ("S39",)))


def test_report_v2_without_gold_row() -> None:
    rows = []
    for i in range(32):
        r = {**_row(i, "S39", 1.0, [_pl(0.0)] * 10), "closed_ts_raw": i * DAY, "placebo_ng": [_pl(1.0)] * 10}
        rows.append(r)
    rows[0] = {**rows[0], "symbol": "XAUT/USDT:USDT"}  # the gold trade leaves the row
    rows[1] = {**rows[1], "pool_gold": 1}
    rows[2] = {**rows[2], "pool_gold": 2}
    txt = M.report_v2(rows, {"perps": 3}, 100 * DAY, "test", ("S39",))
    (ln,) = [x for x in txt if "без XAUT / PAXG (угоди і пул плацебо)" in x]
    assert "n  31" in ln and "Δ +0.000" in ln  # the no-gold draw, not the main one (main Δ = +1.000)
    assert any(x.startswith(f"  {'S39':<40} n  32") and "Δ +1.000" in x for x in txt)  # the main row keeps it
    assert "S39 XAUT / PAXG: угод з такою монетою сигналу 1; угод, у пулі яких вони були (жереб без них інший) 2" in "\n".join(txt)


def test_evaluate_no_gold_draw_reuses_coins(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    calls: list[str] = []

    async def bars(fetch, sym, tf, sig, hold, now):  # noqa: ANN001, ANN202
        calls.append(sym)
        return sym, None

    monkeypatch.setattr(M, "coin_bars", bars)
    monkeypatch.setattr(M.dp, "atr_at", lambda b, s: 1.0)
    monkeypatch.setattr(M.dp, "placebo_outcome", lambda side, b, *a, **k: M.dp.PlaceboOutcome(float(len(str(b))), "ok"))
    t = {"link_id": "L1", "symbol": "SOL/USDT:USDT", "side": "short", "setup": "S39", "timeframe": "4h", "signal_ts": 10 * DAY}
    t |= {"entry": 100.0, "stop": 101.5, "target": 97.0, "r_multiple": 1.0, "status": "closed", "closed_ts": 11 * DAY}
    coins = [f"C{i:02d}/USDT:USDT" for i in range(20)]
    perps = [(c, "") for c in [*coins, "XAUT/USDT:USDT", "PAXG/USDT:USDT"]]
    turn = {c: {9 * DAY: 1e7} for c, _ in perps}
    row = asyncio.run(M.evaluate(t, perps, turn, None, 20 * DAY, (1.0,)))
    assert row["pool_n"] == 22 and row["pool_gold"] == 2
    ng = [p["coin"] for p in row["placebo_ng"]]
    assert ng == M.draw_coins("L1", coins, 10) and not any(M.dp.is_gold(c) for c in ng)
    assert [p["coin"] for p in row["placebo"]] == M.draw_coins("L1", M.pool_for(10 * DAY, perps, turn, "SOL/USDT:USDT"), 10)
    assert len(calls) == 1 + len({p["coin"] for p in row["placebo"] + row["placebo_ng"]})  # each coin fetched once
    no_gold = [(c, "") for c in coins]
    row2 = asyncio.run(M.evaluate(t, no_gold, turn, None, 20 * DAY, (1.0,)))
    assert row2["pool_gold"] == 0 and row2["placebo_ng"] == row2["placebo"]


def _trade() -> dict:
    t = {"link_id": "L1", "symbol": "SOL/USDT:USDT", "side": "short", "setup": "S39", "timeframe": "4h", "signal_ts": 10 * DAY}
    return t | {"entry": 100.0, "stop": 101.5, "target": 97.0, "r_multiple": 1.0, "status": "closed", "closed_ts": 11 * DAY}


def test_collect_splits_provider_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from tradedesk.core.envelope import Builder
    from tradedesk.core.errors import ProviderError

    coins = [f"C{i:02d}/USDT:USDT" for i in range(20)]
    perps = [(c, "") for c in [*coins, "XAUT/USDT:USDT", "PAXG/USDT:USDT"]]
    turn = {c: {9 * DAY: 1e7} for c, _ in perps}
    pool = M.pool_for(10 * DAY, perps, turn, "SOL/USDT:USDT")
    main, ng = M.draw_coins("L1", pool, 10), M.draw_coins("L1", [c for c in pool if not M.dp.is_gold(c)], 10)
    main_only, both, ng_only = sorted(set(main) - set(ng)), sorted(set(main) & set(ng)), sorted(set(ng) - set(main))
    assert main_only and both and ng_only and len(set(main)) == len(set(ng)) == 10
    # rate-limited requests: the signal coin's 4h, a main-only coin's 1h, both fetches of a coin the no-gold draw
    # reuses (counted once, under main), the 4h of a coin only the no-gold draw fetches
    bad = {("SOL/USDT:USDT", "4h"), (main_only[0], "1h"), (both[0], "4h"), (both[0], "1h"), (ng_only[0], "4h")}
    b = Builder()

    async def boom() -> None:
        raise ProviderError("ccxt:bybit", "rate_limited", "retCode 10006 Too many visits")

    async def fetch(sym: str, tf: str, since: int, until: int) -> list:
        if (sym, tf) in bad:
            assert await b.guard(f"ohlcv:bybit:{sym}:{tf}", "ccxt:bybit", boom()) is None
        return []

    class Rt:
        async def aclose(self) -> None:
            pass

    async def listing(rt: object, bb: Builder) -> list:
        bb.miss("markets:bybit", "ccxt:bybit", "rate_limited")
        return perps

    async def turnovers(*a: object) -> dict:
        return turn

    opened: list[float] = []  # the pause collect hands to open_sources (a hard-coded PAUSE_S there fails below)
    monkeypatch.setattr(M, "open_sources", lambda cache, pause_s: opened.append(pause_s) or (Rt(), b, fetch, None))
    monkeypatch.setattr(M, "crypto_perps", listing)
    monkeypatch.setattr(M, "day_turnovers", turnovers)
    monkeypatch.setattr(M.dp, "atr_at", lambda bars, s: 1.0)
    monkeypatch.setattr(M.dp, "placebo_outcome", lambda *a, **k: M.dp.PlaceboOutcome(None, "no_bar"))
    t = _trade()
    (row,), meta = asyncio.run(M.collect([t], tmp_path, 20 * DAY, (1.0,), M.day_span([t]), pause_s=0.7))
    assert row["provider_failures"] == {"signal": 1, "main": 3, "no_gold": 1, "main_slots": 2, "no_gold_slots": 2}
    sp = meta["missing_split"]
    assert meta["n_missing"] == 6 == sp["listing_turnover"] + sp["signal"] + sp["main"] + sp["no_gold"]
    assert sp == {
        "listing_turnover": 1,
        "signal": 1,
        "main": 3,
        "no_gold": 1,
        "main_slots": 2,
        "main_slots_n": 10,
        "no_gold_slots": 2,
        "no_gold_slots_n": 10,
    }
    assert opened == [0.7] and meta["pause_s"] == 0.7  # 0.7 != PAUSE_S: a dropped parameter shows
    txt = "\n".join(M.failures_lines(meta))
    assert "provider failures 6 (main draw 3, no-gold draw 1; signal coin 1, listing + daily turnover 1)" in txt
    assert "main 2 of 10, no-gold 2 of 10" in txt and "failed provider requests" in txt
    # the bookkeeping does not touch the draw or the outcomes
    plain = asyncio.run(M.evaluate(t, perps, turn, fetch, 20 * DAY, (1.0,)))
    assert {k: v for k, v in row.items() if k != "provider_failures"} == {k: v for k, v in plain.items() if k != "provider_failures"}
    assert [p["coin"] for p in row["placebo"]] == main and [p["coin"] for p in row["placebo_ng"]] == ng


def test_report_v2_failures_line_new_and_old_meta() -> None:
    rows = [
        {**_row(i, "S39", (-1) ** i * 1.0, [_pl(0.1 * (i % 3))] * 10, f"C{i % 4}/USDT:USDT"), "closed_ts_raw": i * DAY} for i in range(32)
    ]
    split = M.failure_split(rows, 0)
    assert split["main_slots_n"] == split["no_gold_slots_n"] == 320 and split["listing_turnover"] == 0  # rows without the field
    meta = {"perps": 3, "n_missing": 4, "missing_split": {**split, "main": 2, "no_gold": 2, "listing_turnover": 0}}
    new = M.report_v2(rows, meta, 100 * DAY, "t", ("S39",))
    old = M.report_v2(rows, {"perps": 3, "n_missing": 4}, 100 * DAY, "t", ("S39",))  # rows.json of 28.11
    older = M.report_v2(rows, {"perps": 3}, 100 * DAY, "t", ("S39",))
    assert "provider failures 4 (main draw 2, no-gold draw 2; signal coin 0, listing + daily turnover 0)" in new
    assert "provider failures 4 (main draw —, no-gold draw —: this run's meta has the total only) — failed provider requests" in old
    assert "provider failures — (not recorded in this run's meta)" in older
    keep = lambda txt: [x for x in txt if "provider failures" not in x and not x.startswith("  counted:") and "draw slots" not in x]  # noqa: E731
    assert keep(new) == keep(old) == keep(older)  # tables and verdicts do not depend on the failure lines


def test_paced_waits_only_between_requests_that_reach_the_venue(tmp_path: Path) -> None:
    import asyncio

    clock = [100.0]
    slept: list[float] = []
    calls: list[str] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        clock[0] += s

    async def venue(sym: str, tf: str, since: int, until: int) -> list:
        calls.append(sym)
        clock[0] += 0.05
        return [] if sym == "BAD/USDT:USDT" else [[since, 1.0, 1.0, 1.0, 1.0]]  # [] = a failed request (not cached)

    async def go(f: M.dvb.Fetch) -> None:
        await f("A/USDT:USDT", "1h", 0, 10)  # first request: no wait
        await f("A/USDT:USDT", "1h", 0, 10)  # cache hit: no request, no wait
        await f("B/USDT:USDT", "1h", 0, 10)  # waits the full pause after A ended
        clock[0] += 1.0
        await f("BAD/USDT:USDT", "1h", 0, 10)  # a second passed: no wait; the failure still counts as a request
        await f("C/USDT:USDT", "1h", 0, 10)

    asyncio.run(go(M.v12.cached(M.paced(venue, 0.25, sleep=sleep, clock=lambda: clock[0]), tmp_path / "c", "bybit")))
    assert calls == ["A/USDT:USDT", "B/USDT:USDT", "BAD/USDT:USDT", "C/USDT:USDT"]
    assert slept == [pytest.approx(0.25), pytest.approx(0.25)]
    calls.clear()
    slept.clear()
    asyncio.run(go(M.v12.cached(M.paced(venue, 0.0, sleep=sleep, clock=lambda: clock[0]), tmp_path / "c0", "bybit")))
    assert slept == [] and len(calls) == 4  # --pause-s 0: never sleeps


def test_open_sources_paces_only_uncached_venue_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ``open_sources`` wiring: cached(paced(venue)); dropping ``paced`` or swapping the order fails here."""
    import asyncio

    clock = [100.0]
    slept: list[float] = []
    calls: list[str] = []
    made: list[tuple] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        clock[0] += s

    async def venue(sym: str, tf: str, since: int, until: int) -> list:
        calls.append(sym)
        clock[0] += 0.05
        return [[since, 1.0, 1.0, 1.0, 1.0]]

    class Rt:  # no providers, no network
        def __init__(self, settings: object) -> None:
            self.settings = settings

    real_paced = M.paced
    monkeypatch.setattr(M, "Runtime", Rt)
    monkeypatch.setattr(M.dvb, "venue_fetch", lambda rt, b, ex: made.append((type(rt), ex)) or venue)
    monkeypatch.setattr(M.dvb, "bybit_day_fetch", lambda rt, b: None)
    # paced binds asyncio.sleep / time.monotonic as defaults at definition time: inject the fakes through the call
    monkeypatch.setattr(M, "paced", lambda f, p: real_paced(f, p, sleep=sleep, clock=lambda: clock[0]))
    rt, b, fetch, _ = M.open_sources(tmp_path, 0.7)  # not PAUSE_S (0.25): a hard-coded pause fails below
    assert isinstance(rt, Rt) and rt.settings.db_path == "" and made == [(Rt, "bybit")]

    async def go() -> None:
        await fetch("A/USDT:USDT", "1h", 0, 10)  # first venue request: no wait
        await fetch("A/USDT:USDT", "1h", 0, 10)  # identical: file-cache hit, no request, no wait
        await fetch("B/USDT:USDT", "1h", 0, 10)  # a new venue request: waits the pause

    asyncio.run(go())
    assert calls == ["A/USDT:USDT", "B/USDT:USDT"]
    assert slept == [pytest.approx(0.7)]


def test_main_passes_pause_s_to_collect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--pause-s`` reaches ``collect`` on every path that fetches (v1 / v2, smoke / run); the default is PAUSE_S."""
    db = _db(tmp_path, [])  # an empty temporary table: the live DB is never opened
    got: list[float] = []

    class Stop(Exception):
        pass

    async def collect(rows, cache, now, fees_k, span, pause_s=None):  # noqa: ANN001, ANN202
        assert cache == tmp_path / "c"
        got.append(pause_s)
        raise Stop  # nothing past collect runs: no network, no output files

    monkeypatch.setattr(M, "collect", collect)
    base = ["--db", db, "--cache-dir", str(tmp_path / "c"), "--out", str(tmp_path / "o")]
    v2 = ["--setups", "S39", "--signal-before", "1970-01-10T00:00"]
    for args in (
        ["--stage", "smoke", "--pause-s", "0.7"],
        ["--stage", "run", "--now-ms", "86400000", "--pause-s", "0.7"],
        ["--stage", "smoke", *v2, "--pause-s", "0.7"],
        ["--stage", "run", *v2, "--now-ms", "86400000", "--pause-s", "0.7"],
        ["--stage", "smoke", "--pause-s", "0"],
        ["--stage", "smoke"],
    ):
        with pytest.raises(Stop):
            M.main([*args, *base])
    assert got == [0.7, 0.7, 0.7, 0.7, 0.0, M.PAUSE_S]
    assert not (tmp_path / "o").exists()


def test_counts_prints_counts_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert M.hold_ms("S39", "4h") == 7 * DAY
    db = _db(
        tmp_path,
        [
            ("a", "S39", "closed", DAY, 3 * DAY, "4h", "v5", 1.5),
            ("b", "S39", "closed", 2 * DAY, 4 * DAY, "4h", None, -1.0),
            ("c", "S39", "missed", 2 * DAY, None, "4h", "v5", None),
            ("d", "S39", "open", 30 * DAY, None, "4h", "v5", None),
            ("e", "S38", "closed", DAY, 2 * DAY, "4h", "v5", 2.0),
        ],
    )
    assert M.counts(db, ("S39",), 10 * DAY) == 0
    out = capsys.readouterr().out
    assert "rows of S39: 4" in out and "earliest blocking signal 1970-01-31 00:00 UTC" in out
    assert "closed 2 (r_multiple present 2), other terminal {'missed': 1}, blocking 0" in out
    assert "signal days 2, ISO weeks 1" in out and "version {'v5': 1, 'None': 1}" in out
    assert "placebo horizon ends 1970-01-10 04:00 UTC" in out  # 01-03 00:00 + 4h + 7 d
    assert "1.5" not in out and "-1.0" not in out  # no R printed


def test_run_v2_refuses_before_last_placebo_horizon(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = _db(tmp_path, [("a", "S39", "closed", DAY, 3 * DAY, "4h", "v5", 1.0)])
    horizon = DAY + 4 * M.HOUR_MS + 7 * DAY
    assert M.dp.placebo_horizon_end([{"setup": "S39", "timeframe": "4h", "signal_ts": DAY}], M.TF_MS, M.hold_ms) == horizon
    assert M.run_v2(db, ("S39",), 10 * DAY, tmp_path, horizon - 1, tmp_path / "o") == 2
    assert "before the last placebo horizon 1970-01-09 04:00 UTC" in capsys.readouterr().out
    # without --now-ms the wall clock is used: a window whose horizon is still ahead is refused before any fetch
    far = 4_102_444_800_000  # 2100-01-01 UTC
    db2 = _db(tmp_path, [("b", "S39", "closed", far, far + DAY, "4h", "v5", 1.0)], "far.sqlite")
    args = ["--stage", "run", "--db", db2, "--setups", "S39", "--signal-before", "2100-02-01T00:00"]
    assert M.main([*args, "--cache-dir", str(tmp_path / "c"), "--out", str(tmp_path / "o2")]) == 2
    assert "before the last placebo horizon" in capsys.readouterr().out
    assert not (tmp_path / "o2").exists()
