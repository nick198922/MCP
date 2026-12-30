"""Signals of the other demo setups stopped by capacity while S3 positions were open (analytics.s3_blocked_signals and
scripts/verify_s3_blocked_signals.py). Synthetic data only, labelled; analytic expectations."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from tradedesk.analytics import s3_blocked_signals as sb
from tradedesk.analytics.s17_slot_stops import Candidate

DAY = 86_400_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp() * 1000)


def cand(viol: tuple[str, ...], score: int = 2, rr: float = 2.0, ts: int = 0, lid: str = "k") -> Candidate:
    return Candidate(lid, ts, score, rr, "long", 1.0, 0.9, 1.3, 0, viol)


# ---------------------------------------------------------------- categories and classes


def test_fine_category_splits_what_s3_can_cause() -> None:
    assert sb.fine_category("3 S38 trades at risk today: its 2 slots and the reserve of 3 are taken") == "reserve_slots"
    assert sb.fine_category("2 S17 trades at risk today: its 2 slots are taken and it never takes the reserve") == "own_slots"
    assert sb.fine_category("25 open positions = max") == "positions_max"
    assert sb.fine_category("21 trades at risk today = max") == "day_caps"
    assert sb.fine_category("12 orders in the last hour = max") == "hour_cap"
    assert sb.fine_category("open risk 2450 + 100 USD > 2500") == "account_risk"
    assert sb.fine_category("margin 9,000 USD > 90% of equity") == "account_risk"
    assert sb.fine_category("risk 101.00 USD > 100") == "trade_risk"
    assert sb.fine_category("lower rank") == "rank"


def test_classify_classes() -> None:
    never = lambda t: False  # noqa: E731
    always = lambda t: True  # noqa: E731
    assert sb.classify("a", [cand(("25 open positions = max",))], False, 2, never).cls == "cap_only"
    reserve = "3 S38 trades at risk today: its 2 slots and the reserve of 3 are taken"
    assert sb.classify("a", [cand(("25 open positions = max", reserve))], False, 2, never).cls == "cap_only"
    assert sb.classify("a", [cand(("21 trades at risk today = max",))], False, 2, never).cls == "cap_wide"
    assert sb.classify("a", [cand(("25 open positions = max", "already in X/USDT:USDT"))], False, 2, never).cls == "cap_plus_other"
    assert sb.classify("a", [cand(("already in X/USDT:USDT",))], False, 2, always).cls == "same_coin"
    assert sb.classify("a", [cand(("already in X/USDT:USDT",))], False, 2, never).cls == "other"
    assert sb.classify("a", [cand(("lower rank",))], False, 2, never).cls == "other"
    assert sb.classify("a", [cand(("score 1 < 2",), score=1)], False, 2, never).cls == "ineligible"
    assert sb.classify("a", [cand(("25 open positions = max",), score=1)], False, 1, never).cls == "cap_only"  # S28 floor 1
    assert sb.classify("a", [cand(("reward/risk 1.20 after fees < 1.5",))], False, 2, never).cls == "ineligible"
    assert sb.classify("a", None, False, 2, never).cls == "unmatched"
    assert sb.classify("a", None, True, 2, never).cls == "placed"


def test_classify_best_is_the_demo_rank_and_decided_is_dropped() -> None:
    lo = cand(("lower rank",), score=2, rr=3.0, lid="a")
    hi = cand(("25 open positions = max", "this signal was already decided"), score=3, rr=1.6, lid="a")
    k = sb.classify("a", [lo, hi], False, 2, lambda t: False)
    assert k.best == hi and k.cls == "cap_only" and k.cats == {"positions_max"}


def test_texts() -> None:
    assert sb.positions_text(["already in X", "27 open positions = max"]) == 27
    assert sb.positions_text(["21 trades at risk today = max"]) is None
    assert sb.trades_text(["21 trades at risk today = max"]) == 21
    assert sb.pos_cap(ms("2026-11-11T08:01")) == 15 and sb.pos_cap(ms("2026-11-11T08:02")) == 25


# ---------------------------------------------------------------- occupancy and slots


def test_occupancy_and_open_at() -> None:
    cut = 1000
    assert sb.occupancy(10, 50, "closed", cut) == sb.Span(10, 50)
    assert sb.occupancy(10, None, "open", cut) == sb.Span(10, 1000)
    assert sb.occupancy(10, None, "rejected", cut) is None
    assert sb.occupancy(None, 50, "closed", cut) is None
    assert sb.occupancy(1000, None, "open", cut) is None
    assert sb.occupancy(10, 2000, "closed", cut) == sb.Span(10, 1000)
    spans = [sb.Span(10, 50), sb.Span(40, 60)]
    assert [sb.open_at(spans, t) for t in (9, 10, 45, 50, 60)] == [0, 1, 2, 1, 0]


def test_at_risk_today_follows_the_demo_rule() -> None:
    d0 = 10 * DAY
    rows = [
        sb.SlotRow("S3", d0 + 100, d0 + 100, None, None, False, "open"),  # filled today, no break-even: at risk
        sb.SlotRow("S3", d0 + 100, d0 + 100, None, d0 + 500, False, "open"),  # break-even at 500: freed after
        sb.SlotRow("S3", d0 - DAY, d0 - DAY, None, None, False, "open"),  # filled yesterday: not today's slot
        sb.SlotRow("S3", d0 + 100, d0 + 100, d0 + 300, None, True, "closed"),  # closed with a loss: holds
        sb.SlotRow("S3", d0 + 100, d0 + 100, d0 + 300, None, False, "closed"),  # closed without a loss: freed
        sb.SlotRow("S17", d0 - 5 * DAY, None, None, None, False, "pending"),  # resting since 5 days: counts
        sb.SlotRow("S3", d0 + 100, None, d0 + 200, None, False, "missed"),  # missed at 200: nothing after
    ]
    t = d0 + 1000
    assert sb.at_risk_today(rows, t) == Counter({"S3": 2, "S17": 1})
    assert sb.at_risk_today(rows, d0 + 150) == Counter({"S3": 5, "S17": 1})  # before the closes / break-even / miss
    assert sb.reserve_used(Counter({"S3": 4, "S38": 3, "S14": 1})) == 3


def test_at_risk_today_ignores_rows_after_t() -> None:
    t = 10 * DAY + 1000
    rows = [sb.SlotRow("S3", t - 10, t - 10, None, None, False, "open")]
    later = [*rows, sb.SlotRow("S3", t + 1, t + 1, None, None, False, "open"), sb.SlotRow("S38", t + 5, None, None, None, False, "pending")]
    assert sb.at_risk_today(rows, t) == sb.at_risk_today(later, t)
    assert sb.open_at([sb.Span(1, 2)], t) == sb.open_at([sb.Span(1, 2), sb.Span(t + 1, t + 9)], t)


def test_at_risk_today_does_not_read_the_later_final_status() -> None:
    t = 10 * DAY + 1000
    pending_then_rejected = sb.SlotRow("S38", t - 10, None, t + 1, None, False, "rejected")
    filled_then_missed = sb.SlotRow("S38", t - 10, t - 5, t + 1, None, False, "missed")  # a fill by t is known at t
    assert sb.at_risk_today([pending_then_rejected], t) == Counter({"S38": 1})
    assert sb.at_risk_today([filled_then_missed], t) == Counter({"S38": 1})
    assert sb.at_risk_today([pending_then_rejected], t + 1) == Counter()  # rejected at t + 1: freed
    assert sb.at_risk_today([sb.SlotRow("S38", t - 10, None, None, None, False, "rejected")], t) == Counter()  # no close


def test_cycles() -> None:
    assert sb.cycles([0, 60_000, 500_000, 120_000, 620_000, 741_000]) == [0, 0, 1, 0, 1, 2]
    assert sb.cycles([]) == []


# ---------------------------------------------------------------- counterfactual


def st(**kw: object) -> sb.CycleState:
    base = {"n_text": 25, "pos_max": 25, "n3": 2, "reserve": 3, "r3": 0, "s3_reserve": False, "t_text": None}
    base.update(kw)
    return sb.CycleState(**base)  # type: ignore[arg-type]


def stopped(lid: str, cats: set[str], score: int = 2, rr: float = 2.0) -> sb.Stopped:
    return sb.Stopped(lid, score, rr, frozenset(cats))


def test_positions_freed_go_in_demo_order() -> None:
    keys = [stopped("a", {"positions_max"}, 2, 3.0), stopped("b", {"positions_max"}, 3, 1.6), stopped("c", {"positions_max"}, 2, 2.0)]
    assert sb.admitted_without_s3(keys, st(n3=2)) == ["b", "a"]
    assert sb.admitted_without_s3(keys, st(n3=0)) == []
    assert sb.admitted_without_s3(keys, st(n_text=27, n3=2)) == []  # 27 - 2 = 25: still at the cap
    assert sb.admitted_without_s3(keys, st(n_text=None)) == []  # N unread: never admitted


def test_reserve_only_while_s3_took_it() -> None:
    res = "reserve_slots"
    keys = [stopped("a", {res}), stopped("b", {res}), stopped("c", {res})]
    # S3 holds 4 of the day's slots -> 2 of the reserve; reserve used 3 -> 2 free
    assert sb.admitted_without_s3(keys, st(n_text=None, r3=4, s3_reserve=True)) == ["a", "b"]
    assert sb.admitted_without_s3(keys, st(n_text=None, r3=4, s3_reserve=True, reserve=4)) == ["a"]
    assert sb.admitted_without_s3(keys, st(n_text=None, r3=4, s3_reserve=False)) == []
    both = [stopped("a", {res, "positions_max"}), stopped("b", {res, "positions_max"})]
    assert sb.admitted_without_s3(both, st(n3=1, r3=4, s3_reserve=True)) == ["a"]  # one place limits it


def test_other_violations_and_wide() -> None:
    keys = [stopped("a", {"positions_max", "already_in"}), stopped("b", {"day_caps"}), stopped("c", {"account_risk"})]
    assert sb.admitted_without_s3(keys, st(n3=3)) == []
    assert sb.admitted_without_s3(keys, st(n3=3, t_text=21, r3=1), wide=True) == ["b"]
    assert sb.admitted_without_s3(keys, st(n3=3, t_text=21, r3=0), wide=True) == []


def test_sequential_carry_holds_the_freed_place() -> None:
    # one S3 position open through two cycles 1 h apart, one cap_only key per cycle (N 25 = M): one freed place
    gap = 3_600_000
    t1 = 10 * DAY + gap
    cyc = [
        sb.Cycle(t1, (stopped("a", {"positions_max"}),), st(n3=1)),
        sb.Cycle(t1 + gap, (stopped("b", {"positions_max"}),), st(n3=1)),
    ]
    hold = lambda h: [sb.Cycle(c.t, tuple(sb.Stopped(k.link_id, k.score, k.rr, k.cats, h) for k in c.keys), c.state) for c in cyc]  # noqa: E731
    assert sb.admitted_sequential(hold(2 * gap), cutoff_ms=20 * DAY) == ["a"]  # H > gap: a still holds it
    assert sb.admitted_sequential(hold(gap // 2), cutoff_ms=20 * DAY) == ["a", "b"]  # H < gap: freed again
    assert sb.admitted_sequential(hold(2 * gap), cutoff_ms=t1 + gap) == ["a", "b"]  # a's hold capped at the cut-off
    assert sb.admitted_sequential(list(reversed(hold(2 * gap))), cutoff_ms=20 * DAY) == ["a"]  # time order, not input
    # the one-step counterfactual gives the place to both
    assert [x for c in hold(2 * gap) for x in sb.admitted_without_s3(c.keys, c.state)] == ["a", "b"]


def test_sequential_day_slots_reset_at_utc_midnight() -> None:
    res = "reserve_slots"
    t1 = 10 * DAY + 23 * 3_600_000
    s = st(n_text=None, r3=3, s3_reserve=True)  # S3 holds 1 reserve slot, reserve used 3: one free
    k = lambda lid: (sb.Stopped(lid, 2, 2.0, frozenset({res}), 10 * 3_600_000),)  # noqa: E731
    same_day = [sb.Cycle(t1, k("a"), s), sb.Cycle(t1 + 1_800_000, k("b"), s)]
    next_day = [sb.Cycle(t1, k("a"), s), sb.Cycle(t1 + 2 * 3_600_000, k("b"), s)]
    assert sb.admitted_sequential(same_day, cutoff_ms=20 * DAY) == ["a"]
    assert sb.admitted_sequential(next_day, cutoff_ms=20 * DAY) == ["a", "b"]  # the day's reserve slot is free again
    # n3 2 frees two places, one is still held by an earlier admission
    assert sb.admitted_without_s3((stopped("p", {"positions_max"}), stopped("q", {"positions_max"})), st(n3=2), held=(1, 0, 0)) == ["p"]


def test_hold_times_and_quantile() -> None:
    assert sb.quantile([1, 2, 3, 4], 0.5) == 2.5 and sb.quantile([1, 2, 3, 4], 0.25) == 1.75 and sb.quantile([5], 0.75) == 5
    h, hp, n = sb.hold_times({"A": list(range(10)), "B": [100, 200]}, 0.5, 10)
    assert h["A"] == round(4.5) and n == 12 and hp == round(sb.quantile([*range(10), 100, 200], 0.5)) and h["B"] == hp
    assert sb.hold_times({}, 0.5) == ({}, 0, 0)


def test_hold_times_mean_is_the_default_and_falls_back_to_the_pooled_mean() -> None:
    # analytic reference: a right-skewed hold time, mean (9 + 91) / 10 = 10, median 1
    a = [1] * 9 + [91]
    b = [40, 60]  # < 10 durations -> pooled mean (9 + 91 + 100) / 12 = 200 / 12
    h, hp, n = sb.hold_times({"A": a, "B": b}, min_n=10)
    assert n == 12 and h["A"] == 10 and hp == round(200 / 12) == 17 and h["B"] == hp
    assert sb.hold_times({"A": a}, 0.5)[0]["A"] == 1  # the median, kept as sensitivity
    assert sb.hold_times({}) == ({}, 0, 0)
    import pytest

    with pytest.raises(ValueError):
        sb.hold_times({"A": a}, "median")


# ---------------------------------------------------------------- runner on a synthetic store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_s3_blocked_signals as vb  # noqa: E402


def _signal(score: int) -> str:
    return json.dumps(
        {
            "score": score,
            "signal": {"side": "long", "entry": 1.0, "stop": 0.95, "target": 1.2, "indicators": {}},
            "proposal": {"entry": 1.0, "stop": 0.95, "target": 1.2, "rr": 2.5},
        }
    )


def _db(path: Path, skewed: bool = False) -> None:
    """Synthetic demo store. ``skewed`` adds ten closed S38 rows with right-skewed place-holding durations (9 x 1 h and
    1 x 91 h: mean 10 h, median 1 h), all closed before the first stopped cycle, and a second cycle 5 h after the first
    with one more S38 key stopped by the positions cap, so H = mean and H = median admit different numbers."""
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE exec_audit (id INTEGER PRIMARY KEY, ts INTEGER, kind TEXT, link_id TEXT, symbol TEXT, setup TEXT, payload TEXT)"
    )
    con.execute(
        "CREATE TABLE demo_trade (link_id TEXT, symbol TEXT, side TEXT, timeframe TEXT, setup TEXT, status TEXT, signal_ts INTEGER,"
        " opened_ts INTEGER, closed_ts INTEGER, be_ts INTEGER, pnl_usd REAL, risk_usd REAL, r_multiple REAL, plan_id INTEGER, note TEXT)"
    )
    con.execute("CREATE TABLE demo_option_leg (link_id TEXT, pair_id TEXT, setup TEXT, status TEXT, placed_ts INTEGER, closed_ts INTEGER)")
    s3_open, s3_close = ms("2026-11-12T00:00"), ms("2026-11-20T00:00")
    con.execute(
        "INSERT INTO demo_trade VALUES ('td-S3-l-1h-AAA-1','AAA/USDT:USDT','long','1h','S3','closed',?,?,?,NULL,-100,100,-1,NULL,NULL)",
        (s3_open, s3_open, s3_close),
    )
    con.execute(
        "INSERT INTO exec_audit (ts, kind, link_id, symbol, setup, payload) VALUES (?, 'sent', 'td-S3-l-1h-AAA-1', 'AAA/USDT:USDT', 'S3', '{}')",
        (s3_open,),
    )
    t = ms("2026-11-13T00:02")
    keys = [  # (setup, link, coin, score, violations, kind, t); synthetic
        ("S38", "K1", "K1", 3, ["25 open positions = max"], "skipped", t),
        ("S38", "K2", "K2", 2, ["25 open positions = max"], "skipped", t),
        ("S38", "K3", "AAA", 2, ["already in AAA/USDT:USDT"], "refused", t),
        ("S38", "K4", "K4", 2, ["25 open positions = max", "already in K4/USDT:USDT"], "refused", t),
        ("S38", "K5", "K5", 1, ["score 1 < 2"], "skipped", t),
        ("S38", "K7", "K7", 2, ["25 open positions = max"], "skipped", ms("2026-11-25T00:02")),
        ("S38", "G1", "PAXG", 2, ["25 open positions = max"], "skipped", t),
        ("S28", "K8", "K8", 1, ["25 open positions = max"], "skipped", t),  # S28 floor 1: eligible, ranks last
    ]
    if skewed:
        hour = 3_600_000
        keys.append(("S38", "K9", "K9", 2, ["25 open positions = max"], "skipped", t + 5 * hour))  # second cycle
        for i in range(10):  # closed non-S3 rows, started in the window: durations 91 h once, then 1 h nine times
            start = ms("2026-11-01T00:00") + i * DAY
            con.execute(
                "INSERT INTO demo_trade VALUES (?, ?, 'long', '4h', 'S38', 'closed', ?, ?, ?, NULL, 0, 100, 0, NULL, NULL)",
                (f"td-S38-l-4h-H{i}-1", f"H{i}/USDT:USDT", start, start, start + (91 if i == 0 else 1) * hour),
            )
    for setup, lid, coin, score, viol, kind, ts in keys:
        link = f"td-{setup}-l-4h-{lid}-1"
        sym = f"{coin}/USDT:USDT"
        con.execute(
            "INSERT INTO exec_audit (ts, kind, link_id, symbol, setup, payload) VALUES (?, 'signal', ?, ?, ?, ?)",
            (ts - 1000, link, sym, setup, _signal(score)),
        )
        con.execute(
            "INSERT INTO exec_audit (ts, kind, link_id, symbol, setup, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (ts, kind, link, sym, setup, json.dumps({"violations": viol, "score": score})),
        )
    placed = "td-S38-l-4h-K6-1"
    con.execute(
        "INSERT INTO exec_audit (ts, kind, link_id, symbol, setup, payload) VALUES (?, 'signal', ?, 'K6/USDT:USDT', 'S38', ?)",
        (t - 1000, placed, _signal(3)),
    )
    con.execute(
        "INSERT INTO exec_audit (ts, kind, link_id, symbol, setup, payload) VALUES (?, 'sent', ?, 'K6/USDT:USDT', 'S38', '{}')",
        (t - 500, placed),
    )
    con.commit()
    con.close()


def test_runner_count_and_run_on_synthetic_store(tmp_path: Path, capsys, monkeypatch) -> None:
    db = tmp_path / "s.sqlite"
    _db(db)
    vb.LINES.clear()
    vb.stage_count(argparse.Namespace(db=str(db)))
    out = capsys.readouterr().out
    # eligible: K1 K2 K8 (cap_only), K3 (same coin as the S3 trade), K4 (cap + already in), K6 (placed), K7 (cap_only, no
    # S3 open); K5 score 1 is ineligible (S38), G1 (PAXG) is kept apart
    assert "n_elig (придатні) 7; з них S28 з балом рівно 1: 1" in out
    assert "n_stop (cap_only, відкрита ≥ 1 позиція S3 у момент рішення) 3" in out
    assert "золото 1" in out and "незіставлених 0 з 8" in out
    assert "циклів з ключами n_stop 1 (з усіх рядків рішень), 1 (лише з best ключів)" in out
    assert "n_cf" not in out and "E[R]" not in out and "q =" not in out  # stage 0: no counterfactual, no R
    assert "H середнє (основна, закон Літтла) (дні; інтервалів 0): загальна 0.00" in out and "H p50 (чутливість)" in out
    vb.LINES.clear()
    monkeypatch.setattr(vb, "git_state", lambda root=vb.ROOT: ("deadbeef", ["?? x.py"]))
    vb.stage_run(argparse.Namespace(db=str(db), allow_dirty=True))
    out = capsys.readouterr().out
    assert vb.LINES[0] == "commit deadbeef; allow_dirty True; незакомічених шляхів під охороною 1"
    # one cycle at 2026-11-13 00:02: N 25, one S3 position -> one free place, taken by K1 (score 3 before K2's 2, K8's 1)
    assert "n_elig 7; n_stop 3; n_cf 1 (послідовний, H = середнє); n_cf без переносу (верхня оцінка) 1; n_cf широкий 1" in out
    assert "q при H = p50 (чутливість): 1 / 7" in out and "q при H = p25 (чутливість)" in out
    assert "q = n_cf / n_elig: 1 / 7 = 0.143" in out
    assert (
        "без S28 з балом 1 (рядок за текстом пункту «бал ≥ 2»; вердикт — за основним рядком): виключено 1; n_elig 6, n_stop 2, n_cf 1"
        in out
    )
    assert "  q без S28 з балом 1: 1 / 6 = 0.167" in out
    assert "ВЕРДИКТ за q: ◯ (n_elig < 10, H не оцінюється (< 10 інтервалів загалом))" in out
    assert "S38: 6 / 2 / 1 / 1 / 1 / 1 / 0" in out and "S28: 1 / 1 / 0 / 0 / 0 / 0 / 0" in out
    assert "N − (рядки + ноги, відкриті в t) для cap_only з positions_max: {24: 3, 25: 1}; N < M: 0" in out
    assert "N − відкриті < 0: 0 / 4; N < M: 0 / 4" in out
    assert "n_cf: рядків 1, resolved 0, open 0, no_plan 1" in out


def test_runner_mean_and_median_h_give_different_n_cf(tmp_path: Path, capsys, monkeypatch) -> None:
    # the main row must use H = mean (10 h): K1, admitted at t, still holds the freed place at t + 5 h, so K9 is not
    # admitted (n_cf 1); with H = median (1 h) the place is free again by then and K9 is admitted (n_cf 2)
    db = tmp_path / "s.sqlite"
    _db(db, skewed=True)
    vb.LINES.clear()
    monkeypatch.setattr(vb, "git_state", lambda root=vb.ROOT: ("deadbeef", []))
    vb.stage_run(argparse.Namespace(db=str(db), allow_dirty=True))
    out = capsys.readouterr().out
    assert "H S38: n 10, середнє 0.42; p25 / p50 / p75 0.04 / 0.04 / 0.04 дня" in out
    assert "n_elig 8; n_stop 4; n_cf 1 (послідовний, H = середнє); n_cf без переносу (верхня оцінка) 2; n_cf широкий 1" in out
    assert "циклів зі зупиненими: 2 (усі рядки рішень)" in out
    main = next(x for x in out.splitlines() if x.startswith("q = n_cf / n_elig: "))
    p50 = next(x for x in out.splitlines() if x.startswith("q при H = p50 (чутливість): "))
    assert main.startswith("q = n_cf / n_elig: 1 / 8 = 0.125")
    assert p50.startswith("q при H = p50 (чутливість): 2 / 8 = 0.250")
    n_mean, n_p50 = (int(x.split(": ", 1)[1].split(" / ", 1)[0]) for x in (main, p50))
    assert n_mean != n_p50
    assert "ВЕРДИКТ за q: ◯ (n_elig < 10" in out and "H не оцінюється" not in out


def test_band_marks_the_edge_of_h() -> None:
    def q(m: float, lo: float, hi: float) -> dict[str, float]:
        return {"m": m, "lo": lo, "hi": hi, "wlo": lo, "whi": hi}

    assert vb.band(q(0.03, 0.02, 0.04)) == "✓"
    assert vb.band(q(0.03, 0.02, 0.04), q(0.04, 0.03, 0.045)) == "✓"  # median in the same band: no H tag
    assert vb.band(q(0.03, 0.02, 0.04), q(0.07, 0.06, 0.08)) == "✓ (на межі (H): при H = p50 ≈)"
    assert vb.band(q(0.10, 0.04, 0.16), q(0.20, 0.17, 0.25)) == "≈ (на межі; на межі (H): при H = p50 ✗)"
    assert vb.GUARDED[-2:] == ("pyproject.toml", "uv.lock")


def test_run_guard_refuses(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    import pytest

    with pytest.raises(SystemExit):  # not a repository: git fails -> refuse, never «clean»
        vb.git_state(tmp_path)
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
    (repo / "src" / "m.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    head, bad = vb.git_state(repo)
    assert len(head) >= 40 and bad == []
    assert vb.guard(False, repo).startswith(f"commit {head}; allow_dirty False; ")
    (repo / "src" / "m.py").write_text("x = 2\n")  # a dependency changed, not one of the runner's own files
    with pytest.raises(SystemExit):
        vb.guard(False, repo)
    assert "allow_dirty True; незакомічених шляхів під охороною 1" in vb.guard(True, repo)
    (repo / "src" / "m.py").write_text("x = 1\n")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "new.py").write_text("")  # untracked under scripts/
    assert len(vb.git_state(repo)[1]) == 1
    # run: an existing --out (explicit or the default <cache-dir>/run.txt) refuses before anything runs
    (tmp_path / "run.txt").write_text("old\n")
    monkeypatch.setattr(vb, "stage_run", lambda a: (_ for _ in ()).throw(AssertionError("must not run")))
    with pytest.raises(SystemExit):
        vb.main(["--stage", "run", "--out", str(tmp_path / "run.txt"), "--allow-dirty"])
    with pytest.raises(SystemExit):
        vb.main(["--stage", "run", "--cache-dir", str(tmp_path), "--allow-dirty"])
    assert (tmp_path / "run.txt").read_text() == "old\n"
