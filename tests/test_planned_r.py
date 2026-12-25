import json
import math

import pytest

from tradedesk.analytics import planned_r as pr

T0 = 1_764_720_000_000  # 2025-12-03 00:00 UTC, ms
NOW = T0 + 10 * 86_400_000


def sig_row(symbol="1000PEPE/USDT:USDT", setup="S12", tf="4h", side="short", sts=T0, entry=1.0, stop=1.1, ts=None, p_entry=None, link="L1"):
    payload = {
        "signal": {"setup": setup, "side": side, "timeframe": tf, "signal_ts": sts, "entry": entry, "stop": stop},
        "proposal": {"entry": p_entry if p_entry is not None else entry, "stop": stop},
    }
    return {
        "ts": ts if ts is not None else sts + 4 * 3_600_000 + 60_000,
        "kind": "signal",
        "link_id": link,
        "symbol": symbol,
        "setup": setup,
        "payload": json.dumps(payload),
    }


def trade(
    symbol="1000PEPE/USDT:USDT",
    setup="S12",
    tf="4h",
    side="short",
    sts=T0,
    fill=1.057,
    stop=1.1,
    r=2.0,
    pnl=None,
    qty=None,
    closed=None,
    link="L1",
    status="closed",
    opened=None,
):
    return {
        "link_id": link,
        "symbol": symbol,
        "setup": setup,
        "timeframe": tf,
        "side": side,
        "signal_ts": sts,
        "entry": fill,
        "fill": fill,
        "stop": stop,
        "r_multiple": r,
        "pnl_usd": pnl,
        "qty": qty,
        "status": status,
        "opened_ts": opened if opened is not None else sts + 4 * 3_600_000 + 120_000,
        "closed_ts": closed if closed is not None else sts + 86_400_000,
    }


def test_ratio_and_planned_r_with_fees():
    # long: planned 100 -> 90 (risk 10), filled at 96 with the stop at 90 (risk 6): k = 0.6
    t = trade(symbol="BTC/USDT:USDT", setup="S39", side="long", fill=96.0, stop=90.0, r=1.9, pnl=24.0, qty=2.0, link="B")
    s = sig_row(symbol="BTC/USDT:USDT", setup="S39", side="long", entry=100.0, stop=90.0, link="B")
    (row,) = pr.rows_for([t], [s], NOW)
    assert row["matched"] and row["link_same"] and not row["approx"]
    assert row["k"] == pytest.approx(0.6)
    assert row["r_plan"] == pytest.approx(24.0 / (2.0 * (10.0 + 0.00055 * 190.0)))


def test_pepe_like_short_without_pnl_uses_r_times_k():
    # short: planned 1.0 -> 1.1 (risk 0.1), filled at 1.057 (risk 0.043): k = 0.43, R 17.87 -> about 7.68
    (row,) = pr.rows_for([trade(r=17.87)], [sig_row()], NOW)
    assert row["k"] == pytest.approx(0.43)
    assert row["approx"]
    assert row["r_plan"] == pytest.approx(17.87 * 0.43)


def test_unmatched_reasons():
    rows = pr.rows_for(
        [trade(link="a"), trade(setup="S38", link="b"), trade(sts=T0 + 1, link="c")],
        [sig_row(link="a", stop=0.9), sig_row(setup="S38", link="b")],  # 'a': stop on the wrong side of a short
        NOW,
    )
    assert [r["reason"] for r in rows] == ["bad_planned_levels", None, "no_signal_row"]
    m = pr.summary(rows)
    assert (m["n"], m["matched"], m["unmatched"]) == (3, 1, 2)
    assert m["reasons"] == {"bad_planned_levels": 1, "no_signal_row": 1}
    assert m["mean_r_all"] == pytest.approx(2.0) and m["mean_r"] == pytest.approx(2.0)


def test_conflicting_levels_take_the_last_row_before_the_fill():
    opened = T0 + 5 * 3_600_000
    rows = [sig_row(entry=1.02, ts=opened - 60_000), sig_row(entry=1.0, ts=opened + 60_000)]
    (row,) = pr.rows_for([trade(opened=opened)], rows, NOW)
    assert row["conflict"]
    assert row["k"] == pytest.approx(0.043 / 0.08)
    # equal levels repeated: not a conflict
    (row2,) = pr.rows_for([trade(opened=opened)], [sig_row(ts=opened - 60_000), sig_row(ts=opened + 60_000)], NOW)
    assert not row2["conflict"] and row2["k"] == pytest.approx(0.43)


def test_summary_quantiles_low_share_and_without_best():
    rows = [
        {
            "setup": "S3",
            "matched": True,
            "k": k,
            "r": r,
            "r_plan": r * k,
            "reason": None,
            "conflict": False,
            "link_same": True,
            "approx": False,
            "coin": "X",
            "signal_ts": T0,
            "link_id": "x",
        }
        for k, r in [(0.2, 10.0), (0.6, -1.0), (1.0, -1.0), (1.4, 0.0)]
    ]
    m = pr.summary(rows)
    assert m["k_q"][0.5] == pytest.approx(0.8)
    assert m["k_q"][0.25] == pytest.approx(0.5)
    assert m["k_low"] == 1 and m["k_low_share"] == pytest.approx(0.25)
    assert m["mean_r"] == pytest.approx(2.0)
    assert m["mean_r_wo_best"] == pytest.approx(-2.0 / 3)
    assert m["mean_r_plan"] == pytest.approx((2.0 - 0.6 - 1.0) / 4)
    assert m["mean_r_plan_wo_best"] == pytest.approx(-1.6 / 3)
    assert m["best"]["r"] == 10.0 and m["best"]["k"] == 0.2
    assert m["flag"]  # mean as is > 0, planned without the best < 0
    assert pr.mean_without_best([1.0]) is None
    assert pr.summary([])["k_q"] is None


def test_setup_order_s12_s39_first():
    assert pr.setup_order(["S3", "S39", "S14", "S12"]) == ["S12", "S39", "S14", "S3"]
    rows = pr.rows_for([trade(setup="S3", link="a"), trade(link="b")], [sig_row(setup="S3", link="a"), sig_row(link="b")], NOW)
    assert [s for s, _ in pr.by_setup(rows)] == ["S12", "S3", "усі"]


def test_rows_before_now_do_not_change_when_later_data_changes():
    base_t = [trade(link="a"), trade(setup="S38", link="b", r=-1.0)]
    base_s = [sig_row(link="a"), sig_row(setup="S38", link="b")]
    before = pr.by_setup(pr.rows_for(base_t, base_s, NOW))
    late_t = base_t + [trade(setup="S14", link="c", closed=NOW + 1), trade(setup="S38", sts=T0 + 7, link="d", status="open")]
    late_s = base_s + [sig_row(entry=5.0, ts=NOW + 1), sig_row(setup="S14", link="c", ts=NOW + 1)]  # after now: ignored
    after = pr.by_setup(pr.rows_for(late_t, late_s, NOW))
    assert after == before
    # a signal row written after now does not match a trade
    (row,) = pr.rows_for([trade()], [sig_row(ts=NOW + 1)], NOW)
    assert row["reason"] == "no_signal_row"


def test_stop_limit_through_and_reverse():
    rows = [
        sig_row(link="a", entry=1.0, stop=1.12, p_entry=1.03),  # plan 12 %, proposal 0.09/1.03 = 8.7 %: through
        sig_row(link="b", sts=T0 + 1, entry=1.0, stop=1.09, p_entry=0.98),  # plan 9 %, proposal 0.11/0.98 = 11.2 %: reverse
        sig_row(link="c", sts=T0 + 2, entry=1.0, stop=1.05),  # both 5 %
    ]
    lim = pr.stop_limit(rows, [trade(link="a")], NOW)
    assert lim["signals"] == 3
    assert [x["coin"] for x in lim["through"]] == ["1000PEPE"] and lim["through"][0]["plan"] == pytest.approx(0.12)
    assert lim["through_trades"] == 1 and lim["through_closed"] == 1
    assert len(lim["reverse"]) == 1 and lim["reverse"][0]["prop"] == pytest.approx(0.11 / 0.98)


def test_bad_payloads_and_non_closed_trades_are_skipped():
    assert pr.signal_record({"kind": "signal", "ts": 1, "payload": "{not json"}) is None
    assert pr.signal_record({"kind": "signal", "ts": 1, "payload": "[" * 100_000}) is None
    assert pr.signal_record({"kind": "sent", "ts": 1, "payload": "{}"}) is None
    nan = trade(link="n")
    nan["r_multiple"] = math.nan
    assert pr.rows_for([nan, trade(link="o", status="open")], [sig_row()], NOW) == []


def _pair():
    """PEPE-like short (k 0.43, R +17.87, no pnl/qty: R · k) and a BTC short filled at the planned entry (k 1, R -1)."""
    btc = dict(symbol="BTC/USDT:USDT", sts=T0 + 86_400_000, link="L2")
    trades = [trade(r=17.87), trade(**btc, fill=100.0, stop=110.0, r=-1.0)]
    sigs = [sig_row(), sig_row(**btc, entry=100.0, stop=110.0)]
    return trades, sigs


def test_checkpoint_note_without_best_and_in_planned_units():
    trades, sigs = _pair()
    note = pr.checkpoint_note(trades, sigs, NOW)
    # as is: (17.87 - 1) / 2 = +8.435, without the best -1.000; planned: (17.87 * 0.43 - 1) / 2 = +3.342, without -1.000
    assert "середній R як є +8.435, без найкращої угоди -1.000" in note
    assert "найкраща — 1000PEPE, сигнал 2025-12-03, +17.870R, k 0.43, у планових +7.684R" in note
    assert "зіставлено з сигналом 2 з 2: у планових одиницях +3.342, без найкращої -1.000" in note
    assert "мін 0.43, k < 0.5 — 1 (50 %)" in note  # median (0.43 + 1) / 2 sits on a rounding edge: not pinned
    assert "без pnl_usd / qty (R · k, без комісій) 2" in note
    assert "тримається на стиснутому знаменнику" in note  # as is +8.435 > 0, planned without the best -1.000 < 0
    assert note.endswith("вибірку, n, середній R і вердикт не змінено")


def test_checkpoint_note_without_exec_audit_and_empty():
    trades, _ = _pair()
    note = pr.checkpoint_note(trades, None, NOW)
    assert "без найкращої угоди -1.000" in note and "exec_audit не прочитано" in note and "зіставлено" not in note
    unmatched = pr.checkpoint_note(trades, [], NOW)  # read, but no signal row: nothing in planned units
    assert "зіставлено з сигналом 0 з 2;" in unmatched and "у планових одиницях" not in unmatched.split("зіставлено")[1]
    assert pr.checkpoint_note([], [], NOW) is None
    one = pr.checkpoint_note(trades[:1], [sig_row()], NOW)  # one trade: no mean without the best
    assert "без найкращої угоди —" in one and "без найкращої —" in one and "знаменнику" not in one


def test_checkpoint_note_ignores_signal_rows_after_now():
    trades, sigs = _pair()
    before = pr.checkpoint_note(trades, sigs, NOW)
    late = sigs + [sig_row(entry=5.0, stop=6.0, ts=NOW + 1), sig_row(symbol="ETH/USDT:USDT", ts=NOW + 1)]
    assert pr.checkpoint_note(trades, late, NOW) == before


def test_r3_keeps_the_sign_of_small_negatives():
    """Review 24.12 (S12 / S38 reconciliations), remark 2: the sign comes from the unrounded value."""
    assert pr._r3(-0.0003) == "-0.000"
    assert pr._r3(0.0003) == "+0.000"
    assert pr._r3(0.0) == "+0.000" and pr._r3(-0.0) == "+0.000"
    assert pr._r3(-1.2346) == "-1.235"
    assert pr._r3(2.6274) == "+2.627" and pr._r3(-0.2) == "-0.200" and pr._r3(None) == "—"
