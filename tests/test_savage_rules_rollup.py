"""Tests for scripts/savage_rules_rollup.py: a synthetic notes fixture plus regressions
on real result strings from the Savage stream notes (critic review 2026-12-22)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import savage_rules_rollup as rr  # noqa: E402

NOTES_A = {
    "live_trades": [
        {
            "asset": "BTCUSDT perp",
            "side": "long",
            "opened_on_stream": True,
            "announced_to_viewers": False,
            "entry_price": "63 600",
            "stop": 63339,
            "exit_price": 63872.0,
            "result": "stop, -1R",
        },
        {
            "asset": "BTC",
            "side": "long (re-entry)",
            "opened_on_stream": True,
            "announced_to_viewers": "before the fill: 'беру'",
            "result_R": 2.0,
            "result": "TP 1:2",
        },
        {"asset": "ETH", "side": "short", "opened_on_stream": True, "announced_to_viewers": True, "result": "BE (0R) after 1:1"},
        {"asset": "ETH", "side": "short", "opened_on_stream": True, "result": "null; MFE +1.4R"},
        {"asset": "SOL", "side": "long", "opened_on_stream": False, "result": "TP"},
    ],
    "rules_stated": [{"rule": "Не входити перед FOMC", "t": "52:25"}],
    "factors": [{"factor": "дельта ліквідності біди-аски за 3 дні", "t": "10:00"}],
    "words_vs_actions": [{"t": "1:00:00", "note": "сказав без FOMC, але увійшов перед FOMC"}],
}
NOTES_B = {
    "live_trades": [
        {"asset": "NEARUSDT", "side": "short", "result": "part fix + BE"},
        {"asset": "NEARUSDT", "side": "short", "opened_on_stream": None, "result": "TP"},
    ],
    "rules": ["Беззбиток одразу після 1:1"],
}
MD_B = "# Stream\n\n## Правила, сказані прямо\n- Чекаю закріплення 5m над рівнем [12:00].\n\n## Угоди\nFOMC тут не правило.\n"


@pytest.fixture
def res():
    return rr.rollup({"aaa": NOTES_A, "bbb": NOTES_B}, {"bbb": MD_B})


def test_trade_classification(res):
    by = {(t["stream"], t["i"]): t for t in res["trades"]}
    assert by[("aaa", 0)]["outcome"] == "loss" and by[("aaa", 0)]["r_said"] == -1.0
    assert by[("aaa", 1)]["outcome"] == "win" and by[("aaa", 1)]["r_said"] == 2.0
    assert by[("aaa", 2)]["outcome"] == "be" and by[("aaa", 2)]["r_said"] == 0.0
    # a hypothetical MFE in a null result is not his R
    assert by[("aaa", 3)]["outcome"] == "null" and by[("aaa", 3)]["r_said"] is None
    assert by[("aaa", 0)]["asset"] == "BTC" and by[("bbb", 0)]["asset"] == "NEAR"
    assert by[("aaa", 1)]["side"] == "long"
    assert by[("aaa", 0)]["full_prices"] is True
    assert by[("bbb", 0)]["opened_live"] == "unknown" and by[("bbb", 0)]["outcome"] == "win"
    assert by[("bbb", 0)]["opened_live_raw"] == "no_key" and by[("bbb", 1)]["opened_live_raw"] == "null"
    assert res["opened_live_unknown_why"] == {"no_key": 1, "null": 1}


def test_live_stats(res):
    live = res["live"]
    assert live["n"] == 4  # the SOL trade was opened before the stream, NEAR is unknown
    assert live["outcomes"] == {"loss": 1, "win": 1, "be": 1, "null": 1}
    assert live["win_share_of_known"] == pytest.approx(1 / 3, abs=1e-3)
    assert live["announced"] == {"no": 1, "yes": 2, "unknown": 1}
    assert live["n_r_said"] == 3
    assert live["n_r_said_by_outcome"] == {"win": 1, "be": 1, "loss": 1, "null": 0}
    assert live["loss_full_stop"] == 1 and live["loss_other"] == 0
    assert live["mean_r_said_descriptive"] == pytest.approx(1 / 3, abs=1e-3)
    # null filled with -0.3 / 0.0: (-1 + 2 + 0 - 0.3) / 4 and (-1 + 2 + 0 + 0) / 4
    assert live["mean_r_range_filled"] == pytest.approx([0.175, 0.25], abs=1e-3)
    assert "ci95_r_said" not in live
    assert live["n_full_prices"] == 1
    assert live["n_streams"] == 1 and live["n_ideas"] == 4
    assert res["live_or_unknown"]["n"] == 6
    assert res["by_asset_side"]["ETH/short"]["n"] == 2


def test_rule_counts(res):
    rules = {r["rule"]: r for r in res["rules"]}
    ev = rules["event_no_trade"]
    # stated in stream aaa only: the md 'Угоди' section of bbb is not a rule section
    assert ev["streams_rule"] == 1 and ev["streams_divergence"] == 1
    assert ev["examples"][0].startswith("aaa [52:25]")
    assert rules["liquidity_delta"]["streams_factor"] == 1
    assert rules["close_confirmation"]["streams_rule"] == 1  # from the md rule section
    assert rules["breakeven"]["streams_rule"] == 1
    # 'BE (0R) after 1:1' sits in the result field: a word of the result is not rule use
    assert rules["min_rr"]["live_trades_word_outside_result"] == 0
    assert rules["breakeven"]["live_trades_word_outside_result"] == 0


# Real result strings (docs/library/savage-streams, notes.json), classifier only, no overrides.
@pytest.mark.parametrize(
    ("trade", "cls", "r"),
    [
        ({"result": "closed at BE, below 1R [1:36:38]"}, "be", 0.0),  # wxy534VrAok #3
        (
            {"label": "BTC long #4 63 600, 2 BTC, BE after ~1:1", "result": "BE (≈0R, minus fee), inferred; MFE ≈ +1.04R (63 872.0)"},
            "be",
            0.0,
        ),  # uIZUh1WtxLk #3
        ({"result": "BE (+13.6 USD/BTC gross, ~0 net)"}, "be", 0.0),  # KZ9_8cj-_x4 #3
        ({"result": "BE, +3 USD"}, "be", 0.0),  # aVUKfe99u-w #0
        (
            {"result": "Texas: BE +7.5 filled at +5.5 USD ('[1:26:47] безубыток был плюс 7,5. Вот оно закрыло позицию плюс 5,5 долларов')"},
            "be",
            0.0,
        ),  # 25iQ_Qy_pqc #0
        (
            {"result": "BE (whole remaining 0.88 BTC); add-on leg ~ -139 USD/BTC x 0.44 = -61 USD, net ~ +12 USD before fees"},
            "be",
            0.0,
        ),  # EdyDaa_wFUg #0
        (
            {
                "result_said": "'Зона сопротивления пока не пускает' [17:15]; 'не судьба сегодня позицию забрать, наверное' [20:01]"
                " — closed without profit; no price"
            },
            "be",
            0.0,
        ),  # RD56CpXzrOg #2
        (
            {
                "exit": "'Не, тут я вышел' [47:02] ≈14:18 (Binance 14:18-14:19 ≈82,94-83,01k)",
                "result_our_estimate": "≈−0.1R (exit ≈60-120 below the entry, 1R null)",
            },
            "loss",
            None,
        ),  # 4GM0DF6NxCI #2: small loss, R not stated by him
        (
            {
                "result_said": "stop of the first attempt was 'отбит в разы' [1:02:46] — meaning of the first attempt: stopped or tiny loss, null"
            },
            "loss",
            None,
        ),  # Kb9OQS_s9wI #1
        (
            {"result": "open at the end of the stream (≈16:14 UTC), BE stop not hit by 16:30; exit null"},
            "null",
            None,
        ),  # Kui0Ugu_86Y #1: open at the end
        (
            {"result_said": "Ну вот 2R. Есть такое дело... Ровно два R трейдик. Больше мне от него и не нужно. [56:53]"},
            "win",
            2.0,
        ),  # pILeHrggY7s #1
        ({"result": "part fix + BE"}, "win", None),
        (
            {"result": "TradeLocker 'Summary: Today Total P&L: $436.56' (56:27) = +0.87 % of 50k = +1.75R at the stated 0.5 % risk"},
            "win",
            None,
        ),  # DgRT6AkHCbM #0: a day total is not the R of the trade
    ],
)
def test_real_result_strings(trade, cls, r):
    got = rr.outcome(trade)
    assert got == cls
    assert rr.r_said(trade, got) == r


def test_overrides_are_applied():
    notes = {"live_trades": [{"opened_on_stream": True, "result": "BE, below 1R"}] * 4}
    out = rr.rollup({"wxy534VrAok": notes}, {})
    by = {t["i"]: t for t in out["trades"]}
    assert by[0]["outcome"] == "win" and by[0]["overridden"]  # partial + rest BE (md row 1)
    assert by[1]["outcome"] == "be" and not by[1]["overridden"]
    assert by[3]["outcome"] == "be" and by[3]["r_said"] == 0.0


@pytest.mark.parametrize(
    ("raw", "state"),
    [
        ("yes, in the same segment, after the fact", "no"),
        ("[34:49] only after the fact", "no"),
        ("at the moment of entry: 'тапнул'", "at_entry"),
        ("before the fill: 'беру', said again after the entry", "yes"),
        ("yes: 'я вам после скажу' after", "yes"),
        (True, "yes"),
        (None, "unknown"),
    ],
)
def test_announced(raw, state):
    assert rr.announced({"announced_to_viewers": raw}) == state


def test_announced_fallback_keys():
    assert rr.announced({"announced": True}) == "yes"
    assert rr.announced({"announced_before_entry": "no: the fill is in the silent intro"}) == "no"


def test_idea_grouping():
    base = {"stream": "s", "asset": "BTC", "side": "long"}
    rows = [
        {**base, "i": 0, "_entry_min": 13 * 60 + 54},
        {**base, "i": 1, "_entry_min": 14 * 60 + 0},  # 6 min later, other account: same idea
        {**base, "i": 2, "_entry_min": 14 * 60 + 30},
        {**base, "i": 3, "_entry_min": None},  # no time: stays separate
        {**base, "i": 4, "side": "short", "_entry_min": 13 * 60 + 55},
    ]
    assert rr.idea_ids(rows) == ["s#0", "s#0", "s#2", "s#3", "s#4"]
    assert rr.entry_minute({"entry_time_utc": "≈2026-09-08T14:00-14:03Z"}) == 14 * 60
    assert rr.entry_minute({"entry_time_utc": "≈15:41 (38:29 = 15:41:20)"}) == 15 * 60 + 41
    assert rr.entry_minute({"entry_time_utc": None}) is None


def test_r_range_and_median_analytic():
    rows = [
        {"outcome": "win", "r_said": None},
        {"outcome": "be", "r_said": 0.0},
        {"outcome": "loss", "r_said": None},
        {"outcome": "null", "r_said": None},
    ]
    lo, hi = rr.r_range(rows)
    assert lo == pytest.approx((0.5 + 0 - 1.0 - 0.3) / 4)
    assert hi == pytest.approx((1.2 + 0 - 0.1 + 0.0) / 4)
    assert rr.r_range([]) is None
    assert rr.median([3.0, 1.0, 2.0]) == 2.0 and rr.median([1.0, 2.0]) == 1.5 and rr.median([]) is None


def test_account_tag():
    assert rr.account({"venue": "Texaris (TradeLocker x2, CFD feed)"}) == "tradelocker"
    assert rr.account({"venue": "Bybit (USDT perp, 3 BTC) + TradeLocker (Texas prop)"}) == "both"
    assert rr.account({"venue": None}) == "null"


def test_load_and_main(tmp_path, monkeypatch):
    sd = tmp_path / "streams" / "aaa"
    sd.mkdir(parents=True)
    (sd / "notes.json").write_text(json.dumps(NOTES_A, ensure_ascii=False), encoding="utf-8")
    md = tmp_path / "md"
    md.mkdir()
    (md / "2026-12-01--bbb.md").write_text(MD_B, encoding="utf-8")
    out = tmp_path / "out.json"
    argv = ["x", "--streams-dir", str(tmp_path / "streams"), "--md-dir", str(md), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    rr.main()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["n_streams_notes"] == 1 and data["n_streams_md"] == 1
    assert data["trade_rows"] == 5
