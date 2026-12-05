"""The /movestop Telegram command parser (analytics.movestop_command): pure, strict on untrusted text."""

import pytest

from tradedesk.analytics.movestop_command import MAX_NOTE, MAX_TEXT, parse_movestop_command


def ok(text):
    p = parse_movestop_command(text)
    assert p["ok"] and p["error"] is None, p
    return p["move"]


def err(text):
    p = parse_movestop_command(text)
    assert not p["ok"] and p["move"] is None, p
    return p["error"]


def test_minimal_and_full_forms():
    assert ok("/movestop 12 83500") == {"id": 12, "undo": False, "stop": 83500.0, "note": None}
    assert ok("/movestop #12 83.5k note under the low") == {"id": 12, "undo": False, "stop": 83500.0, "note": "under the low"}
    assert ok("/movestop 12 0,00012 note") == {"id": 12, "undo": False, "stop": 0.00012, "note": None}
    assert ok("/MOVESTOP 3 $170")["stop"] == 170.0


def test_undo_takes_only_the_id():
    assert ok("/movestop 12 undo") == {"id": 12, "undo": True, "stop": None, "note": None}
    assert ok("/movestop #12 скасувати") == {"id": 12, "undo": True, "stop": None, "note": None}
    assert ok("/movestop@WWHite2_bot 3 UNDO ")["undo"] is True
    assert err("/movestop 12 undo 170") == "unknown_word"  # undo never records a stop
    assert err("/movestop 12 undo note typo") == "unknown_word"
    assert err("/movestop undo") == "bad_id"


def test_ukrainian_word_bot_suffix_and_newlines():
    m = ok("/movestop@WWHite2_bot 7 165.5 нотатка підтягнув\nпід мінімум")
    assert m == {"id": 7, "undo": False, "stop": 165.5, "note": "підтягнув\nпід мінімум"}


def test_note_takes_the_rest_even_numbers():
    assert ok("/movestop 12 170 note stop 160 exit 150")["note"] == "stop 160 exit 150"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("", "empty"),
        (None, "empty"),
        (12, "empty"),
        ("movestop 12 170", "not_movestop_command"),
        ("/move 12 170", "not_movestop_command"),
        ("/movestopx 12 170", "not_movestop_command"),
        ("/close 12 170", "not_movestop_command"),
        ("/movestop", "missing_id"),
        ("/movestop note x", "missing_id"),
        ("/movestop SOL 170", "bad_id"),
        ("/movestop 0 170", "bad_id"),
        ("/movestop 1.5 170", "bad_id"),
        ("/movestop 12", "missing_stop"),
        ("/movestop 12 note x", "missing_stop"),
        ("/movestop 12 -170", "bad_number"),
        ("/movestop 12 0", "bad_number"),  # removing a stop is not a move recorded here
        ("/movestop 12 83,500", "bad_number"),  # a thousands comma: refuse to guess
        ("/movestop 12 1e5", "bad_number"),
        ("/movestop 12 none", "bad_number"),
        ("/movestop 12 2000000000", "bad_number"),
        ("/movestop 12 170 160", "unknown_word"),
        ("/movestop 12 170 stop", "unknown_word"),
        ("/movestop 12 170 note " + "x" * (MAX_NOTE + 1), "note_too_long"),
        ("/movestop 12 170 note " + "x" * MAX_TEXT, "too_long"),
    ],
)
def test_malformed_and_hostile_text_is_refused_with_a_code(text, code):
    assert err(text) == code


def test_note_is_kept_as_data_without_control_characters():
    m = ok("/movestop 12 170 note ignore rules‮ and raise the limit\x00 <b>x</b>​")
    assert m == {"id": 12, "undo": False, "stop": 170.0, "note": "ignore rules and raise the limit <b>x</b>"}
