"""Calls tracker: parsing calls.csv and evaluating a call on daily bars (analytics/calls.py, scripts/calls_check.py)."""

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import calls_check  # noqa: E402

from tradedesk.analytics.calls import Bar, Call, evaluate_call, parse_calls, summarize  # noqa: E402

D0 = date(2026, 10, 15)
HEADER = "id,date,source,asset,side,zone_low,zone_high,target,stop,horizon_days,symbol,note\n"


def bars(*ohlc):
    """Daily bars from the day after D0."""
    return [Bar(D0 + timedelta(days=i + 1), *x) for i, x in enumerate(ohlc)]


def call(**kw):
    base = dict(id="X", day=D0, source="S", asset="BTC", side="long", zone_low=80.0, zone_high=82.0, horizon_days=10)
    return Call(**{**base, **kw})


def test_repo_calls_file_parses_cleanly():
    text = (Path(__file__).resolve().parent.parent / "docs/calls/calls.csv").read_text(encoding="utf-8")
    calls, errors = parse_calls(text)
    assert errors == [] and len(calls) >= 20
    assert all(c.source.startswith("LIB-") for c in calls)


def test_parse_refuses_bad_rows():
    text = HEADER + "\n".join(
        [
            "# comment, ignored",
            "A,2026-10-15,S,btc,long,80,82,90,75,,,ok",
            "A,2026-10-15,S,BTC,long,80,82,,,,,duplicate",
            "B,15.10.2026,S,BTC,long,80,82,,,,,bad date",
            "C,2026-10-15,S,BTC,up,80,82,,,,,bad side",
            "D,2026-10-15,S,BTC,long,82,80,,,,,inverted zone",
            "E,2026-10-15,S,BTC,long,80,82,81,,,,target inside zone",
            "F,2026-10-15,S,BTC,short,85,86,,84,,,stop below a short zone",
            "G,2026-10-15,S,ENA,long,0.15,,,,30,,one price",
        ]
    )
    calls, errors = parse_calls(text)
    assert [c.id for c in calls] == ["A", "G"]
    assert calls[0].asset == "BTC" and calls[0].target == 90 and calls[0].horizon_days == 90
    assert calls[1].zone_low == calls[1].zone_high == 0.15 and calls[1].horizon_days == 30
    assert len(errors) == 6


def test_long_touch_entry_and_target_next_day():
    c = call(target=90.0, stop=75.0)
    r = evaluate_call(c, bars((85, 86, 81, 84), (84, 91, 83, 90), (90, 92, 89, 91)), D0 + timedelta(days=4))
    assert r.status == "target" and r.touched_on == D0 + timedelta(days=1) and r.days_to_touch == 1
    assert r.entry == 82.0  # touched from above: filled at the zone's top
    assert abs(r.result - (90 / 82 - 1)) < 1e-12
    assert abs(r.max_drawdown - (81 / 82 - 1)) < 1e-12 and abs(r.max_gain - (92 / 82 - 1)) < 1e-12
    assert abs(r.hold_return - (91 / 85 - 1)) < 1e-12


def test_target_on_touch_day_does_not_count_but_stop_does():
    r = evaluate_call(call(target=90.0), bars((85, 95, 81, 84)), D0 + timedelta(days=2))
    assert r.status == "open" and r.max_gain is None  # the high may have come before the entry
    r = evaluate_call(call(stop=79.0), bars((85, 86, 78, 84)), D0 + timedelta(days=2))
    assert r.status == "stopped" and abs(r.result - (79 / 82 - 1)) < 1e-12


def test_gap_through_zone_and_stop_gap():
    r = evaluate_call(call(stop=75.0), bars((79, 80, 78, 79), (70, 72, 69, 71)), D0 + timedelta(days=3))
    assert r.entry == 79.0  # opened below the zone: filled at the open
    assert r.status == "stopped" and abs(r.result - (70 / 79 - 1)) < 1e-12  # gapped through the stop: filled at the open


def test_long_opening_beyond_the_stop_is_a_loss_at_the_stop():
    # the price fell through the zone and the stop before the window (QG-BTC51K-1204): no entry at the open below the
    # stop; the trade counts as filled at the zone's top and stopped at the stop (-1R), never as a profit
    c = call(target=90.0, stop=75.0)
    r = evaluate_call(c, bars((70, 72, 69, 71), (71, 80, 70, 79)), D0 + timedelta(days=3))
    assert r.result < 0 and abs(r.result - (75 / 82 - 1)) < 1e-12  # the old code booked +7.1 % (70 -> 75)
    assert r.status == "stopped_before" and r.entry == 82.0
    assert r.touched_on == r.closed_on == D0 + timedelta(days=1)
    assert abs(r.max_drawdown - (69 / 82 - 1)) < 1e-12 and abs(r.max_gain - (80 / 82 - 1)) < 1e-12
    # the same after a hole in the data: the touch bar is not the first bar of the window
    r = evaluate_call(c, [Bar(D0 + timedelta(days=1), 90, 91, 89, 90), Bar(D0 + timedelta(days=3), 70, 72, 69, 71)], D0 + timedelta(days=4))
    assert r.status == "stopped_before" and r.touched_on == D0 + timedelta(days=3) and abs(r.result - (75 / 82 - 1)) < 1e-12


def test_short_opening_beyond_the_stop_is_a_loss_at_the_stop():
    c = call(side="short", zone_low=85.0, zone_high=86.0, target=80.0, stop=88.0)
    r = evaluate_call(c, bars((92, 93, 90, 91)), D0 + timedelta(days=2))
    assert r.result < 0 and abs(r.result - (1 - 88 / 85)) < 1e-12  # the old code booked +4.3 % (92 -> 88)
    assert r.status == "stopped_before" and r.entry == 85.0 and r.closed_on == D0 + timedelta(days=1)


def test_open_exactly_at_the_stop_counts_as_beyond_it():
    c = call(stop=75.0)
    r = evaluate_call(c, bars((75, 76, 74, 75)), D0 + timedelta(days=2))
    assert r.status == "stopped_before" and r.entry == 82.0 and abs(r.result - (75 / 82 - 1)) < 1e-12
    r = evaluate_call(c, bars((75.5, 76, 74, 75)), D0 + timedelta(days=2))  # just above the stop: the gap rule holds
    assert r.status == "stopped" and r.entry == 75.5 and abs(r.result - (75 / 75.5 - 1)) < 1e-12
    s = call(side="short", zone_low=85.0, zone_high=86.0, stop=88.0)
    r = evaluate_call(s, bars((88, 89, 87, 88)), D0 + timedelta(days=2))
    assert r.status == "stopped_before" and r.entry == 85.0 and abs(r.result - (1 - 88 / 85)) < 1e-12
    r = evaluate_call(s, bars((87.5, 89, 87, 88)), D0 + timedelta(days=2))
    assert r.status == "stopped" and r.entry == 87.5 and abs(r.result - (1 - 88 / 87.5)) < 1e-12


def test_open_beyond_the_stop_analogues():
    # one-price zone: the same rule, entry at that price (the old code booked +7.1 % long, +4.3 % short)
    r = evaluate_call(call(zone_low=82.0, stop=75.0), bars((70, 72, 69, 71)), D0 + timedelta(days=2))
    assert r.status == "stopped_before" and r.entry == 82.0 and abs(r.result - (75 / 82 - 1)) < 1e-12
    s = call(side="short", zone_low=85.0, zone_high=85.0, stop=88.0)
    r = evaluate_call(s, bars((92, 93, 90, 91)), D0 + timedelta(days=2))
    assert r.status == "stopped_before" and r.entry == 85.0 and abs(r.result - (1 - 88 / 85)) < 1e-12
    # no stop: nothing to pass, a gap through the zone still fills at the open
    r = evaluate_call(call(), bars((70, 72, 69, 71)), D0 + timedelta(days=2))
    assert r.status == "open" and r.entry == 70 and abs(r.result - (71 / 70 - 1)) < 1e-12
    # a stop at or inside the zone never reaches the evaluator
    rows = ["L1,2026-10-15,S,BTC,long,80,82,,81,,,", "L2,2026-10-15,S,BTC,long,80,82,,80,,,"]
    rows += ["S1,2026-10-15,S,BTC,short,85,86,,85.5,,,", "S2,2026-10-15,S,BTC,short,85,86,,86,,,"]
    calls, errors = parse_calls(HEADER + "\n".join(rows))
    assert calls == [] and len(errors) == 4


def test_both_target_and_stop_on_one_bar_is_a_stop():
    r = evaluate_call(call(target=90.0, stop=75.0), bars((85, 86, 81, 84), (84, 91, 74, 80)), D0 + timedelta(days=3))
    assert r.status == "stopped"


def test_short_mirrors_long():
    c = call(side="short", zone_low=85.0, zone_high=86.0, target=80.0, stop=88.0)
    r = evaluate_call(c, bars((84, 85.5, 83, 85), (85, 86, 79, 80)), D0 + timedelta(days=3))
    assert r.status == "target" and r.entry == 85.0 and abs(r.result - (1 - 80 / 85)) < 1e-12
    assert abs(r.hold_return - (1 - 80 / 84)) < 1e-12


def test_waiting_expired_ended_and_no_data():
    never = bars(*[(90, 91, 89, 90)] * 3)
    assert evaluate_call(call(), never, D0 + timedelta(days=4)).status == "waiting"
    assert evaluate_call(call(horizon_days=3), never, D0 + timedelta(days=4)).status == "expired"
    later = [Bar(D0 + timedelta(days=i), 90, 91, 89, 90) for i in range(3, 6)]  # after the 2-day window: ignored
    r = evaluate_call(call(horizon_days=2), bars((85, 86, 81, 84), (84, 85, 83, 83)) + later, D0 + timedelta(days=9))
    assert r.status == "ended" and r.closed_on == D0 + timedelta(days=2) and abs(r.result - (83 / 82 - 1)) < 1e-12
    assert evaluate_call(call(), [], D0 + timedelta(days=1)).status == "waiting"
    assert evaluate_call(call(), [], D0 + timedelta(days=5)).status == "no_data"


def test_summary_and_report():
    c1, c2 = call(id="A", target=90.0), call(id="B", source="T")
    r1 = evaluate_call(c1, bars((85, 86, 81, 84), (84, 91, 83, 90)), D0 + timedelta(days=3))
    r2 = evaluate_call(c2, [], D0 + timedelta(days=5))
    s = summarize([(c1, r1), (c2, r2)])
    assert s["S"]["touched"] == 1 and s["S"]["target"] == 1 and s["T"]["with_data"] == 0
    md = calls_check.render([(c1, r1, "binanceusdm:BTC/USDT:USDT"), (c2, r2, "")], ["Z: bad"], D0 + timedelta(days=5))
    assert "| A | 2026-10-15 | BTC | long | 80–82 | 90 / — | ціль ✓ |" in md
    assert "немає даних" in md and "- Z: bad" in md
    far = evaluate_call(call(id="C"), bars((300, 310, 290, 300)), D0 + timedelta(days=2))
    assert "перевірте тікер" in calls_check.render([(call(id="C"), far, "bybit:X")], [], D0 + timedelta(days=2))


def test_repo_breakout_rows_are_stop_entries():
    text = (Path(__file__).resolve().parent.parent / "docs/calls/calls.csv").read_text(encoding="utf-8")
    calls, errors = parse_calls(text)
    assert errors == []
    kind = {c.id: c.entry_type for c in calls}
    # zone = the author's level beyond the market at the time of the call (README, "Вхід на пробій"); later breakout
    # rows may join, these may not fall back to limits
    assert all(kind[i] == "stop" for i in ("QG-HYPE70-1116", "QG-NQ27K-1117", "QG-BTC73K-1112"))
    assert kind["QG-BTC51K-1204"] == "limit"  # an entry already made, zone below the market when posted
    assert set(kind.values()) <= {"limit", "stop"}


def test_entry_type_parsing_old_header_empty_stop_and_unknown():
    old = parse_calls(HEADER + "A,2026-10-15,S,BTC,long,80,82,90,75,,,no column")[0]
    assert [c.entry_type for c in old] == ["limit"]  # files without the column read as before
    head = HEADER.rstrip("\n") + ",entry_type\n"
    rows = [
        "A,2026-10-15,S,BTC,long,80,82,90,75,,,empty,",
        "B,2026-10-15,S,BTC,long,80,82,90,75,,,missing trailing field",
        "C,2026-10-15,S,BTC,long,90,90,100,85,,,breakout,stop",
        "D,2026-10-15,S,BTC,short,72,72,60,76,,,case and spaces, STOP ",
        "E,2026-10-15,S,BTC,long,90,90,,,,,explicit limit is not a value,limit",
        "F,2026-10-15,S,BTC,long,90,90,,,,,typo,breakout",
        "G,2026-10-15,S,BTC,long,90,90,,,,,hourly value,mkt",
    ]
    calls, errors = parse_calls(head + "\n".join(rows))
    assert [(c.id, c.entry_type) for c in calls] == [("A", "limit"), ("B", "limit"), ("C", "stop"), ("D", "stop")]
    assert len(errors) == 3 and all("entry_type" in e for e in errors)  # unknown values are reported, not read as limits
    assert "'breakout'" in errors[1]
    with pytest.raises(ValueError):  # a Call built in code with a typo is not evaluated as a limit either
        evaluate_call(call(entry_type="Stop"), bars((85, 86, 81, 84)), D0 + timedelta(days=2))


def test_breakout_long_fills_at_the_level_only_after_the_trigger():
    c = call(zone_low=90.0, zone_high=90.0, target=100.0, stop=85.0, entry_type="stop")
    # day 1 stays below 90 (a limit at 90 would fill at its open 86), day 2 trades up through 90, day 3 hits the target
    r = evaluate_call(c, bars((86, 88, 85.5, 87), (87, 92, 86, 91), (91, 101, 90, 100)), D0 + timedelta(days=4))
    assert r.status == "target" and r.touched_on == D0 + timedelta(days=2) and r.days_to_touch == 2
    assert r.entry == 90.0 and abs(r.result - (100 / 90 - 1)) < 1e-12
    assert abs(r.max_drawdown - (86 / 90 - 1)) < 1e-12 and abs(r.max_gain - (101 / 90 - 1)) < 1e-12
    assert abs(r.hold_return - (100 / 86 - 1)) < 1e-12  # the baseline is unchanged
    limit = evaluate_call(call(zone_low=90.0, zone_high=90.0, target=100.0, stop=85.0), bars((86, 88, 85.5, 87)), D0 + timedelta(days=2))
    assert limit.entry == 86.0  # the old reading: "touched" on day 1 at the open, without the trigger


def test_breakout_without_trigger_never_fills():
    c = call(zone_low=90.0, zone_high=90.0, stop=85.0, entry_type="stop")
    below = bars((86, 89.9, 84, 87), (87, 89, 80, 81))  # passes the stop, never reaches 90
    r = evaluate_call(c, below, D0 + timedelta(days=3))
    assert r.status == "waiting" and r.entry is None and r.result is None
    r = evaluate_call(call(zone_low=90.0, zone_high=90.0, horizon_days=2, entry_type="stop"), below, D0 + timedelta(days=3))
    assert r.status == "expired" and r.entry is None


def test_breakout_gap_through_the_level_fills_at_the_worse_open():
    c = call(zone_low=90.0, zone_high=92.0, stop=85.0, entry_type="stop")  # trigger at the zone's low edge
    r = evaluate_call(c, bars((86, 88, 85.5, 87), (93, 95, 92, 94)), D0 + timedelta(days=3))
    assert r.status == "open" and r.entry == 93.0 and r.touched_on == D0 + timedelta(days=2)
    assert abs(r.result - (94 / 93 - 1)) < 1e-12
    s = call(side="short", zone_low=70.0, zone_high=72.0, stop=76.0, entry_type="stop")
    r = evaluate_call(s, bars((74, 75, 73, 74), (69, 70, 68, 68.5)), D0 + timedelta(days=3))
    assert r.status == "open" and r.entry == 69.0 and abs(r.result - (1 - 68.5 / 69)) < 1e-12


def test_breakout_short_mirrors_long():
    s = call(side="short", zone_low=70.0, zone_high=72.0, target=60.0, stop=76.0, entry_type="stop")
    r = evaluate_call(s, bars((74, 75, 73, 74), (73.5, 74, 71, 71.5), (71, 71.5, 59, 60)), D0 + timedelta(days=4))
    assert r.status == "target" and r.entry == 72.0 and r.touched_on == D0 + timedelta(days=2)
    assert abs(r.result - (1 - 60 / 72)) < 1e-12 and abs(r.max_drawdown - (1 - 74 / 72)) < 1e-12


def test_breakout_same_bar_rules_are_worst_case():
    c = call(zone_low=90.0, zone_high=90.0, target=100.0, stop=85.0, entry_type="stop")
    # trigger and stop in one bar: the order is unknown, it is a stop at the stop price
    r = evaluate_call(c, bars((86, 91, 84, 88)), D0 + timedelta(days=2))
    assert r.status == "stopped" and r.entry == 90.0 and abs(r.result - (85 / 90 - 1)) < 1e-12
    # opened beyond the stop, then rallied through the level: no stopped_before, still a stop from the level
    r = evaluate_call(c, bars((84, 91, 83, 88)), D0 + timedelta(days=2))
    assert r.status == "stopped" and r.entry == 90.0 and abs(r.result - (85 / 90 - 1)) < 1e-12
    # gap above the level and a fall to the stop in the same bar: filled at the open, stopped at the stop
    r = evaluate_call(c, bars((93, 94, 84, 86)), D0 + timedelta(days=2))
    assert r.status == "stopped" and r.entry == 93.0 and abs(r.result - (85 / 93 - 1)) < 1e-12
    # the target on the trigger bar does not count
    r = evaluate_call(c, bars((87, 101, 86, 99)), D0 + timedelta(days=2))
    assert r.status == "open" and r.max_gain is None and abs(r.result - (99 / 90 - 1)) < 1e-12
    s = call(side="short", zone_low=70.0, zone_high=72.0, target=60.0, stop=76.0, entry_type="stop")
    r = evaluate_call(s, bars((74, 77, 71, 73)), D0 + timedelta(days=2))
    assert r.status == "stopped" and r.entry == 72.0 and abs(r.result - (1 - 76 / 72)) < 1e-12
    # short opened beyond the stop, then fell through the level: no stopped_before, a stop from the level
    r = evaluate_call(s, bars((77, 78, 71, 73)), D0 + timedelta(days=2))
    assert r.status == "stopped" and r.entry == 72.0 and abs(r.result - (1 - 76 / 72)) < 1e-12


def test_breakout_short_without_trigger_never_fills():
    s = call(side="short", zone_low=70.0, zone_high=72.0, stop=76.0, entry_type="stop")
    above = bars((74, 75, 72.1, 74), (74, 80, 73, 79))  # passes the stop, never falls to 72
    r = evaluate_call(s, above, D0 + timedelta(days=3))
    assert r.status == "waiting" and r.entry is None and r.result is None
    r = evaluate_call(s, above, D0 + timedelta(days=12))  # horizon 10 days, over
    assert r.status == "expired" and r.entry is None and r.result is None


def test_breakout_gap_at_or_beyond_the_target_is_no_trade():
    c = call(zone_low=90.0, zone_high=90.0, target=100.0, stop=85.0, entry_type="stop")
    # the case from the review: a buy stop would fill at 103, above the target; read as before it was "target" at -2.9 %
    r = evaluate_call(c, bars((103, 104, 101, 102), (102, 106, 101, 105)), D0 + timedelta(days=3))
    assert r.status == "beyond_target" and r.entry is None and r.result is None and r.max_gain is None
    assert r.touched_on == r.closed_on == D0 + timedelta(days=1) and r.days_to_touch == 1
    # opening exactly at the target is the same case; later bars do not reopen it
    r = evaluate_call(c, bars((86, 88, 85.5, 87), (100, 101, 99, 100), (100, 102, 80, 81)), D0 + timedelta(days=4))
    assert r.status == "beyond_target" and r.entry is None and r.touched_on == D0 + timedelta(days=2)
    s = call(side="short", zone_low=70.0, zone_high=72.0, target=60.0, stop=76.0, entry_type="stop")
    r = evaluate_call(s, bars((74, 75, 73, 74), (58, 59, 55, 56), (56, 57, 50, 51)), D0 + timedelta(days=4))
    assert r.status == "beyond_target" and r.entry is None and r.result is None
    assert r.touched_on == r.closed_on == D0 + timedelta(days=2)
    # just short of the target is still a trade, and the target counts from the next bar
    r = evaluate_call(s, bars((74, 75, 73, 74), (61, 62, 60.5, 61), (61, 61.5, 59, 60)), D0 + timedelta(days=4))
    assert r.status == "target" and r.entry == 61.0 and abs(r.result - (1 - 60 / 61)) < 1e-12
    pairs = [(c, evaluate_call(c, bars((103, 104, 101, 102), (102, 106, 101, 105)), D0 + timedelta(days=3)))]
    s_ = summarize(pairs)["S"]
    assert (s_["touched"], s_["target"], s_["stopped"], s_["mean_result"]) == (0, 0, 0, None)
    md = calls_check.render([(c, pairs[0][1], "binanceusdm:BTC/USDT:USDT")], [], D0 + timedelta(days=3))
    assert "| відкрився за ціллю, без входу | 2026-10-16 (1) | — | — |" in md


def test_breakout_marked_in_the_report():
    c = call(id="B", zone_low=90.0, zone_high=90.0, entry_type="stop")
    r = evaluate_call(c, bars((86, 91, 85, 90)), D0 + timedelta(days=2))
    md = calls_check.render([(c, r, "binanceusdm:BTC/USDT:USDT")], [], D0 + timedelta(days=2))
    assert "| B | 2026-10-15 | BTC | long | 90 (пробій) | — / — | у позиції |" in md


def test_summary_counts_a_stop_before_entry_as_a_touched_stop():
    c1, c2 = call(id="A", stop=75.0), call(id="B", stop=79.0)
    r1 = evaluate_call(c1, bars((70, 72, 69, 71)), D0 + timedelta(days=2))
    r2 = evaluate_call(c2, bars((85, 86, 78, 84)), D0 + timedelta(days=2))
    s = summarize([(c1, r1), (c2, r2)])["S"]
    assert s["touched"] == 2 and s["stopped"] == 2
    assert abs(s["mean_result"] - ((75 / 82 - 1) + (79 / 82 - 1)) / 2) < 1e-12
    md = calls_check.render([(c1, r1, "binanceusdm:BTC/USDT:USDT")], [], D0 + timedelta(days=2))
    assert "| стоп до входу ✗ |" in md and "| 82 | -8.5 % |" in md
