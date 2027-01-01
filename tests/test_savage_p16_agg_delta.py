"""Item 16 of IDEA-20261219-savage-system: pure analytics and runner guards (synthetic inputs, labelled)."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

from tradedesk.analytics import savage_p16_agg_delta as p16
from tradedesk.analytics import savage_setup_filter as ssf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import verify_savage_p16_agg_delta as run  # noqa: E402

DAY = date(2026, 12, 15)  # a Tuesday, NYSE open


def test_imbalance_analytic():
    assert p16.imbalance(60.0, 40.0) == pytest.approx(0.2)
    assert p16.imbalance(0.0, 0.0) is None
    assert p16.imbalance(None, 1.0) is None
    assert p16.imbalance(-1.0, 2.0) is None
    assert p16.imbalance_points({120: (3.0, 1.0)}) == {2: pytest.approx(0.5)}


def test_polls_asof_staleness_and_change():
    p = p16.Polls({10: 0.1, 20: 0.3})
    assert p.asof(9) is None
    assert p.asof(10) == 0.1
    assert p.asof(15) == 0.1  # age 5 = MAX_AGE_MIN
    assert p.asof(16) is None  # age 6
    assert p.asof(22) == 0.3
    assert p.change(70, lag=60) is None  # the value at 70 is stale
    q = p16.Polls({0: 0.1, 60: 0.4})
    assert q.change(60, lag=60) == pytest.approx(0.3)


def test_trailing_pct_mid_rank():
    pts = {m: float(m % 10) for m in range(1, 1001)}  # values 0..9, 100 each
    p = p16.Polls(pts)
    # at minute 1000 value 0: below 0, ties 100 of 1000 -> 0.05
    assert p.trailing_pct(1000, window=1440, min_polls=600) == pytest.approx(0.05)
    # at minute 995 value 5: below 5*~100, ties ~100
    v = p.trailing_pct(995, window=1440, min_polls=600)
    assert 0.5 < v < 0.6
    assert p.trailing_pct(500, window=1440, min_polls=600) is None  # only 500 polls


def test_no_lookahead_book_and_events():
    base = {m: (m % 7) / 10 for m in range(0, 2000)}
    later = dict(base)
    for m in range(1500, 2000):
        later[m] = 0.9  # data after t change
    for t in (700, 1200, 1499):
        a, b = p16.Polls(base), p16.Polls(later)
        assert a.asof(t) == b.asof(t)
        assert a.trailing_pct(t) == b.trailing_pct(t)
        assert a.change(t) == b.change(t)


def _bars(day: date, path) -> ssf.Ohlc:
    """Synthetic 1m bars around the ET day: flat 100 with a scripted path."""
    a0 = ssf.et_minute(day, 0, 0) - 120
    o, h, lo, c = {}, {}, {}, {}
    for i in range(0, 24 * 60 + 600):
        m = a0 + i
        px = path(m)
        o[m], h[m], lo[m], c[m] = px, px * 1.0005, px * 0.9995, px
    return ssf.Ohlc(o, h, lo, c)


def test_c1_anchor_and_no_lookahead_bars():
    brk = ssf.et_minute(DAY, 8, 0)  # breaking bar

    start = ssf.et_minute(DAY, 4, 0)

    def path(m):
        if m < start:
            return 100.0
        if m < brk:
            return 100.0 if m % 2 else 100.6  # a 0.6 % range with no new extreme inside the window
        return 99.0  # bar brk breaks the block low

    bars = _bars(DAY, path)
    ev = p16.c1_anchors(bars, [DAY], frozenset())
    assert ev and ev[0][0] == brk and ev[0][1] == 1
    # bars after the anchor changed -> same anchor
    bars2 = _bars(DAY, lambda m: path(m) if m <= brk else 150.0)
    assert p16.c1_anchors(bars2, [DAY], frozenset())[0][:2] == ev[0][:2]
    assert p16.in_c1_window(brk, frozenset())


def test_signed_return_and_event_row():
    close = {10: 100.0, 70: 101.0, 130: 99.0, 250: 102.0}
    assert p16.signed_return(close, 10, 60, 1) == pytest.approx(0.01)
    assert p16.signed_return(close, 10, 60, -1) == pytest.approx(-0.01)
    assert p16.signed_return(close, 10, 5, 1) is None
    book = {"05": p16.Polls({m: 0.0 for m in range(-1000, 11)})}
    r = p16.event_row("C1", 10, -1, DAY, book, close)
    assert r["pct05"] == pytest.approx(0.5) and r["x05"] == pytest.approx(0.0)
    assert r["y240"] == pytest.approx(-0.02)


def test_session_extremes():
    lo_m = ssf.et_minute(DAY, 10, 0)
    hi_m = ssf.et_minute(DAY, 14, 0)
    bars = _bars(DAY, lambda m: 90.0 if m == lo_m else (110.0 if m == hi_m else 100.0))
    assert p16.session_extremes(bars, DAY, frozenset(), frozenset()) == [(lo_m, 1, DAY), (hi_m, -1, DAY)]
    assert p16.session_extremes(bars, date(2026, 12, 19), frozenset(), frozenset()) == []  # Saturday
    assert p16.session_extremes(bars, DAY, frozenset({DAY}), frozenset()) == []


def test_spearman_and_ranks():
    assert p16.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert p16.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert list(p16.ranks([5, 1, 5])) == [2.5, 1.0, 2.5]
    assert p16.spearman([1, 1, 1], [1, 2, 3]) is None
    assert p16.spearman([1, 2], [1, 2]) is None


def test_day_block_ci_and_verdict():
    data = [(f"d{i % 12}", float(i), float(i)) for i in range(72)]
    ci = p16.day_block_rho_ci(data, n_boot=300)
    assert ci["rho"] == pytest.approx(1.0) and ci["days"] == 12 and ci["lo"] == pytest.approx(1.0)
    assert p16.verdict(ci) == "✓"
    assert p16.verdict({**ci, "n": 59}) == "◯"
    assert p16.verdict({"n": 80, "lo": -0.2, "hi": 0.05}) == "✗"
    assert p16.verdict({"n": 80, "lo": -0.2, "hi": 0.3}) == "◯"
    assert p16.verdict({"n": 80, "lo": None, "hi": None}) == "◯"
    again = p16.day_block_rho_ci(data, n_boot=300)
    assert again == ci  # fixed seed


def test_tercile_table():
    data = [("d", float(i), float(i)) for i in range(9)]
    t = p16.tercile_table(data)
    assert [r["n"] for r in t] == [3, 3, 3]
    assert t[0]["mean"] == pytest.approx(1.0) and t[2]["mean"] == pytest.approx(7.0)
    assert p16.tercile_table([]) == []


def test_runner_refusals(tmp_path):
    assert "--reg-commit is required" in run.refusals(None, tmp_path / "o.json")
    out = tmp_path / "o.json"
    out.write_text("{}")
    assert any("exists" in s for s in run.refusals("abc", out))
    bad = run.refusals("0000000000000000000000000000000000000000", tmp_path / "new.json")
    assert any("ancestor" in s for s in bad)


def test_detector_dumps(tmp_path):
    p = tmp_path / "factors.csv"
    p.write_text(
        "date,phase,run_kind,run_utc,dump_side,dump_ms\n"
        "2026-12-15,session,backfill,2026-12-21T13:00,up,1797604200000\n"
        "2026-12-15,session,live,2026-12-15T16:02,down,1797604260000\n"
        "2026-12-16,pre_open,live,2026-12-16T14:26,,\n"
        "2026-12-16,session,live,2026-12-16T16:02,both,1797690600000\n"
    )
    out = run.detector_dumps(p, {date(2026, 12, 15), date(2026, 12, 16)})
    assert out == [(1797604260000 // 60_000, 1, date(2026, 12, 15))]


def test_looks_registered():
    assert run.LOOKS == {date(2026, 12, 31): 1, date(2027, 1, 8): 2}
    with pytest.raises(SystemExit):
        run.main(["--stage", "count", "--end-day", "2026-12-20"])


def test_run_refused_before_last_moves_close(monkeypatch, tmp_path):
    ready_ms = (ssf.session_end_minute(date(2026, 12, 31), ssf.SHORT_DAYS) + 241) * 60_000
    monkeypatch.setattr(run.time, "time", lambda: (ready_ms - 60_000) / 1000)
    with pytest.raises(SystemExit, match="close at"):
        run.main(["--stage", "run", "--reg-commit", "x", "--out", str(tmp_path / "o.json")])
    assert not (tmp_path / "o.json").exists()
