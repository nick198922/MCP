"""demo_status (item 409 of IDEA-20261102-standing-improvements): the demo block of scripts/checkpoint_report.py as a
read-only MCP tool. A small store with demo_trade rows (made up: closed, open, orphaned, pending, one P&L mismatch);
the tool's numbers must equal the report's on the same DB. No network."""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conftest import FakeEx, State, make_transports
from test_server import call
from tradedesk.analytics import checkpoint as cp
from tradedesk.config import Settings
from tradedesk.runtime import Runtime
from tradedesk.server import build_server
from tradedesk.store import Store
from tradedesk.tools import demo_status as demo_status_tool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import checkpoint_report as script  # noqa: E402

H = 3_600_000
NOW_DT = datetime(2026, 11, 2, 12, tzinfo=UTC)
NOW = int(NOW_DT.timestamp() * 1000)
V9 = cp._ms(2026, 10, 31, 10)  # after S12's v9 epoch
N_OPEN = 12


def _row(lid: str, setup: str, status: str, opened: int | None, **kw) -> dict:
    base = {
        "link_id": lid, "venue": "bybit-demo", "symbol": f"{lid.upper()}/USDT:USDT", "side": "long", "setup": setup,
        "timeframe": "4h", "signal_ts": (opened or V9) - 8 * H, "entry": 1.0, "stop": 0.9, "target": 1.2, "qty": 100.0,
        "leverage": 5, "risk_usd": 100.0, "comment": "c", "status": status, "opened_ts": opened, "fill": 1.0 if opened else None,
        # an open trade has its resting target limit, as every live one had on 05.12 (item 569)
        "tp_link": f"tp-{lid}" if status == "open" else None,
    }  # fmt: skip
    return base | kw


def demo_rows() -> list[dict]:
    rows = []
    for i in range(31):  # S3 v3: 31 closed, mean -0.05 -> a verdict
        o = V9 - 48 * H + i * H
        rows.append(_row(f"s3-{i}", "S3", "closed", o, closed_ts=o + H, r_multiple=-0.05, version="v3"))
    for i in range(3):  # S12 v9: 3 closed -> «рано»
        o = V9 + i * H
        rows.append(_row(f"s12-{i}", "S12", "closed", o, closed_ts=o + H, r_multiple=0.4, version="v9", side="short"))
    # S14: one closed trade whose recorded P&L (-50) disagrees with the prices (+10 = (1.1 - 1.0) * 100, no fees)
    rows.append(_row("bad", "S14", "closed", V9, closed_ts=V9 + H, r_multiple=-0.5, version="v3", exit=1.1, pnl_usd=-50.0, fees_usd=0.0))
    for i in range(N_OPEN):  # S38 v5: open positions, one with its stop at break-even
        kw = {"be_ts": V9 + 2 * H, "be_stop": 1.001} if i == 0 else {}
        rows.append(_row(f"o{i}", "S38", "open", V9 + i * H, version="v5", side="short", **kw))
    rows.append(_row("orph", "S3", "orphaned", V9 + H, version="v3"))
    rows.append(_row("pend", "S28", "pending", None, version="v8", rest_until=NOW + H))
    return rows


async def seed(db: str, rows: list[dict] | None = None) -> None:
    st = Store(db)
    await st.init()
    for row in demo_rows() if rows is None else rows:
        await st.demo_trade_insert(row)
    await st.aclose()


def demo_rt(db_path: str) -> Runtime:
    rt = Runtime(
        Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=db_path),
        transports=make_transports(State()),
        exchange_factory=FakeEx,
    )
    rt.now = lambda: NOW_DT
    return rt


async def demo_envs(db_path: str, *args: dict) -> list[dict]:
    rt = demo_rt(db_path)
    try:
        srv, _ = build_server(rt)
        return [await call(srv, "demo_status", **a) for a in args]
    finally:
        await rt.aclose()


async def test_demo_status_matches_the_checkpoint_report_on_the_same_db(tmp_path):
    db = str(tmp_path / "demo.sqlite")
    await seed(db)
    default, full = await demo_envs(db, {}, {"include_details": True})
    assert default["ok"] and full["ok"] and not default["missing"], default["missing"]
    # the report on the same DB (its read-only loader, its build): the demo rows, notes and S12 rule
    con = script.connect_ro(db)
    rep = script.build_report({"demo_trades": script.load_demo(con)}, NOW)
    con.close()
    want = {r["key"]: r for r in rep["forwards"] if r["group"] == "demo"}
    got = {s["setup"]: s for s in full["data"]["setups"]}
    assert [s["setup"] for s in default["data"]["setups"]] == [s.setup for s in cp.DEMO]
    for spec in cp.DEMO:
        row, s = want[f"demo:{spec.setup}"], got[spec.setup]
        assert (s["n"], s["verdict"], s["side"], s["name"], s["notes"]) == (
            row["n"],
            row["verdict"],
            row["side"],
            row["name"],
            row["notes"],
        )
        assert s["mean_r"] == (None if row["metric"] is None else pytest.approx(row["metric"], abs=1e-4))
        assert s["band"]["n_ref"] == row["band"]["n_ref"]
        assert s["band"]["decision"] == pytest.approx(list(row["band"]["decision"]), abs=1e-9)
        if spec.fill_share is not None:
            fill = want[f"demo:{spec.setup}:fill"]
            assert (s["fill"]["n"], s["fill"]["verdict"], s["fill"]["passport"]) == (fill["n"], fill["verdict"], spec.fill_share)
            # item 543: the compact answer keeps the fill notes too (an n of 0 explained by placements still resting)
            compact = next(x for x in default["data"]["setups"] if x["setup"] == spec.setup)
            assert compact["fill"]["notes"] == s["fill"]["notes"] == fill["notes"]
        else:
            assert "fill" not in s
    assert full["data"]["notes"] == default["data"]["notes"] == rep["notes"]
    assert any(n.startswith("Угоди з розбіжним P&L: 1 — S14") for n in rep["notes"])
    assert any(n.startswith("демо-угоди orphaned") for n in rep["notes"])
    s12 = rep["s12_stop_rule"]
    assert default["data"]["s12_stop_rule"]["verdict"] == s12["verdict"] == cp.EARLY
    assert [c["n"] for c in default["data"]["s12_stop_rule"]["checks"]] == [c["n"] for c in s12["checks"]] == [3, 3]
    # S3 has a verdict on 31 closed trades; the orphan stays out of the sample
    s3 = got["S3"]
    assert (s3["n"], s3["verdict"], s3["mean_r"]) == (31, cp.OK, -0.05)
    assert s3["band"] == {"n_ref": 30, "decision": [-0.719, 0.652], "iid": [-0.473, 0.361], "rolling": [-0.719, 0.652]}


async def test_demo_status_compact_fill_explains_an_empty_n(tmp_path):
    """Item 543: S17 rests 90 days, so its closed trades are not in `fill.n` yet; the compact answer says so."""
    db = str(tmp_path / "demo.sqlite")
    rest = cp._ms(2027, 1, 29)
    rows = [_row("s17c", "S17", "closed", V9, timeframe="1d", version="v10", closed_ts=V9 + H, r_multiple=0.3, rest_until=rest)]
    rows.append(_row("s17p", "S17", "pending", None, timeframe="1d", version="v10", rest_until=rest + 86_400_000))
    await seed(db, rows)
    (env,) = await demo_envs(db, {})
    fill = next(s for s in env["data"]["setups"] if s["setup"] == "S17")["fill"]
    assert (fill["n"], fill["verdict"]) == (0, cp.EARLY)
    assert fill["notes"] == [
        "рано: 0 з 30 розміщень, чий строк минув",
        "розміщень, чий строк ще не минув (у частці поки не враховані): 2, з них уже заповнені 1; найближчий строк минає 2027-01-29 UTC",
    ]


async def test_demo_status_open_positions_compact_and_full(tmp_path):
    db = str(tmp_path / "demo.sqlite")
    await seed(db)
    default, full = await demo_envs(db, {}, {"include_details": True})
    d, f = default["data"], full["data"]
    assert d["open_count"] == f["open_count"] == N_OPEN and d["open_by_setup"] == {"S38": N_OPEN}
    assert d["trades_by_status"] == {"closed": 35, "open": N_OPEN, "orphaned": 1, "pending": 1}
    # newest fills first; the compact list is the head of the full one, cut to the key fields
    assert [x["symbol"] for x in f["open"]] == [f"O{i}/USDT:USDT" for i in reversed(range(N_OPEN))]
    assert d["open"] == [{k: x[k] for k in d["open"][0]} for x in f["open"][:10]]
    assert any(f"the newest 10 of {N_OPEN} open positions" in w for w in default["warnings"])
    assert not any("compact answer" in w for w in full["warnings"])
    be = next(x for x in f["open"] if x["link_id"] == "o0")
    assert (be["stop"], be["initial_stop"], be["break_even_at"]) == (1.001, 0.9, "2026-10-31T12:00+00:00")
    assert be["stop_at_breakeven"] is True and not any("stop_at_breakeven" in x for x in f["open"] if x["link_id"] != "o0")
    # closed trades only with include_details: newest closes first
    assert "closed_recent" not in d and len(f["closed_recent"]) == 35
    assert f["closed_recent"][0]["link_id"] == "s12-2" and f["closed_recent"][0]["r_multiple"] == 0.4
    assert all("notes" not in s for s in d["setups"]) and all("notes" in s for s in f["setups"])
    assert any("NOT evidence of an edge" in w for w in default["warnings"])


async def test_demo_status_flags_a_stop_moved_to_breakeven(tmp_path):
    # item 536: live 04.12 the compact answer showed S38 M short fill 0.6666 with stop 0.6658 (below the fill) and nothing
    # saying the stop had been moved; the flag says so, the key stays out of items whose stop was not moved
    db = str(tmp_path / "demo.sqlite")
    moved = _row("m", "S38", "open", V9 + H, version="v5", side="short", fill=0.6666, entry=0.6666, stop=0.68, target=0.64, be_ts=V9 + 2 * H, be_stop=0.6658)  # fmt: skip
    kept = _row("k", "S38", "open", V9, version="v5", side="short", fill=0.6666, entry=0.6666, stop=0.68, target=0.64)
    await seed(db, rows=[moved, kept])
    default, full = await demo_envs(db, {}, {"include_details": True})
    for env in (default, full):
        m, k = env["data"]["open"]  # newest fill first
        assert m["symbol"] == "M/USDT:USDT" and k["symbol"] == "K/USDT:USDT"
        assert (m["stop"], m["stop_at_breakeven"], m["risk_usd"]) == (0.6658, True, 100.0)  # risk_usd stays the entry risk
        assert k["stop"] == 0.68 and "stop_at_breakeven" not in k
    m = full["data"]["open"][0]
    assert (m["initial_stop"], m["break_even_at"]) == (0.68, "2026-10-31T12:00+00:00")


async def test_demo_status_description_explains_the_breakeven_stop(tmp_path):
    rt = demo_rt(str(tmp_path / "demo.sqlite"))
    try:
        srv, _ = build_server(rt)
        desc = " ".join(next(t.description or "" for t in await srv.list_tools() if t.name == "demo_status").split())
    finally:
        await rt.aclose()
    assert "`stop_at_breakeven: true` (the key is absent otherwise)" in desc
    assert "below a short's" in desc and "the trade can still lose" in desc
    assert "`risk_usd` is the risk at entry" in desc and "not the current risk" in desc


async def test_demo_status_empty_store_answers_early_everywhere(tmp_path):
    db = str(tmp_path / "empty.sqlite")
    await seed(db, rows=[])
    (env,) = await demo_envs(db, {})
    assert env["ok"] and not env["missing"]
    d = env["data"]
    assert d["open_count"] == 0 and d["open"] == [] and d["trades_by_status"] == {} and d["notes"] == []
    assert all(s["n"] == 0 and s["mean_r"] is None and s["verdict"] == cp.EARLY for s in d["setups"])
    assert d["s12_stop_rule"]["verdict"] == cp.EARLY
    assert any("no demo trades in the store" in w for w in env["warnings"])


async def test_demo_status_store_off_or_failing_goes_to_missing(tmp_path):
    (off,) = await demo_envs("", {})
    assert off["ok"] is False and off["data"] is None
    assert [(m["field"], m["reason"]) for m in off["missing"]] == [("store", "config")]

    db = str(tmp_path / "demo.sqlite")
    await seed(db)
    rt = demo_rt(db)
    try:
        srv, _ = build_server(rt)
        await rt.store.init()

        async def broken(*a, **k):
            raise sqlite3.OperationalError("disk I/O error")

        rt.store.demo_trade_list = broken
        env = await call(srv, "demo_status")
    finally:
        await rt.aclose()
    assert env["ok"] is False and env["data"] is None
    assert [(m["field"], m["reason"], m["detail"]) for m in env["missing"]] == [
        ("store", "backend_error", "OperationalError: disk I/O error")
    ]


async def test_demo_status_warns_when_the_store_read_fills_its_row_cap(tmp_path, monkeypatch):
    # review of item 409, finding 1: a read that returns the whole cap may have left the oldest trades out
    db = str(tmp_path / "demo.sqlite")
    await seed(db)
    n = len(demo_rows())
    monkeypatch.setattr(demo_status_tool, "MAX_ROWS", n + 1)
    (below,) = await demo_envs(db, {})
    monkeypatch.setattr(demo_status_tool, "MAX_ROWS", n)
    (at_cap,) = await demo_envs(db, {})
    assert below["ok"] and at_cap["ok"]
    assert not any("cap of" in w for w in below["warnings"])
    assert any(f"cap of {n} demo_trade rows" in w and "older trades may be left out" in w for w in at_cap["warnings"])


def test_demo_status_cuts_a_long_note_at_a_list_boundary(monkeypatch):
    # review of item 440, finding 1: the compact cut ends on a whole list item, not inside a trade id
    monkeypatch.setattr(demo_status_tool, "NOTE_CHARS", 30)
    cut = demo_status_tool._cut_note
    assert cut("short, note") == "short, note"
    assert cut("orphaned: 4 — S38 AAAUSDT, S38 BBBUSDT, S38 CCCUSDT") == "orphaned: 4 — S38 AAAUSDT …"
    assert cut("x, " + "y" * 40) == "x, " + "y" * 25 + " …"  # the only separator is too early: cut by characters
    assert cut("z" * 40) == "z" * 28 + " …"  # no separator: cut by characters
    assert all(len(cut(n)) <= 30 for n in ("x, " + "y" * 40, "z" * 40, "a, b; " + "c" * 40))


def test_demo_status_cut_note_keeps_the_explanatory_tail(monkeypatch):
    # review of item 442, findings 4 and 5: the tail after the list survives the cut, the list still ends on a whole item
    monkeypatch.setattr(demo_status_tool, "NOTE_CHARS", 60)
    cut = demo_status_tool._cut_note
    note = "orphaned: 5 — S38 AAAUSDT, S38 BBBUSDT, S38 CCCUSDT, S38 DDDUSDT, S38 EEEUSDT; check by hand"
    assert cut(note) == "orphaned: 5 — S38 AAAUSDT, S38 BBBUSDT …; check by hand"
    assert len(cut(note)) <= 60
    # a tail longer than a third of the limit is not kept: the note is cut as a plain list
    long_tail = "orphaned: 5 — S38 AAAUSDT, S38 BBBUSDT, S38 CCCUSDT; " + "t" * 25
    assert cut(long_tail) == "orphaned: 5 — S38 AAAUSDT, S38 BBBUSDT …"
    # a tail with no ', ' in the second half of the room left: the list is cut by characters, the tail kept
    no_sep = "orphaned: " + "Q" * 60 + "; check"
    # 41 = 60 (cap) - 7 (len "; check") - 2 (len " …") - 10 (len "orphaned: ")
    assert cut(no_sep) == "orphaned: " + "Q" * 41 + " …; check" and len(cut(no_sep)) == 60


def test_demo_status_cut_note_semicolon_inside_the_last_entry(monkeypatch):
    # review 2026-11-23-demo-status-note-cut, finding 6 (known limitation): a '; ' inside the last trade entry is taken for the explanation
    # separator, so the kept "tail" is a piece of that entry; the cut still fits the cap, ends on a whole item, has ' …'
    monkeypatch.setattr(demo_status_tool, "NOTE_CHARS", 60)
    cut = demo_status_tool._cut_note
    note = "orphaned: 4 — S38 AAAUSDT, S38 BBBUSDT, S38 CCCUSDT, S38 DDDUSDT (qty 0; stuck)"
    out = cut(note)
    assert out == "orphaned: 4 — S38 AAAUSDT, S38 BBBUSDT …; stuck)"
    assert len(out) <= 60 and " …" in out
    head = out.split(" …")[0]
    assert note.startswith(head) and note[len(head) : len(head) + 2] == ", "  # no trade id cut in half


@pytest.mark.parametrize("n_bad", [7, 25])
async def test_demo_status_compact_cut_keeps_the_whole_funding_explanation(tmp_path, n_bad):
    # P&L-mismatch note (docs/verification/2026-11-26-demo-pnl-mismatch.md): with 7+ flagged trades the compact cut keeps
    # the whole explanation (the tail after the last '; '), not a piece of it, and stays within NOTE_CHARS
    db = str(tmp_path / "demo.sqlite")
    bad = [
        _row(f"mismatch-with-a-long-symbol-name-{i:02d}", "S14", "closed", V9, closed_ts=V9 + H, r_multiple=-0.5, version="v3", exit=1.1, pnl_usd=-50.0, fees_usd=0.0)
        for i in range(n_bad)
    ]  # fmt: skip
    await seed(db, rows=bad)
    default, full = await demo_envs(db, {}, {"include_details": True})
    (whole,) = [n for n in full["data"]["notes"] if n.startswith("Угоди з розбіжним P&L")]
    (cut,) = [n for n in default["data"]["notes"] if n.startswith("Угоди з розбіжним P&L")]
    assert whole.startswith(f"Угоди з розбіжним P&L: {n_bad} — ") and len(whole) > demo_status_tool.NOTE_CHARS
    assert whole.endswith(cp.PNL_MISMATCH_TAIL) and cut.endswith(" …" + cp.PNL_MISMATCH_TAIL)
    assert len(cut) <= demo_status_tool.NOTE_CHARS and len(cp.PNL_MISMATCH_TAIL) <= demo_status_tool.NOTE_CHARS // 3
    assert cp.PNL_MISMATCH_TAIL.count("; ") == 1 and cp.PNL_MISMATCH_TAIL.startswith("; ")  # the cut splits on the last '; '
    assert "11 угод, закритих до 03.12 06:11 UTC" in cut and "Пізніші не доведені: scripts/verify_demo_pnl_mismatch.py" in cut
    assert "часткове закриття" not in whole
    assert any("1 long note(s) cut" in w for w in default["warnings"])


async def test_demo_status_names_open_trades_without_a_target_and_aged_unknown_entries(tmp_path):
    # item 569 (review 2026-12-05-demo-trader-states, findings 3 and 4): the two states the trader does not repair are
    # named in `notes`, the same text as the report's; fresh rows and rows with a target or a time exit are not
    db = str(tmp_path / "demo.sqlite")
    rows = demo_rows() + [
        _row("notp", "S38", "open", NOW - 3 * H, version="v5", tp_link=None),
        _row("blank", "S14", "open", NOW - 2 * H, version="v3", tp_link=""),
        _row("fresh", "S38", "open", NOW - 5 * 60_000, version="v5", tp_link=None),  # target placement still under way
        _row("timex", "S38", "open", NOW - 9 * 24 * H, version="v5", tp_link=None, exit_ts=NOW - H),
        _row("unk", "S12", "unknown", NOW - 45 * 60_000, version="v9"),
        _row("unk2", "S12", "unknown", NOW - 9 * 60_000, version="v9"),
    ]
    await seed(db, rows)
    default, full = await demo_envs(db, {}, {"include_details": True})
    assert default["ok"] and full["ok"]
    con = script.connect_ro(db)
    rep = script.build_report({"demo_trades": script.load_demo(con)}, NOW)
    con.close()
    assert default["data"]["notes"] == full["data"]["notes"] == rep["notes"]
    (no_tp,) = [n for n in rep["notes"] if n.startswith("демо-угоди open без ордера цілі")]
    assert ": 2 — S38 NOTP/USDT:USDT 3 год, S14 BLANK/USDT:USDT 2 год;" in no_tp and no_tp.endswith(cp.NO_TARGET_TAIL)
    (unk,) = [n for n in rep["notes"] if n.startswith("демо-угоди unknown")]
    # the link id is printed: nothing else in demo_status shows it for an unknown row
    assert ": 1 — S12 UNK/USDT:USDT 45 хв (unk);" in unk and unk.endswith(cp.UNKNOWN_TAIL)
    rt = demo_rt(db)
    try:
        srv, _ = build_server(rt)
        desc = " ".join(next(t.description or "" for t in await srv.list_tools() if t.name == "demo_status").split())
    finally:
        await rt.aclose()
    assert "open trades with no target order in the journal" in desc and "'unknown' entries" in desc
    assert "each with its link id" in desc and "check the trader log" in desc


async def test_demo_status_cuts_a_long_no_target_note_and_keeps_its_tail(tmp_path):
    db = str(tmp_path / "demo.sqlite")
    rows = [_row(f"no-target-long-symbol-{i:02d}", "S38", "open", NOW - (i + 1) * H, version="v5", tp_link=None) for i in range(30)]
    await seed(db, rows)
    default, full = await demo_envs(db, {}, {"include_details": True})
    (whole,) = [n for n in full["data"]["notes"] if n.startswith("демо-угоди open без ордера цілі")]
    (cut,) = [n for n in default["data"]["notes"] if n.startswith("демо-угоди open без ордера цілі")]
    assert len(whole) > demo_status_tool.NOTE_CHARS >= len(cut) and cut.endswith(" …" + cp.NO_TARGET_TAIL)
    assert any("1 long note(s) cut" in w for w in default["warnings"])


async def test_demo_status_skips_a_corrupt_row_with_a_warning(tmp_path):
    db = str(tmp_path / "demo.sqlite")
    await seed(db)
    con = sqlite3.connect(db)
    con.execute("UPDATE demo_trade SET r_multiple = 'abc' WHERE link_id = 's3-0'")
    con.commit()
    con.close()
    (env,) = await demo_envs(db, {})
    assert env["ok"]
    s3 = next(s for s in env["data"]["setups"] if s["setup"] == "S3")
    assert s3["n"] == 30  # the corrupt row is left out, the rest answers
    assert any("1 stored demo_trade rows skipped" in w for w in env["warnings"])


async def test_demo_status_description_names_the_s28_signal_from_filter(tmp_path):
    """Review C of item 507, remark 2: the compact answer has no S28 name or notes, so the description must say that
    S28's n, mean_r and fill count only signals from 10.11 (score >= 1); the date and threshold are the code's."""
    rt = demo_rt(str(tmp_path / "demo.sqlite"))
    try:
        srv, _ = build_server(rt)
        desc = next(t.description or "" for t in await srv.list_tools() if t.name == "demo_status")
    finally:
        await rt.aclose()
    since = datetime.fromtimestamp(cp.S28_SCORE1_MS / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC")
    assert since == "2026-11-10 00:00 UTC"
    assert (
        f"S28 counts only trades whose signal bar is from {since} (the score >= 1 selection, with its own band and "
        f"first-30 drop threshold {cp.S28_FLOOR_30:.3f}R) in `n`, `mean_r` and `fill`; earlier (score >= 2) trades and "
        "ones without a signal time are left out and named in its notes (include_details=true)."
    ) in " ".join(desc.split())
