"""Long-dated tail NO (verify_pm_longdated_tail_no): a /prices-history failure or a market never asked is UNMEASURED,
never "no history quote" (item 552 of the standing-improvements card, same class as item 541 for /trades). No network."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tradedesk.analytics.pm_longdated import t0_sched

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_pm_longdated_tail_no as vl  # noqa: E402

T_END = 1_790_000_000
ERR = "ProviderError: polymarket:clob: backend_error: HTTP 503: upstream"
ERR2 = "RuntimeError: giving up on hist"
MISSING = object()


def _ok(h: int, p: float = 0.10) -> dict:
    return {"n": 1, "step": 3600, "pts": [{"t": t0_sched(T_END, h) - 600, "p": p}]}


EMPTY = {"n": 0, "step": None, "pts": []}  # a successful answer without points: a measured absence


def _cache(tmp_path: Path, spec: list[tuple[str, str, dict[int, object]]]) -> Path:
    """spec: (market_id, event_id, {h: history file content or MISSING}); h absent = not eligible at h.
    Every market with a quote gets a real empty /trades answer, so the trades guard (item 541) never fires."""
    ms = []
    for mid, eid, hist in spec:
        ms.append(
            {
                "market_id": mid,
                "event_id": eid,
                "T": T_END,
                "yes_token": "Y",
                "category": "politics",
                "eligible": {str(h): h in hist for h in vl.H_DAYS},
            }
        )
        for h, d in hist.items():
            if d is MISSING:
                continue
            qp = vl.qpath(tmp_path, mid, h)
            qp.parent.mkdir(parents=True, exist_ok=True)
            qp.write_text(json.dumps(d))
            tp = vl.tpath(tmp_path, mid, h)
            tp.parent.mkdir(parents=True, exist_ok=True)
            tp.write_text(json.dumps({"trades": []}))
    (tmp_path / "long_markets.json").write_text(json.dumps({"why": {}, "n_streamed": len(ms), "markets": ms}))
    return tmp_path


def _stop(cache: Path) -> str:
    with pytest.raises(SystemExit) as ei:
        vl.stage0(cache, "", n_sim=10)
    msg = str(ei.value)
    assert "UNMEASURED" in msg and "gates not computed" in msg and "--stage fetch" in msg
    return msg


def test_stage0_stops_on_a_history_error_file_at_the_gate_horizon(tmp_path):
    # old code: the error file counted as "fetched", coverage 0.000, the market left the prescreen, no stop
    cache = _cache(tmp_path, [("m0", "e0", {30: {"error": ERR, "pts": []}})])
    msg = _stop(cache)
    assert "answer for 0 of 1 eligible markets" in msg and "1 error files, 0 not fetched" in msg and ERR in msg


def test_stage0_stops_and_names_counts_and_the_first_error(tmp_path):
    # two errors (different texts), one market of a started event not fetched, one good market
    cache = _cache(
        tmp_path,
        [
            ("m0", "e0", {30: {"error": ERR, "pts": []}}),
            ("m1", "e1", {30: {"error": ERR2, "pts": []}}),
            ("m2", "e2", {30: _ok(30)}),
            ("m3", "e2", {30: MISSING}),
        ],
    )
    msg = _stop(cache)
    assert "answer for 1 of 4 eligible markets" in msg and "2 error files, 1 not fetched" in msg
    assert f"first error: {ERR}" in msg and ERR2 not in msg


def test_stage0_stops_on_a_partially_fetched_event(tmp_path):
    # old code: e1 was silently left out of the sample ("SAMPLE: 1 of 2") and G1 was projected x2.00 from e0 alone
    cache = _cache(
        tmp_path,
        [
            ("m0", "e0", {30: _ok(30)}),
            ("m1", "e1", {30: _ok(30)}),
            ("m2", "e1", {30: MISSING}),
        ],
    )
    msg = _stop(cache)
    assert "answer for 2 of 3 eligible markets" in msg and "0 error files, 1 not fetched" in msg


def test_stage0_keeps_a_successful_empty_answer_as_measured(tmp_path, capsys):
    cache = _cache(tmp_path, [("m0", "e0", {30: _ok(30)}), ("m1", "e1", {30: EMPTY})])
    vl.stage0(cache, "", n_sim=10)
    out = capsys.readouterr().out
    assert "history fetched 2, history quote at t0 1 -> coverage 0.500" in out
    assert "UNMEASURED" not in out and "G1 FAIL structurally" in out


def test_stage0_limit_sample_still_projects_over_unsampled_events(tmp_path, capsys):
    # --limit: events outside the sample have no files at all and are excluded, as before
    cache = _cache(tmp_path, [("m0", "e0", {30: _ok(30)}), ("m1", "e1", {30: MISSING}), ("m2", "e1", {30: MISSING})])
    vl.stage0(cache, "", n_sim=10)
    out = capsys.readouterr().out
    assert "SAMPLE: 1 of 2 events" in out and "x2.00" in out
    assert "eligible markets 1 (events 1); history fetched 1" in out and "UNMEASURED" not in out


def _h90_block(out: str) -> str:
    return out.split("## h = T_sched - 90 d", 1)[1].split("## Gates", 1)[0]


@pytest.mark.parametrize(
    ("h90", "counts"),
    [
        ([{"error": ERR, "pts": []}, _ok(90)], "1 of 2 eligible markets (1 error files, 0 not fetched"),
        ([MISSING, _ok(90)], "1 of 2 eligible markets (0 error files, 1 not fetched"),
        ([MISSING, MISSING], "0 of 2 eligible markets (0 error files, 2 not fetched"),
    ],
    ids=["error", "partial", "none-fetched"],
)
def test_stage0_descriptive_horizon_withholds_counts_on_missing_history(tmp_path, capsys, h90, counts):
    # old code ("error"): "history fetched 1, history quote at t0 1 -> coverage 0.500" and tail / event counts
    cache = _cache(tmp_path, [(f"m{i}", f"e{i}", {30: _ok(30), 90: d}) for i, d in enumerate(h90)])
    vl.stage0(cache, "", n_sim=10)
    out = capsys.readouterr().out
    blk = _h90_block(out)
    assert f"UNMEASURED: /prices-history answer for {counts}" in blk
    assert "-> coverage" not in blk and "prescreen (" not in blk and "events with" not in blk
    if h90[0] is not MISSING:
        assert ERR in blk
    # h = 30 is complete and measured; the gate lines are still printed
    assert "history fetched 2, history quote at t0 2 -> coverage 1.000" in out and "G1 FAIL structurally" in out


def test_stage0_descriptive_horizon_measured_with_an_empty_answer(tmp_path, capsys):
    cache = _cache(tmp_path, [(f"m{i}", f"e{i}", {30: _ok(30), 90: d}) for i, d in enumerate([_ok(90), EMPTY])])
    vl.stage0(cache, "", n_sim=10)
    blk = _h90_block(capsys.readouterr().out)
    assert "UNMEASURED" not in blk and "history fetched 2, history quote at t0 1 -> coverage 0.500" in blk
