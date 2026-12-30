"""Our aggregated spot depth (IDEA-20261219-savage-system item 17): the per-minute sum of bids minus asks in USD over
spot venues on a hand-computed example, the CoinGlass poll reader, the calibration statistics, and both scripts on a
temp store and temp CoinGlass files. No network."""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from tradedesk.analytics import agg_spot_depth as asd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import agg_spot_depth as script  # noqa: E402
import agg_spot_depth_calibration as calib  # noqa: E402


def _row(venue, symbol, ts, mid, b, a, view):
    """``b`` / ``a``: coins at the three bands (0.5, 1, 2 %); ``view``: (bid_view, ask_view)."""
    return {
        "venue": venue, "symbol": symbol, "ts": ts, "mid": mid,
        "bid_05": b[0], "bid_1": b[1], "bid_2": b[2], "ask_05": a[0], "ask_1": a[1], "ask_2": a[2],
        "bid_view": view[0], "ask_view": view[1],
    }  # fmt: skip


ROWS = [
    _row("binance", "BTCUSDT", 600, 100.0, (2, 3, 4), (1, 2, 5), (0.006, 0.03)),  # +-1 / 2 % cut on the bid side
    _row("bybit_spot", "BTCUSDT", 600, 102.0, (1, 2, 3), (1, 1, 3), (0.025, 0.025)),  # reaches every band
    _row("okx", "BTC-USDT", 600, 101.0, (1, 1, 1), (2, 2, 2), (0.003, 0.003)),  # every band cut
    _row("binanceusdm", "BTCUSDT", 600, 100.0, (50, 50, 50), (0, 0, 0), (0.03, 0.03)),  # a perp: not spot
    _row("binance", "ETHUSDT", 600, 10.0, (50, 50, 50), (0, 0, 0), (0.03, 0.03)),  # another base
    _row("coinbase", "BTC-USD", 660, 100.0, (1, None, 3), (0, None, 1), (0.025, 0.025)),  # NULL +-1 % band
    _row("binance", "BTCUSDT", 720, 100.0, (9, 9, 9), (0, 0, 0), (0.03, 0.03)),  # minute not complete at now = 770
]


def test_base_of():
    assert [asd.base_of(s) for s in ("BTCUSDT", "BTC-USD", "btc-usdt", "ETHUSDC", "USDT")] == ["BTC", "BTC", "BTC", "ETH", "USDT"]


def test_aggregate_hand_computed():
    """The default cut='narrow': a cut venue counts at its widest stored band both sides reach (review 30.12, p. 2)."""
    out = asd.aggregate(ROWS, now=770)
    assert [r["ts"] for r in out] == [600, 660]  # 720 + 60 > 770: still running
    m = out[0]
    assert m["venues"] == ["binance", "bybit_spot", "okx"]
    # +-0.5 %: binance 2x100 / 1x100 (reach 0.6 %), bybit 1x102 / 1x102; okx reaches 0.3 %: no band fits, left out
    assert (m["bid_usd_05"], m["ask_usd_05"], m["delta_usd_05"]) == pytest.approx((302.0, 202.0, 100.0))
    assert m["venues_05"] == ["binance", "bybit_spot"] and m["cut_05"] == ["okx"]
    # +-1 %: binance cut on the bid side -> its +-0.5 % on both sides 200 / 100 (not 300 / 200), bybit 204 / 102
    assert (m["bid_usd_1"], m["ask_usd_1"], m["delta_usd_1"]) == pytest.approx((404.0, 202.0, 202.0))
    assert m["venues_1"] == ["binance", "bybit_spot"] and m["cut_1"] == ["binance", "okx"]
    # +-2 %: binance 200 / 100 again (not 400 / 500: its ask side saw 3 % while the bids stopped at 0.6 %), bybit 306 / 306
    assert m["delta_usd_2"] == pytest.approx(506.0 - 406.0)
    cb = out[1]
    assert cb["venues"] == ["coinbase"] and cb["delta_usd_05"] == pytest.approx(100.0)
    assert cb["bid_usd_1"] is None and cb["delta_usd_1"] is None and cb["venues_1"] == []  # NULL band: not counted
    assert cb["delta_usd_2"] == pytest.approx(200.0) and cb["cut_2"] == []


def test_aggregate_visible_mode_sums_what_each_side_shows():
    m = asd.aggregate(ROWS, now=770, cut="visible")[0]
    # +-0.5 %: binance 2x100 / 1x100, bybit 1x102 / 1x102, okx 1x101 / 2x101 (cut, still counted)
    assert (m["bid_usd_05"], m["ask_usd_05"], m["delta_usd_05"]) == pytest.approx((403.0, 404.0, -1.0))
    assert m["venues_05"] == ["binance", "bybit_spot", "okx"] and m["cut_05"] == ["okx"]
    # +-1 %: binance 300 / 200 (cut), bybit 204 / 102, okx 101 / 202 (cut)
    assert (m["bid_usd_1"], m["ask_usd_1"], m["delta_usd_1"]) == pytest.approx((605.0, 504.0, 101.0))
    assert m["cut_1"] == ["binance", "okx"]
    # +-2 %: binance 400 / 500, bybit 306 / 306, okx 101 / 202
    assert m["delta_usd_2"] == pytest.approx(807.0 - 1008.0)


def test_aggregate_narrow_leaves_out_a_venue_whose_narrower_band_is_null_or_view_unknown():
    rows = [
        _row("coinbase", "BTC-USD", 0, 100.0, (1, None, 3), (0, None, 1), (0.015, 0.03)),  # +-2 % cut, +-1 % NULL
        _row("okx", "BTC-USDT", 0, 100.0, (1, 1, 1), (0, 0, 0), (None, 0.03)),  # no bid view: cut everywhere
    ]
    m = asd.aggregate(rows, now=1_000)[0]
    assert m["delta_usd_2"] is None and m["venues_2"] == [] and m["cut_2"] == ["coinbase", "okx"]
    assert m["venues_05"] == ["coinbase"] and m["cut_05"] == ["okx"]
    with pytest.raises(ValueError, match="cut must be one of"):
        asd.aggregate(rows, now=1_000, cut="full")


def test_aggregate_drop_and_venue_choice():
    m = asd.aggregate(ROWS, now=770, cut="drop")[0]
    assert m["delta_usd_05"] == pytest.approx((200 + 102) - (100 + 102))  # okx left out
    assert m["venues_05"] == ["binance", "bybit_spot"] and m["cut_05"] == ["okx"]
    assert m["delta_usd_1"] == pytest.approx(204.0 - 102.0) and m["venues_1"] == ["bybit_spot"]
    only = asd.aggregate(ROWS, now=770, venues=("binance",))
    assert [r["ts"] for r in only] == [600] and only[0]["delta_usd_05"] == pytest.approx(100.0)
    eth = asd.aggregate(ROWS, now=10_000, base="eth")
    assert len(eth) == 1 and eth[0]["delta_usd_2"] == pytest.approx(500.0)
    bad = [_row("binance", "BTCUSDT", 0, 0.0, (1, 1, 1), (0, 0, 0), (0.03, 0.03))]  # no usable mid
    assert asd.aggregate(bad, now=1_000)[0]["delta_usd_05"] is None


def test_coinglass_points():
    recs = [
        {"t": 1_000_030_000, "k": "depth_spot_all_BTC_r1", "rows": [
            {"aggregated_bids_usd": 1.0, "aggregated_asks_usd": 2.0, "time": 1},
            {"aggregated_bids_usd": 5.0, "aggregated_asks_usd": 3.0, "time": 2},  # the newest (open) bar
        ]},
        {"t": 1_000_090_000, "k": "depth_spot_all_BTC_r1", "err": "network"},
        {"t": 1_000_090_000, "k": "depth_spot_binance_BTC_r1", "rows": [{"aggregated_bids_usd": 9.0, "aggregated_asks_usd": 9.0, "time": 2}]},
        {"t": 1_000_150_000, "k": "depth_spot_coinbase_BTC_r1", "rows": [{"bids_usd": 7.0, "asks_usd": 4.0, "time": 2}]},
        {"t": 1_000_150_000, "k": "depth_spot_all_BTC_r1", "rows": [{"time": 2}]},  # malformed
    ]  # fmt: skip
    assert asd.coinglass_points(recs, "depth_spot_all_BTC_r1") == {1_000_020: (5.0, 3.0)}
    assert asd.coinglass_points(recs, "depth_spot_coinbase_BTC_r1") == {1_000_140: (7.0, 4.0)}


def test_bucket_means():
    assert asd.bucket_means({0: 1.0, 60: 3.0, 900: 5.0, 960: 7.0}, 900) == {0: 2.0, 900: 6.0}


def test_calibrate_finds_the_lag_and_the_line():
    ours = {0: 1.0, 60: 3.0, 120: 2.0, 180: 5.0, 240: 4.0}
    theirs = {t + 60: 2 * v for t, v in ours.items()}  # CoinGlass one minute later, twice the size
    c = asd.calibrate(ours, theirs, lags=range(-2, 3))
    assert c["best_lag"] == 1 and c["by_lag"][1]["n"] == 5
    b = c["best"]
    assert b["r"] == pytest.approx(1.0) and b["slope"] == pytest.approx(2.0) and b["intercept"] == pytest.approx(0.0, abs=1e-9)
    assert b["offset_median"] == pytest.approx(-3.0) and b["ratio_median"] == pytest.approx(0.5) and b["sign_agree"] == 1.0
    assert c["lag0"]["n"] == 4 and c["lag0"]["r"] < 0.9
    empty = asd.calibrate({0: 1.0}, {}, lags=[0])
    assert empty["best_lag"] is None and empty["best"] is None and empty["lag0"]["n"] == 0 and empty["lag0"]["r"] is None
    flat = asd.calibrate({0: 1.0, 60: 1.0, 120: 1.0}, {0: 1.0, 60: 2.0, 120: 3.0}, lags=[0])
    assert flat["lag0"]["r"] is None and flat["lag0"]["slope"] is None  # a constant series has no correlation


# ---------- scripts (temp store, temp CoinGlass files) ----------


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "store.sqlite"
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE book_depth_minute ({', '.join(script.COLS)})")
    con.executemany(
        f"INSERT INTO book_depth_minute VALUES ({','.join('?' * len(script.COLS))})", [tuple(r[c] for c in script.COLS) for r in ROWS]
    )
    con.commit()
    con.close()
    return path


def test_series_script_writes_csv_and_json(tmp_path, capsys):
    db = _db(tmp_path)
    args = ["--db", str(db), "--start", "1970-01-01T00:00", "--end", "1970-01-01T00:12"]
    assert script.main([*args, "--out", str(tmp_path / "a.csv")]) == 0
    with (tmp_path / "a.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert [r["ts"] for r in rows] == ["600", "660"]  # [start, end) = [0, 720)
    assert rows[0]["venues"] == "binance+bybit_spot+okx" and float(rows[0]["delta_usd_05"]) == pytest.approx(100.0)  # narrow
    assert rows[1]["delta_usd_1"] == ""  # None
    assert script.main([*args, "--cut", "drop", "--out", str(tmp_path / "a.json")]) == 0
    data = json.loads((tmp_path / "a.json").read_text())
    assert data[0]["delta_usd_1"] == pytest.approx(102.0)
    assert script.main([*args, "--cut", "visible", "--out", str(tmp_path / "v.json")]) == 0
    assert json.loads((tmp_path / "v.json").read_text())[0]["delta_usd_05"] == pytest.approx(-1.0)
    assert "2 minutes of BTC" in capsys.readouterr().out


def test_calibration_script_on_temp_files(tmp_path, capsys):
    db = _db(tmp_path)
    cg = tmp_path / "cg"
    cg.mkdir()
    lines = [
        {"t": 600_005, "k": "depth_spot_binance_BTC_r1", "rows": [{"aggregated_bids_usd": 300.0, "aggregated_asks_usd": 200.0, "time": 0}]},
        {"t": 600_010, "k": "depth_spot_all_BTC_r0.5", "rows": [{"aggregated_bids_usd": 500.0, "aggregated_asks_usd": 400.0, "time": 0}]},
        {"t": 600_020, "k": "taker_spot_BTC", "rows": []},
    ]  # fmt: skip
    (cg / "1970-01-01.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines) + "not json\n")
    out = tmp_path / "cal.json"
    assert calib.main(["--db", str(db), "--cg-dir", str(cg), "--start", "1970-01-01T00:00", "--out", str(out)]) == 0
    rep = json.loads(out.read_text())["comparisons"]
    assert set(rep) == {f"{c[0]} [{m}]" for c in calib.COMPARISONS for m in ("narrow", "visible")}
    b = rep["BTC Binance spot +-1 % [narrow]"]
    # ours: minutes 600 (cut: its +-0.5 %, 200 - 100) and 720 (complete by now: the window runs to the real clock);
    # CoinGlass: poll minute 600 (300 - 200)
    assert b["venues_seen"] == ["binance"] and b["cut_share"] == 0.5 and (b["our_minutes"], b["cg_minutes"]) == (2, 1)
    assert b["delta"]["1m"]["lag0"]["n"] == 1 and b["delta"]["1m"]["lag0"]["offset_median"] == pytest.approx(0.0)  # 100 - 100
    assert b["bids"]["1m"]["lag0"]["ratio_median"] == pytest.approx(0.667)  # 200 / 300
    v = rep["BTC Binance spot +-1 % [visible]"]
    assert v["bids"]["1m"]["lag0"]["ratio_median"] == pytest.approx(1.0)  # 300 / 300
    assert rep["BTC all spot +-0.5 % [narrow]"]["our_minutes"] == 3
    assert "BTC Coinbase +-1 % [visible] vs depth_spot_coinbase_BTC_r1" in capsys.readouterr().out
    assert calib.main(["--db", str(db), "--cg-dir", str(tmp_path / "none")]) == 1
