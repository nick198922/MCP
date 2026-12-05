"""Parse the owner's one-line Telegram command that records a stop move of an open trade in the local journal
(IDEA-20261018-assistant, rule 7 "do not move the stop away").

    /movestop 12 83500
    /movestop #12 83500 note moved to break-even after CPI
    /movestop 12 83500 нотатка підтягнув під мінімум
    /movestop 12 undo          (alias: скасувати) void the trade's last recorded move

Grammar: ``/movestop ID PRICE`` (ID = the journal id, ``12`` or ``#12``; PRICE = the new stop in the unit of the
trade's entry, analytics.trade_command.parse_number: plain ASCII decimals, optional ``k`` and ``$``, a decimal comma
but never a thousands one) optionally followed by ``note`` (alias ``нотатка``) and the rest of the message, newlines
kept; or ``/movestop ID undo`` with nothing after it. Any other word is an error rather than a guess. Removing a stop
is not a move this command records.

Pure (no I/O). The text is untrusted: the parser is strict, caps the length, drops control and format characters from
the note (helpers shared with analytics.close_command and analytics.trade_command), and only ever yields id, stop and
note. It records history for rule 7 only: it never reads or changes a limit and has nothing to do with orders.
"""

from __future__ import annotations

import re
from typing import Any

from .close_command import _ID_RE, MAX_ID, MAX_NOTE
from .trade_command import MAX_PRICE, MAX_TEXT, clean_text, parse_number

COMMAND = "/movestop"
NOTE_WORDS = frozenset({"note", "нотатка"})
UNDO_WORDS = frozenset({"undo", "скасувати"})
_TOKEN_RE = re.compile(r"\S+")


def _err(code: str, detail: str, field: str | None = None) -> dict[str, Any]:
    return {"ok": False, "move": None, "error": code, "field": field, "detail": detail}


def parse_movestop_command(text: object) -> dict[str, Any]:
    """{ok, move, error, field, detail}. ``move`` (when ok) holds id (int), undo (bool), stop (the new stop, a
    positive number; None for undo) and note (None when not given or for undo). ``error`` codes: empty,
    not_movestop_command, too_long, missing_id, bad_id, missing_stop, bad_number, unknown_word, note_too_long.
    Never raises."""
    if not isinstance(text, str) or not text.strip():
        return _err("empty", "empty message")
    if len(text) > MAX_TEXT:
        return _err("too_long", f"message longer than {MAX_TEXT} characters")
    tokens = [(m.group(), m.end()) for m in _TOKEN_RE.finditer(text)]
    if tokens[0][0].lower().split("@", 1)[0] != COMMAND:
        return _err("not_movestop_command", f"the message does not start with {COMMAND}")
    rest = tokens[1:]
    if not rest or rest[0][0].lower() in NOTE_WORDS:
        return _err("missing_id", "no journal id after the command", "id")
    m = _ID_RE.fullmatch(rest[0][0])
    trade_id = int(m.group(1)) if m else 0
    if not 1 <= trade_id <= MAX_ID:
        return _err("bad_id", f"id must be a positive whole number, got {rest[0][0][:20]!r}", "id")
    if len(rest) < 2 or rest[1][0].lower() in NOTE_WORDS:
        return _err("missing_stop", "no new stop price after the id", "stop")
    if rest[1][0].lower() in UNDO_WORDS:
        if len(rest) > 2:
            return _err("unknown_word", f"unexpected word {rest[2][0][:20]!r}: nothing may follow undo", None)
        return {
            "ok": True,
            "move": {"id": trade_id, "undo": True, "stop": None, "note": None},
            "error": None,
            "field": None,
            "detail": "parsed",
        }
    stop = parse_number(rest[1][0])
    if stop is None or stop > MAX_PRICE:
        return _err("bad_number", f"the stop is not a positive number up to {MAX_PRICE:g}: {rest[1][0][:20]!r}", "stop")

    note = None
    if len(rest) > 2:
        tok, end = rest[2]
        if tok.lower() not in NOTE_WORDS:
            return _err("unknown_word", f"unexpected word {tok[:20]!r}: only note may follow the stop", None)
        note = clean_text(text[end:])
        if len(note) > MAX_NOTE:
            return _err("note_too_long", f"note longer than {MAX_NOTE} characters", "note")
    move = {"id": trade_id, "undo": False, "stop": stop, "note": note or None}
    return {"ok": True, "move": move, "error": None, "field": None, "detail": "parsed"}
