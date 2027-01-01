import math
import sqlite3
import sys
from pathlib import Path

import pytest

from tradedesk.analytics import concurrent_bets as cb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_s16_independent_bets as v  # noqa: E402

H = 3_600_000
T0 = 1_796_000_000_000  # 2026-11-30 UTC, ms


def tr(lid, side, o, c, r, status="closed", symbol="ABC/USDT:USDT", setup="S16"):
    return {
        "link_id": lid,
        "setup": setup,
        "symbol": symbol,
        "side": side,
        "timeframe": "4h",
        "signal_ts": T0 + (o - 4) * H,
        "status": status,
        "opened_ts": T0 + o * H,
        "closed_ts": None if c is None else T0 + c * H,
        "r_multiple": r,
    }


# Shorts A[0,10) B[5,15) C[12,20) chain into one cluster; D[20,30) only touches C; long E[4,8) is its own side.
BOOK = [
    tr("A", "short", 0, 10, 1.0),
    tr("B", "short", 5, 15, 2.0),
    tr("C", "short", 12, 20, 3.0),
    tr("D", "short", 20, 30, -1.0),
    tr("E", "long", 4, 8, -1.0),
]
NOW = T0 + 100 * H


def test_positions_filter_setup_status_gold_and_now():
    rows = [
        *BOOK,
        tr("G", "short", 1, 2, 5.0, symbol="PAXG/USDT:USDT"),
        tr("M", "short", 1, 2, None, status="missed"),
        tr("X", "short", 1, 2, 5.0, setup="S12"),
        tr("F", "short", 200, 210, 5.0),  # opened after now
    ]
    ids = [p["link_id"] for p in cb.positions(rows, NOW)]
    assert ids == ["A", "E", "B", "C", "D"]
    assert "G" in [p["link_id"] for p in cb.positions(rows, NOW, gold=True)]


def test_concurrent_counts_and_clusters():
    pos = cb.positions(BOOK, NOW)
    assert cb.concurrent_counts(pos) == {"A": 1, "B": 2, "C": 1, "D": 0, "E": 0}
    cl = cb.clusters(pos)
    assert [[p["link_id"] for p in c] for c in cl] == [["A", "B", "C"], ["E"], ["D"]]


def test_cluster_of_labels_every_position_by_its_cluster():
    pos = cb.positions(BOOK, NOW)
    assert cb.cluster_of(pos) == {"A": 0, "B": 0, "C": 0, "E": 1, "D": 2}
    # an open position bridges: F open from 9h at now 11h joins A, so A and F share a label; cut at 11h, B is open too
    now = T0 + 11 * H
    lab = cb.cluster_of(cb.positions([*BOOK, tr("F", "short", 9, None, None, status="open")], now))
    assert lab["A"] == lab["B"] == lab["F"] and "C" not in lab
    # labels at a cutoff do not change when rows close or open after it
    later = [tr("A", "short", 0, 10, 1.0), tr("B", "short", 5, 15, 2.0), tr("Z", "short", 11, 50, 4.0)]
    assert cb.cluster_of(cb.positions(later, T0 + 10 * H)) == cb.cluster_of(cb.positions(BOOK[:2], T0 + 10 * H))


def test_peak_open_with_half_open_intervals_and_window():
    pos = cb.positions(BOOK, NOW)
    assert cb.peak_open(pos, "short") == (2, T0 + 5 * H)
    assert cb.peak_open(pos) == (3, T0 + 5 * H)  # A, E, B at hour 5
    # window [6h, 9h): A, B and E are already open at its start
    assert cb.peak_open(pos, None, T0 + 6 * H, T0 + 9 * H) == (3, T0 + 6 * H)
    # window [20h, 21h): C closed at 20 exactly, only D
    assert cb.peak_open(pos, "short", T0 + 20 * H, T0 + 21 * H) == (1, T0 + 20 * H)


def test_icc_anova_analytic_values():
    assert cb.icc_anova([[1, 1], [-1, -1]]) == pytest.approx(1.0)
    assert cb.icc_anova([[1, -1], [1, -1]]) == pytest.approx(-1.0)
    # N 3, k 2: MSB 6, MSW 2, n0 4/3 -> (6 - 2) / (6 + 2/3) = 0.6
    assert cb.icc_anova([[0, 2], [4]]) == pytest.approx(0.6)
    assert cb.icc_anova([[1], [2], [3]]) is None
    assert cb.icc_anova([[1, 2]]) is None


def test_pairwise_corr_and_kish():
    assert cb.pairwise_corr([[1, 1], [-1, -1]]) == (pytest.approx(1.0), 2)
    assert cb.pairwise_corr([[1, -1]]) == (pytest.approx(-1.0), 1)
    assert cb.pairwise_corr([[1], [2]]) == (None, 0)
    assert cb.kish_neff([2, 2], 1.0) == pytest.approx(2.0)
    assert cb.kish_neff([2, 2], -0.5) == pytest.approx(4.0)
    assert cb.kish_neff([3, 1], 0.5) == pytest.approx(4 / (1 + (10 / 4 - 1) * 0.5))


def test_reading_thresholds():
    assert cb.reading(5, 10) == "✓"
    assert cb.reading(8, 10) == "≈"
    assert cb.reading(9, 10) == "✗"
    assert cb.reading(0, 0) == "◯"


def test_summary_per_trade_vs_per_cluster():
    s = cb.summary(cb.positions(BOOK, NOW), "short")
    assert (s["n"], s["n_clusters"], s["reading"]) == (4, 2, "✓")
    assert s["per_trade"]["mean"] == pytest.approx(1.25)
    assert s["per_cluster"]["mean"] == pytest.approx((2.0 - 1.0) / 2)
    assert s["size_dist"] == {1: 1, 3: 1}
    assert s["need_30_clusters"] == 60
    assert s["unreliable"] is True
    assert s["biggest"]["size"] == 3


def test_open_position_joins_cluster_but_not_r():
    rows = [*BOOK, tr("O", "short", 25, None, None, status="open")]
    s = cb.summary(cb.positions(rows, T0 + 40 * H), "short")
    assert s["n"] == 4 and s["incomplete"] == 1
    assert cb.concurrent_counts(cb.positions(rows, T0 + 40 * H))["D"] == 1


def test_results_at_t_do_not_depend_on_data_after_t():
    t = T0 + 16 * H
    base = cb.summary(cb.positions(BOOK, t))
    later = [dict(x) for x in BOOK]
    later[2]["closed_ts"] = T0 + 50 * H  # C closes later than first recorded
    later[2]["r_multiple"] = -7.0
    later.append(tr("Z", "short", 17, 18, 9.0))  # opened after t
    assert cb.summary(cb.positions(later, t)) == base
    assert math.isclose(base["per_trade"]["mean"], 2 / 3)  # A 1.0, B 2.0, E -1.0 closed by 16h; C still open


def test_script_smoke_prints_no_outcome(tmp_path, capsys):
    db = tmp_path / "d.sqlite"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE demo_trade (link_id TEXT, symbol TEXT, side TEXT, setup TEXT, timeframe TEXT, signal_ts INTEGER,"
        " status TEXT, opened_ts INTEGER, closed_ts INTEGER, r_multiple REAL)"
    )
    for x in BOOK:
        con.execute(
            "INSERT INTO demo_trade VALUES (?,?,?,?,?,?,?,?,?,?)",
            tuple(
                x[k]
                for k in ("link_id", "symbol", "side", "setup", "timeframe", "signal_ts", "status", "opened_ts", "closed_ts", "r_multiple")
            ),
        )
    con.commit()
    con.close()
    now = "2026-12-31T00:00"
    assert v.main(["--stage", "smoke", "--db", str(db), "--now", now]) == 0
    out = capsys.readouterr().out
    assert "закритих із R 5" in out and "ICC" not in out and "кластер" not in out
    path = tmp_path / "run.txt"
    assert v.main(["--stage", "run", "--db", str(db), "--now", now, "--out", str(path)]) == 0
    text = path.read_text(encoding="utf-8")
    assert "[short] N закритих 4; кластерів n_c 2" in text and "читання ✓" in text
    # the run header carries the same sample counters as smoke (review 2026-12-25-s16-wording, item 2)
    assert "закритих із R 5, закритих без скінченного R 0" in text and "золотих рядків 0" in text


def test_counter_lines_status_gold_nonfinite_r():
    book = BOOK + [
        tr("F", "short", 40, 44, float("nan")),
        tr("G", "long", 41, None, None, status="open"),
        tr("H", "short", 42, None, None, status="rejected"),
        tr("X", "short", 43, 45, 1.0, symbol="XAUT/USDT:USDT"),
        tr("Z", "short", 200, 210, 1.0),  # opened after NOW: not counted
    ]
    lines = v.counter_lines(book, NOW)
    assert lines[0] == "рядків за статусом (≤ now): closed 7, open 1, rejected 1"
    assert "позицій (open/closed, opened_ts ≤ now, без золота) 7; із них закритих 6" in lines[1]
    assert "закритих із R 5, закритих без скінченного R 1, відкритих на зрізі 1" in lines[1]
    assert lines[2] == "не позиції (інші статуси) 1; золотих рядків 1"
    assert v.counter_lines(book, NOW) == v.counter_lines(book[:-1], NOW)  # rows after now change nothing
    assert all(x in v.smoke_lines(book, NOW) for x in lines)  # smoke prints the same counters
