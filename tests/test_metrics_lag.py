"""Item 632: verify_savage_confluence, verify_taker_imbalance and verify_nyse_dump time each cached ``metrics`` file by
its own stamp lag (scripts/_metrics_lag.py) and warn when they have to fall back to the first-version rule.

Real sample: BTCUSDT 2025-10-10 18:00-23:55 UTC, the first archive version and the reissued one (rows from the switch
on stamped 5 min later) with the 1m closes of that evening (tests/fixtures, 2026-12-24)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import _metrics_lag as ml  # noqa: E402
import verify_nyse_dump as vnd  # noqa: E402
import verify_savage_confluence as vsc  # noqa: E402
import verify_taker_imbalance as vti  # noqa: E402

from tradedesk.analytics.oi_flush import OBS_LAG_MS, archive_obs_times  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2025-10-10_18-24_old-vs-reissued_2026-12-24.json"
MIN, M5 = 60_000, 300_000
DAY0 = int(datetime(2025, 10, 10, tzinfo=UTC).timestamp() * 1000)


def _fx() -> dict:
    return json.loads(FIX.read_text())


def _k1m() -> tuple[np.ndarray, np.ndarray]:
    k = np.array(_fx()["k1m"], dtype=float)
    return k[:, 0].astype(np.int64), k[:, 1]


def _k5m() -> tuple[np.ndarray, np.ndarray]:
    """5m bars from the 1m closes: the bar opening at T closes with the 1m bar opening at T + 4 min."""
    t1, c1 = _k1m()
    close = dict(zip(t1.tolist(), c1.tolist(), strict=True))
    t5 = np.arange(t1[0] - t1[0] % M5, t1[-1] + 1, M5, dtype=np.int64)
    return t5, np.array([close.get(int(t) + 4 * MIN, np.nan) for t in t5])


def _create(rows: list[list[float]]) -> np.ndarray:
    return np.array([r[0] for r in rows], dtype=np.int64)


def _same_snapshots(a: dict[int, float], b: dict[int, float]) -> tuple[int, float]:
    """(observation times both series have, share of them where the two values agree)."""
    common = sorted(set(a) & set(b))
    return len(common), sum(a[t] == b[t] for t in common) / max(1, len(common))


# ---------------------------------------------------------------- the shared helper


@pytest.mark.parametrize("bars", ["1m", "5m"])
def test_each_version_is_timed_by_its_own_lag(bars):
    fx = _fx()
    t, c = _k1m() if bars == "1m" else _k5m()
    lags = ml.MetricsLags(MIN if bars == "1m" else M5)
    old = lags.times("old", fx["metrics_old"], 1, t, c)
    new = lags.times("new", fx["metrics_reissued"], 1, t, c)
    assert old.tolist() == (_create(fx["metrics_old"]) + OBS_LAG_MS).tolist()
    assert new.tolist() == _create(fx["metrics_reissued"]).tolist()  # reissued: snapshot AT create_time
    assert dict(lags.measured) == {0: 1, OBS_LAG_MS: 1}
    assert lags.warning() is None
    assert lags.lines() == ["stamp lag measured per metrics file (oi_flush.stamp_lag): 0 min: 1, 5 min: 1"]


def test_bars_outside_the_day_are_sliced_away():
    fx = _fx()
    t, c = _k5m()
    far = np.arange(t[0] - 400 * M5, t[0], M5, dtype=np.int64)  # earlier bars with a nonsense price
    lags = ml.MetricsLags(M5)
    got = lags.times("new", fx["metrics_reissued"], 1, np.r_[far, t], np.r_[np.full(far.size, 1.0), c])
    assert got.tolist() == _create(fx["metrics_reissued"]).tolist()


def test_no_lag_is_never_silent():
    fx = _fx()
    t, c = _k1m()
    lags = ml.MetricsLags()
    legacy = [r[:1] + [r[1]] for r in fx["metrics_reissued"]]  # [create, value]: a cache without OI columns
    got = lags.times("BTCUSDT 2025-10-10", legacy, 1, t, c)
    assert got is not None
    assert got.tolist() == archive_obs_times(_create(legacy)).tolist()  # cannot measure: the old rule, but not silent
    few = fx["metrics_reissued"][:10]  # 10 rows: undecided vote
    assert lags.times("BTCUSDT 2025-10-11", few, 1, t, c) is None  # left out, never timed by the old rule
    no_bars = lags.times("BTCUSDT 2025-10-12", fx["metrics_old"], 1, t[:0], c[:0])
    assert no_bars is None
    lags.times("ok", fx["metrics_old"], 1, t, c)
    w = lags.warning()
    assert w is not None and w.startswith("WARNING stamp lag: 3 of 4 metrics files not timed by their own lag: ")
    assert "1 without OI columns (cached before 2026-12-29), timed by the first-version rule" in w
    assert "e.g. BTCUSDT 2025-10-10;" in w
    assert "2 left out, undecided vote" in w and "e.g. BTCUSDT 2025-10-11, BTCUSDT 2025-10-12" in w
    assert lags.lines()[1] == w
    s = lags.summary()
    assert s["measured_min"] == {"5": 1} and s["warning"] == w
    assert s["unmeasured"] == {
        "no_oi": {"n": 1, "first": ["BTCUSDT 2025-10-10"]},
        "undecided": {"n": 2, "first": ["BTCUSDT 2025-10-11", "BTCUSDT 2025-10-12"]},
    }
    json.dumps(s)  # stored in the taker panel's meta


# ---------------------------------------------------------------- verify_savage_confluence.load_metrics


def _savage_cache(tmp: Path, rows: list[list]) -> Path:
    (tmp / "metrics" / "BTCUSDT").mkdir(parents=True)
    (tmp / "metrics" / "BTCUSDT" / "2025-10.json").write_text(json.dumps({"2025-10-10": rows}))
    return tmp


def _savage(tmp: Path, rows: list[list], lags: ml.MetricsLags) -> dict[int, float]:
    t, c = _k5m()
    k, x = vsc.load_metrics(_savage_cache(tmp, rows), "BTCUSDT", t, c, lags)
    assert np.all(np.diff(k) > 0)
    return dict(zip(k.tolist(), x.tolist(), strict=True))


def test_savage_old_and_reissued_files_give_the_same_series(tmp_path):
    fx = _fx()
    # cached row: [create, count_long_short_ratio, OI, OI value]; the OI stands in for the ratio to follow the snapshot
    lags = ml.MetricsLags(vsc.sc.BAR_MS)
    old = _savage(tmp_path / "a", [[r[0], r[1], r[1], r[2]] for r in fx["metrics_old"]], lags)
    new = _savage(tmp_path / "b", [[r[0], r[1], r[1], r[2]] for r in fx["metrics_reissued"]], lags)
    n, share = _same_snapshots(old, new)
    assert n >= 70 and share > 0.95
    assert lags.warning() is None and dict(lags.measured) == {0: 1, OBS_LAG_MS: 1}
    legacy = ml.MetricsLags(vsc.sc.BAR_MS)  # the reissued file cached before 2026-12-29: no OI columns
    shifted = _savage(tmp_path / "c", [[r[0], r[1]] for r in fx["metrics_reissued"]], legacy)
    assert _same_snapshots(old, shifted)[1] < 0.5  # the first-version rule observes it 5 min late
    assert "1 without OI columns" in (legacy.warning() or "")
    few = ml.MetricsLags(vsc.sc.BAR_MS)  # 15 rows: undecided, the day is left out
    assert _savage(tmp_path / "d", [[r[0], r[1], r[1], r[2]] for r in fx["metrics_reissued"][30:45]], few) == {}
    assert "1 left out, undecided vote" in (few.warning() or "") and "BTCUSDT 2025-10-10" in (few.warning() or "")


def test_savage_fetch_keeps_the_oi_columns():
    row = [1760119200000.0, 93676.154, 11018567004.29, 1.1, 1.2, float("nan"), 0.9]
    assert [[int(row[0]), *(None if row[j] != row[j] else row[j] for j in (vsc.CLSR, vsc.OI, vsc.OI + 1))]] == [
        [1760119200000, None, 93676.154, 11018567004.29]
    ]
    assert vsc.OI_CACHED == 2


# ---------------------------------------------------------------- verify_taker_imbalance.load_metrics


def _taker(tmp: Path, rows: list[list], lags: ml.MetricsLags) -> tuple[dict[int, float], tuple]:
    (tmp / "metrics" / "ETHUSDT").mkdir(parents=True)
    (tmp / "metrics" / "ETHUSDT" / "2025-10-10.json").write_text(json.dumps({"n_rows": len(rows), "rows": rows}))
    (tmp / "metrics" / "ETHUSDT" / "2025-10-11.json").write_text("null")  # a day the archive does not have
    t, c = _k5m()
    obs, r, fin, nday = vti.load_metrics(tmp, "ETHUSDT", t, c, lags)
    assert np.all(np.diff(obs) > 0)
    return dict(zip(obs.tolist(), r.tolist(), strict=True)), (dict(fin), dict(nday))


def test_taker_old_and_reissued_files_give_the_same_series(tmp_path):
    fx = _fx()
    real = [[r[0], 1.1, 2.2, 3.3, 4.4, 5.5, float("nan")] for r in fx["metrics_old"][:2]]
    assert vti.compact(real)["rows"] == [[int(r[0]), None, 1.1, 2.2] for r in real]  # fetch keeps OI, OI value
    lags = ml.MetricsLags(vti.ta.M5_MS)
    old, cnt = _taker(tmp_path / "a", [[r[0], r[1], r[1], r[2]] for r in fx["metrics_old"]], lags)
    new, _ = _taker(tmp_path / "b", [[r[0], r[1], r[1], r[2]] for r in fx["metrics_reissued"]], lags)
    n, share = _same_snapshots(old, new)
    assert n >= 70 and share > 0.95
    assert cnt == ({"2025Q4": 72}, {"2025Q4": 1})
    assert lags.warning() is None
    legacy = ml.MetricsLags(vti.ta.M5_MS)
    shifted, _ = _taker(tmp_path / "c", [[r[0], r[1]] for r in fx["metrics_reissued"]], legacy)
    assert _same_snapshots(old, shifted)[1] < 0.5
    assert "1 without OI columns" in (legacy.warning() or "")
    few = ml.MetricsLags(vti.ta.M5_MS)  # undecided: left out and not counted as a day with a file
    assert _taker(tmp_path / "d", [[r[0], r[1], r[1], r[2]] for r in fx["metrics_reissued"][30:45]], few) == ({}, ({}, {}))
    assert "1 left out, undecided vote" in (few.warning() or "")


def test_taker_report_warns_on_a_panel_built_before_per_file_lags(capsys):
    assert vti.stamp_lag_note({"meta": {"uni": []}})["warning"] == vti.OLD_PANEL
    lags = ml.MetricsLags(vti.ta.M5_MS)
    note = vti.stamp_lag_note({"meta": {"stamp_lag": lags.summary()}})
    assert note["warning"] is None
    out = capsys.readouterr().out
    assert vti.OLD_PANEL in out and out.count("WARNING") == 1


# ---------------------------------------------------------------- verify_nyse_dump.oi_change


def _nyse(tmp: Path, rows: list[list], monkeypatch: pytest.MonkeyPatch) -> tuple[float | None, ml.MetricsLags]:
    (tmp / "oi").mkdir(parents=True)
    (tmp / "oi" / "BTCUSDT_2025-10-10.json").write_text(json.dumps(rows))
    n = 2 * 1440
    um = np.full((n, 6), np.nan)
    t1, c1 = _k1m()
    um[(t1 - DAY0) // MIN, 3] = c1
    lags = ml.MetricsLags()
    for name, v in (("CACHE", tmp), ("T0", DAY0), ("N", n), ("_oi", {}), ("LAGS", lags)):
        monkeypatch.setattr(vnd, name, v)
    z = vnd.Sym("BTCUSDT", um, np.full(n, np.nan))
    return vnd.oi_change(z, DAY0 + 21 * 3_600_000, DAY0 + (21 * 60 + 25) * MIN), lags  # into the 21:20 cascade bar


def test_nyse_dump_old_and_reissued_files_give_the_same_oi_change(tmp_path, monkeypatch):
    fx = _fx()
    old, lo = _nyse(tmp_path / "a", fx["metrics_old"], monkeypatch)
    new, ln = _nyse(tmp_path / "b", fx["metrics_reissued"], monkeypatch)
    assert old is not None and new == pytest.approx(old)
    assert dict(lo.measured) == {OBS_LAG_MS: 1} and dict(ln.measured) == {0: 1} and ln.warning() is None
    shifted, legacy = _nyse(tmp_path / "c", [r[:2] for r in fx["metrics_reissued"]], monkeypatch)
    assert shifted != pytest.approx(old)  # first-version rule on the reissued file: 5 min off
    assert "1 without OI columns" in (legacy.warning() or "") and "BTCUSDT 2025-10-10" in (legacy.warning() or "")
    few, lf = _nyse(tmp_path / "d", fx["metrics_reissued"][30:45], monkeypatch)  # 20:30-21:40, undecided
    assert few is None and "1 left out, undecided vote" in (lf.warning() or "")


# ---------------------------------------------------------------- verify_oi_liquidation_flush.load_metrics (item 668)


def _vol(tmp: Path, rows: list[list], lags: ml.MetricsLags) -> tuple[dict[int, float], int, int]:
    import verify_oi_liquidation_flush as vol  # noqa: PLC0415  (imports the server; only these tests need it)

    t, c = _k5m()
    ok = np.isfinite(c)
    (tmp / "k5m" / "BTCUSDT").mkdir(parents=True)
    bars = [[int(a), b, b, b, b, 0.0, 0.0] for a, b in zip(t[ok].tolist(), c[ok].tolist(), strict=True)]
    (tmp / "k5m" / "BTCUSDT" / "2025-10.json").write_text(json.dumps(bars))
    (tmp / "metrics" / "BTCUSDT").mkdir(parents=True)
    (tmp / "metrics" / "BTCUSDT" / "2025-10-10.json").write_text(json.dumps(rows))
    (tmp / "metrics" / "BTCUSDT" / "2025-10-11.json").write_text("null")  # a day the archive does not have
    timed: dict = {}
    obs, create, oi, _val, nf, nmiss = vol.load_metrics(tmp, "BTCUSDT", ["2025-10-10", "2025-10-11"], vol.Opens(tmp), lags, timed)
    assert np.all(np.diff(create) > 0) and np.all(np.diff(obs) > 0)
    vol.load_metrics(tmp, "BTCUSDT", ["2025-10-10"], vol.Opens(tmp), lags, timed)  # a file read again is counted once
    return dict(zip(obs.tolist(), oi.tolist(), strict=True)), nf, nmiss


def test_oi_liquidation_flush_old_and_reissued_files_give_the_same_series(tmp_path):
    fx = _fx()
    lags = ml.MetricsLags(M5)
    old, nf, nmiss = _vol(tmp_path / "a", fx["metrics_old"], lags)
    new, _, _ = _vol(tmp_path / "b", fx["metrics_reissued"], lags)
    n, share = _same_snapshots(old, new)
    assert n >= 70 and share > 0.95 and (nf, nmiss) == (2, 1)
    assert dict(lags.measured) == {0: 1, OBS_LAG_MS: 1} and lags.warning() is None
    # the v2 rule (archive_obs_times) on the reissued file: observed 5 min late, not the same snapshots
    rule = dict(zip(archive_obs_times(_create(fx["metrics_reissued"])).tolist(), [r[1] for r in fx["metrics_reissued"]], strict=True))
    assert _same_snapshots(old, rule)[1] < 0.5
    few = ml.MetricsLags(M5)  # undecided: the file is left out like an absent one
    assert _vol(tmp_path / "c", fx["metrics_reissued"][30:45], few) == ({}, 2, 1)
    assert "1 left out, undecided vote" in (few.warning() or "") and "BTCUSDT 2025-10-10" in (few.warning() or "")


def test_oi_liquidation_flush_counts_files_of_a_month_without_5m_bars(tmp_path):
    """Item 672 (a): an event on the 1st reads the previous month's file; without 5m bars there it is left out, is not
    in ``missing``, and stage 0 counts the event as one that lost its ΔOI."""
    import verify_oi_liquidation_flush as vol  # noqa: PLC0415

    fx = _fx()
    _vol(tmp_path, fx["metrics_old"], ml.MetricsLags(M5))  # k5m only for 2025-10
    (tmp_path / "metrics" / "BTCUSDT" / "2025-09-30.json").write_text(json.dumps(fx["metrics_old"]))
    lags, timed, no_bars = ml.MetricsLags(M5), {}, set()
    days = ["2025-09-30", "2025-10-10"]
    obs, _c, _oi, _v, nf, nmiss = vol.load_metrics(tmp_path, "BTCUSDT", days, vol.Opens(tmp_path), lags, timed, no_bars)
    assert no_bars == {("BTCUSDT", "2025-09-30")} and (nf, nmiss) == (2, 0)
    assert obs.size == len(fx["metrics_old"])  # the October file is still timed by its own lag
    assert dict(lags.measured) == {OBS_LAG_MS: 1} and "1 left out, undecided vote" in (lags.warning() or "")
    vol.load_metrics(tmp_path, "BTCUSDT", ["2025-10-10"], vol.Opens(tmp_path), lags, timed, no_bars)
    assert no_bars == {("BTCUSDT", "2025-09-30")}  # a decided file never lands there

    rows = [
        {"status": "missing", "metric_files_no_bars": 1},
        {"status": "missing", "metric_files_no_bars": 0},
        {"status": "ok", "metric_files_no_bars": 1},  # the file of the other day was enough
        {"status": "ok", "metric_files_no_bars": 0},
    ]
    line = vol.no_bars_line(rows)
    assert "втратили ΔOI через файл metrics без 5m-барів у кеші" in line and ": 1 (подій з таким файлом: 2;" in line
    old = vol.no_bars_line([{"status": "missing"}])  # a table built before item 672
    assert old.startswith("- WARNING") and vol.TABLE in old


# ---------------------------------------------------------------- verify_oi_depth_fragility.known_number (item 672 b)


def _known(tmp: Path, klines, capsys) -> str:
    import asyncio  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    import verify_oi_depth_fragility as vodf  # noqa: PLC0415

    (tmp / "listing").mkdir(parents=True)
    (tmp / "listing" / "BTCUSDT.json").write_text(json.dumps(["2025-10-09", "2025-10-10"]))
    seen: dict = {}

    async def metrics(sym, day, **kw):
        return SimpleNamespace(data=_fx()["metrics_old"])

    async def k1m(sym, interval, day, **kw):
        seen.update(day=day, **kw)
        if isinstance(klines, Exception):
            raise klines
        return SimpleNamespace(data=klines)

    async def oi_hist(sym, period, limit):
        return SimpleNamespace(data=[{"timestamp": DAY0, "sumOpenInterestValue": "9e9"}])

    rt = SimpleNamespace(
        binance_vision=SimpleNamespace(um_metrics_daily=metrics, um_klines_daily=k1m),
        binance_futures=SimpleNamespace(open_interest_hist=oi_hist),
    )
    asyncio.run(vodf.known_number(rt, tmp))
    assert seen == {"day": "2025-10-10", "expect_404": True}  # a fresh day not yet published is not a health failure
    return capsys.readouterr().out


@pytest.mark.parametrize("klines", ["error", []])
def test_depth_fragility_known_number_survives_a_missing_1m_day(tmp_path, capsys, klines):
    from tradedesk.core.errors import ProviderError  # noqa: PLC0415

    bad = ProviderError("binance_vision", "data_unavailable", "404") if klines == "error" else klines
    out = _known(tmp_path, bad, capsys)
    assert "known number: WARNING 1m klines of BTCUSDT 2025-10-10 " in out and "stamp lag not measured" in out
    assert "known number: BTCUSDT OI archive 2025-10-10 close nan bn USDT; API 1d row at 2025-10-10 00:00 9.000 bn" in out


def test_depth_fragility_known_number_measures_the_lag(tmp_path, capsys):
    t, c = _k1m()
    out = _known(tmp_path, [[int(a), b, b, b, b] for a, b in zip(t.tolist(), c.tolist(), strict=True)], capsys)
    assert "WARNING" not in out
    assert f"known number: stamp lag of the BTCUSDT 2025-10-10 file {OBS_LAG_MS} ms" in out
    assert "known number: BTCUSDT OI archive 2025-10-10 close nan" not in out
