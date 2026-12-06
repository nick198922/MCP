"""Report of scripts/verify_demo_vs_placebo_all.py on synthetic rows (no network, no journal)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_demo_vs_placebo_all as M  # noqa: E402

DAY = 86_400_000
GROUPS = {"S38": "S38", "S39": "S39", "S12s": "S12", "S14s": "S14"}


def _row(i: int, group: str, r_demo: float, pl: float) -> dict:
    p = {"coin": "X", "1.0": {"r": pl, "status": "ok"}, "1.5": {"r": pl - 0.05, "status": "ok"}}
    return {
        "link_id": f"{group}-{i}", "setup": GROUPS[group], "group": group, "symbol": f"C{i % 7}/USDT:USDT", "side": "short",
        "tf": "4h", "timeframe": "4h", "signal_ts": i * DAY, "day": i, "version": "v5" if i % 5 else None, "r_demo": r_demo,
        "status": "ok", "sim_signal": {"1.0": {"r": r_demo, "status": "ok"}, "1.5": {"r": r_demo - 0.05, "status": "ok"}},
        "placebo": [p] * 10, "placebo_ng": [p] * 10, "pool_n": 90, "pool_gold": 0, "closed_ts_raw": i * DAY + 1,
    }  # fmt: skip


def _rows(group: str, n: int, demo: float, pl: float) -> list[dict]:
    return [_row(i, group, demo + 0.2 * (-1) ** i, pl) for i in range(n)]


META = {"perps": 3, "n_missing": 0, "btc_missing": 0, "run_wall_ms": M.NOW_MS}


def _report(rows: list[dict], longs: list[dict] | None = None) -> str:
    reg = {r["link_id"]: ("below/down" if r["day"] % 4 else "above/up") for r in rows}
    lg = longs or []
    reg.update({r["link_id"]: "below/down" for r in lg})
    return "\n".join(M.report(rows, rows, lg, reg, META))


def test_report_gives_verdicts_for_every_group() -> None:
    rows = _rows("S38", 40, 0.6, 0.0) + _rows("S39", 40, 0.0, 0.0) + _rows("S12s", 40, -0.6, 0.0) + _rows("S14s", 12, 0.5, 0.0)
    txt = _report(rows)
    verdicts = next(x for x in txt.splitlines() if x.startswith("Вердикти:"))
    assert "S38 ✓" in verdicts  # +0.6R over the placebo, tight: excess over beta
    assert "S39 ≈" in verdicts  # Δ ≈ 0 inside ±0.30R
    assert "S12s ✗" in verdicts  # worse than a random short
    assert "S14s descriptive" in verdicts  # 12 trades
    assert "family 3" in verdicts
    for label in ("D1 усі шорти", "Режим BTC", "Δ below/down", "R плацебо K=10 above/up", "5a persistence", "без XAUT / PAXG"):
        assert label in txt


def test_report_longs_by_regime() -> None:
    rows = _rows("S38", 30, 0.1, 0.0)
    longs = [
        {"link_id": f"L{i}", "group": "S3l", "r_multiple": -0.5, "signal_ts": i * DAY, "timeframe": "4h", "side": "long"} for i in range(12)
    ]
    txt = _report(rows, longs)
    assert "S3l усі" in txt and "S3l below/down" in txt and "усі лонги усі" in txt
    line = next(x for x in txt.splitlines() if "S3l below/down" in x)
    assert "mean -0.500" in line and "sum -6.0R" in line


def test_in_group_filters_side_and_timeframe() -> None:
    spec = M.SHORTS["S14s"]
    assert M.in_group({"setup": "S14", "side": "short", "timeframe": "4h"}, spec)
    assert not M.in_group({"setup": "S14", "side": "short", "timeframe": "1d"}, spec)  # 30-day hold: out of the Δ sample
    assert not M.in_group({"setup": "S14", "side": "long", "timeframe": "4h"}, spec)
