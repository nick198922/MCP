"""Item 569 of the standing card (review docs/reviews/2026-12-05-demo-trader-states.md, findings 3 and 4): the demo
notes name ``open`` trades with no target order in the journal and ``unknown`` entries older than the trader's resolve
window. Pure: rows in, Ukrainian notes out, time passed in. The fixes stay in execution/ (not touched here)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tradedesk.analytics import checkpoint as cp
from tradedesk.execution import demo_trader as dt

H, M = 3_600_000, 60_000
NOW = int(datetime(2026, 12, 5, 13, tzinfo=UTC).timestamp() * 1000)


def _t(lid: str, status: str, opened: object, setup: str = "S38", **kw) -> dict:
    row = {"link_id": lid, "setup": setup, "symbol": f"{lid.upper()}/USDT:USDT", "timeframe": "4h", "status": status}
    sig = opened - 8 * H if isinstance(opened, int) else None
    return row | {"opened_ts": opened, "signal_ts": sig, "tp_link": None, "exit_ts": None} | kw


def _note(trades: list[dict], prefix: str) -> str | None:
    found = [n for n in cp.demo_state_notes(trades, NOW) if n.startswith(prefix)]
    assert len(found) <= 1
    return found[0] if found else None


NO_TP, UNK = "демо-угоди open без ордера цілі", "демо-угоди unknown"


def test_resolve_window_copy_matches_the_demo_trader():
    """analytics/ may not import execution/: the copy must stay the trader's window."""
    assert cp.UNKNOWN_GRACE_MS == dt.UNKNOWN_GRACE_MS == 10 * M


def test_nothing_to_say_gives_no_note():
    ok = [
        _t("tp", "open", NOW - 5 * H, tp_link="tp-x"),
        _t("closed", "closed", NOW - 30 * 24 * H),  # 21-22.10 rows without tp_link were closed: not named
        _t("pend", "pending", NOW - 5 * H),
        _t("rej", "rejected", NOW - 5 * H),
    ]
    assert cp.demo_state_notes(ok, NOW) == []
    assert cp.demo_state_notes([], NOW) == []
    assert not any(n.startswith((NO_TP, UNK)) for n in cp.demo_notes([], ok, NOW))


def test_open_without_a_target_order_is_named_oldest_first():
    rows = [
        _t("b", "open", NOW - 2 * H, setup="S14"),
        _t("a", "open", NOW - 30 * H),
        _t("blank", "open", NOW - 11 * M, tp_link="  "),
        _t("tp", "open", NOW - 5 * H, tp_link="tp-tp"),
        _t("timex", "open", NOW - 9 * 24 * H, exit_ts=NOW - H),  # time exit under way: the trader cancelled the target
        _t("fresh", "open", NOW - 9 * M),  # between status=open and _place_target
        _t("edge", "open", NOW - cp.TARGET_GRACE_MS),  # exactly at the window: not yet
        _t("future", "open", NOW + H),  # after now_ms: unseen
    ]
    note = _note(rows, NO_TP)
    assert note == (
        "демо-угоди open без ордера цілі в журналі (tp_link порожній, виходу за часом нема, вхід понад 10 хв тому): 3 — "
        "S38 A/USDT:USDT 30 год, S14 B/USDT:USDT 2 год, S38 BLANK/USDT:USDT 11 хв" + cp.NO_TARGET_TAIL
    )
    # the wording does not claim there is no target: the venue may hold a position-level take-profit
    assert "take-profit позиції" in note and "перевірити ціль і стоп на біржі" in note
    assert "знахідка 3" in note


def test_garbage_and_missing_fields():
    rows = [
        _t("nostamp", "open", None, signal_ts=None),  # no time at all: skipped
        _t("sigonly", "open", None, signal_ts=NOW - 20 * H),  # dated by its signal bar
        _t("strts", "open", "abc", signal_ts=NOW - 5 * H),  # garbage opened_ts: signal bar
        _t("badexit", "open", NOW - 3 * H, exit_ts="soon"),  # non-numeric exit_ts: no time exit known, named
        _t("zeroexit", "open", NOW - 4 * H, exit_ts=0),
        _t("numtp", "open", NOW - 6 * H, tp_link=123),  # a non-string link is not a link id
        _t("nan", "open", float("nan"), signal_ts=float("inf")),  # neither time usable: skipped
        {"status": "open"},  # nothing else: skipped, no raise
        {},
    ]
    note = _note(rows, NO_TP)
    assert note is not None and note.split(":", 1)[1].startswith(" 5 — ")
    named = note.split(" — ", 1)[1].split(";", 1)[0]
    assert named == (
        "S38 SIGONLY/USDT:USDT 20 год, S38 NUMTP/USDT:USDT 6 год, S38 STRTS/USDT:USDT 5 год, "
        "S38 ZEROEXIT/USDT:USDT 4 год, S38 BADEXIT/USDT:USDT 3 год"
    )
    no_name = [{"status": "unknown", "opened_ts": NOW - H, "link_id": "lid-1"}, {"status": "unknown", "opened_ts": NOW - H}]
    # no symbol: named by its link id once, not twice; neither: no raise
    assert ": 2 — ? None 1 год, ? lid-1 1 год;" in (_note(no_name, UNK) or "")


@pytest.mark.parametrize(("age", "named"), [(9 * M, False), (10 * M, False), (10 * M + 1, True), (3 * H, True)])
def test_unknown_past_the_resolve_window(age, named):
    # the trader rejects an order the venue does not know only when now - opened_ts > 10 min (strictly)
    rows = [_t("u", "unknown", NOW - age, setup="S12"), _t("p", "pending", NOW - 5 * H)]
    note = _note(rows, UNK)
    assert (note is not None) is named
    if named:
        assert note == (
            "демо-угоди unknown (відповідь на ордер входу загублено або не записано, ордера на біржі може не бути) "
            f"понад 10 хв від розміщення: 1 — S12 U/USDT:USDT {cp._age(age)} (u)" + cp.UNKNOWN_TAIL
        )
        # no single cause, no promise that the hourly cycle has it in hand: an older row points to the trader log
        assert "лише годинним циклом" in note and "Старший за годину" in note and "лог трейдера" in note
        assert "до години" not in note


def test_unknown_names_each_link_id():
    rows = [_t("b", "unknown", NOW - H, setup="S14"), _t("a", "unknown", NOW - 2 * H)]
    assert ": 2 — S38 A/USDT:USDT 2 год (a), S14 B/USDT:USDT 1 год (b);" in (_note(rows, UNK) or "")
    # the no-target note keeps its form (its rows are found by symbol and setup on the venue)
    assert "(o)" not in (_note([_t("o", "open", NOW - H)], NO_TP) or "")


def test_unknown_dated_by_the_placement_else_the_signal():
    rows = [_t("nots", "unknown", None, signal_ts=NOW - 2 * H), _t("none", "unknown", None, signal_ts=None)]
    assert ": 1 — S38 NOTS/USDT:USDT 2 год (nots);" in (_note(rows, UNK) or "")


def test_tails_survive_the_compact_cut():
    """One '; ' each, at the start, and short enough that tools/demo_status keeps the whole tail."""
    from tradedesk.tools.demo_status import NOTE_CHARS

    for tail in (cp.NO_TARGET_TAIL, cp.UNKNOWN_TAIL):
        assert tail.startswith("; ") and tail.count("; ") == 1 and len(tail) <= NOTE_CHARS // 3


def test_report_notes_carry_both_in_order():
    trades = [_t("o", "open", NOW - 3 * H), _t("u", "unknown", NOW - H)]
    notes = cp.build({"demo_trades": trades}, NOW)["notes"]
    i, j = (next(k for k, n in enumerate(notes) if n.startswith(p)) for p in (NO_TP, UNK))
    assert i < j
    assert cp.demo_block(trades, NOW)["notes"][-2:] == [notes[i], notes[j]]
