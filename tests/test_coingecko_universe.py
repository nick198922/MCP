"""analytics/coingecko_universe.py on synthetic weekly series (no network) and the perp-map parsing of
scripts/coingecko_universe.py on a temporary CSV."""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from tradedesk.analytics import coingecko_universe as cu
from tradedesk.analytics.coingecko_universe import CapPoint, CollectorRow, GlobalSnapshot, PerpMapRow, SupplySnapshot

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import coingecko_universe as script  # noqa: E402

MON = date(2024, 1, 1)  # a Monday: weekly points fall on Mondays 00:00 UTC


def weeks(coin: str, mcaps: list[float | None], price: float | None = 1.0, start: date = MON) -> list[CapPoint]:
    return [CapPoint(coin, start + timedelta(weeks=i), m, price) for i, m in enumerate(mcaps)]


def ids(ranked: list[cu.RankedCoin]) -> list[str]:
    return [r.coin_id for r in ranked]


def test_universe_ranks_by_mcap_and_skips_global() -> None:
    s = cu.by_coin(weeks("bitcoin", [900.0]) + weeks("ethereum", [400.0]) + weeks("sol", [100.0]) + weeks(cu.GLOBAL_ID, [2000.0]))
    got = cu.universe_at(s, MON, 2)
    assert ids(got) == ["bitcoin", "ethereum"]
    assert [r.rank for r in got] == [1, 2]
    assert got[0].day == MON and got[0].mcap_usd == 900.0


def test_delisted_coin_in_before_and_out_after_its_last_point() -> None:
    # "dead" has points for 3 weeks only (a delisted perp coin), bigger than "alive" while it lived.
    s = cu.by_coin(weeks("dead", [500.0, 500.0, 500.0]) + weeks("alive", [100.0] * 8))
    assert ids(cu.universe_at(s, MON + timedelta(weeks=2), 1)) == ["dead"]
    # a mid-week date still sees last Monday's point
    assert ids(cu.universe_at(s, MON + timedelta(weeks=2, days=3), 1)) == ["dead"]
    # more than 7 days after its last point it is gone
    assert ids(cu.universe_at(s, MON + timedelta(weeks=3, days=1), 5)) == ["alive"]
    assert ids(cu.universe_at(s, MON + timedelta(weeks=6), 5)) == ["alive"]
    # the edge: exactly max_age_days (7) after its last point it is still in, one day later it is out
    last = MON + timedelta(weeks=2)
    assert ids(cu.universe_at(s, last + timedelta(days=7), 1)) == ["dead"]
    assert ids(cu.universe_at(s, last + timedelta(days=8), 1)) == ["alive"]


def test_exclude_drops_given_ids() -> None:
    s = cu.by_coin(weeks("tether", [900.0]) + weeks("bitcoin", [800.0]) + weeks("sol", [100.0]))
    assert ids(cu.universe_at(s, MON, 2, exclude={"tether"})) == ["bitcoin", "sol"]
    assert ids(cu.universe_at(s, MON, 2)) == ["tether", "bitcoin"]


def test_coin_without_price_or_mcap_is_skipped_falls_back_to_fresh_earlier_point() -> None:
    s = cu.by_coin(
        weeks("noprice", [800.0, 800.0], price=None)
        + [CapPoint("gap", MON, 700.0, 2.0), CapPoint("gap", MON + timedelta(days=3), None, 2.0)]
        + [CapPoint("zero", MON, 0.0, 1.0)]
        + [CapPoint("ok", MON + timedelta(days=3), 100.0, 1.0)]
    )
    got = cu.universe_at(s, MON + timedelta(days=3), 10)
    assert ids(got) == ["gap", "ok"]
    assert got[0].day == MON  # the point without mcap on day 3 is skipped, Monday's is used
    # Monday's point of "gap" is older than max_age_days=2 on day 3: the coin drops out
    assert ids(cu.universe_at(s, MON + timedelta(days=3), 10, max_age_days=2)) == ["ok"]


def test_ties_are_ordered_by_coin_id() -> None:
    s = cu.by_coin(weeks("zeta", [100.0]) + weeks("alpha", [100.0]) + weeks("mid", [100.0]))
    assert ids(cu.universe_at(s, MON, 2)) == ["alpha", "mid"]


def test_top_n_larger_than_universe_returns_all() -> None:
    s = cu.by_coin(weeks("a", [3.0]) + weeks("b", [2.0]))
    assert ids(cu.universe_at(s, MON, 100)) == ["a", "b"]
    assert cu.universe_at({}, MON, 5) == []


def test_invalid_arguments_raise() -> None:
    with pytest.raises(ValueError):
        cu.universe_at({}, MON, 0)
    with pytest.raises(ValueError):
        cu.universe_at({}, MON, 1, max_age_days=-1)


def test_no_lookahead() -> None:
    # "riser" overtakes next week; on MON only its MON point counts. "newborn" only exists from next week.
    s = cu.by_coin(
        weeks("leader", [500.0, 500.0]) + weeks("riser", [100.0, 9000.0]) + weeks("newborn", [5000.0], start=MON + timedelta(weeks=1))
    )
    got = cu.universe_at(s, MON + timedelta(days=6), 5)
    assert ids(got) == ["leader", "riser"]
    assert got[1].mcap_usd == 100.0
    assert ids(cu.universe_at(s, MON + timedelta(weeks=1), 5)) == ["riser", "newborn", "leader"]
    # a date before any data: empty
    assert cu.universe_at(s, MON - timedelta(days=1), 5) == []


def test_by_coin_sorts_and_keeps_last_duplicate() -> None:
    pts = [CapPoint("x", MON + timedelta(weeks=1), 2.0, 1.0), CapPoint("x", MON, 1.0, 1.0), CapPoint("x", MON, 5.0, 1.0)]
    got = cu.by_coin(pts)["x"]
    assert [p.day for p in got] == [MON, MON + timedelta(weeks=1)]
    assert got[0].mcap_usd == 5.0


CUT = date(2026, 11, 2)


def test_supply_series_joins_history_and_snapshots_at_cutover() -> None:
    hist = [
        CapPoint("tok", CUT - timedelta(weeks=2), 1000.0, 10.0),  # 100 coins
        CapPoint("tok", CUT - timedelta(weeks=1), 1100.0, 10.0),  # 110
        CapPoint("tok", CUT, 1200.0, 10.0),  # on the cutover day: replaced by the snapshot
        CapPoint("tok", CUT - timedelta(weeks=3), 50.0, None),  # no price: skipped
    ]
    snaps = [
        SupplySnapshot("tok", CUT - timedelta(days=1), 999.0),  # before the cutover: not used
        SupplySnapshot("tok", CUT, 115.0),
        SupplySnapshot("tok", CUT + timedelta(days=1), 115.0),
        SupplySnapshot("tok", CUT + timedelta(days=2), None),  # no supply: skipped
        SupplySnapshot("tok", CUT + timedelta(days=3), 230.0),  # unlock: supply doubles
    ]
    s = cu.supply_series(hist, snaps, cutover=CUT)
    assert [(p.day, p.source) for p in s] == [
        (CUT - timedelta(weeks=2), "mcap_price"),
        (CUT - timedelta(weeks=1), "mcap_price"),
        (CUT, "snapshot"),
        (CUT + timedelta(days=1), "snapshot"),
        (CUT + timedelta(days=3), "snapshot"),
    ]
    assert [p.supply for p in s] == pytest.approx([100.0, 110.0, 115.0, 115.0, 230.0])
    # the jump is visible point to point and not smoothed
    assert s[-1].supply / s[-2].supply == pytest.approx(2.0)
    # supply_at: no lookahead, staleness
    assert cu.supply_at(s, CUT + timedelta(days=2)).supply == pytest.approx(115.0)
    assert cu.supply_at(s, CUT + timedelta(days=3)).supply == pytest.approx(230.0)
    assert cu.supply_at(s, CUT - timedelta(weeks=3)) is None
    assert cu.supply_at(s, CUT + timedelta(days=20)) is None
    assert cu.supply_at(s, CUT + timedelta(days=20), max_age_days=30).supply == pytest.approx(230.0)


def test_supply_series_default_cutover_is_end_of_pull() -> None:
    assert cu.SNAPSHOT_FROM == CUT
    s = cu.supply_series([CapPoint("t", CUT - timedelta(days=7), 20.0, 2.0)], [SupplySnapshot("t", CUT, 11.0)])
    assert [p.source for p in s] == ["mcap_price", "snapshot"]


def test_dominance_from_history_then_snapshot() -> None:
    d0 = CUT - timedelta(weeks=1)
    s = cu.by_coin(
        [
            CapPoint(cu.GLOBAL_ID, d0, 1000.0, 1000.0),
            CapPoint("bitcoin", d0, 560.0, 50000.0),
            CapPoint("ethereum", d0 - timedelta(days=1), 130.0, 2000.0),  # not on the _global day: None
            CapPoint(cu.GLOBAL_ID, d0 + timedelta(weeks=10), 5000.0, 5000.0),  # after every `on` below: ignored
        ]
    )
    snaps = [GlobalSnapshot(CUT, 0.58, 0.12), GlobalSnapshot(CUT + timedelta(days=1), 0.59, 0.11)]
    h = cu.dominance_at(s, snaps, d0 + timedelta(days=2))
    assert (h.day, h.eth, h.source) == (d0, None, "history")
    assert h.btc == pytest.approx(0.56)
    snap = cu.dominance_at(s, snaps, CUT)
    assert (snap.day, snap.btc, snap.eth, snap.source) == (CUT, 0.58, 0.12, "snapshot")
    assert cu.dominance_at(s, snaps, CUT + timedelta(days=4)).btc == 0.59
    # stale on both sides: None
    assert cu.dominance_at(s, snaps, CUT + timedelta(days=30)) is None
    assert cu.dominance_at(s, [], d0 - timedelta(days=1)) is None


def test_perp_id_map_keeps_only_price_checked() -> None:
    rows = [
        PerpMapRow("BTC", "bitcoin", "binance", "price_ok"),
        PerpMapRow("hype", "hyperliquid", "hl_or_bybit", "price_ok_current"),
        PerpMapRow("ABC", "abc-coin", "binance", "top1000_symbol"),
        PerpMapRow("BAD", "bad-coin", "binance", "mismatch"),
        PerpMapRow("OLD", "old-coin", "binance", "no_binance_klines"),
        PerpMapRow("DUP", "dup-one", "binance", "price_ok"),
        PerpMapRow("DUP", "dup-two", "hl_or_bybit", "price_ok_current"),
        PerpMapRow("NOID", "", "binance", "price_ok"),
        PerpMapRow("BROKEN", None, None, None),  # a short CSV row
        PerpMapRow(None, "x-coin", "binance", "price_ok"),
    ]
    assert cu.perp_id_map(rows) == {"BTC": "bitcoin", "HYPE": "hyperliquid"}
    assert cu.perp_id_map(rows, venue="binance") == {"BTC": "bitcoin", "DUP": "dup-one"}


def test_read_perp_map_counts_short_rows(tmp_path: Path) -> None:
    # synthetic rows in the real file's layout: lower-case bases, venues binance / hl_or_bybit
    p = tmp_path / "perp_universe.csv"
    p.write_text(
        "base,cg_id,venue,mapping\nbtc,bitcoin,binance,price_ok\nBROKEN\neth,,binance,price_ok\n"
        "abc,abc-coin,binance,top1000_symbol\nhype,hyperliquid,hl_or_bybit,price_ok_current\n"
    )
    rows, bad = script.read_perp_map(p)
    assert bad == 2
    assert cu.perp_id_map(rows) == {"BTC": "bitcoin", "HYPE": "hyperliquid"}
    assert cu.perp_id_map(rows, venue="binance") == {"BTC": "bitcoin"}


# Made-up values (nothing copied from the licensed files) in the real files' layout (checked 2026-12-03): %g numbers, empty cells, Monday dates in weekly.csv.
WEEKLY = (
    "id,date,mcap_usd,price_usd,volume_usd\n"
    "_global,2024-01-01,1e+12,1e+12,5e+10\n"
    "bitcoin,2024-01-01,7e+11,11111.1,1.11111e+10\n"
    "ethereum,2024-01-01,2e+11,2222.22,\n"
    "deadcoin,2024-01-01,,0.0111,111111\n"
)
DAILY = "id,date,mcap_usd,price_usd\nbitcoin,2024-01-02,7.01e+11,11122\nethereum,2024-01-02,2.01e+11,2233.5\n"


def test_read_points_real_format(tmp_path: Path) -> None:
    p = tmp_path / "weekly.csv"
    p.write_text(WEEKLY + "broken,not-a-date,1,1,1\n")
    pts, bad = script.read_points(p)
    assert bad == 1
    by = {x.coin_id: x for x in pts}
    assert by["bitcoin"] == CapPoint("bitcoin", MON, 7e11, 11111.1)
    assert by["ethereum"].mcap_usd == pytest.approx(2e11)  # empty volume cell: not needed, not an error
    assert by["deadcoin"].mcap_usd is None and by["deadcoin"].price_usd == pytest.approx(0.0111)
    only, bad2 = script.read_points(p, ids={cu.GLOBAL_ID, "bitcoin"})
    assert {x.coin_id for x in only} == {cu.GLOBAL_ID, "bitcoin"} and bad2 == 0


def test_collector_days_never_reads_todays_row() -> None:
    today = date(2026, 12, 3)
    assert cu.collector_days(today - timedelta(days=5), today) == (CUT - timedelta(days=1), today - timedelta(days=6))
    assert cu.collector_days(today, today) == (CUT - timedelta(days=1), today - timedelta(days=1))
    # a date after today: capped at yesterday's row (point day = today), not today's partial one
    assert cu.collector_days(today + timedelta(days=3), today) == (CUT - timedelta(days=1), today - timedelta(days=1))
    lo, hi = cu.collector_days(CUT - timedelta(days=30), today)
    assert lo > hi  # before the cutover: nothing to read


def _store(path: Path, days: list[date]) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE supply_snapshot (day TEXT, coin_id TEXT, ts INTEGER, market_cap REAL, price REAL, circulating_supply REAL)")
    con.execute("CREATE TABLE global_snapshot (day TEXT, ts INTEGER, total_market_cap REAL, btc_dominance REAL, eth_dominance REAL)")
    for d in days:
        con.execute("INSERT INTO supply_snapshot VALUES (?, 'bitcoin', ?, 1.2e12, 60000, 2e7)", (d.isoformat(), _ts(d, 23, 20)))
        con.execute("INSERT INTO global_snapshot VALUES (?, ?, 2e12, 0.6, 0.1)", (d.isoformat(), _ts(d, 23, 20)))
    con.commit()
    con.close()


def test_read_snapshots_skips_todays_partial_row(tmp_path: Path) -> None:
    today = date(2026, 12, 3)
    db = tmp_path / "store.sqlite"
    _store(db, [CUT - timedelta(days=2), CUT - timedelta(days=1), today - timedelta(days=1), today])
    rows, why = script.read_snapshots(str(db), today + timedelta(days=3), today)
    assert why is None
    got = sorted({cu.snapshot_point_day(r.ts) for r in rows})
    assert got == [CUT, today]  # CUT-1's row is the point of CUT; today's row (point today+1) is not read
    assert len(rows) == 4  # two days x (supply + global)
    assert script.read_snapshots(str(tmp_path / "none.sqlite"), today, today) == ([], "missing")


def test_main_daily_dominance_from_weekly_and_labels(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "weekly.csv").write_text(WEEKLY)
    (tmp_path / "daily.csv").write_text(DAILY)
    db = tmp_path / "store.sqlite"
    _store(db, [CUT - timedelta(days=1), CUT + timedelta(days=1)])
    args = ["--dir", str(tmp_path), "--db", str(db), "--top", "5"]
    # daily.csv has no _global row: dominance is the weekly ratio (7e11 / 1e12), within the weekly 7-day limit
    assert script.main(["--date", "2024-01-03", "--daily", *args], today=date(2026, 12, 3)) == 0
    out = capsys.readouterr().out
    assert "daily.csv: 2 rows, 0 unparsed, 2 coins, days 2024-01-02..2024-01-02, 0 without mcap, 0 without price" in out
    assert "collector: not used (date before 2026-11-02)" in out
    assert "dominance on 2024-01-01 (history): BTC 0.7000  ETH 0.2000" in out
    # a date after today: a note, and today's row is not read (the snapshot of CUT+1 = point CUT+2 is today's row)
    today = CUT + timedelta(days=1)
    assert script.main(["--date", (CUT + timedelta(days=5)).isoformat(), *args], today=today) == 0
    out = capsys.readouterr().out
    assert f"is after today ({today} UTC)" in out
    assert f"collector points {CUT}..{today}: 2 rows read, 1 coin x day points (1 coins, 1 with circulating supply), 1 global days" in out
    assert f"dominance on {CUT} (snapshot): BTC 0.6000" in out
    # --daily after the cutover: dominance of the weekly + snapshot merge comes from the snapshot
    assert script.main(["--date", (CUT + timedelta(days=2)).isoformat(), "--daily", *args], today=date(2026, 12, 3)) == 0
    assert f"dominance on {CUT + timedelta(days=2)} (snapshot): BTC 0.6000" in capsys.readouterr().out


def _ts(d: date, hh: int, mm: int = 0) -> int:
    return int(datetime(d.year, d.month, d.day, hh, mm, tzinfo=UTC).timestamp())


def test_snapshot_point_day_is_next_utc_day() -> None:
    d = date(2026, 11, 20)
    assert cu.snapshot_point_day(_ts(d, 23, 20)) == d + timedelta(days=1)
    assert cu.snapshot_point_day(_ts(d, 0, 0)) == d + timedelta(days=1)
    assert cu.snapshot_point_day(_ts(d, 10, 20)) == d + timedelta(days=1)


def test_snapshot_at_2320_hidden_on_its_day_visible_next_day() -> None:
    d = CUT + timedelta(days=5)
    hist = weeks("big", [500.0], start=CUT - timedelta(days=7))
    col = [
        CollectorRow("big", _ts(d - timedelta(days=1), 23, 20), 500.0, 1.0, circulating_supply=500.0),
        # "late" first appears in the snapshot taken at 23:20 on day d, with an unlock (supply doubles)
        CollectorRow("late", _ts(d, 23, 20), 9000.0, 3.0, circulating_supply=3000.0),
        CollectorRow("big", _ts(d, 23, 20), 500.0, 1.0, circulating_supply=1000.0),
        CollectorRow(cu.GLOBAL_ID, _ts(d - timedelta(days=1), 23, 20), 2000.0, 2000.0, btc_dominance=0.5, eth_dominance=0.1),
        CollectorRow(cu.GLOBAL_ID, _ts(d, 23, 20), 2100.0, 2100.0, btc_dominance=0.6, eth_dominance=0.2),
    ]
    m = cu.merge_series(hist, col)
    assert ids(cu.universe_at(m.series, d, 5)) == ["big"]
    assert ids(cu.universe_at(m.series, d + timedelta(days=1), 5)) == ["late", "big"]
    sup = cu.supply_series(m.series["big"], m.supply["big"])
    assert cu.supply_at(sup, d).supply == pytest.approx(500.0)
    assert cu.supply_at(sup, d + timedelta(days=1)).supply == pytest.approx(1000.0)
    assert cu.dominance_at(m.series, m.global_snaps, d).btc == pytest.approx(0.5)
    assert cu.dominance_at(m.series, m.global_snaps, d + timedelta(days=1)).btc == pytest.approx(0.6)


def test_merge_series_seam() -> None:
    hist = [
        CapPoint("tok", CUT - timedelta(days=7), 100.0, 1.0),
        CapPoint("tok", CUT, 111.0, 1.0),  # history on the cutover day: replaced by the collector
    ]
    col = [
        CollectorRow("tok", _ts(CUT - timedelta(days=2), 23, 20), 999.0, 1.0, circulating_supply=999.0),  # point CUT-1: dropped
        CollectorRow("tok", _ts(CUT - timedelta(days=1), 23, 20), 120.0, 1.0, circulating_supply=120.0),  # point CUT
        CollectorRow("tok", _ts(CUT, 10, 20), 125.0, 1.0, circulating_supply=125.0),
        CollectorRow("tok", _ts(CUT, 23, 20), 130.0, 1.0, circulating_supply=130.0),  # same point day, later ts: wins
    ]
    m = cu.merge_series(hist, list(reversed(col)))
    assert [(p.day, p.mcap_usd) for p in m.series["tok"]] == [
        (CUT - timedelta(days=7), 100.0),
        (CUT, 120.0),
        (CUT + timedelta(days=1), 130.0),
    ]
    assert [(s.day, s.circulating_supply) for s in m.supply["tok"]] == [(CUT, 120.0), (CUT + timedelta(days=1), 130.0)]
    sup = cu.supply_series(m.series["tok"], m.supply["tok"])
    assert [p.source for p in sup] == ["mcap_price", "snapshot", "snapshot"]


def test_merge_series_only_ids_keeps_universe_composition() -> None:
    hist = [CapPoint("perpcoin", CUT - timedelta(days=1), 100.0, 1.0)]
    col = [
        CollectorRow("perpcoin", _ts(CUT, 23, 20), 100.0, 1.0),
        CollectorRow("tether", _ts(CUT, 23, 20), 9000.0, 1.0),  # not in daily.csv: no perp
        CollectorRow(cu.GLOBAL_ID, _ts(CUT, 23, 20), 5000.0, 5000.0, btc_dominance=0.5),
    ]
    m = cu.merge_series(hist, col, only_ids={"perpcoin"})
    assert set(m.series) == {"perpcoin", cu.GLOBAL_ID}
    assert set(m.supply) == {"perpcoin"}
    assert len(m.global_snaps) == 1
    assert ids(cu.universe_at(m.series, CUT + timedelta(days=1), 5)) == ["perpcoin"]
    # without the filter the collector brings the whole top list in
    assert ids(cu.universe_at(cu.merge_series(hist, col).series, CUT + timedelta(days=1), 5)) == ["tether", "perpcoin"]
