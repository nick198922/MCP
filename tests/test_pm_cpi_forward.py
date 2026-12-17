"""Forward scanner of IDEA-20261028-pm-cpi-brackets-vs-nowcast-forward, step 2 (item 484): scripts/pm_cpi_forward.py.

No network: Gamma is an ``httpx.MockTransport`` in-process and an unreachable proxy (127.0.0.1:9) in the subprocesses;
the time is a parameter. Prices of the decision tests are synthetic; the fixture of 26.11 is used only where the
registration asks for it (the CODE_PATHS list), and no decision on it is asserted.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest

from tradedesk.analytics.pm_cpi import book_depth, bracket_prob, brackets, brier_release, clv, row_digest, with_book
from tradedesk.collector.pm_cpi_snapshot import SERIES
from tradedesk.config import Settings
from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.core.ratelimit import TokenBucket
from tradedesk.runtime import Runtime
from tradedesk.store import Store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pm_cpi_forward as f  # noqa: E402
import verify_pm_cpi_step0 as v0  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "pm_cpi_snapshot_2026-11-26.json"
R = "2026-12-10"
AT_T7 = datetime(2026, 12, 3, 21, 30, tzinfo=UTC)
AT_T3 = datetime(2026, 12, 7, 22, 10, tzinfo=UTC)
AT_T1 = datetime(2026, 12, 9, 21, 30, tzinfo=UTC)
TITLES = ["≤3.3%", "3.4%", "3.5%", "3.6%", "3.7%", "3.8%", "3.9%", "4.0%", "4.1%", "4.2%", "4.3%", "≥4.4%"]
ASKS = {"3.8%": 0.10, "3.7%": 0.11}  # synthetic: q(3.8) ~ 0.239, q(3.7) ~ 0.207 at mu 3.79, sd 0.164; the rest 0.50
RULES = "the 12-month change ... before seasonal adjustment ... with only one decimal point ..."
GH = ("GitHub", "noreply@github.com")


def _ts(day: str, hm: str = "15:40") -> int:
    return int(datetime.fromisoformat(f"{day}T{hm}:00+00:00").timestamp())


def _bracket(series, eid, slug, end, i, title, ask, ts, fee_type="economics_fees", **kw):
    bid = round(ask - 0.01, 4) if ask is not None else None
    return {"series": series, "event_id": eid, "event_slug": slug, "end_date": end, "market_id": f"{eid}m{i}",
            "title": title, "fee_type": fee_type, "token": f"{eid}t{i}", "book": True, "bid": bid, "ask": ask,
            "bid_usd": 5.0, "ask_usd": 30.0, "book_ts_ms": ts * 1000, "read_ts": ts, **kw}  # fmt: skip


def synth_brackets(day, asks=None, yoy_slug="november-inflation-us-annual", extra=()):
    ts = _ts(day)
    asks = {**ASKS, **(asks or {})}
    yoy = [_bracket("10007", "e1", yoy_slug, "2026-12-10T13:30:00Z", i, t, asks.get(t, 0.5), ts) for i, t in enumerate(TITLES)]
    mom = [_bracket("10008", "e2", "november-inflation-us-monthly", "2026-12-11T04:59:00Z", i, t, 0.3, ts)
           for i, t in enumerate(["≤0.1%", "0.2%", "≥0.3%"])]  # fmt: skip
    core = [_bracket("11905", "e3", "core-cpi-yoy-november-2026", "2026-12-10T13:30:00Z", i, t, 0.3, ts)
            for i, t in enumerate(["≤2.8%", "2.9%", "≥3.0%"])]  # fmt: skip
    return [*yoy, *mom, *core, *extra]


def synth_depth(brs):
    main = {}
    for b in brs:
        if b.get("book") and isinstance(b.get("ask"), float) and math.isfinite(b["ask"]):
            main[b["token"]] = {"read_ts": b["read_ts"], "min_size": 5.0, "bids": [[b["bid"], 100.0]],
                                "asks": [[b["ask"], 300.0], [round(b["ask"] + 0.02, 4), 1000.0]]}  # fmt: skip
    return {"main": main, "early": []}


def base_row(day, brs, depth, **kw):
    ts = _ts(day)
    row = {"day": day, "created_ts": ts - 600, "updated_ts": ts + 60, "status": "complete", "late": 0, "cf_tries": 1,
           "cf_fetches": 1, "books_tries": 1, "cf_year_ts": ts - 60, "cf_month_ts": ts - 60, "cf_year_sha": "a" * 64,
           "cf_month_sha": "b" * 64, "cf_stamp_year": f"{day} 00:00", "cf_last_day_year": day, "cf_last_day_month": day,
           "cf_fresh": 1, "target": "2026-11", "mom_target": "2026-11", "yoy_headline_pct": 3.79, "cf_points": "{}",
           "books": json.dumps({"series_listed": list(SERIES), "counts": {}, "brackets": brs}), "books_paired": 1,
           "books_early": None, "books_depth_z": zlib.compress(json.dumps(depth).encode()), "books_ts": ts,
           "n_events": len({b["event_id"] for b in brs}), "n_brackets": len(brs), "n_quoted": len(brs)}  # fmt: skip
    return {**row, **kw}


def synth_row(day, asks=None, **kw):
    brs = synth_brackets(day, asks)
    return base_row(day, brs, synth_depth(brs), **kw)


def fixture_row(day):
    """The fixture's events and books of 26.11 as a complete row of ``day`` (nowcast point moved to that day)."""
    sample = json.loads(FIXTURE.read_text())
    ts = _ts(day)
    books = {b["asset_id"]: b for b in sample["books"]}
    main = [with_book(b, books.get(b["token"]), ts) for sid, evs in sample["events"].items() for b in brackets(sid, evs)]
    depth = {"main": {b["token"]: {"read_ts": ts, **book_depth(books[b["token"]])} for b in main if b["token"] in books}, "early": []}
    return base_row(day, main, depth)


def make_db(path: Path, *rows) -> Path:
    async def go():
        s = Store(path)
        await s.init()
        try:
            for r in rows:
                await s.upsert_pm_cpi(r)
        finally:
            await s.aclose()

    asyncio.run(go())
    return path


# Real Gamma answers of 2026-11-27 (non-price fields only): /markets/{id} has no `events` field (review C 484, blocker 2),
# the event title is in /events/{id}. The fakes below keep that shape.
GAMMA_SAMPLE = json.loads((REPO_ROOT / "tests" / "fixtures" / "polymarket_cpi_event_market_2026-11-27.json").read_text())
EVENT_TITLES = {"e1": "November Inflation US - Annual", "e2": "November Inflation US - Monthly", "e3": "Core CPI YoY - November 2026"}


def gamma_answer(mid, desc=RULES, **kw):
    """A /markets/{id} answer: the real sample's fields with this id, the rule text and a fee rate of 0.02 (other than
    the fee_type table's 0.01, so a test sees which one the decision took)."""
    return {**GAMMA_SAMPLE["market"], "id": mid, "description": desc, "feeSchedule": {"rate": 0.02, "exponent": 1},
            "feeType": "economics_fees", "orderMinSize": 5, **kw}  # fmt: skip


def event_answer(eid, **kw):
    """A /events/{id} answer: the real sample's fields with this id and title."""
    return {**GAMMA_SAMPLE["event"], "id": eid, "title": EVENT_TITLES.get(eid, f"event {eid}"), **kw}


def gamma_rt(answers=None, down=False, calls=None, events=None):
    def handler(req: httpx.Request) -> httpx.Response:
        kind, key = req.url.path.rsplit("/", 2)[-2:]
        if calls is not None:
            calls.append(req.url.path)
        if down:
            return httpx.Response(500, text="down")
        if kind == "events":
            a = (events or {}).get(key, event_answer(key))
        else:
            a = (answers or {}).get(key, gamma_answer(key))
        return httpx.Response(200, json=a) if a is not None else httpx.Response(404, text="not found")

    def factory():
        rt = Runtime(Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0, db_path=""),
                     transports={"polymarket:gamma": httpx.MockTransport(handler)})  # fmt: skip
        rt.polymarket.gamma._limiter = TokenBucket(1000.0, 1000)
        rt.now = lambda: AT_T3  # not read by the scanner (D is a parameter); pinned all the same
        return rt

    return factory


def write(stage, at, tmp_path, db, rt_factory=None):
    return f.write_stage(stage, R, at, db=db, root=tmp_path / "state", docs=tmp_path / "docs", repo=REPO_ROOT, code_sha="HEAD",
                         m0=None, tree=REPO_ROOT, rt_factory=rt_factory or gamma_rt(down=True))  # fmt: skip


def rec_of(tmp_path, stage):
    return json.loads((tmp_path / "state" / R / f"{stage}.json").read_bytes())


def offline_env():
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env.update(HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9", ALL_PROXY="http://127.0.0.1:9", NO_PROXY="")
    return env


# --------------------------------------------------------------------------------------------------- pure functions


def test_job_series_are_the_collectors():
    assert f.JOB_SERIES == SERIES


@pytest.mark.parametrize(
    ("slug", "end", "want"),
    [("november-inflation-us-annual", "2026-12-10T13:30:00Z", "2026-11"),
     ("december-inflation-us-annual", "2027-01-13T13:30:00Z", "2026-12"),
     ("january-inflation-us-annual-lower-brackets-817", "2026-02-11T13:30:00Z", "2026-1"),
     ("november-inflation-us-annual", "2027-01-13T13:30:00Z", None),  # the end date is not in the next month
     ("inflation-us-annual", "2026-12-10", None), ("november-inflation-us-annual", "garbage", None)],
)  # fmt: skip
def test_event_month_needs_the_end_date_in_the_next_month(slug, end, want):
    assert f.event_month(slug, end) == want


def test_select_events_takes_only_headline_yoy_of_the_target():
    brs = synth_brackets("2026-12-07", extra=[
        _bracket("10007", "e4", "cpi-yoy-november-2026", "2026-12-10T13:30:00Z", 0, "3.7%", 0.2, 1),  # renamed
        _bracket("10007", "e5", "october-inflation-us-annual", "2026-11-13T13:30:00Z", 0, "3.7%", 0.2, 1),
        _bracket("99", "e6", "november-inflation-us-annual", "2026-12-10T13:30:00Z", 0, "3.7%", 0.2, 1),
    ])  # fmt: skip
    ev = {e["event_id"]: e for e in f.select_events(brs, "2026-11")}
    assert ev["e1"]["taken"] and ev["e1"]["month"] == "2026-11" and ev["e1"]["n_brackets"] == 12
    assert (ev["e2"]["why"], ev["e3"]["why"], ev["e4"]["why"]) == ("not headline YoY",) * 3
    assert ev["e5"]["why"] == "target" and ev["e6"]["why"] == "series"
    assert f.select_events(brs, "2026-1")[0]["why"] in ("target", "not headline YoY")
    assert f.target_of_release("2026-12-10") == "2026-11" and f.target_of_release("2027-01-13") == "2026-12"


def test_rule_phrases_and_gamma_fields():
    assert f.rules_why([None, ""]) == ("unchecked", None)
    assert f.rules_why([RULES, None]) == ("ok", None)
    assert f.rules_why([RULES, "12-month, one decimal"]) == ("missing", "rules: no 'before seasonal adjustment'")
    g = f.gamma_fields(gamma_answer("7", feeSchedule='{"rate": 0.03, "exponent": 1}', orderMinSize=float("nan")), "7")
    assert g["ok"] and g["feeSchedule"] == {"rate": 0.03, "exponent": 1} and g["orderMinSize"] is None
    assert g["description_sha256"] == hashlib.sha256(RULES.encode()).hexdigest() and all(g["phrases"].values())
    assert (g["closed"], g["active"], g["acceptingOrders"]) == (False, True, True)  # descriptive (finding 7)
    assert tuple(sorted(g)) == tuple(sorted(f.GAMMA_KEYS))
    assert f.gamma_fields({"id": "8"}, "7") == {"ok": False, "why": "not this market"}
    assert f.gamma_fields(None, "7")["ok"] is False
    e = f.event_fields(event_answer("e1"), "e1")
    assert e == {"ok": True, "title": "November Inflation US - Annual", "slug": "november-inflation-us-annual", "closed": False,
                 "active": True}  # fmt: skip
    assert f.event_fields(event_answer("e1"), "e2") == {"ok": False, "why": "not this event"}


def test_gamma_fakes_have_the_real_answer_shape():
    # review C 484, blocker 2: the live /markets/{id} has no `events`; the title is only in /events/{id}
    real = GAMMA_SAMPLE
    assert "events" not in real["market_keys"] and "title" in real["event_keys"] and "markets" in real["event_keys"]
    assert real["event"]["id"] == "1376034" and real["event"]["title"] == "November Inflation US - Annual"
    assert real["market"]["groupItemTitle"] == "≤3.3%" and set(real["market"]) <= set(real["market_keys"])
    assert "events" not in gamma_answer("x") and set(gamma_answer("x")) <= set(real["market_keys"])
    assert set(event_answer("e1")) <= set(real["event_keys"])
    prices = {"bestBid", "bestAsk", "lastTradePrice", "outcomePrices", "spread", "volume", "liquidity"}
    assert not prices & (set(real["market"]) | set(real["event"]) | {k for m in real["event"]["markets"] for k in m})


def test_provider_event_reads_one_gamma_event():
    def handler(req):
        if req.url.path == "/events/1376034":
            return httpx.Response(200, json=GAMMA_SAMPLE["event"])
        return httpx.Response(200, json=[])  # not a mapping

    rt = Runtime(Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0, db_path=""),
                 transports={"polymarket:gamma": httpx.MockTransport(handler)})  # fmt: skip
    rt.now = lambda: AT_T3  # not read by the provider; pinned all the same

    async def go():
        try:
            got = await rt.polymarket.event("1376034")
            with pytest.raises(ProviderError, match="unexpected shape at /events"):
                await rt.polymarket.event("2")
            return got
        finally:
            await rt.aclose()

    got = asyncio.run(go())
    assert got.data["title"] == "November Inflation US - Annual" and got.evidence.tool == "event"
    assert got.evidence.args == {"id": "1376034"}


@pytest.mark.parametrize(
    ("release", "journal", "want"),
    [(R, ["V1 · fail: x"], (0.164, None)),
     ("2027-01-13", ["- `V1 · pass` по year і month", "V2 · pass", "sigma_A · 0.1500 · n 150", "sigma_A · 0.2"], (0.15, None)),
     ("2027-01-13", ["V1 · pass", "V2 · fail: overwritten"], (0.164, None)),
     ("2027-01-13", ["V1 · pass", "V2 · pass"], (None, "no sigma_A")),
     ("2027-01-13", ["V1 · pass"], (None, "no sigma_A")), ("2027-01-13", [], (None, "no sigma_A")),
     # item 492, review C N1: a line is written only from a verdict of the data, so a missing V line is «no sigma_A»
     # even next to a 'fail' line (stricter than 0.164)
     ("2027-01-13", ["V2 · fail: overwritten"], (None, "no sigma_A")), ("2027-01-13", ["V1 · fail: x"], (None, "no sigma_A"))],
)  # fmt: skip
def test_sigma_follows_the_vintage_checks_of_the_journal(release, journal, want):
    sd, _, why = f.sigma_for(release, journal)
    assert (sd, why) == want


def test_journal_lines_may_carry_a_day_or_a_pasted_prefix():
    # review C 484, findings 4 and 6: a V line starting with its day, a stage line pasted with 'journal: '
    dated = ["- 2026-12-03 V1 · pass по year і month", "2026-12-11 `V2 · pass` по year і month", "2026-12-11 sigma_A · 0.1700 · n 140"]
    assert f.sigma_for("2027-01-13", dated)[:1] == (0.17,)
    assert f.sigma_for("2027-01-13", ["2026-12-03 V1 · fail: x", "2026-12-11 V2 · pass"])[0] == 0.164
    sha = "c" * 64
    card = CARD_TEXT.format(lines=f"journal: {R} T−3 · D x · без сигналу · sha256 {sha}\n")
    assert f.journal_sha(card, R) == (sha, None)
    assert f.one_line("3.8%\nabc\r\x1b d") == "3.8% abc   d"


def test_vrows_used_are_the_lines_the_sigma_rests_on():
    # item 492 (review C 484, R2): what the proof re-runs; nothing for 10.12 (sigma fixed), sigma_A only when both pass
    j = ["V1 · pass", "2026-12-11 V2 · pass", "sigma_A · 0.1500 · n 150", "sigma_A · 0.2"]
    later = "2027-01-13"
    assert f.vrows_used(R, j) == {} and f.vrows_used(later, []) == {}
    assert f.vrows_used(later, j) == {"V1": "pass", "V2": "pass", "sigma_A": 0.15, "sigma_A_csv": None}
    assert f.vrows_used(later, ["V1 · pass", "V2 · fail: x", "sigma_A · 0.2"]) == {"V1": "pass", "V2": "fail"}
    # a V line missing: «no sigma_A» by sigma_for, so the sigma rests on no line (review C 492, N1)
    assert f.vrows_used(later, ["V1 · pass", "sigma_A · 0.2"]) == {} == f.vrows_used(later, ["V2 · fail: x"])
    # the CSV a sigma_A line names (review C 492, N2): file day and sha256, as --stage vrows prints them
    sha = "ab" * 32
    named = ["V1 · pass", "V2 · pass", f"sigma_A · 0.1523 · n 140 · sha256 nowcast {'c' * 64} · CSV CPIAUCNS_20261211.csv sha256 {sha}"]
    assert f.vrows_used(later, named)["sigma_A_csv"] == ["20261211", sha]
    assert f.vrows_used(later, [*named[:2], named[2][:-1]])["sigma_A_csv"] is None  # 63 hex digits: no sha256
    card = CARD_TEXT.format(lines="\n".join(j) + "\n")
    assert f.rebuild({}, later, None, card)["vrows"] == f.vrows_used(later, j) and f.rebuild({}, R, None, card)["vrows"] == {}


def test_set_b_takes_0164_for_a_failed_v_line_without_the_other():
    # third review C of item 492, Т2: «no sigma_A» with a 'V1 · fail' (or 'V2 · fail') line and the other V line never
    # written: the T-3 record and its rebuild stay «no sigma_A» (sigma_for), set B (fallback_record) takes 0.164, as the
    # merged п. 4 (б) / п. 8 (1) say. No fail line, or a release of 10.12: nothing changes
    later = "2027-01-13"
    sig = lambda fn, lines: fn(CARD_TEXT.format(lines="\n".join(lines) + "\n"))["nowcast"]["sigma"]  # noqa: E731
    fb = lambda card: f.fallback_record(None, later, card)  # noqa: E731
    rb = lambda card: f.rebuild({}, later, None, card)["fields"]  # noqa: E731
    for lines in (["V1 · fail: x"], ["2026-12-11 V2 · fail: overwritten"]):
        assert sig(fb, lines) == f.SD_KZ and sig(rb, lines) is None, lines
        src = fb(CARD_TEXT.format(lines=lines[0]))["nowcast"]["sigma_source"]
        assert src.startswith(f.SD_KZ_SOURCE) and "set B" in src
    for lines in ([], ["V1 · pass"], ["V1 · pass", "V2 · pass"]):
        assert sig(fb, lines) is None is sig(rb, lines), lines
    assert sig(fb, ["V1 · fail: x", "V2 · pass"]) == f.SD_KZ == sig(rb, ["V1 · fail: x", "V2 · pass"])  # sigma_for already
    assert f.fallback_record(None, R, "")["nowcast"]["sigma_source"] == f.SD_KZ_SOURCE


def test_decide_picks_two_and_fills_along_the_depth():
    row = synth_row("2026-12-07")
    why, events, mids = f.t3_prepare(row, R)
    assert why is None and mids == [f"e1m{i}" for i in range(12)]  # every YoY market; titles come from /events/{id}
    assert f.event_ids(events) == ["e3", "e1", "e2"]  # every open event, ordered by slug
    p = f.t3_payload(row, R, why, events, {}, {}, [], (0.164, "x", None))
    picks = [r for r in p["decision"]["rule_signals"] if r["pick"]]
    assert [r["title"] for r in picks] == ["3.7%", "3.8%"] and p["skip"] is None  # flagged in the row order
    q38 = bracket_prob((38, 38), 3.79, 0.164)
    assert picks[1]["q"] == pytest.approx(q38) and picks[1]["edge"] == pytest.approx(q38 - 0.10 - 0.01 * 0.10 * 0.90)
    f37, f38 = p["decision"]["fills"]
    assert f38["stop"] == "stake" and f38["levels"] == 2 and f38["cost_usd"] == pytest.approx(50.0) and f38["executable"]
    assert f37["stop"] == "edge" and f37["shares"] == pytest.approx(300.0) and f37["p_in"] == pytest.approx(0.11)
    assert f.same_record(f.decide(json.loads(json.dumps(p["decision_input"]))), json.loads(json.dumps(p["decision"])))


def test_t3_skip_reasons():
    row = synth_row("2026-12-07")
    why, events, _ = f.t3_prepare(row, R)
    assert f.t3_payload(row, R, why, events, {}, {}, [], (None, None, "no sigma_A"))["skip"] == "no sigma_A"
    assert f.t3_payload(row, R, why, events, {}, {}, [], (float("nan"), "x", None))["skip"] == "model"
    brs = synth_brackets("2026-12-07", asks=dict.fromkeys(TITLES))  # no ask and no bid anywhere in the YoY event
    row = base_row("2026-12-07", brs, synth_depth(brs))
    why, events, _ = f.t3_prepare(row, R)
    assert f.t3_payload(row, R, why, events, {}, {}, [], (0.164, "x", None))["skip"] == "no quotes"


# --------------------------------------------------------------------------------------------- write stages in-process


def test_t3_writes_once_inside_its_window_from_the_row_and_gamma(tmp_path, capsys):
    row = synth_row("2026-12-07")
    db = make_db(tmp_path / "db.sqlite", row, synth_row("2026-12-06", asks={"3.8%": 0.01}))
    calls: list = []
    assert write("T-3", datetime(2026, 12, 7, 21, 4, tzinfo=UTC), tmp_path, db, gamma_rt(calls=calls)) == 1  # early
    assert write("T-3", datetime(2026, 12, 9, 12, 0, 1, tzinfo=UTC), tmp_path, db, gamma_rt(calls=calls)) == 1  # late
    assert not (tmp_path / "state").exists() and calls == []
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt(calls=calls)) == 0
    out = capsys.readouterr().out.splitlines()
    raw = (tmp_path / "state" / R / "T-3.json").read_bytes()
    assert (tmp_path / "docs" / R / "T-3.json").read_bytes() == raw  # the copy for main: the same bytes
    # the journal line is printed alone on the line after the note, without a prefix, and gives the file's sha256
    line = out[out.index(f.JOURNAL_NOTE) + 1]
    assert line.startswith(f"{R} T−3 · D {AT_T3.isoformat()} · джерело рядок 2026-12-07/")
    assert f.journal_sha(CARD_TEXT.format(lines=line + "\n"), R) == (hashlib.sha256(raw).hexdigest(), None)
    rec = json.loads(raw)
    assert rec["source"]["day"] == "2026-12-07" and rec["D"] == AT_T3.isoformat() and rec["skip"] is None
    # the digest is recomputed from the file alone and equals the database row's (read mode=ro)
    assert f.row_digest(rec["digest_preimage"]) == rec["row_digest"] == row_digest(f.read_row(db, "2026-12-07"))
    assert rec["row"]["books_depth_z"]["main"]["e1t5"]["asks"][0] == [0.10, 300.0]  # unpacked
    # Gamma: /markets/{id} of every YoY market, /events/{id} of every open event; the market's own feeSchedule wins
    # over the fee_type table
    assert sorted(calls) == sorted([f"/markets/e1m{i}" for i in range(12)] + ["/events/e1", "/events/e2", "/events/e3"])
    assert set(rec["gamma"]) == {f"e1m{i}" for i in range(12)} and set(rec["gamma_events"]) == {"e1", "e2", "e3"}
    assert rec["gamma"]["e1m0"]["acceptingOrders"] is True and rec["gamma"]["e1m0"]["closed"] is False
    sig = {r["title"]: r for r in rec["decision"]["rule_signals"]}
    assert sig["3.8%"]["fee"] == pytest.approx(0.02 * 0.10 * 0.90) and sig["3.8%"]["pick"]
    ev = {e["event_id"]: e for e in rec["events"]}
    assert ev["e1"]["rules"] == "ok" and ev["e2"]["why"] == "not headline YoY"
    assert {k: e["title"] for k, e in ev.items()} == EVENT_TITLES  # the title of every open event (registration п. 2)
    assert f.gamma_why(rec, rec["gamma"], rec["gamma_events"]) == []
    assert f.same_record(f.decide(rec["decision_input"]), rec["decision"])
    assert rec["code_sha"] == "HEAD" and rec["CODE_PATHS"] == list(f.CODE_PATHS) and isinstance(rec["code_dirty"], str)
    # written once: a second run (also after deleting the local file, the copy stays) writes nothing
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 1 and "exists" in capsys.readouterr().out
    (tmp_path / "state" / R / "T-3.json").unlink()
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 1
    assert not (tmp_path / "state" / R / "T-3.json").exists() and (tmp_path / "docs" / R / "T-3.json").read_bytes() == raw


def test_unusable_t3_row_is_a_skip_and_no_other_day_is_substituted(tmp_path):
    # registration п. 5 (1): nothing is substituted, neither another day's row nor a snapshot. That no snapshot is read
    # rests on the scanner having no code that reads one (review C 484, finding 9 (a)): the snapshot directory below
    # sits where no implementation would look, so the assertions about it are a check of the source, not more.
    snap = tmp_path / "snapshots" / "20261207T1600Z"
    snap.mkdir(parents=True)
    (snap / "events_open.json").write_text("[]")
    (snap / "nowcast_year.json").write_text("[]")
    stale = synth_row("2026-12-07", cf_last_day_year="2026-12-01")
    db = make_db(tmp_path / "db.sqlite", stale, synth_row("2026-12-06"), synth_row("2026-12-08"))
    calls: list = []
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt(calls=calls)) == 0
    rec = rec_of(tmp_path, "T-3")
    assert rec["skip"] == "nowcast stale" and rec["decision"] is None and rec["decision_input"] is None
    assert sorted(calls) == ["/events/e1", "/events/e2", "/events/e3"]  # titles only: no market asked for a skip
    assert rec["source"]["day"] == "2026-12-07" and rec["row_digest"] == row_digest(stale)
    assert "20261207T1600Z" not in json.dumps(rec) and "snapshots/" not in json.dumps(rec)
    empty = tmp_path / "e"
    empty.mkdir()
    db2 = make_db(empty / "db.sqlite", synth_row("2026-12-06"))
    assert write("T-3", AT_T3, empty, db2) == 0
    rec = rec_of(empty, "T-3")
    assert rec["skip"] == "no row" and rec["row_digest"] is None and rec["source"] == {"day": "2026-12-07", "why": "no row"}


@pytest.mark.parametrize("how", ["renamed", "only other series", "rule text"])
def test_no_yoy_event_is_a_recorded_skip(tmp_path, how):
    if how == "renamed":
        brs = [b for b in synth_brackets("2026-12-07", yoy_slug="cpi-yoy-november-2026")]
    elif how == "only other series":
        brs = [b for b in synth_brackets("2026-12-07") if b["event_id"] != "e1"]
    else:
        brs = synth_brackets("2026-12-07")
    db = make_db(tmp_path / "db.sqlite", base_row("2026-12-07", brs, synth_depth(brs)))
    answers = {f"e1m{i}": gamma_answer(f"e1m{i}", desc="12-month change, one decimal") for i in range(12)} if how == "rule text" else None
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt(answers)) == 0
    rec = rec_of(tmp_path, "T-3")
    assert rec["skip"] == "no YoY event" and not any(e["taken"] for e in rec["events"])
    assert {e["slug"] for e in rec["events"]} == {b["event_slug"] for b in brs}  # every open event listed with its reason
    # item 490, R1: excluded only by the rule phrases -> procedural for set B, rebuilt by п. 8 (в) with the event by slug
    fb = f.fallback_record(f.read_row(db, "2026-12-07"), R, "")
    assert set(fb) == set(f.REBUILT) and fb["row_digest"] == rec["row_digest"]
    if how == "rule text":
        e1 = next(e for e in rec["events"] if e["event_id"] == "e1")
        assert e1["why"] == "rules: no 'before seasonal adjustment'" and e1["rules"] == "missing"
        assert f.b_why(rec) == "rules"
        e1 = next(e for e in fb["events"] if e["event_id"] == "e1")
        assert fb["skip"] is None and e1["taken"] and e1["rules"] == "unchecked"
        sig = {r["title"]: r for r in fb["decision"]["rule_signals"]}
        assert sig["3.8%"]["pick"] and sig["3.8%"]["fee"] == pytest.approx(0.01 * 0.10 * 0.90)  # the fee_type table
    else:
        assert f.b_why(rec) is None and fb["skip"] == "no YoY event"  # a data reason: not in set B


def test_b_why_takes_only_a_no_yoy_event_excluded_by_the_rule_phrases():
    ev = [{"event_id": "e1", "why": "rules: no 'one decimal'"}, {"event_id": "e2", "why": "not headline YoY"}]
    assert f.b_why({"skip": "no YoY event", "events": ev}) == "rules"
    assert f.b_why({"skip": "no YoY event", "events": ev[1:]}) is None  # renamed / other series: a data reason
    assert f.b_why({"skip": None, "events": ev}) is None  # a valid release (another YoY event taken) stays as recorded
    assert f.b_why({"skip": "model", "events": ev}) is None and f.b_why({}) is None
    assert f.keys_why({"a": 1, "b": 2}, ["b", "c"]) == "+a, -c" and f.keys_why({"a": 1}, ["a"]) is None


def test_gamma_down_takes_the_registered_fallbacks(tmp_path):
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"))
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt(down=True)) == 0
    rec = rec_of(tmp_path, "T-3")
    assert rec["skip"] is None and len(rec["missing"]) == 12 + 3 and not any(g["ok"] for g in rec["gamma"].values())
    assert all(e["title"] is None for e in rec["events"]) and f.gamma_why(rec, rec["gamma"], rec["gamma_events"]) == []
    e1 = next(e for e in rec["events"] if e["event_id"] == "e1")
    assert e1["taken"] and e1["rules"] == "unchecked"  # taken by its slug
    sig = {r["title"]: r for r in rec["decision"]["rule_signals"]}
    assert sig["3.8%"]["fee"] == pytest.approx(0.01 * 0.10 * 0.90)  # the fee_type table: economics_fees 0.01


def test_non_finite_prices_are_no_ask_and_the_file_is_strict_json(tmp_path):
    # fourth review B 481, finding 5
    brs = synth_brackets("2026-12-07", asks={"3.8%": float("nan"), "3.9%": float("inf")})
    depth = synth_depth(brs)
    depth["main"]["e1t7"] = {"read_ts": 1, "min_size": float("nan"), "asks": [[float("nan"), 5.0], [0.05, float("inf")]]}
    text = json.dumps({"series_listed": list(SERIES), "counts": {}, "brackets": brs})  # NaN / Infinity literals
    db = make_db(tmp_path / "db.sqlite", base_row("2026-12-07", brs, depth, books=text))
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt(down=True)) == 0
    raw = (tmp_path / "state" / R / "T-3.json").read_text()
    rec = json.loads(raw, parse_constant=lambda c: pytest.fail(f"non-strict JSON literal {c}"))  # allow_nan=False
    sig = {r["title"]: r for r in rec["decision"]["rule_signals"]}
    assert sig["3.8%"]["why"] == "no ask" and sig["3.9%"]["why"] == "no ask" and sig["3.8%"]["q"] is not None
    assert rec["decision_input"]["depth"]["e1t7"] == {"asks": [], "min_size": None, "read_ts": 1}


def test_the_scanner_has_no_code_that_reads_a_snapshot():
    # the property the snapshot-directory tests rest on (review C 484, finding 9 (a)): apart from docstrings, no
    # string, name or attribute of the scanner refers to the snapshot directory or the snapshot stage
    import ast

    tree = ast.parse((REPO_ROOT / "scripts" / "pm_cpi_forward.py").read_text())
    docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef)
            and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}  # fmt: skip
    words = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
    words += [n.id for n in ast.walk(tree) if isinstance(n, ast.Name)] + [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
    assert not [w for w in words if "snapshots" in w or "stage_snapshot" in w or "/snapshots" in w]


def test_journal_line_is_printed_alone_and_on_one_line(capsys):
    f.journal_line(f"{R} T−3 · D x · 3.8%\nevil · sha256 {'d' * 64}")
    out = capsys.readouterr().out.splitlines()
    assert out == [f.JOURNAL_NOTE, f"{R} T−3 · D x · 3.8% evil · sha256 {'d' * 64}"]


def test_same_record_takes_two_nans_as_equal():
    assert f.same_record({"edge": float("nan")}, {"edge": float("nan")})
    assert not f.same_record({"edge": float("nan")}, {"edge": 0.1})


def test_t1_row_without_a_yoy_nowcast_gives_the_clv_from_its_books_alone(tmp_path, capsys):
    # item 484 (a): the T-1 source is the job's row only. The snapshot directory of 09.12 next to it is a check of the
    # source, as above: the scanner has no code that reads snapshots (review C 484, finding 9 (a))
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"))
    assert write("T-3", AT_T3, tmp_path, db) == 0
    t3 = rec_of(tmp_path, "T-3")
    picks = {x["token"]: x for x in t3["decision"]["fills"]}
    brs = synth_brackets("2026-12-09", asks={"3.8%": 0.15, "3.7%": 0.09})
    for b in brs:
        b["read_ts"] = _ts("2026-12-09", "15:31")  # read before the nowcast download: the T-3 pairing would drop it
    t1 = base_row("2026-12-09", brs, synth_depth(brs), status="partial", cf_year_sha=None, yoy_headline_pct=None,
                  cf_year_ts=_ts("2026-12-09", "15:35"), cf_month_ts=_ts("2026-12-09", "15:35"), books_paired=0)  # fmt: skip
    snap = tmp_path / "snapshots" / "20261209T1600Z"
    snap.mkdir(parents=True)
    (snap / "books_e1.json").write_text(json.dumps([{"asset_id": t, "bids": [{"price": "0.90", "size": "9"}],
                                                       "asks": [{"price": "0.95", "size": "9"}]} for t in picks]))  # fmt: skip
    db = make_db(tmp_path / "db.sqlite", t1)
    assert f.row_why(t1, "2026-12-09", "2026-11") == "no yoy nowcast"
    assert write("T-1", datetime(2026, 12, 9, 21, 4, tzinfo=UTC), tmp_path, db) == 1  # early
    assert write("T-1", AT_T1, tmp_path, db) == 0
    rec = rec_of(tmp_path, "T-1")
    assert rec["t3_file"]["kind"] == "docs" and rec["source"]["day"] == "2026-12-09"
    by = {c["token"]: c for c in rec["clv"]}
    assert set(by) == set(picks)
    b38 = next(b for b in brs if b["title"] == "3.8%")
    c = by[b38["token"]]
    assert (c["bid"], c["ask"], c["why"]) == (b38["bid"], 0.15, None)
    want = clv(picks[b38["token"]]["p_in"], picks[b38["token"]]["shares"], b38["bid"], 0.15)
    assert c["clv"]["usd"] == pytest.approx(want["usd"]) and c["clv"]["mid"] == pytest.approx((b38["bid"] + 0.15) / 2)
    assert rec["quotes"][b38["token"]] == {"bid": b38["bid"], "ask": 0.15, "why": None}
    assert "decision" not in rec and "20261209T1600Z" not in json.dumps(rec) and "snapshots/" not in json.dumps(rec)
    assert all(c["clv"]["mid"] < 0.9 for c in rec["clv"])  # the snapshot's 0.90 / 0.95 books were never used
    assert f.t1_check(rec, f.read_row(db, "2026-12-09")) == (True, True)
    assert f.t1_check(rec, {**t1, "updated_ts": 1}) == (False, False)  # another row: the DB row applies (п. 8)


def test_t1_without_a_row_has_no_clv_and_t7_is_a_record_without_decision(tmp_path):
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-03"))
    calls: list = []
    assert write("T-7", AT_T7, tmp_path, db, gamma_rt(calls=calls)) == 0
    rec = rec_of(tmp_path, "T-7")
    assert rec["mu"] == 3.79 and len(rec["quotes"]) == 18 and "decision" not in rec and "gamma" not in rec
    assert sorted(calls) == ["/events/e1", "/events/e2", "/events/e3"] and rec["missing"] == []  # titles only
    assert {e["event_id"]: e["title"] for e in rec["events"]} == EVENT_TITLES
    assert write("T-1", AT_T1, tmp_path, db) == 0
    rec = rec_of(tmp_path, "T-1")
    assert rec["source"]["why"] == "no row" and rec["quotes"] == {} and rec["clv"] is None and rec["t3_file"]["kind"] is None


# ------------------------------------------------------------------------------------------- the result (item 491)
# Synthetic outcomes only: the real samples (a resolved October 2026 market, the FRED tail of 2026-11-27) give the
# response shapes; the CPI of 2026-11 and every payout below are made up (no December price is compared with anything).

RESOLVED = json.loads((REPO_ROOT / "tests" / "fixtures" / "polymarket_cpi_resolved_market_2026-11-27.json").read_text())["market"]
FRED_TAIL = json.loads((REPO_ROOT / "tests" / "fixtures" / "fred_cpiaucns_tail_2026-11-27.json").read_text())["csv"]
CSV_NOV = FRED_TAIL + "2026-11-01,336.000\n"  # synthetic level: 336.000 / 324.122 - 1 = 3.6647 % -> 3.7
AT_RESULT = datetime(2026, 12, 10, 15, 30, tzinfo=UTC)


def resolved(yes="3.8%", eid="e1"):
    """Resolved /markets/{id} answers (the real resolved sample's shape) of the YoY event: YES pays on ``yes``."""
    return {f"{eid}m{i}": {**RESOLVED, "id": f"{eid}m{i}", "outcomePrices": '["1", "0"]' if t == yes else '["0", "1"]'}
            for i, t in enumerate(TITLES)}  # fmt: skip


def fred(csv=CSV_NOV, down=False, calls=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req.url.path + "?" + req.url.query.decode())
        return httpx.Response(500, text="down") if down else httpx.Response(200, content=csv.encode())

    return lambda: Http("fred", f.FRED_URL, retries=0, backoff_base=0.0, transport=httpx.MockTransport(handler))


def write_res(at, tmp_path, db, rt_factory, fred_factory, code_sha="HEAD", r="HEAD"):
    """The result stage in this process (``r`` = ``code_sha``: as `launch` runs it, the tree of R; the selection of R
    itself is tested with the git world below). The T-3 check against the journal of main (item 497: in write_stage)
    agrees here: the synthetic T-3 file is on no journal of this repository; the check is tested with the git world."""
    with mock.patch.object(f, "t3_journal_why", lambda *a: None):
        return f.write_stage("result", R, at, db=db, root=tmp_path / "state", docs=tmp_path / "docs", repo=REPO_ROOT,
                             code_sha=code_sha, m0=None, tree=REPO_ROOT, rt_factory=rt_factory, fred_factory=fred_factory,
                             r=r)  # fmt: skip


def test_result_waits_until_every_input_is_final_then_writes_once(tmp_path, capsys):
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"), synth_row("2026-12-09", asks={"3.8%": 0.15, "3.7%": 0.09}))
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 0
    assert write("T-1", AT_T1, tmp_path, db) == 0
    t3 = rec_of(tmp_path, "T-3")
    assert t3["decision"]["fills"]
    calls: list = []
    assert write_res(datetime(2026, 12, 10, 14, 59, 59, tzinfo=UTC), tmp_path, db, gamma_rt(resolved(), calls=calls), fred()) == 1
    assert "outside its window (early)" in capsys.readouterr().out and calls == []
    # not final: nothing written, every reason printed (the stage is run again later)
    for rt, fr, want in ((gamma_rt(resolved()), fred(down=True), "not final: cpi: request failed"),
                         (gamma_rt(resolved()), fred(FRED_TAIL), "not final: cpi: not published"),
                         (gamma_rt(), fred(), "not final: polymarket e1m0: open"),
                         (gamma_rt({**resolved(), "e1m3": {**RESOLVED, "id": "e1m3", "umaResolutionStatus": "proposed"}}), fred(),
                          "not final: polymarket e1m3: pending"),
                         (gamma_rt(down=True), fred(), "not final: polymarket e1m11: request failed")):  # fmt: skip
        assert write_res(AT_RESULT, tmp_path, db, rt, fr) == 1
        out = capsys.readouterr().out
        assert want in out and "not written: result" in out, out
        assert not (tmp_path / "state" / R / "result.json").exists() and not (tmp_path / "docs" / R / "result.json").exists()
    fred_calls: list = []
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved(), calls=calls), fred(calls=fred_calls)) == 0
    out = capsys.readouterr().out.splitlines()
    raw = (tmp_path / "state" / R / "result.json").read_bytes()
    assert (tmp_path / "docs" / R / "result.json").read_bytes() == raw
    rec = json.loads(raw, parse_constant=lambda c: pytest.fail(f"non-strict JSON literal {c}"))
    assert sorted(calls) == sorted(f"/markets/e1m{i}" for i in range(12))  # every market of the YoY event, nothing else
    assert fred_calls == ["/graph/fredgraph.csv?id=CPIAUCNS"]
    assert rec["stage"] == "result" and rec["D"] == AT_RESULT.isoformat() and "pending" not in rec
    assert rec["cpi"]["value"] == 3.7 and (rec["cpi"]["level"], rec["cpi"]["level_12m_before"]) == ("336.000", "324.122")
    assert rec["cpi"]["csv_sha256"] == hashlib.sha256(CSV_NOV.encode()).hexdigest()
    # both values written: Polymarket paid 3.8 %, the published CPI is 3.7 %; the payout of Polymarket counts
    assert rec["resolution_check"] == [{"event_id": "e1", "pm_yes": ["e1m5"], "cpi_yes": ["e1m4"], "agree": False}]
    assert rec["resolution"]["e1m5"]["yes"] == 1.0 and rec["resolution"]["e1m4"]["yes"] == 0.0
    pay = {f"e1m{i}": 1.0 if t == "3.8%" else 0.0 for i, t in enumerate(TITLES)}
    assert f.same_record(rec["brier_t3"], json.loads(json.dumps(brier_release(t3["decision"]["rule_signals"], pay))))
    by_cpi = {f"e1m{i}": 1.0 if t == "3.7%" else 0.0 for i, t in enumerate(TITLES)}
    assert rec["brier_t3"]["model"] != pytest.approx(brier_release(t3["decision"]["rule_signals"], by_cpi)["model"])
    assert rec["brier_t3"]["n_events"] == 1 and rec["brier_t3"]["delta"] is not None
    # CLV$ from close_quote of the T-1 row (bid 0.14 / ask 0.15 for 3.8 %), the paper result from the payout
    sig = {s["title"]: s for s in rec["signals"]}
    fl = {x["title"]: x for x in t3["decision"]["fills"]}
    s38 = sig["3.8%"]
    assert (s38["bid_t1"], s38["ask_t1"], s38["payout"], s38["why"]) == (0.14, 0.15, 1.0, None)
    assert s38["clv"]["usd"] == pytest.approx(fl["3.8%"]["shares"] * ((0.14 + 0.15) / 2 - fl["3.8%"]["p_in"]))
    assert s38["paper_usd"] == pytest.approx(fl["3.8%"]["shares"] - fl["3.8%"]["cost_usd"])
    assert sig["3.7%"]["paper_usd"] == pytest.approx(-fl["3.7%"]["cost_usd"])
    ex = [s for s in rec["signals"] if s["executable"]]
    assert rec["clv_rel"] == {"usd": pytest.approx(sum(s["clv"]["usd"] for s in ex)), "n": len(ex)}
    assert rec["t1_check"] == {"row_digest_db": True, "quotes": True} and rec["t1_file"]["kind"] == "docs"
    assert rec["t1_row_digest"] == row_digest(f.read_row(db, "2026-12-09"))
    t3_raw = (tmp_path / "docs" / R / "T-3.json").read_bytes()
    assert rec["t3_file"]["kind"] == "docs" and rec["t3_file"]["sha256"] == hashlib.sha256(t3_raw).hexdigest()
    assert rec["absent"] == [] and rec["missing"] == [] and rec["markets_from"] == "T-3 record"
    # the rule text at the resolution (the real sample's) is not the one Gamma gave at T-3 (RULES): shown
    assert all(r["rules_changed_since_t3"] is True and r["phrases"]["one decimal"] for r in rec["resolution"].values())
    assert rec["code_sha"] == rec["R"] == "HEAD" and "M0" not in rec and rec["CODE_PATHS"] == list(f.CODE_PATHS)
    assert rec["db"] == str(db) and rec["cutoff"] == "2027-01-09T15:00:00+00:00" and rec["invalid"] is None  # R3, blocker 2
    # R1: the exit figure takes off both taker fees (entry, and the exit at the T-1 bid by the bracket's fee schedule)
    rs = {r["token"]: r for r in t3["decision"]["rule_signals"]}
    out_fee = f.taker_fee(0.14, "economics_fees", rs[s38["token"]]["fee_schedule"], rs[s38["token"]]["fees_enabled"])
    assert s38["exit_fee_usd"] == pytest.approx(s38["shares"] * out_fee) and s38["exit_fee_usd"] > 0
    assert s38["exit_usd"] == pytest.approx(s38["shares"] * (0.14 - s38["p_in"]) - s38["fee_usd"] - s38["exit_fee_usd"])
    line = out[out.index(f.JOURNAL_NOTE) + 1]
    assert line.startswith(f"{R} result · D {AT_RESULT.isoformat()} · R HEAD · CPI 2026-11 3.7 % (FRED CPIAUCNS)")
    assert f.journal_sha(CARD_TEXT.format(lines=line + "\n"), R, "result") == (hashlib.sha256(raw).hexdigest(), None)
    # written once
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred()) == 1 and "exists" in capsys.readouterr().out
    assert (tmp_path / "state" / R / "result.json").read_bytes() == raw


def test_result_without_a_t3_record_or_a_t1_row_writes_what_can_never_come_as_absent(tmp_path):
    # no T-3 record: the markets of the YoY events of the database row of day T-3 (set B, п. 8 (в), needs their outcome)
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"))
    calls: list = []
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved(), calls=calls), fred()) == 0
    rec = rec_of(tmp_path, "result")
    assert sorted(calls) == sorted(f"/markets/e1m{i}" for i in range(12)) and rec["markets_from"] == "database row of day T-3"
    assert rec["absent"] == ["t3: no T-3 record (markets from the database row of day T-3)"] and rec["t3_file"]["kind"] is None
    assert rec["brier_t3"] is None and rec["signals"] == [] and rec["clv_rel"] == {"usd": None, "n": 0}
    assert rec["t1_source"] == {"day": "2026-12-09", "why": "no row"} and rec["t1_check"] is None
    assert rec["resolution_check"][0]["pm_yes"] == ["e1m5"]
    # no row at all: no market to ask, the CPI is enough
    empty = tmp_path / "e"
    empty.mkdir()
    db2 = make_db(empty / "db.sqlite")
    assert write_res(AT_RESULT, empty, db2, gamma_rt(down=True), fred()) == 0
    rec = rec_of(empty, "result")
    assert rec["resolution"] == {} and rec["cpi"]["value"] == 3.7 and rec["markets_from"] is None
    assert rec["absent"] == ["t3: no T-3 record (markets from the database row of day T-3)", "no YoY event (no market asked)"]


def test_result_reads_only_the_rebuilt_fields_and_the_gamma_part(tmp_path):
    rec = {**dict.fromkeys(f.T3_KEYS, None), "note": "an extra key"}
    assert set(f.t3_part(rec)) == {*f.REBUILT, "gamma", "gamma_events"} and f.t3_part(None) is None
    # an event left out only by the rule phrases (set B «rules») is still a YoY event of the release for the result
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"))
    answers = {f"e1m{i}": gamma_answer(f"e1m{i}", desc="12-month change, one decimal") for i in range(12)}
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt(answers)) == 0
    t3 = rec_of(tmp_path, "T-3")
    assert t3["skip"] == "no YoY event" and f.b_why(t3) == "rules"
    assert [b["market_id"] for b in f.yoy_brackets(f.t3_part(t3))] == [f"e1m{i}" for i in range(12)]


def add_trades(db, *trades):
    """Journal rows as journal_add stores them (Store.journal_insert); -> their ids."""

    async def go():
        s = Store(db)
        await s.init()
        try:
            return [await s.journal_insert(opened_ts=1_765_000_000, side="long", size=100.0, entry=0.1, **t) for t in trades]
        finally:
            await s.aclose()

    return asyncio.run(go())


IDEA_TAG = "idea:pm-cpi-brackets-vs-nowcast-forward"


def test_result_content_has_the_owners_trade_and_the_market_brier_t7_t1_without_a_model(tmp_path, capsys):
    # item 7 «Вміст», review C of item 491, R7: descriptive, outside pending / absent and the T-3 figures
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-03", asks={"3.8%": 0.3}), synth_row("2026-12-07"),
                 synth_row("2026-12-09", asks={"3.8%": 0.15, "3.7%": 0.09}))  # fmt: skip
    ids = add_trades(db, {"symbol": "PM:e1m5:YES", "tags": [IDEA_TAG, "pm:e1m5"], "thesis": "owner's text"},
                     {"symbol": "PM:x1:YES", "tags": [IDEA_TAG, "pm:x1"]},  # another release
                     {"symbol": "BTC/USDT:USDT", "tags": ["perp"]})  # fmt: skip
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 0 and write("T-1", AT_T1, tmp_path, db) == 0
    capsys.readouterr()
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred()) == 0
    out = capsys.readouterr().out.splitlines()
    rec, t3 = rec_of(tmp_path, "result"), rec_of(tmp_path, "T-3")
    d = rec["descriptive"]
    assert d["owner_trade"]["value"] == [ids[0]] and d["owner_trade"]["why"] is None
    assert d["owner_trade"]["trades"][0]["symbol"] == "PM:e1m5:YES" and "thesis" not in d["owner_trade"]["trades"][0]
    pay = {f"e1m{i}": 1.0 if t == "3.8%" else 0.0 for i, t in enumerate(TITLES)}
    rs = t3["decision"]["rule_signals"]
    for key, day in (("brier_t7", "2026-12-03"), ("brier_t1", "2026-12-09")):
        want = json.loads(json.dumps(f.brier_market_at(rs, f.read_row(db, day), pay)))
        assert f.same_record(d[key], want) and d[key]["n_events"] == 1 and d[key]["market"] is not None, key
        assert d[key]["model"] is None and d[key]["model_why"].startswith("no q"), key
    assert d["brier_t7"]["market"] != pytest.approx(d["brier_t1"]["market"])  # the days' own quotes
    assert d["t7_source"]["day"] == "2026-12-03" and d["t7_row_digest"] == row_digest(f.read_row(db, "2026-12-03"))
    # the T-3 figures are the same as without it
    assert f.same_record(rec["brier_t3"], json.loads(json.dumps(brier_release(rs, pay)))) and rec["absent"] == []
    line = out[out.index(f.JOURNAL_NOTE) + 1]
    assert f"угода власника id {ids[0]} · Brier ринку (описово) T−7 " in line and "модель T−7 / T−1 нема q" in line
    assert f.journal_sha(CARD_TEXT.format(lines=line + "\n"), R, "result")[0] == hashlib.sha256(
        (tmp_path / "state" / R / "result.json").read_bytes()).hexdigest()  # fmt: skip


def test_result_content_without_a_journal_or_a_t7_row_still_writes_the_file(tmp_path, capsys):
    # the journal unreadable (no table) and no row of day T-7: written as such, nothing held back, nothing filled in
    db = _staged(tmp_path)
    con = sqlite3.connect(db)
    con.execute("DROP TABLE journal")
    con.commit()
    con.close()
    capsys.readouterr()
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred()) == 0
    out = capsys.readouterr().out.splitlines()
    d = rec_of(tmp_path, "result")["descriptive"]
    assert d["owner_trade"] == {"value": None, "trades": [], "why": "journal unreadable (OperationalError)"}
    assert d["brier_t7"]["why"] == "no row" and d["brier_t7"]["market"] is None and d["brier_t7"]["model"] is None
    assert d["t7_source"] == {"day": "2026-12-03", "why": "no row"} and d["t7_row_digest"] is None
    assert d["brier_t1"]["n_events"] == 1 and rec_of(tmp_path, "result")["absent"] == []
    line = out[out.index(f.JOURNAL_NOTE) + 1]
    assert "угода власника не прочитано (journal unreadable (OperationalError))" in line and "T−7 None" in line
    # a journal with no trade of the idea: «нема»
    assert f.read_trades(db) == "journal unreadable (OperationalError)"
    db2 = make_db(tmp_path / "db2.sqlite")
    add_trades(db2, {"symbol": "PM:e1m5:YES", "tags": ["pm:e1m5"]})
    pay = f.result_payload(R, AT_RESULT, None, {"kind": None}, None, None, {}, None, {"value": 3.7}, {}, [],
                           trades=f.read_trades(db2))  # fmt: skip
    assert len(f.read_trades(db2)) == 0 and pay["descriptive"]["owner_trade"]["value"] == "нема"
    assert pay["descriptive"]["brier_t7"] is None and pay["descriptive"]["brier_t1"] is None  # no T-3 decision


CUTOFF = datetime(2027, 1, 9, 15, 0, tzinfo=UTC)  # 15:00 UTC of 10.12 + 30 days (registration п. 7, result)


def _staged(tmp_path):
    """T-3 (with two signals, 3.8 % = e1m5 and 3.7 % = e1m4) and T-1 written; the database."""
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"), synth_row("2026-12-09", asks={"3.8%": 0.15, "3.7%": 0.09}))
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 0 and write("T-1", AT_T1, tmp_path, db) == 0
    assert {x["title"] for x in rec_of(tmp_path, "T-3")["decision"]["fills"]} == {"3.8%", "3.7%"}
    return db


def test_result_refuses_a_run_not_by_the_code_of_r(tmp_path, capsys):
    # review C of item 491, blocker 1: written only by the tree `launch` extracts for R (code_sha = R), never by HEAD
    db = _staged(tmp_path)
    capsys.readouterr()
    for code_sha, r in (("HEAD", None), ("HEAD", ""), ("abc", "def")):
        assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred(), code_sha=code_sha, r=r) == 1
        assert "runs only by the code of R" in capsys.readouterr().out
    assert not (tmp_path / "state" / R / "result.json").exists()


def test_result_from_the_cutoff_writes_what_did_not_come_under_absent(tmp_path, capsys):
    # review C of item 491, blocker 2: a market that never resolves cannot hold the file back past the cutoff
    db = _staged(tmp_path)
    t3 = rec_of(tmp_path, "T-3")
    stuck = {**resolved(), "e1m4": {**RESOLVED, "id": "e1m4", "umaResolutionStatus": "proposed"},  # 3.7 %, a signal
             "e1m7": {**RESOLVED, "id": "e1m8"},  # R5: an answer of another market
             "e1m9": None}  # HTTP 404: an answer, the market is not there  # fmt: skip
    for at in (AT_RESULT, CUTOFF - timedelta(seconds=1)):
        assert write_res(at, tmp_path, db, gamma_rt(stuck), fred()) == 1
        out = capsys.readouterr().out
        for want in ("not final: polymarket e1m4: pending", "not final: polymarket e1m7: not this market",
                     "not final: polymarket e1m9: not found", "from the cutoff 2027-01-09T15:00:00+00:00"):  # fmt: skip
            assert want in out, out
    # a failed request is no answer: it waits after the cutoff too
    assert write_res(CUTOFF, tmp_path, db, gamma_rt(down=True), fred()) == 1
    assert "not final: polymarket e1m0: request failed" in capsys.readouterr().out
    assert not (tmp_path / "state" / R / "result.json").exists()
    assert write_res(CUTOFF, tmp_path, db, gamma_rt(stuck), fred()) == 0
    rec = rec_of(tmp_path, "result")
    by = "by 2027-01-09T15:00:00+00:00"
    assert rec["absent"] == [f"polymarket e1m4: not resolved {by} (pending; its event has no Brier, no payout)",
                             f"polymarket e1m7: not resolved {by} (not this market; its event has no Brier, no payout)",
                             f"polymarket e1m9: not resolved {by} (not found; its event has no Brier, no payout)"]  # fmt: skip
    assert rec["invalid"] is None and rec["cpi"]["value"] == 3.7
    # the event of those markets has no Brier ('no payout', registration п. 7 (ґ), R8); the payout is never filled in
    assert rec["brier_t3"]["events"][0]["why"] == "no payout" and rec["brier_t3"]["n_events"] == 0
    assert rec["brier_t3"]["model"] is None and rec["brier_t3"]["delta"] is None
    sig = {s["title"]: s for s in rec["signals"]}
    assert sig["3.7%"]["payout"] is None and sig["3.7%"]["paper_usd"] is None and sig["3.7%"]["clv"] is not None
    assert sig["3.8%"]["payout"] == 1.0 and rec["clv_rel"]["n"] == sum(1 for x in t3["decision"]["fills"] if x["executable"])
    assert rec["resolution"]["e1m7"] == {"ok": False, "why": "not this market", "event_id": "e1", "title": "4.0%",
                                         "token": rec["resolution"]["e1m7"]["token"], "rules_changed_since_t3": None}  # fmt: skip


def test_result_cpi_not_published_by_the_cutoff_makes_the_release_invalid(tmp_path, capsys):
    # review C of item 491, blocker 2, scenario 3 (as 10.2025): FRED answers without the target month
    db = _staged(tmp_path)
    capsys.readouterr()
    for fr, want in ((fred(FRED_TAIL), "not final: cpi: not published"), (fred(down=True), "not final: cpi: request failed"),
                     (fred("<html>maintenance</html>"), "not final: cpi: unreadable")):  # fmt: skip
        assert write_res(CUTOFF - timedelta(seconds=1), tmp_path, db, gamma_rt(resolved()), fr) == 1
        assert want in capsys.readouterr().out
    for fr in (fred(down=True), fred("<html>maintenance</html>")):  # no answer: it waits after the cutoff too
        assert write_res(CUTOFF, tmp_path, db, gamma_rt(resolved()), fr) == 1
    assert write_res(CUTOFF, tmp_path, db, gamma_rt(resolved()), fred(FRED_TAIL)) == 0
    rec = rec_of(tmp_path, "result")
    assert rec["invalid"] == "CPI not published (registration п. 5)" and rec["cpi"]["value"] is None
    assert rec["absent"] == ["cpi: not published by 2027-01-09T15:00:00+00:00 (the release is invalid, registration п. 5)"]
    assert rec["resolution_check"][0]["cpi_yes"] == [] and rec["brier_t3"]["n_events"] == 1  # Polymarket's payout counts
    line = capsys.readouterr().out.splitlines()
    assert "реліз недійсний: CPI not published (registration п. 5)" in line[line.index(f.JOURNAL_NOTE) + 1]


def test_result_clv_comes_from_the_database_row_not_from_t1_json(tmp_path):
    # review C of item 491, R5 (registration п. 8): T-1.json with other quotes changes nothing; t1_check says so
    db = _staged(tmp_path)
    p = tmp_path / "docs" / R / "T-1.json"
    t1 = json.loads(p.read_bytes())
    t1["quotes"] = {k: {**q, "bid": 0.01, "ask": 0.02} for k, q in t1["quotes"].items()}
    p.write_bytes(f.dump(t1))
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred()) == 0
    rec = rec_of(tmp_path, "result")
    assert rec["t1_check"] == {"row_digest_db": True, "quotes": False} and rec["t1_file"]["kind"] == "docs"
    s38 = next(s for s in rec["signals"] if s["title"] == "3.8%")
    assert (s38["bid_t1"], s38["ask_t1"]) == (0.14, 0.15)  # the T-1 row of the database
    assert s38["clv"]["usd"] == pytest.approx(s38["shares"] * ((0.14 + 0.15) / 2 - s38["p_in"]))


@pytest.mark.parametrize(("stage", "raw", "err"), [("T-1", b"not json", "JSONDecodeError"), ("T-1", b"[1, 2]", "not an object"),
                                                   ("T-3", b"not json", "JSONDecodeError"), ("T-3", b"[1, 2]", "not an object")])  # fmt: skip
def test_result_with_an_unreadable_stage_file_is_written_and_says_so(tmp_path, stage, raw, err):
    # review C of item 491, R4: neither unwritable nor taken for a missing file; N1 (b): a clone's copy that does not
    # read falls back to the local file, and both are recorded
    db = _staged(tmp_path)
    key = {"T-1": "t1_file", "T-3": "t3_file"}[stage]
    p, local = tmp_path / "docs" / R / f"{stage}.json", tmp_path / "state" / R / f"{stage}.json"
    good = local.read_bytes()
    p.write_bytes(raw)
    bad = {"kind": "docs", "path": str(p), "sha256": hashlib.sha256(raw).hexdigest(), "error": err}
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred()) == 0
    rec = rec_of(tmp_path, "result")
    assert rec[key] == {"kind": "local", "path": str(local), "sha256": hashlib.sha256(good).hexdigest(), "error": None, "also": [bad]}
    assert rec["absent"] == [] and rec["markets_from"] == "T-3 record" and rec["clv_rel"]["n"] > 0
    assert rec["t1_check"] == {"row_digest_db": True, "quotes": True}
    # no copy reads: the error of the clone's copy, the other listed; the file is written all the same
    for out in (tmp_path / "state" / R / "result.json", tmp_path / "docs" / R / "result.json"):
        out.unlink()
    local.write_bytes(raw)
    assert write_res(AT_RESULT, tmp_path, db, gamma_rt(resolved()), fred()) == 0
    rec = rec_of(tmp_path, "result")
    assert rec[key] == {**bad, "also": [{**bad, "kind": "local", "path": str(local)}]}
    if stage == "T-1":
        assert rec["t1_check"] == {"unreadable": f"unreadable ({err})"} and rec["clv_rel"]["n"] > 0  # CLV from the row
    else:
        assert rec["absent"] == [f"t3: T-3.json unreadable ({err}; markets from the database row of day T-3)"]
        assert rec["markets_from"] == "database row of day T-3" and rec["signals"] == [] and rec["brier_t3"] is None


# ------------------------------------------------------- a release BLS moved after the entry (amendment of 04.12, R2)
ACTUAL = "2026-12-18"  # synthetic: the scheduled 10.12 published on 18.12 instead
AT_T1_MOVED = datetime(2026, 12, 17, 21, 30, tzinfo=UTC)
AT_RESULT_MOVED = datetime(2026, 12, 18, 15, 30, tzinfo=UTC)


def test_actual_goes_only_with_t1_result_and_proof_and_a_later_day():
    for stage in ("T-7", "T-3", "T-1", "result", "proof", "vrows"):
        assert f.actual_why(stage, R, None) is None and f.anchor(stage, R, None) == R  # without it: as before
    assert [f.anchor(s, R, ACTUAL) for s in ("T-7", "T-3", "T-1", "result", "proof")] == [R, R, ACTUAL, ACTUAL, R]
    assert all(f.actual_why(s, R, ACTUAL) is None for s in ("T-1", "result", "proof"))
    assert "only with --stage T-1, result, proof, not T-3" in f.actual_why("T-3", R, ACTUAL)
    assert "only with" in f.actual_why("T-7", R, ACTUAL)
    for bad in (R, "2026-12-07", "2026-12-01", "20261218", "2026-12-32", ""):
        assert f.actual_why("T-1", R, bad) is not None, bad
    assert f.actual_why("result", R, "2026-12-08") is None  # after day T-3 (the entry): p. 5 holds for any such day


def _moved_db(tmp_path):
    """Rows of day T-3 (07.12), of the scheduled T-1 (09.12) and of the day before the actual release (17.12)."""
    return make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"), synth_row("2026-12-09", asks={"3.8%": 0.15, "3.7%": 0.09}),
                   synth_row("2026-12-17", asks={"3.8%": 0.30, "3.7%": 0.05}))  # fmt: skip


def write_moved(stage, at, tmp_path, db, actual=ACTUAL, **kw):
    kw = {"rt_factory": gamma_rt(down=True), "code_sha": "HEAD", **kw}
    with mock.patch.object(f, "t3_journal_why", lambda *a: None):
        return f.write_stage(stage, R, at, db=db, root=tmp_path / "state", docs=tmp_path / "docs", repo=REPO_ROOT, m0=None,
                             tree=REPO_ROOT, actual=actual, **kw)  # fmt: skip


def test_t1_and_result_of_a_release_moved_after_the_entry_count_from_the_actual_day(tmp_path, capsys):
    # registration п. 5: the entry stays, the close is the row of the day before the actual release; п. 7 (amendment of
    # 04.12): T-1 and the result take --actual, the path, the journal key and the target month stay at --release
    db = _moved_db(tmp_path)
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 0
    assert write_moved("T-3", AT_T3, tmp_path, db) == 1 and "--actual goes only with" in capsys.readouterr().out
    t3 = rec_of(tmp_path, "T-3")
    assert "actual" not in t3 and {x["title"] for x in t3["decision"]["fills"]} == {"3.8%", "3.7%"}
    # T-1: the scheduled day's window is too early, the day before the actual release is the one
    assert write_moved("T-1", AT_T1, tmp_path, db) == 1 and "outside its window (early)" in capsys.readouterr().out
    assert write_moved("T-1", AT_T1_MOVED, tmp_path, db) == 0
    out = capsys.readouterr().out.splitlines()
    rec = rec_of(tmp_path, "T-1")
    assert rec["release"] == R and rec["actual"] == ACTUAL and rec["source"]["day"] == "2026-12-17"
    assert rec["window"] == ["2026-12-17 21:05:00+00:00", None]
    b38 = next(c for c in rec["clv"] if c["title"] == "3.8%")
    assert (b38["bid"], b38["ask"]) == (0.29, 0.30)  # the row of 17.12, not of 09.12 (0.14 / 0.15)
    line = out[out.index(f.JOURNAL_NOTE) + 1]
    assert line.startswith(f"{R} T−1 · фактичний реліз {ACTUAL} · D {AT_T1_MOVED.isoformat()} · джерело рядок 2026-12-17/")
    t1_sha = hashlib.sha256((tmp_path / "state" / R / "T-1.json").read_bytes()).hexdigest()
    assert f.journal_sha(CARD_TEXT.format(lines=line + "\n"), R, "T-1") == (t1_sha, None)
    # the result: its window and cutoff from the actual day, CLV from the row of 17.12, the target month of --release
    assert write_moved("result", AT_RESULT, tmp_path, db, rt_factory=gamma_rt(resolved()), fred_factory=fred(), r="HEAD") == 1
    assert "outside its window (early)" in capsys.readouterr().out
    assert write_moved("result", AT_RESULT_MOVED, tmp_path, db, rt_factory=gamma_rt(resolved()), fred_factory=fred(), r="HEAD") == 0
    out = capsys.readouterr().out.splitlines()
    res = rec_of(tmp_path, "result")
    assert res["actual"] == ACTUAL and res["window"] == ["2026-12-18 15:00:00+00:00", None]
    assert res["cutoff"] == "2027-01-17T15:00:00+00:00" and res["cpi"]["target"] == "2026-11" and res["cpi"]["value"] == 3.7
    assert res["t1_source"]["day"] == "2026-12-17" and res["t1_row_digest"] == row_digest(f.read_row(db, "2026-12-17"))
    assert res["t1_check"] == {"row_digest_db": True, "quotes": True}
    s38 = next(s for s in res["signals"] if s["title"] == "3.8%")
    assert (s38["bid_t1"], s38["ask_t1"]) == (0.29, 0.30)
    assert s38["clv"]["usd"] == pytest.approx(s38["shares"] * ((0.29 + 0.30) / 2 - s38["p_in"]))
    line = out[out.index(f.JOURNAL_NOTE) + 1]
    assert line.startswith(f"{R} result · D {AT_RESULT_MOVED.isoformat()} · R HEAD · фактичний реліз {ACTUAL} · CPI 2026-11 3.7 %")


def test_a_t1_json_of_the_scheduled_day_stays_and_the_result_takes_the_row_before_the_actual_day(tmp_path):
    # T-1 was written for 09.12 before BLS moved the release: the file is written once and stays (descriptive); the
    # result reads CLV from the row of the day before the actual release, and t1_check says the file is another row
    db = _moved_db(tmp_path)
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 0 and write("T-1", AT_T1, tmp_path, db) == 0
    assert write_moved("T-1", AT_T1_MOVED, tmp_path, db) == 1  # exists
    assert "actual" not in rec_of(tmp_path, "T-1") and rec_of(tmp_path, "T-1")["source"]["day"] == "2026-12-09"
    assert write_moved("result", AT_RESULT_MOVED, tmp_path, db, rt_factory=gamma_rt(resolved()), fred_factory=fred(), r="HEAD") == 0
    res = rec_of(tmp_path, "result")
    assert res["t1_source"]["day"] == "2026-12-17" and res["t1_check"] == {"row_digest_db": False, "quotes": False}
    assert next(s for s in res["signals"] if s["title"] == "3.8%")["bid_t1"] == 0.29


def test_main_passes_actual_to_t1_result_and_proof_only(monkeypatch):
    calls: list = []
    monkeypatch.setattr(f, "launch", lambda stage, release, now, **kw: calls.append((stage, release, kw.get("actual"))) or 0)
    monkeypatch.setattr(f, "proof", lambda release, **kw: calls.append(("proof", release, kw.get("actual"))) or True)
    monkeypatch.setattr(f, "_OUT", None)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["pm_cpi_forward.py", *args])
        with pytest.raises(SystemExit) as e:
            f.main()
        return e.value.code

    for bad in (("T-3", ACTUAL), ("T-7", ACTUAL), ("T-1", R), ("result", "2026-12-07")):
        assert run("--stage", bad[0], "--release", R, "--actual", bad[1]) == 2
    assert run("--stage", "vrows", "--line", "V1", "--actual", ACTUAL) == 2 and calls == []
    for stage in ("T-1", "result", "proof"):
        assert run("--stage", stage, "--release", R, "--actual", ACTUAL) == 0
    assert run("--stage", "T-3", "--release", R) == 0
    assert calls == [("T-1", R, ACTUAL), ("result", R, ACTUAL), ("proof", R, ACTUAL), ("T-3", R, None)]


def test_a_release_not_moved_writes_the_same_files_as_before(tmp_path, capsys):
    # the HARD constraint of the amendment of 04.12: without --actual nothing changes (no `actual` key, the scheduled
    # T-1 row, the cutoff of 10.12); actual=None is what every run of 10.12 passes
    db = _moved_db(tmp_path)
    assert write("T-3", AT_T3, tmp_path, db, gamma_rt()) == 0
    capsys.readouterr()
    assert write_moved("T-1", AT_T1, tmp_path, db, actual=None) == 0
    rec = rec_of(tmp_path, "T-1")
    assert "actual" not in rec and rec["source"]["day"] == "2026-12-09" and rec["window"] == ["2026-12-09 21:05:00+00:00", None]
    out = capsys.readouterr().out.splitlines()
    assert out[out.index(f.JOURNAL_NOTE) + 1].startswith(f"{R} T−1 · D {AT_T1.isoformat()} · джерело рядок 2026-12-09/")
    assert write_moved("result", AT_RESULT, tmp_path, db, actual=None, rt_factory=gamma_rt(resolved()), fred_factory=fred(), r="HEAD") == 0
    res = rec_of(tmp_path, "result")
    assert "actual" not in res and res["cutoff"] == "2027-01-09T15:00:00+00:00" and res["t1_source"]["day"] == "2026-12-09"
    assert res["window"] == ["2026-12-10 15:00:00+00:00", None]
    out = capsys.readouterr().out.splitlines()
    assert out[out.index(f.JOURNAL_NOTE) + 1].startswith(f"{R} result · D {AT_RESULT.isoformat()} · R HEAD · CPI 2026-11 3.7 %")


# ------------------------------------------------------------------------------------------------------ subprocesses


def test_code_paths_are_every_module_the_scanner_imports(tmp_path):
    # item 484 (c), registration п. 7: the scanner run in a subprocess on the fixture (Gamma unreachable, so the
    # request path runs too); every tradedesk.* and scanner module in sys.modules must be one of CODE_PATHS and back
    db = make_db(tmp_path / "db.sqlite", fixture_row("2026-12-07"), fixture_row("2026-12-09"))
    found, foreign = {}, []
    for stage, at in (("T-3", AT_T3), ("T-1", AT_T1)):
        args = ["--stage", stage, "--release", R, "--at", at.isoformat(), "--code-sha", "HEAD", "--tree", str(REPO_ROOT),
                "--repo", str(REPO_ROOT), "--db", str(db), "--root", str(tmp_path / "state"), "--docs", str(tmp_path / "docs"),
                "--http-retries", "0"]  # fmt: skip
        res = f.run_tree(REPO_ROOT, args, REPO_ROOT, offline_env())
        assert res.returncode == 0, res.stdout + res.stderr
        rec = rec_of(tmp_path, stage)
        found[stage] = set(rec["modules"])
        foreign += [x for x in rec["code_dirty"].splitlines() if x[:1] in "XO"]  # imported, not in CODE_PATHS / the tree
    t3 = rec_of(tmp_path, "T-3")
    assert t3["skip"] is None and t3["missing"] and t3["decision"] is not None  # Gamma was asked (and failed offline)
    want = "CODE_PATHS = (\n" + "".join(f'    "{p}",\n' for p in sorted(found["T-3"], key=_order)) + ")"
    assert found["T-3"] == set(f.CODE_PATHS), f"regenerate the constant in scripts/pm_cpi_forward.py:\n{want}"
    assert found["T-1"] <= set(f.CODE_PATHS) and foreign == []
    assert list(f.CODE_PATHS) == sorted(f.CODE_PATHS, key=_order)
    # item 491: the result stage (FRED and Gamma unreachable, so it writes nothing) imports nothing outside CODE_PATHS
    # item 497: the T-3 check against the journal (write_stage) runs for real, its verdict ignored (the synthetic T-3 file
    # is on no journal), so the whole stage after it runs too
    snippet = ("import json, pathlib, sys; t = sys.argv[1]; sys.path[:0] = [t + '/src', t + '/scripts']; import pm_cpi_forward as m; "
               "real = m.t3_journal_why; m.t3_journal_why = lambda *a: (real(*a), None)[1]; "
               "rc = m.inner(sys.argv[2:]); print(json.dumps([rc, m.loaded_modules(pathlib.Path(t))]))")  # fmt: skip
    args = ["--stage", "result", "--release", R, "--at", "2026-12-10T15:30:00+00:00", "--code-sha", "HEAD", "--r", "HEAD",
            "--tree", str(REPO_ROOT), "--repo", str(REPO_ROOT), "--db", str(db), "--root", str(tmp_path / "state"),
            "--docs", str(tmp_path / "docs"), "--http-retries", "0"]  # fmt: skip
    res = subprocess.run([sys.executable, "-I", "-B", "-c", snippet, str(REPO_ROOT), *args], cwd=REPO_ROOT, capture_output=True,
                         text=True, env=offline_env())  # fmt: skip
    rc, (inside, outside) = json.loads(res.stdout.splitlines()[-1])
    assert rc == 1 and "not final: cpi: request failed" in res.stdout, res.stdout + res.stderr
    assert "not final: polymarket" in res.stdout and set(inside) <= set(f.CODE_PATHS) and outside == []


def _order(p):
    return (not p.startswith("scripts/"), p)


def _git(repo, *args, when="2026-12-07T20:00:00Z", who=("agent", "agent@example.invalid"), home=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "agent", "GIT_AUTHOR_EMAIL": "agent@example.invalid", "GIT_COMMITTER_NAME": who[0],
           "GIT_COMMITTER_EMAIL": who[1], "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": str(home / "gitconfig"), "HOME": str(home)}  # fmt: skip
    return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True).stdout.strip()


CARD_TEXT = "# card\n\n## Форвард-журнал\nРядки етапів.\n\n{lines}\n## Вердикт\n"


def fetched(repo, when):
    """A FETCH_HEAD in ``repo`` with mtime ``when`` (ISO): what `git fetch` leaves."""
    p = repo / ".git" / "FETCH_HEAD"
    p.write_text("0" * 40 + "\t\tbranch 'main' of origin\n")
    ts = datetime.fromisoformat(when).timestamp()
    os.utime(p, (ts, ts))


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """A git repository whose main has M0 (07.12 20:00, the scanner's CODE_PATHS) and a later commit changing
    core/http.py (07.12 21:30); T-3 written by `launch` from the M0 tree (subprocess, Gamma unreachable)."""
    base = tmp_path_factory.mktemp("fwd")
    home = base / "home"
    home.mkdir()
    (home / "gitconfig").write_text("")
    repo = base / "repo"
    repo.mkdir()
    g = lambda *a, **kw: _git(repo, *a, home=home, **kw)  # noqa: E731
    g("init", "-q", "-b", "main")
    for p in f.CODE_PATHS:
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / p, repo / p)
    (repo / f.CARD).parent.mkdir(parents=True, exist_ok=True)
    (repo / f.CARD).write_text(CARD_TEXT.format(lines="(записів ще нема)\n"))
    g("add", "-A")
    g("commit", "-q", "-m", "M0")
    m0 = g("rev-parse", "HEAD")
    http = repo / "src/tradedesk/core/http.py"
    http.write_text(http.read_text() + "\n# a merge after M0\n")
    g("commit", "-q", "-am", "after M0", when="2026-12-07T21:30:00Z")
    after = g("rev-parse", "HEAD")
    # a local commit before 21:00 with M0's CODE_PATHS and another card (review C 484, blocker 1: «чужий --ref»)
    g("checkout", "-q", "-b", "side", m0)
    (repo / f.CARD).write_text(CARD_TEXT.format(lines="V1 · fail: chosen\n"))
    g("commit", "-q", "-am", "side", when="2026-12-07T20:30:00Z")
    side = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    g("update-ref", "refs/remotes/origin/main", after)
    fetched(repo, "2026-12-07T21:30:00+00:00")  # the launcher's `git fetch` at the start of step 486
    db = make_db(base / "db.sqlite", synth_row("2026-12-07"), synth_row("2026-12-09"))
    db2 = make_db(base / "db2.sqlite", synth_row("2026-12-07", updated_ts=1), synth_row("2026-12-09", updated_ts=1))
    out: list[str] = []
    rc = f.launch("T-3", R, AT_T3, repo=repo, ref="origin/main", db=db, root=base / "state", docs=base / "docs",
                  tmp=base / "tmp", http_retries=0, env=offline_env())  # fmt: skip
    raw = (base / "state" / R / "T-3.json").read_bytes()
    fetched(repo, "2026-12-10T15:30:00+00:00")  # the `git fetch` of the proof run (item 487, from 10.12 15:00)
    return SimpleNamespace(base=base, home=home, repo=repo, g=g, m0=m0, after=after, side=side, db=db, db2=db2, raw=raw, rc=rc,
                           out=out)  # fmt: skip


def _case(w, name, content, *, journal=None, merge_by=GH, merge_at="2026-12-07T22:30:00Z", branch_edits=0, change_after=False,
          base=None):  # fmt: skip
    g, path, base = w.g, w.repo / f.DOCS_DIR / R / "T-3.json", base or w.after
    g("checkout", "-q", "-B", f"br-{name}", base)
    path.parent.mkdir(parents=True, exist_ok=True)
    for k in range(branch_edits):
        path.write_bytes(content + b" " * (k + 1))
        g("add", "-A")
        g("commit", "-q", "-m", f"edit {k}", when="2026-12-07T22:12:00Z")
    sha = journal or hashlib.sha256(content).hexdigest()
    line = f"{R} T−3 · D {AT_T3.isoformat()} · джерело рядок 2026-12-07 · без сигналу · sha256 {sha}\n"
    (w.repo / f.CARD).write_text(CARD_TEXT.format(lines=line))
    path.write_bytes(content)
    g("add", "-A")
    g("commit", "-q", "-m", "T-3", when="2026-12-07T22:15:00Z")
    g("checkout", "-q", "-B", f"mn-{name}", base)
    g("merge", "-q", "--no-ff", "--no-edit", f"br-{name}", when=merge_at, who=merge_by)
    if change_after:
        path.write_bytes(content + b"\n")
        g("commit", "-q", "-am", "later", when="2026-12-09T20:00:00Z", who=merge_by)
    g("update-ref", f"refs/remotes/{name}/main", "HEAD")
    g("checkout", "-q", "--detach", w.after)
    return f"{name}/main"


def _ask(inp, title, ask):
    """The decision input with the ask of the bracket ``title`` set to ``ask`` (and its mid)."""
    inp = json.loads(json.dumps(inp))
    for g in inp["events"]:
        for b in g:
            if b["title"] == title:
                b["ask"], b["mid"] = ask, (b["bid"] + ask) / 2 if b["bid"] is not None else None
    return inp


DROP = object()


def _edit(raw, **kw):
    rec = json.loads(raw)
    for k, v in kw.items():
        if v is DROP:
            del rec[k]
        else:
            rec[k] = v(rec) if callable(v) else v
    return f.dump(rec)


def prove(w, ref, **kw):
    """``--stage proof`` with the registered ref (R5: origin/main only), origin/main of the world pointed at ``ref`` for
    this one run and put back after."""
    w.g("update-ref", "refs/remotes/origin/main", ref)
    try:
        return f.proof(R, repo=w.repo, ref="origin/main", **kw)
    finally:
        w.g("update-ref", "refs/remotes/origin/main", w.after)


def test_t3_runs_the_code_of_m0_and_its_proof_passes(world, tmp_path, capsys):
    # fourth review B 481, finding 1: main changed a CODE_PATHS file after M0, the record stays valid
    assert world.rc == 0
    rec = json.loads(world.raw)
    assert rec["code_sha"] == rec["M0"] == world.m0 and rec["code_dirty"] == "" and rec["skip"] is None
    assert set(rec["modules"]) == set(f.CODE_PATHS) and rec["decision"]["fills"]
    assert tuple(sorted(rec)) == f.T3_KEYS  # item 490, R3: the key set the proof demands is the one written
    assert f.m0_of(world.repo, "origin/main", R) == world.m0
    ref = _case(world, "pass", world.raw)
    capsys.readouterr()
    assert prove(world, ref, db=world.db, root=tmp_path, tmp=tmp_path) is True
    out = capsys.readouterr().out.rstrip().splitlines()
    assert out[-1] == "proof pass", out
    # finding 8: the first line names the arguments, the ref with its sha
    assert out[0].startswith(f"{R} proof args · repo {world.repo} · ref origin/main = ") and f"db {world.db}" in out[0]
    assert out[1] == "  args registered"
    assert any("row_digest = БД так" in x for x in out)
    assert any("перерахунок = записаному так · перебудова з рядка БД = записаному так · Gamma ok · ключі = M0 так" in x
               for x in out), out  # fmt: skip
    assert "  set B: not rules (descriptive)" in out  # review C 484 / 490, finding 4: descriptive, the verdict stays
    assert "  V / sigma_A lines: none used" in out  # item 492: sigma of 10.12 is fixed, no command is run
    assert any("T-1: no file" in x for x in out)
    # T-1 checked against the database (finding 3): the verdict stays, the line says which applies
    assert f.write_stage("T-1", R, AT_T1, db=world.db, root=tmp_path / "s", docs=tmp_path / "d", repo=world.repo,
                         code_sha=world.after, m0=None, tree=world.repo, rt_factory=gamma_rt()) == 0  # fmt: skip
    capsys.readouterr()
    assert prove(world, ref, db=world.db, root=tmp_path / "s", tmp=tmp_path) is True
    assert any("T-1 (local): row_digest = БД так · close quotes = recomputed так" in x for x in capsys.readouterr().out.splitlines())
    assert prove(world, ref, db=world.db2, root=tmp_path / "s", tmp=tmp_path) is False  # T-3 row differs
    out = capsys.readouterr().out
    assert "T-1 (local): row_digest = БД ні" in out and "the DB row applies" in out


@pytest.mark.parametrize(
    ("name", "build", "db2", "want"),
    [("absent", None, False, "proof fail: not merged (not merged)"),
     ("late", {"merge_at": "2026-12-09T12:00:01Z"}, False, "not merged (late)"),
     ("notgh", {"merge_by": ("agent", "agent@example.invalid")}, False, "not merged (not a GitHub merge)"),
     ("after", {"change_after": True}, False, "not merged (changed after)"),
     ("journal", {"journal": "0" * 64}, False, "not merged (sha256 ≠ journal"),
     ("branch", {"branch_edits": 1}, False, "not merged (edited on the way to main: 2 commits)"),
     ("dbrow", {}, True, "mismatch (row_digest ≠ DB row)"),
     ("preimage", {"edit": {"digest_preimage": lambda r: {**r["digest_preimage"], "late": 1}}}, False,
      "mismatch (row_digest ≠ its preimage)"),
     ("recompute", {"edit": {"decision": lambda r: {**r["decision"], "fills": [{**r["decision"]["fills"][0], "shares": 1.0},
                                                                              *r["decision"]["fills"][1:]]}}}, False,
      "mismatch (recompute)"),
     ("dirty", {"edit": {"code_dirty": "M src/tradedesk/core/http.py"}}, False, "code (code_dirty not empty)"),
     ("codesha", {"edit": {"code_sha": "AFTER"}}, False, "code (code_sha ≠ M0)"),
     # review C 484, blocker 1 (b): a commit before 21:00 with M0's CODE_PATHS (git diff --quiet = 0) and another card
     ("foreign", {"edit": {"code_sha": "SIDE", "M0": "SIDE"}}, False, "code (code_sha ≠ M0, M0 field ≠ M0)"),
     ("paths", {"edit": {"CODE_PATHS": lambda r: r["CODE_PATHS"][:-1]}}, False, "code (CODE_PATHS ≠ those of M0)"),
     ("window", {"edit": {"D": "2026-12-07T21:00:00+00:00"}}, False, "window (early)"),
     # finding 9: D inside the window but after the merge commit (22:30 07.12)
     ("dafter", {"edit": {"D": "2026-12-08T10:00:00+00:00"}}, False, "window (D after the merge)"),
     # blocker 1, scenario A: the release hidden as a skip with a data reason
     ("skipmodel", {"edit": {"skip": "model", "decision_input": None, "decision": None}}, False,
      "mismatch (rebuild: decision_input, decision, skip)"),
     ("skipnorow", {"edit": {"skip": "no row", "decision_input": None, "decision": None}}, False,
      "mismatch (rebuild: decision_input, decision, skip)"),
     # blocker 1, scenario B: an ask of the decision input changed and the decision recomputed by the same decide
     ("input", {"edit": {"decision_input": lambda r: _ask(r["decision_input"], "3.9%", 0.05),
                         "decision": lambda r: f.decide(r["decision_input"])}}, False,
      "mismatch (rebuild: decision_input, decision)"),
     ("title", {"edit": {"events": lambda r: [{**e, "title": "x"} for e in r["events"]]}}, False, "mismatch (rebuild: events)"),
     ("gammakeys", {"edit": {"gamma": lambda r: dict(list(r["gamma"].items())[1:])}}, False,
      "mismatch (gamma: gamma keys ≠ asked (11 vs 12))"),
     ("missing", {"edit": {"missing": lambda r: r["missing"][1:]}}, False, "mismatch (gamma: gamma e1m0: request failed ≠ missing)"),
     # item 490, R3: a key added or dropped before `git add` (both passed before)
     ("extrakey", {"edit": {"note": "read me"}}, False, "mismatch (keys)"),
     ("dropkey", {"edit": {"modules": DROP}}, False, "mismatch (keys)"),
     ("raised", {"raw": b"not json"}, False, "proof fail: raised JSONDecodeError")],
)  # fmt: skip
def test_proof_fails_for_every_reason(world, tmp_path, capsys, name, build, db2, want):
    if build is None:
        ref = world.after
    else:
        build = dict(build)
        raw = build.pop("raw", world.raw)
        subst = {"AFTER": world.after, "SIDE": world.side}
        edit = {k: subst.get(v, v) if isinstance(v, str) else v for k, v in (build.pop("edit", {}) or {}).items()}
        ref = _case(world, name, _edit(raw, **edit) if edit else raw, **build)
    capsys.readouterr()
    assert prove(world, ref, db=world.db2 if db2 else world.db, root=tmp_path, tmp=tmp_path) is False
    out = capsys.readouterr().out.rstrip().splitlines()
    last = out[-1]
    assert last.startswith("proof fail: ") and want in last, last
    if name in ONLY:  # this reason alone; for all but codesha / dafter it is a check the proof lacked before review C 484,
        assert last == f"proof fail: {want}", last  # so the record passed without it
    if name == "extrakey":
        assert any("ключі = M0 ні: +note" in x for x in out), out
    if name == "dropkey":
        assert any("ключі = M0 ні: -modules" in x for x in out), out


ONLY = {"codesha", "foreign", "paths", "dafter", "skipmodel", "skipnorow", "input", "title", "gammakeys", "missing", "extrakey",
        "dropkey"}  # fmt: skip


def test_proof_fails_on_arguments_other_than_the_registered(world, tmp_path, capsys):
    # item 490, R5: a --ref other than origin/main, or a fetch before 15:00 UTC of the release day, is `args` (the same
    # record passes with the registered arguments, test above)
    ref = _case(world, "args", world.raw)
    capsys.readouterr()
    assert f.proof(R, repo=world.repo, ref=ref, db=world.db, root=tmp_path, tmp=tmp_path) is False
    last = capsys.readouterr().out.rstrip().splitlines()[-1]
    assert last == f"proof fail: args (ref {ref} is not origin/main)", last
    fetched(world.repo, "2026-12-10T14:59:59+00:00")
    try:
        assert prove(world, ref, db=world.db, root=tmp_path, tmp=tmp_path) is False
    finally:
        fetched(world.repo, "2026-12-10T15:30:00+00:00")
    last = capsys.readouterr().out.rstrip().splitlines()[-1]
    assert last == ("proof fail: args (last fetch 2026-12-10T14:59:59+00:00 is before 2026-12-10T15:00:00+00:00; "
                    "run `git fetch origin main` first)"), last  # fmt: skip


@pytest.mark.parametrize(
    ("name", "keys", "want", "line"),
    [("oldm0", "", "proof pass", "ключі = M0 не застосовно, M0 до пункту 490"),
     ("badkeys", ', "keys": None', "proof fail: mismatch (keys)", "ключі = M0 ні: M0 gives no key list")],
)  # fmt: skip
def test_key_check_does_not_apply_to_an_m0_before_item_490(world, tmp_path, capsys, name, keys, want, line):
    # review C of item 490, blocker 2: a proof merged after 07.12 21:00 must not fail a lawful record of an M0 whose
    # scanner gives no key set (registration п. 9); a key field that is not a list still fails
    g, scanner = world.g, world.repo / "scripts/pm_cpi_forward.py"
    g("checkout", "-q", "-B", f"m0-{name}", world.m0)
    text = scanner.read_text()
    new = text.replace(', "keys": list(T3_KEYS)}', keys + "}")
    assert new != text, "the rebuild answer of the scanner changed; update this test"
    scanner.write_text(new)
    g("commit", "-q", "-am", "M0 before item 490", when="2026-12-07T20:30:00Z")
    old = g("rev-parse", "HEAD")
    g("checkout", "-q", "--detach", world.after)
    ref = _case(world, name, _edit(world.raw, code_sha=old, M0=old), base=old)
    capsys.readouterr()
    assert prove(world, ref, db=world.db, root=tmp_path, tmp=tmp_path) is (want == "proof pass")
    out = capsys.readouterr().out.rstrip().splitlines()
    assert out[-1] == want, out
    assert any(line in x for x in out), out
    # review C of item 491, R6: an M0 before item 490 does not know «rules» (п. 9); the line says so, the verdict stays
    sb = "  set B: not applicable, M0 before item 490 (descriptive)" if name == "oldm0" else "  set B: not rules (descriptive)"
    assert sb in out, out


def test_proof_names_a_rules_release_of_set_b(world, tmp_path, capsys):
    # review C of item 490, finding 4: the descriptive line `set B: rules`; this record was edited (the rebuild from
    # the row gives the event back), so the verdict is the rebuild's, not the line's
    ev = lambda r: [{**e, "taken": False, "why": "rules: no 'one decimal'"} if e["event_id"] == "e1" else e for e in r["events"]]  # noqa: E731
    ref = _case(world, "setb", _edit(world.raw, events=ev, skip="no YoY event"))
    capsys.readouterr()
    assert prove(world, ref, db=world.db, root=tmp_path, tmp=tmp_path) is False
    out = capsys.readouterr().out.rstrip().splitlines()
    assert "  set B: rules (rebuilt by п. 8 (в) for set B; descriptive)" in out
    assert out[-1] == "proof fail: mismatch (rebuild: events, skip)", out[-1]


def test_fallback_of_set_b_runs_in_the_tree_of_m0(world, tmp_path):
    # item 490, R1: п. 8 (в) by the code of M0 (`--fallback` of its tree), no Gamma: events by slug, fee by fee_type
    tree = f.extract(world.repo, world.m0, f.CODE_PATHS, tmp_path)
    res = f.run_tree(tree, ["--fallback", "--release", R, "--db", str(world.db), "--repo", str(world.repo), "--m0", world.m0],
                     world.repo, offline_env())  # fmt: skip
    assert res.returncode == 0, res.stdout + res.stderr
    got = json.loads(res.stdout)
    assert f.same_record(got, json.loads(json.dumps(f.fallback_record(f.read_row(world.db, "2026-12-07"), R, ""))))
    assert got["skip"] is None and got["row_digest"] == json.loads(world.raw)["row_digest"]
    assert all(e["rules"] == "unchecked" for e in got["events"] if e["taken"]) and got["decision"]["fills"]


@pytest.mark.parametrize(
    ("name", "lines", "drop", "boom", "want", "line"),
    [("vfail", "V1 · fail: chosen\nV2 · fail: chosen\n", False, False, "proof pass", "V1 fail → fail · V2 fail → fail"),
     ("vwrong", "V1 · pass\nV2 · fail: chosen\n", False, False, "proof fail: mismatch (V / sigma_A lines: V1)", "V1 pass → fail · V2 fail → fail"),
     ("vold", "V1 · pass\nV2 · fail: chosen\n", True, False, "proof pass", "V / sigma_A lines: not applicable, M0 before item 492"),
     # review C 492, finding 4: an exception in the check is no verdict on the lines and keeps the proof's other reasons
     ("vboom", "V1 · fail: chosen\nV2 · fail: chosen\n", False, True, "proof fail: code (code_dirty not empty); not recomputed (V / sigma_A "
      "lines: raised RuntimeError: boom; run the proof again)", "V / sigma_A lines: raised RuntimeError")],
)  # fmt: skip
def test_proof_reruns_the_v_lines_its_m0_used(world, tmp_path, capsys, monkeypatch, name, lines, drop, boom, want, line):
    # item 492 (review C 484, R2): an M0 for which 10.12 is after the first release (FIRST_RELEASE a day earlier), so
    # its sigma rests on the journal. The world's database has no row of 03.12, 09.12, 11.12: V1 and V2 re-run as
    # 'fail' by the data (NO ROW decides, S is not needed: there is none here). A line the commands of п. 10 do not
    # reproduce is «mismatch»; an M0 without ``vrows`` (before item 492) is not checked (п. 9; review C 490, blocker 2)
    monkeypatch.setattr(v0, "V1_OLDER", tmp_path / "no-s", raising=False)
    if boom:
        monkeypatch.setattr(f, "vrows_check", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    g, scanner = world.g, world.repo / "scripts/pm_cpi_forward.py"
    g("checkout", "-q", "-B", f"m0-{name}", world.m0)
    new = scanner.read_text().replace('FIRST_RELEASE = "2026-12-10"', 'FIRST_RELEASE = "2026-12-09"')
    assert 'FIRST_RELEASE = "2026-12-09"' in new, "update this test"
    if drop:
        assert '"vrows": vrows, ' in new, "the rebuild answer of the scanner changed; update this test"
        new = new.replace('"vrows": vrows, ', "")
    scanner.write_text(new)
    (world.repo / f.CARD).write_text(CARD_TEXT.format(lines=lines))
    g("commit", "-q", "-am", "M0 after the first release", when="2026-12-07T20:30:00Z")
    m0 = g("rev-parse", "HEAD")
    g("checkout", "-q", "--detach", world.after)
    src = f.SD_KZ_SOURCE + " (a vintage check failed)"  # what sigma_for of this M0 gives on a 'fail' line
    dirty = {"code_dirty": "M scripts/pm_cpi_forward.py"} if boom else {}
    ref = _case(world, name, _edit(world.raw, code_sha=m0, M0=m0, nowcast=lambda r: {**r["nowcast"], "sigma_source": src}, **dirty),
                base=m0)  # fmt: skip
    capsys.readouterr()
    assert prove(world, ref, db=world.db, root=tmp_path, tmp=tmp_path) is (want == "proof pass")
    out = capsys.readouterr().out.rstrip().splitlines()
    assert out[-1] == want, out
    assert any(line in x for x in out), out


def _stamped(charts, stamp, step=False):
    """A copy of a nowcast file with every chart stamped ``stamp``; ``step``: headline 2026-11 gets a new point 11/30."""
    out = json.loads(json.dumps(charts))
    for c in out:
        c["chart"]["_comment"] = stamp
    if step:
        cats = out[-1]["categories"][0]["category"]
        tail = cats.pop()  # the 'PCE Oct' line closes the chart
        cats += [{"label": "11/30"}, tail]
        for ds in out[-1]["dataset"]:
            ds["data"].append({"value": "3.84" if ds["seriesname"] == "CPI Inflation" else "2.87"})
    return out


def _vfile(charts):
    return zlib.compress(json.dumps(charts).encode())


_RUN_TREE = f.run_tree  # the real one: cold `python -I -B` per command
# item 577: a cold run of the step-0 script costs about 1 s (interpreter, numpy, pydantic, the tree compiled with no
# bytecode), and the vw tests run over a hundred commands. The fork server imports the step-0 script of the tree once, as
# VBOOT does (`-I -B`, the tree first in sys.path, the same environment), and runs each command in a fork of that
# clean state: its own process with VBOOT's sys.argv, the cwd and environment of the call, stdin /dev/null, stdout and
# stderr to files, the exit code as Python's (SystemExit, a traceback = 1, a signal = -N). Equivalence with the cold
# run: test_vrows_check_reruns_the_registered_commands compares the outputs of both.
_FORK_SERVER = r"""
import json, os, sys, traceback, warnings
t = sys.argv[1]; sys.path[:0] = [t + '/src', t + '/scripts']; import verify_pm_cpi_step0 as v
for req in sys.stdin:
    q = json.loads(req)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)  # fork with the threads of numpy's BLAS
        pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.chdir(q['cwd']); os.environ.clear(); os.environ.update(q['env'])
            for fd, path, flags in ((0, os.devnull, os.O_RDONLY), (1, q['stdout'], os.O_WRONLY | os.O_CREAT | os.O_TRUNC),
                                    (2, q['stderr'], os.O_WRONLY | os.O_CREAT | os.O_TRUNC)):
                os.dup2(os.open(path, flags, 0o600), fd)
            sys.argv = ['verify_pm_cpi_step0.py', *q['args']]
            try:
                v.main()
                code = 0
            except SystemExit as e:
                code = 0 if e.code is None else e.code if isinstance(e.code, int) else (print(e.code, file=sys.stderr), 1)[1]
        except BaseException:
            traceback.print_exc()
        finally:
            sys.stdout.flush(); sys.stderr.flush()
            os._exit(code & 0xFF)
    print(json.dumps(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])), flush=True)
"""


class _Forks:
    """``run_tree`` by the fork server of ``tree``, started with the environment of its first call; any other call
    (another boot, tree or environment) runs cold."""

    def __init__(self, tree, log):
        self.tree, self.log, self.p, self.env = tree, log, None, None

    @staticmethod
    def _base(env):
        """The environment but pytest's PYTEST_CURRENT_TEST, which changes with every test and phase."""
        return {k: x for k, x in env.items() if k != "PYTEST_CURRENT_TEST"}

    def run(self, tree, args, repo, env=None, boot=f.BOOT, timeout=None):
        cmd = [sys.executable, "-I", "-B", "-c", boot, str(tree), *args]
        e = dict(os.environ if env is None else env)
        if boot != f.VBOOT or tree != self.tree or (self.p is not None and self._base(e) != self._base(self.env)):
            return _RUN_TREE(tree, args, repo, env, boot, timeout)
        if self.p is None:
            self.env = e
            with self.log.open("a") as err:
                self.p = subprocess.Popen([sys.executable, "-I", "-B", "-c", _FORK_SERVER, str(tree)], stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=err, text=True, env=e, start_new_session=True)  # fmt: skip
        with tempfile.TemporaryDirectory() as d:
            out, err = Path(d) / "stdout", Path(d) / "stderr"
            q = {"args": list(args), "cwd": str(repo), "env": e, "stdout": str(out), "stderr": str(err)}
            self.p.stdin.write(json.dumps(q) + "\n")
            self.p.stdin.flush()
            if not select.select([self.p.stdout], [], [], timeout)[0]:
                self.close()  # the server and the command still running in its session
                raise subprocess.TimeoutExpired(cmd, timeout)
            line = self.p.stdout.readline()
            assert line, f"the fork server ended: {self.log.read_text()[-2000:]}"
            return subprocess.CompletedProcess(cmd, json.loads(line), out.read_text(), err.read_text())

    def close(self):
        if self.p is None:
            return
        if self.p.poll() is None:
            os.killpg(self.p.pid, signal.SIGKILL)
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()
        self.p = None


@pytest.fixture(scope="module")
def vtree(world, tmp_path_factory):
    """The tree of M0 (read only by the vw tests) and the fork server of its step-0 script."""
    tmp = tmp_path_factory.mktemp("vtree")
    tree = f.extract(world.repo, world.m0, f.CODE_PATHS, tmp)
    forks = _Forks(tree, tmp / "fork_server.log")
    yield SimpleNamespace(tree=tree, forks=forks)
    forks.close()


@pytest.fixture
def vw(world, vtree, tmp_path, monkeypatch):
    """item 492: the commands of п. 10 (row export, vcheck, sigma) by the step-0 script of the tree of M0 on synthetic
    copies of the fixture's files: S (registered by its sha256 here) and rows 03.12, 09.12, 11.12 on which V1 (with
    the step of 2026-11) and V2 pass. ``w.fred``: the FRED CSV put into the cache of each run (None: none, so FRED is
    asked through an unreachable proxy). ``w.check(used, db=...)``: :func:`f.vrows_check`. The commands run by the fork
    server of the tree (``w.cold = True``: cold, as the proof runs them; item 577). No network."""
    from tradedesk.analytics.pm_cpi import archive_errors, fred_levels, sigma_archive, yoy_published

    sample = json.loads(FIXTURE.read_text())
    y, mo = sample["nowcast_year"], sample["nowcast_month"]
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "nowcast_year.json").write_text(json.dumps(y))
    (snap / "nowcast_month.json").write_text(json.dumps(mo))
    monkeypatch.setattr(v0, "V1_OLDER", snap)
    monkeypatch.setattr(v0, "V1_OLDER_SHA256", {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in snap.iterdir()})
    files = {"2026-12-03": (_stamped(y, "2026-11-30 00:00", True), _stamped(mo, "2026-11-30 00:00")),
             "2026-12-09": (_stamped(y, "2026-11-30 00:00", True), _stamped(mo, "2026-11-30 00:00")),
             "2026-12-11": (_stamped(y, "2026-12-07 00:00", True), _stamped(mo, "2026-12-07 00:00"))}  # fmt: skip
    w = SimpleNamespace(files=files, snap=snap, fred=CSV_NOV, runs=[], tmp=tmp_path)
    w.db = make_db(tmp_path / "v.sqlite", *(synth_row(d, cf_year_z=_vfile(a), cf_month_z=_vfile(b)) for d, (a, b) in files.items()))
    w.sigma = lambda nowcast, csv: round(sigma_archive(archive_errors(nowcast, yoy_published(fred_levels(csv)), "2027-01-01"))[0], 4)
    w.sd = w.sigma(files["2026-12-11"][0], CSV_NOV)

    def mkdtemp(**kw):
        d = Path(tempfile.mkdtemp(**kw))
        w.runs.append(d)
        if w.fred is not None:
            fred = d / "cache" / "cleveland" / "fred"
            fred.mkdir(parents=True)
            for t in (datetime.now(UTC), datetime.now(UTC) + timedelta(days=1)):  # the command reads the CSV of its day
                (fred / f"CPIAUCNS_{t:%Y%m%d}.csv").write_text(w.fred)
        return str(d)

    monkeypatch.setattr(f, "tempfile", SimpleNamespace(mkdtemp=mkdtemp))
    w.tree = tree = vtree.tree
    w.cold, w.ends = False, []

    def run(*a, **kw):
        res = (_RUN_TREE if w.cold else vtree.forks.run)(*a, **kw)
        w.ends.append((a[1], res.returncode))  # (the arguments, the exit code) of each command
        return res

    monkeypatch.setattr(f, "run_tree", run)
    # review C 492, N2: the CSVs of sigma_A lines in a ref of main: the 11.12 one has the level of 2026-11, the 12.12
    # one (a FRED late with it) has not; the vw tests use the first unless a line names another
    w.csvs = {"20261211": CSV_NOV.encode(), "20261212": FRED_TAIL.encode()}

    def commit(files):
        """A commit on top of the world's main with ``files`` (path -> bytes): its sha, a ref the check reads."""
        world.g("checkout", "-q", "-B", "fred-csv", world.after)
        for p, b in files.items():
            (world.repo / p).parent.mkdir(parents=True, exist_ok=True)
            (world.repo / p).write_bytes(b)
        world.g("add", "-A")
        world.g("commit", "-q", "-m", "the FRED CSV of a sigma_A line", when="2026-12-12T10:00:00Z")
        sha = world.g("rev-parse", "HEAD")
        world.g("checkout", "-q", "--detach", world.after)
        return sha

    w.commit, w.world_after = commit, world.after
    w.ref = commit({f"{f.FRED_DIR}/CPIAUCNS_{d}.csv": b for d, b in w.csvs.items()})
    w.named = lambda d: [d, hashlib.sha256(w.csvs[d]).hexdigest()]  # the CSV part of a sigma_A line

    def check(used, db=None, ref=None):
        if isinstance(used, dict) and "sigma_A" in used and "sigma_A_csv" not in used:
            used = {**used, "sigma_A_csv": w.named("20261211")}
        return f.vrows_check({"vrows": used}, tree, world.repo, db or w.db, tmp_path, offline_env(), ref or w.ref)

    w.check = check
    return w


NOT_RE = "not recomputed (V / sigma_A lines: "


def _masked(run, text):
    """``text`` with the run's own directory and the time of each stage line masked."""
    return re.sub(r"^# stage (\w+) at \S+$", r"# stage \1", text.replace(str(run), "<run>"), flags=re.M)


def test_vrows_check_reruns_the_registered_commands(vw, capsys):
    sd, check = vw.sd, vw.check
    used = {"V1": "pass", "V2": "pass", "sigma_A": sd}
    vw.cold = True  # each command a cold `python -I -B`, as the proof runs it
    assert check(used) == []
    out = capsys.readouterr().out
    assert f"V1 pass → pass · V2 pass → pass · sigma_A {sd} → {sd}" in out
    # item 577: the fork server the other vw tests use gives the same commands, exit codes, output files and verdict
    cold, ends = vw.runs[-1], vw.ends[:]
    vw.cold = False
    vw.ends.clear()
    assert check(used) == []
    fork = vw.runs[-1]
    assert _masked(fork, capsys.readouterr().out) == _masked(cold, out)
    assert [(_masked(fork, " ".join(a)), rc) for a, rc in vw.ends] == [(_masked(cold, " ".join(a)), rc) for a, rc in ends]
    assert len(ends) == 8 and {rc for _, rc in ends} == {0}, ends
    outs = lambda run: {p.name: _masked(run, p.read_text()) for p in sorted(run.glob("out_*.txt"))}  # noqa: E731
    assert outs(fork) == outs(cold) and len(outs(cold)) == 8
    assert check({"sigma_A": sd + 0.001}) == ["mismatch (V / sigma_A lines: sigma_A)"]
    # review C 492, finding 8: sigma_for takes the line as it is, so a line of more than 4 decimals is no 4-place
    # number the command prints, even when it rounds to it
    assert round(sd + 0.00004, 4) == sd and check({"sigma_A": sd + 0.00004}) == ["mismatch (V / sigma_A lines: sigma_A)"]
    assert check({"V1": "pass", "V2": "fail"}) == ["mismatch (V / sigma_A lines: V2)"]
    for bad in (1, {"V1": "maybe"}, {"sigma_A": "0.15"}, {"sigma_A": True}, {"V3": "pass"}, {"sigma_A": sd, "sigma_A_csv": ["x", "y"]},
                {"V1": "pass", "sigma_A_csv": None}):  # fmt: skip
        assert check(bad) == ["mismatch (V / sigma_A lines: M0 gives no line map)"], bad
    # review C 492, finding 3: every run has its own directory under tmp, the FRED cache inside it
    assert len(vw.runs) == len(set(vw.runs)) >= 4 and all(r.parent == vw.tmp and r.name.startswith("pm_cpi_vrows_") for r in vw.runs)


def test_vrows_sigma_reads_the_csv_its_line_names_not_today_fred(vw, capsys):
    # review C 492, N2: the sigma of the proof does not depend on the FRED of its day. A line computed by step 488 on a
    # CSV without the level of 2026-11 (FRED late, or BLS moved the release) reproduces through --vintage on that CSV,
    # while today's FRED (the cache of the run) has the level. Here the 11.12 file gets a release line «CPI Nov», so the
    # target 2026-11 enters with the level and is left out ('no actual') without it
    sd, named = vw.sd, vw.named
    nov = json.loads(json.dumps(vw.files["2026-12-11"][0]))
    cats = nov[-1]["categories"][0]["category"]
    cats.insert(len(cats) - 1, {"vline": "true", "label": "CPI Nov"})  # after the point 11/30, before 'PCE Oct'
    db = make_db(vw.tmp / "nov.sqlite", synth_row("2026-12-09", cf_year_z=_vfile(vw.files["2026-12-09"][0]), cf_month_z=_vfile(vw.files["2026-12-09"][1])),
                 synth_row("2026-12-11", cf_year_z=_vfile(nov), cf_month_z=_vfile(vw.files["2026-12-11"][1])))  # fmt: skip
    with_nov, late = vw.sigma(nov, CSV_NOV), vw.sigma(nov, FRED_TAIL)
    assert late == sd != with_nov, "the November target must change the sigma; update this test"
    assert vw.check({"sigma_A": late, "sigma_A_csv": named("20261212")}, db) == []
    assert "fred CPIAUCNS_20261212.csv before 2027-01-01" in (vw.runs[-1] / "out_sigma.txt").read_text()
    assert vw.check({"sigma_A": with_nov, "sigma_A_csv": named("20261212")}, db) == ["mismatch (V / sigma_A lines: sigma_A)"]
    assert vw.check({"sigma_A": with_nov}, db) == [] and vw.check({"sigma_A": late}, db) == ["mismatch (V / sigma_A lines: sigma_A)"]
    vw.fred = None  # no FRED CSV of today in the run's cache, FRED unreachable: the CSV of the line is enough
    assert vw.check({"sigma_A": late, "sigma_A_csv": named("20261212")}, db) == [] and vw.check({"sigma_A": sd}) == []
    capsys.readouterr()
    # what a later run cannot change: a line naming no CSV sha256, a CSV of the ref with other bytes
    assert vw.check({"sigma_A": sd, "sigma_A_csv": None}) == ["mismatch (V / sigma_A lines: sigma_A)"]
    assert "mismatch: the line names no CSV sha256" in capsys.readouterr().out
    assert vw.check({"sigma_A": sd, "sigma_A_csv": ["20261211", "0" * 64]}) == ["mismatch (V / sigma_A lines: sigma_A)"]
    # no such CSV in the ref (not merged yet, or another ref): no verdict, never a pass
    for used, ref in (({"sigma_A": sd, "sigma_A_csv": ["20261213", "0" * 64]}, None), ({"sigma_A": sd}, vw.world_after)):
        got = vw.check(used, ref=ref)
        assert len(got) == 1 and got[0].startswith(NOT_RE + "sigma_A: no docs/forward/pm-cpi/fred/CPIAUCNS_"), got
    # a CSV in the ref that gives no level (an HTML page saved by hand; the stage never saves one): no verdict
    html = b"<html><body>FRED is busy</body></html>\n"
    ref = vw.commit({f"{f.FRED_DIR}/CPIAUCNS_20261214.csv": html})
    got = vw.check({"sigma_A": sd, "sigma_A_csv": ["20261214", hashlib.sha256(html).hexdigest()]}, ref=ref)
    assert len(got) == 1 and got[0].startswith(NOT_RE + "sigma_A: sigma: ") and "sigma_A None (exit 0)" in got[0], got


def _crash(real, how):
    """``run_tree`` whose vcheck calls end badly: crash (no output), killed after the verdict line, timed out."""

    def run(tree, args, repo, env=None, boot=f.BOOT, timeout=None):
        if "vcheck" not in args:
            return real(tree, args, repo, env, boot, timeout)
        if how == "crash":
            return real(tree, args, repo, env, "raise MemoryError", timeout)
        res = real(tree, args, repo, env, boot, timeout)
        if how == "killed":
            return subprocess.CompletedProcess(res.args, -9, res.stdout, res.stderr)
        raise subprocess.TimeoutExpired(res.args, timeout)

    return run


@pytest.mark.parametrize("how", ["db", "no S", "other S", "crash", "killed", "timeout"])
def test_vrows_environment_failures_are_not_recomputed(vw, monkeypatch, how):
    # review C 492, blocker 2: a failing environment is no verdict on the data, in either direction. Under each, a true
    # 'V · pass' line and a false 'V · fail' line both give «not recomputed» (never a pass, never «mismatch»)
    db = None
    if how == "db":  # the row export cannot read the database: 'cannot read pm_cpi_snapshot', nothing exported
        db = vw.tmp / "broken.sqlite"
        db.write_text("not a database")
    elif how == "no S":
        monkeypatch.setattr(v0, "V1_OLDER", vw.tmp / "gone")
    elif how == "other S":  # S changed: its sha256 is not the registered one
        (vw.snap / "nowcast_month.json").write_text(json.dumps(vw.files["2026-12-03"][1]))
    else:
        monkeypatch.setattr(f, "run_tree", _crash(f.run_tree, how))
    lines = [{"V1": "pass"}, {"V1": "fail"}] + ([{"V2": "pass"}, {"V2": "fail"}] if how not in ("no S", "other S") else [])
    for used in lines:
        got = vw.check(used, db)
        assert len(got) == 1 and got[0].startswith(f"{NOT_RE}{next(iter(used))}: ") and got[0].endswith("; run the proof again)"), got
    if how in ("no S", "other S"):  # V2 does not read S: still decided by the data
        assert vw.check({"V2": "pass"}) == [] and vw.check({"V2": "fail"}) == ["mismatch (V / sigma_A lines: V2)"]
    if how == "db":
        assert "cannot read pm_cpi_snapshot" in got[0] or "neither exported nor absent" in got[0], got


def test_vrows_data_outcomes_stay_verdicts(vw, monkeypatch):
    # what the data decides is a verdict even when something else fails: no row (V1, also with S gone), «NOT exported»
    # and a 'V fail' of vintage_why on two copies read (V2), and a mismatch of one line stands next to a line not
    # recomputed
    y, mo = vw.files["2026-12-09"]
    monkeypatch.setattr(v0, "V1_OLDER", vw.tmp / "gone")
    no_row = make_db(vw.tmp / "no03.sqlite", *(synth_row(d, cf_year_z=_vfile(a), cf_month_z=_vfile(b))
                                               for d, (a, b) in vw.files.items() if d != "2026-12-03"))  # fmt: skip
    assert vw.check({"V1": "fail"}, no_row) == [] and vw.check({"V1": "pass"}, no_row) == ["mismatch (V / sigma_A lines: V1)"]
    not_exp = make_db(vw.tmp / "ne.sqlite", synth_row("2026-12-09", cf_year_z=_vfile(y)),  # no nowcast_month: «NOT exported»
                      synth_row("2026-12-11", cf_year_z=_vfile(y), cf_month_z=_vfile(mo)))  # fmt: skip
    assert vw.check({"V2": "fail"}, not_exp) == [] and vw.check({"V2": "pass"}, not_exp) == ["mismatch (V / sigma_A lines: V2)"]
    same = make_db(vw.tmp / "same.sqlite", *(synth_row(d, cf_year_z=_vfile(y), cf_month_z=_vfile(mo)) for d in f.V_DAYS))
    assert vw.check({"V2": "fail"}, same) == []  # 'V fail: same stamp' (exit 1): the data
    assert vw.check({"V1": "pass", "V2": "pass"}, same) == ["mismatch (V / sigma_A lines: V2)"]  # V1 not recomputed (no S)


def test_row_export_comes_first_and_a_blob_that_does_not_decompress_is_not_exported(vw, monkeypatch):
    # review C 492, N1, the mirror case: an end that the data decide for ever must be a verdict, not «not recomputed».
    # Books that do not read stop the row command only after the export; a nowcast blob that does not decompress is
    # «NOT exported» (the data: V fails, п. 4), not a crash
    y, mo = vw.files["2026-12-09"]
    bad_books = make_db(vw.tmp / "books.sqlite", *(synth_row(d, cf_year_z=_vfile(a), cf_month_z=_vfile(b), books="{not json")
                                                   for d, (a, b) in vw.files.items()))  # fmt: skip
    assert vw.check({"V2": "pass"}, bad_books) == [] and vw.check({"V2": "fail"}, bad_books) == ["mismatch (V / sigma_A lines: V2)"]
    not_z = make_db(vw.tmp / "notz.sqlite", synth_row("2026-12-09", cf_year_z=_vfile(y), cf_month_z=b"not zlib"),
                    synth_row("2026-12-11", cf_year_z=_vfile(y), cf_month_z=_vfile(mo)))  # fmt: skip
    assert vw.check({"V2": "fail"}, not_z) == [] and vw.check({"V2": "pass"}, not_z) == ["mismatch (V / sigma_A lines: V2)"]
    assert "NOT exported 2026-12-09_nowcast_month.json: the stored bytes do not decompress (error)" in "\n".join(
        (r / "out_row_2026-12-09.txt").read_text() for r in vw.runs[-2:])  # fmt: skip


AFTER_V2 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
PRE_MTIME = 1_000_000_000  # seconds: the mtime of the files _stage puts in a clone before the run


def _stage(vw, line, capsys, *, db=None, card_lines="(записів ще нема)\n", now=AFTER_V2, pre=None):
    """--stage vrows in a clone of its own (the card with ``card_lines``, the files ``pre`` (path -> bytes) already
    there): (exit code, output lines, the clone)."""
    clone = vw.tmp / f"clone_{len(vw.runs)}"
    (clone / f.CARD).parent.mkdir(parents=True, exist_ok=True)
    (clone / f.CARD).write_text(CARD_TEXT.format(lines=card_lines))
    for p, b in (pre or {}).items():
        (clone / p).parent.mkdir(parents=True, exist_ok=True)
        (clone / p).write_bytes(b)
        os.utime(clone / p, (PRE_MTIME, PRE_MTIME))  # a file the stage rewrote would show a new mtime
    capsys.readouterr()
    rc = f.vrows_stage(line, now, repo=clone, tree=vw.tree, db=db or vw.db, tmp=vw.tmp, env=offline_env())
    return rc, capsys.readouterr().out.rstrip().splitlines(), clone


def _written(out):
    """The journal line --stage vrows printed (the line after the note), or None."""
    return out[out.index(f.JOURNAL_NOTE) + 1] if f.JOURNAL_NOTE in out else None


@pytest.mark.parametrize("line", ["V1", "V2"])
@pytest.mark.parametrize("how", ["db", "crash", "early", "written"])
def test_vrows_stage_writes_no_line_without_a_verdict_of_the_data(vw, capsys, monkeypatch, line, how):
    # review C 492, N1: steps 485 / 488 write a V line only from an end the proof's classifier calls a verdict of the
    # data. After 'cannot read pm_cpi_snapshot', a crash, before the rows are final, or once the card has such a line,
    # the stage exits 3 and prints no journal line; the last line says to write nothing
    kw = {}
    if how == "db":
        kw["db"] = vw.tmp / "broken.sqlite"
        kw["db"].write_text("not a database")
    elif how == "crash":
        monkeypatch.setattr(f, "run_tree", _crash(f.run_tree, "crash"))
    elif how == "early":
        kw["now"] = f.V_FROM[line] - timedelta(minutes=1)
    else:
        kw["card_lines"] = f"{line} · fail: written before\n"
    rc, out, clone = _stage(vw, line, capsys, **kw)
    assert rc == f.VROWS_NOTHING == 3 and _written(out) is None and out[-1].startswith(f"{line}: write nothing"), out
    if how == "db":
        assert "cannot read pm_cpi_snapshot" in out[-1] and "not recomputed, run again" in out[-1], out
    assert not (clone / f.FRED_DIR).exists()


def test_vrows_stage_line_is_what_the_proof_reproduces(vw, capsys):
    # review C 492, N1 + N2, the whole path of a true line: steps 485 / 488 print V1, V2 and sigma_A lines from the
    # verdicts of the data, 488 saves the CSV it read; with that CSV merged, the proof's check reproduces all three
    rc, out, _ = _stage(vw, "V1", capsys)
    assert rc == f.VROWS_WRITE == 0 and out[-1] == _written(out) and _written(out).startswith("V1 · pass · year: V pass; month: V pass")
    rc, out, _ = _stage(vw, "V2", capsys)
    assert rc == 0 and _written(out).startswith("V2 · pass · ")
    j = ["2026-12-03 V1 · pass · year: V pass; month: V pass", "2026-12-11 V2 · pass · year: V pass; month: V pass"]
    rc, out, _ = _stage(vw, "sigma_A", capsys, card_lines=j[0] + "\n")  # V2 not in the card yet: run again
    assert rc == 3 and _written(out) is None and out[-1].endswith("run again once both lines are in the card"), out
    rc, out, _ = _stage(vw, "sigma_A", capsys, card_lines="V1 · pass\nV2 · fail: x\n")  # σ = 0.164, nothing to write
    assert rc == 3 and _written(out) is None and out[-1].endswith("σ is 0.164 (п. 4 (б))"), out
    vw.fred = "<html><body>FRED is busy</body></html>\n"  # FRED gives no level: no line, no CSV saved
    rc, out, clone = _stage(vw, "sigma_A", capsys, card_lines="\n".join(j) + "\n")
    assert rc == 3 and _written(out) is None and "sigma_A None (exit 0)" in out[-1] and not (clone / f.FRED_DIR).exists(), out
    vw.fred = CSV_NOV
    rc, out, clone = _stage(vw, "sigma_A", capsys, card_lines="\n".join(j) + "\n")
    line = _written(out)
    assert rc == 0 and line.startswith(f"sigma_A · {vw.sd} · n "), out
    saved = list((clone / f.FRED_DIR).iterdir())
    assert len(saved) == 1 and saved[0].read_bytes() == CSV_NOV.encode() and f"CSV {saved[0].name} sha256 " in line
    # third review C of item 492, Т1: the exact command that stages the CSV with the line
    assert out[out.index(f.VROWS_GIT_ADD) + 1] == f"git add {f.FRED_DIR}/{saved[0].name}", out
    used = f.vrows_used("2027-01-13", [*j, line])
    assert used["sigma_A"] == vw.sd and used["sigma_A_csv"] == [saved[0].name[9:17], hashlib.sha256(CSV_NOV.encode()).hexdigest()]
    ref = vw.commit({f"{f.FRED_DIR}/{saved[0].name}": saved[0].read_bytes()})
    vw.fred = None  # the proof needs no FRED
    assert vw.check(used, ref=ref) == []
    rc, out, _ = _stage(vw, "sigma_A", capsys, card_lines="\n".join([*j, line]) + "\n")  # the first line counts
    assert rc == 3 and "the card already has a sigma_A line" in out[-1]


def test_vrows_stage_keeps_a_csv_already_in_the_clone_only_with_the_same_bytes(vw, capsys):
    # third review C of item 492, Т5: the FRED CSV of the day already in the clone (an earlier run of step 488 that
    # wrote no line): the same bytes are kept and the line is printed (exit 0); other bytes (FRED changed that day)
    # are left as they are, and nothing is to be written (exit 3). The CSV is named by the day of the run, so the
    # files are put under that day and the next one (a run across midnight)
    j = "2026-12-03 V1 · pass · year: V pass; month: V pass\n2026-12-11 V2 · pass · year: V pass; month: V pass\n"
    rc, out, clone = _stage(vw, "sigma_A", capsys, card_lines=j)
    assert rc == 0, out
    name = next((clone / f.FRED_DIR).iterdir()).name
    day = datetime.strptime(name[9:17], "%Y%m%d")
    names = [f"{f.FRED_DIR}/CPIAUCNS_{d:%Y%m%d}.csv" for d in (day, day + timedelta(days=1))]
    for data, want in ((CSV_NOV.encode(), 0), (FRED_TAIL.encode(), 3)):
        rc, out, clone = _stage(vw, "sigma_A", capsys, card_lines=j, pre=dict.fromkeys(names, data))
        assert rc == want, out
        assert all((clone / p).read_bytes() == data for p in names) and len(list((clone / f.FRED_DIR).iterdir())) == 2
        assert all(int((clone / p).stat().st_mtime) == PRE_MTIME for p in names), "a CSV already there was rewritten"
        if want == 0:
            add = out[out.index(f.VROWS_GIT_ADD) + 1]
            assert _written(out).startswith(f"sigma_A · {vw.sd} · n ") and add in [f"git add {p}" for p in names], out
        else:
            assert _written(out) is None and f.VROWS_GIT_ADD not in out and "has other bytes" in out[-1], out


def test_main_vrows_takes_a_line_and_no_release_and_runs_the_commands_of_the_clone(monkeypatch, tmp_path, capsys):
    # third review C of item 492, Т5: the command line of --stage vrows. No --line, or a --release, is an argument error
    # (exit 2, nothing run); the stage runs the step-0 script of the clone it reads the card of (tree = repo), the
    # database given, and its exit code is the stage's
    calls = []
    monkeypatch.setattr(f, "vrows_stage", lambda line, now, **kw: calls.append((line, kw)) or f.VROWS_NOTHING)
    monkeypatch.setattr(f, "_OUT", None)  # main points it at --out; restored after the test

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["pm_cpi_forward.py", *args])
        with pytest.raises(SystemExit) as e:
            f.main()
        return e.value.code

    assert run("--stage", "vrows") == 2 and run("--stage", "vrows", "--line", "V1", "--release", "2027-01-13") == 2
    assert run("--stage", "vrows", "--line", "V3") == 2 and run("--stage", "T-3") == 2 and calls == []
    capsys.readouterr()
    out = tmp_path / "out_vrows.txt"
    args = ["--line", "sigma_A", "--repo", str(tmp_path / "clone"), "--db", str(tmp_path / "db.sqlite"), "--tmp", str(tmp_path / "t")]
    assert run("--stage", "vrows", *args, "--out", str(out)) == 3
    assert [c[0] for c in calls] == ["sigma_A"]
    kw = calls[0][1]
    assert kw["repo"] == kw["tree"] == tmp_path / "clone" and kw["db"] == tmp_path / "db.sqlite" and kw["tmp"] == tmp_path / "t"
    assert out.read_text(encoding="utf-8").startswith("# pm_cpi_forward --stage vrows --line sigma_A at ")


def test_vrows_gate_is_22_utc_of_the_newest_row_read():
    # third review C of item 492, Т3: a collector tick that began before 21:00 writes its row at its end; 22:00 leaves
    # three times a tick whose every request uses up its retries (stricter than the 21:05 of the merged text)
    assert f.V_FROM == {"V1": datetime(2026, 12, 3, 22, 0, tzinfo=UTC), "V2": datetime(2026, 12, 11, 22, 0, tzinfo=UTC),
                        "sigma_A": datetime(2026, 12, 11, 22, 0, tzinfo=UTC)}  # fmt: skip


def test_the_commands_of_the_v_lines_read_their_files_as_utf8():
    # third review C of item 492, Т4: a UnicodeDecodeError is a verdict of the data, so it must not depend on the locale
    import inspect

    for fn in (v0.stage_vcheck, v0.compare_capture, v0.stage_sigma):
        src = inspect.getsource(fn)
        assert "read_text()" not in src and 'read_text(encoding="utf-8")' in src, fn.__name__
    assert 'out.open("a", encoding="utf-8")' in inspect.getsource(v0.main)


# --- third review C of item 492, Т1: the guard on the real card (no network) -----------------------------------------
# A try at a V1 / V2 / sigma_A line the parser of the scanner (journal_vrows) does not read: after marks, digits, a day
# or a time, the line starts with V1 / V2 / sigma / σ (any case), or it holds a piece of a sigma_A line (a CSV name, a
# 'sha256 nowcast <hex>'). The card's own format text and the stage lines (which may name sigma_A as a source or a skip
# reason, and CPIAUCNS without '_') are no such try.
_VTRY = re.compile(r"^(?:[\W\d_]|UTC)*(?:v\s?[12]|sigma(?:[\s_]?a)?|σ(?:[\s_]?a)?)(?![^\W\d_])", re.I)
_VPIECE = re.compile(r"CPIAUCNS_\d|sha256 nowcast [0-9a-f]")


def vrows_guard(card: str, repo: Path) -> list[str]:
    """What is wrong with the V / sigma_A lines of the «Форвард-журнал» of ``card`` in the clone ``repo`` ([] when
    nothing): a try the parser does not read; when there is a first sigma_A line, also the first V1 / V2 lines not both
    'pass', more than 4 decimals, no CSV name with a full 64-hex sha256, or the file ``FRED_DIR/CPIAUCNS_<d>.csv`` not
    in the tree or not in the git index (a forgotten ``git add``) with that sha256. The proof of every release of 2027
    rests on this line, and the first one counts for ever (registration п. 4, as amended by item 492)."""
    lines = f.journal_lines(card)
    bad = []
    for ln in lines:
        one, s = f.journal_vrows([ln]), f._clean(ln)
        if (one["V1"], one["V2"], one["sigma_A"]) == (None, None, None) and (_VTRY.match(s) or _VPIECE.search(s)):
            bad.append(f"a V / sigma_A line the scanner does not read: {ln.strip()[:120]!r}")
    v = f.journal_vrows(lines)
    if v["sigma_A"] is None:
        return bad
    if not v["V1"] == v["V2"] == "pass":
        bad.append(f"a sigma_A line while the first V1 / V2 lines are {v['V1']} / {v['V2']}, not both pass")
    if round(v["sigma_A"], 4) != v["sigma_A"]:
        bad.append(f"sigma_A {v['sigma_A']} has more than 4 decimals")
    if v["sigma_A_csv"] is None:
        return [*bad, "the first sigma_A line names no 'CSV CPIAUCNS_<YYYYMMDD>.csv sha256 <64 hex>'"]
    day, sha = v["sigma_A_csv"]
    rel = f"{f.FRED_DIR}/CPIAUCNS_{day}.csv"
    if not (repo / rel).is_file():
        bad.append(f"{rel} is not in the tree")
    elif hashlib.sha256((repo / rel).read_bytes()).hexdigest() != sha:
        bad.append(f"{rel} has another sha256 than the line")
    idx = subprocess.run(["git", "show", f":{rel}"], cwd=repo, capture_output=True, check=False)
    if idx.returncode != 0:
        bad.append(f"{rel} is not in the git index: git add {rel}")
    elif hashlib.sha256(idx.stdout).hexdigest() != sha:
        bad.append(f"{rel} in the git index has another sha256 than the line")
    return bad


def test_the_real_card_keeps_its_sigma_a_line_whole_and_its_csv_tracked():
    # third review C of item 492, Т1 (blocker): the card in the tree, as the delivery's make test and CI see it. A
    # sigma_A line with a cut or wrapped tail, or merged without its CSV, would be «mismatch» / «not recomputed» for
    # every release of 2027, found only at the proof of January; this fails the step that writes it instead
    card = (REPO_ROOT / f.CARD).read_text(encoding="utf-8")
    assert f.journal_lines(card), "the card has no «Форвард-журнал» section; update this test"
    assert vrows_guard(card, REPO_ROOT) == []


def test_the_guard_fails_a_broken_sigma_a_line_and_passes_a_whole_one(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "gitconfig").write_text("")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main", home=home)
    csv = CSV_NOV.encode()
    sha = hashlib.sha256(csv).hexdigest()
    rel = f"{f.FRED_DIR}/CPIAUCNS_20261211.csv"
    v = "2026-12-03 V1 · pass · year: V pass; month: V pass\n2026-12-11 V2 · pass · year: V pass; month: V pass\n"
    tail = f" · n 140 · sha256 nowcast {'c' * 64} · CSV CPIAUCNS_20261211.csv sha256 "
    good = f"sigma_A · 0.1523{tail}{sha}"
    fmt = f.journal_lines((REPO_ROOT / f.CARD).read_text(encoding="utf-8"))[0]  # the card's own format text
    stages = (f"2027-01-13 T−3 · D 2027-01-10T21:05:00+00:00 · джерело рядок 2027-01-10/1/abc · μ 3.1 · σ None (None) · "
              f"події/діапазони з моделлю 0/0 · пропуск T−3: no sigma_A · sha256 {'d' * 64}\n"
              f"2027-02-11 T−3 · D x · μ 3.0 · σ 0.1523 (sigma_A (first line of the journal in M0)) · без сигналу · sha256 {'e' * 64}\n"
              f"{R} result · D x · CPI 2026-11 3.7 % (FRED CPIAUCNS) · Brier T−3 модель 0.1 · sha256 {'f' * 64}\n"
              "2027-01-13 пропуск T−3: no sigma_A (V2 not written)\n(записів ще нема)\n")  # fmt: skip

    def guard(lines, files=None, add=True):
        for p in repo.rglob("*.csv"):
            p.unlink()
        _git(repo, "rm", "-q", "--cached", "-r", "--ignore-unmatch", "docs", home=home)
        (repo / f.CARD).parent.mkdir(parents=True, exist_ok=True)
        (repo / f.CARD).write_text(CARD_TEXT.replace("Рядки етапів.", fmt).format(lines=lines), encoding="utf-8")
        for p, b in (files or {}).items():
            (repo / p).parent.mkdir(parents=True, exist_ok=True)
            (repo / p).write_bytes(b)
        if add:
            _git(repo, "add", "-A", home=home)
        return vrows_guard((repo / f.CARD).read_text(encoding="utf-8"), repo)

    # no sigma_A line (with the format text, stage lines that name sigma_A and CPIAUCNS, V lines): passes
    assert guard(stages) == [] and guard(v + stages) == [] and guard("V1 · fail: year: NO ROW for 2026-12-03\n") == []
    assert guard(stages + v + good + "\n", {rel: csv}) == []  # a whole line with its file in the index
    assert guard(v + good + "\n" + "sigma_A · 0.2 · no CSV\n", {rel: csv}) == []  # only the first sigma_A line counts
    cases = {
        "no file": (v + good + "\n", {}, "is not in the tree"),
        "63 hex": (v + good[:-1] + "\n", {rel: csv}, "names no 'CSV"),
        "65 hex": (v + good + "0\n", {rel: csv}, "names no 'CSV"),
        "12 hex": (v + good[:-52] + "\n", {rel: csv}, "names no 'CSV"),
        "other sha256": (v + good + "\n", {rel: FRED_TAIL.encode()}, "has another sha256"),
        "5 decimals": (v + good.replace("0.1523", "0.15231") + "\n", {rel: csv}, "more than 4 decimals"),
        "V2 fail": (v.replace("V2 · pass", "V2 · fail: x") + good + "\n", {rel: csv}, "not both pass"),
        "no V2": (v.splitlines()[0] + "\n" + good + "\n", {rel: csv}, "not both pass"),
        "wrapped": (v + good.replace(" · CSV", "\n· CSV") + "\n", {rel: csv}, "does not read: '· CSV CPIAUCNS_"),
        "wrapped early": (v + good.replace("sigma_A · ", "sigma_A ·\n") + "\n", {rel: csv}, "does not read: 'sigma_A ·'"),
        "bold": (v + good.replace("sigma_A", "**sigma_A**") + "\n", {rel: csv}, "does not read"),
        "dotted day": (v + "27.12 " + good + "\n", {rel: csv}, "does not read"),
        "greek": (v + good.replace("sigma_A", "σ_A") + "\n", {rel: csv}, "does not read"),
        "colon": (v + good.replace("sigma_A ·", "sigma_A:") + "\n", {rel: csv}, "does not read"),
        "quote V": ("> V1 · pass\n" + v.splitlines()[1] + "\n", {}, "does not read: '> V1 · pass'"),
        "lower V": ("v2 · pass\n", {}, "does not read"),
        "V dash": ("V1 — pass\n", {}, "does not read"),
    }
    for name, (lines, files, want) in cases.items():
        got = guard(lines, files)
        assert got and any(want in x for x in got), (name, got)
    # the file in the tree but never staged: the delivery's make test fails (a forgotten git add)
    got = guard(v + good + "\n", {rel: csv}, add=False)
    assert got == [f"{rel} is not in the git index: git add {rel}"], got


def test_launch_refuses_outside_the_window_and_without_m0(world, tmp_path, capsys):
    kw = {"repo": world.repo, "db": world.db, "root": tmp_path / "s", "docs": tmp_path / "d", "tmp": tmp_path}
    assert f.launch("T-3", R, datetime(2026, 12, 9, 12, 1, tzinfo=UTC), ref="origin/main", **kw) == 1
    assert "outside its window (late)" in capsys.readouterr().out
    assert f.launch("T-3", "2026-12-08", datetime(2026, 12, 5, 22, 0, tzinfo=UTC), ref="origin/main", **kw) == 1
    assert "no M0" in capsys.readouterr().out  # the repository has no commit before 05.12 21:00
    assert not (tmp_path / "s").exists()
    # an M0 without the scanner (not merged before 21:00 of T-3): nothing written, no traceback
    bare = tmp_path / "bare"
    bare.mkdir()
    _git(bare, "init", "-q", "-b", "main", home=world.home)
    (bare / "README").write_text("x")
    _git(bare, "add", "-A", home=world.home)
    _git(bare, "commit", "-q", "-m", "M0 without the scanner", home=world.home)
    _git(bare, "update-ref", "refs/remotes/origin/main", "HEAD", home=world.home)
    # finding 5: origin/main is trusted only after a fetch at or after 21:00 UTC of day T-3; T-3 takes origin/main only
    assert f.launch("T-3", R, AT_T3, ref="origin/main", **{**kw, "repo": bare}) == 1
    assert "may be stale (no FETCH_HEAD); run `git fetch origin main` first" in capsys.readouterr().out
    # review C of item 490, finding 3: a failed `git fetch` leaves an empty FETCH_HEAD with a fresh mtime
    fh, ts = bare / ".git" / "FETCH_HEAD", datetime(2026, 12, 7, 21, 30, tzinfo=UTC).timestamp()
    fh.write_text("")
    os.utime(fh, (ts, ts))
    assert f.fetch_head(bare) is None
    assert f.launch("T-3", R, AT_T3, ref="origin/main", **{**kw, "repo": bare}) == 1
    assert "may be stale (no FETCH_HEAD); run `git fetch origin main` first" in capsys.readouterr().out
    fetched(bare, "2026-12-07T20:59:59+00:00")
    assert f.launch("T-3", R, AT_T3, ref="origin/main", **{**kw, "repo": bare}) == 1
    assert "may be stale (last fetch 2026-12-07T20:59:59+00:00 is before 2026-12-07T21:00:00+00:00)" in capsys.readouterr().out
    fetched(bare, "2026-12-07T21:00:00+00:00")
    assert f.launch("T-3", R, AT_T3, ref="main", **{**kw, "repo": bare}) == 1
    assert "T-3 takes M0 from origin/main only" in capsys.readouterr().out
    assert f.launch("T-3", R, AT_T3, ref="origin/main", **{**kw, "repo": bare}) == 1
    assert "cannot be extracted (CalledProcessError" in capsys.readouterr().out and not (tmp_path / "s").exists()


@pytest.mark.parametrize(("stage", "day"), [("T-7", 3), ("T-3", 7), ("T-1", 9)])
def test_launch_refuses_a_write_stage_before_2200_utc_of_its_day(world, tmp_path, capsys, monkeypatch, stage, day):
    # item 495 (review C of item 494, note 1): 21:05-22:00 is inside stage_window, yet a collector tick started before
    # 21:00 may still be writing the day's row; `launch` alone refuses, nothing is extracted, run or written
    ran: list = []

    def run(tree, args, repo, env=None):
        ran.append(dict(zip(args[::2], args[1::2], strict=True)))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(f, "run_tree", run)
    x, s, d = tmp_path / "x", tmp_path / "s", tmp_path / "d"
    kw = {"repo": world.repo, "ref": "origin/main", "db": world.db, "root": s, "docs": d, "tmp": x}
    limit = f"2026-12-{day:02d}T22:00:00+00:00"
    capsys.readouterr()
    for early in (datetime(2026, 12, day, 21, 59, tzinfo=UTC), datetime(2026, 12, day, 21, 4, tzinfo=UTC)):
        assert f.launch(stage, R, early, **kw) == 1
        out = capsys.readouterr().out
        assert f"not written: {stage} {R} at {early.isoformat()} is before {limit}" in out, out
        assert f"nothing written, run again at or after {limit}" in out
        assert ("and no later than 2026-12-09T12:00:00+00:00" in out) is (stage == "T-3")
        assert ran == [] and not x.exists() and not s.exists() and not d.exists()
    # 21:59 is a valid D for the record (the window and the proof are unchanged): only `launch` refuses
    assert f.stage_why(stage, R, datetime(2026, 12, day, 21, 59, tzinfo=UTC)) is None
    at = datetime.fromisoformat(limit)
    assert f.launch(stage, R, at, **kw) == 0
    assert "is before" not in capsys.readouterr().out
    assert len(ran) == 1 and ran[0]["--stage"] == stage and ran[0]["--at"] == at.isoformat()
    assert ran[0]["--m0"] == (world.m0 if stage == "T-3" else "")


def _main_with(w, name, when, edit):
    """A commit on top of main of the world at ``when`` (``edit(repo)`` changes the files), made origin/main and HEAD."""
    w.g("checkout", "-q", "-B", f"res-{name}", w.after)
    edit(w.repo)
    w.g("commit", "-q", "-am", name, when=when)
    sha = w.g("rev-parse", "HEAD")
    w.g("update-ref", "refs/remotes/origin/main", sha)
    return sha


def _restore(w):
    w.g("checkout", "-q", "--detach", w.after)
    w.g("update-ref", "refs/remotes/origin/main", w.after)


def test_result_runs_the_code_of_r_not_head(world, tmp_path, capsys, monkeypatch):
    # review C of item 491, blocker 1: R = main before the publication (13:30 UTC on 10.12); a merge after it, here HEAD
    # and origin/main, changes the Brier code and is not run
    assert f.publication_utc(R) == datetime(2026, 12, 10, 13, 30, tzinfo=UTC)
    assert f.publication_utc("2027-07-15") == datetime(2027, 7, 15, 12, 30, tzinfo=UTC)  # daylight saving: 08:30 EDT
    kw = {"repo": world.repo, "ref": "origin/main", "db": world.db, "root": tmp_path / "s", "docs": tmp_path / "d", "tmp": tmp_path,
          "default_db": world.db}  # fmt: skip

    def later(repo):
        p = repo / "src/tradedesk/analytics/pm_cpi.py"
        p.write_text(p.read_text() + "\n# Brier changed after the outcome\n")

    try:
        head = _main_with(world, "later", "2026-12-10T14:00:00Z", later)
        assert f.r_of(world.repo, "origin/main", R) == world.after != head == f.git(world.repo, "rev-parse", "HEAD").stdout.strip()
        # the real subprocess of the tree of R (offline: FRED and Gamma fail, nothing is written)
        capsys.readouterr()
        assert f.launch("result", R, AT_RESULT, http_retries=0, env=offline_env(), **kw) == 1
        out = capsys.readouterr().out
        assert f"code of {world.after} (R) extracted" in out and "not final: cpi: request failed" in out, out
        tree = tmp_path / f"pm_cpi_code_{world.after[:12]}"
        assert "after the outcome" not in (tree / "src/tradedesk/analytics/pm_cpi.py").read_text()
        # the same run with the answers in this process: the file names R as its code
        seen: list = []

        def run_here(tree_, args, repo, env=None):
            a = dict(zip(args[::2], args[1::2], strict=True))
            seen.append(a)
            rc = f.write_stage("result", a["--release"], datetime.fromisoformat(a["--at"]), db=Path(a["--db"]), root=Path(a["--root"]),
                               docs=Path(a["--docs"]), repo=Path(a["--repo"]), code_sha=a["--code-sha"], m0=a["--m0"] or None,
                               tree=Path(a["--tree"]), rt_factory=gamma_rt(resolved()), fred_factory=fred(), r=a["--r"])  # fmt: skip
            return SimpleNamespace(returncode=rc, stdout="", stderr="")

        monkeypatch.setattr(f, "run_tree", run_here)
        assert f.launch("result", R, AT_RESULT, http_retries=0, **kw) == 0
        assert seen[0]["--code-sha"] == seen[0]["--r"] == world.after and Path(seen[0]["--tree"]) == tree
        rec = json.loads((tmp_path / "s" / R / "result.json").read_bytes())
        assert rec["code_sha"] == rec["R"] == world.after != head and rec["CODE_PATHS"] == list(f.code_paths_at(world.repo, world.after))
    finally:
        _restore(world)


def test_result_refuses_a_stale_fetch_another_ref_and_an_r_without_the_stage(world, tmp_path, capsys, monkeypatch):
    # review C of item 491, blocker 1: refused, never run by HEAD instead
    kw = {"repo": world.repo, "db": world.db, "root": tmp_path / "s", "docs": tmp_path / "d", "tmp": tmp_path, "default_db": world.db}
    monkeypatch.setattr(f, "run_tree", lambda *a, **k: pytest.fail("no tree may run"))
    capsys.readouterr()
    assert f.launch("result", R, AT_RESULT, ref="main", **kw) == 1
    assert "the result takes R from origin/main only" in capsys.readouterr().out
    fetched(world.repo, "2026-12-10T13:29:59+00:00")
    try:
        assert f.launch("result", R, AT_RESULT, ref="origin/main", **kw) == 1
    finally:
        fetched(world.repo, "2026-12-10T15:30:00+00:00")
    assert "may be stale (last fetch 2026-12-10T13:29:59+00:00 is before 2026-12-10T13:30:00+00:00)" in capsys.readouterr().out

    # item 491 merged after the publication: the scanner of R has no result stage
    def old(repo):
        p = repo / "scripts/pm_cpi_forward.py"
        text = p.read_text()
        assert 'RESULT = "result"' in text
        p.write_text(text.replace('RESULT = "result"', 'NOT_YET = "result"'))

    try:
        r = _main_with(world, "old", "2026-12-08T10:00:00Z", old)
        assert f.has_result_stage(world.repo, r) is False and f.has_result_stage(world.repo, world.after) is True
        assert f.launch("result", R, AT_RESULT, ref="origin/main", **kw) == 1
        out = capsys.readouterr().out
        assert f"the scanner of R {r[:12]} (main before the publication 2026-12-10T13:30:00+00:00) has no result stage" in out
        assert ") extracted to" not in out and not list(tmp_path.glob("pm_cpi_code_*")) and not (tmp_path / "s").exists()
    finally:
        _restore(world)


def test_result_refuses_another_db_and_a_t3_record_not_of_the_journal(world, tmp_path, capsys, monkeypatch):
    # review C of item 491, N1 (b): a result.json read from another database or another T-3 record would hold its one
    # canonical place for good and not count (registration п. 7, result: only with db = the collector's and
    # t3_file.sha256 = the sha256 on the journal line T−3), so such a run is refused before anything is fetched or
    # written. Item 497 (T4): the T-3 check runs in write_stage of R, the code that reads the record, not in `launch`
    # (HEAD); `run` here is the tree's write_stage in this process, with the record of the result stubbed
    root, docs = tmp_path / "s", tmp_path / "d"
    kw = {"repo": world.repo, "ref": "origin/main", "db": world.db, "root": root, "docs": docs, "tmp": tmp_path}
    ran: list = []
    reached: list = []

    def run(tree, args, repo, env=None):
        a = dict(zip(args[::2], args[1::2], strict=True))
        ran.append(a)
        rc = f.write_stage("result", a["--release"], datetime.fromisoformat(a["--at"]), db=Path(a["--db"]), root=Path(a["--root"]),
                           docs=Path(a["--docs"]), repo=Path(a["--repo"]), code_sha=a["--code-sha"], m0=None,
                           tree=Path(a["--tree"]), rt_factory=None, fred_factory=None, r=a["--r"])  # fmt: skip
        return SimpleNamespace(returncode=rc, stdout="", stderr="")

    def record(release, at, **k):  # past the T-3 check: nothing fetched, nothing written
        reached.append(release)
        return {"pending": ["stub"], "missing": [], "cutoff": "-"}

    monkeypatch.setattr(f, "run_tree", run)
    monkeypatch.setattr(f, "result_record", record)
    capsys.readouterr()
    assert f.launch("result", R, AT_RESULT, **kw) == 1  # default_db: the collector's database
    assert f"reads the collector's database {f.DEFAULT_DB} only (registration п. 7, result), not {world.db}" in capsys.readouterr().out
    assert ran == [] and not list(tmp_path.glob("pm_cpi_code_*"))
    kw["default_db"] = world.db
    good = hashlib.sha256(world.raw).hexdigest()
    t3_docs, t3_local = docs / R / "T-3.json", root / R / "T-3.json"
    t3_docs.parent.mkdir(parents=True)
    t3_local.parent.mkdir(parents=True)
    refused = "not written: the T-3 record the result would read is not the journal's ("
    # the journal of main (the world's card) has no T-3 line: a T-3 file does not count
    t3_docs.write_bytes(world.raw)
    assert f.launch("result", R, AT_RESULT, **kw) == 1
    out = capsys.readouterr().out
    assert f"{refused}docs T-3.json has sha256 {good}, the journal of origin/main has no T-3 line)" in out
    assert out.index(f"code of {world.after} (R) extracted") < out.index(refused)  # said by the tree of R
    assert len(ran) == 1 and reached == [] and not (root / R / "result.json").exists()
    line = f"{R} T−3 · D {AT_T3.isoformat()} · джерело рядок 2026-12-07 · без сигналу · sha256 {good}\n"
    try:
        _main_with(world, "two", "2026-12-08T10:00:00Z", lambda repo: (repo / f.CARD).write_text(CARD_TEXT.format(lines=line * 2)))
        assert f.launch("result", R, AT_RESULT, **kw) == 1
        assert f"(the journal of origin/main: 2 journal lines of {R} T-3)" in capsys.readouterr().out
        r = _main_with(world, "journal", "2026-12-08T10:00:00Z", lambda repo: (repo / f.CARD).write_text(CARD_TEXT.format(lines=line)))
        assert f.r_of(world.repo, "origin/main", R) == r
        # scenario 3: the clone's copy changed (a merge conflict, a hand edit) while the local file is right
        t3_local.write_bytes(world.raw)
        edited = _edit(world.raw, skip="model")
        t3_docs.write_bytes(edited)
        assert f.launch("result", R, AT_RESULT, **kw) == 1
        out = capsys.readouterr().out
        assert f"(docs T-3.json has sha256 {hashlib.sha256(edited).hexdigest()}, the journal of origin/main has {good})" in out
        assert reached == []
        # the clone's copy does not read: the local file is read (load_stage), and it is the journal's
        t3_docs.write_bytes(b"not json")
        assert f.launch("result", R, AT_RESULT, **kw) == 1 and ran[-1]["--r"] == r
        out = capsys.readouterr().out
        assert refused not in out and "not final: stub" in out and reached == [R]
        # the clone's copy is the journal's: a local file that is not read does not count (it is listed under `also`)
        t3_docs.write_bytes(world.raw)
        t3_local.write_bytes(b"x")
        assert f.launch("result", R, AT_RESULT, **kw) == 1 and reached == [R, R]
        assert refused not in capsys.readouterr().out
        # no T-3 file while the journal has the line
        t3_docs.unlink()
        t3_local.unlink()
        assert f.launch("result", R, AT_RESULT, **kw) == 1
        assert f"(no T-3.json in the clone or the state directory, the journal of origin/main has {good})" in capsys.readouterr().out
        assert reached == [R, R] and not (root / R / "result.json").exists()
    finally:
        _restore(world)


def test_result_t3_check_stays_in_launch_for_an_r_older_than_item_497(world, tmp_path, capsys, monkeypatch):
    # item 497 (T4): an R whose write_stage does not check the T-3 record (merged before item 497) keeps the check in
    # `launch`, as before, refused before any tree runs; no release loses it
    root, docs = tmp_path / "s", tmp_path / "d"
    kw = {"repo": world.repo, "ref": "origin/main", "db": world.db, "root": root, "docs": docs, "tmp": tmp_path, "default_db": world.db}
    monkeypatch.setattr(f, "run_tree", lambda *a, **k: pytest.fail("no tree may run"))
    (docs / R).mkdir(parents=True)
    (docs / R / "T-3.json").write_bytes(world.raw)
    call = "t3why = t3_journal_why(repo, DEFAULT_REF, release, root, docs)"

    def old(repo):
        p = repo / "scripts/pm_cpi_forward.py"
        text = p.read_text()
        assert text.count(call) == 1
        p.write_text(text.replace(call, "t3why = None"))

    assert f.checks_t3_in_stage(world.repo, world.after) is True
    try:
        r = _main_with(world, "pre497", "2026-12-08T10:00:00Z", old)
        assert f.checks_t3_in_stage(world.repo, r) is False and f.has_result_stage(world.repo, r) is True
        capsys.readouterr()
        assert f.launch("result", R, AT_RESULT, **kw) == 1
        out = capsys.readouterr().out
        good = hashlib.sha256(world.raw).hexdigest()
        assert f"is not the journal's (docs T-3.json has sha256 {good}, the journal of origin/main has no T-3 line)" in out
        assert ") extracted to" not in out and not list(tmp_path.glob("pm_cpi_code_*")) and not (root / R).exists()
    finally:
        _restore(world)


def test_launch_of_a_moved_release_passes_actual_and_takes_r_before_the_actual_publication(world, tmp_path, capsys, monkeypatch):
    # amendment of 04.12 (R2 of review C of item 491): T-1 gates at 22:00 of the day before the actual release, R is
    # main before the actual publication; T-7 / T-3 refuse --actual; without it the tree gets the same arguments
    ran: list = []

    def run(tree, args, repo, env=None):
        ran.append(dict(zip(args[::2], args[1::2], strict=True)))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(f, "run_tree", run)
    kw = {"repo": world.repo, "ref": "origin/main", "db": world.db, "root": tmp_path / "s", "docs": tmp_path / "d", "tmp": tmp_path,
          "default_db": world.db}  # fmt: skip
    capsys.readouterr()
    for stage, at in (("T-7", datetime(2026, 12, 3, 22, tzinfo=UTC)), ("T-3", AT_T3)):
        assert f.launch(stage, R, at, actual=ACTUAL, **kw) == 1
        assert f"--actual goes only with --stage T-1, result, proof, not {stage}" in capsys.readouterr().out
    for early in (datetime(2026, 12, 9, 22, tzinfo=UTC), datetime(2026, 12, 17, 21, 59, tzinfo=UTC)):
        assert f.launch("T-1", R, early, actual=ACTUAL, **kw) == 1
        assert "is before 2026-12-17T22:00:00+00:00" in capsys.readouterr().out and ran == []
    assert f.launch("T-1", R, datetime(2026, 12, 17, 22, tzinfo=UTC), actual=ACTUAL, **kw) == 0
    assert f.launch("T-1", R, datetime(2026, 12, 9, 22, tzinfo=UTC), **kw) == 0
    assert ran[0]["--release"] == R and ran[0]["--actual"] == ACTUAL and "--actual" not in ran[1]

    def between(repo):
        p = repo / "src/tradedesk/analytics/pm_cpi.py"
        p.write_text(p.read_text() + "\n# merged after the scheduled publication, before the actual one\n")

    try:
        r = _main_with(world, "moved", "2026-12-14T10:00:00Z", between)
        assert f.r_of(world.repo, "origin/main", R) == world.after and f.r_of(world.repo, "origin/main", ACTUAL) == r
        capsys.readouterr()
        assert f.launch("result", R, AT_RESULT, actual=ACTUAL, **kw) == 1
        assert "outside its window (early)" in capsys.readouterr().out
        assert f.launch("result", R, AT_RESULT_MOVED, actual=ACTUAL, **kw) == 1  # the fetch of 10.12 is before 18.12 13:30
        assert "is before 2026-12-18T13:30:00+00:00" in capsys.readouterr().out
        fetched(world.repo, "2026-12-18T14:00:00+00:00")
        assert f.launch("result", R, AT_RESULT_MOVED, actual=ACTUAL, **kw) == 0
        assert ran[-1]["--r"] == ran[-1]["--code-sha"] == r and ran[-1]["--actual"] == ACTUAL and ran[-1]["--release"] == R
    finally:
        fetched(world.repo, "2026-12-10T15:30:00+00:00")
        _restore(world)


def test_proof_of_a_moved_release_checks_t1_against_the_row_before_the_actual_day(world, tmp_path, capsys):
    # the proof of T-3 stays at --release; only the descriptive T-1 check (4) moves with --actual
    db = make_db(tmp_path / "db.sqlite", synth_row("2026-12-07"), synth_row("2026-12-09"), synth_row("2026-12-17"))
    ref = _case(world, "moved", world.raw)
    assert f.write_stage("T-1", R, AT_T1_MOVED, db=db, root=tmp_path / "s", docs=tmp_path / "d", repo=world.repo,
                         code_sha=world.after, m0=None, tree=world.repo, rt_factory=gamma_rt(), actual=ACTUAL) == 0  # fmt: skip
    capsys.readouterr()
    assert prove(world, ref, db=db, root=tmp_path / "s", tmp=tmp_path, actual=ACTUAL) is True
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith(f" · actual {ACTUAL}") and out[-1] == "proof pass"
    assert any("T-1 (local): row_digest = БД так · close quotes = recomputed так" in x for x in out), out
    assert prove(world, ref, db=db, root=tmp_path / "s", tmp=tmp_path) is True  # without it: the row of 09.12, descriptive
    assert "T-1 (local): row_digest = БД ні" in capsys.readouterr().out
    assert prove(world, ref, db=db, root=tmp_path / "s", tmp=tmp_path, actual=R) is False
    assert f"proof fail: args (--actual {R} must be an ISO day other than {R}" in capsys.readouterr().out


def test_proof_of_a_release_moved_earlier_takes_the_actual_publication_as_the_merge_deadline(world, tmp_path, capsys):
    # review C of 04.12, finding 1: BLS moved 10.12 to 08.12 after the entry; CPI is out 08.12 13:30 UTC, so a T-3
    # record merged after that is «пропуск T−3 (not merged)» even inside the scheduled deadline (09.12 12:00 UTC)
    early = "2026-12-08"
    assert f.t3_deadline(R, None) == f.t3_deadline(R, ACTUAL) == datetime(2026, 12, 9, 12, tzinfo=UTC)  # as before
    assert f.t3_deadline(R, early) == datetime(2026, 12, 8, 13, 30, tzinfo=UTC)
    assert f.t3_deadline(R, "2026-12-09") == datetime(2026, 12, 9, 12, tzinfo=UTC)  # 09.12 13:30 comes after 12:00
    late = _case(world, "early14", world.raw, merge_at="2026-12-08T14:00:00Z")
    capsys.readouterr()
    assert prove(world, late, db=world.db, root=tmp_path, tmp=tmp_path, actual=early) is False
    out = capsys.readouterr().out.splitlines()
    assert "  merge deadline of T-3.json 2026-12-08T13:30:00+00:00 (registration п. 7, amendment of 04.12)" in out
    assert out[-1] == "proof fail: not merged (late)", out
    # the same merge passes without --actual: the proof counts only when run with the true actual day (registration п. 7)
    assert prove(world, late, db=world.db, root=tmp_path, tmp=tmp_path) is True
    assert "merge deadline" not in capsys.readouterr().out
    on_time = _case(world, "early12", world.raw, merge_at="2026-12-08T12:00:00Z")
    assert prove(world, on_time, db=world.db, root=tmp_path, tmp=tmp_path, actual=early) is True
    assert capsys.readouterr().out.splitlines()[-1] == "proof pass"


def test_code_dirty_lists_changed_missing_and_foreign_files(world, tmp_path):
    tree = f.extract(world.repo, world.m0, f.CODE_PATHS, tmp_path)
    assert f.code_dirty(world.repo, world.m0, tree, f.CODE_PATHS, (list(f.CODE_PATHS), [])) == ""
    (tree / "src/tradedesk/core/http.py").write_text("changed")
    (tree / "src/tradedesk/core/cache.py").unlink()
    out = f.code_dirty(world.repo, world.m0, tree, f.CODE_PATHS, ([*f.CODE_PATHS, "src/tradedesk/extra.py"], ["/elsewhere/x.py"]))
    assert out.splitlines() == ["D src/tradedesk/core/cache.py", "M src/tradedesk/core/http.py", "X src/tradedesk/extra.py",
                                "O /elsewhere/x.py"]  # fmt: skip
    assert f.code_dirty(world.repo, "0" * 40, tree, f.CODE_PATHS, ([], [])).startswith("git ls-tree failed")
    assert f.code_paths_at(world.repo, world.m0) == f.CODE_PATHS
    with pytest.raises(subprocess.CalledProcessError):
        f.code_paths_at(world.repo, "0" * 40)
