"""The S38 review on the first 100 demo trades without gold (Q-20261112-1): sample, order, ties, decision, day rows."""

from __future__ import annotations

import random
from datetime import UTC, datetime

import pytest

from tradedesk.analytics import s38_demo_review as m

T0 = int(datetime(2026, 10, 26, tzinfo=UTC).timestamp() * 1000)
H = 3_600_000
DAY = 24 * H


def _row(i: int, r: float = 1.0, *, close: int | None = None, base: str | None = None, **kw) -> dict:
    sig = T0 + i * H
    row = {
        "link_id": f"L{i:04d}",
        "setup": "S38",
        "status": "closed",
        "symbol": f"{base or f'C{i}'}/USDT:USDT",
        "signal_ts": sig,
        "opened_ts": sig + H,
        "closed_ts": sig + 2 * H if close is None else close,
        "r_multiple": r,
        "r_demo": r,
        "ver": "v5",
    }
    return row | kw


def test_population_excludes_gold_other_versions_and_rows_without_r():
    assert m.in_review(_row(1))
    assert not m.in_review(_row(2, base="PAXG")) and not m.in_review(_row(3, base="XAUT"))
    assert m.is_gold_review(_row(2, base="PAXG")) and not m.is_gold_review(_row(1))
    assert not m.in_review(_row(4, ver="v6"))
    assert not m.in_review(_row(5, r_multiple=None)) and not m.in_review(_row(6, r_multiple=float("nan")))
    assert not m.in_review(_row(7, status="open")) and not m.in_review(_row(8, setup="S3"))
    assert not m.in_review(_row(9, closed_ts=None))


def test_sample_orders_by_close_then_open_then_link_id_whatever_the_input_order():
    same = T0 + 50 * H
    rows = [
        _row(3, close=same, opened_ts=T0 + 5 * H),
        _row(1, close=same, opened_ts=T0 + 4 * H),
        _row(2, close=same, opened_ts=T0 + 4 * H),  # same open ms as L0001: the link id decides
        _row(0, close=same - 1),
    ]
    want = ["L0000", "L0001", "L0002", "L0003"]
    for seed in range(5):
        random.Random(seed).shuffle(rows)
        assert [r["link_id"] for r in m.sample(rows, 4)] == want
    assert [r["link_id"] for r in m.sample(rows, 2)] == want[:2]
    assert m.ties_at(rows, same) == 3


def test_later_trades_never_change_the_sample_or_its_hash():
    rows = [_row(i, r=(-1.0) ** i) for i in range(150)]
    rows.insert(7, _row(500, base="PAXG", close=T0 + 9 * H))  # gold closed early: not in the sample
    smp = m.sample(rows, 100)
    h, cut = m.sample_hash(smp), m.effective_cutoff(smp, 100)
    assert len(smp) == 100 and cut == int(smp[-1]["closed_ts"]) + 1
    assert "L0500" not in {r["link_id"] for r in smp}
    later = [dict(r, r_multiple=-5.0, r_demo=-5.0) if int(r["closed_ts"]) >= cut else r for r in rows]
    later += [_row(i) for i in range(150, 170)]
    assert m.sample_hash(m.sample(later[::-1], 100)) == h
    assert m.sample_hash(m.sample([r for r in rows if int(r["closed_ts"]) < cut], 100)) == h


def test_effective_cutoff_waits_for_the_nth_trade():
    smp = m.sample([_row(i) for i in range(94)], 100)
    assert len(smp) == 94 and m.effective_cutoff(smp, 100) is None


def test_gold_rows_are_strictly_before_the_cutoff():
    g = [_row(1, base="PAXG", close=T0 + 10 * H), _row(2, base="XAUT", close=T0 + 11 * H), _row(3)]
    assert [r["link_id"] for r in m.gold_rows(g, T0 + 11 * H)] == ["L0001"]
    assert len(m.gold_rows(g, T0 + 11 * H + 1)) == 2


@pytest.mark.parametrize(
    ("mean", "n", "want"),
    [
        (-0.373, 100, m.DECISION_INSIDE),
        (-0.3731, 100, m.DECISION_BELOW),
        (0.333, 100, m.DECISION_INSIDE),
        (0.3331, 100, m.DECISION_ABOVE),
        (0.0, 100, m.DECISION_INSIDE),
        (0.9, 99, m.DECISION_EARLY),
        (None, 100, m.DECISION_EARLY),
    ],
)
def test_decision_thresholds_are_strict(mean, n, want):
    assert m.decision(mean, n) == want


def test_band_label_and_mde():
    assert m.band_label(0.163).startswith("всередині") and m.band_label(0.2).startswith("≈")
    assert m.band_label(0.334).startswith("поза") and m.band_label(-0.374).startswith("поза")
    assert m.mde80((-0.1, 0.292)) == pytest.approx(2.8 * 0.392 / 3.92)
    assert m.mde80(None) is None


def test_segments_split_closes_by_the_earlier_looks():
    b = (100, 200)
    assert [m.segment(t, b) for t in (99, 100, 199, 200, 500)] == [0, 1, 1, 2, 2]
    assert m.segment_labels(["a", "b"]) == ["< a", "[a; b)", "≥ b"]
    assert m.segment_labels(["a"]) == ["< a", "≥ a"]


def test_best_day_and_without_a_day():
    rows = [_row(0, 1.0), _row(1, 1.0), _row(24, 2.0), _row(48, -0.5)]  # days 26.10 (+2), 27.10 (+2), 28.10 (-0.5)
    bd = m.best_day(rows)
    assert (bd.n_days, bd.day, bd.n, bd.total) == (3, "2026-10-26", 2, 2.0)  # a tie goes to the earlier day
    assert bd.share == pytest.approx(2.0 / 3.5)
    assert [r["link_id"] for r in bd.rest] == ["L0024", "L0048"]
    neg = m.best_day([_row(0, -1.0), _row(24, -0.5)])
    assert neg.day == "2026-10-27" and neg.share is None
    assert m.best_day([]).day is None
    assert [r["link_id"] for r in m.without_day(rows, "2026-10-27")] == ["L0000", "L0001", "L0048"]


def test_filter_placebo_rows_by_link_id():
    rows = [{"link_id": "a"}, {"link_id": "b"}, {"link_id": "c"}]
    kept, miss = m.filter_by_link(rows, ["a", "c", "z"])
    assert [r["link_id"] for r in kept] == ["a", "c"] and miss == ["z"]


def test_link_diff_names_both_sides_of_a_changed_sample():
    assert m.link_diff(["b", "a", "c"], ["c", "d", "a"]) == (["b"], ["d"])
    assert m.link_diff(["a", "b"], ["b", "a"]) == ([], [])
