"""Gold tokens (PAXG / XAUT) in the demo and passport samples: pure accounting and the runner on a synthetic fixture."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest

from tradedesk.analytics import gold_tokens as gt

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_gold_tokens as mod  # noqa: E402

DAY = 86_400_000
T0 = 1_764_000_000_000  # 2025-11-24, a fixed epoch-ms origin


@pytest.mark.parametrize(
    ("sym", "base", "gold"),
    [
        ("XAUT/USDT:USDT", "XAUT", True),
        ("PAXGUSDT", "PAXG", True),
        ("paxg", "PAXG", True),
        ("BTC/USDT:USDT", "BTC", False),
        ("USDT", "USDT", False),
        (None, "", False),
    ],
)
def test_base_and_flag(sym, base, gold):
    assert gt.base_of(sym) == base
    assert gt.is_gold(sym) is gold


def test_gold_split_analytic():
    s = gt.gold_split([1.0, -1.0, 2.0, 3.0], [False, False, True, True])
    assert (s.n_all, s.n_gold, s.n_without) == (4, 2, 2)
    assert s.mean_all == pytest.approx(1.25)
    assert s.mean_without == pytest.approx(0.0)
    assert s.mean_gold == pytest.approx(2.5)
    assert s.sum_gold == pytest.approx(5.0)
    assert s.share_of_sum == pytest.approx(1.0)
    assert s.delta == pytest.approx(1.25)
    assert gt.materiality(s) == "суттєво"


def test_gold_split_edges():
    z = gt.gold_split([1.0, -1.0], [False, False])
    assert z.share_of_sum is None and z.mean_gold is None and z.delta == pytest.approx(0.0)
    assert gt.materiality(z) == "нема золота"
    small = gt.gold_split([1.0] * 99 + [1.01], [False] * 99 + [True])
    assert small.delta == pytest.approx(0.0001)
    assert small.share_of_sum == pytest.approx(1.01 / 100.01)
    assert gt.materiality(small) == "несуттєво"
    with pytest.raises(ValueError):
        gt.gold_split([1.0], [])


def _row(i: int, sym: str, r: float | None, closed: int, status: str = "closed", setup: str = "S12") -> dict:
    return {
        "setup": setup,
        "symbol": sym,
        "status": status,
        "closed_ts": closed,
        "signal_ts": closed - DAY,
        "r_multiple": r,
        "version": "v9",
        "link_id": f"l{i}",
    }


def test_closed_before_ignores_the_future():
    cut = T0 + 10 * DAY
    past = [_row(1, "BTC/USDT:USDT", 1.0, T0), _row(2, "XAUT/USDT:USDT", 2.0, T0 + DAY), _row(3, "ETH/USDT:USDT", None, T0)]
    future_a = [_row(4, "PAXG/USDT:USDT", 5.0, cut), _row(5, "SOL/USDT:USDT", -1.0, cut + DAY)]
    future_b = [_row(4, "PAXG/USDT:USDT", -9.0, cut + 3 * DAY)]
    open_row = [_row(6, "BTC/USDT:USDT", 3.0, T0, status="open")]
    a = gt.closed_before(past + future_a + open_row, cut)
    b = gt.closed_before(past + future_b + open_row, cut)
    assert [r["link_id"] for r in a] == [r["link_id"] for r in b] == ["l1", "l2"]


def test_cluster_ci_and_mde():
    assert gt.cluster_mean_ci([1.0, 2.0], ["d1", "d1"]) is None
    lo, hi = gt.cluster_mean_ci([0.5] * 6, ["a", "a", "b", "c", "c", "c"], n_boot=500, seed=1)
    assert lo == pytest.approx(0.5) and hi == pytest.approx(0.5)
    lo, hi = gt.cluster_mean_ci([1.0, -1.0, 1.0, -1.0], ["a", "b", "c", "d"], n_boot=2000, seed=1)
    assert lo < 0 < hi
    assert gt.mde(1.0, 50, 50) == pytest.approx((1.959964 + 0.841621) * math.sqrt(2 / 50), rel=1e-5)
    assert gt.mde(1.0, 0, 10) == math.inf


@pytest.fixture
def fixture_dirs(tmp_path: Path) -> argparse.Namespace:
    pc = tmp_path / "setup_passport"
    for setup, files in {"S3": {"BTCUSDT": 3, "PAXGUSDT": 2}, "S38": {"ETHUSDT": 4}}.items():
        d = pc / setup / "cands"
        d.mkdir(parents=True)
        for sym, n in files.items():
            (d / f"{sym}.json").write_text(json.dumps({"rows": [{"sym": sym, "B": 0.1} for _ in range(n)], "meta": {"x": 1}}))
    s12 = tmp_path / "s12_modules" / "S12" / "rows"
    s12.mkdir(parents=True)
    (s12 / "XAUTUSDT.json").write_text(json.dumps({"rows": [{"sym": "XAUTUSDT"}]}))
    data = tmp_path / "data"
    data.mkdir()
    (data / "symbols.json").write_text(json.dumps(["BTCUSDT", "PAXGUSDT"]))
    (data / "exchange_info.json").write_text(json.dumps({"info": {"PAXGUSDT": {"contractType": "PERPETUAL", "underlyingType": "COIN"}}}))
    db = tmp_path / "demo.sqlite"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE demo_trade (setup TEXT, symbol TEXT, status TEXT, closed_ts INT, signal_ts INT, r_multiple REAL, version TEXT, link_id TEXT, side TEXT, entry_kind TEXT, exit_reason TEXT)"
    )
    rows = [
        _row(1, "BTC/USDT:USDT", 1.0, T0),
        _row(2, "ETH/USDT:USDT", -1.0, T0 + DAY),
        _row(3, "XAUT/USDT:USDT", 2.0, T0 + 2 * DAY),
        _row(4, "SOL/USDT:USDT", -1.0, T0 + DAY, setup="S3"),
        _row(5, "PAXG/USDT:USDT", 9.0, T0 + 30 * DAY),  # after the cutoff
    ]
    con.executemany(
        "INSERT INTO demo_trade VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                r["setup"],
                r["symbol"],
                r["status"],
                r["closed_ts"],
                r["signal_ts"],
                r["r_multiple"],
                r["version"],
                r["link_id"],
                "long",
                "maker",
                "stop",
            )
            for r in rows
        ],
    )
    con.commit()
    con.close()
    return argparse.Namespace(passport_cache=pc, s12_cache=tmp_path / "s12_modules", data_dir=data, db=str(db), cutoff="2025-12-04T00:00")


def test_scan_rows_dir(fixture_dirs):
    f, n, g, b = mod.scan_rows_dir(fixture_dirs.passport_cache / "S3" / "cands")
    assert (f, n, g, dict(b)) == (2, 5, 2, {"PAXG": 2})


def test_runner_count_prints_no_r_and_full_rows(fixture_dirs, capsys):
    a = fixture_dirs
    cut = mod.ms_of(a.cutoff)
    assert T0 + 2 * DAY < cut < T0 + 30 * DAY  # between the in-sample closes and the late PAXG close
    mod.passports(a)
    mod.demo_count(a, cut)
    out = capsys.readouterr().out
    assert "| S3 | 2 | 5 | 2 |" in out and "| S12 v4 (s12_modules) | 1 | 1 | 1 |" in out
    assert "| S12 | 3 | 1 | {'XAUT': 1} | 3 |" in out and "| усі сетапи разом | 4 | 1 |" in out
    assert "PAXGUSDT: у списку Binance USD-M True" in out and "symbol_eligible False" in out
    assert "+" not in out.split("## Демо")[1].split("MDE")[0]  # stage 0: no signed R in the demo table
    mod.demo_full(a, cut)
    full = capsys.readouterr().out
    # S12: R 1, -1 without gold (mean 0), with XAUT +2 (mean 2/3); the PAXG trade closed after the cutoff is out
    assert "| S12 | 3 | 1 | +0.000 |" in full
    assert "| +0.667 | +0.667 | +2.000 | +2.00 | +2.00 | +100% | суттєво |" in full
    assert "| S3 | 1 | 0 | -1.000 |" in full and "нема золота" in full
    assert "| S12 вхід v4 (описово) | 3 | 1 | +0.000 |" in full  # v9 maps to the v4 entry
    assert "PAXG" not in full.split("### Угоди на золоті")[1]
