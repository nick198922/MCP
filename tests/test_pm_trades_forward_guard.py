"""Forward cards that need Polymarket trades (touch ladder, long-dated tail NO): a /trades failure must stop the run,
never be read as "no recent trade" (item 541 of the standing-improvements card, BACKLOG 6.13 (a)). No network."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import httpx
import pytest

from tradedesk.analytics.pm_longdated import DAY_S, t0_sched
from tradedesk.analytics.pm_threshold import last_trade_before
from tradedesk.core.http import Http
from tradedesk.providers.polymarket import Polymarket

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_pm_longdated_tail_no as vl  # noqa: E402
import verify_pm_touch as vt  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "polymarket_v2_trades_condition_2026-12-04.json"

# ----------------------------------------------------------------------------- touch ladder (verify_pm_touch)

TOUCH_M = {
    "market_id": "m1",
    "date": "2026-11-10",
    "asset": "bitcoin",
    "direction": "up",
    "strike": 100_000.0,
    "yes_token": "Y",
    "outcome": 0,
}


def _touch_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, q: float, trades: dict | None) -> Path:
    t0 = vt.t0_of(TOUCH_M, vt.PRIMARY)
    m = {**TOUCH_M, "listed": t0 - 3600}
    monkeypatch.setattr(vt, "load_daily", lambda cache: ([m], Counter()))
    monkeypatch.setattr(vt, "load_paths", lambda cache: {})
    (tmp_path / "quotes").mkdir()
    (tmp_path / "trades").mkdir()
    (tmp_path / "quotes" / "m1.json").write_text(json.dumps({"hist": [{"t": t0 - 120, "p": q}]}))
    if trades is not None:
        (tmp_path / "trades" / f"m1_{vt.PRIMARY}.json").write_text(json.dumps(trades))
    return tmp_path


def test_touch_rows_stop_when_a_basket_pair_has_no_trades_file(tmp_path, monkeypatch):
    # old code: the row came back with fresh=False, i.e. "no trade since listing", and left H1 silently
    cache = _touch_cache(tmp_path, monkeypatch, q=0.10, trades=None)
    with pytest.raises(SystemExit) as ei:
        vt.build_rows(cache)
    msg = str(ei.value)
    assert "UNMEASURED" in msg and "1 (market, t0 0030)" in msg and "m1" in msg and "6.13" in msg
    with pytest.raises(SystemExit):  # the "without the freshness filter" variant would lose the last print too
        vt.build_rows(cache, fresh_required=False)


def test_touch_rows_keep_a_real_empty_answer_and_unasked_pairs(tmp_path, monkeypatch):
    cache = _touch_cache(tmp_path, monkeypatch, q=0.10, trades={"trades": []})
    rows, _ = vt.build_rows(cache)
    assert rows[0]["q"] == 0.10 and rows[0]["last_trade"] is None and rows[0]["fresh"] is False


def test_touch_rows_do_not_need_trades_outside_the_baskets(tmp_path, monkeypatch):
    cache = _touch_cache(tmp_path, monkeypatch, q=0.30, trades=None)  # between OTM basket and centre: never fetched
    rows, _ = vt.build_rows(cache)
    assert rows[0]["q"] == 0.30 and rows[0]["last_trade"] is None


def test_touch_needs_trades_matches_the_fetch_selection():
    for q in (0.04, 0.05, 0.25, 0.26, 0.34, 0.35, 0.65, 0.66, None):
        old = q is not None and (vt.BASKET[0] <= q <= vt.BASKET[1] or vt.CENTER[0] <= q <= vt.CENTER[1])
        assert vt.needs_trades(q) is old


async def test_touch_fetch_stops_loudly_on_the_v1_410(monkeypatch):
    # the fetch stage already failed loudly: the 410 is retried (backend_error) and ends in RuntimeError, no file written
    calls: list[str] = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(410, json={"error": "gone"})

    t = httpx.MockTransport(h)
    pm = Polymarket(
        gamma=Http("polymarket:gamma", "https://gamma.test", transport=t, retries=0),
        clob=Http("polymarket:clob", "https://clob.test", transport=t, retries=0),
        data=Http("polymarket:data", "https://data.test", transport=t, retries=0),
    )

    async def no_wait(_s: float) -> None:
        return None

    monkeypatch.setattr(vt.asyncio, "sleep", no_wait)
    with pytest.raises(RuntimeError, match="giving up on trades"):
        await vt._retry(lambda: pm.trades("0xabc", limit=5, end=1), "trades")
    assert calls == ["/trades"] * 5
    await pm.aclose()


# ----------------------------------------------------------------------------- long-dated tail NO (verify_pm_longdated_tail_no)

T_END = 1_790_000_000


def _long_cache(tmp_path: Path, trades: dict | None) -> Path:
    m = {
        "market_id": "lm1",
        "event_id": "e1",
        "T": T_END,
        "yes_token": "Y",
        "category": "politics",
        "eligible": {"30": True, "90": False, "7": False},
    }
    (tmp_path / "long_markets.json").write_text(json.dumps({"why": {}, "n_streamed": 1, "markets": [m]}))
    t0 = t0_sched(T_END, vl.H_MAIN)
    qp = vl.qpath(tmp_path, "lm1", vl.H_MAIN)
    qp.parent.mkdir(parents=True)
    qp.write_text(json.dumps({"n": 1, "step": 3600, "pts": [{"t": t0 - 600, "p": 0.10}]}))  # inside PRESCREEN
    if trades is not None:
        tp = vl.tpath(tmp_path, "lm1", vl.H_MAIN)
        tp.parent.mkdir(parents=True)
        tp.write_text(json.dumps(trades))
    return tmp_path


@pytest.mark.parametrize(
    "trades",
    [{"error": "RuntimeError: giving up on trades", "trades": []}, None],
    ids=["error-file", "not-fetched"],
)
def test_longdated_stage0_stops_when_prescreened_trades_are_missing(tmp_path, trades):
    # old code: printed "trades not fetched for this horizon (only h = 30 is needed for the gates)" and went on
    cache = _long_cache(tmp_path, trades)
    with pytest.raises(SystemExit) as ei:
        vl.stage0(cache, "", n_sim=10)
    msg = str(ei.value)
    assert "1 of 1 prescreened" in msg and "UNMEASURED" in msg and "gates not computed" in msg and "6.13" in msg


def test_longdated_stage0_runs_on_a_real_empty_answer(tmp_path, capsys):
    cache = _long_cache(tmp_path, {"trades": []})
    vl.stage0(cache, "", n_sim=10)
    out = capsys.readouterr().out
    assert "trades fetched 1; fresh print <= 7 d: 0" in out and "G1 FAIL structurally" in out


def test_longdated_stage0_counts_a_fresh_print(tmp_path, capsys):
    t0 = t0_sched(T_END, vl.H_MAIN)
    cache = _long_cache(tmp_path, {"trades": [{"timestamp": t0 - DAY_S, "price": 0.12, "asset": "Y"}]})
    vl.stage0(cache, "", n_sim=10)
    out = capsys.readouterr().out
    assert "fresh print <= 7 d: 1" in out and "events with >= 1 fresh tail market: 1" in out


def _long_cache_h90(tmp_path: Path, trades90: list[dict | None]) -> Path:
    # h = 30 complete (a real empty answer), h = 90 with one /trades state per market (None = file not written)
    ms = []
    for i, tr in enumerate(trades90):
        mid = f"lm{i}"
        ms.append(
            {
                "market_id": mid,
                "event_id": f"e{i}",
                "T": T_END,
                "yes_token": "Y",
                "category": "politics",
                "eligible": {"30": True, "90": True, "7": False},
            }
        )
        for h, t in ((vl.H_MAIN, {"trades": []}), (90, tr)):
            t0 = t0_sched(T_END, h)
            qp = vl.qpath(tmp_path, mid, h)
            qp.parent.mkdir(parents=True, exist_ok=True)
            qp.write_text(json.dumps({"n": 1, "step": 3600, "pts": [{"t": t0 - 600, "p": 0.10}]}))
            if t is not None:
                tp = vl.tpath(tmp_path, mid, h)
                tp.parent.mkdir(parents=True, exist_ok=True)
                tp.write_text(json.dumps(t))
    (tmp_path / "long_markets.json").write_text(json.dumps({"why": {}, "n_streamed": len(ms), "markets": ms}))
    return tmp_path


def _h90_block(out: str) -> str:
    return out.split("## h = T_sched - 90 d", 1)[1].split("## Gates", 1)[0]


@pytest.mark.parametrize(
    ("trades90", "counts"),
    [
        ([None, None], "0 of 2"),
        ([{"error": "RuntimeError: giving up on trades", "trades": []}, None], "0 of 2"),
        ([{"trades": [{"timestamp": t0_sched(T_END, 90) - DAY_S, "price": 0.12, "asset": "Y"}]}, None], "1 of 2"),
    ],
    ids=["none-fetched", "error-and-missing", "partial"],
)
def test_longdated_stage0_descriptive_horizon_unmeasured_when_trades_are_missing(tmp_path, capsys, trades90, counts):
    # old code: "partial" printed "trades fetched 1; fresh print ... 1", a tail count and "events ...: 1" as if measured
    cache = _long_cache_h90(tmp_path, trades90)
    vl.stage0(cache, "", n_sim=10)
    out = capsys.readouterr().out
    blk = _h90_block(out)
    assert f"UNMEASURED: /trades answer for {counts} prescreened markets" in blk
    assert "trades fetched" not in blk and "fresh tail" not in blk and "events with" not in blk
    # h = 30 is complete and still measured; its gate lines are unchanged
    assert "## h = T_sched - 30 d" in out and "trades fetched 2; fresh print <= 7 d: 0" in out
    assert "G1 FAIL structurally" in out


def test_longdated_stage0_descriptive_horizon_measured_when_all_trades_answered(tmp_path, capsys):
    t0 = t0_sched(T_END, 90)
    fresh = {"trades": [{"timestamp": t0 - DAY_S, "price": 0.12, "asset": "Y"}]}
    cache = _long_cache_h90(tmp_path, [fresh, {"trades": []}])
    vl.stage0(cache, "", n_sim=10)
    blk = _h90_block(capsys.readouterr().out)
    assert "UNMEASURED" not in blk
    assert "trades fetched 2; fresh print <= 7 d: 1" in blk and "events with >= 1 fresh tail market: 1" in blk


# ----------------------------------------------------------------------------- live v2 sample (2026-12-04)


def test_v2_trades_ignores_end_with_condition_so_a_naive_migration_reads_no_trade():
    fx = json.loads(FIX.read_text())
    t0, yes = fx["t0"], fx["yes_token"]
    assert fx["with_end"]["params"]["end"] == t0
    # same rows with and without `end`: the filter is ignored for `condition`, every row is after t0
    assert fx["with_end"]["body"]["data"] == fx["plain"]["body"]["data"]
    assert all(r["timestamp"] > t0 for r in fx["with_end"]["body"]["data"])
    assert last_trade_before(fx["with_end"]["body"]["data"], t0, yes) is None
    # yet the market did trade before t0: the cursor walk (limit 100, 4 pages, 325 rows) reaches it
    walk = fx["cursor_walk"]
    rows = walk["rows_at_or_before_t0"]
    assert walk["pages"] == 4 and walk["rows"] == 325
    # v2 renamed `asset` to `token_id`: fed as-is, the YES print (0.10) is read as a NO print and inverted to 0.90
    assert all("asset" not in r and "token_id" in r for r in rows)
    assert last_trade_before(rows, t0, yes)["yes_px"] == pytest.approx(0.90)
    lt = last_trade_before([{**r, "asset": r["token_id"]} for r in rows], t0, yes)
    assert lt is not None and lt["t"] <= t0 and lt["age"] == 1457 and lt["yes_px"] == pytest.approx(0.10)
    assert not any(k in r for r in walk["rows_at_or_before_t0"] for k in ("proxy_wallet", "name", "pseudonym"))
