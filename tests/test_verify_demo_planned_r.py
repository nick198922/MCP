import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_demo_planned_r as v  # noqa: E402

T0 = 1_764_720_000_000  # 2025-12-03 00:00 UTC


def make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE exec_audit (id INTEGER PRIMARY KEY, ts INTEGER, venue TEXT, kind TEXT, link_id TEXT, symbol TEXT, setup TEXT, payload TEXT)"
    )
    con.execute(
        "CREATE TABLE demo_trade (link_id TEXT, symbol TEXT, side TEXT, setup TEXT, timeframe TEXT, signal_ts INTEGER, entry REAL,"
        " fill REAL, stop REAL, qty REAL, pnl_usd REAL, r_multiple REAL, status TEXT, opened_ts INTEGER, closed_ts INTEGER)"
    )
    for i, (setup, r, fill) in enumerate([("S12", 17.87, 1.057), ("S12", -1.0, 1.0), ("S39", 2.0, 1.0)]):
        sts = T0 + i * 3_600_000
        payload = {
            "signal": {"setup": setup, "side": "short", "timeframe": "4h", "signal_ts": sts, "entry": 1.0, "stop": 1.1},
            "proposal": {"entry": fill, "stop": 1.1},
        }
        con.execute(
            "INSERT INTO exec_audit (ts, venue, kind, link_id, symbol, setup, payload) VALUES (?, 'bybit-demo', 'signal', ?, 'PEPE/USDT:USDT', ?, ?)",
            (sts + 60_000, f"L{i}", setup, json.dumps(payload)),
        )
        con.execute(
            "INSERT INTO demo_trade VALUES (?, 'PEPE/USDT:USDT', 'short', ?, '4h', ?, ?, ?, 1.1, NULL, NULL, ?, 'closed', ?, ?)",
            (f"L{i}", setup, sts, fill, fill, r, sts + 120_000, sts + 86_400_000),
        )
    con.commit()
    con.close()


def test_smoke_prints_counts_only(tmp_path, capsys):
    make_db(tmp_path / "db.sqlite")
    assert (
        v.main(["--stage", "smoke", "--db", str(tmp_path / "db.sqlite"), "--now", "2025-12-10T00:00", "--cache-dir", str(tmp_path / "c")])
        == 0
    )
    out = capsys.readouterr().out
    assert "S12 | 2 | 2 | 0" in out and "усі | 3 | 3 | 0" in out
    assert "R як є" not in out and "17.87" not in out
    assert not (tmp_path / "c").exists()


def test_run_writes_the_table(tmp_path, capsys):
    make_db(tmp_path / "db.sqlite")
    args = [
        "--stage",
        "run",
        "--db",
        str(tmp_path / "db.sqlite"),
        "--now",
        "2025-12-10T00:00",
        "--cache-dir",
        str(tmp_path / "c"),
        "--tag",
        "t",
    ]
    assert v.main(args) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[2].startswith("сетап | n зіст.")
    assert "S12 | 2 | 0.43" in out  # k min of S12
    assert "S12 | PEPE | 2025-12-03 00:00 | +17.87 | 0.43 | +7.68" in out
    assert (tmp_path / "c" / "t.txt").read_text(encoding="utf-8").startswith("зріз now = 2025-12-10 00:00 UTC")
