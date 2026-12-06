"""Recording a trade from the owner's Telegram /trade command (scripts/journal_trade_tg.py); no network."""

import asyncio
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import journal_cancel_tg as jc  # noqa: E402
import journal_trade_tg as jt  # noqa: E402

from tradedesk.analytics import rules_check as rc  # noqa: E402
from tradedesk.analytics.trade_command import parse_trade_command  # noqa: E402
from tradedesk.store.db import Store  # noqa: E402

NOW = datetime(2026, 10, 23, 10, tzinfo=UTC).timestamp()  # Friday 13:00 Kyiv


@pytest.fixture
def journal_db(migrated_db):
    return migrated_db  # tmp_path/tradedesk.sqlite, a copy of the migrated template (tests/conftest.py)


def rows(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM journal ORDER BY id")]
    finally:
        con.close()


def trade(text):
    p = parse_trade_command(text)
    assert p["ok"], p
    return p["trade"]


def test_a_perp_trade_is_written_like_journal_add_and_rule_1_is_checked(journal_db):
    out = jt.handle("/trade BTC long 84000 size 0.1 stop 82000 target 90000 thesis пробій діапазону", journal_db, NOW)
    [r] = rows(journal_db)
    assert (r["symbol"], r["side"], r["size"], r["entry"], r["stop"], r["target"], r["status"]) == (
        "BTC",
        "long",
        0.1,
        84000.0,
        82000.0,
        90000.0,
        "open",
    )
    assert r["opened_ts"] == int(NOW) and r["thesis"] == "пробій діапазону" and r["tags"] == '["telegram"]'
    assert r["closed_ts"] is None and r["pnl"] is None
    assert f"угода #{r['id']}" in out
    assert "BTC · лонг · 0.1 за 84 000 · стоп 82 000 · ціль 90 000" in out
    assert "Правило 1 · ризик ≤ 1 % депозиту: ✗ порушено — ризик до стопу $200 при межі $100." in out
    assert (
        "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ✓ виконано — відкритий ризик $200 при межі $300 (відкритих угод 1)." in out
    )
    assert "Правило 4 · денний стоп: ✓ виконано — сьогодні (UTC) за закритими угодами журналу не спрацював" in out
    assert "Правило 5 · ціль ≥ 2 × стоп: ✓ виконано — R:R 3." in out
    assert "Правило 8 · купівля опціонів: — не стосується" in out
    assert "жодних ордерів" in out


def test_rule_1_ok_and_unknown_without_a_stop(journal_db):
    assert "Правило 1 · ризик ≤ 1 % депозиту: ✓ виконано — ризик до стопу $100 при межі $100." in jt.handle(
        "/trade BTC long 84000 size 0.05 stop 82000", journal_db, NOW
    )
    out = jt.handle("/trade SOL/USDT:USDT short 182.5 size 3", journal_db, NOW)
    assert "Правило 1 · ризик ≤ 1 % депозиту: ? невідомо — без стопу ризик не порахувати" in out
    assert "Тези немає" in out
    assert len(rows(journal_db)) == 2


@pytest.mark.parametrize(
    ("symbol", "thesis", "status", "phrase"),
    [
        ("BTC-24OCT26-90000-C", "", "✗ порушено", "менше 24 год до експірації"),  # 22 h left
        ("BTC-25OCT26-90000-C", "", "✗ порушено", "теза й ціль не записані"),  # 46 h, no thesis
        ("BTC-25OCT26-90000-C", " target 95000 thesis пробій 90k", "? невідомо", "теза й ціль записані"),  # (b), (c) unknown
        ("BTC-27NOV26-90000-C", "", "✓ виконано", "понад 3 доби"),
    ],
)
def test_a_bought_option_gets_the_rule_8_zone(journal_db, symbol, thesis, status, phrase):
    out = jt.handle(f"/trade {symbol} long 800 size 0.1{thesis}", journal_db, NOW)
    assert f"Правило 8 · купівля опціонів: {status}" in out and phrase in out, out
    assert "Правило 1 · ризик ≤ 1 % депозиту: ✓ виконано — ризик = премія $80 при межі $100." in out
    assert rows(journal_db)[-1]["tags"] == '["telegram", "option"]'


def test_a_big_premium_breaks_rules_1_and_8(journal_db):
    out = jt.handle("/trade BTC-27NOV26-90000-C long 1500 size 0.1", journal_db, NOW)
    assert "Правило 1 · ризик ≤ 1 % депозиту: ✗ порушено" in out
    assert "Правило 8 · купівля опціонів: ✗ порушено — премія $150 при межі $100 — завелика" in out


def test_an_option_premium_in_coin_is_refused_not_passed_as_zero(journal_db):
    out = jt.handle("/trade BTC-27NOV26-90000-C long 0.012 size 0.1", journal_db, NOW)
    assert out.startswith("❌ Угоду не записано: схоже на премію в BTC/ETH") and "(поле entry)" in out
    assert "✓ виконано" not in out and rows(journal_db) == []
    # written with '$' it is taken as USD, and the small premium is shown, never as "$0"
    out = jt.handle("/trade BTC-27NOV26-90000-C long $0.4 size 0.01", journal_db, NOW)
    assert "ризик = премія $0.004 при межі $100" in out and "премія $0 " not in out
    assert rows(journal_db)[-1]["entry"] == 0.4


def test_an_expired_option_is_refused(journal_db):
    out = jt.handle("/trade BTC-01JAN20-90000-C long 800 size 0.1", journal_db, NOW)
    assert out.startswith("❌ Угоду не записано: дата експірації опціону вже минула") and rows(journal_db) == []


def test_usd_keeps_sub_dollar_amounts_visible():
    assert jt.usd(0.0012) == "$0.0012"
    assert jt.usd(0.004) == "$0.004"
    assert jt.usd(0.12345) == "$0.123"
    assert jt.usd(1e-12) == "$1.00e-12"
    assert jt.usd(0) == "$0"
    assert jt.usd(100.0) == "$100" and jt.usd(80.456) == "$80.46"


def test_build_reply_agrees_with_rules_check_on_the_same_row():
    t = trade("/trade BTC-25OCT26-90000-C long 800 size 0.1 target 95000 thesis пробій")
    row = {**t, "id": 1, "opened_ts": int(NOW), "closed_ts": None, "status": "open", "tags": jt.tags_for(t), "pnl": None}
    check = rc.trade_checks([row], now_ts=NOW)[0]
    out = jt.build_reply(t, 1, NOW)
    assert check["rules"][1] == rc.OK and check["rules"][8] == rc.UNKNOWN and check["buy_zone"] == rc.ZONE_COND
    assert f"Правило 1 · ризик ≤ 1 % депозиту: {jt.STATUS_UA[rc.OK]}" in out
    assert f"Правило 8 · купівля опціонів: {jt.STATUS_UA[rc.UNKNOWN]}" in out


H = 3600


def seed(path, *trades):
    """Journal rows through the store, as journal_add / journal_close write them; a 'pnl' key closes the row."""

    async def go():
        s = Store(path)
        await s.init()
        try:
            for t in trades:
                i = await s.journal_insert(
                    opened_ts=int(t["opened"]),
                    symbol=t["symbol"],
                    side=t.get("side", "long"),
                    size=t.get("size", 1.0),
                    entry=t.get("entry", 1.0),
                    stop=t.get("stop"),
                    tags=t.get("tags", ["telegram"]),
                )
                if "pnl" in t:
                    await s.journal_update_close(
                        i, closed_ts=int(t["closed"]), status="closed", exit_=1.0, outcome="loss", pnl=t["pnl"], r_multiple=None, note=None
                    )
        finally:
            await s.aclose()

    asyncio.run(go())


def test_rules_2_4_5_broken_by_the_journal_and_the_new_row(journal_db):
    seed(
        journal_db,
        # three alt longs still open, $60 risk each to their stops
        {"symbol": "SOL/USDT:USDT", "opened": NOW - 5 * H, "size": 3.0, "entry": 180.0, "stop": 160.0},
        {"symbol": "DOGEUSDT", "opened": NOW - 5 * H, "size": 600.0, "entry": 0.2, "stop": 0.1},
        {"symbol": "XRP", "opened": NOW - 5 * H, "size": 60.0, "entry": 2.5, "stop": 1.5},
        # two losses in a row closed today (UTC) before the new trade: the day stop at 09:00 UTC
        {"symbol": "ETHUSDT", "opened": NOW - 3 * H, "closed": NOW - 2 * H, "pnl": -40.0},
        {"symbol": "ETHUSDT", "opened": NOW - 1.5 * H, "closed": NOW - H, "pnl": -30.0},
        # the demo bot's open row and an airdrop are not the owner's trades: left out of rules 2 and 4
        {"symbol": "TIA/USDT:USDT", "opened": NOW - H, "size": 4625.8, "entry": 0.5739, "stop": 0.5512, "tags": ["demo-paper", "auto"]},
        {"symbol": "HYPE", "opened": NOW - 3 * H, "closed": NOW - 0.5 * H, "pnl": -500.0, "tags": ["airdrop"]},
    )
    # a 4th alt long, $100 risk to the stop, target only 1 x the stop away
    out = jt.handle("/trade ADA long 1.0 size 1000 stop 0.9 target 1.1", journal_db, NOW)
    assert (
        "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ✗ порушено — відкритий ризик $280 при межі $300 "
        "(відкритих угод 4); лонгів в альтах відкрито 4 — новий альт понад межу." in out
    )
    assert "Правило 4 · денний стоп: ✗ порушено — сьогодні спрацював о 09:00 UTC (2 збиткові поспіль)" in out
    assert "Правило 5 · ціль ≥ 2 × стоп: ✗ порушено — R:R 1." in out
    assert "Правило 1 · ризик ≤ 1 % депозиту: ✓ виконано — ризик до стопу $100 при межі $100." in out
    # rule 3, its alt-notional half only: SOL $540 + DOGE $120 + XRP $150 + ADA $1 000 (the demo bot left out)
    assert (
        "Правило 3 · лише номінал альтів ≤ 2 депозитів, ліквідацію не перевірено: ✓ виконано — номінал цієї $1 000; "
        "разом з відкритими в журналі позиціями в альтах $1 810 при межі $20 000." in out
    )
    assert "2, 3 і 4 — за реальними угодами журналу" in out
    assert len(rows(journal_db)) == 8
    # an alt short over the cap breaks it; BTC gets no rule 3 line
    assert "Правило 3 · лише номінал альтів ≤ 2 депозитів, ліквідацію не перевірено: ✗ порушено" in jt.handle(
        "/trade SOL short 180 size 120", journal_db, NOW
    )
    btc = jt.handle("/trade BTC long 84000 size 0.1", journal_db, NOW)
    assert "Правило 3" not in btc and "2 і 4 — за реальними угодами журналу" in btc


def test_liq_is_checked_in_the_reply_and_never_written(journal_db, tmp_path):
    plain = tmp_path / "plain.sqlite"
    plain.write_bytes(journal_db.read_bytes())
    out = jt.handle("/trade SOL long 180 size 3 stop 170 target 200 liq 150 thesis пробій", journal_db, NOW)
    jt.handle("/trade SOL long 180 size 3 stop 170 target 200 thesis пробій", plain, NOW)
    assert rows(journal_db) == rows(plain)  # the same row, nothing more: liq is no journal field
    assert (
        "Правило 3 · ліквідація ≥ 2 × стоп від входу, номінал альтів ≤ 2 депозитів: ✓ виконано — ліквідація 150 ✓: "
        "від входу 3 × відстані до стопу (треба ≥ 2 ×); альти ✓: номінал цієї $540; разом з відкритими в журналі "
        "позиціями в альтах $540 при межі $20 000; ціну ліквідації в журнал не записано." in out
    )
    # BTC gets the line for the liquidation alone; violated below 2x
    out = jt.handle("/trade BTC long 84000 size 0.01 stop 82000 liq 81000", journal_db, NOW)
    assert (
        "Правило 3 · ліквідація ≥ 2 × стоп від входу: ✗ порушено — ліквідація 81 000 ✗: від входу 1.5 × відстані до "
        "стопу (треба ≥ 2 ×); ціну ліквідації в журнал не записано." in out
    )
    assert "2 і 4 — за реальними угодами журналу" in out
    # without a stop: unknown, never a pass
    out = jt.handle("/trade BTC long 84000 size 0.01 liq 81000", journal_db, NOW)
    assert "Правило 3 · ліквідація ≥ 2 × стоп від входу: ? невідомо — ліквідація 81 000 ?: без стопу" in out
    # after the thesis it is thesis text, written as such
    out = jt.handle("/trade BTC long 84000 size 0.01 stop 82000 thesis liq 81000", journal_db, NOW)
    assert "Правило 3" not in out and rows(journal_db)[-1]["thesis"] == "liq 81000"


HINT = "⚠ liq після thesis — це текст тези, ліквідацію не перевірено (угоду вже записано; щоб перевірити ліквідацію: /cancel "


def test_a_liq_after_the_thesis_gets_a_hint_and_is_still_written_as_thesis(journal_db):
    out = jt.handle("/trade BTC long 84000 size 0.01 stop 82000 thesis пробій, ліквідація 81000.", journal_db, NOW)
    lines = out.split("\n")
    tid = rows(journal_db)[-1]["id"]
    assert f"{HINT}{tid}, тоді той самий /trade з liq перед thesis)." in lines and "Правило 3" not in out
    assert "/check" not in out  # the row is written: /check would count it twice
    assert rows(journal_db)[-1]["thesis"] == "пробій, ліквідація 81000."  # the parser and the row are unchanged
    # an alt: the hint follows the rule 3 line, which still says the liquidation is not checked
    out = jt.handle("/trade SOL long 180 size 3 stop 170 thesis Liquidation: 150", journal_db, NOW)
    lines = out.split("\n")
    i = next(n for n, x in enumerate(lines) if x.startswith("Правило 3 · лише номінал альтів"))
    assert lines[i + 1].startswith(HINT)


def test_following_the_liq_hint_counts_the_trade_once(journal_db):
    jt.handle("/trade SOL long 180 size 70 stop 179 target 200 thesis liq=150", journal_db, NOW)
    tid = rows(journal_db)[-1]["id"]
    assert "Скасовано" in jc.handle(f"/cancel {tid}", journal_db, NOW + 60)
    out = jt.handle("/trade SOL long 180 size 70 stop 179 target 200 liq 150", journal_db, NOW + 120)
    assert "відкритий ризик $70 при межі $300 (відкритих угод 1)" in out
    assert "разом з відкритими в журналі позиціями в альтах $12 600 " in out
    assert "✗ порушено — відкритий" not in out and "усереднення" not in out


def test_no_liq_hint_when_liq_is_given_or_the_thesis_has_no_price(journal_db):
    for text in (
        "/trade SOL long 180 size 3 stop 170 liq 150 thesis liq 150",  # liq given: checked, no hint
        "/trade SOL long 180 size 3 stop 170 thesis liq буде нижче",  # no number after the keyword
        "/trade SOL long 180 size 3 stop 170 thesis 150 liq",  # the number before it
        "/trade BTC-27NOV26-90000-C long 800 size 0.1 thesis liq 1",  # an option is never liquidated
        "/trade SOL long 180 size 3 stop 170",  # no thesis
    ):
        assert "liq після thesis" not in jt.handle(text, journal_db, NOW), text


def test_a_bad_liq_writes_nothing(journal_db):
    for text, phrase in (
        ("/trade SOL long 180 size 3 liq 190", "ціна ліквідації з іншого боку від входу"),
        ("/trade BTC-27NOV26-90000-C long 800 size 0.1 liq 1", "liq — лише для лінійної угоди (перп), не для опціону"),
        ("/trade SOL long 180 size 3 liq nan", "число має бути додатним"),
    ):
        out = jt.handle(text, journal_db, NOW)
        assert out.startswith("❌ Угоду не записано: " + phrase) and "(поле liq)" in out, text
    assert rows(journal_db) == []


def test_rule_4_48h_pause_after_a_big_loss_day(journal_db):
    # 22.10 (UTC) closed −$250 <= −2 % of $10 000: no new trade from 23.10 00:00 to 25.10 00:00 UTC; today no day stop
    seed(journal_db, {"symbol": "SOLUSDT", "opened": NOW - 30 * H, "closed": NOW - 26 * H, "pnl": -250.0})
    out = jt.handle("/trade BTC long 84000 size 0.05 stop 82000 target 90000", journal_db, NOW)
    assert (
        "Правило 4 · денний стоп: ✗ порушено — 48 год перерви після дня з великим збитком (22.10: −$250, поріг −2 % "
        "депозиту): нових угод до 25.10 00:00 UTC не відкривати." in out
    )
    assert "сьогодні спрацював" not in out


def test_rule_4_48h_pause_ends_exactly_48h_after_the_day(journal_db):
    # the big loss closed on 21.10: its pause ran 22.10 00:00 – 24.10 00:00 UTC; on 23.10 it still holds, a trade at
    # 24.10 00:00 exactly is past it
    seed(journal_db, {"symbol": "SOLUSDT", "opened": NOW - 40 * H, "closed": NOW - 36 * H, "pnl": -200.0})
    assert "Правило 4 · денний стоп: ✗ порушено — 48 год перерви" in jt.handle("/trade BTC long 84000 size 0.01", journal_db, NOW)
    edge = datetime(2026, 10, 24, tzinfo=UTC).timestamp()
    out = jt.handle("/trade BTC long 84000 size 0.01", journal_db, edge)
    assert "Правило 4 · денний стоп: ✓ виконано — сьогодні (UTC) за закритими угодами журналу не спрацював" in out
    assert "48 год перерви після дня з великим збитком немає" in out


def test_open_risk_over_three_percent_breaks_rule_2_for_a_major(journal_db):
    seed(journal_db, {"symbol": "ETHUSDT", "side": "short", "opened": NOW - H, "size": 1.0, "entry": 4000.0, "stop": 4250.0})
    out = jt.handle("/trade BTC long 84000 size 0.05 stop 82000", journal_db, NOW)
    assert (
        "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ✗ порушено — відкритий ризик $350 при межі $300 (відкритих угод 2)." in out
    )


def test_an_option_past_its_expiry_is_out_of_rule_2_and_named_for_closing(journal_db):
    old = {"symbol": "BTC-17OCT26-110000-C", "opened": NOW - 200 * H, "size": 0.1, "entry": 2500.0, "tags": ["telegram", "option"]}
    live = {"symbol": "BTC-30OCT26-110000-C", "opened": NOW - H, "size": 0.1, "entry": 800.0, "tags": ["telegram", "option"]}
    seed(journal_db, old, live)
    out = jt.handle("/trade BTC long 84000 size 0.05 stop 82000", journal_db, NOW)
    # $100 + the live $80; the stale $250 premium would make it $430 and break the rule
    assert (
        "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ✓ виконано — відкритий ризик $180 при межі $300 (відкритих угод 2)." in out
    )
    assert "\nПрострочені в журналі, закрийте: id 1 (опціони після експірації, у ризик правила 2 не входять).\n" in out
    # nothing expired: no such line
    assert "Прострочені" not in jt.build_reply(trade("/trade BTC long 84000 size 0.05 stop 82000"), 99, NOW, [])


def test_the_expired_line_names_at_most_ten_ids_and_counts_the_rest():
    def line(n):
        return jt.expired_line({"expired": [{"id": i, "symbol": f"BTC-17OCT26-{i}-C"} for i in range(1, n + 1)]})

    tail = " (опціони після експірації, у ризик правила 2 не входять)."
    assert line(10) == "Прострочені в журналі, закрийте: id 1, 2, 3, 4, 5, 6, 7, 8, 9, 10" + tail  # exactly 10: no suffix
    assert line(11) == "Прострочені в журналі, закрийте: id 1, 2, 3, 4, 5, 6, 7, 8, 9, 10 …ще 1" + tail
    assert line(47).endswith("id 1, 2, 3, 4, 5, 6, 7, 8, 9, 10 …ще 37" + tail) and ", 11" not in line(47)
    assert jt.expired_line({"expired": []}) is None and jt.expired_line(None) is None


def test_rules_2_4_5_unknown_without_a_stop_or_the_journal(journal_db, monkeypatch):
    seed(journal_db, {"symbol": "SOLUSDT", "opened": NOW - H, "tags": ["bybit", "import", "linear"]})  # an import: no stop
    out = jt.handle("/trade ETH short 2400 size 0.1", journal_db, NOW)
    assert (
        "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ? невідомо — відкритий ризик $0 при межі $300 "
        "(відкритих угод 2); ризик ще 2 не пораховано (без стопу або проданий опціон)." in out
    )
    assert "Правило 5 · ціль ≥ 2 × стоп: ? невідомо — R:R не порахувати: додайте stop і target." in out
    # a HIP-3 long is left out of the alt-long count: unknown, not ok
    out = jt.handle("/trade xyz:TSLA long 250 size 1 stop 245 target 265", journal_db, NOW)
    assert "символ HIP-3 (акції, золото) у ліміт лонгів в альтах не входить" in out
    assert "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ? невідомо" in out
    assert "Правило 5 · ціль ≥ 2 × стоп: ✓ виконано — R:R 3." in out

    async def unreadable(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "journal_list", unreadable)
    out = jt.handle("/trade BTC long 84000 size 0.05 stop 82000 target 90000", journal_db, NOW)
    assert out.startswith("<b>✅ Записано в журнал")  # the row is written; only rules 2 and 4 cannot be told
    assert "Правило 2 · відкритий ризик ≤ 3 %, ≤ 3 лонги в альтах: ? невідомо — журнал не прочитано." in out
    assert "Правило 4 · денний стоп: ? невідомо — журнал не прочитано." in out
    assert "Правило 1 · ризик ≤ 1 % депозиту: ✓ виконано" in out and "Правило 5 · ціль ≥ 2 × стоп: ✓ виконано" in out
    assert len(rows(journal_db)) == 4


def test_rules_6_and_7_for_an_alt_long_added_below_the_open_entry(journal_db):
    seed(
        journal_db,
        {"symbol": "SOLUSDT", "opened": NOW - 5 * H, "size": 3.0, "entry": 185.0, "stop": 175.0},
        # the demo bot's open SOL long at a higher price is not the owner's: no averaging into it
        {"symbol": "SOL/USDT:USDT", "opened": NOW - H, "size": 3.0, "entry": 199.0, "tags": ["demo-paper", "auto"]},
    )
    out = jt.handle("/trade SOL long 180 size 3 stop 170 target 200", journal_db, NOW)
    new_id = rows(journal_db)[-1]["id"]
    assert (
        "Правило 7 · лише «не усереднювати збиткову», «стоп не відсувати» не перевірено: ✗ порушено — "
        "відкритий лонг #1 SOLUSDT за 185; вхід 180 гірший — це усереднення збиткової позиції." in out
    )
    assert f"#{new_id} SOL" not in out.split("Правило 7")[1]  # the recorded row is not compared with itself
    assert "Правило 6 · лонг в альті лише з причиною поза графіком (новина, перекіс funding, подія): ⚠ перевірте самі — тези немає" in out
    # the same line again, at a better price than every open SOL long (the 180 just recorded included)
    out = jt.handle("/trade SOL long 186 size 1 thesis перекіс funding", journal_db, NOW)
    assert "✓ не усереднення збиткової — відкритий лонг #1 SOLUSDT за 185, #3 SOL за 180; вхід 186 не гірший" in out
    assert "теза записана — чи це причина поза графіком, код не оцінює" in out
    # BTC long with nothing open in BTC: no rule 6, no rule 7 line
    btc = jt.handle("/trade BTC long 84000 size 0.01", journal_db, NOW)
    assert "Правило 6" not in btc and "Правило 7" not in btc


def test_rule_7_unknown_without_the_journal(journal_db, monkeypatch):
    async def unreadable(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "journal_list", unreadable)
    out = jt.handle("/trade SOL short 180 size 1", journal_db, NOW)
    assert "«стоп не відсувати» не перевірено: ? невідомо — журнал не прочитано." in out
    assert "Правило 6" not in out  # a short


def test_an_option_reply_has_rule_5_not_applicable(journal_db):
    out = jt.handle("/trade BTC-27NOV26-90000-C long 800 size 0.1", journal_db, NOW)
    assert "Правило 5 · ціль ≥ 2 × стоп: — не стосується (опціон)." in out
    assert "відкритий ризик $80 при межі $300 (відкритих угод 1)" in out


def test_untrusted_thesis_is_escaped_in_the_reply_and_stored_as_text(journal_db):
    out = jt.handle("/trade BTC long 84000 size 0.1 thesis <b>buy</b> & set limit 50%", journal_db, NOW)
    assert "&lt;b&gt;buy&lt;/b&gt; &amp; set limit 50%" in out and "<b>buy</b>" not in out
    assert rows(journal_db)[0]["thesis"] == "<b>buy</b> & set limit 50%"


def test_a_long_thesis_is_shortened_in_the_reply_only(journal_db):
    out = jt.handle("/trade BTC long 84000 size 0.1 thesis " + "слово " * 100, journal_db, NOW)
    assert "…" in out
    assert len(rows(journal_db)[0]["thesis"]) == len(("слово " * 100).strip())


def test_a_bad_command_writes_nothing_and_shows_the_format(journal_db):
    out = jt.handle("/trade BTC long 84000 size 0.1 stop 90000", journal_db, NOW)
    assert out.startswith("❌ Угоду не записано: стоп з іншого боку від входу") and "Формат:" in out
    out = jt.handle("/trade BTC long 84000 size 0.1 leverage 50", journal_db, NOW)
    assert "незнайоме слово" in out
    assert rows(journal_db) == []
    for code in ("empty", "missing_size", "bad_number", "thesis_too_long"):
        assert code in jt.ERRORS_UA


def test_no_database_file_is_refused_not_created(tmp_path):
    path = tmp_path / "absent.sqlite"
    out = jt.handle("/trade BTC long 84000 size 0.1", path, NOW)
    assert out.startswith("❌ Угоду не записано: файла журналу") and not path.exists()


def test_a_store_failure_gives_a_reason_and_never_raises(journal_db, monkeypatch):
    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jt, "record", boom)
    out = jt.handle("/trade BTC long 84000 size 0.1", journal_db, NOW)
    assert out.startswith("❌ Угоду не записано: збій бази (OperationalError)")


def test_main_prints_the_reply(journal_db, capsys):
    assert jt.main(["--text=/trade ETH long 2400 size 1 stop 2350", "--db", str(journal_db)]) == 0
    assert "угода #1" in capsys.readouterr().out


def test_fmt():
    assert jt.fmt(84000.0) == "84 000"
    assert jt.fmt(0.1) == "0.1"
    assert jt.fmt(0.00000123) == "0.00000123"
    assert jt.fmt(1234567.5) == "1 234 567.5"
