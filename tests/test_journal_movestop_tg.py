"""Recording a stop move from the owner's Telegram /movestop command (scripts/journal_movestop_tg.py); temp DB, no network."""

import asyncio
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import journal_movestop_tg as jm  # noqa: E402

from tradedesk.store.db import Store  # noqa: E402
from tradedesk.store.schema import MIGRATIONS  # noqa: E402

NOW = datetime(2026, 12, 5, 10, tzinfo=UTC).timestamp()
OPENED = int(NOW) - 86400


@pytest.fixture
def journal_db(tmp_path):
    path = tmp_path / "tradedesk.sqlite"

    async def make():
        s = Store(path)
        await s.init()
        await s.aclose()

    asyncio.run(make())
    return path


def add(path, **kw):
    async def go():
        s = Store(path)
        try:
            await s.init()
            return await s.journal_insert(opened_ts=OPENED, **kw)
        finally:
            await s.aclose()

    return asyncio.run(go())


def q(path, sql, *args):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def moves(path, tid):
    """Every recorded move of the trade, voided ones included, in recording order."""
    return q(path, "SELECT ts, old_stop, new_stop, note FROM journal_stop_moves WHERE journal_id = ? ORDER BY id", tid)


def voids(path, tid):
    return [r["void"] for r in q(path, "SELECT void FROM journal_stop_moves WHERE journal_id = ? ORDER BY id", tid)]


def journal_row(path, tid):
    return q(path, "SELECT * FROM journal WHERE id = ?", tid)[0]


def test_moves_are_appended_as_history_and_the_journal_stop_is_kept(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=2.0, entry=180.0, stop=170.0, tags=["telegram"])
    before = journal_row(journal_db, tid)
    out = jm.handle(f"/movestop #{tid} 175 note під мінімум", journal_db, NOW)
    assert f"<b>✅ Перенос стопу записано: угода #{tid}</b>" in out and "SOL · лонг · 2 · вхід 180" in out
    assert "Стоп: 170 → 175." in out and "✓ стоп підтягнуто: ризик не зріс" in out and "Нотатка: під мінімум" in out
    assert "Переносів цієї угоди в журналі: 1." in out and "жодних ордерів" in out
    out = jm.handle(f"/movestop {tid} 165", journal_db, NOW + 60)
    assert "Стоп: 175 → 165." in out
    assert "✗ стоп відсунуто: ризик зріс (порушення правила 7; будь-яке послаблення, навіть стопу в плюсі)" in out
    assert "Переносів цієї угоди в журналі: 2, з них відсунуто 1." in out
    assert moves(journal_db, tid) == [
        {"ts": int(NOW), "old_stop": 170.0, "new_stop": 175.0, "note": "під мінімум"},
        {"ts": int(NOW) + 60, "old_stop": 175.0, "new_stop": 165.0, "note": None},
    ]
    assert journal_row(journal_db, tid) == before  # the stop at the opening is never overwritten


def test_a_reply_with_a_note_fits_eight_lines_and_points_to_undo(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    out = jm.handle(f"/movestop {tid} 175 note " + "довга нотатка " * 30, journal_db, NOW)
    assert len(out.splitlines()) <= 8 and "/movestop ID undo, поки угода відкрита" in out, out


def test_a_typo_is_undone_and_its_fix_is_no_violation(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=2.0, entry=180.0, stop=170.0)
    assert "✓ стоп підтягнуто" in jm.handle(f"/movestop {tid} 179", journal_db, NOW)  # meant 175
    out = jm.handle(f"/movestop {tid} undo", journal_db, NOW + 10)
    assert out.startswith(f"<b>↩️ Перенос стопу скасовано: угода #{tid}</b>") and len(out.splitlines()) <= 8, out
    assert "Скасовано: 170 → 179." in out and "Поточний стоп у журналі: 170." in out
    assert "? невідомо: записаних переносів не лишилося" in out and "жодних ордерів" in out
    # the fix starts from the journal's stop again, not from the voided 179: a tightening, not «moved away»
    out = jm.handle(f"/movestop {tid} 175", journal_db, NOW + 20)
    assert "Стоп: 170 → 175." in out and "✓ стоп підтягнуто" in out and "Переносів цієї угоди в журналі: 1." in out
    assert moves(journal_db, tid) == [
        {"ts": int(NOW), "old_stop": 170.0, "new_stop": 179.0, "note": None},
        {"ts": int(NOW) + 20, "old_stop": 170.0, "new_stop": 175.0, "note": None},
    ]
    assert voids(journal_db, tid) == [1, 0]  # the voided row is kept
    # each undo walks one move back; with none left there is nothing to undo
    jm.handle(f"/movestop {tid} 177", journal_db, NOW + 30)
    out = jm.handle(f"/movestop {tid} скасувати", journal_db, NOW + 40)
    assert "Скасовано: 175 → 177." in out and "Поточний стоп у журналі: 175." in out and "✓ виконано (переносів: 1)." in out
    assert "Скасовано: 170 → 175." in jm.handle(f"/movestop {tid} undo", journal_db, NOW + 50)
    out = jm.handle(f"/movestop {tid} undo", journal_db, NOW + 60)
    assert out == f"❌ Перенос стопу не скасовано: в угоди #{tid} немає записаних переносів; журнал не змінено."
    assert voids(journal_db, tid) == [1, 1, 1]


def test_undo_reports_the_rule_on_the_moves_left(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    jm.handle(f"/movestop {tid} 165", journal_db, NOW)
    jm.handle(f"/movestop {tid} 168", journal_db, NOW + 1)
    out = jm.handle(f"/movestop {tid} undo", journal_db, NOW + 2)
    assert "Поточний стоп у журналі: 165." in out and "✗ порушено (переносів: 1, відсунуто 1)." in out


def test_undo_changes_nothing_on_a_closed_bot_option_or_unknown_row(journal_db):
    assert jm.handle("/movestop 99 undo", journal_db, NOW) == "❌ Перенос стопу не скасовано: угоди #99 у журналі немає."
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    jm.handle(f"/movestop {tid} 175", journal_db, NOW)
    con = sqlite3.connect(journal_db)
    con.execute("UPDATE journal SET status = 'closed' WHERE id = ?", (tid,))
    con.commit()
    con.close()
    assert jm.handle(f"/movestop {tid} undo", journal_db, NOW).endswith(f"угода #{tid} уже закрита; журнал не змінено.")
    assert voids(journal_db, tid) == [0]  # a closed trade's moves stay as recorded
    bot = add(journal_db, symbol="BTC/USDT:USDT", side="long", size=0.01, entry=84000.0, stop=83000.0, tags=["auto"])
    assert "це позиція демо-бота" in jm.handle(f"/movestop {bot} undo", journal_db, NOW)
    opt = add(journal_db, symbol="BTC-26DEC26-100000-C", side="long", size=0.01, entry=1500.0)
    assert "— опціон" in jm.handle(f"/movestop {opt} undo", journal_db, NOW)


def test_undo_voids_only_a_move_that_is_still_the_last(journal_db, monkeypatch):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    jm.handle(f"/movestop {tid} 172", journal_db, NOW)
    jm.handle(f"/movestop {tid} 175", journal_db, NOW + 1)
    # another command recorded a move between the read and the update: the stale pick is not voided
    monkeypatch.setattr(jm, "LAST_SQL", jm.LAST_SQL.replace("ORDER BY id DESC", "ORDER BY id"))
    out = jm.handle(f"/movestop {tid} undo", journal_db, NOW + 2)
    assert (
        out == f"❌ Перенос стопу не скасовано: переноси угоди #{tid} змінилися одночасно з командою; журнал не змінено, спробуйте ще раз."
    )
    assert voids(journal_db, tid) == [0, 0]


def test_undo_failures_never_raise(journal_db, monkeypatch):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    jm.handle(f"/movestop {tid} 175", journal_db, NOW)
    real_close = Store.aclose

    async def close_then_fail(self):
        await real_close(self)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(jm.Store, "aclose", close_then_fail)
    out = jm.handle(f"/movestop {tid} undo", journal_db, NOW)
    assert out.startswith(f"↩️ Перенос стопу скасовано: угода #{tid}. Після запису збій бази (OperationalError)")
    assert "Повторно undo не надсилайте" in out and voids(journal_db, tid) == [1]
    monkeypatch.setattr(jm.Store, "aclose", real_close)

    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jm, "undo_move", boom)
    assert jm.handle(f"/movestop {tid} undo", journal_db, NOW).startswith("❌ Перенос стопу не скасовано: збій бази (OperationalError)")

    def broken(*a, **k):
        raise KeyError("symbol")

    monkeypatch.undo()
    jm.handle(f"/movestop {tid} 176", journal_db, NOW)
    monkeypatch.setattr(jm, "build_undo_reply", broken)
    assert jm.handle(f"/movestop {tid} undo", journal_db, NOW) == (
        f"↩️ Перенос стопу скасовано: угода #{tid}. Відповідь не вдалося зібрати (KeyError)."
    )
    assert voids(journal_db, tid) == [1, 1]


def test_a_stop_far_from_the_entry_is_refused_as_a_typo(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    out = jm.handle(f"/movestop {tid} 1750", journal_db, NOW)  # meant 175
    assert out == (
        "❌ Перенос стопу не записано: стоп 1 750 поза межами від 90 до 360 (вхід 180 ÷/× 2) — схоже на одруківку; "
        "перевірте ціну. Журнал не змінено."
    )
    assert "поза межами" in jm.handle(f"/movestop {tid} 17.5", journal_db, NOW)
    assert "поза межами" in jm.handle(f"/movestop {tid} 360.1", journal_db, NOW)
    assert "поза межами" in jm.handle(f"/movestop {tid} 89.9", journal_db, NOW)
    assert moves(journal_db, tid) == []
    # the bounds themselves are accepted
    assert "✅ Перенос стопу записано" in jm.handle(f"/movestop {tid} 90", journal_db, NOW)
    assert "✅ Перенос стопу записано" in jm.handle(f"/movestop {tid} 360", journal_db, NOW + 1)


def test_the_first_move_from_a_journal_stop_on_the_wrong_side_is_unknown(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=190.0)  # a typo for 170
    out = jm.handle(f"/movestop {tid} 175", journal_db, NOW)
    assert "Стоп: 190 → 175." in out and "? невідомо: стоп у журналі не на збитковому боці від входу" in out
    assert "відсунуто" not in out
    # a later loosening starts from the owner's recorded 175: proven
    out = jm.handle(f"/movestop {tid} 165", journal_db, NOW + 1)
    assert "✗ стоп відсунуто" in out and "Переносів цієї угоди в журналі: 2, з них відсунуто 1." in out


def test_the_current_stop_is_the_last_move_by_id_even_when_the_clock_stepped_back(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    jm.handle(f"/movestop {tid} 175", journal_db, NOW)
    jm.handle(f"/movestop {tid} 178", journal_db, NOW - 3600)  # NTP stepped the clock back an hour
    out = jm.handle(f"/movestop {tid} 176", journal_db, NOW - 3500)
    assert "Стоп: 178 → 176." in out and "✗ стоп відсунуто" in out
    assert [m["old_stop"] for m in moves(journal_db, tid)] == [170.0, 175.0, 178.0]
    assert "уже 176" in jm.handle(f"/movestop {tid} 176", journal_db, NOW)


def test_a_short_and_a_trade_without_a_stop(journal_db):
    short = add(journal_db, symbol="BTC", side="short", size=0.1, entry=90000.0, stop=91000.0)
    assert "✗ стоп відсунуто" in jm.handle(f"/movestop {short} 92000", journal_db, NOW)
    bare = add(journal_db, symbol="ETH", side="long", size=1.0, entry=4000.0)
    out = jm.handle(f"/movestop {bare} 3900", journal_db, NOW)
    assert "Стоп: не записаний → 3 900." in out and "? невідомо: до цього стопу в журналі не було" in out
    assert moves(journal_db, bare) == [{"ts": int(NOW), "old_stop": None, "new_stop": 3900.0, "note": None}]


def test_the_same_stop_is_refused(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    assert (
        jm.handle(f"/movestop {tid} 170", journal_db, NOW) == f"❌ Перенос стопу не записано: стоп угоди #{tid} уже 170; журнал не змінено."
    )
    jm.handle(f"/movestop {tid} 172", journal_db, NOW)
    assert "уже 172" in jm.handle(f"/movestop {tid} 172", journal_db, NOW + 1)
    assert len(moves(journal_db, tid)) == 1


@pytest.mark.parametrize("tags", [["demo-paper", "bybit-demo", "auto"], ["auto"]])
def test_a_demo_trader_row_is_refused(journal_db, tags):
    tid = add(journal_db, symbol="BTC/USDT:USDT", side="long", size=0.01, entry=84000.0, stop=83000.0, tags=tags)
    out = jm.handle(f"/movestop {tid} 82000", journal_db, NOW)
    assert out == f"❌ Перенос стопу не записано: угода #{tid} — це позиція демо-бота, її стопом керує бот; журнал не змінено."
    assert moves(journal_db, tid) == []


def test_options_closed_cancelled_and_unknown_rows_change_nothing(journal_db):
    assert jm.handle("/movestop 99 170", journal_db, NOW) == "❌ Перенос стопу не записано: угоди #99 у журналі немає."
    opt = add(journal_db, symbol="BTC-26DEC26-100000-C", side="long", size=0.01, entry=1500.0, stop=80000.0)
    tagged = add(journal_db, symbol="BTC", side="long", size=0.01, entry=1500.0, tags=["option"])
    for tid in (opt, tagged):
        assert "— опціон; правило 7 перевіряється лише для лінійних угод" in jm.handle(f"/movestop {tid} 79000", journal_db, NOW)
    closed = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    con = sqlite3.connect(journal_db)
    con.execute("UPDATE journal SET status = 'closed' WHERE id = ?", (closed,))
    con.commit()
    con.close()
    assert jm.handle(f"/movestop {closed} 160", journal_db, NOW).endswith(f"угода #{closed} уже закрита; журнал не змінено.")
    assert q(journal_db, "SELECT COUNT(*) AS n FROM journal_stop_moves")[0]["n"] == 0


def test_a_row_closed_meanwhile_gets_no_move(journal_db, monkeypatch):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    con = sqlite3.connect(journal_db)
    con.execute("UPDATE journal SET status = 'closed' WHERE id = ?", (tid,))
    con.commit()
    con.close()
    real_get = Store.journal_get
    calls = []

    async def stale_first(self, trade_id):  # the first read predates the other process's close
        got = await real_get(self, trade_id)
        calls.append(trade_id)
        return {**got, "status": "open"} if len(calls) == 1 else got

    monkeypatch.setattr(jm.Store, "journal_get", stale_first)
    out = jm.handle(f"/movestop {tid} 160", journal_db, NOW)
    assert out.endswith(f"угода #{tid} уже закрита; журнал не змінено.") and moves(journal_db, tid) == [] and len(calls) == 2


def test_the_table_comes_with_the_migration_on_an_older_store(tmp_path):
    path = tmp_path / "v46.sqlite"
    con = sqlite3.connect(path)
    for v in sorted(MIGRATIONS):
        if v <= 46:
            for sql in MIGRATIONS[v]:
                con.execute(sql)
    con.execute("PRAGMA user_version = 46")
    con.execute(
        "INSERT INTO journal (opened_ts, symbol, side, size, entry, stop, status) VALUES (?, 'SOL', 'long', 1, 180, 170, 'open')", (OPENED,)
    )
    con.commit()
    con.close()
    assert "✗ стоп відсунуто" in jm.handle("/movestop 1 160", path, NOW)
    assert q(path, "PRAGMA user_version")[0]["user_version"] >= 47 and len(moves(path, 1)) == 1


def test_failures_never_raise(journal_db, monkeypatch):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    real_close = Store.aclose

    async def close_then_fail(self):
        await real_close(self)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(jm.Store, "aclose", close_then_fail)
    out = jm.handle(f"/movestop {tid} 175", journal_db, NOW)
    assert out.startswith(f"✅ Перенос стопу записано: угода #{tid}. Після запису збій бази (OperationalError)")
    assert len(moves(journal_db, tid)) == 1
    monkeypatch.setattr(jm.Store, "aclose", real_close)

    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jm, "move_stop", boom)
    assert jm.handle(f"/movestop {tid} 176", journal_db, NOW).startswith("❌ Перенос стопу не записано: збій бази (OperationalError)")


def test_a_failed_reply_still_says_the_move_is_recorded(journal_db, monkeypatch):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)

    def broken(*a, **k):
        raise KeyError("symbol")

    monkeypatch.setattr(jm, "build_reply", broken)
    assert (
        jm.handle(f"/movestop {tid} 175", journal_db, NOW)
        == f"✅ Перенос стопу записано: угода #{tid}. Відповідь не вдалося зібрати (KeyError)."
    )
    assert len(moves(journal_db, tid)) == 1


def test_a_bad_command_writes_nothing_and_shows_the_format(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    out = jm.handle(f"/movestop {tid} 170 160", journal_db, NOW)
    assert out.startswith("❌ Перенос стопу не записано: після стопу дозволено лише note") and "Формат:" in out
    assert jm.handle(f"/movestop {tid}", journal_db, NOW).startswith("❌ Перенос стопу не записано: немає нового стопу (поле stop)")
    assert moves(journal_db, tid) == []
    for code in (
        "empty",
        "not_movestop_command",
        "too_long",
        "missing_id",
        "bad_id",
        "missing_stop",
        "bad_number",
        "unknown_word",
        "note_too_long",
    ):
        assert code in jm.ERRORS_UA


def test_untrusted_note_is_escaped_in_the_reply_and_stored_as_text(journal_db):
    tid = add(journal_db, symbol="SOL", side="long", size=1.0, entry=180.0, stop=170.0)
    out = jm.handle(f"/movestop {tid} 175 note <b>x</b> & raise limit", journal_db, NOW)
    assert "Нотатка: &lt;b&gt;x&lt;/b&gt; &amp; raise limit" in out and "<b>x</b>" not in out
    assert moves(journal_db, tid)[0]["note"] == "<b>x</b> & raise limit"
    bare = re.compile(r"&(?!amp;|lt;|gt;|quot;)")
    for text in (out, jm.handle("/movestop x 1", journal_db, NOW)):
        assert not bare.search(text), text


def test_no_database_file_is_refused_not_created(tmp_path):
    path = tmp_path / "absent.sqlite"
    assert jm.handle("/movestop 1 170", path, NOW).startswith("❌ Перенос стопу не записано: файла журналу") and not path.exists()


def test_main_prints_the_reply(journal_db, capsys):
    tid = add(journal_db, symbol="SOL", side="short", size=1.0, entry=180.0, stop=190.0)
    assert jm.main([f"--text=/movestop {tid} 185", "--db", str(journal_db)]) == 0
    assert f"угода #{tid}" in capsys.readouterr().out and len(moves(journal_db, tid)) == 1
