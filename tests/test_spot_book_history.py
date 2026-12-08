"""analytics/spot_book_history.py: book rebuilt from a level-update stream, minute depth in USD and walls with the
collector's code (item 1 of docs/ideas/IDEA-20261208-spot-book-history.md). Hand-computed books; the real-shaped
fixture is described in tests/test_cryptohftdata.py."""

from __future__ import annotations

import random
from pathlib import Path

import pyarrow  # noqa: F401  (dev extra; iter_orderbook_rows needs it: a missing pyarrow fails here, never skips)
import pytest

from tradedesk.analytics import book_walls as bw
from tradedesk.analytics.spot_book_history import USD_KEYS, IndexedBook, SpotBookFold, in_time_order, iter_events
from tradedesk.providers.cryptohftdata import iter_orderbook_rows

T0 = 1_796_652_000_000_000_000  # 2026-12-07 14:00 UTC in ns
S = 1_000_000_000  # one second in ns
FIXTURE = Path(__file__).parent / "fixtures" / "cryptohftdata_binance_spot_BTCUSDT_2026-12-07T14_head40_2026-12-08.parquet"


def snap(ts: int, last_id: int, bids: list, asks: list) -> list[tuple]:
    return [(ts, "snapshot", None, last_id, last_id, "bid", p, q) for p, q in bids] + [
        (ts, "snapshot", None, last_id, last_id, "ask", p, q) for p, q in asks
    ]


def upd(ts: int, first: int, final: int, bids: list = (), asks: list = ()) -> list[tuple]:
    return [(ts, "update", first, final, None, "bid", p, q) for p, q in bids] + [
        (ts, "update", first, final, None, "ask", p, q) for p, q in asks
    ]


# Mid 100. Far levels (90, 110) lie outside the +-2.5 % the tracker scans and outside every band. No level sits on a
# band edge, so the sums do not hang on the last bit of mid x (1 +- band).
BIDS = [(99.9, 2.0), (99.6, 1.0), (99.1, 4.0), (98.5, 3.0), (90.0, 5.0)]
ASKS = [(100.1, 1.0), (100.4, 2.0), (100.9, 5.0), (101.9, 6.0), (110.0, 4.0)]


def usd(row: dict) -> dict:
    return {f"{s}_{k}": round(row[f"{s}_{k}"], 9) for k in USD_KEYS for s in ("bid", "ask")}


def test_snapshot_and_updates_give_hand_computed_depth():
    fold = SpotBookFold("BTCUSDT")
    rows, walls = fold.feed(
        snap(T0, 100, BIDS, ASKS)
        + upd(T0 + 10 * S, 95, 100, bids=[(99.9, 9.0)])  # stale (u <= L): skipped
        + upd(T0 + 30 * S, 101, 103, bids=[(99.9, 1.0)], asks=[(100.9, 0.0)])
        + upd(T0 + 61 * S, 104, 104, asks=[(100.4, 2.0)])
    )
    assert walls == []
    assert [r["ts"] for r in rows] == [T0 // S, T0 // S + 60]
    r0, r1 = rows
    assert r0["mid"] == 100.0 and r0["source"] == "snapshot" and r0["warm_s"] is None
    # USD = price x size within the band of the mid
    assert usd(r0) == {
        "bid_usd_025": 199.8, "ask_usd_025": 100.1,
        "bid_usd_05": 299.4, "ask_usd_05": 300.9,
        "bid_usd_1": 695.8, "ask_usd_1": 805.4,
        "bid_usd_2": 991.3, "ask_usd_2": 1416.8,
    }  # fmt: skip
    assert (r0["bid_05"], r0["ask_05"], r0["bid_1"], r0["ask_1"], r0["bid_2"], r0["ask_2"]) == (3.0, 3.0, 7.0, 8.0, 10.0, 14.0)
    # the 10 s update was stale, the 30 s one halved 99.9 and removed 100.9
    assert usd(r1) == {
        "bid_usd_025": 99.9, "ask_usd_025": 100.1,
        "bid_usd_05": 199.5, "ask_usd_05": 300.9,
        "bid_usd_1": 595.9, "ask_usd_1": 300.9,
        "bid_usd_2": 891.4, "ask_usd_2": 912.3,
    }  # fmt: skip
    st = fold.stats
    assert (st["snapshots"], st["updates"], st["skipped"], st["gaps"], st["minute_rows"]) == (1, 2, 1, 0, 2)
    assert fold.bids[90.0] == 5.0 and 90.0 not in fold.near.bids  # the full book keeps far levels, the scanned part does not


def test_gap_rewarms_until_min_warm_then_snapshot():
    fold = SpotBookFold("BTCUSDT", min_warm_ms=120_000)
    rows, _ = fold.feed(
        snap(T0, 100, BIDS, ASKS)
        + upd(T0 + 5 * S, 101, 101, bids=[(99.6, 1.5)])
        # 102..104 lost: the book breaks, a warm-up starts from this update with only its own levels
        + upd(T0 + 70 * S, 105, 106, bids=[(99.8, 1.0)], asks=[(100.2, 1.0)])
        + upd(T0 + 130 * S, 107, 107, bids=[(99.55, 2.0)])  # 60 s of warm-up: no row yet
        + upd(T0 + 200 * S, 108, 108, asks=[(100.6, 1.0)])  # 130 s: rows again, source 'warm'
    )
    st = fold.stats
    assert (st["gaps"], st["gap_ids"], st["warm_starts"], st["untrusted_events"]) == (1, 3, 1, 2)
    assert [r["ts"] for r in rows] == [T0 // S, T0 // S + 180]
    w = rows[1]
    assert w["source"] == "warm" and w["warm_s"] == 130 and w["mid"] == 100.0
    # only the levels seen since the gap: bids 99.8, 99.55; asks 100.2, 100.6 (the snapshot's are gone)
    assert w["bid_usd_05"] == pytest.approx(99.8 + 199.1) and w["ask_usd_05"] == pytest.approx(100.2)
    assert w["ask_usd_1"] == pytest.approx(100.2 + 100.6) and w["gaps"] == 1
    rows, _ = fold.feed(snap(T0 + 3600 * S, 500, BIDS, ASKS) + upd(T0 + 3601 * S, 501, 501, bids=[(99.9, 2.0)]))
    assert [r["source"] for r in rows] == ["snapshot"] and rows[0]["warm_s"] is None
    assert usd(rows[0])["bid_usd_2"] == 991.3  # the snapshot replaced the warm book
    assert fold.stats["gaps"] == 1  # 501 = 500 + 1 continues the snapshot


def test_start_without_snapshot_warms_up():
    fold = SpotBookFold("BTCUSDT", min_warm_ms=60_000)
    rows, _ = fold.feed(
        upd(T0, 1000, 1002, bids=[(99.9, 1.0)], asks=[(100.1, 1.0)])
        + upd(T0 + 30 * S, 1003, 1003, bids=[(99.2, 2.0)])
        + upd(T0 + 61 * S, 1004, 1004, asks=[(100.1, 3.0)])
    )
    assert fold.stats["warm_starts"] == 1 and fold.stats["gaps"] == 0 and fold.stats["untrusted_events"] == 2
    assert len(rows) == 1 and rows[0]["source"] == "warm" and rows[0]["warm_s"] == 61
    assert rows[0]["bid_usd_1"] == pytest.approx(99.9 + 198.4) and rows[0]["ask_usd_025"] == pytest.approx(300.3)


def test_bad_rows_and_event_without_ids():
    stats = dict.fromkeys(("rows", "bad_rows"), 0)
    rows = (
        upd(T0, 1, 1, bids=[(99.0, 1.0)])
        + [(T0, "update", 1, 1, None, "middle", 99.0, 1.0)]  # unknown side
        + [(T0, "update", 1, 1, None, "bid", float("nan"), 1.0)]
        + [(T0, "update", 1, 1, None, "bid", 99.0, -1.0)]
        + [(T0, "trade", 1, 1, None, "bid", 99.0, 1.0)]
        + upd(T0, 2, 2, asks=[(101.0, 1.0)])  # same receive time, next ids: a new event
    )
    events = list(iter_events(rows, stats))
    assert stats == {"rows": 6, "bad_rows": 4}
    assert [(e.first_id, e.bids, e.asks) for e in events] == [(1, [(99.0, 1.0)], []), (2, [], [(101.0, 1.0)])]
    fold = SpotBookFold("BTCUSDT", min_warm_ms=0)
    fold.feed(
        snap(T0, 10, BIDS, ASKS)
        + [(T0 + S, "update", None, 11, None, "bid", 99.0, 1.0)]  # no U: skipped, so 12 reads as a gap
        + upd(T0 + 2 * S, 12, 12, bids=[(99.0, 1.0)], asks=[(100.1, 1.0)])
    )
    assert (fold.stats["bad_events"], fold.stats["gaps"], fold.stats["gap_ids"], fold.stats["warm_starts"]) == (1, 1, 1, 1)


def _wall_book() -> tuple[list, list]:
    small = [(round(99.95 - 0.01 * i, 2), 0.1) for i in range(20)]  # median 0.1: the bar is the coin minimum (25 BTC)
    # the deepest bid in the +-2.5 % cut is 97.6, so the reach is 0.8 x 2.4 % = 1.92 % (BAND 2 % would be the cap)
    bids = small + [(99.5, 30.0), (98.1, 40.0), (97.8, 40.0), (97.6, 0.1), (97.0, 40.0)]
    asks = [(100.05, 0.1), (100.2, 0.1), (102.4, 0.1)]
    return bids, asks


def test_walls_use_collector_rules_and_thresholds():
    bids, asks = _wall_book()
    fold = SpotBookFold("BTCUSDT", min_warm_ms=0)
    rows, walls = fold.feed(snap(T0, 1, bids, asks))
    # mid 100: 99.5 (0.5 %) and 98.1 (1.9 %) open; 97.8 (2.2 %) is beyond the reach, 97.0 beyond the +-2.5 % cut
    assert sorted(fold.tracker.open) == [("bid", 98.1), ("bid", 99.5)]
    assert rows[0]["walls_bid"] == 2 and rows[0]["bid_view"] == pytest.approx(0.024)
    _, walls = fold.feed(upd(T0 + 10 * S, 2, 2, bids=[(99.5, 0.0)]) + upd(T0 + 12 * S, 3, 3, asks=[(100.2, 0.2)]))
    assert len(walls) == 1
    w = walls[0]
    assert set(w) == set(bw.EVENT_KEYS)
    assert (w["venue"], w["side"], w["price"], w["reason"], w["threshold"]) == ("binance_spot", "bid", 99.5, "withdrawn", 25.0)
    assert (w["open_ms"], w["close_ms"], w["size_open"], w["size_end"]) == (T0 // 10**6, T0 // 10**6 + 10_000, 30.0, 0.0)
    assert w["traded"] == 0.0 and w["gaps"] == 1  # no trade stream: traded is a lower bound, marked as a feed break
    assert bw.min_qty_for("ETHUSDT", "binance_spot") == SpotBookFold("ETHUSDT").tracker.min_qty == 375.0


def test_gap_closes_open_walls_as_gap():
    bids, asks = _wall_book()
    fold = SpotBookFold("BTCUSDT", min_warm_ms=60_000)
    fold.feed(snap(T0, 1, bids, asks))
    assert len(fold.tracker.open) == 2
    _, walls = fold.feed(
        upd(T0 + S, 5, 5, bids=[(99.9, 1.0)], asks=[(100.1, 1.0)])  # gap: 2..4 lost
        + upd(T0 + 200 * S, 6, 6, bids=[(99.5, 30.0)])  # warm-up long enough; the walls were not seen for > MAX_GAP_MS
    )
    assert sorted((w["price"], w["reason"]) for w in walls) == [(98.1, "gap"), (99.5, "gap")]
    assert all(w["close_ms"] == T0 // 10**6 for w in walls)  # closed when last seen, before the break


def test_depth_bands_usd_and_custom_keys():
    book = bw.Book(bounded=True)
    book.reset([(99.2, 2.0), (95.0, 1.0)], [(100.8, 3.0)])
    assert bw.depth_bands(book, 100.0) == {"bid_05": 0.0, "ask_05": 0.0, "bid_1": 2.0, "ask_1": 3.0, "bid_2": 2.0, "ask_2": 3.0}
    got = bw.depth_bands(book, 100.0, (0.01, 0.06), ("a", "b"), usd=True)
    assert got == pytest.approx({"bid_a": 198.4, "ask_a": 302.4, "bid_b": 293.4, "ask_b": 302.4})


def _random_stream(seed: int, n: int = 3000) -> list[tuple]:
    """A snapshot, then ``n`` updates 100 ms apart: a random-walk mid on a 0.1 grid, small levels changing and
    deleted, now and then a level of 20-60 coins (walls open and close; some fall below the 25 BTC minimum), and
    updates far outside the +-2.5 % cut (dropped by the bounded book)."""
    rnd = random.Random(seed)
    grid = lambda x: round(round(x * 10) / 10, 1)  # noqa: E731
    bids = [(grid(99.9 - 0.1 * i), round(rnd.uniform(0.1, 3.0), 3)) for i in range(40)]
    asks = [(grid(100.1 + 0.1 * i), round(rnd.uniform(0.1, 3.0), 3)) for i in range(40)]
    rows = snap(T0, 10, bids, asks)
    live = {"bid": {p for p, _ in bids}, "ask": {p for p, _ in asks}}
    mid = 100.0
    for i in range(n):
        mid = grid(min(max(mid + rnd.choice((-0.1, 0.0, 0.0, 0.1)), 98.0), 102.0))
        b = [(p, 0.0) for p in live["bid"] if p >= mid]  # the mid moved: the levels it crossed go
        a = [(p, 0.0) for p in live["ask"] if p <= mid]
        for _ in range(rnd.randint(1, 6)):
            side, d = rnd.choice(("bid", "ask")), rnd.randint(1, 30) / 10
            p = grid(mid - d) if side == "bid" else grid(mid + d)
            r = rnd.random()
            q = 0.0 if r < 0.3 else round(rnd.uniform(20.0, 60.0), 2) if r < 0.36 else round(rnd.uniform(0.01, 3.0), 3)
            (b if side == "bid" else a).append((p, q))
        for side, levels in (("bid", b), ("ask", a)):
            for p, q in levels:
                (live[side].add if q > 0 else live[side].discard)(p)
        if rnd.random() < 0.05:
            b.append((grid(mid * 0.9), 1.0))  # far below the cut's floor
        rows += upd(T0 + (i + 1) * 100_000_000, 11 + i, 11 + i, bids=b, asks=a)
    return rows


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_indexed_book_fold_equals_plain_book_fold(seed):
    """The fold's IndexedBook (card item 3: no per-update scan of every level) gives the same minute rows and wall
    events as the collector's plain Book on the same stream."""
    stream = _random_stream(seed)
    fast = SpotBookFold("BTCUSDT", min_warm_ms=0)
    plain = SpotBookFold("BTCUSDT", min_warm_ms=0)
    plain.near = bw.Book(bounded=True)
    out_fast, out_plain = fast.feed(stream), plain.feed(stream)
    assert out_fast[0] == out_plain[0] and len(out_fast[0]) >= 5
    key = lambda e: (e["open_ms"], e["side"], e["price"])  # noqa: E731
    assert sorted(out_fast[1], key=key) == sorted(out_plain[1], key=key) and out_fast[1]
    assert sum(r["short_walls"] for r in out_fast[0]) >= 10  # many more walls opened and closed within 5 s
    assert fast.stats == plain.stats
    assert fast.near.bids == plain.near.bids and fast.near.asks == plain.near.asks


def test_indexed_book_matches_book_after_every_change():
    rnd = random.Random(7)
    fast, plain = IndexedBook(25.0), bw.Book(bounded=True)
    bids0, asks0 = ([(round(lo + 0.1 * i, 1), rnd.choice((1.0, 30.0))) for i in range(20)] for lo in (98.0, 100.1))
    for book in (fast, plain):
        book.reset(bids0, asks0)
    for _ in range(5000):
        bids = [(round(rnd.uniform(97.0, 100.0), 1), rnd.choice((0.0, 0.0, 0.5, 26.0, 40.0)))]
        asks = [(round(rnd.uniform(100.1, 103.0), 1), rnd.choice((0.0, 0.0, 0.5, 26.0, 40.0)))]
        for book in (fast, plain):
            book.apply(bids, asks)
        assert fast.bids == plain.bids and fast.asks == plain.asks and fast.best() == plain.best()
        for side in ("bid", "ask"):
            assert sorted(fast.at_least(side, 25.0)) == sorted(plain.at_least(side, 25.0))
            assert sorted(fast.at_least(side, 30.0)) == sorted(plain.at_least(side, 30.0))
            assert sorted(fast.at_least(side, 1.0)) == sorted(plain.at_least(side, 1.0))  # below the index: a scan
    assert len(fast._heap["bid"]) <= 2 * len(fast.bids) + 1024  # deleted prices are compacted away
    fast.clear()
    assert not fast.ready and fast.best() is None and list(fast.at_least("bid", 25.0)) == []


def test_fixture_fold_matches_independent_book():
    rows = list(iter_orderbook_rows(FIXTURE))
    fold = SpotBookFold("BTCUSDT", min_warm_ms=0)
    out, walls = fold.feed(rows)
    st = fold.stats
    assert (st["rows"], st["bad_rows"], st["snapshots"], st["updates"], st["gaps"], st["skipped"]) == (2567, 0, 1, 40, 0, 0)
    assert len(out) == 1 and out[0]["source"] == "snapshot"
    # independent replay: the book after every row, a size of 0 deletes
    book: dict[str, dict[float, float]] = {"bid": {}, "ask": {}}
    for _, _, _, _, _, side, p, q in rows:
        if q > 0:
            book[side][p] = q
        else:
            book[side].pop(p, None)
    assert fold.bids == book["bid"] and fold.asks == book["ask"]
    snap_rows = [r for r in rows if r[1] == "snapshot"]
    mid = (max(r[6] for r in snap_rows if r[5] == "bid") + min(r[6] for r in snap_rows if r[5] == "ask")) / 2
    assert out[0]["mid"] == pytest.approx(mid) and mid == pytest.approx(46619.145)


def test_rows_ordered_by_side_and_price_give_the_same_result_as_time_order():
    stream = (
        snap(T0, 100, BIDS, ASKS)
        + upd(T0 + 30 * S, 101, 103, bids=[(99.9, 1.0), (99.6, 3.0)], asks=[(100.9, 0.0)])
        + upd(T0 + 61 * S, 104, 104, asks=[(100.4, 2.0)])
    )
    shuffled = sorted(stream, key=lambda r: (r[5], r[6]))  # as the BTC files of 2025-06-30 ... 07-03: by side, then price
    assert [r[0] for r in shuffled] != sorted(r[0] for r in shuffled)
    want = SpotBookFold("BTCUSDT").feed(stream)
    fold = SpotBookFold("BTCUSDT")
    assert fold.feed(shuffled) == want
    assert fold.stats["gaps"] == 0 and want[0] and fold.stats["resorted"] == 1


def test_sorted_file_is_untouched_and_a_single_backward_step_keeps_the_id_sequence():
    stream = snap(T0, 100, BIDS, ASKS) + upd(T0 + 30 * S, 101, 103, bids=[(99.9, 1.0)]) + upd(T0 + 40 * S, 104, 104, asks=[(100.4, 2.0)])
    assert in_time_order(stream, {}) is stream
    stats: dict[str, int] = {}
    jitter = snap(T0, 100, BIDS, ASKS) + upd(T0 + 41 * S, 101, 103, bids=[(99.9, 1.0)]) + upd(T0 + 40 * S, 104, 104, asks=[(100.4, 2.0)])
    out = list(in_time_order(jitter, stats))
    assert stats["resorted"] == 1 and [r[3] for r in out if r[1] == "update"][0] == 103
    fold = SpotBookFold("BTCUSDT")
    fold.feed(jitter)
    assert fold.stats["gaps"] == 0
