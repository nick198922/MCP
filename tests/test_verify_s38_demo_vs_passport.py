"""scripts/verify_s38_demo_vs_passport.py on a synthetic migrated store (no network: the candle and turnover fetches are
replaced): groups by version tag, the orphaned -1R scenario, the $1-5M turnover row, and a smoke stage without metrics."""

from __future__ import annotations

import json
import sqlite3
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradedesk.core.envelope import Builder

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_s38_demo_vs_passport as mod  # noqa: E402


def _ms(*a: int) -> int:
    return int(datetime(*a, tzinfo=UTC).timestamp() * 1000)


DAY = 86_400_000
T0 = _ms(2026, 10, 26, 8)  # after the v5 epoch (2026-10-25 16:15 UTC): untagged trades map to v5 by their open time
CUTOFF = _ms(2026, 11, 12, 6)
NOW = _ms(2026, 11, 12, 12)
TAGGED_R = [2.0, -1.0, -1.0, 0.05, -1.0, 2.0, -1.0, 0.05, -1.0, -1.0, 2.0, -1.0]
UNTAGGED_R = [-1.0, 2.0, 0.05]
MID = {"MID1", "MID2", "MID3"}  # coins with a $2M entry day (the $1-5M group); the rest $10M
NAMES = ["MID1", "A1", "A2", "MID2", "A3", "A4", "A5", "MID3", "A6", "A7", "A8", "A9"]  # coins of the tagged trades


def _row(i: int, base: str, status: str, r: float | None = None, version: str | None = "v5", h: int = 0) -> dict:
    sig = T0 + i * DAY + h * 3_600_000  # each group on its own 4h bars: no bar above the demo's cap of 2
    row = {
        "link_id": f"L{i}-{base}",
        "venue": "bybit-demo",
        "symbol": f"{base}/USDT:USDT",
        "side": "short",
        "setup": "S38",
        "timeframe": "4h",
        "signal_ts": sig,
        "entry": 100.0,
        "stop": 103.0,
        "target": 94.0,
        "qty": 1.0,
        "leverage": 5,
        "risk_usd": 10.0,
        "comment": "test",
        "status": status,
        "version": version,
    }
    if status in ("closed", "orphaned", "open"):
        row |= {"fill": 100.0, "opened_ts": sig + 4 * 3_600_000 + 600_000, "entry_kind": "maker"}
    if status == "closed":
        row |= {
            "exit": 100.0 - 3.0 * r,
            "closed_ts": row["opened_ts"] + DAY,
            "pnl_usd": 10.0 * r,
            "r_multiple": r,
            "exit_reason": "target" if r > 1 else ("stop" if r < 0 else "breakeven"),
            "fees_usd": 0.1,
        }
    return row


def _store(path: Path, orphaned: int = 0) -> Path:
    rows = []
    for i, (r, base) in enumerate(zip(TAGGED_R, NAMES, strict=True)):
        rows.append(_row(i, base, "closed", r))
    for j, r in enumerate(UNTAGGED_R):
        rows.append(_row(j, f"U{j}", "closed", r, version=None, h=4))
    for k in range(orphaned):
        rows.append(_row(k, f"O{k}", "orphaned", h=8))
    rows.append(_row(14, "OPN", "open", h=12))
    rows.append(_row(13, "MIS", "missed", h=12))
    con = sqlite3.connect(path)
    for r in rows:
        cols = ", ".join(r)
        con.execute(f"INSERT INTO demo_trade ({cols}) VALUES ({', '.join('?' * len(r))})", tuple(r.values()))
    con.commit()
    con.close()
    return path


class _Rt:
    async def aclose(self) -> None:
        return None


@pytest.fixture
def offline(monkeypatch):
    """No network: candles are absent (the replay says no_data), the Bybit daily turnover is $2M for MID*, else $10M."""
    calls = {"fetch": 0}

    async def fetch(symbol: str, tf: str, since_ms: int, until_ms: int) -> list:
        calls["fetch"] += 1
        return []

    async def day(sid: str, start_ms: int, end_ms: int) -> list:
        turn = 2e6 if sid.removesuffix("USDT") in MID else 1e7
        return [[str(d), "1", "1", "1", "1", "1", str(turn)] for d in range(start_ms // DAY * DAY, end_ms + 1, DAY)]

    monkeypatch.setattr(mod, "open_sources", lambda venue, cache: (_Rt(), Builder(), fetch, day))
    return calls


def _run(tmp_path: Path, db: Path) -> list[str]:
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW) == 0
    return (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()


def _line(lines: list[str], prefix: str) -> tuple[str, str]:
    i = next(i for i, x in enumerate(lines) if x.startswith(prefix))
    return lines[i], (lines[i + 1] if i + 1 < len(lines) else "")


def test_groups_by_version_tag_against_the_s38_passport(tmp_path, migrated_db, offline, capsys):
    lines = _run(tmp_path, _store(migrated_db))
    tagged, comp = _line(lines, "- v5 (тег)")
    m = statistics.fmean(TAGGED_R)
    assert "n 12," in tagged and f"середнє {m:+.3f}" in tagged
    assert "паспорт S38 OOS -0.032 [-0.144; +0.084]" in comp and "[-0.372; +0.335]" in comp and "[-0.535; +0.576]" in comp
    # n 12 < 30: the band of 30 trades gives no verdict here, only the neutral line
    assert "->" not in comp and not any(v in comp for v in ("✓", "≈", "✗"))
    assert lines[lines.index(comp) + 1] == "    n < 30: смуга паспорта не застосовна"
    untagged, ucomp = _line(lines, "- v5 (без тегу, за open_time)")
    assert "n  3," in untagged and "(n < 10: невимірно)" in untagged
    assert "->" not in ucomp and lines[lines.index(ucomp) + 1] == "    n < 30: смуга паспорта не застосовна"
    assert not any("✓" in x or "≈ поза" in x or "✗ поза" in x for x in lines)
    both, _ = _line(lines, "- v5 разом (тег + без тегу)")
    assert "n 15," in both and f"середнє {statistics.fmean(TAGGED_R + UNTAGGED_R):+.3f}" in both
    assert any(x.startswith("не змодельовано: ліміт демо 2 входи S38 на 4h-свічку") for x in lines)
    assert "missed 1; open 1; orphaned 0" in lines[1]
    assert _line(lines, "- v5:")[0].startswith("- v5: заповнено 16, не заповнено 1")
    doc = json.loads((tmp_path / "t_rows.json").read_text(encoding="utf-8"))
    assert len(doc["rows"]) == 15 and {r["verdict"] for r in doc["rows"]} == {"no_data"}
    assert offline["fetch"] > 0
    assert "## Пункт 6" in capsys.readouterr().out


def _signal(path: Path, i: int, base: str, stop: float, ts_shift: int = 60_000) -> None:
    """One ``exec_audit`` row of kind 'signal' for the tagged trade ``i`` (planned entry 100, planned stop ``stop``)."""
    sig = T0 + i * DAY
    payload = {"signal": {"setup": "S38", "side": "short", "timeframe": "4h", "signal_ts": sig, "entry": 100.0, "stop": stop}}
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO exec_audit (ts, venue, kind, link_id, symbol, setup, payload) VALUES (?,?,?,?,?,?,?)",
        (sig + ts_shift, "bybit-demo", "signal", f"L{i}-{base}", f"{base}/USDT:USDT", "S38", json.dumps(payload)),
    )
    con.commit()
    con.close()


def test_planned_stop_units_under_the_main_row(tmp_path, migrated_db, offline):
    """Audit 22.12: under «усі N» the reconciliation prints the mean without the best trade and the mean in planned-stop
    units; signal rows logged after the cutoff are not read; the group's own lines do not change."""
    db = _store(migrated_db)
    _signal(db, 0, "MID1", 107.5)  # fill-risk 3 vs planned 7.5: k 0.4
    _signal(db, 1, "A1", 106.0, ts_shift=CUTOFF - T0)  # logged after the cutoff (ts > cutoff): not matched
    lines = _run(tmp_path, db)
    i = next(i for i, x in enumerate(lines) if x.startswith("- усі 15"))
    note = next(x for x in lines[i:] if x.startswith("    R у планових одиницях стопа"))
    allr = TAGGED_R + UNTAGGED_R
    wo = sorted(allr)[:-1]
    assert f"як є {statistics.fmean(allr):+.3f}, без найкращої угоди {statistics.fmean(wo):+.3f}" in note
    assert "зіставлено з сигналом 1 з 15" in note and "k < 0.5 — 1 (100 %)" in note
    # MID1: pnl 20 / (qty 1 · (7.5 + 0.00055 · 207.5)) ≈ 2.627 from pnl_usd / qty, not the R · k fallback
    assert ": у планових одиницях +2.627," in note and "без pnl_usd" not in note
    assert "вибірку, n, середній R і вердикт не змінено" in note
    assert "n 15," in lines[i]


def test_planned_stop_units_without_exec_audit_table(tmp_path, migrated_db, offline):
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("DROP TRIGGER IF EXISTS exec_audit_no_delete")
    con.execute("DROP TABLE exec_audit")
    con.commit()
    con.close()
    lines = _run(tmp_path, db)
    note = next(x for x in lines if x.startswith("    R у планових одиницях стопа"))
    assert "exec_audit не прочитано" in note


def test_orphaned_trades_closed_at_the_stop_as_a_scenario(tmp_path, migrated_db, offline):
    lines = _run(tmp_path, _store(migrated_db, orphaned=2))
    assert "orphaned 2" in lines[1]
    orph, _ = _line(lines, "- orphaned v5 (тег): 2;")
    m = statistics.fmean([*TAGGED_R, -1.0, -1.0])
    assert "n 14," in orph and f"середнє {m:+.3f}" in orph
    assert "->" not in orph and orph.endswith("; n < 30: смуга паспорта не застосовна")
    assert _line(lines, "- orphaned v5 (без тегу, за open_time): 0")[0]
    # the sample itself does not change: the tagged row stays at 12 trades
    assert "n 12," in _line(lines, "- v5 (тег)")[0]


def test_one_to_five_million_coins_get_their_own_row(tmp_path, migrated_db, offline):
    lines = _run(tmp_path, _store(migrated_db))
    mid_r = [r for r, b in zip(TAGGED_R, NAMES, strict=True) if b in MID]
    rest = [r for r, b in zip(TAGGED_R, NAMES, strict=True) if b not in MID] + UNTAGGED_R
    mid, ref = _line(lines, "- оборот $1–5M")
    assert "n  3," in mid and f"середнє {statistics.fmean(mid_r):+.3f}" in mid
    assert "гандикап шортів до ≈ 0.35R" in ref and "−0.162" in ref
    ge5, _ = _line(lines, "- оборот ≥ $5M")
    assert "n 12," in ge5 and f"середнє {statistics.fmean(rest):+.3f}" in ge5
    no15, comp = _line(lines, "- без $1–5M")
    assert "n 12," in no15 and "паспорт S38 OOS" in comp
    assert "n 0" in _line(lines, "- оборот невідомий")[0]


def test_without_one_to_five_million_is_ge5m_lt1m_and_unknown(tmp_path, migrated_db, monkeypatch):
    """The "без $1–5M" row says what it holds and counts the < $1M and unknown-turnover trades too."""

    async def fetch(symbol: str, tf: str, since_ms: int, until_ms: int) -> list:
        return []

    async def day(sid: str, start_ms: int, end_ms: int) -> list:
        base = sid.removesuffix("USDT")
        if base.startswith("UNK"):
            return []  # no daily candle: turnover unknown
        turn = 2e6 if base in MID else (5e5 if base.startswith("LOW") else 1e7)
        return [[str(d), "1", "1", "1", "1", "1", str(turn)] for d in range(start_ms // DAY * DAY, end_ms + 1, DAY)]

    monkeypatch.setattr(mod, "open_sources", lambda venue, cache: (_Rt(), Builder(), fetch, day))
    names = ["MID1", "A1", "LOW1", "UNK1", "A2", "LOW2"]
    rs = [-1.0, 2.0, 0.05, -1.0, -1.0, 2.0]
    con = sqlite3.connect(migrated_db)
    for i, (base, r) in enumerate(zip(names, rs, strict=True)):
        row = _row(i, base, "closed", r)
        con.execute(f"INSERT INTO demo_trade ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    con.commit()
    con.close()
    lines = _run(tmp_path, migrated_db)
    assert "n  2," in _line(lines, "- оборот < $1M")[0] and "n  1," in _line(lines, "- оборот невідомий")[0]
    assert "n  2," in _line(lines, "- оборот ≥ $5M")[0] and "n  1," in _line(lines, "- оборот $1–5M")[0]
    no15, _ = _line(lines, "- без $1–5M (= ≥ $5M + < $1M + невідомий; описово)")
    rest = [r for r, b in zip(rs, names, strict=True) if b not in MID]
    assert "n  5," in no15 and f"середнє {statistics.fmean(rest):+.3f}" in no15


def test_band_verdict_only_from_thirty_trades():
    s = {"mean": -0.03, "ci": (-0.2, 0.15), "days": 10}
    small = mod.passport_lines({**s, "n": 29})
    assert "->" not in small[0] and small[1:] == ["    n < 30: смуга паспорта не застосовна"]
    full = mod.passport_lines({**s, "n": 30})
    assert len(full) == 1 and "-> ✓ всередині i.i.d.-смуги;" in full[0]
    assert "-> ✗ поза ковзною смугою" in mod.passport_lines({**s, "n": 31, "mean": -0.9})[0]


def test_run_prints_the_band_verdict_for_a_group_of_thirty(tmp_path, migrated_db, offline):
    rs = [2.0, -1.0, -1.0] * 10  # mean 0.0: inside the i.i.d. band
    con = sqlite3.connect(migrated_db)
    for i, r in enumerate(rs):
        row = _row(i // 2, f"B{i}", "closed", r, h=4 * (i % 2))
        con.execute(f"INSERT INTO demo_trade ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    con.commit()
    con.close()
    lines = _run(tmp_path, migrated_db)
    tagged, comp = _line(lines, "- v5 (тег)")
    assert "n 30," in tagged and "-> ✓ всередині i.i.d.-смуги;" in comp
    assert lines[lines.index(comp) + 1] != "    n < 30: смуга паспорта не застосовна"


def test_smoke_prints_counts_but_no_outcome_metric(tmp_path, migrated_db, offline, capsys):
    db = _store(migrated_db, orphaned=2)
    assert mod.smoke(str(db), CUTOFF, tmp_path, "bybit", now_ms=NOW) == 0
    out = capsys.readouterr().out
    assert "closed < cutoff: 15; missed 1; open 1; orphaned 2" in out
    assert "(('v5', 'column'), 12)" in out and "(('v5', 'open_time'), 3)" in out
    assert "'1to5m': 3" in out and "'ge5m': 12" in out
    assert "bars above the cap of 2: 0" in out
    for word in ("середнє", "mean", "сума", "R>0", "смуга", "паспорт", "✓", "match", "-0.075", "+0.075"):
        assert word not in out, word
    for r in {*TAGGED_R, *UNTAGGED_R, statistics.fmean(TAGGED_R), statistics.fmean(TAGGED_R + UNTAGGED_R)}:
        assert f"{r:+.3f}" not in out and f"{r:+.2f}" not in out
    assert not list(tmp_path.glob("*.txt"))  # the smoke writes no report


def test_resolved_cohort_stops_at_the_first_pending_signal():
    closed = [{"signal_ts": t, "r_demo": r} for t, r in ((1, 2.0), (5, -1.0), (9, -1.0))]
    coh, first = mod.resolved_cohort(closed, [{"signal_ts": 7}, {"signal_ts": 12}])
    assert first == 7 and [r["signal_ts"] for r in coh] == [1, 5]
    coh, first = mod.resolved_cohort(closed, [])
    assert first is None and coh == closed
    # a trade closing later (a pending one resolving) never changes the cohort before its own signal
    coh2, _ = mod.resolved_cohort([*closed, {"signal_ts": 7, "r_demo": 3.0}], [{"signal_ts": 12}])
    assert [r["signal_ts"] for r in coh2 if r["signal_ts"] < 7] == [1, 5]


def test_run_and_smoke_print_the_resolved_cohort(tmp_path, migrated_db, offline, capsys):
    db = _store(migrated_db, orphaned=2)  # orphaned O0 signals at T0 + 8h: only L0 (T0, +2R) and U0 (T0 + 4h, -1R) precede it
    assert mod.smoke(str(db), CUTOFF, tmp_path, "bybit", now_ms=NOW) == 0
    assert "resolved cohort (closed, signal before the first open / orphaned one): 2;" in capsys.readouterr().out
    lines = _run(tmp_path, db)
    coh, _ = _line(lines, "- розв'язана когорта (сигнал < 2026-10-26 16:00")
    assert "n  2," in coh and f"середнє {statistics.fmean([2.0, -1.0]):+.3f}" in coh


SEEN = T0 + 6 * DAY  # tagged trades i 0..4 closed before it (i + 1 days after T0 + 4h10m), i 5..11 after; untagged all before


def test_seen_cutoff_splits_each_group_into_seen_and_new(tmp_path, migrated_db, offline):
    db = _store(migrated_db)
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW, seen_ms=SEEN) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    new, _ = _line(lines, "- v5 разом (тег + без тегу): нові (закриті ≥ 2026-11-01 08:00)")
    old, _ = _line(lines, "- v5 разом (тег + без тегу): бачені (закриті < 2026-11-01 08:00)")
    assert "n  7," in new and f"середнє {statistics.fmean(TAGGED_R[5:]):+.3f}" in new
    assert "n  8," in old and f"середнє {statistics.fmean(TAGGED_R[:5] + UNTAGGED_R):+.3f}" in old
    # the main rows are unchanged by the split
    assert "n 15," in _line(lines, "- v5 разом (тег + без тегу) ")[0]
    mid = statistics.fmean([r for r, b in zip(TAGGED_R, NAMES, strict=True) if b in MID])
    rest = statistics.fmean([r for r, b in zip(TAGGED_R, NAMES, strict=True) if b not in MID] + UNTAGGED_R)
    contrast = _line(lines, "- контраст $1–5M − без $1–5M, CI кластерами за днем сигналу:")[0].split(": ")[1]
    assert float(contrast.split(" [")[0]) == pytest.approx(mid - rest, abs=1.1e-3)


def test_smoke_counts_the_new_trades_without_outcome(tmp_path, migrated_db, offline, capsys):
    assert mod.smoke(str(_store(migrated_db)), CUTOFF, tmp_path, "bybit", now_ms=NOW, seen_ms=SEEN) == 0
    out = capsys.readouterr().out
    assert "closed >= seen cutoff 2026-11-01 08:00 UTC: 7 (versions [(('v5', 'column'), 7)]); signal days 7" in out
    assert "середнє" not in out and f"{statistics.fmean(TAGGED_R[5:]):+.3f}" not in out


@pytest.fixture
def s39():
    mod.configure("S39")
    yield
    mod.configure("S38")


def test_s39_runs_against_its_own_passport_without_a_bar_cap(tmp_path, migrated_db, offline, s39):
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET setup = 'S39'")
    con.commit()
    con.close()
    lines = _run(tmp_path, db)
    assert lines[0].startswith("# S39: демо проти паспорта")
    _, comp = _line(lines, "- v5 (тег)")
    assert "паспорт S39 OOS +0.002 [-0.236; +0.245]" in comp and "[-0.327; +0.346]" in comp and "[-0.837; +1.010]" in comp
    assert any(x.endswith("ліміту входів на свічку для S39 немає") for x in lines)
    assert not any("ліміт демо 2 входи" in x for x in lines)
    assert any("паспорт OOS −0.162 (n 102, рядок 57)" in x for x in lines)


@pytest.fixture
def s3():
    mod.configure("S3")
    yield
    mod.configure("S38")


def test_s3_runs_against_its_passport_with_the_30_10_splits(tmp_path, migrated_db, offline, s3):
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET setup = 'S3', version = NULL")
    con.execute("UPDATE demo_trade SET timeframe = '1d', side = 'long' WHERE symbol LIKE 'U%'")
    con.commit()
    con.close()
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW, seen_ms=SEEN) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# S3: демо проти паспорта")
    allr, comp = _line(lines, "- усі 15")
    assert f"середнє {statistics.fmean(TAGGED_R + UNTAGGED_R):+.3f}" in allr
    assert "паспорт S3 OOS -0.076 [-0.155; +0.004]" in comp and "[-0.473; +0.361]" in comp and "[-0.719; +0.652]" in comp
    one_d, _ = _line(lines, "- 1d ")
    assert "n  3," in one_d and f"середнє {statistics.fmean(UNTAGGED_R):+.3f}" in one_d
    assert any(x.startswith("- 4h short") for x in lines) and any(x.startswith("- беззбиток ") for x in lines)
    assert any(x.startswith("лише нові угоди (закриті ≥") for x in lines)
    assert any(x.startswith("паспорт: свічки й ранг Binance, топ-100 і ≥ $5M") for x in lines)
    assert not any("ліміт демо 2 входи" in x for x in lines)


@pytest.fixture
def s14():
    mod.configure("S14")
    yield
    mod.configure("S38")


def test_s14_runs_against_its_passport_with_splits(tmp_path, migrated_db, offline, s14):
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET setup = 'S14', version = 'v3'")
    con.execute("UPDATE demo_trade SET timeframe = '1d', side = 'long' WHERE symbol LIKE 'U%'")
    con.commit()
    con.close()
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW, seen_ms=SEEN) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# S14: демо проти паспорта")
    tagged, comp = _line(lines, "- v3 (тег)")
    assert f"середнє {statistics.fmean(TAGGED_R + UNTAGGED_R):+.3f}" in tagged
    assert "паспорт S14 OOS -0.049 [-0.188; +0.108]" in comp and "[-0.455; +0.408]" in comp and "[-0.830; +1.031]" in comp
    assert any(x.startswith("- 1d long") for x in lines) and any(x.startswith("- 4h short") for x in lines)
    assert any(x.endswith("ліміту входів на свічку для S14 немає") for x in lines)
    assert any("паспорт S14 $1–5M −0.117 (рядок 18)" in x for x in lines)
    assert any("CHECKPOINT-2026-11-30.md:203" in x for x in lines)
    assert not any("перетин у часі + бік" in x for x in lines)  # the overlap-cluster line is S16's only


@pytest.fixture
def s16():
    mod.configure("S16")
    yield
    mod.configure("S38")


def test_s16_prints_n_c_next_to_n_and_the_overlap_ci(tmp_path, migrated_db, offline, s16, capsys):
    """Tagged trade i holds [i d + 4h10m, (i+1) d + 4h10m): neighbours only touch. Untagged U0..U2 (4h later) overlap
    tagged 0..3 and chain them: one cluster of 7 closed shorts, 8 single tagged ones -> n_c 9 for N 15."""
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET setup = 'S16', version = 'v3'")
    con.commit()
    con.close()
    assert mod.smoke(str(db), CUTOFF, tmp_path, "bybit", now_ms=NOW) == 0
    assert "among closed: n_c 9 for N 15" in capsys.readouterr().out
    lines = _run(tmp_path, db)
    assert lines[0].startswith("# S16: демо проти паспорта")
    _, comp = _line(lines, "- v3 (тег)")
    assert "паспорт S16 OOS -0.026 [-0.189; +0.144]" in comp and "[-0.447; +0.443]" in comp and "[-0.684; +0.745]" in comp
    ov = [x for x in lines if "перетин у часі + бік" in x]
    assert len(ov) == 1 and "N 15, n_c 9, n_c/N 0.60" in ov[0] and "днів 12" in ov[0]
    assert any("CHECKPOINT-2026-11-30.md:204" in x for x in lines)
    # the same clusters straight from the helper; a row with no position is its own cluster
    rows = [dict(r, r_demo=r["r_multiple"]) for r in mod.v12.load_s12(str(db), CUTOFF, "S16")["closed"]]
    ci, n, nc = mod.overlap_ci(rows, rows, CUTOFF)
    assert (n, nc) == (15, 9) and ci is not None and ci[0] < statistics.fmean(TAGGED_R + UNTAGGED_R) < ci[1]
    assert mod.overlap_ci(rows, [], CUTOFF)[1:] == (15, 15)


BAND_R = [0.0] * 40  # fake passport rows of the 1d band: every window mean is 0


def _band_doc(**over) -> dict:
    rows = {"1d шорти": {"r": BAND_R, "days": 20}, "1d обидва боки": {"r": BAND_R + [0.0] * 5, "days": 22}}
    doc = {
        "format": 1,
        "setup": "S14",
        "passport_check": {"n": 1868, "mean": -0.0491},
        "sample": "fake",
        "made": "2026-12-10 00:00 UTC",
        "rows": rows,
    }
    return {**doc, **over}


def _band_file(tmp_path: Path, **over) -> Path:
    p = tmp_path / "band_1d_rows.json"
    p.write_text(json.dumps(_band_doc(**over), ensure_ascii=False), encoding="utf-8")
    return p


def test_s14_run_prints_the_1d_branch_rows_of_the_09_12_registration(tmp_path, migrated_db, offline, s14):
    """A.1-A.4 on a fake DB: the untagged U* trades become 1d shorts (3 trades, 3 bars), the 12 tagged stay 4h shorts."""
    from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci

    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET setup = 'S14', version = 'v3'")
    con.execute("UPDATE demo_trade SET timeframe = '1d' WHERE symbol LIKE 'U%'")
    con.commit()
    con.close()
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW, s14_band=_band_file(tmp_path)) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    assert "## S14: гілка 1d окремо (реєстрація 09.12, A.1–A.4; R на ризик угоди, не на капітал)" in lines
    main, ci = _line(lines, "- A.1 основний рядок, усі 15: ")
    assert "n 15, днів 12" in main and f"середнє {statistics.fmean(TAGGED_R + UNTAGGED_R):+.3f}" in main
    # the bar CI: the same rows (closed in signal order), seed and draws as the daily stat, cluster (timeframe, signal_ts)
    trades = sorted(
        [(T0 + i * DAY, "4h", r) for i, r in enumerate(TAGGED_R)]
        + [(T0 + j * DAY + 4 * 3_600_000, "1d", r) for j, r in enumerate(UNTAGGED_R)]
    )
    lo, hi = cluster_bootstrap_ci([r for *_, r in trades], [f"{tf}|{t}" for t, tf, _ in trades], n_boot=10_000, seed=20261030)
    assert f"кластер «свічка сигналу» (timeframe, signal_ts) [{lo:+.3f}; {hi:+.3f}], свічок 15;" in ci
    assert "днів 12; рішення — за ширшим: " in ci
    no1d, _ = _line(lines, "- A.2 без 1d (4h, обидва боки): ")
    assert "n 12," in no1d and f"середнє {statistics.fmean(TAGGED_R):+.3f}" in no1d
    one, share = _line(lines, "- A.2 1d (лише 1d-угоди): ")
    assert "n  3," in one and "сума +1.05" in one
    assert share.startswith(
        "    1d-свічок сигналу 3 (для 1d день = свічка): днів сигналу 3; найкращий день 2026-10-27: n 1, Σ R +2.00 з +1.05"
    )
    assert "- 1d-шортів 3 з 30; плацебо 1d ще не рахується" in lines
    gate, band = _line(lines, "- A.4 поріг читання 1d: ")
    assert gate.endswith("1d-угод 3 (≥ 30), 1d-свічок 3 (≥ 10) → не досягнуто, рядок 1d лише описовий")
    assert band.startswith("- A.3 смуга паспорта 1d (band_1d_rows.json: fake;")
    sh, both = _line(lines, "    1d шорти (днів сигналу паспорта 20): n_факт 3; смуга n 30 з 40 рядків паспорта")
    assert "(неперекривних вікон 1) → лише описово" in sh and "середнє демо" not in sh
    assert both.startswith("    1d обидва боки (днів сигналу паспорта 22): n_факт 3; смуга n 30 з 45 рядків")
    assert any(x.startswith("- A.4 смуга n 50 (docs/CHECKPOINT-2026-11-30.md:203): основний ") for x in lines)
    # no band file: the rows A.1-A.2 stay, the band row says how to make it
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW, s14_band=tmp_path / "none.json") == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith("- A.3 смуга паспорта 1d: файлу ") and "verify_s14_1d_branch.py --stage band" in x for x in lines)
    assert any(x.startswith("- A.2 без 1d") for x in lines)


def test_s14_branch_reads_the_1d_band_at_the_actual_n_once_the_gate_holds(tmp_path, s14):
    """30 closed 1d shorts on 10 bars (gate met, A.4): the band is r_band(v, 30) of the passport rows, the mean is read."""
    rows = [
        {"timeframe": "1d", "side": "short", "signal_ts": T0 + (i % 10) * DAY, "r_demo": 0.5, "link_id": f"d{i}", "symbol": "X/USDT:USDT"}
        for i in range(31)
    ]
    rows += [
        {"timeframe": "4h", "side": "long", "signal_ts": T0 + i * DAY, "r_demo": -1.0, "link_id": f"h{i}", "symbol": "Y/USDT:USDT"}
        for i in range(3)
    ]
    out = mod.s14_branch_lines(rows, _band_file(tmp_path))
    assert "- 1d-шортів 31 ≥ 30: плацебо 1d (п. B) — окремим кроком, протокол v2 з горизонтом 30 діб" in out
    assert any(x.endswith("1d-угод 31 (≥ 30), 1d-свічок 10 (≥ 10) → читається") for x in out)
    sh = next(x for x in out if x.startswith("    1d шорти"))
    assert "n_факт 31, середнє демо +0.500; смуга n 31 з 40 рядків паспорта" in sh and "ковзні 10 вікон" in sh
    assert "(неперекривних вікон 1) → вище 95-го перцентиля ковзної смуги" in sh
    # main row: 31 x +0.5 and 3 x -1.0; «без 1d» = the three 4h longs (CI below 0): no A.4 caveat (needs «без 1d» CI to hold 0)
    assert not any("ЗАСТЕРЕЖЕННЯ" in x for x in out)
    assert not any("n_факт смуги шортів" in x for x in out)  # every 1d trade is a short: n of the band = n of the gate


def _d1(i: int, side: str, r: float | None = 0.5) -> dict:
    return {
        "timeframe": "1d",
        "side": side,
        "signal_ts": T0 + (i % 10) * DAY,
        "r_demo": r,
        "link_id": f"{side}{i}",
        "symbol": "X/USDT:USDT",
    }


def test_s14_branch_shorts_band_is_for_the_shorts_n_when_1d_longs_are_present(tmp_path, s14):
    """Review 10.12, п. 2: 30 1d shorts + 6 1d longs on 10 bars (gate on all 36): the shorts band is r_band(v, 30), the
    both-sides band r_band(v, 36), and a line says which n the shorts band used."""
    rows = [_d1(i, "short") for i in range(30)] + [_d1(i, "long", -0.2) for i in range(6)]
    out = mod.s14_branch_lines(rows, _band_file(tmp_path))
    assert any(x.endswith("1d-угод 36 (≥ 30), 1d-свічок 10 (≥ 10) → читається") for x in out)
    assert (
        "    n_факт смуги шортів = 1d-шортів 30 (смуга для того самого n, що й середнє); поріг A.4 — за всіма 1d-угодами 36; "
        "тлумачення правки 09.12, записано 10.12 до першої звірки"
    ) in out
    sh = next(x for x in out if x.startswith("    1d шорти"))
    both = next(x for x in out if x.startswith("    1d обидва боки"))
    assert "n_факт 30, середнє демо +0.500; смуга n 30 з 40 рядків паспорта" in sh
    assert f"n_факт 36, середнє демо {(30 * 0.5 - 6 * 0.2) / 36:+.3f}; смуга n 36 з 45 рядків паспорта" in both


def test_s14_branch_shorts_row_is_not_read_below_30_shorts_when_longs_meet_the_gate(tmp_path, s14):
    """Review 10.12, п. 9 (amendment 10.12): 25 1d shorts + 6 1d longs meet the gate (31 trades, 10 bars), but the
    shorts row is not compared with a band of n 25; the both-sides row is read at n 31."""
    rows = [_d1(i, "short") for i in range(25)] + [_d1(i, "long", -0.2) for i in range(6)]
    out = mod.s14_branch_lines(rows, _band_file(tmp_path))
    assert any(x.endswith("1d-угод 31 (≥ 30), 1d-свічок 10 (≥ 10) → читається") for x in out)
    sh = [x for x in out if x.startswith("    1d шорти")]
    assert sh == ["    1d шорти: шорти 1d 25 з 30: смугу не читаємо (правка 10.12)"]
    assert not any("n_факт смуги шортів" in x for x in out)
    both = next(x for x in out if x.startswith("    1d обидва боки"))
    assert f"n_факт 31, середнє демо {(25 * 0.5 - 6 * 0.2) / 31:+.3f}; смуга n 31 з 45 рядків паспорта" in both


def test_s14_branch_gate_met_by_1d_longs_only_gives_no_shorts_band(tmp_path, s14):
    """Review 10.12, п. 1: the gate holds (31 1d longs, 10 bars) with no closed 1d short: no exception; the shorts row
    is not read (amendment 10.12: fewer than 30 1d shorts). The no-demo reading itself is tested in the analytics."""
    rows = [_d1(i, "long") for i in range(31)] + [_d1(99, "short", None)]  # a short without R does not count
    out = mod.s14_branch_lines(rows, _band_file(tmp_path))
    sh = next(x for x in out if x.startswith("    1d шорти"))
    assert sh == "    1d шорти: шорти 1d 0 з 30: смугу не читаємо (правка 10.12)"
    assert "n_факт смуги шортів" not in "\n".join(out)
    assert any(x.startswith("    1d обидва боки") and "смуга n 31 з 45" in x for x in out)


@pytest.mark.parametrize(
    ("content", "why"),
    [
        ('{"format": 1, "setup": "S14", "rows": {"1d шорти": {"r": [0.0, ', "не читається як JSON, JSONDecodeError"),
        (json.dumps({k: v for k, v in _band_doc().items() if k != "format"}), "формат None, очікується 1"),
        (json.dumps(_band_doc(format=2)), "формат 2, очікується 1"),
        (json.dumps(_band_doc(setup="S12")), "сетап 'S12', очікується S14"),
        (json.dumps(_band_doc(passport_check={"n": 1500, "mean": -0.049})), "контроль паспорта n 1500, -0.049; очікується 1868, -0.049"),
        (json.dumps(_band_doc(rows={"1d шорти": {"days": 3}})), "rows['1d шорти'].r — не список скінченних чисел"),
        # review 10.12, п. 8: a deeply nested array (RecursionError in json.loads) and 400-digit ints (np.isfinite / float)
        ("[" * 100_000 + "]" * 100_000, "не читається як JSON, RecursionError"),
        (json.dumps(_band_doc(rows={"1d шорти": {"r": [10**399], "days": 1}})), "rows['1d шорти'].r — не список скінченних чисел"),
        (
            json.dumps(_band_doc(passport_check={"n": 1868, "mean": 10**399})),
            "контроль паспорта: n або mean — не скінченне число в межах float64",
        ),
    ],
)
def test_s14_branch_unusable_band_file_is_named_and_a1_a2_go_on(tmp_path, s14, content, why):
    """Review 10.12, п. 3: a cut-off, foreign or old-format band file prints why and the A.1-A.2 rows stay."""
    p = tmp_path / "band_1d_rows.json"
    p.write_text(content, encoding="utf-8")
    out = mod.s14_branch_lines([_d1(i, "short") for i in range(3)], p)
    assert (
        f"- A.3: файл смуги непридатний (band_1d_rows.json: {why}), перезапустити uv run python scripts/verify_s14_1d_branch.py --stage band"
        in out
    )
    assert any(x.startswith("- A.1 основний рядок, усі 3: ") for x in out) and any(x.startswith("- A.2 1d (лише 1d-угоди): ") for x in out)
    assert not any(x.startswith("    1d шорти") for x in out)


def test_s14_band_file_written_by_the_band_stage_is_read_back(tmp_path, s14):
    """verify_s14_1d_branch.band_doc + write_atomic: format / setup / passport check written, no temp file left, the
    reconciliation reads it; a passport check off 1868 / -0.049 makes the same file unusable."""
    import verify_s14_1d_branch as b14

    p = tmp_path / "band_1d_rows.json"
    rows = {"1d шорти": {"r": BAND_R, "days": 20}}
    b14.write_atomic(p, json.dumps(b14.band_doc(rows, {"n": 1868, "mean": -0.04904}, "2026-12-10 05:00 UTC"), ensure_ascii=False))
    assert not (tmp_path / "band_1d_rows.json.tmp").exists()
    doc = json.loads(p.read_text(encoding="utf-8"))
    assert (doc["format"], doc["setup"], doc["passport_check"]) == (1, "S14", {"n": 1868, "mean": -0.04904})
    out = mod.s14_branch_lines([_d1(i, "short") for i in range(3)], p)
    assert any(x.startswith("- A.3 смуга паспорта 1d (band_1d_rows.json: ") and "контроль паспорта n 1868, -0.049;" in x for x in out)
    assert any(x.startswith("    1d шорти (днів сигналу паспорта 20): n_факт 3; смуга n 30 з 40") for x in out)
    b14.write_atomic(p, json.dumps(b14.band_doc(rows, {"n": 1869, "mean": -0.049}, "x")))
    assert any(
        x.startswith("- A.3: файл смуги непридатний (band_1d_rows.json: контроль паспорта n 1869") for x in mod.s14_branch_lines([], p)
    )


@pytest.mark.parametrize(
    ("days", "shown"),
    [(20, "20"), ({"n": 20}, "?"), ("20 днів", "?"), (True, "?"), (20.0, "?"), (None, "?")],
)
def test_s14_band_days_printed_only_when_an_int(tmp_path, s14, days, shown):
    """Item 607 (review s14-run-rows, п. 11): `days` of a foreign or edited band file is not printed as a dict or text."""
    rows = {"1d шорти": {"r": BAND_R, "days": days}, "1d обидва боки": {"r": BAND_R + [0.0] * 5, "days": 22}}
    out = mod.s14_branch_lines([_d1(i, "short") for i in range(3)], _band_file(tmp_path, rows=rows))
    sh = next(x for x in out if x.startswith("    1d шорти"))
    assert sh.startswith(f"    1d шорти (днів сигналу паспорта {shown}): n_факт 3; смуга n 30 з 40")


def test_s14_branch_caveat_and_flag_when_the_excess_sits_on_the_1d_branch(tmp_path, s14):
    """Review 10.12, пп. 4-5: main mean above the n 50 band and its wider CI above 0, «без 1d» inside the band with a CI
    holding 0 -> the A.4 caveat and the band flag (both band kinds named)."""
    rows = [_d1(i, "short", 2.0) for i in range(20)]
    rows += [
        {
            "timeframe": "4h",
            "side": "long",
            "signal_ts": T0 + i * DAY + 3_600_000,
            "r_demo": 1.0 if i % 2 else -1.0,
            "link_id": f"h{i}",
            "symbol": "Y/USDT:USDT",
        }
        for i in range(20)
    ]
    out = mod.s14_branch_lines(rows, _band_file(tmp_path))
    assert any(x.startswith("- A.4 ЗАСТЕРЕЖЕННЯ першим рядком звіту") for x in out)
    assert (
        "- A.4 ПРАПОРЕЦЬ першим рядком звіту (смуга n 50: i.i.d. і ковзна): основний вище, «без 1d» всередині — "
        "надлишок над паспортом тримається на гілці 1d; статус не підвищується"
    ) in out


def test_s14_branch_nan_r_is_dropped_everywhere_so_n_agree(tmp_path, s14):
    """Review 10.12, п. 5: a NaN r_demo is dropped by the stat, the bar CI, the gate and the band alike (n of the 1d row = n of A.4)."""
    rows = [_d1(i, "short", 0.5 + i) for i in range(4)] + [_d1(4, "short", float("nan"))]
    rows += [{**_d1(i, "short"), "timeframe": "4h", "link_id": f"h{i}", "r_demo": 0.1 * i} for i in range(5)]
    out = mod.s14_branch_lines(rows, _band_file(tmp_path))
    assert next(x for x in out if x.startswith("- A.2 1d (лише 1d-угоди)")).split("n ")[1].lstrip().startswith("4,")
    assert any(x.startswith("- A.4 поріг читання 1d: 1d-угод 4 (") for x in out)
    assert any(x.startswith("- 1d-шортів 4 з ") for x in out)
    assert next(x for x in out if x.startswith("- A.1 основний рядок, усі 10: ")).split("n ")[1].lstrip().startswith("9,")


def test_open_and_other_are_classified_at_the_cutoff():
    """opened_ts < cutoff <= closed_ts -> open at the cutoff, whatever the status is today; filled after it -> other."""
    c = CUTOFF
    rows = {
        "closed_after": {"status": "closed", "signal_ts": c - 9, "opened_ts": c - 5, "closed_ts": c + 1},
        "closed_at": {"status": "closed", "signal_ts": c - 8, "opened_ts": c - 5, "closed_ts": c},
        "still_open": {"status": "open", "signal_ts": c - 7, "opened_ts": c - 5},
        "open_no_time": {"status": "open", "signal_ts": c - 6, "opened_ts": None},
        "open_late": {"status": "open", "signal_ts": c - 4, "opened_ts": c},
        "closed_late": {"status": "closed", "signal_ts": c - 3, "opened_ts": c + 1, "closed_ts": c + 2},
        "cancelled": {"status": "cancelled", "signal_ts": c - 2},
        # closed without a close time: it may have closed before the cutoff, so not "open"; stays "other" as load_s12 put it
        "closed_no_time": {"status": "closed", "signal_ts": c - 1, "opened_ts": c - 5, "closed_ts": None},
    }
    rows = {k: {**v, "link_id": k} for k, v in rows.items()}
    g = {"closed": [], "missed": [{"link_id": "m"}], "orphaned": [], "open": [], "other": []}
    for k in ("still_open", "open_no_time", "open_late"):
        g["open"].append(rows[k])
    for k in ("closed_after", "closed_at", "closed_late", "cancelled", "closed_no_time"):
        g["other"].append(rows[k])
    out = mod.at_cutoff(g, c)
    assert [r["link_id"] for r in out["open"]] == ["closed_after", "closed_at", "still_open", "open_no_time"]
    assert [r["link_id"] for r in out["other"]] == ["open_late", "closed_late", "cancelled", "closed_no_time"]
    assert out["missed"] == g["missed"] and out["closed"] == [] and out["orphaned"] == []
    assert len(g["open"]) == 3  # the input groups are not changed


def test_run_counts_a_trade_closed_after_the_cutoff_as_open_and_filled(tmp_path, migrated_db, offline):
    """A repeat after the open trade closed gives the same open / other and filled counts as the run at the cutoff."""
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute(
        "UPDATE demo_trade SET status = 'closed', exit = 100.0, closed_ts = ?, pnl_usd = 0.0, r_multiple = 0.0, "
        "exit_reason = 'breakeven' WHERE symbol LIKE 'OPN/%'",
        (CUTOFF + 600_000,),
    )
    con.commit()
    con.close()
    lines = _run(tmp_path, db)
    assert "missed 1; open 1; orphaned 0; other 0" in lines[1] and lines[1].startswith("закритих 15;")
    assert _line(lines, "- v5:")[0].startswith("- v5: заповнено 16, не заповнено 1")


def _shadow(con: sqlite3.Connection, pid: int, base: str, decided: int, resolved: int | None) -> None:
    """A skipped S38 signal decided at ``decided`` and its shadow plan, resolved at ``resolved`` (a short at the target,
    unix ms) or still open (None)."""
    link = f"td-S38-s-4h-{base}-{decided // 1000}"
    con.execute(
        "INSERT INTO exec_audit (ts, venue, kind, link_id, symbol, setup, payload) VALUES (?, 'bybit-demo', 'skipped', ?, ?, 'S38', ?)",
        (decided, link, f"{base}/USDT:USDT", json.dumps({"violations": ["score 1 < 2"]})),
    )
    done = {"status": "resolved", "outcome": "target", "fill": 100.0, "exit": 94.0, "r_result": 1.9}
    if resolved is not None:
        done["resolved_ts"] = resolved // 1000
    plan = {
        "id": pid, "created_ts": decided // 1000, "exchange": "bybit", "symbol": f"{base}/USDT:USDT", "instrument": "perp",
        "side": "short", "entry_type": "market", "entry": 100.0, "stop": 103.0, "target": 94.0,
        "expires_ts": decided // 1000 + 7 * 86_400, "verdict": "enter",
        "tags": json.dumps(["src:demo-shadow", "setup:S38", "tf:4h", "demo:skipped"]),
        **(done if resolved is not None else {"status": "open"}),
    }  # fmt: skip
    con.execute(f"INSERT INTO trade_plan ({', '.join(plan)}) VALUES ({', '.join('?' * len(plan))})", tuple(plan.values()))


def test_shadow_plans_repeat_at_the_cutoff_whatever_the_run_time(tmp_path, migrated_db, offline):
    """Two runs on the same cutoff, the second later and after a shadow plan resolved past the cutoff: the same report
    (only the run-time header and the RSS line differ). Before 20.11 the second run counted that plan resolved."""
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    _shadow(con, 1, "SH1", CUTOFF - 3 * DAY, CUTOFF - DAY)  # resolved before the cutoff: in both runs
    _shadow(con, 2, "SH2", CUTOFF - DAY, None)  # open at the cutoff
    con.commit()
    con.close()
    out = tmp_path / "out"
    out.mkdir()
    assert mod.run(str(db), CUTOFF, out, "bybit", "a", now_ms=NOW) == 0
    con = sqlite3.connect(db)
    con.execute(
        "UPDATE trade_plan SET status = 'resolved', outcome = 'target', fill = 100.0, exit = 94.0, resolved_ts = ? WHERE id = 2",
        ((CUTOFF + 3_600_000) // 1000,),
    )
    con.commit()
    con.close()
    assert mod.run(str(db), CUTOFF, out, "bybit", "b", now_ms=NOW + 5 * DAY) == 0

    def body(tag: str) -> list[str]:
        lines = (out / f"{tag}.txt").read_text(encoding="utf-8").splitlines()
        return [x for x in lines[1:] if not x.startswith("seed ")]

    a, b = body("a"), body("b")
    assert a == b
    sk, _ = _line(a, "- skipped:")
    assert "n 2, з R 1, відкрито 1" in sk  # SH2 open at the cutoff in both runs
    # the plan does count as resolved once the cutoff is past its resolution
    assert mod.run(str(db), CUTOFF + 2 * 3_600_000, out, "bybit", "c", now_ms=NOW + 5 * DAY) == 0
    assert "n 2, з R 2, відкрито 0" in _line(body("c"), "- skipped:")[0]


def test_run_prints_the_n_ref_band_from_the_setup_config(tmp_path, migrated_db, offline, s3):
    db = _store(migrated_db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET setup = 'S3'")
    con.commit()
    con.close()
    lines = _run(tmp_path, db)
    band = "смуга n=50 (docs/CHECKPOINT-2026-11-30.md:202): i.i.d. [-0.388; +0.265], ковзна [-0.545; +0.494]"
    assert any(x.startswith(band) for x in lines)
    assert mod.ref_band_line().startswith(band)
    mod.configure("S38")
    assert mod.ref_band_line().startswith("смуга n=50 (docs/CHECKPOINT-2026-11-30.md:208): i.i.d. [-0.296; +0.245]")


def test_main_selects_the_setup(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(mod, "run", lambda *a, **k: seen.update(setup=mod.SETUP, seen=k.get("seen_ms")) or 0)
    try:
        assert (
            mod.main(
                [
                    "--stage",
                    "run",
                    "--cutoff",
                    "2026-11-19T00:00",
                    "--setup",
                    "S40",
                    "--seen-cutoff",
                    "2026-11-12T10:00",
                    "--cache-dir",
                    str(tmp_path),
                ]
            )
            == 0
        )
    finally:
        mod.configure("S38")
    assert seen == {"setup": "S40", "seen": _ms(2026, 11, 12, 10)}


def test_signal_day_rows_only_under_the_main_row_and_placebo_rows_reach_run(tmp_path, migrated_db, offline, monkeypatch):
    """Review 09.12, remark 4: with the seen / new split on, «один день сигналу» stands once, right under «усі N» (its
    passport line in between), not under versions or the split rows; --placebo-rows goes from main into run."""
    db = _store(migrated_db)
    assert mod.run(str(db), CUTOFF, tmp_path, "bybit", "t", now_ms=NOW, seen_ms=SEEN) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    at = [i for i, x in enumerate(lines) if x.startswith("    один день сигналу — одна ставка")]
    assert len(at) == 1
    owner = next(x for x in reversed(lines[: at[0]]) if x.startswith("- "))
    assert owner.startswith("- усі 15 ") and "нові" not in owner and "бачені" not in owner
    assert lines[at[0] + 1].startswith("    Δ до плацебо") and "4h-шортів 15" in lines[at[0] + 1]
    assert "v2 не раніше" in lines[at[0] + 1] and "--stage counts" in lines[at[0] + 1]
    seen: dict = {}
    monkeypatch.setattr(mod, "run", lambda *a, **k: seen.update(k) or 0)
    argv = ["--stage", "run", "--cutoff", "2026-11-19T00:00", "--placebo-rows", str(tmp_path / "rows.json")]
    try:
        assert mod.main([*argv, "--cache-dir", str(tmp_path)]) == 0
    finally:
        mod.configure("S38")
    assert seen["placebo_rows"] == tmp_path / "rows.json"


def test_run_needs_the_registered_cutoff(tmp_path):
    with pytest.raises(SystemExit) as e:
        mod.main(["--stage", "run", "--db", str(tmp_path / "x.sqlite"), "--cache-dir", str(tmp_path)])
    assert e.value.code == 2


# ---------------------------------------------------------------- the S38 review on the first N without gold (--first-n)


def _insert(db: Path, rows: list[dict]) -> Path:
    con = sqlite3.connect(db)
    for r in rows:
        con.execute(f"INSERT INTO demo_trade ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})", tuple(r.values()))
    con.commit()
    con.close()
    return db


def _review_db(migrated_db: Path) -> Path:
    """15 v5 trades (12 tagged, 3 untagged) and one PAXG trade (+2R) closed between U2 and L3."""
    return _insert(_store(migrated_db), [_row(2, "PAXG", "closed", 2.0, h=8)])


# by close: L0 U0 L1 U1 L2 U2 (PAXG) L3 L4 L5 L6 ...: the first 10 without gold end at L6-A5
FIRST10 = ["L0-MID1", "L0-U0", "L1-A1", "L1-U1", "L2-A2", "L2-U2", "L3-MID2", "L4-A3", "L5-A4", "L6-A5"]
R10 = TAGGED_R[:7] + UNTAGGED_R
B2 = SEEN + 5 * 3_600_000  # 2026-11-01 13:00: L5 closes between SEEN and B2, L6 after B2


def test_smoke_first_n_counts_the_sample_and_says_how_many_are_missing(migrated_db, capsys):
    db = _review_db(migrated_db)
    assert mod.smoke_first_n(str(db), 20, (SEEN, B2), now_ms=NOW) == 0
    out = capsys.readouterr().out
    assert "closed with R: 16;" in out and "gold v5 closed with R: 1 (PAXG 1, XAUT 0)" in out
    assert "review population (v5 without gold): 15;" in out
    assert "n < 20: 15 closed, бракує 5" in out and "sample hash" not in out
    assert "< 2026-11-01 08:00: 8; [2026-11-01 08:00; 2026-11-01 13:00): 1; ≥ 2026-11-01 13:00: 6" in out
    assert "entry kinds {'maker': 15}" in out
    for word in ("середнє", "mean", "сума", "R>0", "смуга", "рішення", "✓", "✗"):
        assert word not in out, word
    for r in {*R10, statistics.fmean(R10), sum(R10), statistics.fmean(TAGGED_R + UNTAGGED_R)}:
        assert f"{r:+.3f}" not in out and f"{r:+.2f}" not in out


def test_smoke_first_n_names_the_nth_trade_and_the_hash(migrated_db, capsys):
    assert mod.smoke_first_n(str(_review_db(migrated_db)), 10, now_ms=NOW) == 0
    out = capsys.readouterr().out
    h = mod.s38r.sample_hash([{"link_id": x} for x in FIRST10])
    assert f"A5, link_id L6-A5; trades on its close ms 1; sample hash {h}" in out


def test_run_first_n_refuses_without_r_until_the_nth_trade_closes(tmp_path, migrated_db, offline, capsys):
    assert mod.run_first_n(str(_review_db(migrated_db)), 20, tmp_path, "bybit", "t", now_ms=NOW) == 2
    out = capsys.readouterr().out
    assert "refused: n < 20 (15 closed v5 trades without gold, бракує 5)" in out
    assert "середнє" not in out and not list(tmp_path.glob("*.txt")) and offline["fetch"] == 0


def test_run_first_n_review_rows(tmp_path, migrated_db, offline):
    db = _review_db(migrated_db)
    _insert(db, [_row(13, "LATE", "closed", 2.0)])  # closed (before NOW) after the 10th: never changes the sample
    assert mod.run_first_n(str(db), 10, tmp_path, "bybit", "t", (SEEN, B2), now_ms=NOW) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    h = mod.s38r.sample_hash([{"link_id": x} for x in FIRST10])
    assert f"link_id L6-A5; угод на мілісекунді сотої 1; хеш {h}" in _line(lines, "- вибірка: n 10; сота:")[0]
    assert (
        "золото 1 {'PAXG': 1}; нічия на мілісекунді сотої (v5 без золота, більший order_key) 0 []; не v5 / без R 0"
        in (_line(lines, "- закриті < cutoff поза вибіркою")[0])
    )
    main, dec = _line(lines, "- усі 10 (основний рядок")
    assert f"середнє {statistics.fmean(R10):+.3f}" in main and mod.s38r.DECISION_EARLY in dec  # n 10 < 100: no decision
    gold = _line(lines, "- з золотом")[0]
    assert "n 11," in gold and f"Δ з − без {(sum(R10) + 2.0) / 11 - statistics.fmean(R10):+.3f}" in gold and "Σ R +2.00" in gold
    assert "найкращий день 2026-10-31: n 1, Σ R +2.00" in _line(lines, "- днів сигналу 7;")[0]
    assert "n  9," in _line(lines, "- без найкращого дня сигналу (2026-10-31")[0]
    assert "n 10," in _line(lines, "- без 2026-12-04 (описово)")[0]
    assert "n  8," in _line(lines, "- усі 10: закриті < 2026-11-01 08:00")[0]
    assert "n  1," in _line(lines, "- усі 10: закриті [2026-11-01 08:00; 2026-11-01 13:00)")[0]
    assert "n  1," in _line(lines, "- усі 10: закриті ≥ 2026-11-01 13:00")[0]
    for name in ("журнал", "з цін", "без позначених"):
        assert any(x.startswith(f"- чутливість P&L «{name}»") for x in lines)
    data = json.loads((tmp_path / "t_rows.json").read_text(encoding="utf-8"))
    assert data["sample_hash"] == h and sorted(r["link_id"] for r in data["rows"]) == sorted(FIRST10)


def test_run_refuses_when_the_sample_hash_at_the_cutoff_differs(tmp_path, migrated_db, offline, capsys):
    db = _review_db(migrated_db)
    assert mod.run(str(db), NOW, tmp_path, "bybit", "t", now_ms=NOW, review_n=10, review_hash="000000000000") == 2
    out = capsys.readouterr().out
    assert "refused: the sample at the cutoff (10, hash" in out and "differs from the selection 000000000000" in out
    assert not (tmp_path / "t.txt").exists() and not (tmp_path / "t_rows.json").exists()
    assert offline["fetch"] == 0 and "середнє" not in out


def test_run_first_n_shows_a_tie_on_the_nth_millisecond_apart(tmp_path, migrated_db, offline):
    db = _review_db(migrated_db)
    _insert(db, [_row(6, "ZZ", "closed", 2.0)])  # the same close ms as L6-A5, a larger link_id: outside by the key
    assert mod.run_first_n(str(db), 10, tmp_path, "bybit", "t", now_ms=NOW) == 0
    lines = (tmp_path / "t.txt").read_text(encoding="utf-8").splitlines()
    assert "угод на мілісекунді сотої 2;" in _line(lines, "- вибірка: n 10; сота:")[0]
    assert "більший order_key) 1 ['L6-ZZ']; не v5 / без R 0" in _line(lines, "- закриті < cutoff поза вибіркою")[0]


def test_band_marker_of_thirty_is_labelled_in_a_review_run():
    s = {"n": 100, "mean": 0.1, "ci": (-0.1, 0.3)}
    assert mod.REVIEW_BAND_NOTE in mod.passport_lines(s, review=True)[0]
    assert mod.REVIEW_BAND_NOTE not in mod.passport_lines(s)[0] and "->" in mod.passport_lines(s)[0]
    assert mod.band_tail({**s, "n": 29}, review=True) == ""


def _placebo_files(tmp_path: Path, ids: list[str] = FIRST10, **over) -> tuple[Path, Path]:
    rows = [{"link_id": x, "setup": "S38"} for x in ("L0-MID1", "L6-A5", "L2-U2", "L9-A8")] + [{"link_id": "Z", "setup": "S39"}]
    p = tmp_path / "rows.json"
    p.write_text(json.dumps({"protocol": "v2", "signal_before": "x", "rows": rows}), encoding="utf-8")
    run = {"review_n": 10, "sample_hash": mod.s38r.sample_hash([{"link_id": x} for x in ids]), "rows": [{"link_id": x} for x in ids]}
    rr = tmp_path / "t_rows.json"
    rr.write_text(json.dumps(run | over), encoding="utf-8")
    return p, rr


@pytest.fixture
def placebo_lines(monkeypatch):
    monkeypatch.setattr(mod.vp, "deltas", lambda rs, k: list(rs))
    monkeypatch.setattr(mod.vp, "line_v2", lambda name, ds: (f"{name}: {len(ds)}", {}, {}))


def test_placebo_stage_filters_v2_rows_by_the_run_sample_link_ids(tmp_path, migrated_db, placebo_lines, capsys):
    db = _review_db(migrated_db)
    p, rr = _placebo_files(tmp_path)
    assert mod.placebo_delta(str(db), 10, p, rr, now_ms=NOW) == 0
    out = capsys.readouterr().out
    assert "sample rows in rows.json 3 / 10" in out and "Δ на 10 (вибірка, за link_id): 3" in out
    assert "усе вікно v2 S38: 4" in out and "(= DB now)" in out


def test_placebo_stage_refuses_when_the_db_sample_changed_after_the_run(tmp_path, migrated_db, placebo_lines, capsys):
    db = _review_db(migrated_db)
    p, rr = _placebo_files(tmp_path)  # the run saw FIRST10
    _insert(db, [_row(0, "EARLY", "closed", 2.0, h=1)])  # a sync after the run: an earlier closed_ts enters the first 10
    assert mod.placebo_delta(str(db), 10, p, rr, now_ms=NOW) == 2
    out = capsys.readouterr().out
    assert "refused: the sample changed since the run" in out
    assert "only in the run ['L6-A5']; only in the DB now ['L0-EARLY']" in out and "Δ на" not in out


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"sample_hash": None}, "has no sample_hash"),
        ({"review_n": 100}, "is a review of n 100, not 10"),
        ({"sample_hash": "000000000000"}, "do not give its sample_hash"),
    ],
)
def test_placebo_stage_refuses_a_run_file_without_a_checkable_sample(tmp_path, migrated_db, placebo_lines, capsys, over, why):
    p, rr = _placebo_files(tmp_path, **over)
    assert mod.placebo_delta(str(_review_db(migrated_db)), 10, p, rr, now_ms=NOW) == 2
    out = capsys.readouterr().out
    assert why in out and "Δ на" not in out


def test_placebo_stage_refuses_without_the_run_file(tmp_path, migrated_db, placebo_lines, capsys):
    p, _ = _placebo_files(tmp_path)
    assert mod.placebo_delta(str(_review_db(migrated_db)), 10, p, tmp_path / "none_rows.json", now_ms=NOW) == 2
    assert "none_rows.json not found" in capsys.readouterr().out


def test_main_placebo_takes_the_run_rows_of_the_out_tag(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(mod, "placebo_delta", lambda db, n, path, run_rows: seen.update(n=n, rr=run_rows) or 0)
    argv = ["--stage", "placebo", "--first-n", "100", "--placebo-rows", "x.json", "--out-tag", "r", "--cache-dir", str(tmp_path)]
    assert mod.main(argv) == 0
    assert seen == {"n": 100, "rr": tmp_path / "r_rows.json"}


@pytest.mark.parametrize(
    "extra",
    [
        ["--stage", "run", "--first-n", "100", "--cutoff", "2026-12-09T00:00"],
        ["--stage", "smoke", "--first-n", "100", "--setup", "S39"],
        ["--stage", "placebo", "--first-n", "100"],
        ["--stage", "placebo", "--placebo-rows", "x.json"],
        ["--stage", "smoke", "--first-n", "150"],
        ["--stage", "run", "--first-n", "10"],
    ],
)
def test_first_n_argument_errors(tmp_path, extra):
    try:
        with pytest.raises(SystemExit) as e:
            mod.main([*extra, "--db", str(tmp_path / "x.sqlite"), "--cache-dir", str(tmp_path)])
    finally:
        mod.configure("S38")
    assert e.value.code == 2


def test_main_routes_first_n_with_two_seen_cutoffs(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(mod, "run_first_n", lambda db, n, cache, venue, tag, bounds: seen.update(n=n, b=bounds, tag=tag) or 0)
    argv = ["--stage", "run", "--first-n", "100", "--seen-cutoff", "2026-12-07T17:00", "--seen-cutoff", "2026-12-02T14:00"]
    assert mod.main([*argv, "--cache-dir", str(tmp_path), "--out-tag", "r"]) == 0
    assert seen == {"n": 100, "b": (_ms(2026, 12, 2, 14), _ms(2026, 12, 7, 17)), "tag": "r"}
