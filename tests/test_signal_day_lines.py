"""scripts/verify_s12_demo_vs_passport.signal_day_lines: the shared «один день сигналу — одна ставка» rows of the
demo-vs-passport scripts (registration 09.12, IDEA-20261030-demo-setups-depth)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_demo_signal_days as vsd  # noqa: E402
import verify_s12_demo_vs_passport as v12  # noqa: E402

H = 3_600_000
D = 24 * H


def ms(day: int, hour: int = 0) -> int:
    return int(datetime(2026, 11, day, tzinfo=UTC).timestamp() * 1000) + hour * H


def trade(i: int, day: int, r: float, side: str = "short", tf: str = "4h") -> dict[str, object]:
    return {"link_id": f"L{i}", "setup": "S38", "side": side, "timeframe": tf, "signal_ts": ms(day, i % 20), "r_demo": r}


def test_lines_without_placebo_rows_say_why() -> None:
    rows = [trade(0, 1, 2.0), trade(1, 1, 1.0), trade(2, 2, -1.0), trade(3, 3, -1.0, side="long")]
    out = v12.signal_day_lines(rows)
    assert len(out) == 2
    assert "днів сигналу 3; найкращий день 2026-11-01: n 2, Σ R +3.00 з +1.00 (частка 300%)" in out[0]
    assert "середній R без нього -1.000 (n 2)" in out[0]
    assert "4h-шортів 3" in out[1] and "тут без Δ" in out[1] and "v2 не раніше 2026-11-09 06:00 UTC" in out[1]
    # the long (03.11 03:00 + 4 h + 7 d) is in a v2 window too: the bound over every trade of the sample is later
    assert "з усіма угодами вибірки — не раніше 2026-11-10 07:00 UTC" in out[1] and "--stage counts" in out[1]
    longs = v12.signal_day_lines([trade(3, 3, -1.0, side="long")])
    assert len(longs) == 1  # no shorts: no placebo row


def test_weekly_v2_window_counts_every_trade_of_the_setup_and_open_ones() -> None:
    """Review 09.12, remark 1 (S14): the week's 4h shorts alone end 09.11 06:00, but the v2 window of S14 also holds an
    earlier closed 1d long (horizon 02.11 + 1 d + 30 d) and an open trade; the line says both, as --stage counts would.
    A row of another setup or signalled after the boundary is not in the window."""
    week = [dict(trade(i, 2, 1.0), setup="S14", status="closed", closed_ts=ms(5)) for i in range(2)]
    old_1d = dict(trade(7, 1, -1.0, side="long", tf="1d"), setup="S14", status="closed", closed_ts=ms(6))
    opn = dict(trade(8, 1, 0.0), setup="S14", status="open")
    other = dict(trade(9, 1, 1.0, tf="1d"), setup="S3", status="open")
    late = dict(trade(10, 20, 1.0), setup="S14", status="open")
    line = vsd.v2_window_line(week, [*week, old_1d, opn, other, late])
    # the week's shorts signal 02.11 00:00 / 01:00: boundary 01:01; the 1d long (01.11 07:00) is in the window
    assert line is not None and "v2 --setups S14 --signal-before 2026-11-02T01:01" in line
    assert "закритих у вікні 3 (1d 1, 4h 2)" in line and "горизонт 2026-12-02 07:00 UTC" in line  # 01.11 07:00 + 1 d + 30 d
    assert "блокують 1 незакритих" in line  # the open S14 trade of 01.11 08:00; S3 and the 20.11 one are outside
    only = vsd.v2_window_line(week, week)  # without them: the 4h horizon, 02.11 01:00 + 4 h + 7 d, and nothing blocks
    assert only is not None and "горизонт 2026-11-09 05:00 UTC" in only and "блокують" not in only
    assert vsd.v2_window_line([dict(trade(3, 3, -1.0, side="long"), setup="S14")], week) is None


def test_lines_take_v2_delta_of_the_sample_by_link_id(tmp_path: Path) -> None:
    rows = [trade(i, 1 + i % 12, 1.0) for i in range(12)]

    def pl(i: int, r_demo: float) -> dict[str, object]:
        ps = [{"1.0": {"r": 0.5, "status": "ok"}} for _ in range(10)]
        return {
            "link_id": f"L{i}",
            "setup": "S38",
            "symbol": "X/USDT:USDT",
            "status": "ok",
            "r_demo": r_demo,
            "day": i,
            "signal_ts": ms(1 + i % 12),
            "placebo": ps,
        }

    doc = {"protocol": "v2", "signal_before": "2026-11-20 00:00", "rows": [pl(i, 1.0) for i in range(12)] + [pl(99, -5.0)]}
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    out = v12.signal_day_lines(rows, path)
    assert "12 з 12 у rows.json" in out[1] and "Δ +0.500" in out[1]  # L99 is outside the sample: not in the Δ
    path.write_text(json.dumps({**doc, "protocol": "v1"}), encoding="utf-8")
    assert "не протокол v2" in v12.signal_day_lines(rows, path)[1]
