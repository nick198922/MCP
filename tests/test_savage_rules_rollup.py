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


def test_trade_context_skips_second_batch_result_fields():
    t = {"side": "long", "entry_basis": "FVG retest", "notion": "Part fix, лімітна підтримка", "outcome": "BE", "result_r": "0"}
    assert rr.trade_context(t) == "long FVG retest"
    assert rr.trade_context({"exit_price": 1, "label": "BE", "management": "BE after 1:1"}) == "BE after 1:1"


def test_rule_coverage_denominators():
    cov = rr.rule_coverage({"aaa": NOTES_A, "bbb": NOTES_B, "ccc": {"live_trades": [], "factors": []}}, {"bbb": MD_B})
    # rules: aaa (notes), bbb (notes + md); factors: aaa only (empty list in ccc does not count);
    # divergence: aaa only
    assert cov == {"n_streams": 3, "with_rules": 2, "with_factors": 1, "with_divergence": 1}


def test_rule_counts_by_batch_partition_streams():
    notes = {"aaa": NOTES_A, "bbb": NOTES_B, "ccc": {"known_factors_restated": [{"f": "FOMC окремо", "t": "1:00"}]}}
    res = rr.rollup(notes, {"bbb": MD_B}, {"first": {"aaa"}, "second": {"bbb", "ccc"}})
    total = {r["rule"]: r for r in res["rules"]}
    first = {r["rule"]: r for r in res["rules_by_batch"]["first"]["rules"]}
    second = {r["rule"]: r for r in res["rules_by_batch"]["second"]["rules"]}
    # stream sets are disjoint, so batch counts add up to the total
    for key in total:
        for col in ("streams_rule", "streams_factor", "streams_divergence", "live_trades_word_outside_result"):
            assert first[key][col] + second[key][col] == total[key][col]
    # the new factor key is read
    assert second["event_no_trade"]["streams_factor"] == 1 and first["event_no_trade"]["streams_factor"] == 0
    assert res["rules_by_batch"]["first"]["n_live_trades"] == 4
    assert res["rules_by_batch"]["second"]["coverage"]["with_factors"] == 1
    assert "examples" not in first["event_no_trade"]


def test_rules_only_era_share_ignores_factor_field():
    notes = {
        "s1": {"date": "2026-08-01", "rules_stated": ["POC — опір"]},
        "s2": {"date": "2026-08-02", "factors": [{"f": "POC", "t": "1:00"}]},
        "s3": {"date": "2026-08-03", "rules_stated": ["інше"]},
        "s4": {"date": "2026-08-04"},
    }
    res = rr.rollup(notes, {})
    assert res["rules_by_era_stream_share"]["poc_profile_block"]["2026-07..12"] == pytest.approx(0.5)
    assert res["rules_only_by_era_stream_share"]["poc_profile_block"]["2026-07..12"] == pytest.approx(0.25)


def test_first_batch_counts_ignore_later_streams():
    """Counters of the first batch do not change when streams of a later batch are added or edited."""
    base = {"aaa": NOTES_A}
    a = rr.rollup(base, {}, {"first": {"aaa"}})
    later = {
        "rules_stated": ["FOMC: не торгую", "POC — опір"],
        "live_trades": [{"side": "long", "opened_on_stream": True, "entry_basis": "POC"}],
    }
    b = rr.rollup({**base, "zzz": later}, {"zzz": MD_B}, {"first": {"aaa"}, "second": {"zzz"}})
    assert a["rules_by_batch"]["first"] == b["rules_by_batch"]["first"]
    assert {r["rule"]: r["streams_rule"] for r in b["rules_by_batch"]["second"]["rules"]}["poc_profile_block"] == 1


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
    # No labels here: the real batch-1 CSV refers to streams that this fixture does not have.
    argv = ["x", "--streams-dir", str(tmp_path / "streams"), "--md-dir", str(md), "--out", str(out), "--labels", str(tmp_path / "none.csv")]
    monkeypatch.setattr(sys, "argv", argv)
    rr.main()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["n_streams_notes"] == 1 and data["n_streams_md"] == 1
    assert data["trade_rows"] == 5
    assert data["gaps"] == [] and data["archive_rows"] == 0


# --- C2: second-batch schema (rows 113+), periods, CIs (real strings from the notes, 26.12) ---


@pytest.mark.parametrize(
    "trade, cls",
    [
        ({"result": "SL -0.5 % (row 163)"}, "loss"),
        ({"result": "13 EUR NY Short SL −0.5 % rr 2.8"}, "loss"),
        ({"result_notion": "BE (row 167)"}, "be"),
        ({"notion": "10 XAU NY Long TP +1.2 % rr 1.2"}, "win"),
        ({"outcome": "Notion 410 'Part fix' +0.4 % ('первый таргет'). UM: T1 15:26"}, "win"),
        ({"result": "SL: Notion 306 -0.5 % edited 15:24:52"}, "loss"),
        # MFE clause must not hide the journal tag after the arrow.
        ({"outcome": "UM stop 6.637 at 17:13 UTC (after the stream, MFE 0.47 R) -> Notion 315 SL"}, "loss"),
        # 'null ...' lead with a journal result behind it.
        ({"result": "null on the stream; Notion 248 Part fix +0.7 % (after the stream)"}, "win"),
        # BE next to a target-1 / partial fix is the remainder: a win (v1 definition).
        ({"result": "T1 + BE (Notion 266, +1.2 %); not separable from the 25.02 add"}, "win"),
        ({"result": "partial +0.4 %, remainder BE (Notion 421, result +0.004)"}, "win"),
        ({"result": "Part fix, BE, +0.35 % (row 134)"}, "win"),
        # Our 1m reconstruction without a journal tag is not his result.
        ({"outcome": "on air UM high 0.4174 at 15:00 (+0.54 R); after the stream high 0.4178"}, "null"),
        ({"outcome": "after the stream on Bybit: stop never touched on 12.06; 1 R 0.03000 at 18:03"}, "null"),
        ({"outcome": "UM: MFE 0.74 R (low ≈2.481), T1 not touched -> BE", "result_r": "0.0"}, "be"),
        ({"result": "75 % fixed on air ('Я по 75% посрезал' [1:17:16]); remainder null"}, "win"),
        # v1 field present: second-batch fields are ignored (v1 rows keep their class).
        ({"result": "not reported", "outcome": "UM: 79 000 reached (+1.09R)"}, "null"),
    ],
)
def test_second_batch_outcomes(trade, cls):
    assert rr.outcome(trade) == cls


def test_second_batch_fields():
    assert rr.norm_asset("BERAUSDT perp (Bybit card)") == "BERA"
    t = {"symbol": "NMRUSDT perp", "side": "short", "opened_on_stream": "True", "outcome": "Notion 417 BE"}
    res = rr.rollup({"s1": {"date": "2025-07-01", "live_trades": [t]}}, {})
    row = res["trades"][0]
    assert row["asset"] == "NMR" and row["opened_live"] == "yes" and row["era"] == "2025-06..09"
    assert row["outcome"] == "be" and row["source"] == "journal" and row["r_said"] == 0.0
    assert rr.announced({"announced_before_entry": "after_entry"}) == "no"
    assert rr.announced({"announced_before_entry": "at_entry"}) == "at_entry"
    assert rr.announced({"announced_before_entry": "before_entry_condition"}) == "yes"
    assert rr._num_r({"result_r": "0.0"}) == 0.0 and rr._num_r({"result": "TP", "result_r": "1.2"}) is None
    assert rr.result_source({"outcome": "UM: back above entry"}) == "um"
    assert rr.result_source({"result": "TP 1:2"}) == "words"


def test_era_and_gaps():
    assert rr.era_of("2025-06-01") == "2025-06..09" and rr.era_of("2025-09-30T14:00") == "2025-06..09"
    assert rr.era_of("2026-12-24") == "2026-07..12" and rr.era_of("2025-01-31") is None and rr.era_of(None) is None
    assert rr.gaps(["a", "b", "c"], {"a", "c"}) == [[2, "b"]]


def test_wilson_and_two_prop_analytic():
    lo, hi = rr.wilson(5, 10)
    assert lo == pytest.approx(0.2366, abs=1e-3) and hi == pytest.approx(0.7634, abs=1e-3)
    assert rr.wilson(0, 0) is None
    # Pooled z: 0.6 vs 0.4 with n = 50 each -> 0.2 / sqrt(0.25 * 0.04) = 2.0.
    assert rr.two_prop_z(30, 50, 20, 50) == pytest.approx(2.0)
    assert rr.two_prop_z(1, 0, 1, 1) is None


def test_cluster_bootstrap_keeps_streams_whole():
    # Two streams with identical within-stream shares: every resample has share 0.5.
    rows = [("a", True), ("a", False), ("b", True), ("b", False)]
    assert rr.cluster_boot_share(rows, reps=200) == (0.5, 0.5)
    assert rr.cluster_boot_share([("a", True)]) is None
    lo, hi = rr.cluster_boot_share([("a", True)] * 3 + [("b", False)] * 3 + [("c", True), ("c", False)], reps=500)
    assert 0.0 <= lo < 0.5 < hi <= 1.0


# --- C2 fix round (critic review 26.12): real strings from the second-batch notes ---


@pytest.mark.parametrize(
    "trade, state",
    [
        # Words at the fill are not 'before the entry'.
        ({"announced": "yes, in the moment (no levels)"}, "at_entry"),
        ({"announced": "yes, in the moment ('Я открыл позицию' [20:29])"}, "at_entry"),
        (
            {
                "announced": "yes, seconds before entry, without coin name or levels: 'я вот это попробую зажать' [56:41]; after: 'Один зажал'"
            },
            "at_entry",
        ),
        ({"announced_before_entry": "37 s before, no prices: 'LQT. Этот мне ещё нравится'"}, "at_entry"),
        # A boolean flag is checked against its companion note.
        ({"announced_before_entry": True, "announcement": "at the moment of entry: 'Еврик, пробую' [1:08:00]"}, "at_entry"),
        (
            {"announced_to_viewers": True, "announce_note": "'Вроде позволяет, да?' [22:58] - the setup is spoken while entering"},
            "at_entry",
        ),
        ({"announced_to_viewers": True, "announcement": "«Риск 0,3-0,5. Это марж, займ. Попробую. Позицию открыл.» [1:25:02]"}, "no"),
        (
            {
                "announced_to_viewers": True,
                "announce_note": "setup described before the fill: 'Вот морфа' [50:20]; then reported in the same breath",
            },
            "yes",
        ),
        ({"announced_to_viewers": True}, "yes"),
        ({"announced_to_viewers": False, "announcement": "before"}, "no"),
        ({"announced": "silent; 'Я открыл NIR позицию' ≈5 min after the entry"}, "no"),
        ({"announced_before_entry": "null (no speech or frames at the entry)"}, "unknown"),
        # Kept: 'before' and a quote without the past tense of the fill.
        ({"announced": "yes, ≈1.5 min before, words only: 'лонг попробую зажать по BTC'"}, "yes"),
    ],
)
def test_announced_not_at_entry(trade, state):
    assert rr.announced(trade) == state


@pytest.mark.parametrize(
    "trade, cls",
    [
        # (а) a part fix of another entry / one only considered / a target only neared does not cancel BE.
        ({"result": "BE (row 127, risk 0.5 %); re-entry in the PM session after the stream - row 128 Part fix, TP +0.5 %"}, "be"),
        ({"outcome": "'Можно перевести безубыток' [1:14:21]; partial fix only considered [1:23:32]; UM back -> BE"}, "be"),
        ({"outcome": "near Target 1 at 17:25 ('Лиса возле первого таргета'); after the stream -> BE"}, "be"),
        ({"outcome": "'меня закрыло' [1:10:50] -> BE / micro loss; part of Notion 56 'сначала бу'?"}, "be"),
        # T1 + BE is a win (v1 definition).
        ({"result_notion": "BE (row 119; profit empty), note 'по итогу первый таргет'"}, "win"),
        ({"outcome": "Notion 27 BE 'дошли 1к1 и потом бу'; a small part fix ('хоть дало чуть-чуть зафиксировать')"}, "win"),
        # (б) explicit 'unresolved' about the outcome beats the journal tag; about the size it does not.
        ({"outcome": "Notion 241 TP +1.1 %, but the row contradicts the spoken BE — outcome unresolved"}, "null"),
        ({"result": "Notion 174 Part fix + BE +0.3 %; realized 496 USDT contradicts +0.3 % — unresolved"}, "win"),
        ({"result": "Notion 458: result +0.7 % (1.4R), 'Part fix, TP'. The tool gives +1.8R - mismatch with 1.4R unresolved"}, "win"),
        # (в) our estimate anywhere in the text, without a journal tag and without his words.
        ({"result": "TRU short, target hit after the stream on Binance; no Notion row | probably TP +1.26R (Binance proxy)"}, "null"),
        ({"result": "TP1 part fix (≈0.95 R on that part) on the Binance proxy; remainder unknown; no Notion row"}, "null"),
        # (г) a negated fix is not a fix.
        ({"outcome": "ничего не зафиксировал, закрыл в БУ"}, "be"),
        # A bare row id in 'notion' does not block the exit field with the tag.
        ({"notion": 274, "exit": "stop first traded 16:13 UTC; Notion 274 SL -0.5 %"}, "loss"),
        ({"notion": "276", "exit": "T1 0.08355 first traded 17:43 UTC; Notion 276 T1 + BE"}, "win"),
        ({"result_r": "0.0", "exit": "manual"}, "be"),
    ],
)
def test_second_batch_fix_round(trade, cls):
    assert rr.outcome(trade) == cls


def test_result_source_journal_vs_words():
    assert rr.result_source({"result": "SL -0.5 % (row 163)"}) == "journal"
    assert rr.result_source({"result": "13 EUR NY Short SL −0.5 % rr 2.8"}) == "journal"
    assert rr.result_source({"result": "BE (≈0R); no Notion row (184 is the post-stream long)"}) == "words"
    assert rr.result_source({"result": "closed at BE, no Notion row"}) == "words"


@pytest.mark.parametrize(
    "trade, cls",
    [
        # Real rows (critic review 26.12, item 12): our arrow marked as inference is not a result.
        (
            {
                "outcome": "near Target 1 at 17:25 ('Лиса возле первого таргета' [1:57:31]; Bybit low 0.12212 at 17:18); "
                "after the stream 0.12607 at 18:52 > BE stop -> BE (inference); Notion note 'два бу, потом перезашел "
                "все-таки и забрал' - the profitable third entry was after the stream"
            },
            "null",
        ),
        (
            {
                "outcome": "BE: 'Переведу в БУ, если он не пустит это FVG' [1:02:22] = 16:04:12; red BE label 69 253.8; "
                "Binance 16:08 low 69 242.8 -> BE hit ~16:08 (inference, no spoken exit); the label is gone by 1:23:57"
            },
            "null",
        ),
        ({"result": "after the stream: Binance low hits both BE labels -> BE ≈16:33 (our check, not his words) | ≈0R (BE)"}, "null"),
        # The marker in another clause does not touch the arrow; a journal tag still wins over our inference.
        ({"outcome": "'Да, закрыла' [31:57] -> BE; MFE is our inference"}, "be"),
        ({"outcome": "UM back at entry after the stream -> BE (inference); Notion 354 BE"}, "be"),
        ({"outcome": "after the stream -> SL (inference); Notion 351 SL −0.5 %"}, "loss"),
    ],
)
def test_inferred_arrow_is_not_a_result(trade, cls):
    assert rr.outcome(trade) == cls


def test_our_arrow_is_not_a_journal_source():
    # '-> BE' is the note writer's conclusion, not a row of his journal (critic review 26.12, item 12).
    assert rr.result_source({"outcome": "'Я перевёл в бу' [27:48], 'Да, закрыла' [31:57] -> BE; no Notion row for EUR"}) == "words"
    assert rr.result_source({"result": "open at the end with BE 85,179; Binance low 85,164.6 -> BE most likely hit"}) == "words"
    # An arrow to a journal row, or a tag after 'Notion N', is still the journal.
    assert rr.result_source({"outcome": "UM: stop touched 18:55 -> Notion 304 SL"}) == "journal"
    assert rr.result_source({"outcome": "'Евро без убыток у меня закрылось' [1:31:12] -> BE; Notion 136 BE"}) == "journal"
    assert rr.notion_tag("x -> BE", journal_only=True) is None
    assert rr.notion_tag("x -> BE") == "be"


def test_review_overrides_26_12():
    # Ta-0kzhZ1YU #2: 'combined row SL' belongs to #1; the re-entry closed in plus. vUpUdROpbjU #1: 'по 90% каждой'.
    row = {
        "opened_on_stream": "True",
        "outcome": "BIO re-entry ≈0.02656, stop 0.02800; 'стоп отбил с плюсом' | plus, size null; combined row SL −0.5 %",
    }
    assert rr.outcome(row) == "loss"  # the rule alone reads the shared journal tag
    out = rr.rollup({"Ta-0kzhZ1YU": {"live_trades": [row, row, row]}, "vUpUdROpbjU": {"live_trades": [{}, {"result": "unknown"}]}}, {})
    by = {(t["stream"], t["i"]): t for t in out["trades"]}
    assert by[("Ta-0kzhZ1YU", 2)]["outcome"] == "win" and by[("Ta-0kzhZ1YU", 2)]["overridden"]
    assert by[("Ta-0kzhZ1YU", 0)]["outcome"] == "loss" and not by[("Ta-0kzhZ1YU", 0)]["overridden"]
    assert by[("vUpUdROpbjU", 1)]["outcome"] == "win" and by[("vUpUdROpbjU", 1)]["overridden"]
    assert ("gQ--0sgc0DE", 3) not in rr.OUTCOME_OVERRIDES  # 'PROFIT $473.64' is not proven to be this entry


def test_review_override_z_sk_alice_reentry_be():
    # Z_sK-BC9hs0 #2 (0-based; md item 3, ALICE re-entry): our '-> BE (inference)' arrow alone is unknown,
    # but Notion 299 'два бу, потом перезашел' covers both on-air ALICE entries -> BE by the journal.
    row = {
        "opened_on_stream": "True",
        "result": "near Target 1 at 17:25; after the stream 0.12607 > BE stop -> BE (inference)",
    }
    assert rr.outcome(row) == "null"  # our arrow is not his result
    assert rr.OUTCOME_OVERRIDES[("Z_sK-BC9hs0", 2)][0] == "be"
    assert ("Z_sK-BC9hs0", 1) not in rr.OUTCOME_OVERRIDES  # #1 is BE by the journal tag already
    out = rr.rollup({"Z_sK-BC9hs0": {"live_trades": [{}, {}, row]}}, {})
    by = {(t["stream"], t["i"]): t for t in out["trades"]}
    assert by[("Z_sK-BC9hs0", 2)]["outcome"] == "be" and by[("Z_sK-BC9hs0", 2)]["overridden"]


def test_prop_pattern_skips_propushcheno():
    rx = rr._TOOLS_RX["prop_firms"]
    for s in ("пропущено", "пропуск рядка", "я пропустив вхід", "пропозицію"):
        assert not rx.search(s), s
    for s in ("на пропі CFT", "торгує на пропах", "prop firm challenge", "PROP account", "BrightFunded"):
        assert rx.search(s), s


def test_cluster_se_and_mde_analytic():
    # Streams a: 1/2, b: 0/2 -> p = 0.25; Var = 2/1 * ((1 - 0.5)^2 + (0 - 0.5)^2) / 4^2 = 0.0625 -> SE 0.25.
    rows = [("a", True), ("a", False), ("b", False), ("b", False)]
    p, se = rr.cluster_share_se(rows)
    assert p == pytest.approx(0.25) and se == pytest.approx(0.25)
    assert rr.cluster_share_se([("a", True)]) is None
    z, mde = rr.cluster_z_mde(rows, rows)
    assert z == 0.0 and mde == pytest.approx(round(2.8 * (2 * 0.25**2) ** 0.5, 3))


def _stream(date: str, results: list[str]) -> dict:
    return {"date": date, "live_trades": [{"asset": "BTC", "side": "long", "opened_on_stream": True, "result": r} for r in results]}


def test_era_stats_do_not_depend_on_later_streams():
    """Stats of an earlier period are unchanged when streams of a later period change."""
    base = {"old1": _stream("2025-07-01", ["TP", "SL -0.5 % (row 1)"]), "old2": _stream("2025-08-01", ["BE (0R)"])}
    a = rr.rollup({**base, "new": _stream("2026-08-01", ["TP"])}, {})
    b = rr.rollup({**base, "new": _stream("2026-09-01", ["SL -0.5 % (row 9)", "SL -0.5 % (row 10)", "TP"])}, {})
    assert a["by_era_live"]["2025-06..09"] == b["by_era_live"]["2025-06..09"]
    old = a["by_era_live"]["2025-06..09"]
    assert old["outcomes"] == {"win": 1, "be": 1, "loss": 1, "null": 0} and old["win_of_known"]["k"] == 1
    cmp_b = b["compare_old_new_live"]
    assert cmp_b["old"]["win_of_known"]["n"] == 3 and cmp_b["new"]["win_of_known"] == {**cmp_b["new"]["win_of_known"], "k": 1, "n": 3}


# --- Item C: hand labels "rule -> trade" (batch 1, 26.12) ---


def _lab(sid, i, rule, label, ev="x", said="", x=None):
    lo, hi = x if x is not None else (None, None)
    return {"stream": sid, "i": i, "rule": rule, "label": label, "said": said, "x_lo": lo, "x_hi": hi, "evidence": ev}


HDR = "stream,i,rule,label,said,x_lo,x_hi,evidence\n"


def test_label_shares_analytic():
    labels = [
        _lab("s1", 0, "stop_size", "applied"),
        _lab("s1", 1, "stop_size", "applied"),
        _lab("s2", 0, "stop_size", "violated"),
        _lab("s3", 0, "stop_size", "unknown", ""),
    ]
    outcomes = {("s1", 0): "win", ("s1", 1): "be", ("s2", 0): "loss", ("s3", 0): "win"}
    res = rr.label_shares(labels, outcomes)
    assert res["n_trades"] == 4 and res["n_streams"] == 3
    st = res["rules"]["stop_size"]
    assert (st["applied"], st["violated"], st["unknown"], st["known"]) == (2, 1, 1, 3)
    assert st["share_applied_of_known"] == pytest.approx(2 / 3, abs=1e-3)
    lo, hi = rr.wilson(2, 3)
    assert st["wilson95"] == [round(lo, 3), round(hi, 3)]
    assert st["n_streams_known"] == 2 and st["cluster95"] is not None
    # Unknown-label trades never enter the outcome split, whatever their outcome.
    assert st["win_of_known_outcome_applied"] == {**st["win_of_known_outcome_applied"], "n": 2, "win": 1, "share": 0.5}
    assert st["win_of_known_outcome_violated"]["n"] == 1 and st["win_of_known_outcome_violated"]["win"] == 0
    # A rule with no rows: zero counts, no share, no CI, no exception.
    tr = res["rules"]["trigger"]
    assert tr["known"] == 0 and tr["share_applied_of_known"] is None and tr["wilson95"] is None
    # Without outcomes there is no outcome split.
    assert "win_of_known_outcome_applied" not in rr.label_shares(labels)["rules"]["stop_size"]


def test_label_shares_null_outcome_is_not_known():
    labels = [_lab("s1", 0, "nyse_window", "applied"), _lab("s2", 0, "nyse_window", "applied")]
    res = rr.label_shares(labels, {("s1", 0): "null", ("s2", 0): "null"})
    w = res["rules"]["nyse_window"]["win_of_known_outcome_applied"]
    assert w["n"] == 0 and w["share"] is None and w["wilson95"] is None
    # A labelled trade with no outcome is an error, not a silent 'null'.
    with pytest.raises(KeyError):
        rr.label_shares(labels, {("s1", 0): "win"})


def test_strict_vs_lenient_post_entry_words():
    labels = [
        _lab("s1", 0, "trigger", "applied", said="at_entry"),
        _lab("s1", 1, "trigger", "applied", said="after"),
        _lab("s2", 0, "trigger", "violated"),
        _lab("s2", 0, "stop_place", "applied", said="after"),  # 'said' only matters for SAID_RULES
    ]
    res = rr.label_shares(labels)["rules"]
    tr = res["trigger"]
    assert (tr["applied"], tr["violated"], tr["unknown"]) == (1, 1, 1) and tr["applied_said_after"] == 1
    assert (tr["lenient"]["applied"], tr["lenient"]["unknown"]) == (2, 0)
    assert res["stop_place"]["applied"] == 1 and "lenient" not in res["stop_place"]
    assert "symmetric" not in res["stop_place"]


def test_symmetric_drops_post_entry_words_both_ways():
    labels = [
        _lab("s1", 0, "trigger", "applied", said="before"),
        _lab("s1", 1, "trigger", "applied", said="after"),
        _lab("s2", 0, "trigger", "violated", said="after"),
        _lab("s2", 1, "trigger", "violated", said="at_entry"),
        _lab("s3", 0, "level_block", "violated", said="after"),
    ]
    for r in labels:
        assert rr.strict_label(r) == ("unknown" if r["label"] == "applied" and r["said"] == "after" else r["label"])
        assert rr.symmetric_label(r) == ("unknown" if r["said"] == "after" else r["label"])
    res = rr.label_shares(labels)["rules"]
    tr = res["trigger"]
    # strict keeps the post-entry admission of a violation, symmetric drops it
    assert (tr["applied"], tr["violated"], tr["unknown"]) == (1, 2, 1)
    assert (tr["symmetric"]["applied"], tr["symmetric"]["violated"], tr["symmetric"]["unknown"]) == (1, 1, 2)
    assert tr["symmetric"]["share_applied_of_known"] == 0.5
    assert tr["share_applied_of_known"] == pytest.approx(1 / 3, abs=1e-3)
    assert tr["violated_said_after"] == 1 and tr["applied_said_after"] == 1
    lb = res["level_block"]
    assert (lb["violated"], lb["symmetric"]["violated"], lb["symmetric"]["unknown"]) == (1, 0, 1)
    # A non-SAID rule is never touched by either variant.
    r = _lab("s4", 0, "stop_place", "violated", said="after")
    assert rr.strict_label(r) == rr.symmetric_label(r) == "violated"


def test_load_labels_rejects_bad_rows(tmp_path):
    p = tmp_path / "l.csv"
    bad = [
        "aaa,0,stop_size,maybe,,,,x\n",  # unknown label value
        "aaa,0,vibes,applied,,,,x\n",  # unknown rule
        "aaa,,trigger,applied,,,,x\n",  # empty i
        "aaa,1.5,trigger,applied,,,,x\n",  # non-integer i
        "aaa,0,trigger,applied,,,,x\naaa,0,trigger,unknown,,,,y\n",  # duplicate (stream, i, rule)
        "aaa,0,trigger,applied,later,,,x\n",  # bad 'said'
        "aaa,0,direction,applied,after,,,x\n",  # direction needs a bias said before the entry
        "aaa,0,trigger,applied,,,,x\n",  # applied trigger without 'said' would count as strictly applied
        "aaa,0,level_block,applied,,,,x\n",  # same for level_block
        "aaa,0,trigger,violated,,,,x\n",  # violated needs 'said' too (the symmetric variant drops 'after')
        "aaa,0,level_block,violated,,,,x\n",
        "aaa,0,stop_size,applied,,0.005,,x\n",  # x_lo without x_hi
        "aaa,0,stop_size,applied,,0.006,0.005,x\n",  # x_lo > x_hi
        "aaa,0,stop_size,applied,,0,5%,x\n",  # non-numeric x
        ",0,stop_size,applied,,,,x\n",  # empty stream
        "aaa,0,stop_size,applied,,nan,0.01,x\n",  # non-finite x
    ]
    for body in bad:
        p.write_text(HDR + body, encoding="utf-8")
        with pytest.raises(ValueError):
            rr.load_labels(p)
    p.write_text("stream,i,rule,evidence\naaa,0,trigger,x\n", encoding="utf-8")  # missing column -> ValueError, not KeyError
    with pytest.raises(ValueError, match="missing columns"):
        rr.load_labels(p)
    # The old 5-column format still loads (said / x empty).
    p.write_text("stream,i,rule,label,evidence\naaa,0,stop_size,applied,x\n", encoding="utf-8")
    assert rr.load_labels(p)[0] | {"evidence": "x"} == _lab("aaa", 0, "stop_size", "applied")


def test_check_label_trades_flags_missing_and_not_live():
    trades = [{"stream": "a", "i": 0, "opened_live": "yes"}, {"stream": "a", "i": 1, "opened_live": "unknown"}]
    labels = [_lab("a", 0, "trigger", "applied"), _lab("a", 1, "trigger", "applied"), _lab("b", 0, "trigger", "applied")]
    probs = rr.check_label_trades(labels, trades)
    assert len(probs) == 2 and any("b #0: not among" in p for p in probs) and any("a #1: opened_live" in p for p in probs)
    assert rr.check_label_trades(labels[:1], trades) == []


def test_relabel_and_numeric_mismatch():
    assert rr.relabel(0.005, 0.005, 0.0, 0.01) == "applied"
    assert rr.relabel(0.01, 0.01, 0.0, 0.01) == "applied"  # bounds inclusive
    assert rr.relabel(0.0139, 0.0139, 0.0, 0.01) == "violated"
    assert rr.relabel(85, 95, -15, 90) == "unknown"  # range across a bound
    assert rr.relabel(0.5, 0.6, 0.8, 1.6) == "violated"  # below the lower bound too
    labels = [_lab("a", 0, "stop_size", "applied", x=(0.0097, 0.0097)), _lab("a", 1, "stop_size", "applied", x=(0.012, 0.012))]
    assert rr.numeric_mismatches(labels) == ["a #1 stop_size: hand applied vs numbers violated"]


def test_label_sensitivity_bounds_and_covered():
    labels = [
        _lab("s1", 0, "nyse_window", "applied", x=(10, 10)),
        _lab("s1", 1, "nyse_window", "applied", x=(70, 75)),
        _lab("s2", 0, "nyse_window", "violated", x=(130, 130)),  # stream s2 started at +120
        _lab("s3", 0, "nyse_window", "unknown"),  # no numbers: keeps its hand label
        _lab("s1", 0, "stop_size", "applied", x=(0.009, 0.009)),
        _lab("s1", 1, "stop_size", "violated", "no stop"),
    ]
    sens = rr.label_sensitivity(labels, {"s1": 0.0, "s2": 120.0, "s3": None})
    base, narrow = sens["nyse_window"][0], sens["nyse_window"][1]
    assert base["bounds"] == [-15.0, 90.0] and (base["all"]["applied"], base["all"]["violated"], base["all"]["unknown"]) == (2, 1, 1)
    # s2 began after +90 -> its trade is dropped as 'outside the stream'; s3 (start unknown) is kept.
    assert base["covered"]["dropped_trades"] == 1 and (base["covered"]["applied"], base["covered"]["violated"]) == (2, 0)
    assert narrow["bounds"] == [0.0, 60.0] and (narrow["all"]["applied"], narrow["all"]["violated"]) == (1, 2)
    st = {tuple(v["bounds"]): v["all"] for v in sens["stop_size"]}
    assert (st[(0.0, 0.0075)]["applied"], st[(0.0, 0.0075)]["violated"]) == (0, 2)
    assert (st[(0.0, 0.01)]["applied"], st[(0.0, 0.01)]["violated"]) == (1, 1)  # 'no stop' stays violated


def test_us_dst_and_stream_start():
    from datetime import date

    assert rr.us_dst(date(2026, 10, 31)) and not rr.us_dst(date(2026, 11, 1))  # first Sunday of Nov 2026 = 1 Nov
    assert not rr.us_dst(date(2026, 3, 7)) and rr.us_dst(date(2026, 3, 8))  # second Sunday of Mar 2026 = 8 Mar
    assert rr.stream_start_min({"time_mapping": {"video_t0_utc": "2026-10-22T15:36:43Z (±1 min)"}}) == pytest.approx(126.7, abs=0.05)
    assert rr.stream_start_min({"date": "2026-11-06", "time_mapping": {"t0_utc": "14:35:07 (±15 s)"}}) == pytest.approx(5.1, abs=0.05)
    assert rr.stream_start_min({"date": "2026-12-22", "t0_utc": "2026-12-22T16:10:53Z", "time_mapping": "Stream ≈16:11"}) == pytest.approx(
        100.9, abs=0.05
    )
    assert rr.stream_start_min({"time_mapping": {"how": "no clock"}}) is None


def test_newest_live_trades_rule():
    trades = [
        {"stream": "old", "i": 0, "opened_live": "yes", "asset": "BTC"},
        {"stream": "new", "i": 0, "opened_live": "yes", "asset": "BTC"},
        {"stream": "new", "i": 1, "opened_live": "yes", "asset": "ETH"},
        {"stream": "new", "i": 2, "opened_live": "unknown", "asset": "BTC"},
        {"stream": "mid", "i": 3, "opened_live": "yes", "asset": "BTC"},
        {"stream": "later", "i": 0, "opened_live": "yes", "asset": "BTC"},
    ]
    dates = {"old": "2026-10-01", "mid": "2026-11-01", "new": "2026-12-01", "later": "2026-12-20"}
    assert rr.newest_live_trades(trades, dates, "BTC", 2, until="2026-12-10") == [("new", 0), ("mid", 3)]
    assert rr.newest_live_trades(trades, dates, "BTC", 1) == [("later", 0)]


def test_real_labels_batch1_shape():
    labels = rr.load_labels(rr.DEFAULT_LABELS)
    assert len(labels) == 360
    trades = {(r["stream"], r["i"]) for r in labels}
    assert len(trades) == 40
    for rule, _ in rr.LABEL_RULES:
        assert sum(r["rule"] == rule for r in labels) == 40
    # Every applied / violated label carries a quote or a number from our notes.
    assert all(r["evidence"].strip() for r in labels if r["label"] != "unknown")
    # Every known direction / trigger / level_block label says when its evidence was said.
    assert all(r["said"] for r in labels if r["rule"] in rr.SAID_RULES and r["label"] != "unknown")
    # Hand labels of the numeric rules agree with their numbers at the base bounds.
    assert rr.numeric_mismatches(labels) == []
    res = rr.label_shares(labels)["rules"]
    got = {k: (b["applied"], b["violated"], b["unknown"]) for k, b in res.items()}
    assert got == {
        "direction": (3, 0, 37),
        "zone_pd": (3, 1, 36),
        "level_block": (7, 1, 32),
        # gbRIxt2yYb8 #1 trigger violated -> unknown (26.12, review B batch 2, non-blocking 2):
        # 'Закрепа пока нет' 3 min before the fill, notes do not show the hold status at the fill.
        "trigger": (5, 5, 30),
        "stop_size": (28, 1, 11),
        # gbRIxt2yYb8 #1 / IesljJ-9rzg #2 applied -> unknown (batch 5 registration, review B batch 4
        # note 8): stop within 0.01 % of the low = unknown by the LABEL_RULES text.
        "stop_place": (10, 1, 29),
        "target_rr": (20, 3, 17),
        "be_partfix": (29, 1, 10),
        "nyse_window": (22, 16, 2),
    }
    assert (res["trigger"]["lenient"]["applied"], res["level_block"]["lenient"]["applied"]) == (12, 13)
    # 'said' filled in the batch 2 fix round, by his words only (review B batch 2, Б1 option (б)):
    # 3 of the 5 trigger violations and the 1 level violation rest on post-entry words.
    sym = {k: (res[k]["symmetric"]["applied"], res[k]["symmetric"]["violated"]) for k in rr.SAID_RULES}
    assert sym == {"direction": (3, 0), "level_block": (7, 0), "trigger": (5, 2)}
    by0 = {(r["stream"], r["i"], r["rule"]): r for r in labels}
    assert by0[("gbRIxt2yYb8", 1, "trigger")]["label"] == "unknown"
    for key in (("gbRIxt2yYb8", 1, "stop_place"), ("IesljJ-9rzg", 2, "stop_place")):
        assert by0[key]["label"] == "unknown" and "registration batch 5" in by0[key]["evidence"]
    by = {(r["stream"], r["i"], r["rule"]): r for r in labels}
    assert by[("uGfHhgzlCqU", 0, "level_block")]["said"] == by[("uGfHhgzlCqU", 0, "trigger")]["said"] == "after"
    assert by[("uGfHhgzlCqU", 2, "trigger")]["said"] == "before"  # rule said [2:38:09], trade 3 a minute later
    # Post hoc price-fact variant (exploratory): uGfHhgzlCqU #0 back to before, IesljJ-9rzg #2 level applied.
    pf = {
        k: (res[k]["symmetric_price_fact_post_hoc"]["applied"], res[k]["symmetric_price_fact_post_hoc"]["violated"]) for k in rr.SAID_RULES
    }
    assert pf == {"direction": (3, 0), "level_block": (8, 1), "trigger": (5, 3)}


def test_real_labels_batch2_shape():
    labels = rr.load_labels(rr.DEFAULT_LABELS_BATCH2)
    assert len(labels) == 360
    trades = {(r["stream"], r["i"]) for r in labels}
    assert len(trades) == 40 and len({s for s, _ in trades}) == 22
    for rule, _ in rr.LABEL_RULES:
        assert sum(r["rule"] == rule for r in labels) == 40
    assert all(r["evidence"].strip() for r in labels if r["label"] != "unknown")
    assert all(r["said"] for r in labels if r["rule"] in rr.SAID_RULES and r["label"] != "unknown")
    assert rr.numeric_mismatches(labels) == []
    # Batch 2 = BTC live trades ranked 41..80: no overlap with batch 1, pooling works.
    b1 = rr.load_labels(rr.DEFAULT_LABELS)
    pooled = rr.merge_label_files({"b1": b1, "b2": labels})
    assert len(pooled) == 720
    res = rr.label_shares(labels)["rules"]
    got = {k: (b["applied"], b["violated"], b["unknown"]) for k, b in res.items()}
    assert got == {
        "direction": (5, 0, 35),
        "zone_pd": (0, 0, 40),
        "level_block": (5, 0, 35),
        "trigger": (1, 6, 33),
        "stop_size": (19, 0, 21),
        "stop_place": (3, 0, 37),
        "target_rr": (7, 6, 27),
        "be_partfix": (27, 3, 10),
        "nyse_window": (27, 11, 2),
    }
    sym = {k: (res[k]["symmetric"]["applied"], res[k]["symmetric"]["violated"]) for k in rr.SAID_RULES}
    assert sym == {"direction": (5, 0), "level_block": (5, 0), "trigger": (1, 1)}
    # Review B batch 2: past tense about his own fill is 'after', never 'at_entry'.
    by = {(r["stream"], r["i"], r["rule"]): r for r in labels}
    assert (by[("a6gwGI6wJL8", 0, "trigger")]["label"], by[("a6gwGI6wJL8", 0, "trigger")]["said"]) == ("violated", "after")
    assert by[("vUpUdROpbjU", 0, "level_block")]["said"] == "after"
    pooled_res = rr.label_shares(pooled)["rules"]["trigger"]
    # After the gbRIxt2yYb8 #1 fix (batch 1 trigger violated -> unknown): 6 / 11, symmetric 6 / 3.
    assert (pooled_res["applied"], pooled_res["violated"]) == (6, 11)
    assert (pooled_res["symmetric"]["applied"], pooled_res["symmetric"]["violated"]) == (6, 3)
    assert pooled_res["symmetric"]["share_applied_of_known"] == 0.667
    pf = pooled_res["symmetric_price_fact_post_hoc"]
    assert (pf["applied"], pf["violated"], pf["share_applied_of_known"]) == (7, 4, 0.636)
    pooled_lb = rr.label_shares(pooled)["rules"]["level_block"]
    assert (pooled_lb["symmetric"]["applied"], pooled_lb["symmetric"]["violated"]) == (12, 0)
    assert (pooled_lb["symmetric_price_fact_post_hoc"]["applied"], pooled_lb["symmetric_price_fact_post_hoc"]["violated"]) == (14, 1)
    # Every post hoc override points at an existing known label row.
    keys = {(r["stream"], r["i"], r["rule"]): r for r in pooled}
    assert all(k in keys and keys[k]["label"] != "unknown" for k in rr.PRICE_FACT_SAID_POST_HOC)


def test_real_labels_batch3_shape():
    labels = rr.load_labels(rr.DEFAULT_LABELS_BATCH3)
    assert len(labels) == 360
    trades = {(r["stream"], r["i"]) for r in labels}
    assert len(trades) == 40 and len({s for s, _ in trades}) == 20
    for rule, _ in rr.LABEL_RULES:
        assert sum(r["rule"] == rule for r in labels) == 40
    assert all(r["evidence"].strip() for r in labels if r["label"] != "unknown")
    assert all(r["said"] for r in labels if r["rule"] in rr.SAID_RULES and r["label"] != "unknown")
    assert rr.numeric_mismatches(labels) == []
    # Registered list: ranks 81..120 (pmPt-KfSGpc #0 .. buDnoKVD-eM #0), no overlap with batches 1-2.
    assert ("pmPt-KfSGpc", 0) in trades and ("buDnoKVD-eM", 0) in trades and ("pmPt-KfSGpc", 1) not in trades
    b1, b2 = rr.load_labels(rr.DEFAULT_LABELS), rr.load_labels(rr.DEFAULT_LABELS_BATCH2)
    pooled = rr.merge_label_files({"b1": b1, "b2": b2, "b3": labels})
    assert len(pooled) == 1080
    res = rr.label_shares(labels)["rules"]
    got = {k: (b["applied"], b["violated"], b["unknown"]) for k, b in res.items()}
    assert got == {
        "direction": (3, 0, 37),
        "zone_pd": (3, 2, 35),
        "level_block": (2, 0, 38),
        "trigger": (1, 5, 34),
        "stop_size": (16, 2, 22),
        # Critic B review batch 3: two stop_place 'applied' without a stop price -> unknown,
        # KZ9_8cj-_x4 #5 BE done + fix skipped in his own words -> violated (batch 1 RGOj8HIfhZo #0).
        "stop_place": (0, 0, 40),
        "target_rr": (9, 1, 30),
        "be_partfix": (31, 2, 7),
        "nyse_window": (22, 16, 2),
    }
    by_key = {(r["stream"], r["i"], r["rule"]): r["label"] for r in labels}
    assert by_key[("2xmSGBbRmI8", 1, "stop_place")] == "unknown"
    assert by_key[("Y6u4TyUscJY", 1, "stop_place")] == "unknown"
    assert by_key[("KZ9_8cj-_x4", 5, "be_partfix")] == "violated"
    sym = {k: (res[k]["symmetric"]["applied"], res[k]["symmetric"]["violated"]) for k in rr.SAID_RULES}
    assert sym == {"direction": (3, 0), "level_block": (2, 0), "trigger": (1, 3)}
    # The post hoc price-fact dict was not extended for batch 3 (registration).
    assert not any(k[:2] in trades for k in rr.PRICE_FACT_SAID_POST_HOC)
    tr = rr.label_shares(pooled)["rules"]["trigger"]
    assert (tr["applied"], tr["violated"], tr["symmetric"]["applied"], tr["symmetric"]["violated"]) == (7, 16, 7, 6)
    pooled_rules = rr.label_shares(pooled)["rules"]
    sp, be = pooled_rules["stop_place"], pooled_rules["be_partfix"]
    # 15 / 1 / 104 before the batch-1 stop_place fix of the batch 5 registration.
    assert (sp["applied"], sp["violated"], sp["unknown"]) == (13, 1, 106)
    assert (be["applied"], be["violated"], be["unknown"]) == (87, 6, 27)


def test_real_labels_batch4_shape():
    from datetime import date

    labels = rr.load_labels(rr.DEFAULT_LABELS_BATCH4)
    assert rr.DEFAULT_LABELS_BATCH4 in rr.DEFAULT_LABEL_FILES
    assert len(labels) == 360
    trades = {(r["stream"], r["i"]) for r in labels}
    assert len(trades) == 40 and len({s for s, _ in trades}) == 31
    for rule, _ in rr.LABEL_RULES:
        assert sum(r["rule"] == rule for r in labels) == 40
    assert all(r["evidence"].strip() for r in labels if r["label"] != "unknown")
    assert all(r["said"] for r in labels if r["rule"] in rr.SAID_RULES and r["label"] != "unknown")
    assert rr.numeric_mismatches(labels) == []
    # Registered list: ranks 121..160 (diV_teoSbXs #0 .. uXiSEGnpZXA #6); rank 161 uXiSEGnpZXA #1 is batch 5.
    assert ("diV_teoSbXs", 0) in trades and ("uXiSEGnpZXA", 6) in trades and ("uXiSEGnpZXA", 1) not in trades
    b1, b2, b3 = (rr.load_labels(p) for p in (rr.DEFAULT_LABELS, rr.DEFAULT_LABELS_BATCH2, rr.DEFAULT_LABELS_BATCH3))
    pooled = rr.merge_label_files({"b1": b1, "b2": b2, "b3": b3, "b4": labels})
    assert len(pooled) == 1440
    res = rr.label_shares(labels)["rules"]
    got = {k: (b["applied"], b["violated"], b["unknown"]) for k, b in res.items()}
    assert got == {
        "direction": (9, 0, 31),
        "zone_pd": (4, 0, 36),
        "level_block": (2, 0, 38),
        "trigger": (0, 7, 33),
        "stop_size": (22, 6, 12),
        "stop_place": (3, 0, 37),
        "target_rr": (4, 5, 31),
        "be_partfix": (16, 0, 24),
        "nyse_window": (19, 18, 3),
    }
    sym = {k: (res[k]["symmetric"]["applied"], res[k]["symmetric"]["violated"]) for k in rr.SAID_RULES}
    assert sym == {"direction": (9, 0), "level_block": (2, 0), "trigger": (0, 1)}
    # The post hoc price-fact dict was not extended for batch 4 (registration).
    assert not any(k[:2] in trades for k in rr.PRICE_FACT_SAID_POST_HOC)
    # NYSE open in UTC by US DST (13:30 / 14:30), incl. the 12-26.03.2026 US/EU gap and 07.11.2025.
    by = {(r["stream"], r["i"], r["rule"]): r for r in labels}
    opens = {
        ("33H_WQ4oGL4", 0): date(2026, 3, 26),
        ("Yxeq0BcdgSQ", 0): date(2026, 3, 12),
        ("ZGzeks5_8dU", 1): date(2026, 2, 27),
        ("22w_H71CFds", 0): date(2025, 11, 7),
        ("Rq2w3B-6Llo", 2): date(2025, 10, 14),
    }
    for (sid, i), d in opens.items():
        want = "NYSE 13:30 UTC" if rr.us_dst(d) else "NYSE 14:30 UTC"
        assert want in by[(sid, i, "nyse_window")]["evidence"], (sid, i)
    # Presidents' Day 16.02.2026: labelled by the clock like batch 2's Labor Day (Ax8aR_qrlLE), review fix round.
    hol = by[("9vrHjFWxqpY", 1, "nyse_window")]
    assert (hol["label"], hol["x_lo"], hol["x_hi"]) == ("applied", 61.0, 61.0)
    # One standard for the snapshot WG8btfdI: evidence for both QXOWGfSRW4c trades.
    assert by[("QXOWGfSRW4c", 1, "stop_size")]["label"] == "applied"
    assert by[("QXOWGfSRW4c", 0, "target_rr")]["label"] == "violated"
    pr = rr.label_shares(pooled)["rules"]
    tr, ny = pr["trigger"], pr["nyse_window"]
    assert (tr["applied"], tr["violated"], tr["symmetric"]["applied"], tr["symmetric"]["violated"]) == (7, 23, 7, 7)
    assert (ny["applied"], ny["violated"], ny["unknown"]) == (90, 61, 9)
    st, be = pr["stop_size"], pr["be_partfix"]
    assert (st["applied"], st["violated"], st["unknown"]) == (85, 9, 66)
    assert (be["applied"], be["violated"], be["unknown"]) == (103, 6, 51)


def test_real_labels_batch5_shape():
    from datetime import date

    labels = rr.load_labels(rr.DEFAULT_LABELS_BATCH5)
    assert rr.DEFAULT_LABEL_FILES[-1] == rr.DEFAULT_LABELS_BATCH5 and len(rr.DEFAULT_LABEL_FILES) == 5
    assert len(labels) == 72
    trades = {(r["stream"], r["i"]) for r in labels}
    # Registered list: ranks 161..168, the last BTC live trades (uXiSEGnpZXA #1 .. qDplKPRmT6w #0).
    assert trades == {
        ("uXiSEGnpZXA", 1),
        ("qCbBH49jFfw", 0),
        ("E-MwwFvyd-U", 6),
        ("E-MwwFvyd-U", 4),
        ("qDplKPRmT6w", 3),
        ("qDplKPRmT6w", 2),
        ("qDplKPRmT6w", 1),
        ("qDplKPRmT6w", 0),
    }
    for rule, _ in rr.LABEL_RULES:
        assert sum(r["rule"] == rule for r in labels) == 8
    assert all(r["evidence"].strip() for r in labels if r["label"] != "unknown")
    assert all(r["said"] for r in labels if r["rule"] in rr.SAID_RULES and r["label"] != "unknown")
    assert rr.numeric_mismatches(labels) == []
    res = rr.label_shares(labels)["rules"]
    got = {k: (b["applied"], b["violated"], b["unknown"]) for k, b in res.items()}
    assert got == {
        "direction": (5, 0, 3),
        "zone_pd": (0, 0, 8),
        "level_block": (0, 0, 8),
        # review B (27.12): qDplKPRmT6w #0 trigger and qCbBH49jFfw #0 BE -> unknown (were 1/2/5, 4/0/4)
        "trigger": (1, 1, 6),
        "stop_size": (7, 1, 0),
        "stop_place": (0, 0, 8),
        "target_rr": (0, 1, 7),
        "be_partfix": (3, 0, 5),
        "nyse_window": (6, 2, 0),
    }
    # The post hoc price-fact dict was not extended for batch 5 (registration).
    assert not any(k[:2] in trades for k in rr.PRICE_FACT_SAID_POST_HOC)
    by = {(r["stream"], r["i"], r["rule"]): r for r in labels}
    for (sid, i), d in {("uXiSEGnpZXA", 1): date(2025, 4, 4), ("qDplKPRmT6w", 0): date(2025, 2, 19)}.items():
        want = "NYSE 13:30 UTC" if rr.us_dst(d) else "NYSE 14:30 UTC"
        assert want in by[(sid, i, "nyse_window")]["evidence"], (sid, i)
    # Pool 1-5 = all 168 BTC live trades, no overlap (merge_label_files raises on a duplicate).
    pooled = rr.merge_label_files({p.name: rr.load_labels(p) for p in rr.DEFAULT_LABEL_FILES})
    assert len(pooled) == 168 * 9 and len({(r["stream"], r["i"]) for r in pooled}) == 168
    pr = rr.label_shares(pooled)["rules"]
    tr, ny, sp = pr["trigger"], pr["nyse_window"], pr["stop_place"]
    assert (tr["applied"], tr["violated"], tr["symmetric"]["applied"], tr["symmetric"]["violated"]) == (8, 24, 8, 8)
    assert tr["unknown"] == 136
    assert (ny["applied"], ny["violated"], ny["unknown"]) == (96, 63, 9)
    assert (sp["applied"], sp["violated"], sp["unknown"]) == (16, 1, 151)  # 18 / 1 before the batch-1 fix
    st, be = pr["stop_size"], pr["be_partfix"]
    assert (st["applied"], st["violated"], st["unknown"]) == (92, 10, 66)
    assert (be["applied"], be["violated"], be["unknown"]) == (106, 6, 56)
    # Both review-B changes are unknown with no 'said' (a strict unknown, not a symmetric drop).
    assert by[("qDplKPRmT6w", 0, "trigger")]["label"] == "unknown" and not by[("qDplKPRmT6w", 0, "trigger")]["said"]
    assert by[("qCbBH49jFfw", 0, "be_partfix")]["label"] == "unknown"


def test_price_fact_label_overrides_only_listed_rows():
    r = {"stream": "s", "i": 0, "rule": "trigger", "label": "violated", "said": "after"}
    assert rr.symmetric_label(r) == "unknown"
    assert rr.price_fact_label(r, {("s", 0, "trigger"): "before"}) == "violated"
    assert rr.price_fact_label(r, {("s", 1, "trigger"): "before"}) == "unknown"
    assert rr.price_fact_label(r | {"rule": "stop_size"}, {}) == "violated"


def test_merge_label_files_rejects_trade_in_two_batches():
    row = {"stream": "s", "i": 0, "rule": "stop_size", "label": "unknown", "said": "", "x_lo": None, "x_hi": None, "evidence": ""}
    other = dict(row, rule="target_rr")
    assert len(rr.merge_label_files({"a": [row], "b": [dict(row, i=1)]})) == 2
    with pytest.raises(ValueError, match="both a and b"):
        rr.merge_label_files({"a": [row], "b": [other]})


def test_main_writes_rule_labels(tmp_path, monkeypatch):
    sd = tmp_path / "streams" / "aaa"
    sd.mkdir(parents=True)
    (sd / "notes.json").write_text(json.dumps(NOTES_A, ensure_ascii=False), encoding="utf-8")
    md = tmp_path / "md"
    md.mkdir()
    lab = tmp_path / "labels.csv"
    lab.write_text(
        HDR + 'aaa,0,stop_size,applied,,0.005,0.005,"63,339 under the low"\naaa,1,stop_size,violated,,,,none\n', encoding="utf-8"
    )
    out = tmp_path / "out.json"
    argv = ["x", "--streams-dir", str(tmp_path / "streams"), "--md-dir", str(md), "--out", str(out), "--labels", str(lab), "--quiet"]
    monkeypatch.setattr(sys, "argv", argv)
    rr.main()
    rl = json.loads(out.read_text(encoding="utf-8"))["rule_labels"]
    st = rl["rules"]["stop_size"]
    assert st["applied"] == 1 and st["violated"] == 1
    assert st["win_of_known_outcome_applied"]["n"] == 1 and st["win_of_known_outcome_applied"]["win"] == 0  # trade 0 is a stop
    assert st["win_of_known_outcome_violated"]["win"] == 1  # trade 1 is 'TP 1:2'
    assert rl["numeric_mismatches"] == [] and "sensitivity" in rl
    # A label row for a trade that is not in the rollup stops the run with the list of problems.
    lab.write_text(HDR + "aaa,0,stop_size,applied,,,,x\naaa,9,stop_size,applied,,,,x\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="aaa #9"):
        rr.main()
    # Two files are pooled and reported per file; a hand label contradicting its numbers stops the run.
    lab.write_text(HDR + "aaa,0,stop_size,applied,,0.005,0.005,x\n", encoding="utf-8")
    lab2 = tmp_path / "labels2.csv"
    lab2.write_text(HDR + "aaa,1,stop_size,violated,,,,none\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", argv[:-2] + [str(lab), str(lab2), "--quiet"])
    rr.main()
    rl = json.loads(out.read_text(encoding="utf-8"))["rule_labels"]
    assert rl["files"] == ["labels.csv", "labels2.csv"] and rl["rules"]["stop_size"]["known"] == 2
    assert rl["by_file"]["labels2.csv"]["rules"]["stop_size"]["violated"] == 1
    lab2.write_text(HDR + "aaa,1,stop_size,applied,,0.02,0.02,x\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="disagree"):
        rr.main()


def test_main_warns_on_missing_explicit_labels(tmp_path, monkeypatch, capsys):
    sd = tmp_path / "streams" / "aaa"
    sd.mkdir(parents=True)
    (sd / "notes.json").write_text(json.dumps(NOTES_A, ensure_ascii=False), encoding="utf-8")
    md = tmp_path / "md"
    md.mkdir()
    lab = tmp_path / "labels.csv"
    lab.write_text(HDR + "aaa,0,stop_size,applied,,0.005,0.005,x\n", encoding="utf-8")
    out = tmp_path / "out.json"
    gone = tmp_path / "nope.csv"
    argv = ["x", "--streams-dir", str(tmp_path / "streams"), "--md-dir", str(md), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv + ["--labels", str(lab), str(gone), "--quiet"])
    rr.main()
    assert f"labels file {gone} not found" in capsys.readouterr().err
    assert json.loads(out.read_text(encoding="utf-8"))["rule_labels"]["files"] == ["labels.csv"]
