"""The pre-trade rules check from the owner's Telegram /check command (scripts/rules_pretrade_tg.py); temp DB, no network."""

import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import journal_trade_tg as jt  # noqa: E402
import rules_pretrade_tg as rp  # noqa: E402

NOW = datetime(2026, 10, 25, 10, tzinfo=UTC).timestamp()  # Sunday 13:00 Kyiv
H = 3600.0
RULE_RE = re.compile(r"^Правило (\d) · [^:]*: (✓ виконано|✗ порушено|\? невідомо|— не стосується)", re.M)


def statuses(reply):
    return dict(RULE_RE.findall(reply))


def _row(i, symbol, side, opened, closed=None, pnl=None, tags='["hyperliquid", "import", "perp"]', **kw):
    return {
        "id": i,
        "symbol": symbol,
        "side": side,
        "opened_ts": int(opened),
        "closed_ts": None if closed is None else int(closed),
        "status": "open" if closed is None else "closed",
        "pnl": pnl,
        "size": kw.get("size", 1.0),
        "entry": kw.get("entry", 1.0),
        "stop": kw.get("stop"),
        "target": kw.get("target"),
        "thesis": None,
        "tags": tags,
    }


@pytest.fixture
def journal_db(migrated_db):
    return migrated_db  # tmp_path/tradedesk.sqlite, a copy of the migrated template (tests/conftest.py)


def test_an_option_purchase_in_the_one_to_three_day_zone_is_never_ok_without_the_live_checks(journal_db):
    out = rp.handle("/check BTC call premium 80 expiry 36h target 95000 thesis пробій діапазону", journal_db, NOW)
    lines = out.split("\n")
    assert len(lines) <= 8 and lines[-1].startswith("<i>Статистика дотримання правил, не порада")
    assert "жодних ордерів" in lines[-1] and "нічого не записано" in lines[-1]
    assert statuses(out) == {"1": "✓ виконано", "2": "✓ виконано", "4": "✓ виконано", "5": "— не стосується", "8": "? невідомо"}
    assert lines[0] == "<b>Перевірка перед угодою: ? невідомо: 8</b>"  # unknown is not ok
    assert "BTC кол · купівля опціону · премія $80 · до експірації 1.5 дн. (36 год) · ціль 95 000 · теза є" in out
    assert "разом з цією $80 при межі $300 (відкритих у журналі 0)" in out


@pytest.mark.parametrize(
    ("text", "rule8", "phrase"),
    [
        ("/check BTC put premium 80 expiry 12h", "✗ порушено", "менше 24 год до експірації"),
        ("/check BTC call premium 80 expiry 2d", "✗ порушено", "немає тези й цілі — умова (а) не виконана"),
        ("/check BTC call premium 80 expiry 24h thesis x", "✗ порушено", "немає цілі — умова (а) не виконана"),
        ("/check BTC call premium 80 expiry 2d target 95000", "✗ порушено", "немає тези — умова (а) не виконана"),
        ("/check BTC call premium 80 expiry 2d target 95000 thesis x", "? невідомо", "теза й ціль є"),
        ("/check BTC call premium 150 expiry 5d", "✗ порушено", "завелика"),
        ("/check BTC call premium 80 expiry 5d", "✓ виконано", "понад 3 доби — лише ліміт премії"),
        ("/check BTC-27OCT26-90000-C premium 80 target 95000 thesis так", "? невідомо", "1–3 доби"),  # 46 h from the symbol
    ],
)
def test_rule_8_zones(journal_db, text, rule8, phrase):
    out = rp.handle(text, journal_db, NOW)
    assert statuses(out)["8"] == rule8 and phrase in out


def test_a_linear_trade_rules_1_and_5():
    out = rp.build_reply(rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90", NOW)["check"], NOW, [])
    assert statuses(out) == {
        "1": "✓ виконано",
        "2": "✓ виконано",
        "3": "✓ виконано",
        "4": "✓ виконано",
        "5": "✓ виконано",
        "8": "— не стосується",
    }
    assert out.startswith("<b>Перевірка перед угодою: ✓ виконано: 1, 2, 4, 5</b>")  # rule 3's half: never a pass
    assert "лише номінал альтів ≤ 2 депозитів, ліквідацію не перевірено" in out and "номінал цієї $1 620" in out
    out = rp.build_reply(rp.parse_check_command("/check BTC long 84000", NOW)["check"], NOW, [])
    assert statuses(out)["1"] == statuses(out)["5"] == "? невідомо" and "додайте stop" in out
    out = rp.build_reply(rp.parse_check_command("/check BTC long 84000 stop 82000 target 85000 size 0.1", NOW)["check"], NOW, [])
    assert statuses(out)["1"] == statuses(out)["5"] == "✗ порушено" and "✗ порушено: 1, 5" in out


def test_rules_2_and_4_come_from_the_journal():
    alts = [_row(i, s, "long", NOW - 5 * H, stop=0.5) for i, s in enumerate(("SOL", "AVAX", "LINK"), 1)]
    check = rp.parse_check_command("/check DOGE long 0.2 stop 0.19 risk 50", NOW)["check"]
    out = rp.build_reply(check, NOW, alts)
    assert statuses(out)["2"] == "✗ порушено" and "лонгів в альтах з цією 4 — новий альт понад межу" in out
    assert "разом з цією $51.5 при межі $300 (відкритих у журналі 3)" in out
    losses = [_row(10 + i, "BTC", "long", NOW - (5 - i) * H, NOW - (4 - i) * H, -20.0) for i in range(2)]
    out = rp.build_reply(rp.parse_check_command("/check BTC call premium 50 expiry 5d", NOW)["check"], NOW, losses)
    assert statuses(out)["4"] == "✗ порушено" and "сьогодні спрацював о 07:00 UTC (2 збиткові поспіль)" in out
    # paper and airdrop rows are not the owner's trades
    paper = [{**r, "tags": '["carry-paper"]'} for r in alts]
    assert statuses(rp.build_reply(check, NOW, paper))["2"] == "✓ виконано"


def test_an_option_past_its_expiry_is_out_of_rule_2_and_named_for_closing():
    opt = '["telegram", "option"]'
    old = _row(422, "BTC-17OCT26-110000-C", "long", NOW - 200 * H, tags=opt, size=0.1, entry=2500.0)  # $250, delivered 17.10
    live = _row(5, "BTC-30OCT26-110000-C", "long", NOW - H, tags=opt, size=0.1, entry=800.0)  # $80
    check = rp.parse_check_command("/check BTC long 84000 stop 82000 target 90000 size 0.05", NOW)["check"]  # $100
    out = rp.build_reply(check, NOW, [old, live])
    assert statuses(out)["2"] == "✓ виконано" and "разом з цією $180 при межі $300 (відкритих у журналі 1)" in out
    lines = out.split("\n")
    i = next(n for n, x in enumerate(lines) if x.startswith("Правило 2"))
    tail = " (опціони після експірації, у ризик правила 2 не входять)."
    assert lines[i + 1] == "Прострочені в журналі, закрийте: id 422" + tail
    assert "Прострочені" not in rp.build_reply(check, NOW, [live])
    # dozens of stale rows: the reply names the first 10 ids and counts the rest
    stale = [_row(100 + i, "BTC-17OCT26-110000-C", "long", NOW - 200 * H, tags=opt, size=0.1, entry=2500.0) for i in range(12)]
    exp = [x for x in rp.build_reply(check, NOW, stale).split("\n") if x.startswith("Прострочені")]
    assert exp == [f"Прострочені в журналі, закрийте: id {', '.join(str(100 + i) for i in range(10))} …ще 2{tail}"]


def test_the_planned_option_is_never_listed_as_expired():
    # the parser refuses a symbol delivered at or before now and an 'expiry' below 0.001 h (3.6 s from the whole
    # second), so the planned row's delivery is always after now, even at a fractional second
    now = NOW + 0.999
    for text in ("/check BTC call premium 80 expiry 0.001h", "/check BTC-27OCT26-90000-C premium 80"):
        risk = rp.evaluate(rp.parse_check_command(text, now)["check"], now, [])["risk"]
        assert risk["expired"] == [] and risk["n_open"] == 1
    assert rp.parse_check_command("/check BTC-25OCT26-90000-C premium 80", NOW)["error"] == "option_expired"  # 08:00 < 10:00


def test_rule_4_48h_pause_after_a_big_loss_day():
    # Fri 23.10 (UTC) closed −$120 − $90 = −$210 <= −2 %: the pause runs 24.10 00:00 – 26.10 00:00 UTC, so a check on
    # Sunday 25.10 10:00 breaks rule 4 although today has no closed trade; the day stop of 23.10 is not today's
    big = [
        _row(20, "SOL", "long", NOW - 40 * H, NOW - 39 * H, -120.0),
        _row(21, "ADA", "long", NOW - 38 * H, NOW - 37 * H, -90.0),
    ]
    check = rp.parse_check_command("/check BTC long 84000 stop 82000 target 90000 size 0.05", NOW)["check"]
    out = rp.build_reply(check, NOW, big)
    assert statuses(out)["4"] == "✗ порушено" and "✗ порушено: 4" in out.split("\n")[0]
    assert "48 год перерви після дня з великим збитком (23.10: −$210, поріг −2 % депозиту): нових угод до 26.10 00:00 UTC" in out
    assert "сьогодні спрацював" not in out
    # $10 less of a loss is no big-loss day: rule 4 holds
    small = [big[0], {**big[1], "pnl": -79.0}]
    assert statuses(rp.build_reply(check, NOW, small))["4"] == "✓ виконано"


def test_rule_3_alt_notional_half_with_the_open_alts():
    # SOL by risk and stop: size 90 / 10 = 9, $1 620; open DOGE short $18 380 -> exactly $20 000, within the cap
    check = rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90", NOW)["check"]
    doge = _row(1, "DOGE", "short", NOW - 5 * H, tags="[]", size=18380.0, entry=1.0, stop=1.001)
    old = _row(2, "ADAUSDT", "long", NOW - 2 * H, NOW - 2 * H, 1.0, tags='["bybit", "import", "linear"]', size=100.0)
    out = rp.build_reply(check, NOW, [doge, old])  # a closed row without an opening time, closed before now: no effect
    assert statuses(out)["3"] == "✓ виконано" and "разом з відкритими в журналі позиціями в альтах $20 000 при межі $20 000" in out
    assert "2, 3 і 4 — за реальними угодами журналу" in out
    # $1 more is over it: the verdict names rule 3
    out = rp.build_reply(check, NOW, [{**doge, "size": 18381.0}])
    assert statuses(out)["3"] == "✗ порушено" and "✗ порушено: 3" in out.split("\n")[0]
    # the same as a Hyperliquid import: its size is an upper bound, no proof of a violation, and the line says why
    out = rp.build_reply(check, NOW, [{**doge, "size": 18381.0, "tags": '["hyperliquid", "import", "perp"]'}])
    assert statuses(out)["3"] == "? невідомо" and "з них 1 — імпорт Binance/Hyperliquid, номінал лише верхня оцінка" in out
    # an open alt without a size: a lower bound, unknown (not in the verdict), until it alone breaks the cap
    out = rp.build_reply(check, NOW, [{**doge, "size": None}])
    assert statuses(out)["3"] == "? невідомо" and "ще 1 відкритих без номіналу — сума занижена" in out
    assert "3" not in out.split("\n")[0]
    # no journal: unknown, unless the planned trade alone is over the cap
    assert statuses(rp.build_reply(check, NOW, None))["3"] == "? невідомо"
    big = rp.parse_check_command("/check SOL long 180 size 120", NOW)["check"]  # $21 600
    assert statuses(rp.build_reply(big, NOW, None))["3"] == "✗ порушено"
    # BTC and options: the line is left out
    out = rp.build_reply(rp.parse_check_command("/check BTC long 84000 size 1", NOW)["check"], NOW, [doge])
    assert "3" not in statuses(out) and "Правило 3" not in out and "2 і 4 — за реальними угодами журналу" in out


def _line(out, n):
    return next((x for x in out.split("\n") if x.startswith(f"Правило {n} ")), None)


def _reply(text, journal):
    return rp.build_reply(rp.parse_check_command(text, NOW)["check"], NOW, journal)


def test_rule_3_liquidation_half_with_liq():
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90 liq 150", [])
    assert _line(out, 3) == (
        "Правило 3 · ліквідація ≥ 2 × стоп від входу, номінал альтів ≤ 2 депозитів: ✓ виконано — ліквідація 150 ✓: "
        "від входу 3 × відстані до стопу (треба ≥ 2 ×); альти ✓: номінал цієї $1 620; разом з відкритими в журналі "
        "позиціями в альтах $1 620 при межі $20 000."
    )
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ✓ виконано: 1, 2, 3, 4, 5</b>"  # both halves passed
    # exactly 2x passes; a hair closer is violated, and the multiple never reads as the limit itself
    assert statuses(_reply("/check SOL long 180 stop 170 target 200 risk 90 liq 160", []))["3"] == "✓ виконано"
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90 liq 160.01", [])
    assert statuses(out)["3"] == "✗ порушено" and "від входу 1.99 × відстані до стопу" in out
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ✗ порушено: 3</b>"
    # BTC: no notional half, the line shows for the liquidation alone; the disclaimer keeps "2 і 4"
    out = _reply("/check BTC short 84000 stop 85000 target 80000 size 0.1 liq 85500", [])
    assert _line(out, 3) == (
        "Правило 3 · ліквідація ≥ 2 × стоп від входу: ✗ порушено — ліквідація 85 500 ✗: від входу 1.5 × відстані до стопу (треба ≥ 2 ×)."
    )
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ✗ порушено: 3</b>" and "2 і 4 — за реальними угодами журналу" in out
    out = _reply("/check BTC long 84000 stop 83000 target 86000 size 0.1 liq 1.1", [])  # ~84 x the stop distance
    assert statuses(out)["3"] == "✓ виконано" and "✓ виконано: 1, 2, 3, 4, 5" in out.split("\n")[0]


def test_a_liquidation_pass_alone_never_passes_rule_3():
    check = rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90 liq 150", NOW)["check"]
    # the notional half unknown (no journal): rule 3 unknown, and with liq given it is in the verdict's unknown group
    out = rp.build_reply(check, NOW, None)
    assert statuses(out)["3"] == "? невідомо" and "ліквідація 150 ✓" in _line(out, 3) and "альти ?: " in _line(out, 3)
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ? невідомо: 2, 3, 4</b>"
    # the notional half violated: rule 3 violated
    doge = _row(1, "DOGE", "short", NOW - 5 * H, tags="[]", size=19000.0, entry=1.0, stop=1.001)
    out = rp.build_reply(check, NOW, [doge])
    assert statuses(out)["3"] == "✗ порушено" and "альти ✗: " in _line(out, 3) and "✗ порушено: 3" in out.split("\n")[0]
    # no stop: the liquidation cannot be compared, unknown
    out = _reply("/check SOL long 180 size 1 liq 150", [])
    assert statuses(out)["3"] == "? невідомо" and "ліквідація 150 ?: без стопу відстані не порівняти — додайте stop" in out
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ? невідомо: 1, 2, 3, 5</b>"


def test_with_liq_an_unknown_rule_3_is_never_hidden_behind_a_pass():
    # review C 2026-12-05, note 2: the journal is read, but an open Hyperliquid import (its size an upper bound) puts
    # the alt notional over the cap without proof, so the notional half is unknown; the liquidation half passes.
    # Rules 1, 2, 4, 5 pass, so hiding 3 read as a clean «✓ виконано»
    doge = _row(1, "DOGE", "short", NOW - 5 * H, size=18381.0, entry=1.0, stop=1.001)  # a Hyperliquid import by default
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90 liq 150", [doge])
    assert statuses(out)["3"] == "? невідомо" and "ліквідація 150 ✓" in _line(out, 3)
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ? невідомо: 3</b>"
    # without liq the same journal keeps rule 3 out of the verdict, as before
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90", [doge])
    assert statuses(out)["3"] == "? невідомо" and out.split("\n")[0] == "<b>Перевірка перед угодою: ✓ виконано: 1, 2, 4, 5</b>"
    assert rp.verdict_text({1: "ok", 3: "unknown"}) == "✓ виконано: 1"
    assert rp.verdict_text({1: "ok", 3: "unknown"}, liq_given=True) == "? невідомо: 3"


LIQ_HINT = "⚠ liq після thesis — це текст тези, ліквідацію не перевірено; поставте liq перед thesis."


def test_a_liq_after_the_thesis_gets_a_hint():
    # BTC: no rule 3 line at all, so without the hint nothing says the typed liquidation was ignored
    check = rp.parse_check_command("/check BTC long 84000 stop 83000 target 86000 size 0.1 thesis пробій liq 81000", NOW)["check"]
    assert check["liq"] is None and check["thesis"] == "пробій liq 81000"  # the parser is unchanged
    out = rp.build_reply(check, NOW, [])
    assert LIQ_HINT in out.split("\n") and _line(out, 3) is None
    # an alt: right after the rule 3 line, which says the liquidation is not checked; the Ukrainian keyword too
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90 thesis ліквідація 150", [])
    lines = out.split("\n")
    i = lines.index(_line(out, 3))
    assert "ліквідацію не перевірено" in lines[i] and lines[i + 1] == LIQ_HINT
    for text in (
        "/check SOL long 180 stop 170 target 200 risk 90 liq 150 thesis liq 150",  # liq given
        "/check SOL long 180 stop 170 target 200 risk 90 thesis ліквідація далеко",  # no number
        "/check BTC call premium 80 expiry 5d thesis liq 1000",  # an option
    ):
        assert "liq після thesis" not in _reply(text, []), text


def test_the_reply_with_the_hint_keeps_at_most_13_lines():
    opt = '["telegram", "option"]'
    old = _row(422, "BTC-17OCT26-110000-C", "long", NOW - 200 * H, tags=opt, size=0.1, entry=2500.0)  # expired line
    sol = _row(7, "SOLUSDT", "long", NOW - 5 * H, tags='["bybit", "import", "linear"]', size=5.0, entry=185.0, stop=175.0)
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90 thesis liq 150", [old, sol])  # rules 3, 6, 7, expired, hint
    assert len(out.split("\n")) == 13 and LIQ_HINT in out.split("\n")


def test_without_liq_rule_3_is_as_before():
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90", [])
    assert _line(out, 3).startswith("Правило 3 · лише номінал альтів ≤ 2 депозитів, ліквідацію не перевірено: ✓ виконано — ")
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ✓ виконано: 1, 2, 4, 5</b>"
    ev = rp.evaluate(rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90", NOW)["check"], NOW, [])
    assert ev["statuses"][3] == "unknown" and ev["notional"] == "ok" and ev["liq"] is None  # never ok without liq
    assert _line(_reply("/check BTC long 84000 stop 83000 size 0.1", []), 3) is None


def test_the_reply_with_liq_keeps_at_most_12_lines():
    opt = '["telegram", "option"]'
    old = _row(422, "BTC-17OCT26-110000-C", "long", NOW - 200 * H, tags=opt, size=0.1, entry=2500.0)  # expired line
    sol = _row(7, "SOLUSDT", "long", NOW - 5 * H, tags='["bybit", "import", "linear"]', size=5.0, entry=185.0, stop=175.0)
    out = _reply("/check SOL long 180 stop 170 target 200 risk 90 liq 150", [old, sol])  # rules 3, 6, 7 and the expired line
    lines = out.split("\n")
    assert len(lines) == 12 and all(_line(out, n) for n in (1, 2, 3, 4, 5, 6, 7, 8)) and lines[4].startswith("Прострочені")


def test_a_bad_liq_is_refused_in_words(journal_db):
    for text, phrase in (
        ("/check SOL long 180 stop 170 liq 190", "ціна ліквідації з іншого боку від входу"),
        ("/check BTC call premium 80 expiry 5d liq 1000", "liq — лише для лінійної угоди (перп), не для опціону"),
        ("/check SOL long 180 stop 170 liq -1", "число має бути додатним"),
    ):
        out = rp.handle(text, journal_db, NOW)
        assert out.startswith("❌ Перевірку не виконано: " + phrase) and "(поле liq)" in out and "liq 150" in out, text


def test_rule_6_is_a_warning_for_an_alt_long_and_never_a_pass():
    out = rp.build_reply(rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90", NOW)["check"], NOW, [])
    assert _line(out, 6) == (
        "Правило 6 · лонг в альті лише з причиною поза графіком (новина, перекіс funding, подія): ⚠ перевірте самі — "
        "тези немає — причину не записано."
    )
    assert "6" not in statuses(out) and "6" not in out.split("\n")[0]  # not a status, not in the verdict
    check = rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90 thesis перекіс funding <b>", NOW)["check"]
    out = rp.build_reply(check, NOW, [])
    assert "⚠ перевірте самі — теза записана — чи це причина поза графіком, код не оцінює." in _line(out, 6)
    assert "виконано" not in _line(out, 6) and "<b>" not in out.split("\n", 1)[1]  # the thesis text is never echoed raw
    # a short, BTC / ETH and options get no rule 6 line
    for text in ("/check SOL short 180 size 1", "/check BTC long 84000 size 0.1", "/check BTC call premium 80 expiry 5d"):
        assert _line(rp.build_reply(rp.parse_check_command(text, NOW)["check"], NOW, []), 6) is None, text


def test_rule_7_averaging_into_an_open_losing_position():
    sol = _row(7, "SOLUSDT", "long", NOW - 5 * H, tags='["bybit", "import", "linear"]', size=5.0, entry=185.0, stop=175.0)
    check = rp.parse_check_command("/check SOL long 180 stop 170 target 200 risk 90", NOW)["check"]
    out = rp.build_reply(check, NOW, [sol])
    assert _line(out, 7) == (
        "Правило 7 · лише «не усереднювати збиткову», «стоп не відсувати» не перевірено: ✗ порушено — "
        "відкритий лонг #7 SOLUSDT за 185; вхід 180 гірший — це усереднення збиткової позиції."
    )
    assert out.split("\n")[0] == "<b>Перевірка перед угодою: ✗ порушено: 7</b>"
    # adding at a better price: not a violation, and never "виконано" for the whole rule 7
    out = rp.build_reply(rp.parse_check_command("/check SOL long 190 stop 180 target 210 risk 90", NOW)["check"], NOW, [sol])
    assert _line(out, 7).startswith("Правило 7 · лише «не усереднювати збиткову», «стоп не відсувати» не перевірено: ✓ не усереднення")
    assert "7" not in statuses(out) and "7" not in out.split("\n")[0] and "виконано" not in _line(out, 7)
    # an open row without an entry: unknown, not in the verdict (half checked)
    out = rp.build_reply(check, NOW, [{**sol, "entry": None}])
    assert statuses(out)["7"] == "? невідомо" and "#7 SOLUSDT без ціни входу — не порівняти" in out
    assert "7" not in out.split("\n")[0]
    # nothing open on that asset and side, a paper row, an option: no rule 7 line
    for journal, text in (
        ([{**sol, "side": "short"}], "/check SOL long 180 size 1"),
        ([{**sol, "tags": '["carry-paper"]'}], "/check SOL long 180 size 1"),
        ([sol], "/check SOL-27NOV26-200-C premium 50"),
    ):
        assert _line(rp.build_reply(rp.parse_check_command(text, NOW)["check"], NOW, journal), 7) is None, text


def test_rule_7_escapes_journal_symbols_and_counts_beyond_three():
    # the journal's symbol is untrusted text: 'SOL/<b>&' is still the asset SOL (base_asset), shown escaped
    bad = [_row(i, "SOL/<b>&", "long", NOW - H, tags="[]", entry=200.0 + i) for i in range(1, 6)]
    out = rp.build_reply(rp.parse_check_command("/check SOL long 180 size 1", NOW)["check"], NOW, bad)
    line = _line(out, 7)
    assert "<b>" not in line and "#1 SOL/&lt;b&gt;&amp; за 201, #2" in line and "#4" not in line and "…ще 2;" in line


def test_an_unreadable_journal_makes_rules_2_and_4_unknown(tmp_path):
    out = rp.handle("/check SOL long 180 stop 170 target 200 risk 90", tmp_path / "missing.sqlite", NOW)
    assert statuses(out)["2"] == statuses(out)["3"] == statuses(out)["4"] == statuses(out)["7"] == "? невідомо"
    assert out.count("журнал не прочитано") == 4  # rules 2, 3, 4 and 7's averaging half
    assert statuses(out)["1"] == "✓ виконано" and "? невідомо: 2, 4" in out.split("\n")[0]
    assert not (tmp_path / "missing.sqlite").exists()  # never created


def test_the_check_matches_the_trade_answer_on_the_same_line(journal_db, tmp_path):
    jt.handle("/trade AVAX long 30 size 2 stop 28", journal_db, NOW - H)  # one open trade in both journals
    for i, line in enumerate(
        (
            "BTC long 84000 size 0.1 stop 82000 target 90000 thesis x",
            "SOL/USDT:USDT short 182.5 size 3",
            "BTC-27OCT26-90000-C long 1200 size 0.01 target 95000 thesis чому",
            "BTC-26OCT26-90000-P long 150 size 1",
            "SOL long 180 size 3 stop 170 liq 150",
            "BTC long 84000 size 0.1 stop 82000 liq 81000",
            "AVAX long 29 size 1 liq 20",
        )
    ):
        other = tmp_path / f"trade{i}.sqlite"  # /trade writes its row: a fresh copy per line
        other.write_bytes(journal_db.read_bytes())
        assert statuses(rp.handle("/check " + line, journal_db, NOW)) == statuses(jt.handle("/trade " + line, other, NOW)), line


def test_the_check_matches_the_trade_answer_at_a_fractional_second_on_the_24_hour_edge(journal_db):
    now = datetime(2026, 10, 25, 8, tzinfo=UTC).timestamp() + 0.6  # BTC-26OCT26 expires 24 h after the whole second
    line = "BTC-26OCT26-90000-C long 150 size 0.5 target 95000 thesis x"
    out = rp.handle("/check " + line, journal_db, now)
    assert statuses(out) == statuses(jt.handle("/trade " + line, journal_db, now))
    assert statuses(out)["8"] == "? невідомо" and "1–3 доби" in out  # the 1-3 day zone, as /trade, not the ban


def test_a_premium_in_coin_is_refused_and_never_shown_as_kept(journal_db):
    for text in ("/check BTC-31OCT26-90000-C premium 0.012", "/check BTC call premium 0.015 expiry 5d"):
        out = rp.handle(text, journal_db, NOW)
        assert out.startswith("❌ Перевірку не виконано: схоже на премію в BTC/ETH") and "✓" not in out
    out = rp.handle("/check BTC-31OCT26-90000-C put premium 80", journal_db, NOW)
    assert out.startswith("❌ Перевірку не виконано: call / put суперечить символу опціону")


def test_nothing_is_written_and_user_text_is_escaped(journal_db):
    jt.handle("/trade BTC long 84000 size 0.1 stop 82000", journal_db, NOW)
    before = hashlib.sha256(journal_db.read_bytes()).hexdigest()
    out = rp.handle("/check xyz:<b>X long 1", journal_db, NOW)
    assert out.startswith("❌ Перевірку не виконано: символ") and "<b>X" not in out
    out = rp.handle("/check BTC call premium 80 expiry 4d thesis <script>‮", journal_db, NOW)
    assert "<script>" not in out and "‮" not in out
    assert hashlib.sha256(journal_db.read_bytes()).hexdigest() == before


def test_a_bad_command_gives_the_format_and_a_failure_never_raises(journal_db, monkeypatch):
    for text in ("/check", "/check BTC call premium 80", "/check BTC long 84000 risk 90", "/check BTC-27OCT26-90000-C short premium 1"):
        out = rp.handle(text, journal_db, NOW)
        assert out.startswith("❌ Перевірку не виконано:") and "Формат:" in out
    for code in rp.ERRORS_UA:
        assert rp.error_reply({"error": code}).startswith("❌ Перевірку не виконано")
    monkeypatch.setattr(rp.rc, "trade_checks", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    out = rp.handle("/check BTC call premium 80 expiry 4d", journal_db, NOW)
    assert out == "❌ Перевірку не вдалося зібрати (RuntimeError). Нічого не записано."


# ---------------------------------------------------------------- rule 8 (b) / (c) from the assistant snapshot

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _near_snap() -> tuple[dict, float]:
    """The dashboard tests' input: the 20.10 snapshot plus the real chain_near of 23.10 (Deribit 24OCT26), stamped
    23.10 00:11:30 UTC; ``now`` 5 min later (31.7 h to the delivery: the 1-3 day zone)."""
    snap = json.loads((FIXTURES / "assistant_snapshot_2026-10-20.json").read_text(encoding="utf-8"))
    near = json.loads((FIXTURES / "assistant_chain_near_2026-10-23.json").read_text(encoding="utf-8"))
    snap["sections"]["chain_near"] = near["section"]
    snap["expiries"]["near"] = near["near"]
    snap["asof_utc"] = near["section"]["asof_utc"]
    return snap, rp.db.parse_utc(snap["asof_utc"]).timestamp() + 300


def _write(tmp_path, snap) -> Path:
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snap), encoding="utf-8")
    return path


def _rule8_line(out: str) -> str:
    return next(x for x in out.split("\n") if x.startswith("Правило 8"))


def test_rule_8_b_and_c_come_from_the_real_snapshot(journal_db, tmp_path):
    snap, now = _near_snap()
    path = _write(tmp_path, snap)
    # 80000 put at $300 per coin: breakeven 79 700, 1.75 % from the forward 81 123 <= 1 sigma 1.9 %; IV 32.8 % <= 38.1 %
    out = rp.handle("/check BTC-24OCT26-80000-P long 300 size 0.1 target 78000 thesis пробій вниз", journal_db, now, path)
    assert statuses(out) == {"1": "✓ виконано", "2": "✓ виконано", "4": "✓ виконано", "5": "— не стосується", "8": "✓ виконано"}
    line = _rule8_line(out)
    assert "(б) ✓ до беззбитку 1.8 % від форварду 81 123, межа 1.9 % (1σ до експірації)" in line
    assert "(в) ✓ IV 32.8 %, межа 38.1 % (1.2 × RV30)" in line and "RV30 31.8 %, знімок 00:11 UTC" in line
    assert "премія $30 при межі $100" in line and "марка" not in line  # entry + size: the owner's per-coin price
    # a far call by its total premium: per coin at the snapshot's mark ($9.74), breakeven 6 % away, IV 43.3 % > 38.1 %
    out = rp.handle("/check BTC-24OCT26-86000-C premium 20 target 88000 thesis x", journal_db, now, path)
    assert statuses(out)["8"] == "✗ порушено" and out.startswith("<b>Перевірка перед угодою: ✗ порушено: 8</b>")
    line = _rule8_line(out)
    assert "(б) ✗ до беззбитку 6 %" in line and "(в) ✗ IV 43.3 %" in line and "премія за монету — марка $9.74" in line
    # (b) and (c) hold but (a) does not: still violated
    out = rp.handle("/check BTC-24OCT26-80000-P long 300 size 0.1", journal_db, now, path)
    assert statuses(out)["8"] == "✗ порушено" and "немає тези й цілі — умова (а) не виконана" in out and "(б) ✓" in out
    # a premium over the limit is violated whatever (b) and (c) say
    out = rp.handle("/check BTC-24OCT26-80000-P long 1200 size 0.1 target 78000 thesis x", journal_db, now, path)
    assert statuses(out)["8"] == "✗ порушено" and "завелика" in out


def test_check_and_the_dashboard_copy_agree_on_8b_8c():
    from tradedesk.analytics import rules_check as rc

    snap, now = _near_snap()
    ch = rp.db.option_chain(snap, "near")
    rv = snap["sections"]["vrp"]["data"]["current"]["rv_30d"]
    exp = datetime(2026, 10, 24, 8, tzinfo=UTC).timestamp()
    seen = set()
    for k, right, how in (
        (80000, "P", "long 300 size 0.1"),
        (82500, "C", "premium 50"),
        (86000, "C", "premium 20"),
        (78000, "P", "premium 40"),
        (81000, "C", "long 900 size 0.05"),
        (90000, "C", "premium 5"),
    ):
        check = rp.parse_check_command(f"/check BTC-24OCT26-{k}-{right} {how} target 95000 thesis x", now)["check"]
        ev = rp.evaluate(check, now, [], rp.market_inputs(check, snap, None, now))
        cond = ev["conditions"]
        assert cond is not None, k
        row = next(r for r in ch["rows"] if r["k"] == k)["c" if right == "C" else "p"]
        per = check["entry"] if check["entry"] is not None else row["mark"]
        size = check["size"] if check["entry"] is not None else check["premium"] / row["mark"]
        leg = {"kind": check["right"], "side": "long", "size": size, "strike": float(k), "entry_premium": per, "iv": row["iv"]}
        dash = {c["key"]: c for c in rp.db.rules_pre_trade([leg], int(now), exp, 10_000.0, ch["F"], rv, "x", 95000.0)}
        ref = {
            c["key"]: c for c in rc.pre_trade_option([leg], now_ts=int(now), expiry_ts=exp, spot=ch["F"], rv=rv, thesis="x", target=95000.0)
        }
        for key in ("breakeven_move", "iv_vs_rv"):
            assert cond[key]["status"] == dash[key]["status"] == ref[key]["status"], (k, key)
            assert cond[key]["value"] == pytest.approx(dash[key]["value"], rel=1e-9), (k, key)
            seen.add(cond[key]["status"])
        assert ev["statuses"][8] == rc.conditions_status(dash["premium"]["status"], dash["days_to_expiry"]["status"])
    assert seen == {"ok", "violated"}  # the inputs cover both outcomes


@pytest.mark.parametrize(
    ("text", "edit", "phrase"),
    [
        ("/check BTC call premium 50 expiry 36h target 95000 thesis x", None, "немає страйку: вкажіть символ опціону з датою"),
        ("/check BTC-25OCT26-80000-P premium 30 target 78000 thesis x", None, "у знімку найближча експірація 24OCT26, а не дата символу"),
        ("/check ETH-24OCT26-4000-C premium 30 target 4200 thesis x", None, "ланцюжок знімка — BTC, а не ETH"),
        ("/check BTC-24OCT26-80250-P premium 30 target 78000 thesis x", None, "страйка 80 250 (пут) у знімку немає"),
        ("/check BTC-24OCT26-80000-P premium 30 target 78000 thesis x", "no_chain", "у знімку немає ланцюжка найближчої експірації"),
        ("/check BTC-24OCT26-80000-P premium 30 target 78000 thesis x", "no_rv", "у знімку немає RV30"),
        ("/check BTC-24OCT26-80000-P premium 30 target 78000 thesis x", "no_asof", "час знімка невідомий"),
        ("/check BTC-24OCT26-80000-P premium 30 target 78000 thesis x", "odd_vrp", "у знімку немає RV30"),
    ],
)
def test_rule_8_b_and_c_stay_unknown_without_snapshot_inputs(journal_db, tmp_path, text, edit, phrase):
    snap, now = _near_snap()
    if edit == "no_chain":
        snap["sections"]["chain_near"] = {"ok": False, "data": None, "missing": [{"detail": "no suitable expiry"}], "warnings": []}
    elif edit == "no_rv":
        del snap["sections"]["vrp"]["data"]["current"]["rv_30d"]
    elif edit == "no_asof":
        snap["asof_utc"] = "вчора"
    elif edit == "odd_vrp":
        snap["sections"]["vrp"]["data"]["current"] = [0.3]
    out = rp.handle(text, journal_db, now, _write(tmp_path, snap))
    line = _rule8_line(out)
    assert statuses(out)["8"] == "? невідомо" and "(б) рух до беззбитку й (в) IV проти RV — невідомо: " + phrase in line, line
    assert "(б) ✓" not in line and "(в) ✓" not in line


def test_a_missing_corrupt_or_stale_snapshot_never_makes_8b_8c_ok(journal_db, tmp_path, monkeypatch):
    text = "/check BTC-24OCT26-80000-P long 300 size 0.1 target 78000 thesis x"  # ok with a fresh snapshot (above)
    snap, now = _near_snap()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    for path, phrase in (
        (None, "знімок асистента не задано"),
        (tmp_path / "missing.json", "знімка асистента немає"),
        (bad, "файл знімка асистента пошкоджений"),
    ):
        out = rp.handle(text, journal_db, now, path)
        assert statuses(out)["8"] == "? невідомо" and "невідомо: " + phrase in out, phrase
    assert not (tmp_path / "missing.json").exists()
    path = _write(tmp_path, snap)
    # 31 min after the stamp: stale, so the old prices are not judged
    out = rp.handle(text, journal_db, now - 300 + 31 * 60, path)
    assert statuses(out)["8"] == "? невідомо" and "знімок 23.10 00:11 UTC старший за 30 хв" in out
    assert statuses(rp.handle(text, journal_db, now - 300 + 29 * 60, path))["8"] == "✓ виконано"
    # a chain carried from an older snapshot keeps its own (old) time: stale too, though the file is fresh
    snap["sections"]["chain_near"]["asof_utc"] = "2026-10-22T20:00:00Z"
    out = rp.handle(text, journal_db, now, _write(tmp_path, snap))
    assert statuses(out)["8"] == "? невідомо" and "знімок 22.10 20:00 UTC старший за 30 хв" in out
    # a strike without IV: (c) unknown, so rule 8 is unknown even with (b) held
    snap, now = _near_snap()
    for r in snap["sections"]["chain_near"]["data"]["strikes"]:
        if r["strike"] == 80000.0:
            r["put"]["iv"] = None
    out = rp.handle(text, journal_db, now, _write(tmp_path, snap))
    assert statuses(out)["8"] == "? невідомо" and "(б) ✓" in out and "(в) ? IV страйка в знімку немає" in out
    # an unexpected failure while reading leaves (b), (c) unknown, the reply still comes
    monkeypatch.setattr(rp, "market_inputs", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    out = rp.handle(text, journal_db, now, path)
    assert statuses(out)["8"] == "? невідомо" and "несподіваний формат знімка (RuntimeError)" in out


def test_snapshot_text_is_escaped_and_never_changes_a_limit(journal_db, tmp_path):
    snap, now = _near_snap()
    snap["sections"]["chain_near"]["data"]["currency"] = "<b>BTC</b>"
    snap["deposit_usd"] = 1e9  # not read: the limits are rules_check's constants
    out = rp.handle("/check BTC-24OCT26-80000-P long 300 size 0.1 target 78000 thesis x", journal_db, now, _write(tmp_path, snap))
    assert "<b>BTC</b>" not in out and "&lt;b&gt;BTC&lt;/b&gt;" in out and statuses(out)["8"] == "? невідомо"
    assert "премія $30 при межі $100" in out
    snap, now = _near_snap()
    snap["sections"]["vrp"]["data"]["current"]["rv_30d"] = 5.0  # a wild RV moves the checks, never the premium cap
    out = rp.handle("/check BTC-24OCT26-80000-P long 1200 size 0.1 target 78000 thesis x", journal_db, now, _write(tmp_path, snap))
    assert statuses(out)["8"] == "✗ порушено" and "при межі $100 — завелика" in out


def test_every_parser_error_code_has_ukrainian_words():
    import tradedesk.analytics.check_command as cc

    codes = set(re.findall(r"_err\(\s*\"(\w+)\"", Path(cc.__file__).read_text(encoding="utf-8")))
    assert codes and codes <= set(rp.ERRORS_UA)
