"""Item 12б of IDEA-20261219-savage-system: the detector's C1 events of the forward (b) carry the same flags as the
item-12 runner (``scripts/verify_savage_new_window.py``) on the same minute; no R, no decision.

No network: the runtime is a fake whose USD-M 1m bars are a seeded random walk and whose ForexFactory feed is a few
synthetic rows, or both raise ``ProviderError``.
"""

from __future__ import annotations

import asyncio
import csv
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tradedesk.analytics import savage_detector as sd
from tradedesk.analytics import savage_setup_filter as ssf
from tradedesk.core.errors import ProviderError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import savage_detector as det  # noqa: E402
import verify_savage_new_window as vnw  # noqa: E402

DAY = date(2027, 1, 8)  # a Friday, winter time; the seed has NFP at 13:30 UTC (08:30 ET)
CK = sd.session_clock(DAY)
MIN = sd.MIN_MS
D0 = int(datetime(2027, 1, 7, tzinfo=UTC).timestamp()) // 60  # UTC days D-1 and D, as verify_savage_setup_filter.day_bars


def kline_rows() -> list[list]:
    """2880 USD-M 1m kline rows of UTC days D-1 and D: a seeded random walk (0.08 % a minute), as Binance strings."""
    rng = np.random.default_rng(20261228)
    rows, c = [], 95_000.0
    for i in range(2880):
        o = c
        c = round(o * (1 + rng.normal(0, 0.0008)), 1)
        h = round(max(o, c) * (1 + abs(rng.normal(0, 0.0003))), 1)
        lo = round(min(o, c) * (1 - abs(rng.normal(0, 0.0003))), 1)
        t = (D0 + i) * MIN
        rows.append([t, str(o), str(h), str(lo), str(c), "10.0", t + MIN - 1, "950000.0", 100, "5.0", "475000.0", "0"])
    return rows


def full_ohlc(rows: list[list]) -> ssf.Ohlc:
    """The runner's input: every bar of UTC days D-1 and D by minute (``sf.as_ohlc`` of ``sf.day_bars``)."""
    o, h, lo, c = ({int(r[0]) // MIN: float(r[i]) for r in rows} for i in (1, 2, 3, 4))
    return ssf.Ohlc(o, h, lo, c)


class FakeFutures:
    def __init__(self, rows: list[list] | None = None, err: BaseException | None = None) -> None:
        self.rows, self.err, self.calls = rows or [], err, []

    async def klines_range(self, symbol: str, interval: str, start: int, end: int, *, max_pages: int = 4) -> SimpleNamespace:
        self.calls.append((symbol, interval, start, end))
        if self.err:
            raise self.err
        return SimpleNamespace(data={"rows": [r for r in self.rows if start <= r[0] < end], "complete": True})


FEED = [
    {"title": "Bank Holiday", "country": "USD", "date": "2027-01-04T00:00:00-05:00", "impact": "Holiday"},
    {"title": "Non-Farm Employment Change", "country": "USD", "date": "2027-01-08T08:30:00-05:00", "impact": "High"},
    {"title": "UoM Consumer Sentiment", "country": "USD", "date": "2027-01-08T11:30:00-05:00", "impact": "High"},
    {"title": "Main Refinancing Rate", "country": "EUR", "date": "2027-01-08T09:00:00-05:00", "impact": "High"},
    {"title": "Unemployment Rate", "country": "USD", "date": "2027-01-08T08:30:00-05:00", "impact": "Medium"},
    {"title": "Trade Balance", "country": "CNY", "date": "2027-01-10T21:00:00-05:00", "impact": "Low"},
]


class FakeFF:
    def __init__(self, rows: list[dict] | None = None, err: BaseException | None = None) -> None:
        self.rows, self.err = rows if rows is not None else FEED, err

    async def this_week(self) -> SimpleNamespace:
        if self.err:
            raise self.err
        return SimpleNamespace(data=self.rows)


def evening(kind: str = "live") -> dict:
    return {"evening": {"asof": CK.evening, "factors": {"price": 1.0}, "missing": {}, "run_kind": kind}}


def read_csv(path: Path) -> list[dict]:
    with path.open() as fh:
        return list(csv.DictReader(fh))


NOW = CK.evening + 5 * MIN  # the 16:05 ET timer run


def test_c1_events_carry_the_runner_flags_on_the_same_minute(tmp_path: Path) -> None:
    rows = kline_rows()
    fut = FakeFutures(rows)
    rt = SimpleNamespace(binance_futures=fut, forexfactory=FakeFF())
    c1 = asyncio.run(det.c1_collect(DAY, NOW, rt))
    # The runner of item 12 on the full UTC days D-1 and D with the seed's releases: the same events and flags.
    want = vnw.event_rows(full_ohlc(rows), DAY, vnw.releases(), sd.HOLIDAYS)
    assert len(want) >= 3 and c1["n"] == len(want) and c1["k1m_missing"] == 0 and c1["missing"] == {}
    keys = ("minute", "side", "day", "pos24", "zone", "day_sign", "news", "dist", "dn")
    assert [{k: e[k] for k in keys} for e in c1["events"]] == [{k: e[k] for k in keys} for e in want]
    assert {e["zone"] for e in want} == {True, False} and {e["news"] for e in want} == {True, False}
    assert all(e["pos24"] is not None and e["dist"] is not None for e in want)
    a, z = ssf.et_minute(DAY, 6, 30), ssf.et_minute(DAY, 12, 30)
    assert all(a <= e["minute"] < z for e in want)
    assert fut.calls == [("BTCUSDT", "1m", (a - det.C1_LOOKBACK_MIN) * MIN, z * MIN)]  # USD-M, only the bars it reads
    # news_cal: the USD high-impact rows of the feed (NFP 13:30 UTC, sentiment 16:30 UTC), not the ECB or medium ones.
    nfp, uom = ssf.et_minute(DAY, 8, 30), ssf.et_minute(DAY, 11, 30)
    for e in c1["events"]:
        m = e["minute"]
        kinds = [k for r, k in ((nfp, "nfp"), (uom, "usd_other")) if m - 60 <= r <= m + 120]
        assert e["news_cal_kinds"] == ";".join(sorted(kinds)) and e["news_cal"] == bool(kinds) and e["news_cal_feed"] is True
    assert any(e["news_cal_kinds"] == "usd_other" for e in c1["events"])  # beyond the seed (CPI / NFP / FOMC)

    table = tmp_path / "t"
    for _ in range(2):  # a rerun of the same date and kind replaces its rows
        det.write_tables(table, DAY, evening(), [], c1)
    got = read_csv(table / det.C1_TABLE)
    assert len(got) == len(want)
    for r, e in zip(got, want, strict=True):
        assert r["date"] == "2027-01-08" and r["run_kind"] == "live" and r["t_utc"] == det.iso(e["minute"] * MIN)
        assert r["side"] == str(e["side"]) and r["in_zone"] == ("1" if e["zone"] else "0") and r["news"] == ("1" if e["news"] else "0")
        assert float(r["pos24"]) == pytest.approx(e["pos24"], abs=1e-6) and float(r["dist"]) == pytest.approx(e["dist"], abs=1e-6)
        assert r["day_events"] == str(len(want)) and r["missing"] == ""
        assert not {"r", "r_net", "gross", "decision"} & set(r)  # no outcome, no decision
    run_ids = {r["run_id"] for r in got}
    assert run_ids == {read_csv(table / "factors.csv")[0]["run_id"]}  # tied to the evening row of the same run
    det.write_tables(table, DAY, evening("backfill"), [], c1)  # the backfill has its own rows
    got = read_csv(table / det.C1_TABLE)
    assert [r["run_kind"] for r in got].count("live") == len(want) and [r["run_kind"] for r in got].count("backfill") == len(want)


def test_provider_failures_give_a_reason_and_keep_earlier_rows(tmp_path: Path) -> None:
    rows = kline_rows()
    table = tmp_path / "t"
    good = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=FakeFF())))
    det.write_tables(table, DAY, evening(), [], good)
    # The feed fails: news_cal falls back to the seed (the macro_calendar rule), said in missing and news_cal_feed.
    no_ff = SimpleNamespace(
        binance_futures=FakeFutures(rows), forexfactory=FakeFF(err=ProviderError("forexfactory", "rate_limited", "429"))
    )
    c1 = asyncio.run(det.c1_collect(DAY, NOW, no_ff))
    assert c1["n"] == good["n"] and c1["missing"]["news_cal_feed"].startswith("ForexFactory: rate_limited: 429;")
    html = ProviderError("forexfactory", "rate_limited", "HTTP 429: <!DOCTYPE html> <html>")
    assert asyncio.run(det.fetch_feed(SimpleNamespace(forexfactory=FakeFF(err=html)))) == ([], "rate_limited: HTTP 429")
    assert all(e["news_cal"] == e["news"] and e["news_cal_feed"] is False for e in c1["events"])
    # The bars fail: no event looked for, the reason in missing; a failed rerun keeps the rows already there.
    err = ProviderError("binance_futures", "rate_limited", "HTTP 429")
    bad = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(err=err), forexfactory=FakeFF())))
    want_bad = {"c1_bars": "1m USD-M bars: rate_limited: HTTP 429"}
    assert bad == {"events": [], "n": None, "k1m_missing": None, "news_cal_feed": None, "missing": want_bad}
    det.write_tables(table, DAY, evening(), [], bad)
    assert len(read_csv(table / det.C1_TABLE)) == good["n"]
    # With no row of that kind yet, the failure is one row with an empty t_utc and its reason.
    det.write_tables(table, DAY, evening("backfill"), [], bad)
    back = [r for r in read_csv(table / det.C1_TABLE) if r["run_kind"] == "backfill"]
    assert len(back) == 1 and back[0]["t_utc"] == "" and back[0]["day_events"] == "" and "rate_limited" in back[0]["missing"]


def test_gaps_and_a_day_without_events_are_rows_with_a_reason(tmp_path: Path) -> None:
    rows = kline_rows()
    hole = ssf.et_minute(DAY, 9, 0)
    gappy = [r for r in rows if not hole <= r[0] // MIN < hole + 5]
    c1 = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(gappy), forexfactory=FakeFF())))
    assert c1["k1m_missing"] == 5 and "5 of 1801 1m USD-M bars missing" in c1["missing"]["c1_bars"]
    want = vnw.event_rows(full_ohlc(gappy), DAY, vnw.releases(), sd.HOLIDAYS)
    assert [(e["minute"], e["pos24"], e["dist"]) for e in c1["events"]] == [(e["minute"], e["pos24"], e["dist"]) for e in want]
    flat = [[r[0], "95000.0", "95000.0", "95000.0", "95000.0", *r[5:]] for r in rows]  # no range: no C1 situation
    none = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(flat), forexfactory=FakeFF())))
    assert none["n"] == 0
    det.write_tables(tmp_path / "t", DAY, evening(), [], none)
    (r,) = read_csv(tmp_path / "t" / det.C1_TABLE)
    assert r["t_utc"] == "" and r["day_events"] == "0" and r["k1m_missing"] == "0"
    assert r["news_cal_feed"] == "1"  # known without events (review finding 7)


def test_main_writes_c1_rows_only_from_the_forward_start(tmp_path: Path) -> None:
    def args(day: str, now: str) -> list[str]:
        return ["--date", day, "--no-net", "--now", now, "--db", str(tmp_path / "none.sqlite"), "--coinglass-dir", str(tmp_path / "cg")] + [
            "--table-dir",
            str(tmp_path / "t"),
        ]

    assert det.main(args("2026-12-18", "2026-12-18T22:00:00+00:00")) == 0  # before 2026-12-28: not the forward
    assert not (tmp_path / "t" / det.C1_TABLE).exists()
    assert det.main(args("2027-01-08", "2027-01-08T19:00:00+00:00")) == 0  # 14:00 ET: no evening phase yet
    assert not (tmp_path / "t" / det.C1_TABLE).exists()
    assert det.main(args("2027-01-08", "2027-01-08T22:00:00+00:00")) == 0
    (r,) = read_csv(tmp_path / "t" / det.C1_TABLE)
    assert r["date"] == "2027-01-08" and r["t_utc"] == "" and "network off" in r["missing"]
    assert det.C1_FROM == vnw.FORWARD_FROM


def test_usd_releases_coverage_of_the_flag_window() -> None:
    lo, hi = ssf.et_minute(DAY, 5, 30), ssf.et_minute(DAY, 14, 29)
    rel, covered = det.usd_releases(FEED, [], lo, hi)
    assert rel == [(ssf.et_minute(DAY, 8, 30), "nfp"), (ssf.et_minute(DAY, 11, 30), "usd_other")] and covered
    # A feed of another week does not cover the day: the seed fills it.
    seed = [{"ts": ssf.et_minute(DAY, 8, 30) * 60, "kind": "nfp", "label": "US NFP", "impact": "high"}]
    later = [{**r, "date": (datetime.fromisoformat(r["date"]) + timedelta(days=7)).isoformat()} for r in FEED]
    rel, covered = det.usd_releases(later, seed, lo, hi)
    assert rel == [(ssf.et_minute(DAY, 8, 30), "nfp")] and not covered


@pytest.mark.parametrize("stamp", ["9999-12-31T23:00:00+00:00", "0001-01-01T00:30:00+05:00"])
def test_a_corrupt_feed_row_keeps_the_events_and_leaves_news_cal_unknown(tmp_path: Path, stamp: str) -> None:
    rows = kline_rows()
    lo, hi = ssf.et_minute(DAY, 5, 30), ssf.et_minute(DAY, 14, 29)
    bad_feed = [*FEED, {"date": stamp, "impact": "High", "country": "USD"}]
    with pytest.raises(OverflowError):  # the cause (review 12б, finding 1): it used to escape c1_collect
        det.usd_releases(bad_feed, [], lo, hi)
    rt = SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=FakeFF(bad_feed))
    c1 = asyncio.run(det.c1_collect(DAY, NOW, rt))
    want = vnw.event_rows(full_ohlc(rows), DAY, vnw.releases(), sd.HOLIDAYS)
    assert c1["n"] == len(want) >= 3 and c1["k1m_missing"] == 0 and c1["news_cal_feed"] is False
    assert [(e["minute"], e["pos24"], e["news"]) for e in c1["events"]] == [(e["minute"], e["pos24"], e["news"]) for e in want]
    assert all(e["news_cal"] is None and e["news_cal_kinds"] is None for e in c1["events"])  # unknown, not 0
    assert set(c1["missing"]) == {"news_cal"} and "OverflowError" in c1["missing"]["news_cal"]
    det.write_tables(tmp_path / "t", DAY, evening(), [], c1)
    got = read_csv(tmp_path / "t" / det.C1_TABLE)
    assert len(got) == len(want) and all(r["news_cal"] == "" and r["news_cal_feed"] == "0" and r["pos24"] != "" for r in got)


def _seed_until(tmp_path: Path, last: date) -> Path:
    """A copy of the events seed without the events after ``last`` (UTC)."""
    doc = json.loads(SEED.read_text())
    cut = int(datetime(last.year, last.month, last.day, 23, 59, tzinfo=UTC).timestamp())
    p = tmp_path / "seed.json"
    p.write_text(json.dumps({"events": [e for e in doc["events"] if int(e["ts"]) <= cut]}))
    return p


SEED, RELEASES = vnw.SEED_EVENTS, vnw.releases  # the unpatched ones (the default path of releases is bound at definition)


def _use_seed(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setattr(vnw, "SEED_EVENTS", path)
    monkeypatch.setattr(vnw, "releases", lambda: RELEASES(path))


def test_news_is_unknown_after_the_seed_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = kline_rows()
    _use_seed(monkeypatch, _seed_until(tmp_path, date(2027, 1, 5)))  # the real one ends 2027-12-10: DAY is past this one
    ff_down = FakeFF(err=ProviderError("forexfactory", "rate_limited", "429"))
    # The feed covers the day: news unknown (no seed), news_cal known from the feed alone.
    c1 = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=FakeFF())))
    # The cut seed's last event is the CPI of 2026-12-10: the seed "ends" at its last event, not at the cut.
    assert c1["n"] >= 3 and c1["missing"] == {"news_seed": "the events seed ends 2026-12-10; news unknown after it"}
    assert all(e["news"] is None and isinstance(e["news_cal"], bool) and e["news_cal_feed"] is True for e in c1["events"])
    assert any(e["news_cal"] for e in c1["events"])
    # Neither the feed nor the seed: both unknown, said in missing.
    c1 = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=ff_down)))
    assert all(e["news"] is None and e["news_cal"] is None and e["news_cal_kinds"] is None for e in c1["events"])
    assert c1["missing"]["news_cal_feed"] == "ForexFactory: rate_limited: 429; nor does the seed: news_cal unknown"
    det.write_tables(tmp_path / "t", DAY, evening(), [], c1)
    assert all(r["news"] == "" and r["news_cal"] == "" for r in read_csv(tmp_path / "t" / det.C1_TABLE))
    # The seed's last day itself is still covered.
    _use_seed(monkeypatch, _seed_until(tmp_path, DAY))
    c1 = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=ff_down)))
    assert "news_seed" not in c1["missing"] and all(isinstance(e["news"], bool) and e["news_cal"] == e["news"] for e in c1["events"])


def test_an_unreadable_seed_leaves_news_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = kline_rows()
    _use_seed(monkeypatch, tmp_path / "absent.json")
    c1 = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=FakeFF())))
    assert c1["missing"]["news_seed"].startswith("events seed: FileNotFoundError") and c1["n"] >= 3
    assert all(e["news"] is None and isinstance(e["news_cal"], bool) for e in c1["events"])  # the feed covers the day
    ff_down = FakeFF(err=ProviderError("forexfactory", "rate_limited", "429"))
    c1 = asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=ff_down)))
    assert all(e["news"] is None and e["news_cal"] is None for e in c1["events"]) and "news_cal unknown" in c1["missing"]["news_cal_feed"]


def test_an_unexpected_c1_failure_still_posts_and_writes_the_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def boom(*_: object) -> dict:
        raise RuntimeError("runner import failed")

    monkeypatch.setattr(det, "c1_collect", boom)
    t = tmp_path / "t"
    argv = ["--date", "2027-01-08", "--no-net", "--now", "2027-01-08T22:00:00+00:00", "--db", str(tmp_path / "none.sqlite")]
    assert det.main([*argv, "--coinglass-dir", str(tmp_path / "cg"), "--table-dir", str(t)]) == 0
    assert "Детектор Savage · BTC · 2027-01-08" in capsys.readouterr().out
    assert any(r["phase"] == "evening" for r in read_csv(t / "factors.csv"))
    (r,) = read_csv(t / det.C1_TABLE)
    assert r["t_utc"] == "" and r["day_events"] == "" and r["missing"] == "c1: RuntimeError: runner import failed"


def _c1_with(rows: list[list], ff: FakeFF | None = None) -> dict:
    return asyncio.run(det.c1_collect(DAY, NOW, SimpleNamespace(binance_futures=FakeFutures(rows), forexfactory=ff or FakeFF())))


def _gappy(rows: list[list], n: int) -> list[list]:
    hole = ssf.et_minute(DAY, 9, 0)
    return [r for r in rows if not hole <= r[0] // MIN < hole + n]


FF_429 = ProviderError("forexfactory", "rate_limited", "429")


@pytest.mark.parametrize("defect", ["k1m_missing", "news_cal_feed"])
def test_a_defective_rerun_keeps_complete_rows(tmp_path: Path, defect: str) -> None:
    """Review 12б finding 4: a manual rerun after a REST gap or a ForexFactory 429 must not replace the complete live
    rows of the day (H3 is judged on run_kind live only)."""
    rows = kline_rows()
    good = _c1_with(rows)
    assert det.c1_complete([good])
    table = tmp_path / "t"
    det.write_tables(table, DAY, evening(), [], good)
    before = (table / det.C1_TABLE).read_text()
    bad = _c1_with(_gappy(rows, 2)) if defect == "k1m_missing" else _c1_with(rows, FakeFF(err=FF_429))
    assert bad["n"] is not None and (bad["k1m_missing"] == 2 if defect == "k1m_missing" else bad["news_cal_feed"] is False)
    det.write_tables(table, DAY, evening(), [], bad)
    assert (table / det.C1_TABLE).read_text() == before  # unchanged, run_id included
    assert len(read_csv(table / "factors.csv")) == 1  # the evening row is still written
    # Another run_kind has no rows yet: the defective run's rows are written there.
    det.write_tables(table, DAY, evening("backfill"), [], bad)
    back = [r for r in read_csv(table / det.C1_TABLE) if r["run_kind"] == "backfill"]
    live = [r for r in read_csv(table / det.C1_TABLE) if r["run_kind"] == "live"]
    assert len(back) == bad["n"] and len(live) == good["n"] and all(r["k1m_missing"] == "0" for r in live)


@pytest.mark.parametrize("defect", ["k1m_missing", "news_cal_feed"])
def test_a_complete_rerun_replaces_defective_rows(tmp_path: Path, defect: str) -> None:
    rows = kline_rows()
    bad = _c1_with(_gappy(rows, 2)) if defect == "k1m_missing" else _c1_with(rows, FakeFF(err=FF_429))
    table = tmp_path / "t"
    det.write_tables(table, DAY, evening(), [], bad)
    good = _c1_with(rows)
    det.write_tables(table, DAY, evening(), [], good)
    got = read_csv(table / det.C1_TABLE)
    assert len(got) == good["n"] and all(r["k1m_missing"] == "0" and r["news_cal_feed"] == "1" for r in got)
    assert {r["run_id"] for r in got} == {read_csv(table / "factors.csv")[0]["run_id"]}
    # Defective over defective is replaced as before: the latest run wins.
    other = tmp_path / "u"
    det.write_tables(other, DAY, evening(), [], bad)
    worse = _c1_with(_gappy(rows, 3))
    det.write_tables(other, DAY, evening(), [], worse)
    assert {r["k1m_missing"] for r in read_csv(other / det.C1_TABLE)} == {"3"}


def test_c1_complete_reads_table_cells_and_collect_output() -> None:
    assert det.c1_complete([{"k1m_missing": "0", "news_cal_feed": "1"}, {"k1m_missing": "0", "news_cal_feed": "1"}])
    assert not det.c1_complete([{"k1m_missing": "0", "news_cal_feed": "1"}, {"k1m_missing": "2", "news_cal_feed": "1"}])
    assert not det.c1_complete([{"k1m_missing": "0", "news_cal_feed": ""}])  # a failed run's row is not complete
    assert not det.c1_complete([])
    assert det.c1_complete([{"k1m_missing": 0, "news_cal_feed": True}])
    assert not det.c1_complete([{"k1m_missing": 0, "news_cal_feed": False}])


def test_an_unreadable_c1_table_is_moved_aside_by_a_defective_run(tmp_path: Path) -> None:
    table = tmp_path / "t"
    table.mkdir()
    (table / det.C1_TABLE).write_bytes(b"\xff\xfe not utf-8")
    bad = _c1_with(kline_rows(), FakeFF(err=FF_429))
    det.write_tables(table, DAY, evening(), [], bad)
    assert len(read_csv(table / det.C1_TABLE)) == bad["n"]
    assert len(list(table.glob(f"{det.C1_TABLE}.corrupt-*"))) == 1


def test_a_hung_c1_collect_times_out_and_the_post_and_factors_still_go_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review 12б finding 5: c1_collect runs under its own budget; past it the C1 row carries the timeout reason."""

    async def hang(*_: object) -> dict:
        await asyncio.sleep(3600)
        return {}

    monkeypatch.setattr(det, "c1_collect", hang)
    monkeypatch.setattr(det, "C1_BUDGET_S", 0.05)
    t = tmp_path / "t"
    argv = ["--date", "2027-01-08", "--no-net", "--now", "2027-01-08T22:00:00+00:00", "--db", str(tmp_path / "none.sqlite")]
    assert det.main([*argv, "--coinglass-dir", str(tmp_path / "cg"), "--table-dir", str(t)]) == 0
    assert "Детектор Savage · BTC · 2027-01-08" in capsys.readouterr().out
    assert any(r["phase"] == "evening" for r in read_csv(t / "factors.csv"))
    (r,) = read_csv(t / det.C1_TABLE)
    assert r["t_utc"] == "" and r["day_events"] == "" and r["missing"] == "c1: TimeoutError: no C1 events in 0.05 s"


def test_a_timeout_inside_c1_collect_keeps_its_own_reason_when_the_budget_is_not_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review C 29.12 finding 1: a socket/httpx TimeoutError inside c1_collect is not an expired C1 budget."""

    async def read_timeout(*_: object) -> dict:
        raise TimeoutError("read timed out")

    monkeypatch.setattr(det, "c1_collect", read_timeout)
    monkeypatch.setattr(det, "C1_BUDGET_S", 60)
    t = tmp_path / "t"
    argv = ["--date", "2027-01-08", "--no-net", "--now", "2027-01-08T22:00:00+00:00", "--db", str(tmp_path / "none.sqlite")]
    assert det.main([*argv, "--coinglass-dir", str(tmp_path / "cg"), "--table-dir", str(t)]) == 0
    (r,) = read_csv(t / det.C1_TABLE)
    assert r["t_utc"] == "" and r["missing"] == "c1: TimeoutError: read timed out"
