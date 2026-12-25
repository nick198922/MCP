"""Checkpoint 2026-11-30 report: pure rules (analytics/checkpoint.py) and the read-only script on a small fixture DB."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

from tradedesk.analytics import checkpoint as cp
from tradedesk.analytics.carry_rules import DECISION_DELAY_MS
from tradedesk.store import Store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import checkpoint_report as script  # noqa: E402

H = 3_600_000
DAY = 86_400_000
T = cp._ms(2026, 10, 18)  # a carry entry cycle
NOW = cp._ms(2026, 11, 2, 12)
V9 = cp._ms(2026, 10, 31, 10)  # after S12's v9 epoch
S1 = cp._ms(2026, 11, 12)  # S28 with score >= 1: its row counts signals from 10.11 only (item 507)
NOW_S1 = cp._ms(2026, 12, 3)
BENCH = json.loads((Path(__file__).resolve().parent.parent / "docs/paper/bench.json").read_text(encoding="utf-8"))


def _trade(i: int, setup: str, r: float, *, tf: str = "4h", opened: int | None = None, version: str | None = None, **kw):
    o = opened if opened is not None else V9 + i * H
    row = {"link_id": f"{setup}-{i}", "setup": setup, "timeframe": tf, "status": "closed", "signal_ts": o - 8 * H}
    return row | {"opened_ts": o, "closed_ts": o + H, "r_multiple": r, "version": version} | kw


def _row(rows, key):
    return next(r for r in rows if r["key"] == key)


# ------------------------------------------------------------------------------------------------------ demo


def test_decision_band_takes_largest_n_prime_and_the_wider_end():
    s28 = next(s for s in cp.DEMO if s.setup == "S28").bands
    assert cp.decision_band(s28, 45)["n_ref"] == 30
    b = cp.decision_band(s28, 120)
    assert b["n_ref"] == 100 and b["decision"] == (-0.660, 0.109)  # score >= 1: both ends rolling
    assert cp.decision_band(s28, 3)["n_ref"] == 30  # below every n: shown, verdict stays «рано»
    s17 = next(s for s in cp.DEMO if s.setup == "S17").bands
    assert cp.decision_band(s17, 100)["decision"] == (-0.217, 0.229)  # rolling lower end, i.i.d. upper end


def test_demo_labels_early_consistent_and_no():
    s3 = next(s for s in cp.DEMO if s.setup == "S3")
    early = cp.demo_forward(s3, [_trade(i, "S3", 0.0) for i in range(29)], NOW)[0]
    assert early["n"] == 29 and early["verdict"] == cp.EARLY
    ok = cp.demo_forward(s3, [_trade(i, "S3", -0.1) for i in range(30)], NOW)[0]
    assert ok["verdict"] == cp.OK and ok["band"]["n_ref"] == 30 and ok["metric"] == pytest.approx(-0.1)
    no = cp.demo_forward(s3, [_trade(i, "S3", -0.8) for i in range(55)], NOW)[0]
    assert (no["verdict"], no["side"], no["band"]["n_ref"]) == (cp.NO, "нижче", 50)
    assert any("лише позначка" in x for x in no["notes"])  # S3 between 30 and 99: a flag, not a decision
    edge = cp.demo_forward(s3, [_trade(i, "S3", -0.6) for i in range(30)], NOW)[0]  # inside rolling, below i.i.d.
    assert edge["verdict"] == cp.OK and any("на межі" in x for x in edge["notes"])


def test_demo_keeps_the_current_version_and_timeframe_only():
    s12 = next(s for s in cp.DEMO if s.setup == "S12")
    rows = [_trade(i, "S12", 0.1, version="v9") for i in range(3)] + [_trade(9, "S12", 5.0, version="v7")]
    r = cp.demo_forward(s12, rows, NOW)[0]
    assert r["n"] == 3 and any("інших версій" in x for x in r["notes"])
    s17 = next(s for s in cp.DEMO if s.setup == "S17")
    rows = [_trade(i, "S17", 0.2, tf="1d", rest_until=V9) for i in range(2)] + [_trade(5, "S17", 0.2, tf="4h", rest_until=V9)]
    assert cp.demo_forward(s17, rows, NOW)[0]["n"] == 2
    s3 = next(s for s in cp.DEMO if s.setup == "S3")  # S3: every version, the old break-even rule only described
    old = [_trade(i, "S3", 0.0, opened=cp._ms(2026, 10, 21, 20)) for i in range(4)]
    r = cp.demo_forward(s3, old + [_trade(i, "S3", 0.0) for i in range(5)], NOW)[0]
    assert r["n"] == 9 and any("старим правилом беззбитку" in x and ": 4," in x for x in r["notes"])


def test_s28_first_30_floor_and_fill_share():
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    first = [_trade(i, "S28", -0.6, rest_until=S1, opened=S1 + i * H) for i in range(30)]
    later = [_trade(30 + i, "S28", 0.5, rest_until=S1, opened=S1 + (30 + i) * H) for i in range(4)]
    rows = cp.demo_forward(s28, later + first, NOW_S1)  # order of the input does not matter: by entry time
    main, fill = rows
    assert main["n"] == 34 and main["verdict"] == cp.OK  # whole sample: general rule, band n' 30 (−0.797 … +0.278)
    assert any("перших 30" in x and "-0.600" in x and "нижче -0.501 → зняти S28" in x for x in main["notes"])
    assert fill["key"] == "demo:S28:fill" and fill["n"] == 34 and fill["side"] == "вище"  # all filled: CI ≈ [0.90; 1] ∌ 61 %
    missed = [
        {"link_id": f"m{i}", "setup": "S28", "timeframe": "4h", "status": "missed", "signal_ts": V9, "rest_until": V9 + H}
        for i in range(40)
    ]
    fill = cp.fill_forward(s28, missed[:20] + first[:10], NOW_S1)
    assert (fill["n"], fill["verdict"], fill["side"]) == (30, cp.NO, "нижче")  # 10 / 30, CI excludes 61 %
    pending = [dict(m, rest_until=NOW + DAY) for m in missed]  # deadline not passed: not counted
    assert cp.fill_forward(s28, pending, NOW)["n"] == 0


def test_s28_first_30_filled_waits_while_one_is_still_open():
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    first = [_trade(i, "S28", -0.5, rest_until=S1, opened=S1 + i * H) for i in range(30)]
    first[3] = dict(first[3], status="open", closed_ts=None, r_multiple=None)  # an early filled trade still open
    later = [_trade(30 + i, "S28", 0.5, rest_until=S1, opened=S1 + (30 + i) * H) for i in range(4)]
    main = cp.demo_forward(s28, first + later, NOW_S1)[0]
    assert main["n"] == 33  # whole sample: closed trades only
    assert any("ще відкрито (або без R) 1" in x for x in main["notes"])
    assert not any("за часом входу:" in x for x in main["notes"])  # the 31st trade does not stand in for the open one


def test_demo_fee_note_maker_and_taker_entry():
    """Item 341: long, qty 1, fill 100, target exit 110, risk $2.5. The model charges maker on both sides
    (0.02 + 0.022 = $0.042); a maker entry pays the same (gap 0), a taker entry 0.055 + 0.022 = $0.077 (gap -0.014R)."""
    s38 = next(s for s in cp.DEMO if s.setup == "S38")
    px = {"side": "long", "qty": 1.0, "fill": 100.0, "exit": 110.0, "risk_usd": 2.5, "exit_reason": "target"}
    maker = _trade(0, "S38", 0.5, version="v5", entry_kind="maker", fees_usd=0.042, **px)
    taker = _trade(1, "S38", -0.3, version="v5", entry_kind="taker", fees_usd=0.077, **px)
    with_fees = cp.demo_forward(s38, [maker, taker], NOW)[0]
    note = next(x for x in with_fees["notes"] if x.startswith("комісії демо"))
    assert "угод із відомими комісіями 2" in note and "середній fee_gap_r -0.007R" in note
    assert "тейкерних входів 1 з 2 (50 %)" in note and "≈ OOS + fee_gap_r = OOS -0.007R" in note
    no_fees = cp.demo_forward(s38, [dict(t, fees_usd=None) for t in (maker, taker)], NOW)[0]
    assert not any(x.startswith("комісії демо") for x in no_fees["notes"])
    # the note changes neither the sample nor its mean or label
    assert (with_fees["n"], with_fees["metric"], with_fees["verdict"]) == (no_fees["n"], no_fees["metric"], no_fees["verdict"])
    assert with_fees["n"] == 2 and with_fees["metric"] == pytest.approx(0.1)


def test_demo_row_notes_the_day_clustered_ci_descriptively():
    """Item 343: CHECKPOINT («Загальне правило демо», «Метрика») registers a CI clustered by the signal's UTC day as
    descriptive; the demo row now shows it, and it changes neither n, the mean nor the label."""
    s3 = next(s for s in cp.DEMO if s.setup == "S3")
    rows = [_trade(i, "S3", (-1.0, 0.5, 2.0)[i % 3]) for i in range(30)]  # signals 31.10 02:00 + i h: two UTC days
    r = cp.demo_forward(s3, rows, NOW)[0]
    note = next(x for x in r["notes"] if x.startswith("95 % CI середнього R"))
    want = cp._r_ci(cp._closed_r(rows, NOW))
    assert want["days"] == 2 and "днів 2" in note and "лише описово" in note
    assert "CI може бути занижений" in note and "без часу сигналу" not in note  # every row has signal_ts
    lo, hi = want["ci"]
    assert lo <= r["metric"] <= hi
    assert f"[{lo:+.3f}; {hi:+.3f}]" in note
    assert (r["n"], r["verdict"]) == (30, cp.OK) and r["metric"] == pytest.approx(0.5)
    one_day = [dict(t, signal_ts=V9) for t in rows]  # every signal on one day: no clustered CI, said so
    note1 = next(x for x in cp.demo_forward(s3, one_day, NOW)[0]["notes"] if x.startswith("95 % CI"))
    assert "усі угоди одного дня сигналу" in note1 and "днів 1" in note1
    early = cp.demo_forward(s3, rows[:29], NOW)[0]  # below the minimum n: a CI over a few days is noise, none shown
    assert early["verdict"] == cp.EARLY and not any(x.startswith("95 % CI") for x in early["notes"])


def test_demo_row_notes_one_signal_day_one_bet():
    """Weekly audit 08.12 (registration in IDEA-20261030-demo-setups-depth): signal days, the best day's share and the
    mean without it on the row's own sample; for shorts the placebo scope only. n, mean and label do not change."""
    s38 = next(s for s in cp.DEMO if s.setup == "S38")
    # signals 31.10 02:00 + i h: i 0..21 on 31.10 (R +1 each: +22), i 22..29 on 01.11 (R -1 each: -8); sum +14
    rows = [_trade(i, "S38", 1.0 if i < 22 else -1.0, version="v5", side="short") for i in range(30)]
    r = cp.demo_forward(s38, rows, NOW)[0]
    note = next(x for x in r["notes"] if x.startswith("один день сигналу — одна ставка"))
    assert "днів сигналу 2; найкращий день 2026-10-31: n 22, Σ R +22.00 з +14.00 (частка 157%)" in note
    assert "середній R без нього -1.000 (n 8)" in note
    # the last 4h short signalled 01.11 07:00: horizon 01.11 11:00 + 7 d = 08.11 11:00, after NOW (02.11 12:00)
    assert "4h-шортів 30" in note and "ще не можна — v2 не раніше 2026-11-08 11:00 UTC" in note and "--stage counts" in note
    # past every horizon of the sample: still no promise of a v2 run (review 09.12: open trades / 1d trades of the setup)
    late = next(x for x in cp.demo_forward(s38, rows, NOW + 7 * DAY)[0]["notes"] if x.startswith("один день сигналу"))
    assert "але це ще не дозвіл на v2" in late and "пройдено" not in late
    longs = cp.demo_forward(s38, [dict(t, side="long") for t in rows], NOW)[0]
    lnote = next(x for x in longs["notes"] if x.startswith("один день сигналу"))
    assert "плацебо" not in lnote
    assert (r["n"], r["metric"], r["verdict"]) == (longs["n"], longs["metric"], longs["verdict"])
    assert not any(x.startswith("один день") for x in cp.demo_forward(s38, [], NOW)[0]["notes"])


def test_demo_row_notes_r_in_planned_stop_units():
    """Audit 22.12 (registration in IDEA-20261030-demo-setups-depth): mean R without the best trade and in units of the
    planned stop (exec_audit signal rows) next to the mean; n, mean and label do not change; no signals -> said so."""
    s38 = next(s for s in cp.DEMO if s.setup == "S38")
    # 30 shorts: planned 1.0 -> 1.1 (risk 0.1); trade 0 filled at 1.04 (k 0.6), R +10; the rest at 1.0 (k 1), R -0.2
    rows = [
        _trade(
            i, "S38", 10.0 if i == 0 else -0.2, version="v5", side="short", symbol=f"C{i}/USDT:USDT", fill=1.04 if i == 0 else 1.0, stop=1.1
        )
        for i in range(30)
    ]
    sigs = []
    for t in rows:
        sig = {"setup": "S38", "side": "short", "timeframe": "4h", "signal_ts": t["signal_ts"], "entry": 1.0, "stop": 1.1}
        payload = json.dumps({"signal": sig, "proposal": {"entry": 1.0, "stop": 1.1}})
        sigs.append(
            {
                "ts": t["signal_ts"] + 4 * H,
                "kind": "signal",
                "link_id": t["link_id"],
                "symbol": t["symbol"],
                "setup": "S38",
                "payload": payload,
            }
        )
    with_sig = cp.demo_forward(s38, rows, NOW, sigs)[0]
    note = next(x for x in with_sig["notes"] if x.startswith("R у планових одиницях стопа"))
    # as is (10 - 29 * 0.2) / 30 = +0.140, without the best -0.200; planned: trade 0 at k 0.6 -> +6.0: (6 - 5.8) / 30
    assert "середній R як є +0.140, без найкращої угоди -0.200 (найкраща — C0" in note
    assert "зіставлено з сигналом 30 з 30: у планових одиницях +0.007, без найкращої -0.200" in note
    assert "k < 0.5 — 0 (0 %)" in note and "стиснутому знаменнику" in note
    plain = cp.demo_forward(s38, rows, NOW)[0]
    pnote = next(x for x in plain["notes"] if x.startswith("R у планових одиницях стопа"))
    assert "exec_audit не прочитано" in pnote and "без найкращої угоди -0.200" in pnote
    assert (with_sig["n"], with_sig["metric"], with_sig["verdict"]) == (plain["n"], plain["metric"], plain["verdict"])
    assert not any(x.startswith("R у планових") for x in cp.demo_forward(s38, [], NOW, sigs)[0]["notes"])
    assert "у своєму вимірі" in note  # review 23.12, remark 3: «без найкращої» drops the best of its own measure
    # review 23.12, remark 2: demo_forwards parses the signal rows once for all setups, with the same rows out
    calls = []
    real = cp.planned_r.signal_index

    def counting(rows_, now_ms):
        calls.append(now_ms)
        return real(rows_, now_ms)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cp.planned_r, "signal_index", counting)
        once = cp.demo_forwards(rows, NOW, sigs)
    assert len(calls) == 1
    per_setup = [r for spec in cp.DEMO for r in cp.demo_forward(spec, rows, NOW, sigs)]
    assert once == per_setup
    assert cp.demo_forwards(rows, NOW) == [r for spec in cp.DEMO for r in cp.demo_forward(spec, rows, NOW)]


def test_demo_row_ci_note_counts_trades_without_signal_ts():
    """Review of item 343, remark 1: ``_r_ci`` gives a row without ``signal_ts`` its own «day», which narrows the CI;
    the note says how many such rows there are. n, the mean, the label and the sample stay as they were."""
    s3 = next(s for s in cp.DEMO if s.setup == "S3")
    rows = [_trade(i, "S3", (-1.0, 0.5, 2.0)[i % 3]) for i in range(30)]
    base = cp.demo_forward(s3, rows, NOW)[0]
    holed = [dict(t, signal_ts=None) if i < 3 else t for i, t in enumerate(rows)]
    r = cp.demo_forward(s3, holed, NOW)[0]
    note = next(x for x in r["notes"] if x.startswith("95 % CI середнього R"))
    assert "угод без часу сигналу 3: кожна рахується окремим днем і звужує CI" in note
    assert cp._r_ci(cp._closed_r(holed, NOW))["days"] == 2 + 3 and "днів 5" in note
    assert (r["n"], r["verdict"]) == (base["n"], base["verdict"]) == (30, cp.OK)
    assert r["metric"] == pytest.approx(base["metric"])


def test_fill_share_counts_closing_as_filled_and_notes_stale_pending():
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    filled = [_trade(i, "S28", 0.0, rest_until=V9) for i in range(10)]
    closing = [dict(t, status="closing", closed_ts=None, r_multiple=None) for t in filled]
    assert (f := cp.fill_forward(s28, closing, NOW))["n"] == 10 and f["metric"] == pytest.approx(1.0)
    base = {"setup": "S28", "timeframe": "4h", "status": "pending", "signal_ts": V9}
    stale = [base | {"link_id": f"p{i}", "rest_until": V9 + H} for i in range(3)]
    fresh = [base | {"link_id": "q", "rest_until": NOW + DAY}]
    f = cp.fill_forward(s28, filled + stale + fresh, NOW)
    assert f["n"] == 10 and f["metric"] == pytest.approx(1.0)  # pending stays out of the share
    assert any("pending з минулим строком" in x and x.endswith(": 3") for x in f["notes"])
    assert not any("pending" in x for x in cp.fill_forward(s28, filled + fresh, NOW)["notes"])


def test_fill_share_notes_placements_still_within_their_deadline():
    """Item 543: S17 rests 90 days, so 4 closed trades showed «рано: 0 з 30» with nothing else. A note counts the
    placements whose deadline is ahead (any status the share reads, a missed kill-switch cancel included), how many of
    them filled (closed / open / orphaned / closing by the fill time, or a missed FILL_LOST) and the nearest deadline; n, the
    share and the label are unchanged, a rejected row is not counted."""
    s17 = next(s for s in cp.DEMO if s.setup == "S17")
    base = {"setup": "S17", "timeframe": "1d", "signal_ts": V9 - DAY}
    soon, late = cp._ms(2027, 1, 20, 8), cp._ms(2027, 2, 1)
    ahead = [_trade(i, "S17", 0.5, tf="1d", rest_until=late) for i in range(2)]  # closed before their deadline
    ahead += [
        base | {"link_id": "op", "status": "open", "opened_ts": V9, "rest_until": late},
        base | {"link_id": "or", "status": "orphaned", "opened_ts": V9, "rest_until": late},
        base | {"link_id": "cl", "status": "closing", "opened_ts": V9, "rest_until": late},  # item 547
        base | {"link_id": "fut", "status": "open", "opened_ts": NOW + H, "rest_until": late},  # fill after now: not yet
        base | {"link_id": "pe", "status": "pending", "opened_ts": V9, "rest_until": soon},
        base | {"link_id": "ks", "status": "missed", "note": "kill-switch: the resting limit is cancelled", "rest_until": late},
        base | {"link_id": "fl", "status": "missed", "note": "; no position after the fill", "rest_until": late},
    ]
    rejected = base | {"link_id": "rj", "status": "rejected", "rest_until": cp._ms(2026, 12, 1)}
    past = [_trade(10, "S17", -1.0, tf="1d", rest_until=V9 + H)]
    old = cp.fill_forward(s17, past, NOW)
    f = cp.fill_forward(s17, [*past, *ahead, rejected], NOW)
    assert (
        (f["n"], f["metric"], f["verdict"], f["side"]) == (old["n"], old["metric"], old["verdict"], old["side"]) == (1, 1.0, cp.EARLY, None)
    )
    assert f["notes"] == [
        "рано: 1 з 30 розміщень, чий строк минув",
        "розміщень, чий строк ще не минув (у частці поки не враховані): 9, з них уже заповнені 6; найближчий строк минає 2027-01-20 UTC",
    ]
    assert old["notes"] == ["рано: 1 з 30 розміщень, чий строк минув"]  # none ahead: no note


def test_fill_share_deadline_equal_to_now_has_passed():
    """Item 547: ``rest_until == now`` is past (``<=``): the placement enters the share and not the «ahead» note. With
    ``<`` it would fall out of both, and n would be 0."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    base = {"setup": "S28", "timeframe": "4h", "signal_ts": V9, "rest_until": NOW}
    rows = [_trade(0, "S28", 0.5, rest_until=NOW), base | {"link_id": "m", "status": "missed", "opened_ts": V9}]
    f = cp.fill_forward(s28, rows, NOW)
    assert (f["n"], f["metric"]) == (2, pytest.approx(0.5))
    assert f["notes"] == ["рано: 2 з 30 розміщень, чий строк минув"]
    assert cp.fill_forward(s28, rows, NOW - 1)["n"] == 0  # a millisecond earlier the deadline is still ahead


def test_fill_share_counts_an_orphaned_placement_as_filled():
    """Item 326: the demo trader orphans only a filled trade; it used to drop out of both sides of the share."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    base = {"setup": "S28", "timeframe": "4h", "signal_ts": V9, "rest_until": V9 + H}
    missed = [base | {"link_id": f"m{i}", "status": "missed"} for i in range(2)]
    orphan = [base | {"link_id": "o", "status": "orphaned", "opened_ts": V9 + H // 2}]
    f = cp.fill_forward(s28, missed + orphan, NOW)
    assert f["n"] == 3 and f["metric"] == pytest.approx(1 / 3)


def test_fill_share_full_fill_is_above_the_passport():
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    first = [_trade(i, "S28", 0.0, rest_until=V9) for i in range(40)]
    f = cp.fill_forward(s28, first, NOW)
    assert (f["verdict"], f["side"]) == (cp.NO, "вище")


def test_fill_share_does_not_count_a_missed_row_with_its_placement_time_as_filled():
    """Item 501: the demo trader writes ``opened_ts`` at the placement too, so a live ``missed`` row has one (28.11: both
    missed S28 rows); the share showed 4 / 4 = 100 % for 2 fills of 4. The status decides, not ``opened_ts``."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    filled = [_trade(i, "S28", -0.9, rest_until=V9 + H) for i in range(2)]
    base = {"setup": "S28", "timeframe": "4h", "signal_ts": V9 - 8 * H, "rest_until": V9 + H, "closed_ts": V9 + H}
    missed = [base | {"link_id": f"m{i}", "status": "missed", "opened_ts": V9 - 4 * H} for i in range(2)]
    f = cp.fill_forward(s28, filled + missed, NOW)
    assert f["n"] == 4 and f["metric"] == pytest.approx(0.5)
    # no fill at all: 0 %, not 100 %; a pending row with a placement time stays out of the share either way
    pending = base | {"link_id": "p", "status": "pending", "opened_ts": V9 - 4 * H}
    f0 = cp.fill_forward(s28, [*missed, pending], NOW)
    assert f0["n"] == 2 and f0["metric"] == pytest.approx(0.0)
    assert any("pending з минулим строком" in x for x in f0["notes"])


def test_fill_share_counts_a_resting_limit_whose_fill_left_no_position():
    """Review of item 501, blocker 1: ``demo_trader._complete_entry`` marks a fill without a position afterwards
    ``missed`` and appends «; no position after the fill» to the note (empty note: the text starts with «; »). A resting
    limit gets there only after a fill, so it is filled; an expired untouched limit stays unfilled."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    base = {"setup": "S28", "timeframe": "4h", "signal_ts": V9 - 8 * H, "rest_until": V9 + H, "closed_ts": V9 + H, "status": "missed"}
    base |= {"opened_ts": V9 - 4 * H}  # the placement time, as the live missed rows have
    lost = [base | {"link_id": "l0", "note": "; no position after the fill"}]
    lost.append(base | {"link_id": "l1", "note": "the venue reported Filled; no position after the fill"})
    expired = base | {"link_id": "e", "note": "the resting limit expired untouched"}
    filled = [_trade(0, "S28", -0.9, rest_until=V9 + H)]
    f = cp.fill_forward(s28, [*lost, expired, *filled], NOW)
    assert f["n"] == 4 and f["metric"] == pytest.approx(0.75)  # 2 lost + 1 closed of 4
    note = next(x for x in f["notes"] if x.startswith("заповнені, але позиції вже не було"))
    assert note.endswith(": 2") and "у середньому R і в перших 30 заповнених не враховані" in note
    only_expired = cp.fill_forward(s28, [expired], NOW)
    assert only_expired["metric"] == pytest.approx(0.0) and not any("позиції вже не було" in x for x in only_expired["notes"])
    # the S28 first-30 rule is unchanged: a lost fill (no R) is not one of the first 30 filled trades
    first = [_trade(i, "S28", -0.5, rest_until=S1, opened=S1 + i * H) for i in range(30)]
    early_lost = lost[0] | {"signal_ts": S1 - 8 * H, "opened_ts": S1 - 2 * H}
    main = cp.demo_forward(s28, [early_lost, *first], NOW_S1)[0]
    assert any("за часом входу: -0.500" in x for x in main["notes"])


def test_demo_row_names_a_fill_without_position_outside_its_sample():
    """Review of item 501, remark N2 (S12 HYPE, 22.11): a ``missed`` row with «no position after the fill» has no P&L,
    so it is outside n and mean R; the row says so and names it, the sample and the label are unchanged."""
    s12 = next(s for s in cp.DEMO if s.setup == "S12")
    rows = [_trade(i, "S12", 0.2, version="v9") for i in range(30)]
    hype = {"link_id": "h", "setup": "S12", "timeframe": "4h", "status": "missed", "symbol": "HYPE/USDT:USDT", "version": "v9"}
    hype |= {"signal_ts": cp._ms(2026, 11, 1, 4), "opened_ts": V9 + H, "closed_ts": V9 + 2 * H, "note": "; no position after the fill"}
    plain = hype | {"link_id": "p", "symbol": "ADA/USDT:USDT", "note": "price ran 0.40R from the planned entry (> 0.25R)"}
    base = cp.demo_forward(s12, rows, NOW)[0]
    r = cp.demo_forward(s12, [*rows, hype, plain], NOW)[0]
    note = next(x for x in r["notes"] if x.startswith("поза вибіркою (n і середній R)"))
    assert ": 1 — HYPE (сигнал 2026-11-01);" in note and "ADA" not in note and "підтвердити за аудитом" in note
    assert (r["n"], r["metric"], r["verdict"]) == (base["n"], base["metric"], base["verdict"])
    assert not any(x.startswith("поза вибіркою (n і") for x in base["notes"])
    # a row closed after the report date is not named yet
    later = cp.demo_forward(s12, [*rows, hype | {"closed_ts": NOW + H}], NOW)[0]
    assert not any(x.startswith("поза вибіркою (n і") for x in later["notes"])


def test_s28_first_30_filled_skips_pending_rows_with_a_placement_time():
    """Item 501: a ``pending`` S28 limit has ``opened_ts`` (its placement) but no fill: it is not one of the first 30."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    first = [_trade(i, "S28", -0.5, rest_until=S1, opened=S1 + i * H) for i in range(30)]
    early_pending = {"link_id": "p0", "setup": "S28", "timeframe": "4h", "status": "pending", "signal_ts": S1 - 9 * H}
    early_pending |= {"opened_ts": S1 - H, "rest_until": NOW_S1 + DAY}  # placed before every fill, not filled
    main = cp.demo_forward(s28, [early_pending, *first], NOW_S1)[0]
    assert any("за часом входу: -0.500" in x for x in main["notes"])  # checked on the 30 fills
    assert not any("ще відкрито" in x for x in main["notes"])


def test_s28_first_30_between_the_score1_and_score2_floors_is_within():
    """Item 507: S28 trades from 10.11 are score >= 1; the first-30 check takes -0.501R (Q-20261118-1), not the score >= 2
    -0.438R, and the upper end of the n 30 decision band +0.278 («Факти на 17.11», п. 5)."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    first = [_trade(i, "S28", -0.47, rest_until=S1, opened=S1 + i * H) for i in range(30)]
    main = cp.demo_forward(s28, first, NOW_S1)[0]
    assert (main["n"], main["verdict"], main["band"]["iid"], main["band"]["decision"]) == (30, cp.OK, (-0.501, 0.177), (-0.797, 0.278))
    assert any(x.endswith("за часом входу: -0.470, у межах") for x in main["notes"])
    assert not any("зняти S28" in x for x in main["notes"])  # -0.438 would have printed it
    assert not any("на межі" in x for x in main["notes"])  # inside the i.i.d. band too
    high = cp.demo_forward(s28, [dict(t, r_multiple=0.3) for t in first], NOW_S1)[0]
    assert any("за часом входу: +0.300, вище +0.278 → як у загальному правилі" in x for x in high["notes"])
    assert (high["verdict"], high["side"]) == (cp.NO, "вище")


def test_s28_sample_is_signals_from_10_11_earlier_ones_are_named_outside_it():
    """Item 507: rows of S28's current version whose signal is before 10.11 (score >= 2) or unknown are outside n, the
    mean, the label, the fill share and the first-30 check; the row names them with their count."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    late = [_trade(i, "S28", -0.2, rest_until=S1, opened=S1 + i * H, symbol=f"NEW{i}/USDT:USDT") for i in range(30)]
    # score >= 2 era (signal 31.10): entered before every late trade, so it would lead the first 30 if it counted
    early = [_trade(i, "S28", 3.0, rest_until=V9, symbol=f"OLD{i}/USDT:USDT") for i in range(3)]
    early_missed = {"link_id": "om", "setup": "S28", "timeframe": "4h", "status": "missed", "symbol": "OLDM/USDT:USDT"}
    early_missed |= {"signal_ts": V9, "opened_ts": V9 + H, "rest_until": V9 + 2 * H, "closed_ts": V9 + 2 * H}
    unsigned = _trade(40, "S28", 5.0, rest_until=S1, opened=S1 + 40 * H, symbol="NOSIG/USDT:USDT", signal_ts=None)
    main, fill = cp.demo_forward(s28, [*early, early_missed, unsigned, *late], NOW_S1)
    base_main, base_fill = cp.demo_forward(s28, late, NOW_S1)
    assert (main["n"], main["verdict"]) == (base_main["n"], base_main["verdict"]) == (30, cp.OK)
    assert main["metric"] == pytest.approx(base_main["metric"]) == pytest.approx(-0.2)
    assert (fill["n"], fill["metric"]) == (base_fill["n"], base_fill["metric"]) == (30, pytest.approx(1.0))
    assert any(x.endswith("за часом входу: -0.200, у межах") for x in main["notes"])
    note = next(x for x in main["notes"] if x.startswith("поза вибіркою — угоди чинної версії"))
    assert "із сигналом до 2026-11-10: 4 (закритих із R 3) — OLD0 (closed, сигнал 2026-10-31)" in note
    assert "OLDM (missed, сигнал 2026-10-31)" in note and "без часу сигналу (відбір невідомий): 1 — NOSIG (closed)" in note
    assert "бал ≥ 2" in note and "−0.438R" in note and "частку заповнення" in note and "NEW" not in note
    assert not any("інших версій" in x for x in main["notes"])  # all v8: not another version
    assert not any(x.startswith("поза вибіркою — угоди") for x in base_main["notes"])
    # a report dated before 10.11: no score >= 1 trade yet, the earlier ones are named, nothing is counted
    before = cp.demo_forward(s28, [*early, *late], NOW)[0]
    assert before["n"] == 0 and any(": 3 (закритих із R 3)" in x for x in before["notes"])


def test_s28_signal_exactly_at_10_11_0000_utc_is_inside_the_sample():
    """Review C of item 507: the boundary is inclusive (signal bar opening at 2026-11-10 00:00 UTC counts); one
    millisecond earlier is outside it and named."""
    s28 = next(s for s in cp.DEMO if s.setup == "S28")
    assert cp.S28_SCORE1_MS == cp._ms(2026, 11, 10) == s28.signal_from
    edge = _trade(0, "S28", 0.4, opened=S1, rest_until=S1, signal_ts=cp.S28_SCORE1_MS, symbol="EDGE/USDT:USDT")
    prior = _trade(1, "S28", -0.9, opened=S1 + H, rest_until=S1, signal_ts=cp.S28_SCORE1_MS - 1, symbol="PRIOR/USDT:USDT")
    main = cp.demo_forward(s28, [edge, prior], NOW_S1)[0]
    assert main["n"] == 1 and main["metric"] == pytest.approx(0.4)
    note = next(x for x in main["notes"] if x.startswith("поза вибіркою — угоди чинної версії"))
    assert ": 1 (закритих із R 1) — PRIOR (closed, сигнал 2026-11-09)" in note and "EDGE" not in note


def test_open_questions_parse_and_note():
    """Item 501: the report lists the owner's open questions; answered ones and a heading without status are left out."""
    text = (
        "# Питання\n\nФормат:\n```\n## Q-20261101-1: приклад у блоці формату\nСтатус: open | answered\n```\n\n"
        "## Q-20261127-1: S12 — тримати?\nСтатус: open\nКонтекст: x\n\n"
        "## Q-20261118-1: S28 поріг\nСтатус: answered (22.11)\n\n## Q-20261126-2: carry B — зупинити?\nСтатус: open\n\n"
        "## Q-20261120-4: жирний статус\n**Статус:** open\n\n"
        "## Q-20261101-9: без статусу\nКонтекст: y\n"
    )
    qs = cp.open_questions(text)
    # the fenced format example is not a question; the bold status line is read; answered / no status left out
    assert qs == [("Q-20261127-1", "S12 — тримати?"), ("Q-20261126-2", "carry B — зупинити?"), ("Q-20261120-4", "жирний статус")]
    qs = qs[:2]
    note = cp.open_questions_note(qs)
    assert ": 2 — Q-20261127-1 — S12 — тримати?; Q-20261126-2 — carry B — зупинити?" in note
    assert "не прочитано" in cp.open_questions_note(None)
    assert "немає" in cp.open_questions_note([])


def test_script_names_unreadable_questions_file(tmp_path):
    assert script.load_questions(tmp_path / "absent.md") is None
    (q := tmp_path / "q.md").write_text("## Q-20261127-1: S12\nСтатус: open\n", encoding="utf-8")
    assert script.load_questions(q) == [("Q-20261127-1", "S12")]
    rep = script.build_report({"questions": None}, NOW)
    assert any("QUESTIONS.md не прочитано" in x for x in rep["notes"])
    assert "Примітка: docs/QUESTIONS.md не прочитано" in cp.render(rep)
    assert not any("питань власника" in x for x in script.build_report({}, NOW)["notes"])  # demo_status's build: none
    # the repository's own file (extra check): as many questions as open status lines outside the code fences
    live = script.load_questions()
    lines, fenced, n_open = script.QUESTIONS.read_text(encoding="utf-8").splitlines(), False, 0
    for line in lines:
        fenced = not fenced if line.startswith("```") else fenced
        n_open += not fenced and line.lstrip("*").startswith("Статус:") and line.split(":", 1)[1].lstrip("* ").startswith("open")
    assert live is not None and len(live) == n_open and all(q.startswith("Q-") for q, _ in live)


# ------------------------------------------------------------------------------------------------------ carry


def _pos(tid: str, *, opened: int = T, closed: int | None = None, funding: float = 0.002, runup: float = 0.1, reason="signal"):
    state = {"entry_apr": 0.3, "spot_e": 1.0, "fees": 0.003, "funding": funding}
    trade = None
    if closed is not None:
        trade = {"open_ts": opened, "close_ts": closed, "entry_apr": 0.3, "funding": funding, "pnl_usd": 5.0, "max_runup": runup}
    return {
        "trade_id": tid, "strategy": "A", "symbol": f"{tid}/USDT:USDT", "status": "closed" if closed else "open", "opened_ts": opened,
        "closed_ts": closed, "slot_notional": 2000.0, "state": state, "trade": trade, "exit_reason": reason if closed else None,
    }  # fmt: skip


def _mark(tid: str, k: int, *, runup: float = 0.1, funding_usd: float = 1.0, opened: int = T):
    p = {"pnl_usd": 1.0 * k, "spot": 1.0, "funding_usd": funding_usd, "max_runup": runup}
    return {"cycle_ts": opened + k * 8 * H, "kind": "mark", "trade_id": tid, "payload": p}


def _cycles(n: int, ok: bool = True):
    return [{"cycle_ts": T + k * 8 * H, "status": "done", "payload": {"on_time": ok, "complete": True}} for k in range(n)]


def _leg(tid: str, leg: str, venue: str, symbol: str, side: str, *, mult: int = 1, mid: float = 1.0, depth: float = 5000.0):
    """An open side row as the engine writes it (``_side_rows`` + ``leg_execution``), the fields (е) / (є) read."""
    p = {
        "trade_id": tid, "event": "open", "leg": leg, "venue": venue, "symbol": symbol, "contract_multiplier": mult, "side": side,
        "notional_usd": 2000.0, "mid": mid, "depth_usd": {"0.5%": {"bid": depth, "ask": depth}}, "actual_cost": 0.002,
        "model_cost": 0.0015, "spread_bps": 3.0,
    }  # fmt: skip
    return {"cycle_ts": T, "kind": "side", "trade_id": tid, "payload": p}


def _held_row(strategy: str, sym: str, gap: float) -> dict:
    """A candidate row as the engine writes it every cycle while the position is open (``_candidates``): the leg prices."""
    if strategy == "A":
        return {"symbol": sym, "spot": 2.0, "perp": 2.0 * (1 + gap), "open": True}
    return {"symbol": sym, "price_a": 2.0 * (1 + gap), "price_b": 2.0, "gap": gap, "open": True}


def _entries(strategy: str, tids, *, depth=None, mids=None, spot=None, excluded=(), interval: float | None = 8.0, gaps=None, rows: int = 5):
    """Open side rows of positions ``tids`` (``_pos``: symbol <tid>/USDT:USDT, opened at T) and 40 cycles whose entry
    cycle T lists them as candidates. ``depth``: tid -> USD within ±0.5 % (A: both legs; B: (Binance, Bybit));
    ``mids``: tid -> (first leg mid, second leg mid); ``spot`` (A): tid -> (spot symbol, multiplier); ``gaps``: tid -> the
    leg price gap of its candidate rows (default 0.001; a list: per row) in the first ``rows`` cycles (entry included)."""
    depth, mids, spot, gaps = depth or {}, mids or {}, spot or {}, gaps or {}
    sides, cands = [], []
    for tid in tids:
        sym = f"{tid}/USDT:USDT"
        m1, m2 = mids.get(tid, (1.0, 1.0))
        if strategy == "A":
            d = depth.get(tid, 5000.0)
            spot_sym, mult = spot.get(tid, (f"{tid}/USDT", 1))
            sides += [
                _leg(tid, "spot", "binance", spot_sym, "buy", mult=mult, mid=m1, depth=d),
                _leg(tid, "perp", "binanceusdm", sym, "sell", mid=m2, depth=d),
            ]
            cands.append({"symbol": sym, "interval_hours": interval})
        else:
            da, db = depth.get(tid, (5000.0, 5000.0))
            sides += [
                _leg(tid, "short", "binanceusdm", sym, "sell", mid=m1, depth=da),
                _leg(tid, "long", "bybit", sym, "buy", mid=m2, depth=db),
            ]
            cands.append({"symbol": sym, "interval_hours": [interval, interval]})
    cyc = _cycles(40)
    for k in range(rows):
        held = [_held_row(strategy, f"{t}/USDT:USDT", g[k] if isinstance(g := gaps.get(t, 0.001), list) else g) for t in tids]
        if k == 0:
            held = [c | h | {"open": False} for c, h in zip(cands, held, strict=True)]  # the entry cycle: not open yet
        cyc[k]["payload"] = {**cyc[k]["payload"], "candidates": held}
    counts: dict[str, int] = {}
    for x in excluded:
        counts[x["reason"]] = counts.get(x["reason"], 0) + 1
    cyc[0]["payload"] |= {"candidates": cyc[0]["payload"].get("candidates", cands), "excluded": list(excluded), "excluded_counts": counts}
    return sides, cyc


LADDER_1017 = cp._ms(2026, 10, 17, 13, 50)  # the first Bybit ladder snapshot, before the entry cycle T (18.10)


def _ladder(tids, limit: float | None = 100_000.0, *, taken: int = LADDER_1017, date_: str = "2026-10-17"):
    return {"date": date_, "taken_ms": taken, "limits": {f"{t}USDT": limit for t in tids}}


def _crit_of(row, cid):
    return next(c for c in row["criteria"] if c["id"] == cid)


def test_carry_e_tradfi_in_the_journal_fails_and_names_the_symbol():
    """Item 365, (е), a guard against future feed changes: today an excluded symbol never reaches the engine, so a state
    with the symbol both in the entry cycle's candidates and its exclusion journal is not one the engine writes."""
    tids = ["X", "Y"]
    pos = [_pos(t) for t in tids]
    sides, cyc = _entries("A", tids)
    logs = {"side": sides, "mark": [], "close": [], "event": []}
    clean = cp.carry_forward("A", pos, logs, cyc, BENCH["A"]["bench"], NOW)
    e = _crit_of(clean, "е")
    assert e["status"] == cp.PASS and "перевірено входів 2 з 2, порушень: 0" in e["text"] and "symbols" not in e
    assert "TradFi незалежно НЕ перевірено" in e["text"] and "найбільша |медіана розриву цін ніг| за утримання 0.10 %" in e["text"]
    assert "(е) перевірено частково: TradFi — лише логіка самого фіду, незалежно не перевірено" in clean["notes"]
    sides, cyc = _entries(
        "A", tids, excluded=[{"symbol": "Y/USDT:USDT", "reason": "tradfi"}, {"symbol": "Z/USDT:USDT", "reason": "no_spot"}]
    )
    r = cp.carry_forward("A", pos, {**logs, "side": sides}, cyc, BENCH["A"]["bench"], NOW)
    e = _crit_of(r, "е")
    assert e["status"] == cp.FAIL and "TradFi-перп у журналі виключень фіду (tradfi) — Y/USDT:USDT" in e["text"]
    assert r["verdict"] == cp.NO and "(е)" in next(x for x in r["notes"] if x.startswith("не пройдено"))
    assert any(x.startswith("(е) → баг рушія") and "Y/USDT:USDT" in x for x in r["notes"])
    assert not any(x.startswith("(е) перевірено частково") for x in r["notes"])


def test_carry_e_excluded_entry_without_a_candidate_row_fails():
    """Review item 2: the state a real entry that bypassed the feed would leave (the engine writes no candidate row for a
    symbol outside its markets) is a violation, not an unchecked entry."""
    sides, cyc = _entries("A", ["X", "Y"], excluded=[{"symbol": "Y/USDT:USDT", "reason": "tradfi"}])
    for c in cyc:
        if "candidates" in c["payload"]:
            c["payload"]["candidates"] = [x for x in c["payload"]["candidates"] if x["symbol"] != "Y/USDT:USDT"]
    pos = [_pos("X"), _pos("Y")]
    e = _crit_of(cp.carry_forward("A", pos, {"side": sides, "mark": [], "close": [], "event": []}, cyc, BENCH["A"]["bench"], NOW), "е")
    assert e["status"] == cp.FAIL and "перевірено входів 2 з 2" in e["text"] and "(tradfi) — Y/USDT:USDT" in e["text"]
    # no side rows either: the entry cycle is found by decision_ts
    cyc[0]["payload"]["decision_ts"] = T
    only_x = [x for x in sides if x["trade_id"] == "X"]
    e = _crit_of(cp.carry_forward("A", pos, {"side": only_x, "mark": [], "close": [], "event": []}, cyc, BENCH["A"]["bench"], NOW), "е")
    assert e["status"] == cp.FAIL and "(tradfi) — Y/USDT:USDT" in e["text"]


def test_carry_e_registered_median_gap_over_the_holding_period():
    """Review items 1 and 3: the registered collision metric, |median leg price gap| over the candidate rows from entry
    to close > 0.005 (signed median, as the backtest's ``abs(median(ratios) - 1)``), for B (``gap``) and A (``perp`` /
    ``spot``); fewer than 3 rows leave the entry unchecked."""
    for s in ("A", "B"):
        pos = [dict(_pos(t), strategy=s) for t in ("X", "Y")]

        def e_of(gaps, rows=5, s=s, pos=pos):
            sides, cyc = _entries(s, ["X", "Y"], gaps=gaps, rows=rows)
            return _crit_of(
                cp.carry_forward(s, pos, {"side": sides, "mark": [], "close": [], "event": []}, cyc, BENCH[s]["bench"], NOW), "е"
            )

        e = e_of({"Y": -0.006})
        assert e["status"] == cp.FAIL and "|медіана розриву цін ніг| за утримання > 0.5 % (колізія тікерів" in e["text"]
        assert "реєстрації) — Y/USDT:USDT" in e["text"] and "найбільша |медіана розриву цін ніг| за утримання 0.60 %" in e["text"]
        e = e_of({"Y": 0.004})
        assert e["status"] == cp.PASS and "перевірено входів 2 з 2, порушень: 0" in e["text"]
        # a gap that flips sign around zero is no collision: signed median 0.001 although every |gap| is >= 0.006
        e = e_of({"Y": [0.006, -0.006, 0.001, 0.008, -0.007]})
        assert e["status"] == cp.PASS and "за утримання 0.10 %" in e["text"]
        e = e_of({"Y": 0.006}, rows=2)
        assert e["status"] == cp.UNVERIFIABLE and "з < 3 рядків кандидата за утримання 2" in e["text"]
    # rows after the position's close do not count: closed after the entry cycle + 1, only 2 rows of a wider gap
    sides, cyc = _entries("B", ["X"], gaps={"X": 0.006}, rows=10)
    closed = dict(_pos("X", closed=T + 8 * H + 1), strategy="B")
    e = _crit_of(cp.carry_forward("B", [closed], {"side": sides, "mark": [], "close": [], "event": []}, cyc, BENCH["B"]["bench"], NOW), "е")
    assert e["status"] == cp.UNVERIFIABLE and "з < 3 рядків кандидата за утримання 1" in e["text"]  # 1 entry, 2 rows


# MITO, carry A, live engine rows 22.10 16:00 … 30.10 08:00 (perp, spot): the perp frozen at 0.00919 from the 4th row
MITO_ROWS = [
    (0.00983, 0.0098), (0.00885, 0.00886), (0.00897, 0.00889), (0.00919, 0.00927), (0.00919, 0.00845),
    (0.00919, 0.00921), (0.00919, 0.00852), (0.00919, 0.00853), (0.00919, 0.00779), (0.00919, 0.00708),
]  # fmt: skip
MITO_TID = "A:MITO/USDT:USDT:1792684800000"  # the live MITO trade whose delisting was checked (item 367)


def _frozen_case(tid: str, prices, strategy: str = "A", *, trade_id: str | None = None, open_: bool = False):
    """Position ``tid`` (trade id ``trade_id``, default ``tid``) held over ``len(prices)`` cycles from T with these leg
    prices (A: perp, spot; B: a, b); closed after the last of them, or still open with ``open_``."""
    sides, cyc = _entries(strategy, [tid], rows=1)
    keys = ("perp", "spot") if strategy == "A" else ("price_a", "price_b")
    for k, (p1, p2) in enumerate(prices):
        row = {"symbol": f"{tid}/USDT:USDT", keys[0]: p1, keys[1]: p2, "open": k > 0}
        if strategy == "B":
            row["gap"] = p1 / p2 - 1.0
        old = (cyc[k]["payload"].get("candidates") or [{}])[0] if k == 0 else {}
        cyc[k]["payload"] = {**cyc[k]["payload"], "candidates": [old | row]}
    closed = None if open_ else T + (len(prices) - 1) * 8 * H + 5 * 60_000
    pos = [dict(_pos(tid, closed=closed), strategy=strategy, trade_id=trade_id or tid)]
    sides = [dict(x, trade_id=trade_id or tid) for x in sides]
    return pos, {"side": sides, "mark": [], "close": [], "event": []}, cyc


def test_carry_e_frozen_perp_names_the_delisting_without_changing_the_verdict():
    """Item 367: (е) fails on MITO because the delisted perp's price stood still (zero-volume bars at 0.00919), not by a
    ticker collision; the row note names it (and the check against the venue's bars), the verdict stays «ні»."""
    pos, logs, cyc = _frozen_case("MITO", MITO_ROWS, trade_id=MITO_TID)
    r = cp.carry_forward("A", pos, logs, cyc, BENCH["A"]["bench"], NOW)
    e = _crit_of(r, "е")
    assert e["status"] == cp.FAIL and "за утримання 4.32 %" in e["text"] and "MITO/USDT:USDT" in e["text"]
    assert "frozen" not in e and r["verdict"] == cp.NO
    note = next(x for x in r["notes"] if x.startswith("(е) MITO/USDT:USDT: ціна ноги perp"))
    assert f"незмінна 7 рядків кандидата поспіль з {cp._ymd_s((T + 3 * 8 * H) // 1000)} (0.00919)" in note
    assert "ознака завмерлого перпа (делістинг / зупинка торгів, біржа далі публікує бари з нульовим обсягом), а не колізії тікерів" in note
    assert "за утримання 4.32 %, до завмирання 0.31 % (поріг 0.5 %)" in note
    assert "делістинг перевірено" in note and "пораховано на завмерлій ціні перпа" in note
    assert note.endswith("вердикт (е) за реєстрацією не змінюється, це лише названа причина")
    # causal: cycles after the report date (a later perp price) change nothing
    later = [
        {"cycle_ts": NOW + k * 8 * H, "status": "done", "payload": {"candidates": [{"symbol": "MITO/USDT:USDT", "perp": 1.0, "spot": 1.0}]}}
        for k in (1, 2)
    ]
    assert cp.carry_forward("A", pos, logs, cyc + later, BENCH["A"]["bench"], NOW) == r
    # item 368: the same for a position still open at the report date, where the holding window has no close to cut it
    pos_open, logs, cyc = _frozen_case("MITO", MITO_ROWS, trade_id=MITO_TID, open_=True)
    assert pos_open[0]["status"] == "open" and pos_open[0]["closed_ts"] is None
    r_open = cp.carry_forward("A", pos_open, logs, cyc, BENCH["A"]["bench"], NOW)
    assert "за утримання 4.32 %" in _crit_of(r_open, "е")["text"] and any(x.startswith("(е) MITO/USDT:USDT") for x in r_open["notes"])
    assert cp.carry_forward("A", pos_open, logs, cyc + later, BENCH["A"]["bench"], NOW) == r_open
    # the rows after NOW would change the gap (and the note) if they were read: the check above is not trivial
    seen = cp.carry_universe("A", cp._carry_entries(pos_open, logs["side"], cyc + later))
    assert seen["status"] == cp.FAIL and "за утримання 4.32 %" not in seen["text"]


def test_carry_e_frozen_leg_note_claims_no_more_than_was_checked():
    """Item 368 (review of item 367, remarks 1 and 2): «not a collision» only for the checked delisting of that one trade
    and leg; a frozen spot is never called a frozen perp; a later MITO entry gets neither the check nor its P&L."""
    # A, the spot leg frozen (an unchecked symbol): a possible cause, no «perp», no «not a collision»
    spot_rows = [(1.0 + 0.01 * k, 1.0) for k in range(7)]
    pos, logs, cyc = _frozen_case("Q", spot_rows)
    r = cp.carry_forward("A", pos, logs, cyc, BENCH["A"]["bench"], NOW)
    note = next(x for x in r["notes"] if x.startswith("(е) Q/USDT:USDT"))
    assert "ціна ноги spot незмінна 7 рядків кандидата поспіль з" in note
    assert "можлива ознака завмерлої ноги spot; колізію не виключено, перевірити обсяг барів" in note
    assert "перп" not in note and "а не колізії" not in note and "делістинг перевірено" not in note
    assert note.endswith("вердикт (е) за реєстрацією не змінюється, це лише можлива причина") and r["verdict"] == cp.NO
    # the checked MITO trade, but its spot leg frozen: the check covers the perp only
    pos, logs, cyc = _frozen_case("MITO", [(1.0 + 0.01 * k, 1.0) for k in range(7)], trade_id=MITO_TID)
    note = next(x for x in cp.carry_forward("A", pos, logs, cyc, BENCH["A"]["bench"], NOW)["notes"] if x.startswith("(е) MITO"))
    assert "перп" not in note and "а не колізії" not in note and "делістинг перевірено" not in note
    # a second MITO entry outside the checked window (another trade id), the perp frozen as before: no check, no P&L
    pos, logs, cyc = _frozen_case("MITO", MITO_ROWS, trade_id=f"A:MITO/USDT:USDT:{cp._ms(2026, 11, 5)}")
    r = cp.carry_forward("A", pos, logs, cyc, BENCH["A"]["bench"], NOW)
    note = next(x for x in r["notes"] if x.startswith("(е) MITO/USDT:USDT: ціна ноги perp"))
    assert "можлива ознака завмерлої ноги perp; колізію не виключено, перевірити обсяг барів" in note
    assert "делістинг перевірено" not in note and "а не колізії" not in note and "−21 %" not in note
    assert "за утримання 4.32 %, до завмирання 0.31 % (поріг 0.5 %)" in note and r["verdict"] == cp.NO


BIRB_TID = "B:BIRB/USDT:USDT:1792627200000"  # the first BIRB entry of carry B, reviewed 19.11 (item 383)


def test_carry_e_cites_the_19_11_review_for_the_reviewed_entries_only():
    """Review of item 501, remark N1: (е) of B fails on BIRB, whose leg gap was investigated on 19.11 (market, no engine
    defect); the row cites that instead of asking for a review, keeps the criterion failed, and still asks for any
    entry the review did not see: another trade id, rows after the review, or another failure kind."""
    gap_rows = [(1.008, 1.0)] * 3 + [(1.009, 1.0)] * 2  # |median gap| 0.8 %, no frozen leg (fewer than 6 equal rows)
    until = cp.E_REVIEWED_GAPS[BIRB_TID]

    def run(trade_id, rows=gap_rows):
        pos, logs, cyc = _frozen_case("BIRB", rows, "B", trade_id=trade_id)
        return cp.carry_forward("B", pos, logs, cyc, BENCH["B"]["bench"], NOW), cyc

    # the reviewed trade with its rows dated inside the review: cited, nothing left to review
    r, cyc = run(BIRB_TID)
    last = max(int(c["cycle_ts"]) for c in cyc if any(x.get("symbol") == "BIRB/USDT:USDT" for x in c["payload"].get("candidates") or []))
    assert last <= until  # T (18.10) + 4 cycles: before 23.10 16:05
    assert (
        _crit_of(r, "е")["status"] == cp.FAIL
        and r["verdict"] == cp.NO
        and "(е)" in next(x for x in r["notes"] if x.startswith("не пройдено"))
    )
    note = next(x for x in r["notes"] if x.startswith("(е) розрив цін ніг > 0.5 % у входах"))
    assert f"BIRB/USDT:USDT (вхід {cp._ymd_s(T // 1000)})" in note and "розібрано 19.11" in note and "дефекту рушія немає" in note
    assert "вердикт (е) за реєстрацією не змінюється" in note
    assert not any(x.startswith("(е) → баг рушія") for x in r["notes"])
    # another BIRB entry (a new trade id): still to review, named with its entry date, no citation
    r, _ = run(f"B:BIRB/USDT:USDT:{cp._ms(2026, 11, 27)}")
    assert any(x.startswith("(е) → баг рушія") and f"BIRB/USDT:USDT (вхід {cp._ymd_s(T // 1000)})" in x for x in r["notes"])
    assert not any(x.startswith("(е) розрив цін ніг") for x in r["notes"])
    # the reviewed trade, but holding rows after the review's last one: not covered
    long_rows = [(1.008, 1.0), (1.009, 1.0)] * 10  # 20 cycles of 8 h from 18.10: to 24.10, after 23.10 16:05
    r, _ = run(BIRB_TID, long_rows)
    assert any(x.startswith("(е) → баг рушія") and "BIRB/USDT:USDT" in x for x in r["notes"])
    assert not any(x.startswith("(е) розрив цін ніг") for x in r["notes"])
    # pure: another failure kind of a reviewed symbol stays to review, the gap is still cited
    e = {
        "gap_entries": [{"trade_id": BIRB_TID, "symbol": "BIRB/USDT:USDT", "opened_ts": T, "last_ts": T}],
        "other_symbols": ["BIRB/USDT:USDT"],
    }
    notes, rest = cp.gap_review(e)
    assert len(notes) == 1 and rest == ["BIRB/USDT:USDT"]


INIT_1122_TID = "B:INIT/USDT:USDT:1795334400000"  # INIT 22.11 of carry B, reviewed 28.11 (leg prices only)


def test_carry_e_cites_the_28_11_review_of_init_with_its_narrower_note():
    """BACKLOG item 151 (review 2026-11-28-carry-b-init-gap, remark 6): INIT 22.11 is cited with the 28.11 report, which
    measured the leg prices only (R1 / R2 / R4) and so must not say «no engine defect»; the 19.11 entries keep theirs."""
    until = cp.E_REVIEWED_GAPS[INIT_1122_TID]
    # the bound is the close of the trade: `stop` at 26.11 16:05 (its last candidate row is the 26.11 16:00 cycle)
    assert until == cp._ms(2026, 11, 26, 16, 5) and cp._ymd_s(until // 1000) == "2026-11-26"
    opened = cp._ms(2026, 11, 22, 8, 5)
    init = {"trade_id": INIT_1122_TID, "symbol": "INIT/USDT:USDT", "opened_ts": opened, "last_ts": cp._ms(2026, 11, 26, 16)}
    notes, rest = cp.gap_review({"gap_entries": [init], "other_symbols": []})
    assert rest == [] and len(notes) == 1
    (note,) = notes
    assert note.startswith("(е) розрив цін ніг > 0.5 % у входах INIT/USDT:USDT (вхід 2026-11-22) — розібрано 28.11")
    assert "verification/2026-11-28-carry-b-init-gap.md" in note and "R1 / R2 / R4" in note
    assert "дефекту рушія немає" not in note and "19.11" not in note
    assert "вердикт (е) за реєстрацією не змінюється" in note
    # the last row exactly at the bound is still covered; a later row of the same trade asks for a review again
    notes, rest = cp.gap_review({"gap_entries": [init | {"last_ts": until}]})
    assert len(notes) == 1 and rest == []
    notes, rest = cp.gap_review({"gap_entries": [init | {"last_ts": until + 1}]})
    assert notes == [] and rest == ["INIT/USDT:USDT (вхід 2026-11-22)"]
    # the old entries keep the 19.11 note, unchanged; a report with both prints both, each with its own entries
    birb = [
        {"trade_id": BIRB_TID, "symbol": "BIRB/USDT:USDT", "opened_ts": cp._ms(2026, 10, 22, 0, 5), "last_ts": cp._ms(2026, 10, 23, 16)},
        {"trade_id": "B:BIRB/USDT:USDT:1792771200000", "symbol": "BIRB/USDT:USDT", "opened_ts": cp._ms(2026, 10, 23, 16, 5),
         "last_ts": cp._ms(2026, 10, 24, 8)},
    ]  # fmt: skip
    init_1111 = {"trade_id": "B:INIT/USDT:USDT:1794412800000", "symbol": "INIT/USDT:USDT", "opened_ts": cp._ms(2026, 11, 11, 16, 5),
                 "last_ts": cp._ms(2026, 11, 17, 16)}  # fmt: skip
    notes, rest = cp.gap_review({"gap_entries": [*birb, init_1111, init], "other_symbols": []})
    assert rest == [] and len(notes) == 2
    old = "(е) розрив цін ніг > 0.5 % у входах BIRB/USDT:USDT (вхід 2026-10-22), BIRB/USDT:USDT (вхід 2026-10-23), "
    assert notes[0] == old + "INIT/USDT:USDT (вхід 2026-11-11) — " + cp.E_REVIEWED_NOTE
    assert "дефекту рушія немає" in cp.E_REVIEWED_NOTE and "розібрано 19.11" in cp.E_REVIEWED_NOTE
    assert notes[1] == "(е) розрив цін ніг > 0.5 % у входах INIT/USDT:USDT (вхід 2026-11-22) — " + cp.E_REVIEWED_NOTE_INIT_1122
    assert cp.E_REVIEWED_NOTES == {INIT_1122_TID: cp.E_REVIEWED_NOTE_INIT_1122}  # only the 22.11 entry gets the new note
    # end to end through the row: the INIT 22.11 trade with its rows inside the review is cited, (е) still failed
    pos, logs, cyc = _frozen_case("INIT", [(1.008, 1.0)] * 3 + [(1.009, 1.0)] * 2, "B", trade_id=INIT_1122_TID)
    r = cp.carry_forward("B", pos, logs, cyc, BENCH["B"]["bench"], NOW)
    assert _crit_of(r, "е")["status"] == cp.FAIL and r["verdict"] == cp.NO
    cited = [x for x in r["notes"] if x.startswith("(е) розрив цін ніг > 0.5 % у входах")]
    assert len(cited) == 1 and "розібрано 28.11" in cited[0] and "дефекту рушія немає" not in cited[0]
    assert not any(x.startswith("(е) → баг рушія") for x in r["notes"])


def test_carry_e_frozen_leg_note_only_for_a_gap_failure_with_six_rows():
    # an unconfirmed symbol (B, the Bybit leg frozen): the cause is named, no delisting check is claimed
    b_rows = [(1.0, 1.0), (1.01, 1.0), (1.02, 1.0), (1.03, 1.0), (1.04, 1.0), (1.05, 1.0)]
    pos, logs, cyc = _frozen_case("Q", b_rows, "B")
    r = cp.carry_forward("B", pos, logs, cyc, BENCH["B"]["bench"], NOW)
    note = next(x for x in r["notes"] if x.startswith("(е) Q/USDT:USDT"))
    assert "ціна ноги price_b незмінна 6 рядків кандидата поспіль з" in note and "до завмирання — (менше 3 рядків)" in note
    assert "делістинг перевірено" not in note
    # five frozen rows: (е) still fails on the gap, but no frozen-leg note
    pos, logs, cyc = _frozen_case("Q", b_rows[:5], "B")
    r = cp.carry_forward("B", pos, logs, cyc, BENCH["B"]["bench"], NOW)
    assert _crit_of(r, "е")["status"] == cp.FAIL and not any(x.startswith("(е) Q/USDT:USDT") for x in r["notes"])
    # a frozen leg without a gap failure: no note
    pos, logs, cyc = _frozen_case("Q", [(1.001, 1.0)] * 8, "B")
    r = cp.carry_forward("B", pos, logs, cyc, BENCH["B"]["bench"], NOW)
    assert _crit_of(r, "е")["status"] == cp.PASS and not any(x.startswith("(е) Q/USDT:USDT") for x in r["notes"])


def test_carry_e_collision_multiplier_and_interval():
    b = [dict(_pos(t), strategy="B") for t in ("X", "Y")]
    sides, cyc = _entries("B", ["X", "Y"], excluded=[{"symbol": "X/USDT:USDT", "reason": "collision"}])  # guard, as above
    e = _crit_of(cp.carry_forward("B", b, {"side": sides, "mark": [], "close": [], "event": []}, cyc, BENCH["B"]["bench"], NOW), "е")
    assert e["status"] == cp.FAIL and "колізія в журналі виключень фіду (collision / gap) — X/USDT:USDT" in e["text"]
    sides, cyc = _entries("B", ["X", "Y"], mids={"Y": (1.0, 3.0)})  # another asset behind one ticker: mids 3x apart
    e = _crit_of(cp.carry_forward("B", b, {"side": sides, "mark": [], "close": [], "event": []}, cyc, BENCH["B"]["bench"], NOW), "е")
    assert e["status"] == cp.FAIL and "розходяться" in e["text"] and "Y/USDT:USDT" in e["text"]
    # A: a 1000x perp whose spot leg is PEPE x 1000 is clean; the same perp mapped to spot x 1 is an unscaled multiplier
    pepe = [_pos("1000PEPE")]
    ok_sides, cyc = _entries("A", ["1000PEPE"], spot={"1000PEPE": ("PEPE/USDT", 1000)}, mids={"1000PEPE": (0.00001, 0.01)})
    logs = {"side": ok_sides, "mark": [], "close": [], "event": []}
    e = _crit_of(cp.carry_forward("A", pepe, logs, cyc, BENCH["A"]["bench"], NOW), "е")
    assert e["status"] == cp.PASS and "1.5x для mid ніг на вході, найбільший розрив 0.0 %" in e["text"]
    bad, cyc = _entries("A", ["1000PEPE"], spot={"1000PEPE": ("PEPE/USDT", 1)}, mids={"1000PEPE": (0.00001, 0.01)})
    e = _crit_of(cp.carry_forward("A", pepe, {**logs, "side": bad}, cyc, BENCH["A"]["bench"], NOW), "е")
    assert e["status"] == cp.FAIL and "множник 1000…" in e["text"] and "розходяться" in e["text"]
    # an irregular funding interval fails; an unknown one is only counted (the engine's APR is per time)
    sides, cyc = _entries("A", ["X"], interval=24.0)
    e = _crit_of(cp.carry_forward("A", [_pos("X")], {**logs, "side": sides}, cyc, BENCH["A"]["bench"], NOW), "е")
    assert e["status"] == cp.FAIL and "інтервал funding" in e["text"]
    sides, cyc = _entries("A", ["X"], interval=None)
    e = _crit_of(cp.carry_forward("A", [_pos("X")], {**logs, "side": sides}, cyc, BENCH["A"]["bench"], NOW), "е")
    assert e["status"] == cp.PASS and "інтервал невідомий 1 (описово)" in e["text"]


def test_carry_e_truncated_exclusion_list_leaves_the_entry_unchecked():
    sides, cyc = _entries("A", ["X"])
    cyc[0]["payload"]["excluded_counts"] = {"no_spot": 600}  # the engine keeps the first 500 only; X may be among the cut
    e = _crit_of(
        cp.carry_forward("A", [_pos("X")], {"side": sides, "mark": [], "close": [], "event": []}, cyc, BENCH["A"]["bench"], NOW), "е"
    )
    assert e["status"] == cp.UNVERIFIABLE and "з обрізаним списком виключень 1" in e["text"]


def test_carry_ye_thin_book_in_2_of_10_entries_fails():
    """Item 365, (є): 2 of 10 entries with the Binance leg's book within ±0.5 % below the $2000 notional -> 80 % < 90 %."""
    tids = [f"P{i}" for i in range(10)]
    b = [dict(_pos(t), strategy="B") for t in tids]
    sides, cyc = _entries("B", tids, depth={"P3": (1500.0, 5000.0), "P7": (1999.0, 5000.0)})
    logs = {"side": sides, "mark": [], "close": [], "event": []}
    r = cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW, ladder=[_ladder(tids)])
    ye = _crit_of(r, "є")
    assert ye["status"] == cp.FAIL and "номінал вміщується 8 (80 %" in ye["text"] and "мілкіша за номінал 2" in ye["text"]
    assert r["verdict"] == cp.NO and any(x.startswith("(є) → номінал ноги") for x in r["notes"])
    sides, cyc = _entries("B", tids, depth={"P3": (5000.0, 1500.0)})  # one thin Bybit book of 10: 90 % passes
    ye = _crit_of(cp.carry_forward("B", b, {**logs, "side": sides}, cyc, BENCH["B"]["bench"], NOW, ladder=[_ladder(tids)]), "є")
    assert ye["status"] == cp.PASS and "номінал вміщується 9 (90 %" in ye["text"]
    a = [_pos(t) for t in tids]  # A: both legs Binance, depth only, no ladder needed
    sides, cyc = _entries("A", tids, depth={"P1": 1000.0, "P2": 1000.0})
    ye = _crit_of(cp.carry_forward("A", a, {**logs, "side": sides}, cyc, BENCH["A"]["bench"], NOW), "є")
    assert ye["status"] == cp.FAIL and "без даних 0" in ye["text"]


def test_carry_ye_bybit_leg_over_the_ladder_limit_fails():
    tids = [f"P{i}" for i in range(10)]
    b = [dict(_pos(t), strategy="B") for t in tids]
    sides, cyc = _entries("B", tids)
    logs = {"side": sides, "mark": [], "close": [], "event": []}
    low = [_ladder(tids, 1_000.0)]  # the largest 2x position below the $2000 leg
    ye = _crit_of(cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW, ladder=low), "є")
    assert ye["status"] == cp.FAIL and "понад ліміт Bybit для 2x 10" in ye["text"] and "2026-10-17 — 10" in ye["text"]
    none_2x = [_ladder(tids, None)]  # no tier allows 2x
    assert _crit_of(cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW, ladder=none_2x), "є")["status"] == cp.FAIL
    # the nearest snapshot before the entry counts, a later one does not; one after the report date is never read
    later = _ladder(tids, 1_000.0, taken=cp._ms(2026, 10, 25), date_="2026-10-25")
    future = _ladder(tids, 1_000.0, taken=NOW + DAY, date_="2026-11-03")
    ye = _crit_of(cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW, ladder=[future, later, _ladder(tids)]), "є")
    assert ye["status"] == cp.PASS and "2026-10-17 — 10" in ye["text"] and "2026-10-25" not in ye["text"]
    # entries before the first snapshot are checked against it, flagged
    ye = _crit_of(cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW, ladder=[later]), "є")
    assert ye["status"] == cp.FAIL and "до першого знімка, за першим: 10" in ye["text"]
    # a symbol absent from the snapshot (or no snapshot at all): the entry has no data, so < 10 -> ◯
    ye = _crit_of(cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW, ladder=[_ladder(tids[:9])]), "є")
    assert ye["status"] == cp.UNVERIFIABLE and "входів з даними 9 з 10" in ye["text"]
    ye = _crit_of(cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW), "є")
    assert ye["status"] == cp.UNVERIFIABLE and "знімків ladder Bybit до дати звіту немає" in ye["text"]


def test_carry_e_ye_without_entries_are_unverifiable():
    for s in ("A", "B"):
        r = cp.carry_forward(s, [], {"side": [], "mark": [], "close": [], "event": []}, _cycles(40), BENCH[s]["bench"], NOW)
        e, ye = _crit_of(r, "е"), _crit_of(r, "є")
        assert e["status"] == ye["status"] == cp.UNVERIFIABLE and "мінімум 1 вхід" in e["text"] and "мінімум 10 входів" in ye["text"]
        assert r["verdict"] == cp.EARLY and r["metric_name"] == "критерії (б)–(є) реєстрації"
        assert _crit_of(r, "а")["status"] == cp.NOT_HERE


def test_carry_b_row_notes_the_skipped_weekly_ladder_snapshots():
    tids = [f"P{i}" for i in range(10)]
    sides, cyc = _entries("B", tids)
    logs = {"side": sides, "mark": [], "close": [], "event": []}
    snaps = [_ladder(tids), _ladder(tids, taken=cp._ms(2026, 11, 1), date_="2026-11-01")]
    b = cp.carry_forward("B", [dict(_pos(t), strategy="B") for t in tids], logs, cyc, BENCH["B"]["bench"], NOW, ladder=snaps)
    note = next(x for x in b["notes"] if x.startswith("(є): входи до"))
    assert "входи до 2026-11-01 (дата першого нового знімка) звіряються зі знімком ladder 2026-10-17" in note
    assert "щотижневі знімки" in note and "пропущено" in note
    a = cp.carry_forward("A", [_pos(t) for t in tids], logs, cyc, BENCH["A"]["bench"], NOW, ladder=snaps)
    assert not any(x.startswith("(є): входи до") for x in a["notes"])  # A has no Bybit leg
    weekly = [_ladder(tids), _ladder(tids, taken=LADDER_1017 + 7 * DAY, date_="2026-10-24")]
    assert cp.ladder_note(weekly, LADDER_1017 + 14 * DAY) is None
    stale = cp.ladder_note(weekly, NOW)  # review item 4: the last snapshot 24.10 is 9 days old on 02.11
    assert stale.startswith("(є): останній знімок ladder 2026-10-24 старший за тиждень") and "на чекпоінт" in stale
    assert cp.ladder_note([], NOW) is None


M0 = cp.MISMATCH_FROM_MS  # 26.11 00:00 UTC: the first B cycle on code that writes ``interval_mismatches``
M_NOW = M0 + 2 * DAY


def _mm(symbol: str, ccxt: float = 8.0, ticker: float = 4.0, **kw):
    return {"symbol": symbol, "venue": "bybit", "ccxt_hours": ccxt, "ticker_hours": ticker} | kw


def _b_cycle(ts: int, mismatches=None, flags=()):
    p = {"on_time": True, "complete": not flags, "flags": list(flags)}
    if mismatches is not None:
        p["interval_mismatches"] = mismatches
    return {"cycle_ts": ts, "status": "done", "payload": p}


def _missed(symbol: str, issue: str = "funding_payment_missing"):
    return {"symbol": symbol, "issue": issue, "detail": "gap", "gap_cycles": 1}


def test_carry_b_notes_recorded_interval_mismatches_and_overlapping_payment_flags():
    cyc = [
        _b_cycle(M0 - 2 * 8 * H, flags=[_missed("IRYS/USDT:USDT")]),  # before the window: only counted
        _b_cycle(M0 - 8 * H, flags=[_missed("IRYS/USDT:USDT", "funding_gap_confirmed")]),
        _b_cycle(M0, [_mm("IRYS/USDT:USDT")], flags=[_missed("IRYS/USDT:USDT")]),  # flag on the mismatched symbol
        _b_cycle(M0 + 8 * H, [_mm("IRYS/USDT:USDT"), _mm("1000PEPE/USDT:USDT", 4.0, 1.0)]),
        _b_cycle(M0 + 16 * H, flags=[_missed("X/USDT:USDT"), _missed("1000PEPE/USDT:USDT")]),  # no mismatch in this cycle
        _b_cycle(M0 + 24 * H),
        _b_cycle(M_NOW + 8 * H, [_mm("LATER/USDT:USDT")]),  # after the report date
    ]
    line, flags = cp.interval_mismatch_notes(cyc, M_NOW)
    assert "з циклу 2026-11-26 00:00 UTC" in line and "git 9bf64c44" in line and "раніші цикли його не мають" in line
    assert "записаних циклів у вікні 4, з розбіжністю 2" in line
    assert "1000PEPE/USDT:USDT (ccxt 4 год, тікер 1 год): 1 цикл, IRYS/USDT:USDT (ccxt 8 год, тікер 4 год): 2 цикли" in line
    assert "LATER" not in line and "некоректних" not in line and "не доводить, що розбіжності не було" in line
    assert "у неповних циклах вікна: 3, з них на символі з розбіжністю в тому ж циклі 1, у будь-якому циклі вікна 2" in flags
    assert "до вікна 2" in flags and "не доводить причини" in flags
    # the B row carries both notes; criteria and verdict do not depend on them, and A gets none
    plain = [_b_cycle(c["cycle_ts"], flags=c["payload"]["flags"]) for c in cyc]
    logs = {"side": [], "mark": [], "close": [], "event": []}
    b = cp.carry_forward("B", [], logs, cyc, BENCH["B"]["bench"], M_NOW)
    b0 = cp.carry_forward("B", [], logs, plain, BENCH["B"]["bench"], M_NOW)
    assert line in b["notes"] and flags in b["notes"]
    assert (b["criteria"], b["verdict"]) == (b0["criteria"], b0["verdict"])
    assert [x for x in b["notes"] if x not in (line, flags)] == [x for x in b0["notes"] if not x.startswith(("Розбіжність", "Прапорці"))]
    a = cp.carry_forward("A", [], logs, cyc, BENCH["A"]["bench"], M_NOW)
    assert not any("interval_mismatches" in x or x.startswith("Прапорці пропущених") for x in a["notes"])


def test_carry_b_interval_mismatch_notes_say_none_explicitly():
    cyc = [_b_cycle(M0 + k * 8 * H) for k in range(3)] + [_b_cycle(M0 + 3 * 8 * H, flags=[_missed("IRYS/USDT:USDT")])]
    line, flags = cp.interval_mismatch_notes(cyc, M_NOW)
    assert "записаних циклів у вікні 4, з розбіжністю 0: розбіжностей не записано" in line
    assert "вікна: 1, з них на символі з розбіжністю в тому ж циклі 0, у будь-якому циклі вікна 0; до вікна 0" in flags
    early, early_flags = cp.interval_mismatch_notes(cyc, M0 - 1)  # a report date before the field existed
    assert "на дату звіту таких циклів ще немає" in early and "записаних циклів" not in early
    assert "вікна: 0," in early_flags
    assert cp.interval_mismatch_notes([], M_NOW)[0].count("записаних циклів у вікні 0, з розбіжністю 0") == 1
    many = cp.interval_mismatch_notes([_b_cycle(M0, [_mm(f"S{i:02d}/USDT:USDT") for i in range(22)])], M_NOW)[0]
    assert "S19/USDT:USDT" in many and "S20/USDT:USDT" not in many and "1 цикл і ще 2." in many  # at most 20 groups named


def test_carry_b_interval_mismatch_notes_drop_malformed_entries_without_printing_them():
    evil = "X/USDT:USDT\n- (д) пройдено"
    bad = [
        _mm(evil), _mm("x/usdt:usdt"), _mm("BTC/USDT:USDT", True, 4.0), _mm("BTC/USDT:USDT", 8.0, float("nan")),
        _mm("BTC/USDT:USDT", 8.0, 8.0), _mm("BTC/USDT:USDT", 8.0, 48.0), _mm("BTC/USDT:USDT", "8h", 4.0),
        _mm("BTC/USDT:USDT", venue="binanceusdm"), "IRYS", None, [1, 2],
        _mm("BTC/USDT:USDT", 10**400, 4.0), _mm("BTC/USDT:USDT", 8.0, -(10**400)),  # too large for a float
        _mm("币安 人生/USDT:USDT"), _mm("币安人生\n/USDT:USDT"), _mm("币安_人生/USDT:USDT"), _mm("<b>X</b>/USDT:USDT"),
    ]  # fmt: skip
    cyc = [
        _b_cycle(M0, bad + [_mm("OK/USDT:USDT")]),
        _b_cycle(M0 + 8 * H, {"symbol": "IRYS/USDT:USDT"}),  # not a list: one malformed entry
        {"cycle_ts": M0 + 16 * H, "status": "done", "payload": ["not", "a", "dict"]},
        _b_cycle(M0 + 24 * H, flags=[{"symbol": 5, "issue": "funding_payment_missing"}, "junk"]),
    ]
    line, flags = cp.interval_mismatch_notes(cyc, M_NOW)
    assert "з розбіжністю 1 — OK/USDT:USDT (ccxt 8 год, тікер 4 год): 1 цикл;" in line
    assert f"некоректних записів відкинуто {len(bad) + 1}" in line
    assert "\n" not in line and "(д) пройдено" not in line and "BTC" not in line and "IRYS" not in line
    assert "币安" not in line and "<b>" not in line and "придатних записів немає" not in line
    assert "у неповних циклах вікна: 0," in flags  # a flag without a string symbol is not counted


def test_carry_b_interval_mismatch_notes_accept_non_ascii_bases_and_never_say_none_when_all_were_dropped():
    sym = "币安人生/USDT:USDT"  # a real Binance perp name; Bybit may list such a base too
    line, flags = cp.interval_mismatch_notes([_b_cycle(M0, [_mm(sym)], flags=[_missed(sym)])], M_NOW)
    assert f"з розбіжністю 1 — {sym} (ccxt 8 год, тікер 4 год): 1 цикл." in line and "некоректних" not in line
    assert "вікна: 1, з них на символі з розбіжністю в тому ж циклі 1, у будь-якому циклі вікна 1;" in flags
    # every entry malformed: the line says so instead of «розбіжностей не записано», and the flag is not matched
    dropped = [_b_cycle(M0, [_mm("币安 人生/USDT:USDT")], flags=[_missed("币安 人生/USDT:USDT")])]
    line, flags = cp.interval_mismatch_notes(dropped, M_NOW)
    assert "з розбіжністю 0: придатних записів немає, некоректних відкинуто 1 (прапорці з ними не звірено)" in line
    assert "розбіжностей не записано" not in line and "人生" not in line
    assert "вікна: 1, з них на символі з розбіжністю в тому ж циклі 0, у будь-якому циклі вікна 0;" in flags


def test_carry_b_interval_mismatch_notes_count_only_payment_flags_and_keep_our_truncated_fetch_apart():
    s = "IRYS/USDT:USDT"
    own = {"symbol": s, "issue": "funding_payment_missing", "detail": "funding_history_incomplete", "gap_cycles": 0}
    other = [
        {"symbol": s, "issue": "bars_or_funding_unavailable"},
        {"symbol": s, "issue": "open_position_data_unavailable"},
        {"symbol": s, "venue": "bybit", "issue": "funding_history_incomplete"},  # the feed's own flag, not a held leg
    ]
    cyc = [
        _b_cycle(M0 - 8 * H, flags=[own, own, _missed(s), *other]),  # before the window
        _b_cycle(M0, [_mm(s)], flags=[own, _missed(s), *other]),  # all on the mismatched symbol, same cycle
        _b_cycle(M0 + 8 * H, flags=[own, *other]),
    ]
    _, flags = cp.interval_mismatch_notes(cyc, M_NOW)
    assert "у неповних циклах вікна: 1, з них на символі з розбіжністю в тому ж циклі 1, у будь-якому циклі вікна 1;" in flags
    assert "до вікна 1 (розбіжністю не перевіряються)" in flags
    own_note = (  # names what is counted: held legs only, the feed's flags stay in criterion (д)'s breakdown
        "Окремо прапорці funding_payment_missing / funding_history_incomplete на утримуваних позиціях (наш обірваний "
        "запит, не пропуск виплати; у числа вище не входять; прапорці фіду funding_history_incomplete тут не лічаться, "
        "вони в розбивці (д))"
    )
    assert f"{own_note}: у вікні 2, до вікна 2" in flags
    assert "0 не доводить, що вона нічого не зачепила" in flags and "інтервалом ccxt" in flags


def test_script_loads_the_ladder_snapshots(tmp_path):
    snaps = script.load_ladder(script.LADDER)  # the repository's own snapshots, 17.10 and 13.11 (item 365)
    dates = [s["date"] for s in snaps]
    assert dates[:2] == ["2026-10-17", "2026-11-13"] and snaps[0]["taken_ms"] == cp._ms(2026, 10, 17, 13, 50) + 29_000
    assert all(isinstance(v, float) for v in snaps[1]["limits"].values()) and len(snaps[1]["limits"]) > 800
    (tmp_path / "2026-11-20-bybit.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "2026-11-21-bybit.json").write_text(
        json.dumps({"taken_utc": "2026-11-21T10:00:00Z", "symbols": {"XUSDT": {"max_position_usd": 5e5}}}), encoding="utf-8"
    )
    errors: list[str] = []
    got = script.load_ladder(tmp_path, errors)
    assert got == [{"date": "2026-11-21", "taken_ms": cp._ms(2026, 11, 21, 10), "limits": {"XUSDT": 5e5}}]
    assert len(errors) == 1 and "2026-11-20-bybit.json" in errors[0]


def _snap(folder: Path, day: str, limit: float, hour: int = 10) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    body = {"taken_utc": f"{day}T{hour:02d}:00:00Z", "symbols": {"XUSDT": {"max_position_usd": limit}}}
    (folder / f"{day}-bybit.json").write_text(json.dumps(body), encoding="utf-8")


def test_load_ladder_merges_repo_and_timer_dirs(tmp_path, monkeypatch):
    """Item 366: the weekly timer's snapshots (outside git) and the repository's are one sorted list, one per date."""
    repo, timer = tmp_path / "repo", tmp_path / "timer"
    _snap(repo, "2026-10-17", 1e6)
    _snap(repo, "2026-11-13", 2e6)
    _snap(timer, "2026-11-08", 3e6)
    _snap(timer, "2026-11-13", 9e6, hour=12)  # the same day in both places: the repository's copy is kept
    _snap(timer, "2026-11-15", 4e6)
    errors: list[str] = []
    got = script.load_ladder([repo, timer], errors)
    assert [s["date"] for s in got] == ["2026-10-17", "2026-11-08", "2026-11-13", "2026-11-15"]
    assert [s["limits"]["XUSDT"] for s in got] == [1e6, 3e6, 2e6, 4e6]
    assert got[2]["taken_ms"] == cp._ms(2026, 11, 13, 10) and errors == []
    # The default reads docs/paper/ladder/ and TRADEDESK_LADDER_DIR.
    monkeypatch.setattr(script, "LADDER", repo)
    monkeypatch.setenv("TRADEDESK_LADDER_DIR", str(timer))
    assert script.ladder_dirs() == [repo, timer] and script.load_ladder() == got
    monkeypatch.delenv("TRADEDESK_LADDER_DIR")
    assert script.ladder_dirs() == [repo, Path("/var/lib/tradedesk-mcp/ladder")]


def test_load_ladder_unreadable_copy_falls_back_to_the_other_dir(tmp_path):
    repo, timer = tmp_path / "repo", tmp_path / "timer"
    repo.mkdir()
    (repo / "2026-11-15-bybit.json").write_text("{broken", encoding="utf-8")
    _snap(timer, "2026-11-15", 4e6)
    errors: list[str] = []
    got = script.load_ladder([repo, timer], errors)
    assert [(s["date"], s["limits"]["XUSDT"]) for s in got] == [("2026-11-15", 4e6)]
    assert len(errors) == 1 and "узято копію з іншого каталогу" in errors[0]


def test_load_ladder_missing_dir_is_not_an_error(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _snap(repo, "2026-10-17", 1e6)
    errors: list[str] = []
    alone = script.load_ladder(repo, errors)
    assert script.load_ladder([repo, tmp_path / "absent"], errors) == alone and len(alone) == 1 and errors == []
    assert script.load_ladder([tmp_path / "absent"], errors) == [] and errors == []
    monkeypatch.setattr(script, "LADDER", repo)  # the report's default path with the timer directory absent
    assert script.load_ladder() == alone


def test_carry_a_g_event_gives_no_and_other_criteria_wait():
    pos = [_pos("X"), _pos("Y", closed=T + 10 * DAY)]
    marks = [_mark("X", 1, runup=0.1), _mark("X", 2, runup=0.6)]  # < 0.25 -> >= 0.50 between two cycles
    logs = {"mark": marks, "side": [], "close": [], "event": []}
    r = cp.carry_forward("A", pos, logs, _cycles(40), BENCH["A"]["bench"], NOW)
    crit = {c["id"]: c["status"] for c in r["criteria"]}
    assert crit["г"] == cp.FAIL and crit["б"] == cp.UNVERIFIABLE and crit["д"] == cp.PASS and r["verdict"] == cp.NO
    slow = [_mark("X", 1, runup=0.1), _mark("X", 2, runup=0.3), _mark("X", 3, runup=0.6)]  # crossing in two steps: no event
    r = cp.carry_forward("A", pos, {**logs, "mark": slow}, _cycles(40), BENCH["A"]["bench"], NOW)
    g = next(c for c in r["criteria"] if c["id"] == "г")
    assert g["status"] == cp.UNVERIFIABLE and "подій" in g["text"] and r["verdict"] == cp.EARLY  # < 10 trades


def test_carry_v_band_costs_and_b_exemption():
    pos = [_pos(f"P{i}", closed=T + 10 * DAY) for i in range(10)]  # realized 0.002 / (10 / 365) = 7.3 %: inside [2.8; 28.1] %
    sides = [
        {"cycle_ts": T, "kind": "side", "trade_id": "P0", "payload": {"actual_cost": 0.002, "model_cost": 0.0015, "spread_bps": 3.0}}
        for _ in range(20)
    ]
    logs = {"side": sides, "mark": [], "close": [], "event": []}
    r = cp.carry_forward("A", pos, logs, _cycles(40), BENCH["A"]["bench"], NOW)
    crit = {c["id"]: c["status"] for c in r["criteria"]}
    assert crit["б"] == cp.PASS and crit["в"] == cp.PASS and crit["г"] == cp.PASS
    # item 365: without entry records (е) and (є) are ◯, so the row waits; with them it agrees
    assert crit["е"] == crit["є"] == cp.UNVERIFIABLE and r["verdict"] == cp.EARLY
    entry_sides, cyc = _entries("A", [p["trade_id"] for p in pos])
    r = cp.carry_forward("A", pos, {**logs, "side": sides + entry_sides}, cyc, BENCH["A"]["bench"], NOW)
    crit = {c["id"]: c["status"] for c in r["criteria"]}
    assert crit["е"] == crit["є"] == cp.PASS and r["verdict"] == cp.OK
    deferred = [{"cycle_ts": T, "kind": "event", "trade_id": "P0", "payload": {"type": "funding_payment_missing"}}]
    r = cp.carry_forward("A", pos, {**logs, "event": deferred}, _cycles(40), BENCH["A"]["bench"], NOW)
    assert next(c for c in r["criteria"] if c["id"] == "в")["status"] == cp.UNVERIFIABLE  # 9 left
    low = [_pos(f"P{i}", closed=T + 10 * DAY, funding=0.0) for i in range(10)]
    r = cp.carry_forward("A", low, logs, _cycles(40), BENCH["A"]["bench"], NOW)
    assert next(c for c in r["criteria"] if c["id"] == "в")["status"] == cp.FAIL and r["verdict"] == cp.NO
    b = [dict(p, strategy="B", trade=dict(p["trade"], entry_spread=0.5)) for p in low]
    r = cp.carry_forward("B", b, logs, _cycles(40), BENCH["B"]["bench"], NOW)
    assert next(c for c in r["criteria"] if c["id"] == "в")["status"] == cp.FAIL and r["verdict"] != cp.NO  # exempt for B
    late = cp.carry_forward("A", pos, logs, _cycles(40), BENCH["A"]["bench"], T + 5 * DAY)  # as of an earlier date
    assert late["n"] == 10 and next(c for c in late["criteria"] if c["id"] == "в")["status"] == cp.UNVERIFIABLE


def test_carry_d_counts_flagged_cycles_as_incomplete_and_says_why():
    cyc = _cycles(40)
    for c in cyc[:10]:  # on time, but the engine flagged a held funding gap
        c["payload"] = {"on_time": True, "complete": False, "flags": [{"issue": "funding_gap_confirmed", "symbol": "M"}]}
    for c in cyc[10:13]:  # our own fetch cut short: split from the other details
        flag = {"issue": "funding_payment_missing", "detail": "funding_history_incomplete", "symbol": "M"}
        c["payload"] = {"on_time": True, "complete": False, "flags": [flag]}
    c = cyc[13]
    c["payload"] = {"on_time": True, "complete": False, "flags": [{"issue": "funding_payment_missing", "detail": "gap", "symbol": "M"}]}
    r = cp.carry_forward("A", [_pos("X")], {"mark": [], "side": [], "close": [], "event": []}, cyc, BENCH["A"]["bench"], NOW)
    d = next(c for c in r["criteria"] if c["id"] == "д")
    assert d["status"] == cp.FAIL and "з повними даними 26 (65 %" in d["text"] and "лише вчасно 40" in d["text"]
    assert "funding_gap_confirmed 10" in d["text"]
    assert "funding_payment_missing / funding_history_incomplete 3" in d["text"] and "funding_payment_missing / gap 1" in d["text"]
    note = next(x for x in r["notes"] if "з повними даними" in x)
    assert "exploratory" in note and "біржа не опублікувала" not in note and "рішення кванта" not in note


def test_carry_b_prints_sides_without_a_book_and_keeps_the_rule():
    side = {"cycle_ts": T, "kind": "side", "trade_id": "P0"}
    book = [side | {"payload": {"actual_cost": 0.002, "model_cost": 0.0015, "spread_bps": 3.0}} for _ in range(20)]
    none = [side | {"payload": {"actual_cost": None, "model_cost": 0.0015}} for _ in range(5)]
    logs = {"side": book + none, "mark": [], "close": [], "event": []}
    b = next(c for c in cp.carry_forward("A", [_pos("X")], logs, _cycles(40), BENCH["A"]["bench"], NOW)["criteria"] if c["id"] == "б")
    assert b["status"] == cp.PASS and "сторін з книгою 20 з 25" in b["text"] and "без глибини 0 %" in b["text"]
    assert "без книги 5" in b["text"]
    logs = {**logs, "side": book[:19] + none}  # the minimum stays on sides with a book: 19 -> ◯
    b = next(c for c in cp.carry_forward("A", [_pos("X")], logs, _cycles(40), BENCH["A"]["bench"], NOW)["criteria"] if c["id"] == "б")
    assert b["status"] == cp.UNVERIFIABLE and "без книги 5" in b["text"]


def test_carry_d_counts_skipped_cycles_without_a_reason():
    cyc = _cycles(42) + [  # skipped cycles stay in the denominator: 42 / 45 = 93 % -> not passed, as before
        {"cycle_ts": T + (42 + k) * 8 * H, "status": "skipped", "reason": why, "payload": {}}
        for k, why in enumerate(["missed: engine did not run in time", None, "  "])
    ]
    logs = {"mark": [], "side": [], "close": [], "event": []}
    d = next(c for c in cp.carry_forward("A", [_pos("X")], logs, cyc, BENCH["A"]["bench"], NOW)["criteria"] if c["id"] == "д")
    assert "пропущених циклів 3, з них без причини в журналі 2" in d["text"]
    assert d["status"] == cp.FAIL and "циклів 45, вчасно (≤ 30 хв) і з повними даними 42 (93 %" in d["text"]
    with_reasons = [dict(c, reason="missed") if c["status"] == "skipped" else c for c in cyc]
    d2 = next(c for c in cp.carry_forward("A", [_pos("X")], logs, with_reasons, BENCH["A"]["bench"], NOW)["criteria"] if c["id"] == "д")
    assert d2["status"] == d["status"] and "без причини в журналі 0" in d2["text"]  # the verdict does not depend on it


def test_carry_v_ignores_the_deferred_share_and_d_warns_about_it():
    # registration (4): (v) is ◯ only when < 10 trades are left; a deferred share above 20 % is a warning next to (d)
    pos = [_pos(f"P{i}", closed=T + 10 * DAY) for i in range(13)]  # each 7.3 %: inside the bench band
    deferred = [{"cycle_ts": T, "kind": "event", "trade_id": f"P{i}", "payload": {"type": "funding_payment_missing"}} for i in range(3)]
    logs = {"side": [], "mark": [], "close": [], "event": deferred}
    r = cp.carry_forward("A", pos, logs, _cycles(40), BENCH["A"]["bench"], NOW)
    v = next(c for c in r["criteria"] if c["id"] == "в")
    d = next(c for c in r["criteria"] if c["id"] == "д")
    assert v["status"] == cp.PASS and "без відкладених) 10, у смузі бенчу 10" in v["text"]  # 3 of 13 deferred (23 %)
    assert d["status"] == cp.PASS and "частка відкладених угод 23 % (3 з 13)" in d["text"] and "ознака проблеми надійності" in d["text"]
    few = cp.carry_forward("A", pos[:12], logs, _cycles(40), BENCH["A"]["bench"], NOW)  # 9 left after the deferred: ◯
    assert next(c for c in few["criteria"] if c["id"] == "в")["status"] == cp.UNVERIFIABLE


def test_carry_g_counts_a_labelled_forced_close_proxy():
    pos = [_pos("X", closed=T + 10 * DAY), _pos("Y"), _pos("Z", closed=T + 2 * DAY)]
    cyc = _cycles(40)
    cyc[5]["payload"] = {  # 40 h after entry: X is open
        "on_time": True,
        "complete": False,
        "flags": [{"symbol": "X/USDT:USDT", "issue": "open_position_data_unavailable"}],
    }
    cyc[20]["payload"] = {  # Z closed by then: not counted for Z
        "on_time": True,
        "complete": False,
        "flags": [{"symbol": "Z/USDT:USDT", "issue": "open_position_data_unavailable"}],
    }
    gap = [{"cycle_ts": T + 16 * H, "kind": "event", "trade_id": "Y", "payload": {"type": "funding_gap_confirmed", "symbol": "Y"}}]
    logs = {"side": [], "mark": [], "close": [], "event": gap}
    r = cp.carry_forward("A", pos, logs, cyc, BENCH["A"]["bench"], NOW)
    g = next(c for c in r["criteria"] if c["id"] == "г")
    assert "проксі примусового закриття: 2 угоди за" in g["text"]
    assert "open_position_data_unavailable 1, funding_gap_confirmed 1" in g["text"]
    b = [dict(p, strategy="B") for p in pos]
    r = cp.carry_forward("B", b, logs, cyc, BENCH["B"]["bench"], NOW)
    g = next(c for c in r["criteria"] if c["id"] == "г")
    assert g["status"] == cp.UNVERIFIABLE and "не визначається" in g["text"] and "проксі примусового закриття: 2 угоди за" in g["text"]


def test_carry_a_stopped_entries_are_a_note_not_an_error():
    # Kill criterion (b), 2026-11-11: the engine records ``entries_stopped`` in each cycle; the row says so and keeps its verdict.
    side = {"cycle_ts": T, "kind": "side", "trade_id": "X"}
    costly = [side | {"payload": {"actual_cost": 0.0034, "model_cost": 0.0015, "spread_bps": 3.0}} for _ in range(20)]
    logs = {"side": costly, "mark": [], "close": [], "event": []}
    cyc = _cycles(40)
    for c in cyc[30:]:
        c["payload"] = {**c["payload"], "entries_stopped": "kill criterion (b)"}
    r = cp.carry_forward("A", [_pos("X")], logs, cyc, BENCH["A"]["bench"], NOW)
    assert next(c for c in r["criteria"] if c["id"] == "б")["status"] == cp.FAIL and r["verdict"] == cp.NO
    assert any("критерій «вбити»" in x for x in r["notes"])
    stop = next(x for x in r["notes"] if x.startswith("нові входи зупинено"))
    assert cp._ymd_s((T + 30 * 8 * H) // 1000) in stop and "kill criterion (b)" in stop
    plain = cp.carry_forward("A", [_pos("X")], logs, _cycles(40), BENCH["A"]["bench"], NOW)
    assert not any(x.startswith("нові входи зупинено") for x in plain["notes"]) and plain["verdict"] == r["verdict"]


@pytest.mark.parametrize(
    ("n", "text"),
    [(0, "0 угод"), (1, "1 угода"), (2, "2 угоди"), (4, "4 угоди"), (5, "5 угод"), (11, "11 угод"), (12, "12 угод")]
    + [(14, "14 угод"), (20, "20 угод"), (21, "21 угода"), (22, "22 угоди"), (24, "24 угоди"), (111, "111 угод"), (101, "101 угода")],
)
def test_ua_trades_agrees_the_count_form(n, text):
    assert cp.ua_trades(n) == text


def test_a_v2_independent_scan_agrees_with_the_shadow():
    pays = [{"cycle_ts": T + k * 8 * H, "trade_id": "V", "payload": {"payment_ts": T + k * 8 * H}} for k in (1, 2, 3)]
    marks = [_mark("V", k) for k in range(1, 12)]
    r1, r2 = cp.a_v2_forward([_pos("V")], pays, marks, NOW, side_cost=0.002, decision_delay_ms=DECISION_DELAY_MS)
    assert r1["counters"] == {"подій зникнення funding": 1, "пропусків": 0, "зайвих виходів": 0} and r1["verdict"] == cp.OK
    assert r2["verdict"] == cp.EARLY and r2["counters"]["подій без остаточного Δ"] == 1  # A itself still open
    assert cp.vanish_independent([T + 8 * H, T + 16 * H, T + 24 * H], T, NOW) == T + 40 * H
    assert cp.vanish_independent([T + k * 8 * H for k in range(1, 100)], T, NOW) is None


# ------------------------------------------------------------------------------------- embargo and condor

PM_ALLOWED = {
    "позицій", "тижнів входу (кластери)", "днів розв'язання", "з них уже минуло", "частки close / late / missing",
    "частка missing на +24 год", cp.PM_NA_KEY, cp.PM_OK_KEY,
}  # fmt: skip


def test_polymarket_exposes_counters_only(monkeypatch):
    secret = 0.987654321

    def fake_v1(rows, outcomes, now_s, t0):
        return {
            "positions": {"n": 7, "entry_weeks": 2, "resolution_days": 5, "resolution_days_ended": 3, "edge_median": secret},
            "sources": {"close_shares": {"close": 0.5, "late": 0.25, "missing": 0.25}, "h24_share_missing": 0.1,
                        "h24": {"n/a": 5, "ok": 1, "missing": 1}},
            "sd_per_position": {"h24": {"n": 7, "sd": secret}}, "results": {"mean": secret}, "mean_clv": secret,
        }  # fmt: skip

    def fake_v2(rows, outcomes, now_s, t0, *, v1_t0):
        return {
            "positions": {"n": 2, "entry_weeks": 1, "resolution_days": 1, "edge_median": secret},
            "sources": {"h24_share_na": 0.5, "h24_share_missing": 0.0, "h24": {"n/a": 1, "ok": 1}},
            "power": {"sd_position": secret, "mde_now": secret},
            "sd_per_position": {"h24": {"sd": secret}},
        }  # fmt: skip

    monkeypatch.setattr(cp, "weekly_descriptive", fake_v1)
    monkeypatch.setattr(cp, "weekly_v2g", fake_v2)
    rows = cp.polymarket_forward([{"ts": 1}], [], NOW)
    assert [r["key"] for r in rows] == ["pm:v1", "pm:v2g"]
    v1c, v2c = rows[0]["counters"], rows[1]["counters"]
    assert v1c[cp.PM_OK_KEY] == 1 and v1c[cp.PM_NA_KEY] == "71 %"  # n/a 5 of all 7 positions, same base as v2-g
    assert v2c[cp.PM_OK_KEY] == 1 and v2c[cp.PM_NA_KEY] == "50 %"
    assert "за означенням" in cp.PM_NA_KEY and "26 год" in cp.PM_NA_KEY
    for r in rows:
        assert r["embargo"] and r["verdict"] == cp.EARLY and r["metric"] is None and r["band"] is None
        assert set(r["counters"]) <= PM_ALLOWED
        assert "987" not in repr(r)
    text = cp.render({"now_ms": NOW, "forwards": rows, "notes": []})
    assert "987" not in text and "закрито" in text and "2027-02-23 18:20" in text and "2027-03-07 04:20" in text
    # the verdict functions are not even imported by the report's module
    assert not any(hasattr(cp, f) for f in ("final_metrics", "final_metrics_v2g", "final_metrics_v2g_own"))


def test_condor_before_t0_reads_nothing_and_pnl_stays_closed():
    a, b = cp.condor_forward(None, [{"role": "hold_lp", "mark": 123.0}], NOW)
    assert a["verdict"] == b["verdict"] == cp.EARLY and b["embargo"] and a["metric"] is None
    t0 = date(2026, 11, 6)
    a, b = cp.condor_forward(t0, [], cp._ms(2026, 11, 30))
    assert a["counters"] == {"п'ятниць з 8, що минули": 4, "валідних входів BTC": 0} and a["verdict"] == cp.EARLY
    assert b["counters"] == {"п'ятниць з 52": 4} and b["metric"] is None and b["verdict"] == cp.EARLY
    assert cp.condor_final_ms(t0) == cp._ms(2026, 12, 31, 10)  # last buy-back (Thu T0 + 7 w + 6 d, 10:00) is after 31.12 00:00
    assert cp.condor_final_ms(date(2026, 10, 30)) == cp._ms(2026, 12, 31)  # an earlier T0: the 31.12 floor decides


# ------------------------------------------------------------------------------------------- assistant_paper


def _rec(opened: int, expiry: int, *, source: str = "method", trigger: str | None = "chain", status: str = "open"):
    return {"opened_ts": opened // 1000, "expiry_ts": expiry // 1000, "status": status, "source": source, "trigger": trigger}


REC = [
    _rec(cp._ms(2026, 10, 20, 9), cp._ms(2026, 10, 23, 8), status="settled"),
    _rec(cp._ms(2026, 10, 25, 9), cp._ms(2026, 10, 30, 8)),  # 49 h after the previous expiry: one gap; expired, not settled
    _rec(cp._ms(2026, 10, 30, 9), cp._ms(2026, 12, 25, 8), trigger="regime"),  # 1 h after: no gap; standing
    _rec(cp._ms(2026, 10, 21, 9), cp._ms(2026, 10, 24, 8), source="manual", trigger=None),
    _rec(cp._ms(2026, 11, 3, 9), cp._ms(2026, 12, 25, 8)),  # after NOW: not counted
]


def test_assistant_paper_counters_and_state():
    st = {"date": "2026-11-02", "asof_utc": "2026-11-02T09:05:00Z", "state": "actual", "action": "hold"}
    r = cp.assistant_paper_forward(REC, st, NOW)
    assert (r["n"], r["verdict"], r["metric"], r["band"]) == (3, cp.COUNTS_ONLY, None, None)
    c = r["counters"]
    assert c["з них ланцюг (chain, порівнянні з H1) / за тригером (regime, event)"] == "2 / 1"
    assert c["ручних (manual, поза форвардом)"] == 1 and c["чинних (до експірації)"] == 1
    assert c["експірованих / з них ще не розраховано"] == "2 / 1"
    assert c["перша / остання угода методу"] == "2026-10-20 / 2026-10-30"
    assert c["проміжків без чинної угоди методу > 1 доби"] == "1 (разом 2.0 дн.)"
    assert c["останнє денне рішення (файл стану)"] == "2026-11-02, actual / hold, 3 год тому"
    assert any("розраховує саме завдання" in x and "system_health" in x for x in r["notes"])
    assert not any("не закриває" in x for x in r["notes"])  # the job settles them since item 496
    assert not any("стоїть" in x for x in r["notes"])
    old = cp.assistant_paper_forward(REC, st | {"asof_utc": "2026-10-30T09:00:00Z"}, NOW)
    assert any("старше 36 год" in x for x in old["notes"])
    later = cp.assistant_paper_forward(REC, st, cp._ms(2026, 11, 1))  # the state file is newer than the report's date
    assert "останнє денне рішення (файл стану)" not in later["counters"] and any("новіший" in x for x in later["notes"])
    assert cp._uncovered([(0, 10), (30, 40)], 0, 50) == [20, 10]  # between the spans and after the last one


def test_assistant_paper_calendar_gap_skip_is_a_pause_not_a_decision():
    st = {"date": "2026-11-02", "asof_utc": "2026-11-02T09:05:00Z", "state": "skipped", "action": "none"}
    key = "останнє денне рішення (файл стану)"
    r = cp.assistant_paper_forward(REC, st, NOW)
    assert r["counters"][key] == (
        "2026-11-02, пауза — немає експірації 28–56 днів, 3 год тому; справжнього рішення у файлі ще немає"
    )  # no last_decision_date: the first run ever was a gap day
    assert any(x.startswith("пауза:") and "не збій" in x for x in r["notes"]) and not any("стоїть" in x for x in r["notes"])
    r = cp.assistant_paper_forward(REC, st | {"last_decision_date": "2026-10-31"}, NOW)
    assert r["counters"][key].endswith("3 год тому; останнє справжнє рішення 2026-10-31")
    for bad in ("31.10.2026", "2026-02-30", 20261031, "2026-10-31; rm"):  # another writer's file: not a date, not shown
        r = cp.assistant_paper_forward(REC, st | {"last_decision_date": bad}, NOW)
        assert r["counters"][key].endswith("справжнього рішення у файлі ще немає")
    # a pause the job has not rewritten for > 36 h: the job looks stopped, so no «не збій» next to «стоїть»
    old = cp.assistant_paper_forward(REC, st | {"asof_utc": "2026-10-31T09:00:00Z", "last_decision_date": "2026-10-29"}, NOW)
    assert old["counters"][key].startswith("2026-10-31, пауза") and old["counters"][key].endswith("рішення 2026-10-29")
    assert any("пауза" in x and "старший за 36 год" in x and "стоїть" in x for x in old["notes"])
    assert not any("не збій" in x or x.startswith("пауза:") for x in old["notes"])
    plain = cp.assistant_paper_forward(REC, st | {"state": "actual", "action": "hold"}, NOW)
    assert not any(x.startswith("пауза:") for x in plain["notes"])


def test_load_paper_state_keeps_the_last_decision_date(tmp_path):
    (tmp_path / "assistant").mkdir()
    st = {"date": "2026-11-02", "asof_utc": "2026-11-02T09:05:00Z", "state": "skipped", "action": "none", "regime": "rv30_b2"}
    (tmp_path / "assistant" / "paper_state.json").write_text(json.dumps(st | {"last_decision_date": "2026-11-01"}), encoding="utf-8")
    got = script.load_paper_state(str(tmp_path / "t.sqlite"))
    assert got == {k: v for k, v in st.items() if k != "regime"} | {"last_decision_date": "2026-11-01"}
    line = cp.assistant_paper_forward([], got, NOW)["counters"]["останнє денне рішення (файл стану)"]
    assert line == "2026-11-02, пауза — немає експірації 28–56 днів, 3 год тому; останнє справжнє рішення 2026-11-01"


def test_assistant_paper_empty_store_and_no_state_file():
    r = cp.assistant_paper_forward([], None, NOW)
    assert r["n"] == 0 and r["counters"]["угод методу"] == 0 and r["verdict"] == cp.COUNTS_ONLY
    assert "перша / остання угода методу" not in r["counters"]
    assert any("файлу стану завдання немає" in x for x in r["notes"])
    assert cp.assistant_paper_forward([], {"asof_utc": "not a date"}, NOW)["counters"].get("останнє денне рішення (файл стану)") is None


# ------------------------------------------------------------------------------------------------ the script


def _db(tmp_path: Path) -> str:
    db = str(tmp_path / "fixture.sqlite")

    async def go() -> None:
        st = Store(db)
        await st.init()
        await st.aclose()

    asyncio.run(go())
    con = sqlite3.connect(db)
    demo_cols = "link_id, venue, symbol, side, setup, timeframe, signal_ts, entry, stop, target, qty, leverage, risk_usd, comment, status"
    for i in range(31):
        o = V9 + i * H
        con.execute(
            f"INSERT INTO demo_trade ({demo_cols}, opened_ts, closed_ts, r_multiple, version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"s3-{i}",
                "bybit-demo",
                "X/USDT:USDT",
                "long",
                "S3",
                "4h",
                o - 8 * H,
                1,
                0.9,
                1.2,
                1,
                5,
                100,
                "c",
                "closed",
                o,
                o + H,
                -0.05,
                "v3",
            ),
        )
    for p in (_pos("Y", closed=T + 10 * DAY),):
        con.execute(
            "INSERT INTO cp_position (trade_id, strategy, symbol, status, opened_ts, closed_ts, slot_notional, state, trade, exit_reason) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                p["trade_id"],
                "A",
                p["symbol"],
                p["status"],
                p["opened_ts"],
                p["closed_ts"],
                2000.0,
                json.dumps(p["state"]),
                json.dumps(p["trade"]),
                "signal",
            ),
        )
    for c in _cycles(35):
        con.execute(
            "INSERT INTO cp_cycle (strategy, cycle_ts, status, finished_ms, payload) VALUES ('A', ?, 'done', ?, ?)",
            (c["cycle_ts"], c["cycle_ts"] + 60_000, json.dumps(c["payload"])),
        )
    con.commit()
    con.close()
    return db


def test_script_loads_exec_audit_signals_for_the_planned_units_note(tmp_path):
    db = _db(tmp_path)
    assert script.load_inputs(db, NOW)["demo_signals"] == []  # the table exists, no rows
    con = sqlite3.connect(db)
    sig = {"setup": "S3", "side": "long", "timeframe": "4h", "signal_ts": V9 - 8 * H, "entry": 1.0, "stop": 0.9}
    row = (V9 - 4 * H, "bybit-demo", "signal", "s3-0", "X/USDT:USDT", "S3", json.dumps({"signal": sig, "proposal": {}}))
    con.execute("INSERT INTO exec_audit (ts, venue, kind, link_id, symbol, setup, payload) VALUES (?,?,?,?,?,?,?)", row)
    con.execute("INSERT INTO exec_audit (ts, venue, kind, link_id, symbol, setup, payload) VALUES (?,?,?,?,?,?,?)", (NOW + 1, *row[1:]))
    con.commit()
    con.close()
    inp = script.load_inputs(db, NOW)
    assert len(inp["demo_signals"]) == 1  # the row after NOW is not read
    text = cp.render(cp.build(inp, NOW))
    assert "зіставлено з сигналом 1 з 31" in text  # s3-0 filled at the planned entry: k 1


def test_script_without_exec_audit_table_says_the_planned_units_were_not_read(tmp_path):
    """Review 23.12, remark 1: a database without ``exec_audit`` gives ``demo_signals`` None and the note says so."""
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    con.execute("DROP TRIGGER IF EXISTS exec_audit_no_delete")
    con.execute("DROP TABLE exec_audit")
    con.commit()
    con.close()
    inp = script.load_inputs(db, NOW)
    assert inp["demo_signals"] is None
    text = cp.render(cp.build(inp, NOW))
    assert "exec_audit не прочитано" in text and "зіставлено з сигналом" not in text


def test_script_reads_the_fixture_read_only_and_writes_out(tmp_path):
    db = _db(tmp_path)
    before = Path(db).read_bytes()
    with pytest.raises(sqlite3.OperationalError):  # the loader's connection cannot write
        script.connect_ro(db).execute("DELETE FROM demo_trade")
    out = tmp_path / "rep" / "checkpoint.md"
    assert script.main(["--db", db, "--date", "2026-11-02", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert Path(db).read_bytes() == before  # nothing written to the DB
    assert "Демо S3 v3 (4h + 1d) | 31 | -0.050 |" in text and "узгоджується" in text
    for name in ("Демо S40", "Папір carry A (cc-paper)", "Папір carry B (pp-paper)", "A v2", "Polymarket v1", "v2-g", "Кондор"):
        assert name in text
    assert "(д) пройдено" in text  # 35 cycles on time
    assert "T0 ще не зафіксовано" in text  # 2026-11-02 is before the condor T0: its table is not read


def test_script_does_not_touch_the_condor_table_before_t0(tmp_path, monkeypatch):
    import condor_forward_costs as cfc

    def boom(*a, **kw):
        raise AssertionError("option_leg_snapshot read before T0")

    monkeypatch.setattr(cfc, "detect_t0", boom)
    monkeypatch.setattr(cfc, "load_rows", boom)
    db = _db(tmp_path)
    assert script.main(["--db", db, "--date", "2026-11-02"]) == 0
    calls = []
    monkeypatch.setattr(cfc, "detect_t0", lambda path, now: date(2026, 11, 6))
    monkeypatch.setattr(cfc, "load_rows", lambda path, fridays, *, with_hold: calls.append((list(fridays), with_hold)) or [])
    inp = script.load_inputs(db, cp._ms(2026, 11, 20, 12))  # after T0, before part (a) may be decided
    assert inp["condor_t0"] == date(2026, 11, 6) and calls == [([date(2026, 11, 6), date(2026, 11, 13), date(2026, 11, 20)], False)]


def test_script_loads_the_skip_reason_of_cycles(tmp_path):
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    for k, why in ((35, "missed: engine did not run in time"), (36, None)):
        con.execute(
            "INSERT INTO cp_cycle (strategy, cycle_ts, status, reason, payload) VALUES ('A', ?, 'skipped', ?, '{}')", (T + k * 8 * H, why)
        )
    con.commit()
    con.close()
    cycles = script.load_inputs(db, NOW)["carry"]["A"]["cycles"]
    assert [c["reason"] for c in cycles if c["status"] == "skipped"] == ["missed: engine did not run in time", None]
    text = cp.render(cp.build(script.load_inputs(db, NOW), NOW))
    assert "пропущених циклів 2, з них без причини в журналі 1" in text


def test_script_shows_assistant_paper_counters_without_pnl(tmp_path):
    db = _db(tmp_path)
    empty = cp.render(cp.build(script.load_inputs(db, NOW), NOW))  # the table exists, no rows, no state file
    assert "Папір assistant_paper" in empty and "- угод методу: 0" in empty and "файлу стану завдання немає" in empty
    con = sqlite3.connect(db)
    cols = (
        "opened_ts, currency, structure, expiry_ts, spot, forward, t_years, legs, premium_per_btc, entry_fees_per_btc, "
        "max_loss_per_btc, risk_basis, size_btc, deposit_usd, risk_pct, risk_usd, within_risk, status, source, trigger, pnl_usd"
    )
    for r in REC:
        con.execute(
            f"INSERT INTO rec_paper ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["opened_ts"], "BTC", "long_straddle", r["expiry_ts"], 1, 1, 0.1, "[]", 1, 0, 1, "max_loss", 0.1, 1e4, 1, 100, 1)
            + (r["status"], r["source"], r["trigger"], 12345.678),
        )
    con.commit()
    con.close()
    state = {"date": "2026-11-02", "asof_utc": "2026-11-02T09:05:00Z", "state": "changed", "action": "hold", "rv30": 0.4321}
    (tmp_path / "assistant").mkdir()
    (tmp_path / "assistant" / "paper_state.json").write_text(json.dumps(state), encoding="utf-8")
    before = Path(db).read_bytes()
    inp = script.load_inputs(db, NOW)
    assert all("pnl_usd" not in r for r in inp["rec_paper"]) and inp["paper_state"]["state"] == "changed"
    text = cp.render(cp.build(inp, NOW))
    assert Path(db).read_bytes() == before
    assert "| Папір assistant_paper (опціонні рекомендації методу) | 3 | — | — | лише лічильники |" in text
    assert "- угод методу: 3" in text and "2026-11-02, changed / hold, 3 год тому" in text
    assert "12345" not in text and "0.4321" not in text  # no P&L, nothing beyond the whitelisted state keys


CARD = "# IDEA-x\n\nСтатус: {}\n\n## Форвард\n- **Теги:** `idea:{}`, `setup:S45`; шаблон `idea:<slug>`.\n"


def test_forward_cards_take_the_first_status_line_and_every_idea_tag():
    texts = {
        "IDEA-20261028-hl-oi-cap-state-forward.md": CARD.format("forward (2026-10-28, критик)", "hl-oi-cap"),
        "IDEA-20261101-done.md": CARD.format("rejected", "done") + "\nСтатус: forward\n",  # a later status line is history
        "IDEA-20261015-touch.md": CARD.format("forward — було inconclusive", "touch"),
        "notes.md": CARD.format("forward", "notes"),  # not a card file
    }
    cards = cp.forward_cards(texts)
    assert [c["slug"] for c in cards] == ["hl-oi-cap-state-forward", "touch"]
    assert cards[0]["tags"] == {"idea:hl-oi-cap-state-forward", "idea:hl-oi-cap"}  # the registered short tag and the slug
    assert cards[1]["tags"] == {"idea:touch"}


def _plan(i: int, tags, *, verdict="enter", status="open", created=NOW // 1000 - 3600, resolved=None, **kw):
    return {"id": i, "created_ts": created, "resolved_ts": resolved, "verdict": verdict, "status": status, "tags": tags} | kw


def test_idea_plans_counters_per_card_without_r():
    cards = [{"slug": "a-card", "tags": frozenset({"idea:a-card", "idea:a"})}, {"slug": "b-card", "tags": frozenset({"idea:b-card"})}]
    now_s = NOW // 1000
    plans = [
        _plan(1, ["idea:a"], status="resolved", resolved=now_s - 60, r_result=7.777),
        _plan(2, ["idea:a-card", "idea:b-card"], verdict="wait"),  # two cards: once in the total
        _plan(3, ["idea:a"], status="resolved", resolved=now_s + 60),  # resolved after the report moment: not «оцінено»
        _plan(4, ["idea:a"], created=now_s + 60),  # created after the report moment: not counted
        _plan(5, ["idea:typo"]),  # an idea tag of no forward card
        _plan(6, ["src:demo-shadow"]),
    ]
    r = cp.idea_plans_forward(cards, plans, NOW)
    assert (r["key"], r["n"], r["verdict"], r["metric"], r["band"]) == ("ideas:plans", 3, cp.COUNTS_ONLY, None, None)
    assert r["counters"] == {
        "a-card": "планів 3, «входити» 2, оцінено 1",
        "b-card": "планів 1, «входити» 0, оцінено 0",
        "планів з тегом idea: без картки forward": 1,
    }
    assert any("≈ 30 планів «входити»" in x and "2 — не набрано" in x for x in r["notes"])
    text = cp.render({"now_ms": NOW, "forwards": [r], "notes": []})
    assert "| Картки forward: плани за тегами idea: | 3 | — | — | лише лічильники |" in text and "7.777" not in text
    empty = cp.idea_plans_forward(cards, [], NOW)
    assert empty["n"] == 0 and empty["counters"]["b-card"] == "планів 0, «входити» 0, оцінено 0"  # named even without plans
    assert any("не знайдено" in x for x in cp.idea_plans_forward([], plans, NOW)["notes"])


def test_script_lists_every_forward_card_of_the_repo(tmp_path):
    """Every card with ``Статус: forward`` in docs/ideas gets a line, with the tag it registered (if shorter)."""
    cards = {c["slug"]: c["tags"] for c in script.load_idea_cards()}
    on_disk = [
        p.name
        for p in script.IDEAS.glob("IDEA-*.md")
        if p.read_text(encoding="utf-8").split("Статус:", 1)[-1].lstrip().startswith("forward")
    ]
    assert len(cards) == len(on_disk) >= 20
    assert "hl-oi-cap-state-forward" not in cards  # rejected on 20.11 (gates G1/G2)
    assert "idea:hl-liq-magnet" in cards["hl-whale-liquidation-magnet"]
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    cols = "created_ts, exchange, symbol, instrument, side, entry_type, entry, stop, target, expires_ts, verdict, tags, status, r_result"
    con.execute(
        f"INSERT INTO trade_plan ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            NOW // 1000 - 3600,
            "bybit",
            "X/USDT:USDT",
            "perp",
            "short",
            "market",
            1,
            1.1,
            0.9,
            NOW // 1000,
            "enter",
            '["idea:hl-oi-cap"]',
            "resolved",
            9.876,
        ),
    )
    con.commit()
    con.close()
    inp = script.load_inputs(db, NOW)
    assert inp["plans"] and all("r_result" not in p for p in inp["plans"])
    text = cp.render(cp.build(inp, NOW))
    assert "- hl-oi-cap-state-forward:" not in text  # the card is rejected: no longer listed among forwards
    assert "- pm-weather-forecast-vs-price: планів 0" in text and "9.876" not in text


BYBIT, CG, OI = "bybit-deribit-daily-option-dislocation-forward", "coingecko-trending-attention-fade-forward", "hl-oi-cap-state-forward"


def test_journal_row_counts_observations_and_lists_forwards_without_collection():
    """Item 312: the cards' own journals by counters only; no journal and no plan, an empty, absent or silent journal
    = «форвард без збору»; a failed query is named, not counted as empty."""
    now_s = NOW // 1000
    slugs = (
        BYBIT,
        CG,
        OI,
        "polymarket-vs-options-forward",
        "forward-paper-carry",
        "eth-exit-queue-forward",
        "alt-etp-launch-sell-the-news",
    )
    cards = [{"slug": s, "tags": frozenset({f"idea:{s}"})} for s in slugs]
    first = cp._ms(2026, 10, 23, 3) // 1000
    journals = {
        BYBIT: {"n": 412, "first": first, "last": now_s - 3600},
        CG: {"n": 60, "first": first, "last": now_s - 3 * 86_400},  # silent for three days
        OI: {"absent": True},
        "polymarket-vs-options-forward": {"n": 0, "first": None, "last": None},
        "forward-paper-carry": {"error": "OperationalError"},
    }
    plans = [
        _plan(1, ["idea:alt-etp-launch-sell-the-news"], r_result=7.777),
        _plan(2, ["idea:eth-exit-queue-forward"], created=now_s + 60),  # after the report moment: not counted
    ]
    r = script.journal_row(cards, journals, plans, NOW)
    assert (r["key"], r["n"], r["verdict"], r["metric"], r["band"]) == ("ideas:journals", 2, cp.COUNTS_ONLY, None, None)
    c = r["counters"]
    assert c[BYBIT].startswith("журнал option_xvenue_snapshot: годинних знімків BTC 412, з 2026-10-23 03:00 до 2026-11-02 11:00 UTC")
    assert c[BYBIT].endswith("вердикт: кілл не раніше 2026-11-22, остаточний не раніше 2027-01-21")  # first + 30 / + 90 days
    assert c["polymarket-vs-options-forward"].startswith("журнал pm_gap_snapshot: годинних знімків від T0 0;")
    assert c["forward-paper-carry"].startswith("журнал cp_cycle: запит до cp_cycle: OperationalError")
    assert c[OI].startswith("журналу hl_oi_cap_snapshot у цій БД нема")
    assert c["форвард без збору (4)"] == (
        f"{CG} (останній запис coingecko_trending 2026-10-30 12:00 UTC); {OI} (журналу hl_oi_cap_snapshot у БД нема); "
        "polymarket-vs-options-forward (журнал pm_gap_snapshot порожній); eth-exit-queue-forward (журналу колектора нема, планів idea: 0)"
    )
    assert "alt-etp-launch-sell-the-news" not in str(c)  # no journal of its own, but a plan: collecting, shown by the plan row
    text = cp.render({"now_ms": NOW, "forwards": [r], "notes": []})
    assert "| Картки forward: власні журнали | 2 | — | — | лише лічильники |" in text and "7.777" not in text
    unread = script.journal_row(cards, None, [], NOW)["counters"]  # the DB could not be read
    assert unread[BYBIT].startswith("журнал option_xvenue_snapshot: БД не прочитано") and unread["форвард без збору (2)"]
    with_plan = script.journal_row(cards[:2], journals, [_plan(3, [f"idea:{CG}"])], NOW)  # a silent journal, but a plan
    assert with_plan["n"] == 2 and not any(k.startswith("форвард без збору") for k in with_plan["counters"])
    assert any("не знайдено" in x for x in script.journal_row([], {}, [], NOW)["notes"])


def test_every_card_journal_belongs_to_a_card_of_the_repo():
    for slug, j in script.CARD_JOURNALS.items():
        assert list(script.IDEAS.glob(f"IDEA-*-{slug}.md")), slug
        assert j.sql.count("?") == 2 and j.sql.startswith("SELECT COUNT("), slug  # counters only, since T0 up to the report moment
        for p in (*j.also, *([j.full] if j.full else [])):
            assert p.sql.count("?") == 2 and p.sql.startswith("SELECT COUNT("), (slug, p.table)


def test_script_counts_card_journals_read_only(tmp_path, monkeypatch, capsys):
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    base = cp._ms(2026, 11, 1, 10) // 1000
    cols = "ts, currency, expiry_ts, tau_hours, strike, opt, b_bid, mode"
    rows = [(base + h * 3600, "BTC", base + 86_400, 10.0, k, "C", 0.4321, "hourly") for h in range(3) for k in (100_000.0, 101_000.0)]
    rows += [(base, "ETH", base + 86_400, 10.0, 4000.0, "C", 0.4321, "hourly")]  # ETH: descriptive, not counted
    rows += [(base + 60, "BTC", base + 86_400, 10.0, 100_000.0, "C", 0.4321, "minute")]  # minute mode: not the hourly sample
    rows += [(NOW // 1000 + 3600, "BTC", NOW // 1000 + 86_400, 10.0, 100_000.0, "C", 0.4321, "hourly")]  # after the report moment
    con.executemany(f"INSERT INTO option_xvenue_snapshot ({cols}) VALUES (?,?,?,?,?,?,?,?)", rows)
    con.executemany(
        "INSERT INTO coingecko_trending (ts, rank, coin_id, price_usd, fetched_ts) VALUES (?,?,?,?,?)",
        [(cp._ms(2026, 11, 1, 20) // 1000 + h * 3600, k, f"c{k}", 0.4321, 0) for h in range(2) for k in (1, 2)],
    )
    con.commit()
    con.close()
    before = Path(db).read_bytes()
    monkeypatch.setattr(script, "time", type("Clock", (), {"time": staticmethod(lambda: NOW / 1000)}))
    assert script.main(["--db", db]) == 0
    text = capsys.readouterr().out
    assert Path(db).read_bytes() == before  # read-only
    # hourly BTC snapshots up to the report moment only: ETH, minute rows and later rows are not counted
    assert script.load_inputs(db, NOW)["journals"][BYBIT] == {"n": 3, "first": base, "last": base + 2 * 3600}
    assert f"- {BYBIT}:" not in text  # rejected on 25.11: no longer a forward card
    assert f"- {CG}: журнал coingecko_trending: годинних знімків trending 2, з 2026-11-01 20:00 до 2026-11-01 21:00 UTC;" in text
    assert "вердикт: крок 1 (тест) ≈ 2027-01-30" in text  # 01.11 + 90 days
    # the fixture's 35 carry cycles stopped on 2026-10-29 08:00: silent for days, so «без збору» like the empty journals
    idle = next(ln for ln in text.splitlines() if ln.startswith("- форвард без збору ("))
    assert "forward-paper-carry (останній запис cp_cycle зі статусом done 2026-10-29 08:00 UTC)" in idle
    assert OI not in idle  # rejected on 20.11: no longer a forward card
    assert BYBIT not in idle and CG not in idle and "4321" not in text  # no price of a journal is read
    assert "| Картки forward: власні журнали | 1 |" in text


def _carry_journal(tmp_path, statuses):
    """The fixture DB with ``cp_cycle`` replaced by one cycle every 8 h, the last one 8 h before the report moment."""
    tmp_path.mkdir()
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM cp_cycle")
    t0 = NOW - len(statuses) * 8 * H
    for k, (strat, status) in enumerate(statuses):
        con.execute("INSERT INTO cp_cycle (strategy, cycle_ts, status, payload) VALUES (?, ?, ?, '{}')", (strat, t0 + k * 8 * H, status))
    con.commit()
    con.close()
    return script.load_inputs(db, NOW)


def test_carry_journal_counts_only_done_cycles(tmp_path):
    """Item 313: a carry journal of failed / skipped cycles alone collects nothing; a mixed one counts done apart."""
    card = [{"slug": "forward-paper-carry", "tags": frozenset({"idea:forward-paper-carry"})}]
    bad = _carry_journal(tmp_path / "bad", [("A", "failed"), ("B", "skipped"), ("A", "failed"), ("B", "failed")])
    assert bad["journals"]["forward-paper-carry"] == {"n": 0, "first": None, "last": None, "all": 4}
    r = script.journal_row(card, bad["journals"], [], NOW)
    assert r["n"] == 0  # fresh failures do not make it «collecting»
    assert r["counters"]["forward-paper-carry"].startswith(
        "журнал cp_cycle: циклів A і B зі статусом done 0 (усіх записів 4, жодного зарахованого);"
    )
    assert r["counters"]["форвард без збору (1)"] == "forward-paper-carry (у журналі cp_cycle циклів A і B зі статусом done 0 з 4 записів)"
    # mixed: 3 done of 5; the last row (skipped, 8 h ago) is not the freshness, the last done (16 h ago) is
    mixed = _carry_journal(tmp_path / "mixed", [("A", "done"), ("B", "failed"), ("A", "done"), ("B", "done"), ("A", "skipped")])
    got = mixed["journals"]["forward-paper-carry"]
    assert (got["n"], got["all"], got["last"]) == (3, 5, (NOW - 2 * 8 * H) // 1000)
    r = script.journal_row(card, mixed["journals"], [], NOW)
    assert r["n"] == 1 and not any(k.startswith("форвард без збору") for k in r["counters"])
    assert r["counters"]["forward-paper-carry"].startswith("журнал cp_cycle: циклів A і B зі статусом done 3 (усіх записів 5), з ")
    # the only done cycle 80 h ago: silent even with fresh failures after it
    stale = _carry_journal(tmp_path / "stale", [("A", "done")] + [("A", "failed")] * 9)
    idle = script.journal_row(card, stale["journals"], [], NOW)["counters"]["форвард без збору (1)"]
    assert idle.startswith("forward-paper-carry (останній запис cp_cycle зі статусом done ")


def test_trader_positions_journal_is_labelled_as_a_change_log():
    unit = script.CARD_JOURNALS["hl-whale-liquidation-magnet"].unit
    # rows exist only at runs with a change, or (from 25.11) a Hyperliquid position >= $2.5M: runs with rows, not hours
    assert unit.startswith("запусків із рядками позицій HL") and "годинн" not in unit


TOUCH, HLP = "polymarket-touch-ladder-event-days", "hlp-inventory-crowding"
STRAT_A = "0x010461c14e146ac35fe42271bdc1134ee31c703a"  # an HLP child vault


def _journal_rows(db: str, table: str, cols: str, rows) -> None:
    con = sqlite3.connect(db)
    con.executemany(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(cols.split(',')))})", rows)
    con.commit()
    con.close()


def test_touch_ladder_journal_counts_btc_touch_snapshots_and_names_the_deviation(tmp_path):
    """Item 472: the touch-ladder card collects through pm_gap_snapshot (kind 'touch', BTC, the daily ladder); the
    report counts its snapshots and names the deviation from the registration (5–10 min earlier, top of book only)."""
    db = _db(tmp_path)
    base, d = NOW // 1000 - 5 * 3600, 86_400
    w0 = base - 7 * 3600  # 00:00 ET of the daily window
    cols = "ts, market_id, asset, kind, direction, strike, end_ts, window_start, hours_to_end, yes_bid"
    rows = [(base + h * 3600, f"m{k}", "BTC", "touch", "up", 1e5 + k, w0 + d, w0, 5.0, 0.4321) for h in range(3) for k in (1, 2)]
    rows += [(base + 3 * 3600, "e1", "ETH", "touch", "up", 4000.0, w0 + d, w0, 5.0, 0.4321)]  # ETH: not the card's ladder
    rows += [(base + 4 * 3600, "a1", "BTC", "above", "above", 1e5, w0 + d, None, 5.0, 0.4321)]  # not a touch market
    rows += [(base + 4 * 3600, "w1", "BTC", "touch", "up", 1e5, w0 + 7 * d, w0, 5.0, 0.4321)]  # weekly ladder: not the card's
    rows += [(NOW // 1000 + 3600, "m1", "BTC", "touch", "up", 1e5, w0 + d, w0, 5.0, 0.4321)]  # after the report moment
    _journal_rows(db, "pm_gap_snapshot", cols, rows)
    inp = script.load_inputs(db, NOW)
    assert inp["journals"][TOUCH] == {"n": 3, "first": base, "last": base + 2 * 3600}
    card = [{"slug": TOUCH, "tags": frozenset({f"idea:{TOUCH}"})}]
    r = script.journal_row(card, inp["journals"], [], NOW)
    c = r["counters"][TOUCH]
    assert r["n"] == 1 and not any(k.startswith("форвард без збору") for k in r["counters"])
    assert c.startswith("журнал pm_gap_snapshot: знімків (запусків колектора, ≈ щогодини) денних драбин BTC на дотик (kind = 'touch') 3,")
    assert "відхилення від реєстрації" in c and ":20–:25" in c and "на 5–10 хв раніше" in c and "00:30 і 07:30 ET" in c
    assert "лише верх книги" in c and "4321" not in c  # no price is read


OI_DEFAULT = [cp._ms(2026, 11, 1, 12) // 1000 + h * 3600 for h in range(4)]


def _hlp_db(tmp_path: Path, runs: list[tuple[int, list[int]]], top: list[int], oi: list[int] = OI_DEFAULT) -> str:
    """Fixture DB: ``top`` = runs where an HLP child vault was in the top list (venue 'hyperliquid'), ``runs`` = runs of
    the HLP record (ts, ok flag of each polled vault: the first len(flags) of HLP_VAULTS), ``oi`` = OI snapshot times,
    plus an unrelated whale."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = _db(tmp_path)
    pos = "ts, venue, account, market, side, size, value_usd"
    _journal_rows(db, "trader_positions", pos, [(t, "hyperliquid", STRAT_A, "BTC", "long", 1.0, 4321.0) for t in top])
    _journal_rows(db, "trader_positions", pos, [(t, "hyperliquid", "0x" + "1" * 40, "BTC", "long", 1.0, 1.0) for t in top])
    for t, oks in runs:
        polled = list(zip(script.HLP_VAULTS, oks, strict=False))  # the first len(oks) vaults
        _journal_rows(db, "trader_polls", "venue, ts, account, ok", [("hyperliquid_hlp", t, v, ok) for v, ok in polled])
        good = [(t, "hyperliquid_hlp", v, "ETH", "short", 2.0, 4321.0) for v, ok in polled if ok]
        _journal_rows(db, "trader_positions", pos, good)
    oi_rows = [(t, "BTC", 0, 4321.0, 0) for t in oi]
    _journal_rows(db, "hl_oi_cap_snapshot", "ts, coin, at_cap, oi_usd, fetched_ts", oi_rows)
    return db


HLP_CARD = [{"slug": HLP, "tags": frozenset({f"idea:{HLP}"})}]
NOW_S = NOW // 1000
TOP = [NOW_S - 30 * 3600, NOW_S - 20 * 3600, NOW_S - 10 * 3600]


def _hlp(tmp_path: Path, runs: list[tuple[int, list[int]]], *, oi: list[int] = OI_DEFAULT, top: list[int] = TOP, now: int = NOW):
    """(journal counters, row) of the HLP card on a fixture DB."""
    got = script.load_inputs(_hlp_db(tmp_path, runs, top, oi), now)["journals"][HLP]
    return got, script.journal_row(HLP_CARD, {HLP: got}, [], now)


def test_hlp_journal_is_partial_until_every_vault_is_recorded(tmp_path):
    """Item 472: the HLP card collects through trader_positions (+ hl_oi_cap_snapshot); «частково» until a run in which
    every vault answered (trader_polls, venue hyperliquid_hlp) is fresh, and the days before it stay partial."""
    got, r = _hlp(tmp_path / "a", [])
    empty = dict.fromkeys(("n", "gaps", "longest", "runs", "fewest", "most"), 0) | {"first": None, "last": None}
    assert got["n"] == 3 and got["full"] == empty
    c = r["counters"][HLP]
    assert r["n"] == 1 and not any(k.startswith("форвард без збору") for k in r["counters"])  # collecting, partially
    assert c.startswith("частково — журнал trader_positions: запусків із рядками позицій сховищ HLP")
    assert "топ-100 за pnl_all" in c and "повного запису (trader_polls:" in c and "у БД ще нема" in c
    assert "hl_oi_cap_snapshot: годинних знімків OI / funding 4, з 2026-11-01 12:00 до 2026-11-01 15:00 UTC" in c
    assert c.endswith("вердикт: дату не визначено, доки нема повного запису") and "4321" not in c
    assert "з них частково 1" in r["metric_name"]
    # two complete hourly runs, the last one an hour before the report: the complete record, no gaps
    got, r = _hlp(tmp_path / "b", [(NOW_S - 2 * 3600, [1] * 8), (NOW_S - 3600, [1] * 8)])
    two = {"n": 2, "first": NOW_S - 2 * 3600, "last": NOW_S - 3600, "gaps": 0, "longest": 3600, "runs": 2, "fewest": 8, "most": 8}
    assert got["full"] == two
    c = r["counters"][HLP]
    assert c.startswith("повний запис з 2026-11-02 10:00 UTC — журнал trader_positions:")
    assert "ok = 1) 2 з 2 запусків, з 2026-11-02 10:00 до 2026-11-02 11:00 UTC, опитано сховищ за запуск 8–8;" in c
    assert "розривів" not in c and "бракує" not in c
    assert "до 2026-11-02 10:00 UTC — частково: лише сховища HLP" in c  # the days before stay partial
    assert c.endswith("вердикт: ≥ 180 діб повного запису: не раніше 2027-05-01") and "частково" not in r["metric_name"]
    # the complete record stopped three days before the report, the top-list rows go on: partial again
    later = NOW + 3 * DAY
    _, r = _hlp(tmp_path / "c", [(NOW_S - 2 * 3600, [1] * 8)], top=[*TOP, later // 1000 - 3600], now=later)
    assert r["counters"][HLP].startswith("частково — ") and "повний запис зупинився (trader_polls:" in r["counters"][HLP]


def test_hlp_a_run_with_a_failed_vault_is_a_gap_not_a_complete_run(tmp_path):
    """Review 472, remark 8: a run in which one vault did not answer is not complete; the hour it stood for is a gap."""
    runs = [(NOW_S - 3 * 3600, [1] * 8), (NOW_S - 2 * 3600, [1] * 7 + [0]), (NOW_S - 3600, [1] * 8)]
    got, r = _hlp(tmp_path, runs)
    assert (got["full"]["n"], got["full"]["runs"], got["full"]["gaps"]) == (2, 3, 1)
    c = r["counters"][HLP]
    assert c.startswith("повний запис з 2026-11-02 09:00 UTC (з пропусками) — ")
    assert "2 з 3 запусків" in c and "розривів між повними запусками понад 90 хв (з хвостом до моменту звіту) 1, найдовший 2.0 год" in c


def test_hlp_extra_runs_after_a_restart_do_not_hide_a_missed_hour(tmp_path):
    """Review 472, blocker 1: runs at 0:00, 0:10 (restart) and 2:00, hour 1 missed — 3 runs over 3 hours, still a gap."""
    t0 = NOW_S - 3 * 3600
    got, r = _hlp(tmp_path, [(t0, [1] * 8), (t0 + 600, [1] * 8), (t0 + 2 * 3600, [1] * 8)])
    assert (got["full"]["n"], got["full"]["gaps"], got["full"]["longest"]) == (3, 1, 6600)
    assert r["counters"][HLP].startswith("повний запис з 2026-11-02 09:00 UTC (з пропусками) — ")
    assert "найдовший 1.8 год" in r["counters"][HLP]


def test_hlp_only_the_parent_answering_is_never_a_complete_record(tmp_path):
    """Review 472, blocker 2: every run the 7 child vaults fail — no complete run, no verdict date."""
    got, r = _hlp(tmp_path, [(NOW_S - h * 3600, [1] + [0] * 7) for h in range(5)])
    assert got["full"]["n"] == 0 and got["full"]["runs"] == 5
    c = r["counters"][HLP]
    assert c.startswith("частково — ") and "повний запис з" not in c
    assert "0 з 5 запусків (опитано сховищ за запуск 8–8)" in c and c.endswith("вердикт: дату не визначено, доки нема повного запису")
    assert "з них частково 1" in r["metric_name"]


def test_hlp_one_complete_run_then_total_failure_is_a_gap_up_to_the_report(tmp_path):
    """Review 472, blocker 2: one complete run, then 40 h in which no vault answers: the tail is a gap of 40 h."""
    t0 = NOW_S - 40 * 3600
    got, r = _hlp(tmp_path, [(t0, [1] * 8)] + [(t0 + h * 3600, [0] * 8) for h in range(1, 41)])
    assert (got["full"]["n"], got["full"]["runs"], got["full"]["gaps"]) == (1, 41, 0)  # the tail is added by the text
    c = r["counters"][HLP]
    assert "(з пропусками)" in c and "1 з 41 запусків" in c and "(з хвостом до моменту звіту) 1, найдовший 40.0 год" in c
    _, r = _hlp(tmp_path / "late", [(t0, [1] * 8)] + [(t0 + h * 3600, [0] * 8) for h in range(1, 41)], now=NOW + 9 * H)
    assert r["counters"][HLP].startswith("частково — ") and "повний запис зупинився" in r["counters"][HLP]  # > 2 days


def test_hlp_a_run_polling_fewer_vaults_than_registered_is_not_complete(tmp_path):
    """Review 472, blocker 2: a run that intends to poll one vault only (a stale or cut list) is not complete, however
    many such runs succeed; the report names how many vaults the runs polled."""
    got, r = _hlp(tmp_path, [(NOW_S - h * 3600, [1]) for h in range(5)])
    assert got["full"]["n"] == 0 and (got["full"]["fewest"], got["full"]["most"]) == (1, 1)
    c = r["counters"][HLP]
    assert c.startswith("частково — ") and "0 з 5 запусків (опитано сховищ за запуск 1–1)" in c


def test_hlp_without_fresh_oi_is_partial(tmp_path):
    """Review 472, blocker 2: the registration needs OI and funding too; an empty or stale hl_oi_cap_snapshot = partial."""
    runs = [(NOW_S - 2 * 3600, [1] * 8), (NOW_S - 3600, [1] * 8)]
    for name, oi in (("empty", []), ("stale", [NOW_S - 3 * 86_400])):
        _, r = _hlp(tmp_path / name, runs, oi=oi)
        c = r["counters"][HLP]
        assert c.startswith("частково — журнал trader_positions:"), name
        assert "для повного запису бракує свіжого hl_oi_cap_snapshot (лічильники далі)" in c, name
        assert c.endswith("не раніше 2027-05-01") and "з них частково 1" in r["metric_name"], name


def test_hlp_fresh_complete_record_keeps_the_card_collecting(tmp_path):
    """Review 472, remark 7: unchanged vault positions under $2.5M write no trader_positions row; a fresh complete
    record still counts as collecting."""
    old = NOW_S - 5 * 86_400
    got = {
        "n": 1, "first": old, "last": old,
        "full": {"n": 2, "first": NOW_S - 2 * 3600, "last": NOW_S - 3600, "gaps": 0, "longest": 3600, "runs": 2, "fewest": 8, "most": 8},
        "also": [{"n": 4, "first": OI_DEFAULT[0], "last": OI_DEFAULT[-1]}],
    }  # fmt: skip
    r = script.journal_row(HLP_CARD, {HLP: got}, [], NOW)
    assert r["n"] == 1 and not any(k.startswith("форвард без збору") for k in r["counters"])
    assert r["counters"][HLP].startswith("повний запис з 2026-11-02 10:00 UTC — ")


def test_hlp_journal_without_its_tables_does_not_crash(tmp_path):
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    for t in ("trader_polls", "hl_oi_cap_snapshot"):
        con.execute(f"DROP TABLE {t}")
    con.execute(
        "INSERT INTO trader_positions (ts, venue, account, market, side) VALUES (?, 'hyperliquid', ?, 'BTC', 'long')",
        (NOW // 1000 - 60, STRAT_A),
    )
    con.commit()
    con.close()
    got = script.load_inputs(db, NOW)["journals"][HLP]
    assert got["full"] == {"absent": True} and got["also"] == [{"absent": True}]
    c = script.journal_row([{"slug": HLP, "tags": frozenset()}], {HLP: got}, [], NOW)["counters"][HLP]
    assert c.startswith("частково — ") and "таблиці trader_polls у цій БД нема" in c and "hl_oi_cap_snapshot: таблиці в цій БД нема" in c
    unread = script.journal_row([{"slug": HLP, "tags": frozenset()}], {HLP: {"n": 1, "first": 1, "last": NOW // 1000}}, [], NOW)
    assert "повного запису (trader_polls: " in unread["counters"][HLP] and "не прочитано" in unread["counters"][HLP]


CPI = "pm-cpi-brackets-vs-nowcast-forward"
CPI_CARD = [{"slug": CPI, "tags": frozenset({f"idea:{CPI}"})}]
CPI_UNIT = "днів complete / stale з книгами в парі (books_paired = 1) і nowcast YoY не старшим за 4 дні"
CPI_WE = "з них stale у суботу / неділю (Cleveland у вихідні файлів не оновлює)"
CPI_WD = "з них stale у будній день (свято США, Cleveland не оновив файл або наш повторний запит не вдався)"
CPI_OLD = "не зараховано: complete / stale, але остання точка YoY nowcast старша за 4 дні від дня рядка"
CPI_PARTIAL = "не зараховано (partial чи books_paired ≠ 1: файлу nowcast нема чи він не читається, не всі серії Gamma перелічено"
CPI_MISSING = "днів UTC без жодного рядка від першого запису до останнього дня, чия джоба закрилася (21:00 UTC)"
CPI_DAY0 = cp._ms(2026, 11, 2) // 1000  # the report day (NOW = 2026-11-02 12:00 UTC, a Monday)
CpiRow = tuple  # (days before the report day, status, books_paired, late[, nowcast lag in days or None[, YoY or None]])


def _cpi_row(r: CpiRow) -> dict:
    """One fixture row: written 15:30-16:10 UTC of its day; its last YoY nowcast point ``lag`` days before the day
    (default 0, None = no point), a nowcast value and a book price that must never reach the report."""
    k, st, paired, late, *rest = r
    lag, yoy = rest[0] if rest else 0, rest[1] if len(rest) > 1 else 43.21
    ts = CPI_DAY0 - k * 86_400
    return {
        "day": _utc_day(ts), "created_ts": ts + 15 * 3600 + 1800, "updated_ts": ts + 16 * 3600 + 600, "status": st,
        "books_paired": paired, "late": late, "yoy_headline_pct": yoy, "target": "2026-11", "cf_year_sha": "a",
        "cf_last_day_year": None if lag is None else _utc_day(ts - lag * 86_400),
        "books": '{"brackets": [{"bid": 0.4321, "ask": 0.4322}]}',
    }  # fmt: skip


def _cpi(tmp_path: Path, rows: list[CpiRow], *, drop: bool = False, now: int = NOW):
    """(journal counters, row, report text) of the CPI card on a fixture DB built by the real migrations (rows by
    :func:`_cpi_row`)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = _db(tmp_path)
    data = [_cpi_row(r) for r in rows]
    cols = "day, created_ts, updated_ts, status, books_paired, late, yoy_headline_pct, target, cf_year_sha, cf_last_day_year, books"
    _journal_rows(db, "pm_cpi_snapshot", cols, [tuple(d[c.strip()] for c in cols.split(",")) for d in data])
    if drop:
        con = sqlite3.connect(db)
        con.execute("DROP TABLE pm_cpi_snapshot")
        con.commit()
        con.close()
    inp = script.load_inputs(db, now)
    got = inp["journals"][CPI]
    r = script.journal_row(CPI_CARD, inp["journals"], [], now)
    return got, r, cp.render({"now_ms": now, "forwards": [r], "notes": []})


def _utc_day(ts: int) -> str:
    return script._utc(ts, "%Y-%m-%d")


def test_cpi_journal_counts_complete_and_stale_days_apart_from_partial(tmp_path):
    """Item 499: the CPI card's daily snapshot is its journal; complete / stale days with paired books count (weekend
    'stale' named apart), partial or unpaired days are named but not counted; the row of the report day, written after
    the report moment (16:10 > 12:00), is not read; no nowcast or book value is read. Minimum and verdict as the card's
    registration («Дійсний реліз», «Оцінка», «Ранній kill»)."""
    rows = [(4, "partial", 0, 1), (3, "stale", 0, 0), (2, "complete", 1, 0), (1, "stale", 1, 0), (0, "complete", 1, 0)]
    got, r, text = _cpi(tmp_path, rows)
    first, last = cp._ms(2026, 10, 31, 15, 30) // 1000, cp._ms(2026, 11, 1, 16, 10) // 1000
    assert got == {"n": 2, "first": first, "last": last, "all": 4, "stale_we": 1, "stale_wd": 0, "old": 0, "partial": 2,
                   "late": 1, "missing": 0}  # fmt: skip
    c = r["counters"][CPI]
    assert r["n"] == 1 and not any(k.startswith("форвард без збору") for k in r["counters"])  # last counted day 20 h ago
    assert c.startswith(f"журнал pm_cpi_snapshot: {CPI_UNIT} 2 (усіх записів 4), з 2026-10-31 15:30 до 2026-11-01 16:10 UTC; ")
    assert f"; {CPI_WE} 1; {CPI_WD} 0; {CPI_OLD}" in c and f"; {CPI_PARTIAL}" in c and "законний" not in c
    assert "збій чи основна серія без відкритих діапазонів" in c and "тут він свіжості не дає) 2;" in c
    assert "після 17:00 UTC), усіх днів 1;" in c and f"{CPI_MISSING} 0;" in c and "не старший за 30 год" in c
    assert "мінімум: n = 12 дійсних релізів CPI (дійсність визначає запис T-3" in c
    assert c.endswith("вердикт: після 12 дійсних релізів (≈ листопад 2027, пропуски відсувають); ранній kill — перші 6 "
                      "дійсних релізів з розривом q − mid < ask − bid у кожному діапазоні з моделлю")  # fmt: skip
    assert "43.21" not in text and "4321" not in text


def test_cpi_journal_absent_table_is_named(tmp_path):
    got, r, _ = _cpi(tmp_path, [], drop=True)
    assert got == {"absent": True}
    assert r["counters"][CPI].startswith("журналу pm_cpi_snapshot у цій БД нема; мінімум: n = 12 дійсних релізів CPI")
    assert r["counters"]["форвард без збору (1)"] == f"{CPI} (журналу pm_cpi_snapshot у БД нема)"


def test_cpi_journal_of_partial_days_only_collects_nothing(tmp_path):
    """Fresh partial days alone are not a collection: n = 0, «без збору», the partial days named."""
    got, r, _ = _cpi(tmp_path, [(3, "partial", None, 0), (2, "partial", 0, 1), (1, "partial", 0, 0)])
    assert (got["n"], got["all"], got["partial"], got["stale_we"], got["stale_wd"], got["last"]) == (0, 3, 3, 0, 0, None)
    c = r["counters"][CPI]
    assert r["n"] == 0 and c.startswith(f"журнал pm_cpi_snapshot: {CPI_UNIT} 0 (усіх записів 3, жодного зарахованого); {CPI_WE} 0")
    assert f"{CPI_PARTIAL}" in c and "тут він свіжості не дає) 3;" in c
    assert r["counters"]["форвард без збору (1)"] == f"{CPI} (у журналі pm_cpi_snapshot {CPI_UNIT} 0 з 3 записів)"


def test_cpi_journal_silent_longer_than_its_threshold_is_without_collection(tmp_path):
    """The job stopped (last day 3 days ago, the two days since without a row), or it goes on writing only partial
    days: «без збору» with the time of the last counted day."""
    silent = [(5, "complete", 1, 0), (4, "stale", 1, 0), (3, "complete", 1, 0)]
    for name, rows, missing in (("silent", silent, 2), ("partial_after", [*silent, (2, "partial", 0, 0), (1, "partial", 0, 0)], 0)):
        got, r, _ = _cpi(tmp_path / name, rows)
        assert (got["n"], got["all"], got["stale_wd"], got["missing"]) == (3, len(rows), 1, missing), name
        assert r["n"] == 0 and f"{CPI_WD} 1;" in r["counters"][CPI] and f"{CPI_MISSING} {missing};" in r["counters"][CPI], name
        idle = r["counters"]["форвард без збору (1)"]
        assert idle == f"{CPI} (останній запис pm_cpi_snapshot зарахованого дня 2026-10-30 16:10 UTC)", name


def test_cpi_weekday_stale_row_is_not_called_a_weekend(tmp_path):
    """Review C of item 499, blocker 2: 'stale' on Friday (a US holiday or Cleveland not updating) and on the weekend
    are named apart; no label calls a weekday 'stale' a legitimate day."""
    got, r, _ = _cpi(tmp_path, [(3, "stale", 1, 0, 1), (2, "stale", 1, 0, 2), (1, "stale", 1, 0, 3)])  # Fri, Sat, Sun
    assert (got["n"], got["stale_wd"], got["stale_we"], got["old"]) == (3, 1, 2, 0)
    c = r["counters"][CPI]
    assert f"; {CPI_WE} 2; {CPI_WD} 1;" in c and "законний" not in c and r["n"] == 1


def test_cpi_counted_days_follow_row_why_staleness(tmp_path):
    """A day counts only when analytics.pm_cpi.row_why would admit its nowcast: last YoY point 0..STALE_DAYS days
    before the row's day and a YoY value present; the SQL takes the bound from the constant."""
    from tradedesk.analytics.pm_cpi import LATE_END, STALE_DAYS, row_why

    assert STALE_DAYS == 4  # CPI_UNIT / CPI_OLD spell the registered 4 days
    sql = script.CARD_JOURNALS[CPI].sql
    assert f"BETWEEN 0 AND {STALE_DAYS}" in sql and f"date(w.t1 - {LATE_END.hour * 3600}, 'unixepoch')" in sql
    rows = [(6, "complete", 1, 0, 0, None), (5, "complete", 1, 0, -1), (4, "stale", 1, 0, STALE_DAYS + 1),
            (3, "stale", 1, 0, STALE_DAYS), (2, "complete", 1, 0, None), (1, "complete", 1, 0, 0)]  # fmt: skip
    got, r, _ = _cpi(tmp_path, rows)
    admitted = [row_why(d, d["day"], "2026-11") is None for d in map(_cpi_row, rows)]
    assert admitted == [False, False, False, True, False, True]
    assert (got["n"], got["old"], got["partial"], got["all"]) == (sum(admitted), 4, 0, 6)
    assert f"{CPI_OLD}, пізніша за нього чи значення нема (row_why: nowcast stale / no yoy nowcast) 4;" in r["counters"][CPI]


def test_cpi_frozen_source_is_without_collection(tmp_path):
    """The Cleveland files froze on Tuesday 27.10 while the job goes on writing 'stale' rows with paired books: the
    days up to 31.10 (last point 0..4 days old) count, 01.11 does not, and 43.8 h after the last counted day (inside
    the shared 2 days, beyond the journal's 30 h) the card is «без збору»."""
    got, r, _ = _cpi(tmp_path, [(k, "stale", 1, 0, 6 - k) for k in range(6, 0, -1)])
    assert (got["n"], got["old"], got["stale_wd"], got["stale_we"], got["missing"]) == (5, 1, 4, 1, 0)
    assert script.CPI_STALE_S < NOW // 1000 - int(got["last"]) < script.STALE_S
    assert r["n"] == 0 and f"{CPI_OLD}" in r["counters"][CPI]
    assert r["counters"]["форвард без збору (1)"] == f"{CPI} (останній запис pm_cpi_snapshot зарахованого дня 2026-10-31 16:10 UTC)"


def test_cpi_days_without_a_row_are_counted(tmp_path):
    """Review C of item 499, blocker 3: a gap inside the journal and its tail are counted as UTC days without a row; the
    report day is missing only once its job has closed (21:00 UTC, analytics.pm_cpi.LATE_END)."""
    got, r, _ = _cpi(tmp_path / "gap", [(6, "complete", 1, 0), (1, "complete", 1, 0)])  # 27.10 and 01.11
    assert (got["n"], got["missing"]) == (2, 4) and r["n"] == 1 and f"{CPI_MISSING} 4;" in r["counters"][CPI]
    tail = [(2, "complete", 1, 0), (1, "complete", 1, 0)]
    for name, now, missing, fresh in (("20:59", NOW + 9 * H - 60_000, 0, 1), ("21:00", NOW + 9 * H, 1, 1), ("00:00", NOW + 12 * H, 1, 0)):
        got, r, _ = _cpi(tmp_path / name.replace(":", ""), tail, now=now)
        assert (got["missing"], r["n"]) == (missing, fresh), name
        assert f"{CPI_MISSING} {missing};" in r["counters"][CPI], name


def test_hlp_vaults_match_the_collector_and_the_live_fixture():
    from tradedesk.collector.scheduler import HLP_VENUE
    from tradedesk.providers.hyperliquid import HLP_VAULT

    fx = json.loads(
        (Path(__file__).resolve().parent / "fixtures/hyperliquid_vault_details_hlp_2026-11-26.json").read_text(encoding="utf-8")
    )
    assert script.HLP_VENUE == HLP_VENUE
    j = script.CARD_JOURNALS["hlp-inventory-crowding"]
    assert j.full is not None and f"venue = '{HLP_VENUE}'" in j.full.sql and f"venue = '{HLP_VENUE}'" in j.sql
    # the literals of the complete-run query: every registered vault polled, missed hour = a spell over GAP_S
    assert f"COUNT(*) >= {len(script.HLP_VAULTS)} AS whole" in j.full.sql and f"gap > {script.GAP_S})" in j.full.sql
    assert script.HLP_VAULTS == (HLP_VAULT, *fx["relationship"]["data"]["childAddresses"])


def test_script_survives_a_missing_db(tmp_path):
    inp = script.load_inputs(str(tmp_path / "none.sqlite"), NOW)
    assert any("не відкрито" in e for e in inp["errors"])
    text = cp.render(cp.build(inp, NOW))
    assert "Примітка: БД" in text and "Демо S3" in text


# Every table a forward block of the report reads. A DB of an older schema may lack one, a fresh one has it empty.
FORWARD_TABLES = script.FORWARD_TABLES
BLOCKS = (
    "Демо S3", "Демо S40", "Папір carry A (cc-paper)", "Папір carry B (pp-paper)", "A v2", "Polymarket v1", "v2-g", "Кондор",
    "Папір assistant_paper", "Картки forward",
)  # fmt: skip
AFTER_T0 = cp._ms(2026, 11, 20, 12)  # the condor branch reads option_leg_snapshot only after its T0


@pytest.mark.parametrize("how", ["drop", "empty"])
@pytest.mark.parametrize("table", FORWARD_TABLES)
def test_script_survives_a_missing_or_empty_forward_table(tmp_path, monkeypatch, capsys, table, how):
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    assert script._tables(con) >= set(FORWARD_TABLES)  # the migrations create them all: the guard covers real tables
    con.execute(f"DROP TABLE {table}" if how == "drop" else f"DELETE FROM {table}")
    con.commit()
    con.close()
    before = Path(db).read_bytes()
    for argv, wall_ms in ((["--date", "2026-11-02"], NOW), ([], AFTER_T0)):
        monkeypatch.setattr(script, "time", type("Clock", (), {"time": staticmethod(lambda w=wall_ms: w / 1000)}))
        assert script.main(["--db", db, *argv]) == 0
        text = capsys.readouterr().out
        for name in BLOCKS:  # every other block is still printed
            assert name in text
        demo = "| 0 |" if table == "demo_trade" else "| 31 | -0.050 |"
        assert f"Демо S3 v3 (4h + 1d) {demo}" in text  # the dropped / emptied block shows no data, the others keep theirs
        assert ("(д) пройдено" in text) == (table != "cp_cycle")
        # an absent table is named as absent (not as a failed query, not silently as zero rows); an empty one is not
        missing = [ln for ln in text.splitlines() if "таблиці немає в БД" in ln]
        assert missing == ([f"Примітка: {table}: таблиці немає в БД (старіша схема чи інша БД), блок без даних"] if how == "drop" else [])
        assert "запит не вдався" not in text  # after T0 the condor loader is not even called without its table
        assert "T0 ще не зафіксовано" in text
    assert Path(db).read_bytes() == before  # read-only (mode=ro): nothing written


def test_script_without_the_schema_names_failed_queries_not_absent_tables(tmp_path):
    db = tmp_path / "garbage.sqlite"
    db.write_bytes(b"not a sqlite database" * 100)  # opens read-only, but no query (not even sqlite_master) succeeds
    inp = script.load_inputs(str(db), AFTER_T0)
    assert not any("таблиці немає" in e for e in inp["errors"])  # unknown schema: no claim that a table is absent
    assert any(e.startswith("demo_trade: запит не вдався") for e in inp["errors"])
    assert any(e.startswith("option_leg_snapshot: запит не вдався") for e in inp["errors"])  # the condor branch still tries
    text = cp.render(cp.build(inp, AFTER_T0))
    for name in BLOCKS:
        assert name in text


def test_orphaned_demo_trades_are_named_not_silently_dropped():
    """Item 326: an ``orphaned`` trade is in no closed sample and no longer ``open`` (not stuck): the report names it."""
    closed = [_trade(i, "S3", 0.1) for i in range(3)]
    orphan = _trade(7, "S3", 0.0, status="orphaned", closed_ts=None, r_multiple=None, symbol="NEAR/USDT:USDT")
    later = _trade(8, "S38", 0.0, opened=NOW + DAY, status="orphaned", closed_ts=None, r_multiple=None, symbol="X/USDT:USDT")
    no_time = {"link_id": "S14-x", "setup": "S14", "status": "orphaned", "symbol": "Y/USDT:USDT", "signal_ts": V9}
    rep = script.build_report({"demo_trades": [*closed, orphan, later, no_time]}, NOW)
    assert _row(rep["forwards"], "demo:S3")["n"] == 3  # the orphan stays out of the closed sample
    notes = [x for x in rep["notes"] if "orphaned" in x]
    assert len(notes) == 1 and ": 2 — S14 Y/USDT:USDT, S3 NEAR/USDT:USDT;" in notes[0]  # filled after NOW: not yet
    assert not any("завислі" in x for x in rep["notes"])  # not open, so not a stuck trade either
    assert "Примітка: демо-угоди orphaned" in cp.render(rep)
    assert not any("orphaned" in x for x in script.build_report({"demo_trades": closed}, NOW)["notes"])


def test_demo_row_shows_its_orphans_closed_at_the_stop_as_a_scenario():
    """Review of item 326, remark 1: an orphan stays out of the closed sample, but the setup's row shows the mean and the
    label with each current-version orphan filled by NOW closed at its stop (-1R), so an «узгоджується» resting on them shows."""
    s3 = next(s for s in cp.DEMO if s.setup == "S3")
    orphan = {"status": "orphaned", "closed_ts": None, "r_multiple": None}
    closed = [_trade(i, "S3", 0.0) for i in range(28)]
    orphans = [_trade(30 + i, "S3", 0.0, **orphan) for i in range(2)]
    later = _trade(40, "S3", 0.0, opened=NOW + DAY, **orphan)  # filled after NOW: not yet
    row = cp.demo_forward(s3, [*closed, *orphans, later], NOW)[0]
    assert (row["n"], row["verdict"]) == (28, cp.EARLY) and row["metric"] == pytest.approx(0.0)  # sample unchanged
    note = next(x for x in row["notes"] if x.startswith("orphaned"))
    assert ": 2;" in note and "n 28 → 30" in note and "+0.000 → -0.067" in note and f"вердикт {cp.EARLY} → {cp.OK}" in note
    assert "(-1R," in note and f"сценарій беззбитку «орфани = 0R»: середній R +0.000, вердикт {cp.OK}" in note  # (28 * 0 + 2 * 0) / 30
    # 30 closed at -0.6 are inside the n 30 band; with 20 orphans at -1R, mean -0.76 is below the n 50 band (-0.545)
    flip = [_trade(i, "S3", -0.6) for i in range(30)] + [_trade(30 + i, "S3", 0.0, **orphan) for i in range(20)]
    row = cp.demo_forward(s3, flip, NOW)[0]
    assert row["verdict"] == cp.OK
    note = next(x for x in row["notes"] if x.startswith("orphaned"))
    assert "-0.600 → -0.760" in note and f"вердикт {cp.OK} → {cp.NO} (нижче)" in note
    # break-even scenario, orphans = 0R: (30 * -0.6 + 20 * 0) / 50 = -0.36, inside the n 50 band; the -1R text stays
    assert "(-1R," in note and f"сценарій беззбитку «орфани = 0R»: середній R -0.360, вердикт {cp.OK}" in note
    assert row["verdict"] == cp.OK and row["metric"] == pytest.approx(-0.6)  # row itself unchanged
    # n + orphans < 30: the 0R mean is shown, no verdict for it: (3 * -0.3 + 0) / 4 = -0.225
    short = [_trade(i, "S3", -0.3) for i in range(3)] + [_trade(9, "S3", 0.0, **orphan)]
    note = next(x for x in cp.demo_forward(s3, short, NOW)[0]["notes"] if x.startswith("orphaned"))
    assert "n 3 → 4" in note and note.endswith(
        "сценарій беззбитку «орфани = 0R»: середній R -0.225; лише сценарій, закриття перевірити за журналом біржі"
    )
    # another version's orphan is not this row's; without orphans there is no note
    s12 = next(s for s in cp.DEMO if s.setup == "S12")
    rows = [_trade(i, "S12", 0.1, version="v9") for i in range(3)] + [_trade(9, "S12", 0.0, version="v7", **orphan)]
    assert not any(x.startswith("orphaned") for x in cp.demo_forward(s12, rows, NOW)[0]["notes"])
    assert not any(x.startswith("orphaned") for x in cp.demo_forward(s3, closed, NOW)[0]["notes"])


def test_at_date_is_end_of_day_and_capped():
    assert script.at_date("2026-11-01", NOW) == cp._ms(2026, 11, 2) - 1
    assert script.at_date("2027-03-01", NOW) == NOW  # a future date cannot open an embargo
    assert script.at_date(None, NOW) == NOW
