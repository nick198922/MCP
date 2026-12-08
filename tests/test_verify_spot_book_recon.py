"""scripts/verify_spot_book_recon.py (IDEA-20261208-spot-book-history, item 2): the updates-only warm book, the
true-vs-warm minute samples, the depth and wall joins with the collector and the warm-up curve, on hand-computed books;
the fold command on the real-shaped vendor fixture (tests/test_cryptohftdata.py) and on a 404."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow  # noqa: F401  (dev extra: the fold reads Parquet)
import pytest

from tradedesk.analytics.spot_book_history import USD_KEYS, Event
from tradedesk.config import Settings
from tradedesk.runtime import Runtime

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_spot_book_recon as vr  # noqa: E402

T0 = 1_796_652_000_000_000_000  # 2026-12-07 14:00 UTC in ns
S = 1_000_000_000
FIXTURE = Path(__file__).parent / "fixtures" / "cryptohftdata_binance_spot_BTCUSDT_2026-12-07T14_head40_2026-12-08.parquet"
BIDS = [(99.9, 2.0), (99.6, 1.0), (99.1, 4.0), (98.5, 3.0), (90.0, 5.0)]
ASKS = [(100.1, 1.0), (100.4, 2.0), (100.9, 5.0), (101.9, 6.0), (110.0, 4.0)]


def snap(ts: int, last_id: int, bids: list, asks: list) -> list[tuple]:
    return [(ts, "snapshot", None, last_id, last_id, "bid", p, q) for p, q in bids] + [
        (ts, "snapshot", None, last_id, last_id, "ask", p, q) for p, q in asks
    ]


def upd(ts: int, first: int, final: int, bids: list = (), asks: list = ()) -> list[tuple]:
    return [(ts, "update", first, final, None, "bid", p, q) for p, q in bids] + [
        (ts, "update", first, final, None, "ask", p, q) for p, q in asks
    ]


def test_warm_book_ignores_snapshots_and_restarts_on_a_gap():
    w = vr.WarmBook()
    w.on(Event("snapshot", T0, None, 100, 100, bids=[(99.0, 1.0)], asks=[(101.0, 1.0)]))
    assert not w.ready and w.since_ms is None
    w.on(Event("update", T0 + S, 101, 101, None, bids=[(99.5, 2.0)], asks=[(100.5, 1.0)]))
    w.on(Event("update", T0 + 2 * S, 102, 103, None, bids=[(99.5, 0.0), (99.4, 3.0)]))
    assert w.bids == {99.4: 3.0} and w.asks == {100.5: 1.0} and w.since_ms == T0 // 10**6 + 1000
    w.on(Event("update", T0 + 3 * S, 107, 107, None, asks=[(100.7, 4.0)]))  # 104..106 lost
    assert w.gaps == [{"ms": T0 // 10**6 + 3000, "after_u": 103, "next_U": 107, "ids": 3}]
    assert w.bids == {} and w.asks == {100.7: 4.0} and w.since_ms == T0 // 10**6 + 3000


def test_day_replay_samples_true_and_warm_depth_at_the_true_mid():
    day = vr.DayReplay("BTCUSDT")
    res = day.feed(
        snap(T0, 100, BIDS, ASKS)
        + upd(T0 + 30 * S, 101, 101, bids=[(99.9, 1.0)], asks=[(100.4, 3.0)])
        + upd(T0 + 61 * S, 102, 102, bids=[(99.6, 2.0)])
    )
    assert res["snapshots_ms"] == [T0 // 10**6] and res["gaps"] == []
    # minute 0: the warm book is still empty at its first event; minute 1: one sample
    assert len(res["warm"]) == 1
    s = dict(zip(vr.WARM_FIELDS, res["warm"][0], strict=True))
    assert s["ts"] == T0 // S + 60 and s["warm_s"] == 31 and s["mid"] == 100.0
    true = {
        k: s[f"true_{k}"]
        for k in ("bid_usd_025", "bid_usd_05", "bid_usd_1", "bid_usd_2", "ask_usd_025", "ask_usd_05", "ask_usd_1", "ask_usd_2")
    }
    assert true == pytest.approx(
        {
            "bid_usd_025": 99.9,
            "bid_usd_05": 299.1,
            "bid_usd_1": 695.5,
            "bid_usd_2": 991.0,
            "ask_usd_025": 100.1,
            "ask_usd_05": 401.3,
            "ask_usd_1": 905.8,
            "ask_usd_2": 1517.2,
        }  # fmt: skip
    )
    warm = {k: s[f"warm_{k}"] for k in true}
    assert warm == pytest.approx(
        {
            "bid_usd_025": 99.9,
            "bid_usd_05": 299.1,
            "bid_usd_1": 299.1,
            "bid_usd_2": 299.1,
            "ask_usd_025": 0.0,
            "ask_usd_05": 301.2,
            "ask_usd_1": 301.2,
            "ask_usd_2": 301.2,
        }  # fmt: skip
    )
    # the true book is the fold's: its minute row at the same event has the same USD depth
    row = res["rows"][1]
    assert {k: row[k] for k in true} == pytest.approx(true)
    assert day.fold.stats["minute_rows"] == 2


def test_pctl_and_summary():
    assert vr.pctl([], 0.5) is None
    assert vr.pctl([3.0, 1.0, 2.0, 4.0], 0.5) == 2.5
    assert vr.pctl([1.0, 2.0, 3.0], 0.95) == pytest.approx(2.9)
    s = vr.summary([-0.1, 0.02, 0.01])
    assert s["n"] == 3 and s["median"] == 0.01 and s["median_abs"] == 0.02 and s["share_abs_gt_5pct"] == pytest.approx(1 / 3)
    assert "share_abs_gt_5pct" not in vr.summary([1.0], rel=False)


def _crow(ts: int, *, bid_view: float, ask_view: float, bid_05: float, ask_05: float, mid: float = 100.0) -> dict:
    return {"ts": ts, "mid": mid, "bid_view": bid_view, "ask_view": ask_view, "bid_05": bid_05, "ask_05": ask_05,
            "bid_1": 50.0, "ask_1": 50.0, "bid_2": 90.0, "ask_2": 90.0}  # fmt: skip


def test_compare_depth_only_inside_the_collector_view_and_on_a_true_book():
    coll = [
        _crow(60, bid_view=0.006, ask_view=0.004, bid_05=10.0, ask_05=10.0),  # ask band not fully seen
        _crow(120, bid_view=0.006, ask_view=0.012, bid_05=20.0, ask_05=10.0),
        _crow(180, bid_view=0.006, ask_view=0.006, bid_05=10.0, ask_05=10.0),
    ]
    fold = [
        {
            "ts": 60,
            "mid": 100.0,
            "source": "snapshot",
            "bid_05": 10.5,
            "ask_05": 99.0,
            "bid_1": 1.0,
            "ask_1": 1.0,
            "bid_2": 1.0,
            "ask_2": 1.0,
        },
        {
            "ts": 120,
            "mid": 100.01,
            "source": "snapshot",
            "bid_05": 19.0,
            "ask_05": 10.0,
            "bid_1": 1.0,
            "ask_1": 55.0,
            "bid_2": 1.0,
            "ask_2": 1.0,
        },
        {"ts": 180, "mid": 100.0, "source": "warm", "bid_05": 1.0, "ask_05": 1.0, "bid_1": 1.0, "ask_1": 1.0, "bid_2": 1.0, "ask_2": 1.0},
    ]
    d = vr.compare_depth(fold, coll)
    assert d["joined_minutes"] == 2
    assert d["coin_05"]["n"] == 3  # bid 60, bid 120, ask 120
    assert d["coin_05"]["median_abs"] == pytest.approx(0.05)
    assert d["coin_1"]["n"] == 1 and d["coin_1"]["median"] == pytest.approx(0.1)
    assert d["coin_2"]["n"] == 0
    assert d["mid_bp"]["median_abs"] == pytest.approx(0.5)


def _wall(side: str, price: float, open_ms: int, close_ms: int, dist_open: float, reason: str) -> dict:
    return {"side": side, "price": price, "open_ms": open_ms, "close_ms": close_ms, "dist_open": dist_open, "reason": reason}


def test_match_walls_same_level_overlapping_and_in_the_collector_view():
    coll_rows = [_crow(60, bid_view=0.005, ask_view=0.005, bid_05=1.0, ask_05=1.0)]  # reach 0.004
    coll = [_wall("bid", 99.7, 61_000, 70_000, 0.003, "consumed"), _wall("ask", 100.2, 62_000, 63_000, 0.002, "pulled_near")]
    fold = [
        _wall("bid", 99.7, 60_400, 69_500, 0.003, "pulled_near"),
        _wall("bid", 99.55, 61_000, 90_000, 0.0045, "withdrawn"),  # beyond the collector's reach
        _wall("ask", 100.2, 75_000, 80_000, 0.002, "withdrawn"),  # same level, 12 s later: another wall
    ]
    m = vr.match_walls(fold, coll, coll_rows, {60})
    assert (m["collector"], m["collector_matched"], m["fold_in_view"], m["fold_matched"], m["fold_all"]) == (2, 1, 2, 1, 3)
    assert m["reasons_collector_to_fold"] == {"consumed->pulled_near": 1}
    assert m["unmatched_collector_reasons"] == {"pulled_near": 1}
    assert m["unmatched_collector"] == [
        {
            "overlaps_paired": False,
            "open_ms": 62_000,
            "life_s": 1.0,
            "reason": "pulled_near",
            "side": "ask",
            "size_max": None,
            "dist_open": 0.002,
            "nearest_same_level_s": 13.0,
        }
    ]
    assert m["unmatched_fold_reasons"] == {"withdrawn": 1} and m["unmatched_fold"][0]["nearest_same_level_s"] == 13.0
    assert m["open_diff_ms"]["median"] == -600.0
    assert vr.match_walls(fold, coll, coll_rows, set())["collector"] == 0  # no fold row in that minute
    # one fold wall seen as two collector walls: the second stays unmatched but is flagged
    split = vr.match_walls(fold, [*coll, _wall("bid", 99.7, 72_000, 74_000, 0.003, "withdrawn")], coll_rows, {60})
    assert split["collector_matched"] == 1 and split["unmatched_collector"][-1]["overlaps_paired"] is True


def _sample(warm_s: int, true: float, warm: float) -> list:
    return [0, warm_s, 100.0, *([true] * 8), *([warm] * 8)]


def test_warm_curve_and_hours_to():
    samples = [_sample(100, 100.0, 90.0), _sample(3700, 100.0, 97.0), _sample(3800, 100.0, 99.5), _sample(7300, 100.0, 99.0)]
    c = vr.warm_curve(samples, ("usd_05",))["usd_05"]
    assert sorted(c) == [0, 1, 2]
    assert c[0]["median"] == pytest.approx(0.10) and c[1]["n"] == 4 and c[1]["median"] == pytest.approx(0.0175)
    assert c[1]["p95"] == pytest.approx(0.03)  # errors 0.005, 0.005, 0.03, 0.03: index 2.85 of 3
    assert vr.hours_to(c, "median") == 1
    assert vr.hours_to(c, "p95") == 2
    assert vr.hours_to({0: {"median": 0.5}}, "median") is None
    assert set(vr.warm_curve(samples)) == set(USD_KEYS)


def _db(path: Path, depth: list[dict]) -> None:
    import sqlite3

    con = sqlite3.connect(path)
    cols = ("venue", "symbol", "ts", "mid", "bid_05", "ask_05", "bid_1", "ask_1", "bid_2", "ask_2", "bid_view", "ask_view")
    con.execute(f"CREATE TABLE book_depth_minute ({', '.join(cols)})")
    con.execute("CREATE TABLE book_wall_event (venue, symbol, side, price, open_ms, close_ms, dist_open, reason)")
    for r in depth:
        con.execute(
            f"INSERT INTO book_depth_minute VALUES ({', '.join('?' * len(cols))})", ["binance", "BTCUSDT", *(r[c] for c in cols[2:])]
        )
    con.commit()
    con.close()


def test_report_kill_rule_on_depth_and_missing_hours(tmp_path):
    d0 = int(datetime(2026, 12, 7, tzinfo=UTC).timestamp())
    _db(tmp_path / "c.sqlite", [_crow(d0, bid_view=0.006, ask_view=0.006, bid_05=10.0, ask_05=10.0)])
    clock = {"n": 1, "p01": 100.0, "p05": 110.0, "p50": 120.0, "p95": 130.0, "p99": 140.0}
    for h in vr.day_hours("2026-12-07"):
        rows = []
        if h.hour == 0:
            rows = [
                {
                    "ts": d0,
                    "mid": 100.0,
                    "source": "snapshot",
                    "bid_05": 10.2,
                    "ask_05": 9.9,
                    "bid_1": 1.0,
                    "ask_1": 1.0,
                    "bid_2": 1.0,
                    "ask_2": 1.0,
                }
            ]
        gaps = [{"ms": d0 * 1000 + 5, "after_u": 7, "next_U": 9, "ids": 1}] if h.hour == 5 else []
        doc = {
            "hour": h.isoformat(),
            "clock": clock,
            "rows": rows,
            "walls": [],
            "warm": [],
            "gaps": gaps,
            "snapshots_ms": [h.timestamp() * 1000],
        }
        vr.write_json(vr.hour_path(tmp_path, "BTCUSDT", h), doc)
    args = vr.parse_args(["report", "--days", "2026-12-07", "--db", str(tmp_path / "c.sqlite")])
    rep = vr.report(args, tmp_path)
    assert rep["verdict"] == "pass" and rep["kill"] == [] and rep["missing_share"] == 0.0
    assert rep["a_depth"]["coin_05"]["n"] == 2 and rep["a_depth"]["coin_05"]["median_abs"] == pytest.approx(0.015)
    assert rep["update_id_gaps"] == [{"hour": "2026-12-07T05:00:00+00:00", "ms": d0 * 1000 + 5, "after_u": 7, "next_U": 9, "ids": 1}]
    assert rep["snapshots_per_hour"] == {"1": 24} and rep["clock_ms_received_minus_event"]["p50_of_hourly_p50"] == 120.0
    for h in vr.day_hours("2026-12-07")[1:4]:  # 3 of 24 hours absent: 12.5 % > 10 %
        vr.hour_path(tmp_path, "BTCUSDT", h).unlink()
    rep = vr.report(args, tmp_path)
    assert rep["verdict"] == "kill" and rep["kill"] == ["missing hours 0.125 > 0.1"]


def _runtime(status: int, body: bytes, hits: list[str]) -> Runtime:
    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.params.get("file", ""))
        return httpx.Response(status, content=body)

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
    rt.now = lambda: datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    return rt


async def test_fold_writes_the_hour_with_clock_and_drops_the_raw_file(tmp_path):
    hits: list[str] = []
    args = vr.parse_args(["fold", "--day", "2026-12-07", "--hours", "1"])
    assert await vr.cmd_fold(args, tmp_path, rt=_runtime(200, FIXTURE.read_bytes(), hits)) == 0
    assert hits == ["binance_spot/2026-12-07/00/BTCUSDT_orderbook.parquet"]
    doc = json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "00.json").read_text())
    assert doc["recon_version"] == vr.RECON_VERSION and doc["stats"]["rows"] == 2567
    assert len(doc["rows"]) == 1 and doc["snapshots_ms"] == [T0 // 10**6] and doc["gaps"] == []
    c = doc["clock"]
    assert c["n"] > 0 and c["p01"] <= c["p50"] <= c["p99"]  # recorder receive time minus venue event time, ms
    assert not list((tmp_path / "raw").iterdir())


async def test_fold_marks_a_missing_hour(tmp_path):
    hits: list[str] = []
    args = vr.parse_args(["fold", "--day", "2026-12-07", "--hours", "1"])
    assert await vr.cmd_fold(args, tmp_path, rt=_runtime(404, b"not found", hits)) == 0
    doc = json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "00.json").read_text())
    assert "missing" in doc and "rows" not in doc
    assert (tmp_path / "raw" / "BTCUSDT_2026-12-07T00.404").exists()
    # a second fold does not ask again for an hour marked 404
    assert await vr.cmd_fold(args, tmp_path, rt=_runtime(404, b"not found", hits)) == 0
    assert len(hits) == 1
