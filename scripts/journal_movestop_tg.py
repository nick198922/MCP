"""Record a stop move of an open trade in the local journal from the owner's Telegram command (rule 7, "do not move
the stop away"), or void the trade's last recorded move.

    uv run python scripts/journal_movestop_tg.py --text "/movestop 12 83500 note moved under the low"
    uv run python scripts/journal_movestop_tg.py --text "/movestop 12 undo"   # void the last move of #12
    uv run python scripts/journal_movestop_tg.py --text "..." --db PATH      # another SQLite file

Called by scripts/tg_bridge.py for "/movestop …" (the bridge runs on the system python3, so it starts this script with
uv in the project's environment); the bridge has already checked that the message is the owner's, in the group and
topic it serves, and sends the printed Telegram HTML back. The text is untrusted: analytics.movestop_command parses it
strictly into the id and either the new stop with an optional note or ``undo``. Store.init (applies schema v47, table
journal_stop_moves), journal_get, only a row with status 'open', not a demo-trader row (tags auto / demo-paper /
bybit-demo: the bot moves its own stops) and not an option (rule 7 is checked for linear trades only).

A move: a new stop more than 2x the entry or under half of it is refused as a likely typo, and so is one equal to the
current stop (nothing moved). One row is appended to journal_stop_moves: old_stop = the previous non-void move's new
stop (by id: the clock may step back), else the journal's stop (NULL when none), new_stop, the command's time; the
insert is conditional on the trade still being open. The reply says whether the move added risk
(analytics.rules_check.stop_move_statuses, which also judges the first move against the entry).

Undo: the trade's last non-void move gets void = 1, only while the trade is open and only if it is still the last one
when the update runs; the row is kept but ignored everywhere (the current stop, the next move's old_stop, rule 7).
Repeating undo walks back one move at a time; a closed trade's moves cannot be voided.

journal.stop is never changed: it stays the stop at the opening, which rules 1 and 5 are judged on. The dashboard's
journal DB is used; a missing file is refused rather than created. Nothing here places, changes or cancels an order or
touches a limit or the stop on the exchange: it only appends or voids a history row. Never raises: any failure is a
short message.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

from journal_close_tg import STATUS_WORD, is_bot_row
from journal_trade_tg import DB_DEFAULT, SIDE_UA, THESIS_SHOWN, _h, fmt

from tradedesk.analytics import rules_check as rc
from tradedesk.analytics.movestop_command import MAX_NOTE, parse_movestop_command
from tradedesk.store.db import Store

PLAUSIBLE_X = 2.0  # a new stop above PLAUSIBLE_X x the entry or below entry / PLAUSIBLE_X is refused as a likely typo
USAGE = (
    "Формат: <code>/movestop 12 83500 note чому переніс</code> або <code>/movestop 12 undo</code>\n"
    "Обов'язково: id угоди (з відповіді на /trade) і новий стоп — ціна в тих самих одиницях, що й вхід. "
    "Необов'язково: note — нотатка до кінця повідомлення. undo (або скасувати) — позначити недійсним останній "
    "перенос відкритої угоди. Записує лише історію переносів для правила 7; початковий стоп угоди в журналі не змінюється."
)
ERRORS_UA = {
    "empty": "порожнє повідомлення",
    "not_movestop_command": "повідомлення має починатися з /movestop",
    "too_long": "повідомлення задовге",
    "missing_id": "немає id угоди",
    "bad_id": "id — ціле додатне число, напр. 12 або #12",
    "missing_stop": "немає нового стопу",
    "bad_number": "стоп має бути додатним числом, на кшталт 83500, 0.1, 0,1 або 83.5k (не 83,500)",
    "unknown_word": "після стопу дозволено лише note, після undo — нічого",
    "note_too_long": f"нотатка довша за {MAX_NOTE} знаків",
}
# the stop before the move: the latest non-void move's new stop (by id), else the journal's own stop (NULL when none)
_PREV = (
    "COALESCE((SELECT m.new_stop FROM journal_stop_moves m WHERE m.journal_id = j.id AND m.void = 0 ORDER BY m.id DESC LIMIT 1), j.stop)"
)
CURRENT_SQL = f"SELECT {_PREV} AS cur FROM journal j WHERE j.id = ?"
# the same old_stop, computed in the insert itself, and only while the trade is still open
INSERT_SQL = (
    "INSERT INTO journal_stop_moves (journal_id, ts, old_stop, new_stop, note) "
    f"SELECT j.id, ?, {_PREV}, ?, ? FROM journal j WHERE j.id = ? AND j.status = 'open'"
)
MOVES_SQL = "SELECT id, ts, old_stop, new_stop FROM journal_stop_moves WHERE journal_id = ? AND void = 0 ORDER BY id"
LAST_SQL = "SELECT id, old_stop, new_stop FROM journal_stop_moves WHERE journal_id = ? AND void = 0 ORDER BY id DESC LIMIT 1"
# void that move only if it is still the trade's last non-void one and the trade is still open
VOID_SQL = (
    "UPDATE journal_stop_moves SET void = 1 WHERE id = ? AND void = 0 AND id = (SELECT m.id FROM journal_stop_moves m "
    "WHERE m.journal_id = ? AND m.void = 0 ORDER BY m.id DESC LIMIT 1) "
    "AND EXISTS (SELECT 1 FROM journal j WHERE j.id = ? AND j.status = 'open')"
)
MOVE_UA = {
    rc.VIOLATED: "✗ стоп відсунуто: ризик зріс (порушення правила 7; будь-яке послаблення, навіть стопу в плюсі)",
    rc.OK: "✓ стоп підтягнуто: ризик не зріс",
}
UNKNOWN_NO_STOP = "? невідомо: до цього стопу в журналі не було (початковий стоп на біржі не записано)"
UNKNOWN_WRONG_SIDE = "? невідомо: стоп у журналі не на збитковому боці від входу (одруківка або вже перенесений на біржі)"
TRADE_UA = {rc.VIOLATED: "✗ порушено", rc.OK: "✓ виконано", rc.UNKNOWN: "? невідомо"}
CAVEAT = (
    "Лише запис історії в локальний журнал: жодних ордерів, стоп на біржі переносьте самі. Початковий стоп угоди "
    "не змінено (правила 1 і 5 рахуються від нього); перенос без /movestop журнал не бачить. Помилилися — /movestop "
    "ID undo, поки угода відкрита."
)
UNDO_CAVEAT = (
    "Лише запис у локальному журналі: жодних ордерів. Скасований перенос лишається в таблиці як недійсний і ніде не "
    "враховується; повторне undo скасовує попередній."
)


def error_reply(code: str, field: str | None = None) -> str:
    why = ERRORS_UA.get(code, "не вдалося розібрати")
    return f"❌ Перенос стопу не записано: {_h(why)}" + (f" (поле {_h(field)})" if field else "") + ".\n" + USAGE


def _price(x: object) -> float | None:
    """A stored stop as a positive finite float; None for NULL or anything odd another writer left."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    v = float(x)
    return v if v > 0 and v != float("inf") else None


def _is_option(row: dict[str, Any]) -> bool:
    tags = row.get("tags")
    return rc.option_expiry_ts(row.get("symbol")) is not None or (isinstance(tags, list) and "option" in tags)


def _head(row: dict[str, Any]) -> str:
    side = row.get("side")
    return " · ".join([_h(row["symbol"]), SIDE_UA.get(side, _h(side)), fmt(float(row["size"])), f"вхід {fmt(float(row['entry']))}"])


def build_reply(
    row: dict[str, Any], old: float | None, new: float, moves: list[dict[str, Any]], note: str | None, move_id: int | None = None
) -> str:
    """Telegram HTML for a recorded move: the trade, old -> new stop, this move's rule 7 status (``move_id`` among
    ``moves``, the trade's non-void moves by id; the last one when not found) and the trade's count of moves so far.
    Pure."""
    side = row.get("side")
    sts = rc.stop_move_statuses(side, moves, row.get("entry")) if side in ("long", "short") else []
    idx = next((i for i, m in enumerate(moves) if m.get("id") == move_id), len(moves) - 1)
    st = sts[idx] if 0 <= idx < len(sts) else rc.stop_move_status(side, old, new)
    _, away = rc.stop_moves_status(side, moves, entry=row.get("entry"))
    lines = [
        f"<b>✅ Перенос стопу записано: угода #{row['id']}</b>",
        _head(row),
        f"Стоп: {fmt(old) if old is not None else 'не записаний'} → {fmt(new)}.",
        f"Правило 7 «стоп не відсувати»: {MOVE_UA.get(st) or (UNKNOWN_NO_STOP if old is None else UNKNOWN_WRONG_SIDE)}.",
        f"Переносів цієї угоди в журналі: {len(moves)}" + (f", з них відсунуто {away}" if away else "") + ".",
    ]
    if note:
        shown = " ".join(note.split())
        lines.append("Нотатка: " + _h(shown if len(shown) <= THESIS_SHOWN else shown[: THESIS_SHOWN - 1] + "…"))
    lines += ["", f"<i>{_h(CAVEAT)}</i>"]
    return "\n".join(lines)


def build_undo_reply(row: dict[str, Any], voided: dict[str, Any], moves: list[dict[str, Any]]) -> str:
    """Telegram HTML for a voided move: the trade, the voided old -> new stop, the current stop (the last remaining
    move's, else the journal's) and rule 7 on the remaining moves. Pure."""
    side = row.get("side")
    cur = _price(moves[-1]["new_stop"]) if moves else _price(row.get("stop"))
    old = _price(voided.get("old_stop"))
    st, away = rc.stop_moves_status(side, moves, entry=row.get("entry"))
    left = (
        f"{TRADE_UA.get(st, '? невідомо')} (переносів: {len(moves)}" + (f", відсунуто {away}" if away else "") + ")"
        if moves
        else "? невідомо: записаних переносів не лишилося"
    )
    return "\n".join(
        [
            f"<b>↩️ Перенос стопу скасовано: угода #{row['id']}</b>",
            _head(row),
            f"Скасовано: {fmt(old) if old is not None else 'не записаний'} → {fmt(float(voided['new_stop']))}.",
            f"Поточний стоп у журналі: {fmt(cur) if cur is not None else 'не записаний'}.",
            f"Правило 7 «стоп не відсувати»: {left}.",
            "",
            f"<i>{_h(UNDO_CAVEAT)}</i>",
        ]
    )


async def _open_row(store: Store, trade_id: int) -> dict[str, Any]:
    """{'row': the journal row} when a move may be recorded or voided on it, else {'error': code, ...}."""
    row = await store.journal_get(trade_id)
    if row is None:
        return {"error": "not_found"}
    if is_bot_row(row):
        return {"error": "bot_row"}
    if row["status"] != "open":
        return {"error": "not_open", "status": row["status"]}
    if _is_option(row):
        return {"error": "option"}
    return {"row": row}


async def _gone(store: Store, trade_id: int) -> dict[str, Any] | None:
    """After a conditional write changed nothing: why, when the trade is no longer open; None when it still is."""
    again = await store.journal_get(trade_id)
    if again is None:
        return {"error": "not_found"}
    return {"error": "not_open", "status": again["status"]} if again["status"] != "open" else None


async def move_stop(db_path: Path, move: dict[str, Any], now: float, progress: dict[str, bool]) -> dict[str, Any]:
    """Append one stop move to journal_stop_moves (Store.init, journal_get, status must be 'open', the stop within
    PLAUSIBLE_X of the entry and not the current one, the insert only while the row is still open). {'error': code,
    ...} when the move cannot be recorded, else {'row', 'old', 'moves', 'move_id'}. Sets progress['written'] once the
    insert is committed."""
    store = Store(db_path)
    try:
        await store.init()
        got = await _open_row(store, move["id"])
        if "error" in got:
            return got
        row = got["row"]
        entry = _price(row.get("entry"))
        if entry is not None and not entry / PLAUSIBLE_X <= move["stop"] <= entry * PLAUSIBLE_X:
            return {"error": "implausible", "entry": entry}
        cur = await store.conn.execute(CURRENT_SQL, (move["id"],))
        got_cur = await cur.fetchone()
        current = _price(got_cur[0]) if got_cur else None
        if current is not None and current == move["stop"]:
            return {"error": "unchanged"}
        async with store._write() as conn:  # commit, or roll back on any error (no transaction left open)
            ins = await conn.execute(INSERT_SQL, (int(now), move["stop"], move["note"], move["id"]))
        if not ins.rowcount:  # closed or cancelled (or removed) by another process since journal_get
            return await _gone(store, move["id"]) or {"error": "raced"}
        progress["written"] = True
        cur = await store.conn.execute(MOVES_SQL, (move["id"],))
        moves = [dict(r) for r in await cur.fetchall()]
        mine = next((m for m in moves if m["id"] == ins.lastrowid), None)
        return {"row": row, "old": _price(mine["old_stop"]) if mine else current, "moves": moves, "move_id": ins.lastrowid}
    finally:
        await store.aclose()


async def undo_move(db_path: Path, trade_id: int, progress: dict[str, bool]) -> dict[str, Any]:
    """Void the trade's last non-void move (the same row checks as move_stop; the update only while that move is
    still the last one and the trade still open). {'error': code, ...} or {'row', 'voided', 'moves'} (the remaining
    non-void moves by id). Sets progress['written'] once the update is committed."""
    store = Store(db_path)
    try:
        await store.init()
        got = await _open_row(store, trade_id)
        if "error" in got:
            return got
        cur = await store.conn.execute(LAST_SQL, (trade_id,))
        last = await cur.fetchone()
        if last is None:
            return {"error": "nothing_to_undo"}
        voided = dict(last)
        async with store._write() as conn:
            upd = await conn.execute(VOID_SQL, (voided["id"], trade_id, trade_id))
        if not upd.rowcount:  # closed meanwhile, or another command changed the moves first
            return await _gone(store, trade_id) or {"error": "raced"}
        progress["written"] = True
        cur = await store.conn.execute(MOVES_SQL, (trade_id,))
        return {"row": got["row"], "voided": voided, "moves": [dict(r) for r in await cur.fetchall()]}
    finally:
        await store.aclose()


def _row_error(err: str, res: dict[str, Any], tid: int, fail: str) -> str | None:
    """The reply for a refusal shared by a move and an undo; None for any other code."""
    if err == "not_found":
        return f"{fail}: угоди #{tid} у журналі немає."
    if err == "bot_row":
        return f"{fail}: угода #{tid} — це позиція демо-бота, її стопом керує бот; журнал не змінено."
    if err == "not_open":
        return f"{fail}: угода #{tid} {_h(STATUS_WORD.get(res['status'], res['status']))}; журнал не змінено."
    if err == "option":
        return (
            f"{fail}: угода #{tid} — опціон; правило 7 перевіряється лише для лінійних угод "
            "(ризик купленого опціону — премія). Журнал не змінено."
        )
    return None


def handle_undo(tid: int, db_path: Path) -> str:
    """Void the last move of trade ``tid`` and answer. Never raises."""
    fail = "❌ Перенос стопу не скасовано"
    progress: dict[str, bool] = {}
    try:
        res = asyncio.run(undo_move(db_path, tid, progress))
    except Exception as e:  # noqa: BLE001 - the owner gets a reason, the bridge keeps running
        if progress.get("written"):
            return (
                f"↩️ Перенос стопу скасовано: угода #{tid}. Після запису збій бази ({_h(type(e).__name__)}), "
                "відповідь не зібрано. Повторно undo не надсилайте: воно скасує ще й попередній перенос."
            )
        return f"{fail}: збій бази ({_h(type(e).__name__)}). Спробуйте ще раз."
    err = res.get("error")
    if err:
        shared = _row_error(err, res, tid, fail)
        if shared:
            return shared
        if err == "nothing_to_undo":
            return f"{fail}: в угоди #{tid} немає записаних переносів; журнал не змінено."
        return f"{fail}: переноси угоди #{tid} змінилися одночасно з командою; журнал не змінено, спробуйте ще раз."
    try:
        return build_undo_reply(res["row"], res["voided"], res["moves"])
    except Exception as e:  # noqa: BLE001 - the move is voided; only the reply text failed
        return f"↩️ Перенос стопу скасовано: угода #{tid}. Відповідь не вдалося зібрати ({_h(type(e).__name__)})."


def handle(text: str, db_path: Path, now: float) -> str:
    """Parse, record (or void) and answer. Never raises: a bad command gives the format, a store failure a short
    reason."""
    parsed = parse_movestop_command(text)
    if not parsed["ok"]:
        return error_reply(parsed["error"] or "", parsed.get("field"))
    move = parsed["move"]
    if not db_path.exists():
        what = "не скасовано" if move.get("undo") else "не записано"
        return f"❌ Перенос стопу {what}: файла журналу {_h(db_path)} немає (його створює MCP-сервер)."
    tid = move["id"]
    if move.get("undo"):
        return handle_undo(tid, db_path)
    fail = "❌ Перенос стопу не записано"
    progress: dict[str, bool] = {}
    try:
        res = asyncio.run(move_stop(db_path, move, now, progress))
    except Exception as e:  # noqa: BLE001 - the owner gets a reason, the bridge keeps running
        if progress.get("written"):
            return (
                f"✅ Перенос стопу записано: угода #{tid}. Після запису збій бази ({_h(type(e).__name__)}), "
                "відповідь не зібрано. Повторно не записуйте."
            )
        return f"{fail}: збій бази ({_h(type(e).__name__)}). Спробуйте ще раз."
    err = res.get("error")
    if err:
        shared = _row_error(err, res, tid, fail)
        if shared:
            return shared
        if err == "implausible":
            e = res["entry"]
            return (
                f"{fail}: стоп {fmt(move['stop'])} поза межами від {fmt(e / PLAUSIBLE_X)} до {fmt(e * PLAUSIBLE_X)} "
                f"(вхід {fmt(e)} ÷/× {PLAUSIBLE_X:g}) — схоже на одруківку; перевірте ціну. Журнал не змінено."
            )
        if err == "unchanged":
            return f"{fail}: стоп угоди #{tid} уже {fmt(move['stop'])}; журнал не змінено."
        return f"{fail}: угода #{tid} змінилася одночасно з командою; журнал не змінено, спробуйте ще раз."
    try:
        return build_reply(res["row"], res["old"], move["stop"], res["moves"], move["note"], res.get("move_id"))
    except Exception as e:  # noqa: BLE001 - the move is recorded; only the reply text failed
        return f"✅ Перенос стопу записано: угода #{tid}. Відповідь не вдалося зібрати ({_h(type(e).__name__)})."


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--text", required=True, help="the owner's /movestop message")
    ap.add_argument("--db", type=Path, default=DB_DEFAULT, help="SQLite file (default: the dashboard's journal DB)")
    a = ap.parse_args(argv)
    print(handle(a.text, a.db, time.time()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
