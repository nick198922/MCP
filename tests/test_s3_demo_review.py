"""analytics/s3_demo_review (Q-20261030-3) and scripts/verify_s3_demo_review_n100.py on a synthetic read-only store."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from tradedesk.analytics import s3_demo_review as rv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_s3_demo_review_n100 as mod  # noqa: E402

H = 3_600_000
T0 = 1_761_000_000_000  # 2025-10-20 22:40 UTC


def _row(i: int, r: float, **kw: object) -> dict[str, object]:
    base = {
        "link_id": f"td-S3-{i:03d}",
        "setup": "S3",
        "status": "closed",
        "version": "v3" if i % 2 else None,
        "symbol": "BTC/USDT:USDT",
        "timeframe": "4h",
        "side": "long",
        "entry_kind": "maker",
        "exit_reason": "stop" if r < 0 else "target",
        "signal_ts": T0 + i * H - 4 * H,
        "opened_ts": T0 + i * H - 3 * H,
        "closed_ts": T0 + i * H,
        "r_multiple": r,
        "pnl_usd": r * 10,
        "risk_usd": 10.0,
        "venue": "bybit-demo",
    }
    base.update(kw)
    return base


def test_population_tags_and_order_with_ties() -> None:
    rows = [
        _row(1, 1.0),
        _row(2, -1.0, version="v4"),  # another S3 version: not in the review
        _row(3, 0.5, r_multiple=None),  # no R: cannot be measured
        _row(4, 0.2, status="open"),
        _row(5, 0.1, closed_ts=None),
        _row(6, 0.3, setup="S12"),
        _row(7, -0.5, closed_ts=T0 + H, opened_ts=T0 - 5 * H),  # same close as #1, opened earlier -> first
        _row(8, 0.0),
    ]
    got = [r["link_id"] for r in rv.first_n(rows)]
    assert got == ["td-S3-007", "td-S3-001", "td-S3-008"]


def test_first_n_ignores_trades_closed_after_the_nth() -> None:
    rows = [_row(i, (-1) ** i * 0.1 * i) for i in range(1, 121)]
    pick = rv.first_n(rows)
    assert len(pick) == 100 and pick[-1]["link_id"] == "td-S3-100"
    changed = [*rows[:100], *(_row(i, 9.9, closed_ts=T0 + i * H) for i in range(101, 130))]
    assert rv.sample_hash(rv.first_n(changed)) == rv.sample_hash(pick)
    assert rv.mean_r(rv.first_n(changed)) == pytest.approx(rv.mean_r(pick))


def test_decision_strict_at_the_frozen_band() -> None:
    assert (rv.DROP_FLOOR, rv.CARD_CEILING) == (-0.418, 0.307)
    assert rv.decision(-0.9, 99) == rv.DECISION_EARLY
    assert rv.decision(None, 100) == rv.DECISION_EARLY
    assert rv.decision(-0.4181, 100) == rv.DECISION_DROP
    assert rv.decision(-0.418, 100) == rv.DECISION_KEEP
    assert rv.decision(0.307, 100) == rv.DECISION_KEEP
    assert rv.decision(0.3071, 100) == rv.DECISION_CARD
    assert rv.band_label(0.0).startswith("✓")
    assert rv.band_label(-0.35).startswith("≈")
    assert rv.band_label(0.2).startswith("≈")
    assert rv.band_label(-0.5).startswith("✗")


def test_same_second_lists_neighbours_without_changing_the_order() -> None:
    s0 = 1_800_000_000_000  # a whole UTC second
    rows = [
        _row(1, -1.0, closed_ts=s0 + 999),
        _row(2, -1.0, closed_ts=s0 + 5),
        _row(3, -1.0, closed_ts=s0 + 1000),  # next second: out
        _row(4, -1.0, closed_ts=s0 - 1),  # previous second: out
        _row(5, -1.0, closed_ts=s0 + 7, version="v4"),  # another tag: out
    ]
    assert [r["link_id"] for r in rv.same_second(rows, s0 + 999)] == ["td-S3-002", "td-S3-001"]
    assert [r["link_id"] for r in rv.first_n(rows, 2)] == ["td-S3-004", "td-S3-002"]


def test_helpers() -> None:
    assert rv.base("XAUT/USDT:USDT") == "XAUT" and rv.is_gold({"symbol": "PAXG/USDT:USDT"})
    rows = [_row(i, float(i)) for i in range(1, 7)]
    assert [r["r_multiple"] for r in rv.without_top(rows, 2)] == [1.0, 2.0, 3.0, 4.0]
    assert rv.mean_r([]) is None


def _db(tmp_path: Path, rows: list[dict[str, object]]) -> str:
    path = tmp_path / "demo.sqlite"
    cols = list(rows[0])
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE demo_trade ({', '.join(cols)})")
    con.executemany(f"INSERT INTO demo_trade VALUES ({', '.join('?' * len(cols))})", [tuple(r[c] for c in cols) for r in rows])
    con.commit()
    con.close()
    return str(path)


def test_register_prints_no_r(tmp_path: Path) -> None:
    rows = [_row(i, 3.25 if i % 3 else -1.0, symbol="XAUT/USDT:USDT" if i == 5 else "BTC/USDT:USDT") for i in range(1, 41)]
    out = "\n".join(mod.register(_db(tmp_path, rows), T0 + 1000 * H))
    assert "у вибірці перегляду (тег ∅ / v3, з r_multiple): 40" in out and "бракує 60" in out
    assert "XAUT / PAXG 1" in out
    for word in ("3.25", "середнє", "stop", "target", "сума"):
        assert word not in out


def test_full_needs_100_and_gives_the_decision(tmp_path: Path) -> None:
    few = [_row(i, -1.0) for i in range(1, 60)]
    with pytest.raises(SystemExit):
        mod.full(_db(tmp_path, few), T0 + 1000 * H)
    # 50 stops (-1R) and 50 targets (+0.2R) -> mean -0.4 (inside); 10 later stops must not move it
    rows = [_row(i, -1.0 if i <= 50 else 0.2) for i in range(1, 101)] + [_row(i, -1.0) for i in range(101, 111)]
    (tmp_path / "b").mkdir()
    out, kept = mod.full(_db(tmp_path / "b", rows), T0 + 1000 * H)
    text = "\n".join(out)
    assert len(kept) == 100
    assert "середнє -0.400" in text
    assert f"рішення Q-20261030-3: {rv.DECISION_KEEP}" in text
    assert "гілка 1d" in text and "без XAUT / PAXG" in text


def test_full_lists_other_tag_tie_and_orphaned(tmp_path: Path) -> None:
    """Critic B 01.12, remark 5: the lists the report relies on match the registration."""
    rows = [_row(i, -1.0 if i <= 50 else 0.2) for i in range(1, 101)]
    rows.append(_row(151, -1.0, version="v4", closed_ts=T0 + 50 * H + 5))  # another tag before the 100th: out
    rows.append(_row(200, 5.0, closed_ts=T0 + 100 * H, opened_ts=T0 + 99 * H))  # tie on the 100th close, opened later
    rows.append(_row(152, 0.0, status="orphaned", closed_ts=None, r_multiple=None, signal_ts=T0 + 10 * H))
    out, kept = mod.full(_db(tmp_path, rows), T0 + 1000 * H)
    text = "\n".join(out)
    ids = {r["link_id"] for r in kept}
    assert len(kept) == 100 and "td-S3-200" not in ids and "td-S3-151" not in ids
    assert "td-S3-100" in text and "(на цій мілісекунді угод 2)" in text
    assert "у тій самій секунді, що сота" in text and "('BTC', 'td-S3-200', 'поза')" in text
    assert "закриті після сотої до --cutoff (не входять): [('BTC'," in text
    assert "інший тег до сотої (не входять): [('v4', 'td-S3-151')]" in text
    assert "orphaned із сигналом до ефективного cutoff: 1 [('BTC', 'td-S3-152')]" in text
    assert "сценарій: orphaned = −1R" in text
    assert "середнє -0.400" in text and f"рішення Q-20261030-3: {rv.DECISION_KEEP}" in text
