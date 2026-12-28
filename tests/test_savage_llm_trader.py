"""Item 13 (LLM trader on Savage's rules): snapshot, prompt, leak check, answer parsing and trade R."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pytest

from tradedesk.analytics import savage_llm_trader as lt
from tradedesk.analytics import savage_setup_filter as ssf

ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "scripts" / "savage_llm_p13" / "rules.frozen.txt"
# 2026-11-03 15:00 UTC = 10:00 ET (Tuesday), a C1-window minute
M = int(datetime(2026, 11, 3, 15, 0, tzinfo=UTC).timestamp()) // 60
REF = 87_654.3


def flat_bars(m: int = M, n_before: int = 2 * 1440, n_after: int = 400, price: float = REF) -> dict[int, list[float]]:
    """Flat bars at ``price`` (high/low +-0.05 %), volume 10, around ``m``; bar m-1 dips 0.3 % below (a sweep)."""
    out = {k: [price, price * 1.0005, price * 0.9995, price, 10.0] for k in range(m - n_before, m + n_after)}
    out[m - 1] = [price, price * 1.0005, price * 0.997, price, 30.0]
    return out


def wall(price: float, open_m: int, close_m: int | None, side: str = "bid", reason: str | None = "consumed", size: float = 50.0) -> lt.Wall:
    return lt.Wall("binance_spot", side, price, open_m * 60_000, None if close_m is None else close_m * 60_000, size, size * 1.4, reason)


def inputs(bars, **kw) -> lt.SnapshotInputs:
    base = {
        "m": M,
        "bars": bars,
        "taker": {"usdm_15m": 0.1, "spot_15m": -0.2, "usdm_60m": 0.05, "spot_60m": None},
        "poc60_offset": 0.001,
        "large15": 0.02,
        "vol_ratio": math.log(2.0),
        "spot_book": {M - 1: {"bid_usd_05": 3.0, "ask_usd_05": 1.0, "bid_usd_1": 1.0, "ask_usd_1": 1.0, "walls_bid": 2, "walls_ask": 1}},
        "walls": {"spot": [wall(REF * 0.996, M - 100, M + 50), wall(REF * 1.003, M - 20, M - 5, "ask", "withdrawn")], "usdm": None},
        "open_walls_ok": {"spot": True},
        "depth": [(t, 2.0, 1.0) for t in range((M - 72 * 60) * 60, M * 60, 30)],
    }
    base.update(kw)
    return lt.SnapshotInputs(**base)


def test_rules_digest_on_the_real_rule_set_has_rules_only_and_no_leak():
    md = (ROOT / "docs/knowledge/savage-system.md").read_text(encoding="utf-8")
    text = lt.rules_digest(md)
    assert text.splitlines()[0] == "Напрям:"
    for head in ("Зони:", "Тригер входу:", "Стоп:", "Цілі й ведення:", "Коли не торгує:"):
        assert head in text
    assert "|" not in text and "`" not in text and "Статистика" not in text
    assert "<круглий рівень>" in text  # "64 000 / 64 500" of the round-levels rule
    assert lt.leaks(text) == []


def test_rules_digest_takes_only_the_rule_column():
    md = "# x\n## Статистика\n| a | 1 |\n## Правила\nintro 12 345\n### Стоп\n| правило | с |\n|---|---|\n| Стоп за 64 500 | 5 / 6 | `id` |\n## Інше\n| b | c |\n"
    assert lt.rules_digest(md) == "Стоп:\n- Стоп за <круглий рівень>"


def test_snapshot_numbers_are_relative_to_close_of_m_minus_1():
    s = lt.build_snapshot(inputs(flat_bars()))
    assert s["block"]["high_pct"] == pytest.approx(0.05)
    assert s["block"]["low_pct"] == pytest.approx(-0.05)
    assert s["block"]["sweep_below_pct"] == pytest.approx(0.25)  # low(m-1) 0.3 % below ref, block low 0.05 %
    assert s["block"]["sweep_above_pct"] == pytest.approx(0.0, abs=1e-12)  # high(m-1) = block high
    assert s["block"]["poc60_pct"] == pytest.approx(-0.1)
    assert s["levels"]["nearest_round_level"] == pytest.approx(100 * (87_500 - REF) / REF)
    assert s["round_level_is_thousand"] is False
    assert not any(k.startswith("round") for k in s["levels"] if k != "nearest_round_level")  # one level: no spacing
    assert s["time"] == {"weekday": "вівторок", "min_from_nyse_open": 30, "session_end_et": "15:59", "min_to_session_end": 359}
    assert s["flow"]["volume_15m_vs_24h_median"] == pytest.approx(2.0)
    assert s["spot_book"]["imb_05_now"] == pytest.approx(0.5)
    assert s["liquidity_delta_usdm_1pct"]["24h"] == pytest.approx(1 / 3)
    spot = s["walls"]["spot"]
    assert [round(r["dist_pct"], 6) for r in spot["open"]] == [-0.4]
    assert spot["open"][0]["size"] == 50.0 and spot["open"][0]["age_min"] == 100  # size at opening, not size_max
    assert spot["closed_last_30m"] == [{"side": "ask", "dist_pct": pytest.approx(0.3), "size": 70.0, "fate": "withdrawn", "ago_min": 5}]
    assert s["walls"]["usdm"] is None


def test_snapshot_does_not_change_when_data_after_m_changes():
    a = lt.build_snapshot(inputs(flat_bars()))
    bars = flat_bars()
    for k in range(M, M + 400):
        bars[k] = [1.0, 2.0, 0.5, 1.5, 999.0]  # bars >= m
    walls = {
        "spot": [
            lt.Wall("binance_spot", "bid", REF * 0.996, (M - 100) * 60_000, (M + 50) * 60_000, 50.0, 900.0, "withdrawn"),  # fate after m
            wall(REF * 1.003, M - 20, M - 5, "ask", "withdrawn"),
            wall(REF * 0.999, M + 3, M + 9),  # opens after m
        ],
        "usdm": None,
    }
    depth = [(t, 2.0, 1.0) for t in range((M - 72 * 60) * 60, M * 60, 30)] + [(t, 0.0, 5.0) for t in range(M * 60, M * 60 + 3600, 30)]
    book = {M - 1: inputs(bars).spot_book[M - 1], M: {"bid_usd_05": 0.0, "ask_usd_05": 9.0}}
    b = lt.build_snapshot(inputs(bars, walls=walls, depth=depth, spot_book=book))
    assert a == b


def test_snapshot_is_scale_free_except_the_nearest_round_level():
    """The same market at 1.5x the price level gives the same snapshot (no absolute level), bar the round level."""
    a = lt.build_snapshot(inputs(flat_bars()))
    k = 1.5
    bars = {m: [*(x * k for x in r[:4]), r[4]] for m, r in flat_bars().items()}
    walls = {"spot": [wall(REF * k * 0.996, M - 100, M + 50), wall(REF * k * 1.003, M - 20, M - 5, "ask", "withdrawn")], "usdm": None}
    b = lt.build_snapshot(inputs(bars, walls=walls))
    for s in (a, b):
        s["levels"].pop("nearest_round_level")
        s.pop("round_level_is_thousand")

    def rnd(x):
        if isinstance(x, float):
            return round(x, 8)
        if isinstance(x, dict):
            return {k: rnd(y) for k, y in x.items()}
        return [rnd(y) for y in x] if isinstance(x, list) else x

    assert json.dumps(rnd(a), sort_keys=True) == json.dumps(rnd(b), sort_keys=True)


def test_open_walls_need_a_source_covering_24h_after_m():
    s = lt.build_snapshot(inputs(flat_bars(), open_walls_ok={"spot": False}))
    assert s["walls"]["spot"]["open"] is None and len(s["walls"]["spot"]["closed_last_30m"]) == 1
    late = {"spot": [wall(REF * 0.996, M - 100, M + 25 * 60)], "usdm": None}  # closes > 24 h after m: not shown
    assert lt.build_snapshot(inputs(flat_bars(), walls=late))["walls"]["spot"]["open"] == []


def test_rendered_prompt_has_no_date_or_absolute_level_and_a_stable_hash():
    text = lt.render_snapshot(lt.build_snapshot(inputs(flat_bars())))
    prompt = lt.build_prompt(text, FROZEN.read_text(encoding="utf-8").rstrip("\n"))
    assert lt.leaks(prompt) == []
    assert "87" not in text.replace("0.87", "")  # no trace of the 87 654 level
    assert lt.prompt_sha256(prompt) == lt.prompt_sha256(prompt) and len(lt.prompt_sha256(prompt)) == 64
    big = {"spot": [lt.Wall("binance_spot", "bid", REF * 0.999, (M - 5) * 60_000, (M + 5) * 60_000, 2500.0, 2500.0, None)], "usdm": None}
    assert "> 999 BTC" in lt.render_snapshot(lt.build_snapshot(inputs(flat_bars(), walls=big)))


@pytest.mark.parametrize("bad", ["Ціна 87 654", "87654.3", "2026-11-03", "03.11.2026", "у листопаді", "December", "рік 2025"])
def test_leak_check_catches_dates_and_levels(bad):
    assert lt.leaks(bad) != []


def test_parse_decision():
    d = lt.parse_decision('ok {"action": "enter", "side": "short", "stop_pct": 0.4, "target_pct": 0.6, "confidence": 0.7, "why": "x"} end')
    assert d == lt.Decision("enter", -1, 0.4, 0.6, 0.7, "x")
    assert (
        lt.parse_decision('{"action": "skip", "side": null, "stop_pct": null, "target_pct": null, "confidence": 0.2, "why": "no"}').side
        == 0
    )
    for raw in (
        "no json",
        '{"action": "enter", "side": "long", "stop_pct": 5, "target_pct": 1, "confidence": 0.5}',  # stop > 3 %
        '{"action": "enter", "side": "long", "stop_pct": 0.1, "target_pct": 0.5, "confidence": 0.5}',  # stop < 0.20 %
        '{"action": "enter", "side": "long", "stop_pct": 0.4, "target_pct": 4.5, "confidence": 0.5}',  # target > 10 x stop
        '{"action": "enter", "side": "up", "stop_pct": 0.4, "target_pct": 1, "confidence": 0.5}',
        '{"action": "enter", "side": "long", "stop_pct": 0.4, "target_pct": 1, "confidence": 1.5}',
        '{"action": "buy", "confidence": 0.5}',
    ):
        assert lt.parse_decision(raw) is None


@pytest.mark.parametrize("side", ['["long"]', "{}", "1", "true", "null", '{"long": 1}'])
def test_parse_decision_non_string_side_is_a_schema_skip_not_a_crash(side):
    """N-B4: an unhashable side used to raise TypeError in ``score``."""
    raw = '{"action": "enter", "side": ' + side + ', "stop_pct": 0.4, "target_pct": 1, "confidence": 0.5, "why": ""}'
    assert lt.parse_decision(raw) is None


@pytest.mark.parametrize(
    "field,value",
    [("stop_pct", "NaN"), ("stop_pct", "Infinity"), ("target_pct", "-Infinity"), ("confidence", "NaN"), ("confidence", "Infinity")],
)
def test_parse_decision_rejects_nan_and_infinity(field, value):
    d = {"action": "enter", "side": "long", "stop_pct": "0.4", "target_pct": "1", "confidence": "0.5"}
    d[field] = value
    raw = "{" + ", ".join(f'"{k}": {x}' if k != "action" and k != "side" else f'"{k}": "{x}"' for k, x in d.items()) + "}"
    assert json.loads(raw)[field] != json.loads(raw)[field] or math.isinf(json.loads(raw)[field])  # really NaN / inf
    assert lt.parse_decision(raw) is None


def ohlc(rows: dict[int, list[float]]) -> ssf.Ohlc:
    return ssf.Ohlc(*({k: r[i] for k, r in rows.items()} for i in range(4)))


def test_model_trade_stop_and_target_in_r_with_fees():
    bars = {
        M - 1: [100.0, 100.0, 100.0, 100.0],
        M: [100.0, 100.1, 99.9, 100.0],
        M + 1: [100.0, 100.0, 99.5, 99.6],
        M + 2: [99.6, 99.6, 99.6, 99.6],
    }
    d = lt.Decision("enter", 1, 0.4, 0.8, 0.5, "")
    r, c = lt.model_trade(ohlc(bars), M, d, M + 2, lt.BYBIT_TAKER)
    assert r == pytest.approx(-1.0)
    assert c == pytest.approx(0.00055 * (100 + 99.6) / (100 * 0.004))
    bars[M + 1] = [100.0, 100.9, 100.0, 100.5]
    r, c = lt.model_trade(ohlc(bars), M, d, M + 2, lt.BYBIT_MAKER)
    assert r == pytest.approx(2.0)
    assert c == pytest.approx((0.0002 * 100 + 0.0002 * 100.8) / (100 * 0.004))
    bars[M + 1] = [100.0, 100.2, 99.9, 100.1]  # neither: time exit at close of end bar
    bars[M + 2] = [100.1, 100.2, 100.0, 100.2]
    r, _ = lt.model_trade(ohlc(bars), M, d, M + 2, lt.BYBIT_TAKER)
    assert r == pytest.approx(0.2 / 0.4)


def test_random_skip_means():
    r = np.arange(10, dtype=float)
    assert np.allclose(lt.random_skip_means(r, 10, n_draw=5), 4.5)
    m = lt.random_skip_means(r, 3, n_draw=4000, seed=1)
    assert abs(m.mean() - 4.5) < 0.1
    with pytest.raises(ValueError):
        lt.random_skip_means(r, 0)


def test_mde():
    assert lt.mde(1.2, 1.3, 100) == pytest.approx(3.08 * 1.2 * math.sqrt(1.3) / 10)


# ---------------------------------------------------------------- fix round of critic B 28.12


def test_frozen_rules_template_and_system_prompt_match_their_pinned_hashes():
    """Any edit of the rule set, the template or the system prompt is a new registration (blocker 3)."""
    raw = FROZEN.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == lt.RULES_SHA256
    assert lt.prompt_sha256(lt.PROMPT_TEMPLATE) == lt.TEMPLATE_SHA256
    assert lt.prompt_sha256(lt.SYSTEM_PROMPT) == lt.SYSTEM_PROMPT_SHA256
    text = raw.decode("utf-8")
    assert lt.leaks(text) == [] and lt.leaks(lt.PROMPT_TEMPLATE) == [] and "альт" not in text.lower()
    assert "0.20" in lt.PROMPT_TEMPLATE and "no partial" in lt.PROMPT_TEMPLATE and "15:59" not in lt.PROMPT_TEMPLATE


@pytest.mark.parametrize("close_after_ms", [2_000, 3_600_000])
def test_open_wall_younger_than_min_life_is_never_shown(close_after_ms):
    """A wall 3 s old at m is in the store only if it was not withdrawn within 5 s (its future): never shown (blocker 5)."""
    t = M * 60_000
    young = lt.Wall("bybit", "bid", REF * 0.998, t - 3_000, t + close_after_ms, 40.0, 40.0, "withdrawn")
    old = lt.Wall("bybit", "bid", REF * 0.997, t - lt.MIN_OPEN_WALL_AGE_MS, t + close_after_ms, 40.0, 40.0, "withdrawn")
    s = lt.build_snapshot(inputs(flat_bars(), walls={"spot": [young, old], "usdm": None}))
    assert [round(r["dist_pct"], 6) for r in s["walls"]["spot"]["open"]] == [-0.3]


def test_minutes_covered():
    assert lt.minutes_covered(set(range(100, 160)), 100, 160)
    assert not lt.minutes_covered([*range(100, 130), *range(131, 160)], 100, 160)  # one missing minute
    assert lt.minutes_covered([], 5, 5)


def test_short_day_session_end_matches_the_time_exit_of_score():
    """2026-11-27 (early close): the snapshot gives 12:59 ET, the same bar `score` exits at (blocker 7)."""
    day = date(2026, 11, 27)
    m = int(datetime(2026, 11, 27, 15, 0, tzinfo=UTC).timestamp()) // 60  # 10:00 ET
    assert day in ssf.SHORT_DAYS
    s = lt.build_snapshot(inputs(flat_bars(m), m=m, spot_book={}, depth=None, session_end=ssf.EARLY_END_ET))
    assert s["time"]["session_end_et"] == "12:59" and m + s["time"]["min_to_session_end"] == ssf.session_end_minute(day)
    assert "12:59 ET" in lt.render_snapshot(s)


def test_every_wall_reason_is_rendered_in_words_and_gap_as_unknown():
    from tradedesk.analytics.book_walls import REASONS

    assert set(REASONS) <= set(lt._FATE)
    walls = {"spot": [wall(REF * 1.003, M - 20, M - 5, "ask", reason) for reason in REASONS], "usdm": None}
    text = lt.render_snapshot(lt.build_snapshot(inputs(flat_bars(), walls=walls)))
    assert "доля невідома (розрив даних)" in text
    assert not any(code in text for code in ("pulled_near", "out_of_view", "withdrawn", "consumed"))


def test_owner_answer_reads_only_its_section():
    md = "## Q-1: a\nСтатус: open\nВідповідь власника:\n\n## Q-20261228-1: b\nСтатус: answered\nВідповідь власника: 2\n## Q-3: c\nВідповідь власника: x\n"
    assert lt.owner_answer(md, "Q-20261228-1") == "2"
    assert lt.owner_answer(md, "Q-1") == ""
    assert lt.owner_answer(md, "Q-9") == ""


def test_owner_status_and_the_key_needs_an_answered_option_1_or_2():
    md = "## Q-20261228-1: b\nСтатус: answered 29.12\nВідповідь власника: 2) у сесії\n## Q-3: c\nСтатус: open\n"
    assert lt.owner_status(md, "Q-20261228-1") == "answered 29.12" and lt.owner_status(md, "Q-9") == ""
    assert lt.approval_problems("Q-20261228-1", "2) у сесії", "answered 29.12") == []
    assert lt.approval_problems("Q-20261228-1", "Варіант 1, змінну ставлю сам", "answered") == []
    for answer, status in (("4) відкласти", "answered"), ("так", "answered"), ("12", "answered"), ("2", "open"), ("2", "")):
        assert lt.approval_problems("Q-20261228-1", answer, status), (answer, status)


FULL_REG = {
    "snapshots_sha256": "s",
    "forward_batches": [
        {"file": "snapshots_fwd_2026-12-28_2027-01-30.jsonl", "first_day": "2026-12-28", "last_day": "2027-01-30", "sha256": "f"}
    ],
    "registration_commit": "abc",
    "cli_version": "9.9.9",
    "model_ids": {"sonnet": "claude-sonnet-x", "opus": None},
    "call_sha256": "c",
}
GOOD = {
    "model": "sonnet",
    "env_value": "Q-20261228-1",
    "answer": "2",
    "status": "answered",
    "snap_sha": "s",
    "snap_name": "snapshots_test.jsonl",
    "ancestor_ok": True,
    "code_unchanged": True,
    "cli_version": "9.9.9",
    "call_sha": "c",
}


def test_run_gate_needs_the_owner_key_even_with_run_reg_filled():
    """Blocker 1: a filled RUN_REG alone never opens `run`."""
    assert lt.gate_problems(FULL_REG, **GOOD) == []
    assert lt.gate_problems(FULL_REG, **{**GOOD, "env_value": None})
    assert lt.gate_problems(FULL_REG, **{**GOOD, "answer": ""})
    assert lt.gate_problems(FULL_REG, **{**GOOD, "answer": "4) відкласти"})
    assert lt.gate_problems(FULL_REG, **{**GOOD, "status": "open"})
    assert lt.gate_problems({**FULL_REG, "registration_commit": None}, **GOOD)
    fwd = {"snap_name": "snapshots_fwd_2026-12-28_2027-01-30.jsonl", "snap_sha": "f"}
    assert lt.gate_problems(FULL_REG, **{**GOOD, **fwd}) == []  # a registered forward batch


@pytest.mark.parametrize(
    "change",
    [
        {"code_unchanged": False},
        {"ancestor_ok": False},
        {"cli_version": "9.9.10"},
        {"call_sha": "other"},
        {"snap_sha": "other"},
        {"model": "opus"},  # opus ID not pinned
        {"snap_name": "snapshots_fwd_2026-12-28_2027-02-27.jsonl"},  # forward batch not registered
        {"snap_name": "snapshots_fwd_2026-12-28_2027-01-30.jsonl", "snap_sha": "s"},  # registered batch, other bytes
    ],
)
def test_run_gate_refuses_on_any_unpinned_or_changed_part(change):
    assert lt.gate_problems(FULL_REG, **{**GOOD, **change})


def test_answer_problem():
    ok = {"result": "{}", "is_error": False, "num_turns": 1, "modelUsage": {"m1": {}}, "call_sha256": "c"}
    assert lt.answer_problem(ok, "m1", "c") is None
    assert lt.answer_problem({**ok, "num_turns": 2}, "m1", "c") == "turns"
    assert lt.answer_problem({**ok, "modelUsage": {"m1": {}, "m2": {}}}, "m1", "c") == "model"
    assert lt.answer_problem({**ok, "call_sha256": "d"}, "m1", "c") == "call"
    assert lt.answer_problem({"failed": True}, "m1", "c") == "failed"


def test_verdict_rule():
    assert lt.verdict("L1", 29, 0.1, 0.9, 0.3).startswith("◯ мало")
    assert lt.verdict("L1", 80, -0.9, -0.1, -0.5) == "✗"
    assert lt.verdict("L1", 80, 0.05, 0.9, 0.2).startswith("✓ попередній")
    assert lt.verdict("L1", 80, 0.05, 0.9, -0.01).startswith("◯ плюс лише на хвості")
    assert lt.verdict("L1", 80, -0.2, 0.5, 0.1) == "◯ чекаємо L2"
    assert lt.verdict("L2", 150, 0.05, 0.6, 0.1, 0.2) == "✓"
    assert lt.verdict("L2", 150, 0.05, 0.6, 0.1, -0.1).startswith("◯")
    assert lt.verdict("L2", 150, -0.1, 0.4, 0.1, 0.2) == "◯ E[R] ≥ +0.40R відкинуто"
    with pytest.raises(ValueError):
        lt.verdict("L3", 1, 0, 0, 0)


def test_drop_top_abs_and_net_bps():
    assert lt.drop_top_abs([0.1, -5.0, 3.0, 0.2, 4.0], 3) == [0, 3]
    assert lt.drop_top_abs([1.0, -1.0], 3) == []
    assert lt.net_bps(-1.0, 0.40) == pytest.approx(-40.0)  # a full stop at 0.40 % = -40 bp of notional


def test_cost_r_slippage_hits_only_stop_and_time_exits():
    stop = [ssf.Fill(M + 1, 99.6, 1.0, "stop")]
    tgt = [ssf.Fill(M + 1, 100.8, 1.0, "t1")]
    base = lt.cost_r(100.0, 0.004, stop, lt.BYBIT_TAKER)
    assert lt.cost_r(100.0, 0.004, stop, lt.BYBIT_TAKER, slip=0.0002) - base == pytest.approx(0.0002 * 99.6 / 0.4)
    assert lt.cost_r(100.0, 0.004, tgt, lt.BYBIT_TAKER, slip=0.0002) == pytest.approx(lt.cost_r(100.0, 0.004, tgt, lt.BYBIT_TAKER))


def test_design_effect_is_about_one_for_independent_trades_and_large_for_day_clusters():
    rng = np.random.default_rng(3)
    days = list(range(60))
    iid = [(d, float(x)) for d in days for x in rng.normal(0, 1, 4)]
    assert 0.6 < lt.design_effect_trades(days, iid, n_boot=4000)["design_effect"] < 1.5
    shocks = rng.normal(0, 1, 60)
    clustered = [(d, float(shocks[d] + x)) for d in days for x in rng.normal(0, 0.1, 4)]
    assert lt.design_effect_trades(days, clustered, n_boot=4000)["design_effect"] > 2.5


# ---------------------------------------------------------------- round 2 of critic B 28.12


@pytest.fixture(scope="module")
def vlt():
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    import verify_savage_llm_trader as mod

    return mod


def test_open_wall_deficit():
    assert lt.open_wall_deficit((3, 2), (3, 2), 0) == (0, False)
    assert lt.open_wall_deficit((1, 0), (0, 0), 0) == (1, True)  # a wall in memory at m, no stored event
    assert lt.open_wall_deficit((1, 0), (0, 0), 1) == (1, False)  # may be a withdrawn wall younger than 5 s
    assert lt.open_wall_deficit((2, 5), (4, 1), 3) == (4, True)  # per side: a bid surplus does not hide the ask deficit
    assert lt.open_wall_deficit((None, 0), (0, 0), 9) == (None, True)


def test_wall_age_is_labelled_as_seen_by_the_collector():
    """N4: a restart before m resets the age; the label says so."""
    assert "вік — з моменту, коли колектор її побачив" in lt.render_snapshot(lt.build_snapshot(inputs(flat_bars())))


_OPEN_STORES: list[sqlite3.Connection] = []


@pytest.fixture(autouse=True)
def _close_stores():
    yield
    while _OPEN_STORES:
        _OPEN_STORES.pop().close()


def _store(minutes_by_venue: dict[str, range | list[int]], events: list[tuple]) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    _OPEN_STORES.append(con)
    con.execute(
        "CREATE TABLE book_depth_minute (venue TEXT, symbol TEXT, ts INTEGER, walls_bid INTEGER, walls_ask INTEGER, short_walls INTEGER)"
    )
    con.execute(
        "CREATE TABLE book_wall_event (venue TEXT, symbol TEXT, side TEXT, price REAL, open_ms INTEGER, close_ms INTEGER, size_open REAL,"
        " size_max REAL, reason TEXT)"
    )
    for venue, mins in minutes_by_venue.items():
        con.executemany("INSERT INTO book_depth_minute VALUES (?, 'BTCUSDT', ?, 0, 0, 0)", [(venue, k * 60) for k in mins])
    con.executemany("INSERT INTO book_wall_event VALUES (?, 'BTCUSDT', ?, ?, ?, ?, ?, ?, ?)", events)
    return con


def test_db_walls_coverage_and_walls_lost_by_a_quick_restart(vlt):
    """N-B1 / N6: every minute row present, but the collector held a bid wall at m with no stored event (lost at a restart
    after m) -> open walls "даних нема"; the same with a stored event -> shown; gaps before / after m as before."""
    t = M * 60_000
    full = range(M - 60, M + 1440)
    con = _store(
        {"binanceusdm": full, "bybit": full, "binance": [k for k in full if k != M - 30]},
        [("bybit", "bid", REF * 0.998, t - 600_000, t + 3_600_000, 40.0, 60.0, "withdrawn")],
    )
    con.execute("UPDATE book_depth_minute SET walls_bid = 1 WHERE ts = ? AND venue IN ('binanceusdm', 'bybit')", (M * 60,))
    walls, ok, cov, deficit, _ = vlt.db_walls(con, M)
    # round 3 (T-B1): the USD-M restart is the process's, so Bybit's open walls are "даних нема" too
    assert cov == {"USD-M Binance": "restart_lost", "перп Bybit": lt.RESTART_PROCESS, "спот Binance": "gap_before"}
    assert deficit == {"USD-M Binance": 1, "перп Bybit": 0, "спот Binance": None}
    assert ok == {"USD-M Binance": False, "перп Bybit": False, "спот Binance": False} and walls["спот Binance"] is None
    s = lt.build_snapshot(inputs(flat_bars(), walls=walls, open_walls_ok=ok))
    text = lt.render_snapshot(s)
    assert "Стіни USD-M Binance, відкриті зараз: даних нема." in text and "Стіни спот Binance: даних нема." in text
    assert "Стіни перп Bybit, відкриті зараз: даних нема." in text
    # the next row counts one short withdrawn wall: the deficit of 1 is absorbed (no restart), but on USD-M it may be a
    # wall still open at the snapshot -> R4-B1 "deficit_unexplained" (not spread); Bybit is never verified
    con.execute("UPDATE book_depth_minute SET short_walls = 1 WHERE ts = ? AND venue = 'binanceusdm'", ((M + 1) * 60,))
    walls, ok, cov, _, _ = vlt.db_walls(con, M)
    assert (cov["USD-M Binance"], cov["перп Bybit"], ok["USD-M Binance"], ok["перп Bybit"]) == (
        lt.DEFICIT_UNEXPLAINED,
        lt.UNVERIFIED,
        False,
        False,
    )
    assert lt.build_snapshot(inputs(flat_bars(), walls=walls, open_walls_ok=ok))["walls"]["перп Bybit"]["open"] is None
    con.execute("DELETE FROM book_depth_minute WHERE ts = ? AND venue = 'bybit'", ((M + 700) * 60,))
    _, ok2, cov2, _, _ = vlt.db_walls(con, M)
    assert cov2["перп Bybit"] == "gap_after" and ok2["перп Bybit"] is False
    con.execute("DELETE FROM book_depth_minute WHERE venue = 'binance'")
    assert vlt.db_walls(con, M)[2]["спот Binance"] == "no_rows"


def test_process_wide_coverage():
    cov = {"a": "ok", "b": "ok", "c": "gap_after"}
    ok = {"a": True, "b": True, "c": False}
    assert lt.process_wide_coverage(cov, ok, ("b",)) == (
        {"a": "ok", "b": lt.UNVERIFIED, "c": "gap_after"},
        {"a": True, "b": False, "c": False},
    )
    cov2, ok2 = lt.process_wide_coverage({**cov, "c": "restart_lost"}, ok, ())
    assert cov2 == {"a": lt.RESTART_PROCESS, "b": lt.RESTART_PROCESS, "c": "restart_lost"} and not any(ok2.values())
    assert lt.process_wide_coverage(cov, ok, ()) == (cov, ok)  # inputs not mutated, nothing to change


def test_db_walls_bybit_deficit_hidden_by_short_walls_is_no_data_after_a_usdm_restart(vlt):
    """T-B1 (critic's case): Bybit next row short_walls 100, deficit 5 (its own check passes), restart_lost on USD-M in
    the same event -> Bybit open walls "даних нема"; spot, otherwise ok, too."""
    full = range(M - 60, M + 1440)
    con = _store({"binanceusdm": full, "bybit": full, "binance": full}, [])
    con.execute("UPDATE book_depth_minute SET walls_bid = 1 WHERE ts = ? AND venue = 'binanceusdm'", (M * 60,))
    con.execute("UPDATE book_depth_minute SET walls_bid = 3, walls_ask = 2 WHERE ts = ? AND venue = 'bybit'", (M * 60,))
    con.execute("UPDATE book_depth_minute SET short_walls = 100 WHERE ts = ? AND venue = 'bybit'", ((M + 1) * 60,))
    _, ok, cov, deficit, _ = vlt.db_walls(con, M)
    assert deficit == {"USD-M Binance": 1, "перп Bybit": 5, "спот Binance": 0}
    assert cov == {"USD-M Binance": "restart_lost", "перп Bybit": lt.RESTART_PROCESS, "спот Binance": lt.RESTART_PROCESS}
    assert not any(ok.values())


def test_db_walls_a_wall_living_past_the_horizon_makes_open_walls_unknown(vlt):
    """T-B4: a recovered wall open at m that closed after m + 24 h is not shown, so the rest of the open list is not shown
    either ("long_open"); the deficit check counts it (deficit 0). Without it the venue is "ok"."""
    t = M * 60_000
    full = range(M - 60, M + 1440)
    long_wall = ("binanceusdm", "ask", REF * 1.003, t - 600_000, t + lt.OPEN_WALL_HORIZON_MS + 60_000, 30.0, 50.0, "withdrawn")
    short_wall = ("binanceusdm", "bid", REF * 0.997, t - 600_000, t + 3_600_000, 30.0, 50.0, "withdrawn")
    con = _store({"binanceusdm": full, "bybit": full, "binance": full}, [long_wall, short_wall])
    con.execute("UPDATE book_depth_minute SET walls_bid = 1, walls_ask = 1 WHERE ts = ? AND venue = 'binanceusdm'", (M * 60,))
    walls, ok, cov, deficit, _ = vlt.db_walls(con, M)
    assert (cov["USD-M Binance"], ok["USD-M Binance"], deficit["USD-M Binance"]) == (lt.LONG_OPEN, False, 0)
    assert cov["спот Binance"] == "ok" and cov["перп Bybit"] == lt.UNVERIFIED  # long_open is per venue, not a restart
    assert [w.side for w in walls["USD-M Binance"]] == ["bid"]  # the long wall is outside the shown window
    con.execute("DELETE FROM book_wall_event WHERE side = 'ask'")
    con.execute("UPDATE book_depth_minute SET walls_ask = 0 WHERE venue = 'binanceusdm'")
    assert vlt.db_walls(con, M)[2]["USD-M Binance"] == "ok"


def test_strict_deficit_status():
    assert lt.strict_deficit_status(3, True, True) == "restart_lost"
    assert lt.strict_deficit_status(3, True, False) == "restart_lost"
    assert lt.strict_deficit_status(1, False, True) == lt.DEFICIT_UNEXPLAINED
    assert lt.strict_deficit_status(1, False, False) is None  # Bybit: allowance stands (then "unverified")
    assert lt.strict_deficit_status(0, False, True) is None
    # R5-B1: exact per-side match on a strict venue; a surplus on any side -> no data; Bybit ignores it
    assert lt.strict_deficit_status(0, False, True, 1) == lt.SURPLUS_UNEXPLAINED
    assert lt.strict_deficit_status(0, False, False, 1) is None
    assert lt.strict_deficit_status(0, False, True, 0) is None
    assert lt.strict_deficit_status(1, False, True, 1) == lt.DEFICIT_UNEXPLAINED
    assert lt.strict_deficit_status(5, True, True, 1) == "restart_lost"
    assert lt.future_dependent({"a": "ok", "b": lt.UNVERIFIED, "c": "restart_lost", "d": lt.RESTART_PROCESS}) is False
    assert lt.future_dependent({"a": lt.LONG_OPEN}) and lt.future_dependent({"a": "ok", "b": lt.DEFICIT_UNEXPLAINED})
    assert lt.future_dependent({"a": "ok", "b": lt.SURPLUS_UNEXPLAINED})


def test_open_wall_surplus():
    assert lt.open_wall_surplus((3, 2), (3, 2)) == 0
    assert lt.open_wall_surplus((1, 0), (2, 0)) == 1  # the deficit clip would call this 0
    assert lt.open_wall_surplus((2, 5), (4, 1)) == 2  # per side: the ask deficit does not offset the bid surplus
    assert lt.open_wall_surplus((0, 0), (2, 1)) == 3
    assert lt.open_wall_surplus((None, 0), (0, 0)) is None


def test_db_walls_surplus_on_a_side_is_no_data_on_usdm_only(vlt):
    """R5-B1: USD-M row bid 1, two restored bid walls (deficit 0 after the per-side clip) -> "surplus_unexplained", open
    walls "даних нема", not spread to spot (exact match there); an exact match on USD-M -> "ok"."""
    t = M * 60_000
    full = range(M - 60, M + 1440)
    bid = ("binanceusdm", "bid", REF * 0.997, t - 30_000, t + 20_000, 30.0, 50.0, "out_of_view")
    bid2 = ("binanceusdm", "bid", REF * 0.996, t - 20_000, t + 30_000, 30.0, 50.0, "out_of_view")
    spot = ("binance", "ask", REF * 1.002, t - 600_000, t + 3_600_000, 30.0, 50.0, "withdrawn")
    con = _store({"binanceusdm": full, "bybit": full, "binance": full}, [bid, bid2, spot])
    con.execute("UPDATE book_depth_minute SET walls_bid = 1 WHERE ts = ? AND venue = 'binanceusdm'", (M * 60,))
    con.execute("UPDATE book_depth_minute SET walls_ask = 1 WHERE ts = ? AND venue = 'binance'", (M * 60,))
    walls, ok, cov, deficit, surplus = vlt.db_walls(con, M)
    assert deficit == {"USD-M Binance": 0, "перп Bybit": 0, "спот Binance": 0}
    assert surplus == {"USD-M Binance": 1, "перп Bybit": 0, "спот Binance": 0}
    assert cov == {"USD-M Binance": lt.SURPLUS_UNEXPLAINED, "перп Bybit": lt.UNVERIFIED, "спот Binance": "ok"}
    assert ok == {"USD-M Binance": False, "перп Bybit": False, "спот Binance": True}
    text = lt.render_snapshot(lt.build_snapshot(inputs(flat_bars(), walls=walls, open_walls_ok=ok)))
    assert "Стіни USD-M Binance, відкриті зараз: даних нема." in text
    assert "Стіни спот Binance, відкриті зараз: даних нема." not in text
    # exact per-side match (row bid 2 = restored bid 2) -> "ok"
    con.execute("UPDATE book_depth_minute SET walls_bid = 2 WHERE ts = ? AND venue = 'binanceusdm'", (M * 60,))
    _, ok, cov, deficit, surplus = vlt.db_walls(con, M)
    assert (cov["USD-M Binance"], ok["USD-M Binance"], deficit["USD-M Binance"], surplus["USD-M Binance"]) == ("ok", True, 0, 0)
    # a surplus on Bybit is ignored (its own check has no power; "unverified" anyway)
    con.execute(
        "INSERT INTO book_wall_event VALUES ('bybit', 'BTCUSDT', 'bid', ?, ?, ?, 30.0, 50.0, 'withdrawn')",
        (REF * 0.99, t - 60_000, t + 60_000),
    )
    _, _, cov, _, surplus = vlt.db_walls(con, M)
    assert surplus["перп Bybit"] == 1 and cov["перп Bybit"] == lt.UNVERIFIED and cov["USD-M Binance"] == "ok"


def test_run_score_counts_future_dependent_events_and_the_ledger(vlt, tmp_path, monkeypatch):
    """R5-N1: run_score on synthetic answers. One entry event has "даних нема" that depends on the future: it is counted
    in ``future_dependent_no_data`` and the subsample without it has n - 1; the ledger totals come from the model ledger."""
    import argparse

    days = [date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6)]
    model_id, csha = "claude-test-model", "c" * 64
    monkeypatch.setattr(vlt, "load_run_reg", lambda: {"model_ids": {"sonnet": model_id}, "call_sha256": csha})
    bars_by_day = {}
    for d in days:
        m0 = int(datetime(d.year, d.month, d.day, 15, 0, tzinfo=UTC).timestamp()) // 60
        end = ssf.session_end_minute(d)
        rows = {k: [100.0 + 0.001 * (k - m0)] * 4 for k in range(m0 - 120, end + 10)}
        for k in rows:  # a little range so every bar has high > low
            o = rows[k][0]
            rows[k] = [o, o + 0.01, o - 0.01, o]
        bars_by_day[d] = ohlc(rows)
    monkeypatch.setattr(vlt, "load_bars", lambda ds: {d: bars_by_day[d] for d in ds})
    cov_ok = {"USD-M Binance": "ok", "перп Bybit": lt.UNVERIFIED, "спот Binance": "ok"}
    recs, ans_dir = [], tmp_path / "answers" / "sonnet"
    ans_dir.mkdir(parents=True)
    enter = '{"action": "enter", "side": "long", "stop_pct": 0.4, "target_pct": 0.8, "confidence": 0.6, "why": "x"}'
    skip = '{"action": "skip", "confidence": 0.5, "why": "y"}'
    for i, d in enumerate(days):
        m0 = int(datetime(d.year, d.month, d.day, 15, 0, tzinfo=UTC).timestamp()) // 60
        cov = {**cov_ok, "USD-M Binance": lt.SURPLUS_UNEXPLAINED} if i == 1 else cov_ok
        sha = f"{i:064d}"
        src = {"USD-M Binance": "open+closed", "перп Bybit": "closed only", "спот Binance": "open+closed"}
        recs.append({"day": str(d), "m": m0, "c1_side": 1, "prompt_sha256": sha, "wall_sources": src, "collector_coverage": cov})
        ans = {
            "call_sha256": csha,
            "num_turns": 1,
            "modelUsage": {model_id: {}},
            "result": skip if i == 3 else enter,
            "at": f"2026-12-29T0{i}",
        }
        (ans_dir / f"{sha}.json").write_text(json.dumps(ans))
    (tmp_path / "snap.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    led = [{"total_cost_usd": 0.1}, {"total_cost_usd": 0.2, "timeout": True}, {"total_cost_usd": 0.05, "is_error": True}]
    (tmp_path / "answers" / "sonnet.ledger.jsonl").write_text("".join(json.dumps(x) + "\n" for x in led))
    a = argparse.Namespace(cache_dir=str(tmp_path), snapshots="snap.jsonl", model="sonnet", level=0.975)
    assert vlt.run_score(a) == 0
    out = json.loads((tmp_path / "score_sonnet_snap.jsonl.json").read_text())
    assert (out["events"], out["entries"], out["skips"], out["no_answer"], out["invalid"]) == (4, 3, 1, 0, {})
    assert out["future_dependent_no_data"] == {"events": 1, "entries": 1}
    assert out["model_taker"]["n"] == 3 and out["model_taker_without_future_dependent"]["n"] == 2
    assert out["ledger"]["attempts"] == 3 and out["ledger"]["timeouts"] == 1
    assert out["ledger"]["spent_usd"] == pytest.approx(0.35)
    # no future-dependent event: the subsample is the full sample
    recs[1]["collector_coverage"] = cov_ok
    (tmp_path / "snap.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    assert vlt.run_score(a) == 0
    out = json.loads((tmp_path / "score_sonnet_snap.jsonl.json").read_text())
    assert out["future_dependent_no_data"] == {"events": 0, "entries": 0}
    assert out["model_taker_without_future_dependent"]["n"] == 3


@pytest.mark.parametrize("deficit_walls", [1, 2])
def test_db_walls_deficit_hidden_by_short_walls_is_no_data_on_usdm_and_spot_only(vlt, deficit_walls):
    """R4-B1: USD-M / spot, next row short_walls 5, deficit 1-2 with no stored event (a wall still open at the snapshot or
    dropped by a restart after m + 24 h) -> "deficit_unexplained", open walls "даних нема"; the other Binance venue with
    deficit 0 stays "ok" (not spread, unlike restart_lost); a stored event for every wall in memory -> "ok"."""
    t = M * 60_000
    full = range(M - 60, M + 1440)
    shown = ("binance", "bid", REF * 0.997, t - 600_000, t + 3_600_000, 30.0, 50.0, "withdrawn")
    con = _store({"binanceusdm": full, "bybit": full, "binance": full}, [shown])
    con.execute("UPDATE book_depth_minute SET walls_bid = 1 WHERE ts = ? AND venue = 'binance'", (M * 60,))
    con.execute("UPDATE book_depth_minute SET walls_ask = ? WHERE ts = ? AND venue = 'binanceusdm'", (deficit_walls, M * 60))
    con.execute("UPDATE book_depth_minute SET short_walls = 5 WHERE ts = ? AND venue IN ('binanceusdm', 'binance')", ((M + 1) * 60,))
    walls, ok, cov, deficit, _ = vlt.db_walls(con, M)
    assert deficit == {"USD-M Binance": deficit_walls, "перп Bybit": 0, "спот Binance": 0}
    assert cov == {"USD-M Binance": lt.DEFICIT_UNEXPLAINED, "перп Bybit": lt.UNVERIFIED, "спот Binance": "ok"}
    assert ok == {"USD-M Binance": False, "перп Bybit": False, "спот Binance": True}
    text = lt.render_snapshot(lt.build_snapshot(inputs(flat_bars(), walls=walls, open_walls_ok=ok)))
    assert "Стіни USD-M Binance, відкриті зараз: даних нема." in text
    assert "Стіни спот Binance, відкриті зараз: даних нема." not in text
    # the same deficit on spot instead: spot is strict too, USD-M back to "ok"
    con.execute("UPDATE book_depth_minute SET walls_ask = 0 WHERE venue = 'binanceusdm'")
    con.execute("UPDATE book_depth_minute SET walls_ask = ? WHERE ts = ? AND venue = 'binance'", (deficit_walls, M * 60))
    _, ok, cov, _, _ = vlt.db_walls(con, M)
    assert (cov["спот Binance"], cov["USD-M Binance"], ok["USD-M Binance"]) == (lt.DEFICIT_UNEXPLAINED, "ok", True)
    # deficit 0 (the wall in memory is a stored event) -> "ok"
    con.execute("UPDATE book_depth_minute SET walls_ask = 0 WHERE venue = 'binance'")
    assert vlt.db_walls(con, M)[2]["спот Binance"] == "ok"


def test_failure_scope():
    assert lt.failure_scope({"is_error": False, "result": "limit"}) is None
    assert lt.failure_scope({"is_error": True, "result": "timeout 180s"}) == "prompt"
    assert lt.failure_scope({"is_error": True, "result": "some model error"}) == "prompt"
    assert lt.failure_scope({"is_error": True, "no_envelope": True, "result": "garbage"}) == "global"
    for text in (
        "Claude AI usage limit reached|1767000000",
        "Invalid API key · Please run /login",
        "API Error: 529 overloaded",
        "Connection error.",
    ):
        assert lt.failure_scope({"is_error": True, "result": text}) == "global", text


OK_ENV = {"result": '{"action": "skip"}', "is_error": False, "total_cost_usd": 0.1, "num_turns": 1, "modelUsage": {"id": {}}}
ERR_ENV = {"result": "model error", "is_error": True, "total_cost_usd": 0.0}
LIMIT_ENV = {"result": "Claude AI usage limit reached", "is_error": True, "total_cost_usd": 0.0}


def recs_of(n: int) -> list[dict]:
    return [{"day": "2026-11-03", "m": M + i, "prompt_sha256": f"s{i}", "prompt": f"p{i}"} for i in range(n)]


def scripted(script: dict[str, list[dict]]):
    calls = []

    def ask(prompt, model_id):
        calls.append(prompt)
        seq = script.get(prompt, [OK_ENV])
        return seq.pop(0) if len(seq) > 1 else seq[0]

    return ask, calls


def run_events(vlt, tmp_path, recs, ask, max_cost=25.0, **kw):
    pauses = []
    ans = tmp_path / "answers" / "sonnet"
    ans.mkdir(parents=True, exist_ok=True)
    rc = vlt.ask_events(recs, ans, tmp_path / "answers" / "sonnet.ledger.jsonl", model="sonnet", model_id="id", call_sha="c",
                        max_cost=max_cost, ask=ask, sleep=pauses.append, **kw)  # fmt: skip
    return rc, sorted(p.stem for p in ans.glob("*.json")), pauses, ans


def test_ask_events_stops_on_a_plan_limit_without_writing_failed(vlt, tmp_path):
    """N-B2: a limit / auth error is not about the prompt: stop at once, nothing written for it, the rerun continues."""
    ask, calls = scripted({"p1": [LIMIT_ENV]})
    rc, files, pauses, _ = run_events(vlt, tmp_path, recs_of(4), ask)
    assert (rc, files, pauses, calls) == (4, ["s0"], [], ["p0", "p1"])
    ask, calls = scripted({})
    rc, files, _, _ = run_events(vlt, tmp_path, recs_of(4), ask)  # the rerun asks only what is left
    assert (rc, files, calls) == (0, ["s0", "s1", "s2", "s3"], ["p1", "p2", "p3"])


def test_ask_events_failed_is_written_only_when_the_neighbour_passes(vlt, tmp_path):
    ask, calls = scripted({"p1": [ERR_ENV]})
    rc, files, pauses, ans = run_events(vlt, tmp_path, recs_of(3), ask)
    assert rc == 0 and files == ["s0", "s1", "s2"] and pauses == [30, 120] and calls.count("p1") == 3
    doc = json.loads((ans / "s1.json").read_text())
    assert doc["failed"] is True and doc["attempts"] == 3 and (doc["day"], doc["m"]) == ("2026-11-03", M + 1)


def test_ask_events_two_consecutive_failures_stop_with_neither_written(vlt, tmp_path):
    ask, _ = scripted({"p1": [ERR_ENV], "p2": [ERR_ENV]})
    rc, files, pauses, _ = run_events(vlt, tmp_path, recs_of(4), ask)
    assert (rc, files, pauses) == (4, ["s0"], [30, 120, 30, 120])


def test_ask_events_a_retry_that_passes_is_an_answer(vlt, tmp_path):
    ask, _ = scripted({"p0": [ERR_ENV, OK_ENV]})
    rc, files, pauses, ans = run_events(vlt, tmp_path, recs_of(1), ask)
    assert (rc, files, pauses) == (0, ["s0"], [30]) and json.loads((ans / "s0.json").read_text())["attempts"] == 2


def test_ask_events_cost_cap_holds_over_launches(vlt, tmp_path):
    """N-B3: the cap counts the ledger of earlier launches (also attempts whose answer was never written)."""
    led = tmp_path / "answers" / "sonnet.ledger.jsonl"
    led.parent.mkdir(parents=True)
    led.write_text(json.dumps({"prompt_sha256": "x", "attempt": 1, "total_cost_usd": 24.95}) + "\n")
    ask, calls = scripted({})
    rc, files, _, _ = run_events(vlt, tmp_path, recs_of(5), ask)
    assert (rc, files, len(calls)) == (5, ["s0"], 1)  # 24.95 < 25 -> one call, 25.05 -> stop
    assert len(led.read_text().splitlines()) == 2
    assert lt.spent_usd([{"total_cost_usd": 1.0}], [{"cost_usd_attempts": 3.0}, {"total_cost_usd": 0.5}]) == pytest.approx(3.5)


def test_ask_events_refuses_an_event_answered_under_another_prompt(vlt, tmp_path):
    """N-B5: a rebuilt snapshot of an answered event is never asked again."""
    ans = tmp_path / "answers" / "sonnet"
    ans.mkdir(parents=True)
    (ans / "old.json").write_text(json.dumps({"prompt_sha256": "old", "day": "2026-11-03", "m": M + 1, **OK_ENV}))
    ask, calls = scripted({})
    rc, _, _, _ = run_events(vlt, tmp_path, recs_of(3), ask)
    assert rc == 2 and calls == []
    assert lt.answer_conflicts(recs_of(3), {("2026-11-03", M + 1): {"old"}}) == [("2026-11-03", M + 1)]
    assert lt.answer_conflicts(recs_of(3), {("2026-11-03", M + 1): {"s1"}}) == []


@pytest.mark.parametrize("bad", [{"modelUsage": {"other": {}}}, {"modelUsage": {"id": {}, "other": {}}}, {"num_turns": 2}])
def test_ask_events_stops_on_a_valid_envelope_of_another_model_or_several_turns(vlt, tmp_path, bad):
    """T-B2: a valid envelope that answer_problem rejects as "model" / "turns" stops as global (rc 4), nothing written,
    and the next launch asks the event again."""
    ask, calls = scripted({"p1": [{**OK_ENV, **bad}]})
    rc, files, pauses, _ = run_events(vlt, tmp_path, recs_of(3), ask)
    assert (rc, files, pauses, calls) == (4, ["s0"], [], ["p0", "p1"])
    ask, calls = scripted({})
    rc, files, _, _ = run_events(vlt, tmp_path, recs_of(3), ask)
    assert (rc, files, calls) == (0, ["s0", "s1", "s2"], ["p1", "p2"])


def test_ask_events_refuses_while_another_run_holds_the_lock(vlt, tmp_path):
    """T-B3: an exclusive flock on answers/<model>/.run.lock for the whole loop; a second launch refuses (2)."""
    import fcntl

    ans = tmp_path / "answers" / "sonnet"
    ans.mkdir(parents=True)
    with (ans / ".run.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ask, calls = scripted({})
        rc, files, _, _ = run_events(vlt, tmp_path, recs_of(2), ask)
        assert (rc, files, calls) == (2, [], [])
    ask, calls = scripted({})
    assert run_events(vlt, tmp_path, recs_of(2), ask)[:2] == (0, ["s0", "s1"])  # released -> runs


def test_ask_events_never_overwrites_an_existing_answer_file(vlt, tmp_path, capsys):
    """T-B3: an answer file that appears during the call (another writer) is kept; the new answer is not written."""
    ans = tmp_path / "answers" / "sonnet"
    first = {**OK_ENV, "prompt_sha256": "s1", "day": "2026-11-03", "m": M + 1, "result": "FIRST"}

    def ask(prompt, model_id):
        if prompt == "p1":
            (ans / "s1.json").write_text(json.dumps(first))
        return OK_ENV

    rc, files, _, _ = run_events(vlt, tmp_path, recs_of(3), ask)
    assert rc == 0 and files == ["s0", "s1", "s2"]
    assert json.loads((ans / "s1.json").read_text())["result"] == "FIRST"
    assert "WARNING: s1.json already exists" in capsys.readouterr().out


def test_a_timeout_is_charged_at_the_median_valid_cost(vlt, tmp_path):
    """N8: a timed-out attempt costs the median of the valid attempts so far in the ledger (0 before any)."""
    assert lt.timeout_charge([]) == 0.0
    led = [{"total_cost_usd": 0.1}, {"total_cost_usd": 0.3}, {"total_cost_usd": 0.2}, {"total_cost_usd": 9, "is_error": True}]
    assert lt.timeout_charge(led + [{"total_cost_usd": 5, "timeout": True}]) == pytest.approx(0.2)
    tmo = {"is_error": True, "timeout": True, "result": "timeout 180s"}
    ask, _ = scripted({"p1": [tmo, OK_ENV]})
    run_events(vlt, tmp_path, recs_of(2), ask)
    rows = [json.loads(x) for x in (tmp_path / "answers" / "sonnet.ledger.jsonl").read_text().splitlines()]
    assert [(r["prompt_sha256"], r["timeout"], r["total_cost_usd"]) for r in rows] == [
        ("s0", False, 0.1),
        ("s1", True, 0.1),
        ("s1", False, 0.1),
    ]


def test_first_answers_keeps_the_first_written_answer_per_event():
    recs = [*recs_of(2), {"day": "2026-11-03", "m": M + 1, "prompt_sha256": "s1b", "prompt": "p1b"}]
    answers = {"s0": {"at": "2026-12-29T10:00"}, "s1": {"at": "2026-12-29T11:00"}, "s1b": {"at": "2026-12-29T09:00"}}
    pairs, dup = lt.first_answers(recs, answers)
    assert [r["prompt_sha256"] for r, _ in pairs] == ["s0", "s1b"] and dup == 1
    pairs, dup = lt.first_answers(recs, {"s1": {"at": "x"}})
    assert [(r["prompt_sha256"], a is not None) for r, a in pairs] == [("s0", False), ("s1", True)] and dup == 1


def test_forward_batch_days_are_append_only_and_lagged():
    days = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30), date(2027, 1, 2)]
    assert lt.forward_batch_days(days, None, date(2026, 12, 30), date(2027, 1, 1)) == days[:3]
    assert lt.forward_batch_days(days, date(2026, 12, 29), date(2027, 1, 2), date(2027, 1, 4)) == days[2:]
    with pytest.raises(ValueError):
        lt.forward_batch_days(days, None, date(2026, 12, 30), date(2026, 12, 31))  # built before D + 2
    with pytest.raises(ValueError):
        lt.forward_batch_days(days, date(2026, 12, 30), date(2026, 12, 30), date(2027, 1, 5))  # overlaps the previous
