"""The owner's rules (docs/knowledge/trading-strategy.md, approved 18.10) on a planned option structure and on journal
rows shaped as scripts/{bybit,binance,hyperliquid}_import.py and journal_add write them; expectations by hand."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradedesk.analytics import rules_check as rc
from tradedesk.analytics.strategy import payoff_extremes

H = 3600.0
D = datetime(2025, 10, 10, tzinfo=UTC).timestamp()  # Friday, ISO week 2025-W41
BYBIT = '["bybit", "import", "linear"]'
BINANCE = '["binance", "import", "usdm"]'
HL = '["hyperliquid", "import", "perp"]'
BYBIT_OPT = '["bybit", "import", "option"]'


def _t(i, symbol, side, opened, closed, pnl, tags=HL, size=1.0, entry=1.0, stop=None, target=None, status="closed"):
    return {
        "id": i,
        "symbol": symbol,
        "side": side,
        "opened_ts": int(opened),
        "closed_ts": int(closed) if closed is not None else None,
        "status": status,
        "pnl": pnl,
        "size": size,
        "entry": entry,
        "stop": stop,
        "target": target,
        "tags": tags,
    }


def _by_id(checks):
    return {c["id"]: c for c in checks}


# ---------------------------------------------------------------- symbols


def test_option_expiry_and_base_asset_from_real_symbols():
    assert rc.option_expiry_ts("BTC-31OCT26-90000-C") == datetime(2026, 10, 31, 8, tzinfo=UTC).timestamp()
    assert rc.option_expiry_ts("ETH-3OCT25-4000-P-USDT") == datetime(2025, 10, 3, 8, tzinfo=UTC).timestamp()
    for bad in ("BTCUSDT", "BTC-31FOO26-1-C", "BTC-31FEB26-90000-C", None, "BTC-PERPETUAL"):
        assert rc.option_expiry_ts(bad) is None, bad
    for sym, base in (
        ("SOLUSDT", "SOL"),
        ("SOL/USDT:USDT", "SOL"),
        ("1000PEPEUSDT", "PEPE"),  # Bybit / Binance multiplier
        ("kPEPE", "PEPE"),  # Hyperliquid writes the same 1000 PEPE with a lower-case k
        ("PEPE", "PEPE"),
        ("PEPE2USDT", "PEPE2"),  # another token: not merged with PEPE
        ("KAVAUSDT", "KAVA"),  # an upper-case K is part of the ticker
        ("KPEPE", "KPEPE"),  # ...so an upper-cased HL name is left alone rather than guessed
        ("1INCHUSDT", "1INCH"),  # a real ticker starting with a digit
        ("1MBABYDOGEUSDT", "BABYDOGE"),
        ("SHIB1000USDT", "SHIB"),
        ("PUMPFUNUSDT", "PUMP"),  # Bybit's name of pump.fun's PUMP (Hyperliquid: PUMP)
        ("PUMP", "PUMP"),
        ("HYPE", "HYPE"),
        ("ETHUSDC", "ETH"),
        ("BTCUSD", "BTC"),
        ("SOL-PERP", "SOL"),
        ("xyz:TSLA", "TSLA"),  # Hyperliquid HIP-3: the asset after the dex, not the dex
    ):
        assert rc.base_asset(sym) == base, sym
    assert rc.is_hip3("xyz:TSLA") and not rc.is_hip3("SOL/USDT:USDT") and not rc.is_hip3("SOLUSDT")
    assert rc.iso_week(D) == "2025-W41" and rc.utc_day(D + 23 * H) == "2025-10-10"


# ---------------------------------------------------------------- before a trade


NOW = datetime(2026, 10, 20, 12, tzinfo=UTC).timestamp()
EXP = datetime(2026, 11, 27, 8, tzinfo=UTC).timestamp()  # 27NOV26


def _leg(kind, side, k, prem, size=0.1):
    return {"kind": kind, "side": side, "size": size, "strike": k, "entry_premium": prem}


def _strangle(side="long", size=0.1):
    return [_leg("call", side, 90000.0, 1450.0, size), _leg("put", side, 77000.0, 1460.0, size)]


def _pre(legs, **kw):
    kw.setdefault("now_ts", NOW)
    kw.setdefault("expiry_ts", EXP)
    return {c["key"]: c for c in rc.pre_trade_option(legs, **kw)}


def test_pre_trade_long_strangle_against_the_owners_one_percent():
    # 0.1 BTC of the 25Δ strangle: (1450 + 1460) * 0.1 = $291 paid, which is also the max loss; limit $100 each
    c = _pre(_strangle())
    assert c["premium"]["status"] == rc.VIOLATED and c["premium"]["value"] == pytest.approx(291.0) and c["premium"]["limit"] == 100.0
    assert c["risk"]["status"] == rc.VIOLATED and c["risk"]["value"] == pytest.approx(291.0) and c["risk"]["rule"] == 1
    assert c["days_to_expiry"]["status"] == rc.OK and c["days_to_expiry"]["value"] == pytest.approx(37 + 20 / 24)
    # 0.03 BTC: $87.30 fits both
    c = _pre(_strangle(size=0.03))
    assert (c["premium"]["status"], c["risk"]["status"]) == (rc.OK, rc.OK) and c["premium"]["value"] == pytest.approx(87.3)
    # a bigger deposit moves both limits: $291 is 1 % of $29 100
    c = _pre(_strangle(), deposit_usd=29_100.0)
    assert (c["premium"]["status"], c["risk"]["status"]) == (rc.OK, rc.OK)


def test_pre_trade_rule_8_zones_and_their_boundaries():
    legs = _strangle(size=0.01)
    zone = lambda h: _pre(legs, now_ts=EXP - h * H)["days_to_expiry"]  # noqa: E731
    # under 24 h: never, whatever the reasons; past the delivery too
    for h in (23.99, 12.0, 0.0, -1.0):
        assert (zone(h)["status"], zone(h)["zone"]) == (rc.VIOLATED, rc.ZONE_BAN), h
    # 24 h and 72 h exactly are the conditional zone; without a thesis it is violated
    for h in (24.0, 48.0, 72.0):
        assert (zone(h)["zone"], zone(h)["status"]) == (rc.ZONE_COND, rc.VIOLATED), h
    assert (zone(72.0 + 1 / 60)["zone"], zone(72.0 + 1 / 60)["status"]) == (rc.ZONE_FREE, rc.OK)
    assert zone(12.0)["limit"] == 1.0 and zone(12.0)["value"] == pytest.approx(0.5)
    # the three checks are rows of their own only in the 1-3 day zone
    assert not {"thesis", "breakeven_move", "iv_vs_rv"} & set(_pre(legs, now_ts=EXP - 12 * H))
    assert not {"thesis", "breakeven_move", "iv_vs_rv"} & set(_pre(legs, now_ts=EXP - 80 * H))
    c = _pre(legs, expiry_ts=None)["days_to_expiry"]
    assert (c["status"], c["zone"]) == (rc.UNKNOWN, None)


def _call(k=80000.0, prem=500.0, iv=0.40, size=0.1):
    return [{**_leg("call", "long", k, prem, size), "iv": iv}]


def test_pre_trade_rule_8_conditions_one_to_three_days():
    # 48 h before the delivery: T = 2/365; RV30 40 % -> 1 sigma = 0.40 * sqrt(2/365) = 2.961 % of spot
    now, sig = EXP - 48 * H, 0.40 * (2 / 365) ** 0.5
    kw = {"now_ts": now, "spot": 80000.0, "rv": 0.40, "thesis": "long: CPI, above 81k", "target": 82000.0}
    # an ATM call for $500: breakeven 80 500, 0.625 % away; IV 40 % <= 1.2 x 40 % = 48 %
    c = _pre(_call(), **kw)
    assert [c[k]["status"] for k in ("thesis", "breakeven_move", "iv_vs_rv")] == [rc.OK, rc.OK, rc.OK]
    assert c["days_to_expiry"]["status"] == rc.OK and c["days_to_expiry"]["zone"] == rc.ZONE_COND
    assert c["breakeven_move"]["value"] == pytest.approx(500 / 80000) and c["breakeven_move"]["limit"] == pytest.approx(sig)
    assert c["iv_vs_rv"]["value"] == pytest.approx(0.40) and c["iv_vs_rv"]["limit"] == pytest.approx(0.48)
    assert "RV30" in c["breakeven_move"]["detail"]
    # (a) no thesis, or a thesis without a target
    for th, tg, why in ((None, 82000.0, "no thesis"), ("  ", None, "no thesis and no target"), ("long", None, "no target")):
        a = _pre(_call(), **{**kw, "thesis": th, "target": tg})
        assert (a["thesis"]["status"], a["thesis"]["detail"], a["days_to_expiry"]["status"]) == (rc.VIOLATED, why, rc.VIOLATED)
    # (b) a far OTM call: breakeven 84 500 is 5.6 % away > 2.96 %; (c) IV 50 % > 48 %
    b = _pre(_call(k=84000.0, prem=500.0), **kw)
    assert b["breakeven_move"]["status"] == rc.VIOLATED and b["breakeven_move"]["value"] == pytest.approx(4500 / 80000)
    assert _pre(_call(iv=0.50), **kw)["iv_vs_rv"]["status"] == rc.VIOLATED
    assert _pre(_call(iv=0.48), **kw)["iv_vs_rv"]["status"] == rc.OK  # 1.2 x RV exactly is within
    # already past the breakeven at spot: no move needed
    assert _pre(_call(k=70000.0, prem=500.0), **kw)["breakeven_move"]["value"] == 0.0
    # a long strangle pays both premiums (2910 per unit): breakevens 77 000 - 2910 and 90 000 + 2910, the nearer counts
    s = _pre([{**lg, "iv": 0.4} for lg in _strangle()], **kw)
    assert s["breakeven_move"]["value"] == pytest.approx(min(80000 - 74090, 92910 - 80000) / 80000)
    # no spot / RV / IV: unknown, and a thesis alone cannot make the zone ok
    u = _pre(_strangle(), **{**kw, "rv": None})
    assert (u["breakeven_move"]["status"], u["iv_vs_rv"]["status"], u["days_to_expiry"]["status"]) == (rc.UNKNOWN, rc.UNKNOWN, rc.UNKNOWN)
    # any failed check wins over unknown ones
    assert _pre(_strangle(), **{**kw, "rv": None, "thesis": None})["days_to_expiry"]["status"] == rc.VIOLATED
    # a leg without a premium: (b) is unknown, not a move computed as if the option were free (critic, 22.10)
    p = _pre(_call(prem=None), **kw)
    assert (p["breakeven_move"]["status"], p["breakeven_move"]["detail"], p["premium"]["status"]) == (
        rc.UNKNOWN,
        "premium unknown",
        rc.UNKNOWN,
    )
    assert p["days_to_expiry"]["status"] == rc.UNKNOWN


def test_breakeven_move_shapes():
    put = [_leg("put", "long", 80000.0, 400.0, 1.0)]
    assert rc.breakeven_move(put, 80000.0) == pytest.approx(400 / 80000)
    # a bear put spread bought for more than its width never profits at expiry
    bad = [_leg("put", "long", 80000.0, 1500.0, 1.0), _leg("put", "short", 79000.0, 100.0, 1.0)]
    assert rc.breakeven_move(bad, 80000.0) is None
    assert rc.breakeven_move([], 80000.0) is None and rc.breakeven_move(put, 0.0) is None
    assert rc.buy_zone(23.9) == rc.ZONE_BAN and rc.buy_zone(24.0) == rc.buy_zone(72.0) == rc.ZONE_COND and rc.buy_zone(72.1) == rc.ZONE_FREE


def test_pre_trade_sales_and_credit_condor():
    c = _pre(_strangle("short"))
    assert c["risk"]["status"] == rc.VIOLATED and c["risk"]["value"] is None and "unbounded" in c["risk"]["detail"]
    assert c["premium"]["status"] == c["days_to_expiry"]["status"] == rc.NA
    # iron condor: credit 0.1 * (1450 + 1460 - 700 - 800) = $141; max loss = 0.1 * 5000 wing - 141 = $359
    condor = [*_strangle("short"), _leg("call", "long", 95000.0, 700.0), _leg("put", "long", 72000.0, 800.0)]
    c = _pre(condor, now_ts=EXP - 86400)
    assert c["premium"]["status"] == rc.NA and c["premium"]["value"] == pytest.approx(-141.0)
    assert c["days_to_expiry"]["status"] == rc.NA  # a sale near expiry is not "buying"
    assert c["risk"]["status"] == rc.VIOLATED and c["risk"]["value"] == pytest.approx(359.0)
    assert c["risk"]["value"] == pytest.approx(-payoff_extremes(condor)["max_loss"])


def test_pre_trade_unknown_inputs():
    c = _pre(_strangle(), deposit_usd=0.0)
    assert c["risk"]["status"] == c["premium"]["status"] == rc.UNKNOWN
    legs = _strangle()
    legs[0]["entry_premium"] = None
    assert _pre(legs)["premium"]["status"] == rc.UNKNOWN
    assert {x["status"] for x in rc.pre_trade_option([], now_ts=NOW, expiry_ts=EXP)} == {rc.NA}


# ---------------------------------------------------------------- the journal


def _day_stop_rows():
    return [
        _t(1, "ETHUSDT", "long", D + 9 * H, D + 9 * H, -50.0, BYBIT),  # Bybit: no opening time
        _t(2, "SOLUSDT", "short", D + 9.5 * H, D + 10 * H, -30.0, BINANCE),  # 2nd loss in a row: stop at 10:00
        _t(3, "DOGE", "long", D + 11 * H, D + 12 * H, 40.0),  # opened after the stop
        _t(4, "XRPUSDT", "long", D + 13 * H, D + 13 * H, -20.0, BYBIT),  # after the stop, judged on its close time
        _t(5, "BNBUSDT", "short", D + 8 * H, D + 14 * H, 10.0, BINANCE),  # opened before the stop
        _t(6, "SOLUSDT", "long", D + 25 * H, D + 26 * H, -5.0, BINANCE),  # next UTC day: a new day
    ]


def test_day_stop_after_two_losses_in_a_row():
    stops = rc.day_stops(_day_stop_rows())
    assert stops == {"2025-10-10": {"ts": D + 10 * H, "reason": "streak"}}
    c = _by_id(rc.trade_checks(_day_stop_rows(), now_ts=D + 30 * H))
    assert [i for i in c if c[i]["rules"][4] == rc.VIOLATED] == [3, 4]
    assert c[4]["approx"] is True and c[3]["approx"] is False and c[5]["rules"][4] == rc.OK


def test_day_stop_on_the_day_loss_and_its_boundary():
    # loss, win, loss: never 2 in a row, but −150 + 20 − 80 = −210 <= −$200
    rows = [
        _t(1, "SOLUSDT", "long", D + H, D + 2 * H, -150.0, BINANCE),
        _t(2, "SOLUSDT", "long", D + 3 * H, D + 4 * H, 20.0, BINANCE),
        _t(3, "SOLUSDT", "long", D + 5 * H, D + 6 * H, -80.0, BINANCE),
        _t(4, "SOLUSDT", "long", D + 7 * H, D + 8 * H, 5.0, BINANCE),
    ]
    assert rc.day_stops(rows) == {"2025-10-10": {"ts": D + 6 * H, "reason": "day_loss"}}
    exact = [_t(1, "SOLUSDT", "long", D + H, D + 2 * H, -200.0, BINANCE)]
    assert rc.day_stops(exact)["2025-10-10"]["reason"] == "day_loss"  # −2 % exactly is the stop
    assert rc.day_stops([_t(1, "SOLUSDT", "long", D + H, D + 2 * H, -199.0, BINANCE)]) == {}
    # a bigger deposit raises the bar; two losses in a row still stop the day
    assert rc.day_stops(rows, deposit_usd=20_000.0) == {}
    both = [_t(1, "A", "long", D + H, D + 2 * H, -150.0), _t(2, "B", "long", D + 3 * H, D + 4 * H, -60.0)]
    assert rc.day_stops(both)["2025-10-10"] == {"ts": D + 4 * H, "reason": "both"}


S = D + 86400  # 00:00 UTC on Sat 11.10: the end of the big-loss day 10.10 in _pause_rows, the 48 h pause starts here


def _pause_rows():
    return [
        _t(1, "SOLUSDT", "long", D + 1 * H, D + 2 * H, -120.0, BINANCE),
        _t(2, "ETHUSDT", "short", D + 3 * H, D + 4 * H, 50.0, BINANCE),
        _t(3, "BTCUSDT", "long", D + 5 * H, D + 6 * H, -130.0, BINANCE),  # the day closes −$200: −2 % exactly is big
        _t(4, "SOLUSDT", "long", S - 1, S + H, 5.0, BINANCE),  # 23:59:59 on the big-loss day: the day stop's, not the pause's
        _t(5, "ADAUSDT", "long", S, S + H, 1.0, BINANCE),  # the first second of the pause
        _t(6, "ADAUSDT", "long", S + 48 * H - 1, S + 48 * H, 1.0, BINANCE),  # its last second
        _t(7, "ADAUSDT", "long", S + 48 * H, S + 49 * H, 1.0, BINANCE),  # exactly 48 h after the start: outside
        _t(8, "XRPUSDT", "long", S + 5 * H, S + 5 * H, 2.0, BYBIT),  # Bybit, no opening time: judged on its close
    ]


def test_48h_pause_after_a_big_loss_day_and_its_boundaries():
    ps = rc.pauses(_pause_rows())
    assert ps == {"2025-10-10": {"pnl": pytest.approx(-200.0), "start": S, "end": S + 48 * H}}
    c = _by_id(rc.trade_checks(_pause_rows(), now_ts=S + 60 * H))
    assert {i: c[i]["rules"][4] for i in c} == {
        1: rc.OK,
        2: rc.OK,
        3: rc.OK,
        4: rc.VIOLATED,  # after the day stop at 06:00 (−$200), no pause yet
        5: rc.VIOLATED,
        6: rc.VIOLATED,
        7: rc.OK,
        8: rc.VIOLATED,
    }
    assert c[4]["pause"] is None and c[7]["pause"] is None
    assert c[5]["pause"] == c[6]["pause"] == {"day": "2025-10-10", "pnl": pytest.approx(-200.0), "start": S, "end": S + 48 * H}
    assert (c[5]["approx"], c[8]["approx"]) == (False, True)  # an import's pause flag is approximate, as the day stop's
    # one cent short of −2 % is no big loss: no pause, and the same trades keep rule 4
    small = [{**r, "pnl": -129.99} if r["id"] == 3 else r for r in _pause_rows()]
    assert rc.pauses(small) == {}
    assert [x["rules"][4] for x in rc.trade_checks(small, now_ts=S + 60 * H) if x["id"] in (5, 6, 8)] == [rc.OK] * 3
    # the thresholds pass through: a 24 h pause ends before trade 6; a 1 % threshold on a $20 000 deposit is $200 too
    c = _by_id(rc.trade_checks(_pause_rows(), now_ts=S + 60 * H, pause_hours=24.0))
    assert (c[5]["rules"][4], c[6]["rules"][4]) == (rc.VIOLATED, rc.OK)
    assert rc.pauses(_pause_rows(), deposit_usd=20_000.0, big_loss_pct=1.0)["2025-10-10"]["end"] == S + 48 * H
    assert rc.pauses(_pause_rows(), deposit_usd=20_000.0) == {}


def test_48h_pause_without_trades_or_losses():
    assert rc.pauses([]) == {} and rc.trade_checks([], now_ts=S) == [] and rc.weekly_violations([], now_ts=S) == []
    # only open trades: nothing realized, no pause
    opened = [_t(1, "SOL", "long", D, None, None, status="open"), _t(2, "ADA", "long", S + H, None, None, status="open")]
    assert rc.pauses(opened) == {} and all(x["pause"] is None for x in rc.trade_checks(opened, now_ts=S + 2 * H))
    # a big-loss day with no trade after it breaks nothing
    (w,) = rc.weekly_violations(_pause_rows()[:3], now_ts=S + 60 * H)
    assert (w["big_loss_days"], w["paused"], w["rules"][4]["violated"]) == (1, 0, 0)


def test_big_loss_day_counts_every_close_of_the_day_and_pauses_overlap():
    # the day stop (2 losses in a row) comes at 02:00, but a trade opened before it closes at 20:00 for −$185: the
    # day's realized P&L, −$205, makes it a big-loss day even though the stop came first
    rows = [
        _t(1, "SOL", "long", D, D + 1 * H, -10.0),
        _t(2, "SOL", "long", D + 0.5 * H, D + 2 * H, -10.0),
        _t(3, "DOGE", "long", D + 0.2 * H, D + 20 * H, -185.0),
    ]
    assert rc.day_stops(rows)["2025-10-10"] == {"ts": D + 2 * H, "reason": "streak"}
    assert rc.pauses(rows)["2025-10-10"]["pnl"] == pytest.approx(-205.0)
    # big losses on 10.10 and 11.10: the pauses overlap on 12.10, and the one that ends last is named
    rows.append(_t(4, "ADA", "long", S + 2 * H, S + 3 * H, -300.0))  # opened in the first pause, a big loss itself
    ps = rc.pauses(rows)
    assert list(ps) == ["2025-10-10", "2025-10-11"]
    assert rc.in_pause(ps, S + 36 * H)["day"] == "2025-10-11" and rc.in_pause(ps, S + 36 * H)["end"] == S + 72 * H
    assert rc.in_pause(ps, S + 12 * H)["day"] == "2025-10-10" and rc.in_pause(ps, S + 72 * H) is None
    assert rc.in_pause(ps, S - 1) is None


def test_weekly_counts_of_the_48h_pause():
    w = {x["week"]: x for x in rc.weekly_violations(_pause_rows(), now_ts=S + 60 * H)}
    # W41 (10-12.10): the big-loss day; trades 5 and 6 opened in the pause, the Bybit row 8 only on its close time;
    # trade 4 broke the day stop. W42: trade 7, opened as the pause ended
    assert (w["2025-W41"]["big_loss_days"], w["2025-W41"]["paused"], w["2025-W41"]["approx"]) == (1, 2, 1)
    assert w["2025-W41"]["rules"][4] == {"status": rc.VIOLATED, "violated": 3, "checked": 6, "unknown": 0}
    assert (w["2025-W42"]["big_loss_days"], w["2025-W42"]["paused"], w["2025-W42"]["rules"][4]["status"]) == (0, 0, rc.OK)
    # a big-loss day without a day stop (a 1 % threshold) still shows in its own week, as a stop day does
    sun = datetime(2025, 10, 12, 20, tzinfo=UTC).timestamp()
    w = rc.weekly_violations([_t(1, "SOL", "long", sun, sun + 6 * H, -150.0)], now_ts=sun + 86400, big_loss_pct=1.0)
    assert [(x["week"], x["n_trades"], x["days_stopped"], x["big_loss_days"]) for x in w] == [("2025-W42", 0, 0, 1), ("2025-W41", 1, 0, 0)]
    # a trade in the pause is not "by the rules"
    s = rc.compliance_summary(_pause_rows(), now_ts=S + 60 * H)
    assert (s["n_violated"], s["n_approx"]) == (3, 1)


def _alt_rows():
    return [
        _t(1, "SOL", "long", D, D + 10 * H, -300.0),
        _t(2, "DOGE", "long", D + 1 * H, D + 10 * H, -400.0),
        _t(3, "XRP", "long", D + 2 * H, D + 10 * H, -500.0),
        _t(4, "SOL", "long", D + 3 * H, D + 4 * H, -10.0),  # more of an alt already held: not a new long
        _t(5, "ADA", "long", D + 5 * H, D + 6 * H, -600.0),  # 4th distinct alt long
        _t(6, "ETH", "long", D + 5.5 * H, D + 6 * H, 1.0),  # a major
        _t(7, "PEPE", "short", D + 5.5 * H, D + 6 * H, 1.0),  # a short
        _t(8, "WIF", "long", D + 6.5 * H, None, None, status="open"),  # open: SOL, DOGE, XRP still held -> 4th
        _t(9, "AVAX", "long", D + 10 * H, D + 11 * H, 2.0),  # SOL, DOGE, XRP closed at 10:00; WIF still open
        _t(10, "LINKUSDT", "long", D + 12 * H, D + 12 * H, 3.0, BYBIT),  # no opening time
    ]


def test_simultaneous_alt_longs():
    c = _by_id(rc.trade_checks(_alt_rows(), now_ts=D + 20 * H))
    assert {i: c[i]["alt_longs"] for i in (1, 2, 3, 4, 5, 8, 9)} == {1: 1, 2: 2, 3: 3, 4: 3, 5: 4, 8: 4, 9: 2}
    assert [i for i in c if c[i]["rules"][2] == rc.VIOLATED] == [5, 8]
    assert c[6]["rules"][2] == c[7]["rules"][2] == rc.NA and c[10]["rules"][2] == rc.UNKNOWN and c[10]["alt_longs"] is None


def _at_now_rows():
    # three alt longs still open and a 4th opened at now_ts itself (a /trade from Telegram); an alt closed at that same
    # second is no longer held
    now = D + 6 * H
    return now, [
        _t(1, "SOL", "long", D, None, None, status="open"),
        _t(2, "DOGE", "long", D + H, None, None, status="open"),
        _t(3, "XRP", "long", D + 2 * H, None, None, status="open"),
        _t(4, "AVAX", "long", D + 3 * H, now, -1.0),
        _t(5, "ADA", "long", now, None, None, status="open"),
    ]


def test_a_trade_opened_at_now_still_sees_the_open_alt_longs():
    now, rows = _at_now_rows()
    c = _by_id(rc.trade_checks(rows, now_ts=now))
    assert (c[5]["alt_longs"], c[5]["rules"][2]) == (4, rc.VIOLATED)
    assert c[4]["alt_longs"] == 4 and c[4]["rules"][2] == rc.VIOLATED  # AVAX, opened while SOL, DOGE, XRP were open


def test_one_asset_under_venue_names_is_one_alt_long():
    # PEPE long on Hyperliquid (kPEPE) and on Bybit (1000PEPE), PUMP on both (PUMP / PUMPFUN): two alts, not four;
    # a long in PEPE2, another token, is a third. A real opening time on the Bybit-shaped rows (journal_add style).
    rows = [
        _t(1, "kPEPE", "long", D, D + 10 * H, 1.0),
        _t(2, "1000PEPEUSDT", "long", D + 1 * H, D + 10 * H, 1.0, BYBIT),
        _t(3, "PUMP", "long", D + 2 * H, D + 10 * H, 1.0),
        _t(4, "PUMPFUNUSDT", "long", D + 3 * H, D + 10 * H, 1.0, BYBIT),
        _t(5, "PEPE2USDT", "long", D + 4 * H, D + 10 * H, 1.0, BYBIT),
        _t(6, "WIFUSDT", "long", D + 5 * H, D + 10 * H, 1.0, BYBIT),  # the 4th distinct alt
    ]
    c = _by_id(rc.trade_checks(rows, now_ts=D + 20 * H))
    assert {i: c[i]["alt_longs"] for i in c} == {1: 1, 2: 1, 3: 2, 4: 2, 5: 3, 6: 4}
    assert [i for i in c if c[i]["rules"][2] == rc.VIOLATED] == [6]
    # the same trades under one name each give the same counts
    same = [dict(r, symbol=s) for r, s in zip(rows, ("PEPE", "PEPE", "PUMP", "PUMP", "PEPE2", "WIF"), strict=True)]
    assert [x["alt_longs"] for x in rc.trade_checks(same, now_ts=D + 20 * H)] == [1, 1, 2, 2, 3, 4]


def _hip3_rows():
    return [
        _t(1, "SOL", "long", D, D + 10 * H, 1.0),
        _t(2, "DOGE", "long", D + 1 * H, D + 10 * H, 1.0),
        _t(3, "xyz:TSLA", "long", D + 2 * H, D + 10 * H, 1.0),  # HIP-3 stock: not a crypto alt
        _t(4, "xyz:NVDA", "long", D + 3 * H, D + 10 * H, 1.0),  # same dex, another asset
        _t(5, "XRP", "long", D + 4 * H, D + 10 * H, 1.0),  # the 3rd crypto alt: within the rule
    ]


def test_hip3_symbols_are_left_out_of_the_alt_long_count():
    c = _by_id(rc.trade_checks(_hip3_rows(), now_ts=D + 20 * H))
    assert c[3]["rules"][2] == c[4]["rules"][2] == rc.UNKNOWN and c[3]["alt_longs"] is None and c[4]["alt_longs"] is None
    assert c[5]["alt_longs"] == 3 and c[5]["rules"][2] == rc.OK
    assert rc.weekly_violations(_hip3_rows(), now_ts=D + 20 * H)[0]["rules"][2] == {
        "status": rc.OK,
        "violated": 0,
        "checked": 3,
        "unknown": 2,
    }


INVERSE = '["bybit", "import", "inverse"]'


def _alt_notional_rows():
    # rule 3's alt-notional half: cap 2 x $10 000 = $20 000 of open alt positions, longs and shorts alike; own rows
    # ('[]', not an import), the rows without an opening time closed before the others opened
    return [
        _t(1, "SOL", "long", D, D + 10 * H, 1.0, "[]", size=100.0, entry=100.0),  # $10 000
        _t(2, "DOGE", "short", D + 1 * H, D + 10 * H, 1.0, "[]", size=40.0, entry=250.0),  # + $10 000 = exactly the cap
        _t(3, "XRP", "long", D + 2 * H, D + 3 * H, 1.0, "[]", size=1.0, entry=1.0),  # + $1 = over the cap
        _t(4, "ETH", "long", D + 2 * H, D + 3 * H, 1.0, "[]", size=10.0, entry=4000.0),  # a major: not counted
        _t(5, "xyz:TSLA", "long", D + 1 * H, D + 12 * H, 1.0, size=1000.0, entry=300.0),  # HIP-3: unknown, not counted
        _t(6, "AVAX", "long", D + 11 * H, D + 12 * H, 1.0, "[]", size=30.0, entry=30.0),  # $900 after the others closed
        _t(7, "LINKUSDT", "long", D - 2 * H, D - 2 * H, 1.0, BYBIT, size=1000.0, entry=25.0),  # no time, $25 000 alone
        _t(8, "ADAUSDT", "long", D - 1 * H, D - 1 * H, 1.0, BYBIT, size=100.0, entry=1.0),  # no time, $100
        _t(9, "BTC-17OCT25-110000-C", "long", D + 2 * H, D + 3 * H, 1.0, BYBIT_OPT, size=100.0, entry=500.0),  # option
    ]


def _alt_notional_lower_rows():
    # open alts without a notional make the sum a lower bound
    return [
        _t(1, "SOL", "long", D, None, None, "[]", size=None, status="open"),  # no size
        _t(2, "DOGE", "long", D + 1 * H, None, None, "[]", size=15000.0, entry=1.0, status="open"),  # >= $15 000: unknown
        _t(3, "WIF", "short", D + 2 * H, None, None, "[]", size=6000.0, entry=1.0, status="open"),  # >= $21 000: violated
        _t(4, "SOLUSD", "long", D - 2 * H, D - H, 1.0, INVERSE, size=50000.0, entry=150.0),  # USD contracts: unknown
        _t(5, "LTCUSDT", "long", D - 5 * H, D - 5 * H, 1.0, BYBIT, size=200.0, entry=100.0),  # no time, $20 000 = cap
    ]


def test_rule_3_alt_notional_half():
    c = _by_id(rc.trade_checks(_alt_notional_rows(), now_ts=D + 20 * H))
    assert {i: c[i]["rules"][3] for i in c} == {
        1: rc.OK,
        2: rc.OK,  # exactly at the cap is within
        3: rc.VIOLATED,
        4: rc.NA,
        5: rc.UNKNOWN,
        6: rc.OK,
        7: rc.VIOLATED,  # over the cap on its own, opening time or not
        8: rc.UNKNOWN,  # Bybit linear: no opening time
        9: rc.NA,
    }
    assert [c[i]["alt_notional"] for i in (1, 2, 3, 6)] == [pytest.approx(v) for v in (10000.0, 20000.0, 20001.0, 900.0)]
    assert c[7]["alt_notional"] is None and c[7]["notional"] == pytest.approx(25000.0) and c[9]["notional"] is None
    (w,) = rc.weekly_violations(_alt_notional_rows(), now_ts=D + 20 * H)
    assert w["rules"][3] == {"status": rc.VIOLATED, "violated": 2, "checked": 5, "unknown": 2}
    # the cap follows the deposit: on $5 000 SOL's $10 000 is the cap itself, DOGE on top breaks it
    c = _by_id(rc.trade_checks(_alt_notional_rows(), now_ts=D + 20 * H, deposit_usd=5_000.0))
    assert (c[1]["rules"][3], c[2]["rules"][3]) == (rc.OK, rc.VIOLATED)


def test_rule_3_lower_bound_and_unknown_units():
    c = _by_id(rc.trade_checks(_alt_notional_lower_rows(), now_ts=D + 20 * H))
    assert {i: c[i]["rules"][3] for i in c} == {1: rc.UNKNOWN, 2: rc.UNKNOWN, 3: rc.VIOLATED, 4: rc.UNKNOWN, 5: rc.UNKNOWN}
    assert (c[3]["alt_notional"], c[3]["alt_notional_unknown"]) == (pytest.approx(21000.0), 1)
    assert c[4]["notional"] is None and c[4]["alt_notional_unknown"] == 1  # an inverse row's size is USD, not coins


def _alt_notional_bound_rows():
    # violated only by a lower bound, ok only by an upper bound
    return [
        # 1: own $10 000 while two Bybit rows without an opening time closed after it opened: they may have been open
        _t(1, "SOL", "long", D, D + 2 * H, 1.0, "[]", size=100.0, entry=100.0),
        _t(2, "ADAUSDT", "long", D + 3 * H, D + 3 * H, 1.0, BYBIT, size=100.0, entry=1.0),  # $100, no time
        _t(3, "LINKUSDT", "long", D + 3 * H, D + 3 * H, 1.0, BYBIT, size=1000.0, entry=25.0),  # $25 000, no time
        # Binance / Hyperliquid imports: size = all opened over the trade, an upper bound
        _t(4, "SOL", "long", D + 10 * H, D + 11 * H, 1.0, HL, size=250.0, entry=100.0),  # $25 000 alone: unknown
        _t(5, "DOGE", "long", D + 12 * H, D + 16 * H, 1.0, BINANCE, size=15000.0, entry=1.0),  # <= $15 000: ok
        _t(6, "XRP", "long", D + 13 * H, D + 16 * H, 1.0, "[]", size=6000.0, entry=1.0),  # 6 000 .. 21 000: unknown
        _t(7, "WIF", "short", D + 14 * H, D + 16 * H, 1.0, "[]", size=14001.0, entry=1.0),  # exact 20 001: violated
    ]


def test_rule_3_violated_only_by_a_lower_bound_ok_only_by_an_upper_bound():
    c = _by_id(rc.trade_checks(_alt_notional_bound_rows(), now_ts=D + 20 * H))
    assert {i: c[i]["rules"][3] for i in c} == {
        1: rc.UNKNOWN,  # not ok: the rows without an opening time may have been open; not violated by LINK's $25 000
        2: rc.UNKNOWN,
        3: rc.VIOLATED,  # its own closed-P&L size is at most the position's
        4: rc.UNKNOWN,  # the upper-bound import alone over the cap is no proof
        5: rc.OK,
        6: rc.UNKNOWN,
        7: rc.VIOLATED,  # the exact rows alone break the cap, the import on top changes nothing
    }
    assert (c[1]["alt_maybe_open"], c[1]["alt_notional"]) == (2, pytest.approx(10000.0))
    assert (c[4]["alt_notional"], c[4]["alt_notional_exact"], c[4]["alt_notional_upper"]) == (pytest.approx(25000.0), 0.0, 1)
    assert (c[6]["alt_notional"], c[6]["alt_notional_exact"]) == (pytest.approx(21000.0), pytest.approx(6000.0))
    assert (c[7]["alt_notional"], c[7]["alt_notional_exact"], c[7]["alt_notional_upper"]) == (
        pytest.approx(35001.0),
        pytest.approx(20001.0),
        1,
    )
    assert c[7]["alt_maybe_open"] == 0  # the rows without a time closed before it opened


def test_rule_3_never_makes_a_trade_compliant_only_a_violation_counts():
    rows = [
        _t(1, "SOL", "long", D, D + H, 5.0, "[]", size=10.0, entry=100.0, stop=95.0, target=110.0),  # all ok
        _t(2, "DOGE", "long", D + 2 * H, D + 3 * H, 5.0, "[]", size=100.0, entry=1.0),  # no stop: 3 ok, still unknown
        _t(3, "ADA", "long", D + 4 * H, D + 6 * H, 5.0, "[]", size=None),  # no size
        _t(4, "SOL", "long", D + 5 * H, D + 6 * H, 5.0, "[]", size=10.0, entry=100.0, stop=95.0, target=110.0),
        _t(5, "SOL", "long", D + 8 * H, D + 9 * H, 5.0, "[]", size=300.0, entry=100.0, stop=99.75, target=100.5),  # $30 000
    ]
    c = _by_id(rc.trade_checks(rows, now_ts=D + 10 * H))
    assert [c[i]["rules"][3] for i in c] == [rc.OK, rc.OK, rc.UNKNOWN, rc.UNKNOWN, rc.VIOLATED]
    assert c[2]["rules"][1] == rc.UNKNOWN and c[4]["rules"][1] == c[5]["rules"][1] == c[5]["rules"][5] == rc.OK
    s = rc.compliance_summary(rows, now_ts=D + 10 * H)
    # 1 ok; 2 stays unknown despite rule 3 ok; 4 stays ok despite rule 3 unknown (half checked); 5 only breaks rule 3
    assert (s["n_ok"], s["n_unknown"], s["n_violated"], s["n_checked"]) == (2, 2, 1, 3)


def _option_rows():
    return [
        # bought 1.83 days before the 10.10 08:00 delivery, $20 premium; an import: no thesis, no target
        _t(1, "BTC-10OCT25-120000-C", "long", D - 20 * H, D + 8 * H, -20.0, BYBIT_OPT, size=0.05, entry=400.0),
        # $150 premium, 30 days to expiry
        _t(2, "ETH-31OCT25-5000-P-USDT", "long", D - 9 * 86400 + 8 * H, D + 2 * H, 30.0, BYBIT_OPT, size=1.0, entry=150.0),
        # no opening time: the days cannot be told; $50 premium is fine
        _t(3, "BTC-17OCT25-110000-P", "long", D + 3 * H, D + 3 * H, -50.0, BYBIT_OPT, size=0.1, entry=500.0),
        # exactly 3 days before delivery: still the 1-3 day zone, and no thesis
        _t(4, "BTC-17OCT25-130000-C", "long", D + 4 * 86400 + 8 * H, D + 5 * 86400, -9.0, BYBIT_OPT, size=0.1, entry=90.0),
        # a sale: rule 8 does not apply, its risk needs a stop
        _t(5, "BTC-17OCT25-100000-P", "short", D + 4 * H, D + 5 * H, 15.0, BYBIT_OPT, size=0.1, entry=300.0),
    ]


def _odte_row():
    # 0DTE: 6 h before the 17.10 delivery, $10 premium
    return _t(6, "BTC-17OCT25-108000-C", "long", D + 7 * 86400 + 2 * H, D + 7 * 86400 + 8 * H, -10.0, BYBIT_OPT, size=0.1, entry=100.0)


def test_option_buys_rule_8_and_their_premium_as_rule_1():
    c = _by_id(rc.trade_checks([*_option_rows(), _odte_row()], now_ts=D + 10 * 86400))
    assert (c[1]["late_buy"], c[1]["big_premium"], c[1]["rules"][8], c[1]["rules"][1]) == (True, False, rc.VIOLATED, rc.OK)
    assert c[1]["buy_zone"] == rc.ZONE_COND
    assert c[1]["buy_conditions"] == {"thesis": rc.VIOLATED, "breakeven_move": rc.UNKNOWN, "iv_vs_rv": rc.UNKNOWN}
    assert (c[2]["late_buy"], c[2]["big_premium"], c[2]["rules"][8], c[2]["rules"][1]) == (False, True, rc.VIOLATED, rc.VIOLATED)
    assert (c[2]["buy_zone"], c[2]["buy_conditions"]) == (rc.ZONE_FREE, None)
    assert (c[3]["late_buy"], c[3]["big_premium"], c[3]["rules"][8], c[3]["buy_zone"]) == (None, False, rc.UNKNOWN, None)
    assert c[4]["late_buy"] is True and c[4]["rules"][8] == rc.VIOLATED and c[4]["buy_zone"] == rc.ZONE_COND
    assert c[5]["rules"][8] == rc.NA and c[5]["rules"][1] == rc.UNKNOWN and c[5]["buy_zone"] is None
    assert (c[6]["buy_zone"], c[6]["late_buy"], c[6]["rules"][8], c[6]["buy_conditions"]) == (rc.ZONE_BAN, True, rc.VIOLATED, None)
    assert all(c[i]["rules"][2] == rc.NA and c[i]["rules"][5] == rc.NA for i in c)


def test_journal_rule_8_one_to_three_days_with_a_thesis():
    # journal_add with a thesis and a target, 48 h before the delivery: (a) holds, but the journal has no spot or IV at
    # the opening, so (b) and (c) cannot be told: unknown, not ok
    own = _t(
        1, "BTC-17OCT25-110000-C", "long", D + 5 * 86400 + 8 * H, D + 6 * 86400, 5.0, '["option"]', size=0.1, entry=500.0, target=115000.0
    )
    row = {**own, "thesis": "CPI on 16.10: a move up past 112k"}
    (c,) = rc.trade_checks([row], now_ts=D + 10 * 86400)
    assert c["buy_conditions"] == {"thesis": rc.OK, "breakeven_move": rc.UNKNOWN, "iv_vs_rv": rc.UNKNOWN}
    assert (c["late_buy"], c["rules"][8]) == (None, rc.UNKNOWN)
    # without the target, or an import's placeholder thesis, (a) fails
    (c,) = rc.trade_checks([{**row, "target": None}], now_ts=D + 10 * 86400)
    assert (c["late_buy"], c["rules"][8]) == (True, rc.VIOLATED)
    imp = {**row, "tags": BYBIT_OPT, "thesis": "імпорт з Bybit: теза не записана"}
    (c,) = rc.trade_checks([imp], now_ts=D + 10 * 86400)
    assert c["buy_conditions"]["thesis"] == rc.VIOLATED and c["rules"][8] == rc.VIOLATED
    # a thesis the owner wrote later on the imported row counts: only the importer's placeholder is dropped (critic, 22.10)
    (c,) = rc.trade_checks([{**imp, "thesis": "CPI on 16.10: a move up past 112k"}], now_ts=D + 10 * 86400)
    assert c["buy_conditions"]["thesis"] == rc.OK and c["rules"][8] == rc.UNKNOWN
    # the placeholder text on a row the importer did not write is the owner's own text
    (c,) = rc.trade_checks([{**imp, "tags": '["option"]'}], now_ts=D + 10 * 86400)
    assert c["buy_conditions"]["thesis"] == rc.OK


def test_owner_thesis_drops_only_the_import_placeholder():
    importer = Path(__file__).resolve().parents[1] / "scripts" / "bybit_import.py"
    assert f': {rc.IMPORT_THESIS_PLACEHOLDER}"' in importer.read_text(encoding="utf-8")  # the text the importer writes
    assert rc.owner_thesis("імпорт з Bybit: теза не записана", ["bybit", "import", "option"]) is None
    assert rc.owner_thesis("CPI: up past 112k", ["bybit", "import", "option"]) == "CPI: up past 112k"
    assert rc.owner_thesis("імпорт з Bybit: теза не записана", ["option"]) == "імпорт з Bybit: теза не записана"
    assert rc.owner_thesis(None, ["bybit", "import"]) is None


def test_stop_and_target_from_journal_add():
    rows = [
        _t(1, "BTCUSDT", "long", D, D + H, 20.0, '["setup:breakout"]', size=0.01, entry=80000.0, stop=79000.0, target=82000.0),
        _t(2, "BTCUSDT", "long", D + 2 * H, D + 3 * H, 50.0, "[]", size=0.2, entry=80000.0, stop=79000.0, target=81000.0),
        _t(3, "ETHUSDT", "short", D + 4 * H, D + 5 * H, 5.0, "[]", size=1.0, entry=4000.0, stop=4050.0),
        _t(4, "ETHUSDT", "short", D + 6 * H, D + 7 * H, 5.0, BYBIT),
    ]
    c = _by_id(rc.trade_checks(rows, now_ts=D + 10 * H))
    assert (c[1]["rules"][1], c[1]["rules"][5]) == (rc.OK, rc.OK)  # risk $10, R:R 2.0 exactly
    assert (c[2]["rules"][1], c[2]["rules"][5]) == (rc.VIOLATED, rc.VIOLATED)  # risk $200, R:R 1
    assert (c[3]["rules"][1], c[3]["rules"][5]) == (rc.OK, rc.UNKNOWN)  # risk $50, no target
    assert (c[4]["rules"][1], c[4]["rules"][5]) == (rc.UNKNOWN, rc.UNKNOWN)  # an import: no stop


def _wrong_side_rows():
    # journal_add rows, entry 100, size 10: a long needs stop < entry < target, a short target < entry < stop
    def t(i, side, stop, target):
        return _t(i, "BTCUSDT", side, D + i * H, D + i * H + 1800, 5.0, "[]", size=10.0, entry=100.0, stop=stop, target=target)

    return [
        t(1, "long", 95.0, 110.0),  # risk $50, R:R 2
        t(2, "long", 95.0, 90.0),  # target below the entry: |90 - 100| / |100 - 95| = 2 would pass by abs()
        t(3, "long", 105.0, 110.0),  # stop above the entry: "risk" $50 and R:R 2 by abs()
        t(4, "short", 105.0, 90.0),  # risk $50, R:R 2
        t(5, "short", 95.0, 110.0),  # both on the wrong side
        t(6, "long", 100.0, 110.0),  # break-even stop: risk 0 by abs(), R:R undefined
        t(7, "short", 105.0, 100.0),  # target at the entry: R:R 0
    ]


def test_rules_1_and_5_check_the_side_of_stop_and_target():
    c = _by_id(rc.trade_checks(_wrong_side_rows(), now_ts=D + 10 * H))
    got = {i: (c[i]["rules"][1], c[i]["rules"][5], c[i]["wrong_side"]) for i in c}
    assert got == {
        1: (rc.OK, rc.OK, None),
        2: (rc.OK, rc.UNKNOWN, "target below the entry of a long"),  # the stop is fine: rule 1 still holds
        3: (rc.UNKNOWN, rc.UNKNOWN, "stop above the entry of a long"),
        4: (rc.OK, rc.OK, None),
        5: (rc.UNKNOWN, rc.UNKNOWN, "stop below the entry of a short; target above the entry of a short"),
        6: (rc.UNKNOWN, rc.UNKNOWN, "stop at the entry (break-even): the risk at the opening is not recorded"),
        7: (rc.OK, rc.UNKNOWN, "target at the entry"),
    }
    # wrong-side rows are not compliant: only the two correct trades count as ok
    s = rc.compliance_summary(_wrong_side_rows(), now_ts=D + 10 * H)
    assert (s["n_ok"], s["n_violated"], s["n_unknown"]) == (2, 0, 5)
    (w,) = rc.weekly_violations(_wrong_side_rows(), now_ts=D + 10 * H)
    assert w["rules"][5] == {"status": rc.OK, "violated": 0, "checked": 2, "unknown": 5}
    assert w["rules"][1] == {"status": rc.OK, "violated": 0, "checked": 4, "unknown": 3}
    # a correct row still gets its R:R judged: a short's target 95 is 1x the stop distance
    (bad,) = rc.trade_checks(
        [_t(1, "BTCUSDT", "short", D, D + H, 1.0, "[]", size=10.0, entry=100.0, stop=105.0, target=95.0)], now_ts=D + 2 * H
    )
    assert (bad["rules"][5], bad["wrong_side"]) == (rc.VIOLATED, None)


def test_wrong_side_helper_edges():
    assert rc.wrong_side("long", 100.0, 99.99, 100.01) is None and rc.wrong_side("short", 100.0, 100.01, 99.99) is None
    assert rc.wrong_side("long", 100.0, None, None) is None and rc.wrong_side("long", None, 105.0, 90.0) is None
    assert rc.wrong_side(None, 100.0, 105.0, 90.0) is None  # no direction: nothing to judge
    assert rc.wrong_side("short", 100.0, 100.0, None) == "stop at the entry (break-even): the risk at the opening is not recorded"
    assert rc.wrong_side("long", 100.0, None, 99.0) == "target below the entry of a long"
    # options: stop / target are on the underlying, entry is the premium; rule 5 does not apply, rule 1 is the premium
    opt = _t(1, "BTC-17OCT25-110000-C", "long", D, D + H, 1.0, '["option"]', size=0.1, entry=500.0, stop=100000.0, target=120000.0)
    (c,) = rc.trade_checks([opt], now_ts=D + 2 * H)
    assert (c["rules"][1], c["rules"][5], c["wrong_side"]) == (rc.OK, rc.NA, None)


def test_open_risk_sums_rule_1_risk_of_the_open_trades():
    btc = _t(1, "BTCUSDT", "long", D, None, None, "[]", size=0.05, entry=84000.0, stop=82000.0, status="open")  # $100
    opt = _t(2, "BTC-17OCT25-110000-C", "long", D, None, None, '["option"]', size=0.1, entry=800.0, status="open")  # $80
    done = _t(3, "SOLUSDT", "long", D, D + H, -50.0, "[]", size=10.0, entry=200.0, stop=180.0)  # closed: not open risk
    r = rc.open_risk([btc, opt, done])
    assert r == {"status": rc.OK, "total": pytest.approx(180.0), "limit": 300.0, "n_open": 2, "n_unknown": 0, "expired": []}
    # an open import without a stop: its risk cannot be told, so the total is a floor
    imp = _t(4, "SOLUSDT", "long", D, None, None, BYBIT, status="open")
    r = rc.open_risk([btc, opt, done, imp])
    assert (r["status"], r["n_open"], r["n_unknown"]) == (rc.UNKNOWN, 3, 1)
    # the known part alone over $300 is a violation whatever the unknown rows hold; exactly $300 is within the rule
    big = _t(5, "ETHUSDT", "short", D, None, None, "[]", size=1.0, entry=4000.0, stop=4150.0, status="open")  # $150
    assert rc.open_risk([btc, opt, imp, big])["status"] == rc.VIOLATED
    edge = _t(6, "ETHUSDT", "short", D, None, None, "[]", size=1.0, entry=4000.0, stop=4120.0, status="open")  # $120
    assert rc.open_risk([btc, opt, edge]) == {
        "status": rc.OK,
        "total": pytest.approx(300.0),
        "limit": 300.0,
        "n_open": 3,
        "n_unknown": 0,
        "expired": [],
    }
    assert rc.open_risk([done])["status"] == rc.NA and rc.open_risk([btc], deposit_usd=2_000.0)["status"] == rc.VIOLATED
    # a stop at or past the entry is no measure of the risk: unknown, not $0 or the distance into profit
    for stop in (84000.0, 86000.0):
        r = rc.open_risk([btc, {**btc, "id": 7, "stop": stop}])
        assert (r["status"], r["total"], r["n_unknown"]) == (rc.UNKNOWN, pytest.approx(100.0), 1)


def test_open_risk_leaves_out_options_past_their_expiry():
    # 28.11.2026: options still 'open' in the journal after delivery carried ~$948 into rule 2 (BACKLOG, rule 2)
    now = datetime(2026, 11, 28, 12, tzinfo=UTC).timestamp()
    btc = _t(1, "BTCUSDT", "long", D, None, None, "[]", size=0.05, entry=84000.0, stop=82000.0, status="open")  # $100
    old = _t(422, "BTC-30OCT26-110000-C", "long", D, None, None, BYBIT_OPT, size=0.1, entry=2500.0, status="open")  # $250
    old_sold = _t(419, "ETH-13NOV26-4000-P-USDT", "short", D, None, None, BYBIT_OPT, size=1.0, entry=90.0, status="open")
    live = _t(5, "BTC-26DEC26-120000-C", "long", D, None, None, BYBIT_OPT, size=0.1, entry=800.0, status="open")  # $80
    nodate = _t(6, "BTC-CALL-WEEKLY", "long", D, None, None, '["option"]', size=0.1, entry=500.0, status="open")  # $50
    r = rc.open_risk([btc, old, old_sold, live, nodate], now_ts=now)
    assert (r["status"], r["total"], r["n_open"], r["n_unknown"]) == (rc.OK, pytest.approx(230.0), 3, 0)
    assert r["expired"] == [{"id": 422, "symbol": "BTC-30OCT26-110000-C"}, {"id": 419, "symbol": "ETH-13NOV26-4000-P-USDT"}]
    # $430 with the stale premium, $180 without it: the expiry decides rule 2
    assert rc.open_risk([btc, old, live])["status"] == rc.VIOLATED and rc.open_risk([btc, old, live], now_ts=now)["status"] == rc.OK
    # now_ts unset: nothing counts as expired, the stale premium is in the sum and the sold one is unknown
    r = rc.open_risk([btc, old, old_sold, live, nodate])
    assert (r["status"], r["total"], r["n_open"], r["n_unknown"], r["expired"]) == (rc.VIOLATED, pytest.approx(480.0), 5, 1, [])
    # delivery is 08:00 UTC: at that second the option is still open, a second later it is expired
    exp = rc.option_expiry_ts("BTC-30OCT26-110000-C")
    assert rc.open_risk([old], now_ts=exp)["n_open"] == 1 and rc.open_risk([old], now_ts=exp + 1)["expired"][0]["id"] == 422
    only = rc.open_risk([old], now_ts=now)
    assert (only["status"], only["n_open"], only["total"]) == (rc.NA, 0, 0)


def test_weekly_violations_newest_first_with_counts():
    rows = _day_stop_rows() + [
        {**r, "id": 100 + r["id"], "opened_ts": r["opened_ts"] + 7 * 86400, "closed_ts": r["closed_ts"] and r["closed_ts"] + 7 * 86400}
        for r in _alt_rows()
    ]
    rows += [{"id": 999, "symbol": "X", "side": "long", "opened_ts": int(D), "status": "cancelled", "tags": "[]"}]  # skipped
    w = rc.weekly_violations(rows, now_ts=D + 8 * 86400 + 20 * H)
    assert [x["week"] for x in w] == ["2025-W42", "2025-W41"]
    new, old = w
    # 2025-W41: the day-stop rows; DOGE (+40) opened after the stop; Bybit XRP (−20) only on its close time: kept
    # apart from the exact count, in rule 4 and in the totals
    assert old["n_trades"] == 6 and old["days_stopped"] == 1 and old["approx"] == 1
    assert old["rules"][4] == {"status": rc.VIOLATED, "violated": 1, "checked": 5, "unknown": 0}
    assert old["n_violating"] == 1 and old["pnl_violating"] == pytest.approx(40.0)
    assert old["n_violating_approx"] == 1 and old["pnl_violating_approx"] == pytest.approx(-20.0)
    assert old["rules"][8]["status"] == rc.NA and old["rules"][5]["status"] == rc.UNKNOWN
    # 2025-W42: the alt longs, shifted a week (as 10.10.2025: they fall together). ADA (−600) and the open WIF broke
    # rule 2; SOL −10 then ADA −600 at 06:00 stop the day ('both'), so WIF and AVAX (+2) broke rule 4 as well, and
    # Bybit LINK (+3) only on its close time
    assert new["rules"][2] == {"status": rc.VIOLATED, "violated": 2, "checked": 7, "unknown": 1}
    assert new["rules"][4] == {"status": rc.VIOLATED, "violated": 2, "checked": 9, "unknown": 0}
    assert new["days_stopped"] == 1 and new["approx"] == 1 and new["max_alt_longs"] == 4
    assert new["n_violating"] == 3 and new["pnl_violating"] == pytest.approx(-598.0)
    assert new["n_violating_approx"] == 1 and new["pnl_violating_approx"] == pytest.approx(3.0)
    assert new["late_buys"] == new["big_premiums"] == 0
    assert rc.weekly_violations([], now_ts=D) == []


def test_approximate_day_stop_alone_is_not_an_exact_violation():
    rows = [
        _t(1, "SOLUSDT", "long", D + 1 * H, D + 2 * H, -60.0, BINANCE),
        _t(2, "SOLUSDT", "long", D + 3 * H, D + 4 * H, -60.0, BINANCE),  # 2 losses in a row: stop at 04:00
        _t(3, "ADAUSDT", "long", D + 5 * H, D + 5 * H, -30.0, BYBIT),  # Bybit, closed after the stop: approximate only
        # Bybit option bought after the stop with a $300 premium: rule 8 is exact, so the trade counts as exact
        _t(4, "BTC-31OCT25-120000-C", "long", D + 6 * H, D + 6 * H, -300.0, BYBIT_OPT, size=0.1, entry=3000.0),
    ]
    c = _by_id(rc.trade_checks(rows, now_ts=D + 20 * H))
    assert c[3]["approx"] and c[3]["rules"][4] == rc.VIOLATED and c[4]["approx"] and c[4]["big_premium"]
    (w,) = rc.weekly_violations(rows, now_ts=D + 20 * H)
    assert w["rules"][4] == {"status": rc.OK, "violated": 0, "checked": 2, "unknown": 0} and w["approx"] == 2
    assert (w["n_violating"], w["n_violating_approx"]) == (1, 1)
    assert w["pnl_violating"] == pytest.approx(-300.0) and w["pnl_violating_approx"] == pytest.approx(-30.0)
    # no approximate trade: the approximate P&L is None, not 0
    (w,) = rc.weekly_violations(rows[:2], now_ts=D + 20 * H)
    assert (w["n_violating"], w["n_violating_approx"], w["pnl_violating"], w["pnl_violating_approx"]) == (0, 0, None, None)


def test_compliance_summary_counts_unknown_and_approximate_apart():
    rows = [
        _t(1, "BTCUSDT", "long", D, D + H, 20.0, '["setup:breakout"]', size=0.01, entry=80000.0, stop=79000.0, target=82000.0),
        _t(2, "BTCUSDT", "long", D + 2 * H, D + 3 * H, 50.0, "[]", size=0.2, entry=80000.0, stop=79000.0, target=81000.0),
        _t(3, "ETHUSDT", "short", D + 4 * H, D + 5 * H, 5.0, "[]", size=1.0, entry=4000.0, stop=4050.0),
        _t(4, "ETHUSDT", "short", D + 6 * H, D + 7 * H, 5.0, BYBIT),
    ]
    # 1: every rule that applies held (risk $10, R:R 2); 2: risk $200 and R:R 1; 3: no target (rule 5 unknown);
    # 4: an import without a stop (rules 1 and 5 unknown): unknown is not compliant and stays out of the share
    s = rc.compliance_summary(rows, now_ts=D + 10 * H)
    assert s == {
        "n_trades": 4,
        "n_checked": 2,
        "n_ok": 1,
        "n_violated": 1,
        "n_unknown": 2,
        "n_approx": 0,
        "share_ok": 0.5,
        "enough": False,
    }
    # thresholds pass through to trade_checks: on $20 000 trade 2 risks 1 % exactly, but R:R 1 still breaks rule 5
    s = rc.compliance_summary(rows, now_ts=D + 10 * H, deposit_usd=20_000.0, min_checked=2)
    assert (s["n_ok"], s["n_violated"], s["enough"]) == (1, 1, True)
    # the approximate rule 4 alone is neither ok nor an exact violation; the $300 option (rule 8) is exact
    approx = [
        _t(1, "SOLUSDT", "long", D + 1 * H, D + 2 * H, -60.0, BINANCE),
        _t(2, "SOLUSDT", "long", D + 3 * H, D + 4 * H, -60.0, BINANCE),
        _t(3, "ADAUSDT", "long", D + 5 * H, D + 5 * H, -30.0, BYBIT),
        _t(4, "BTC-31OCT25-120000-C", "long", D + 6 * H, D + 6 * H, -300.0, BYBIT_OPT, size=0.1, entry=3000.0),
    ]
    s = rc.compliance_summary(approx, now_ts=D + 20 * H)
    assert (s["n_checked"], s["n_ok"], s["n_violated"], s["n_unknown"], s["n_approx"], s["share_ok"]) == (1, 0, 1, 2, 1, 0.0)
    # the classes add up to the trades; nothing checked gives no share, not 0 %
    assert s["n_ok"] + s["n_violated"] + s["n_unknown"] + s["n_approx"] == s["n_trades"] == 4
    assert rc.compliance_summary(rows[3:], now_ts=D + 10 * H)["share_ok"] is None
    assert rc.compliance_summary([], now_ts=D) == {
        "n_trades": 0,
        "n_checked": 0,
        "n_ok": 0,
        "n_violated": 0,
        "n_unknown": 0,
        "n_approx": 0,
        "share_ok": None,
        "enough": False,
    }


def test_weekly_option_counts_and_a_stop_week_without_openings():
    w = {x["week"]: x for x in rc.weekly_violations([*_option_rows(), _odte_row()], now_ts=D + 10 * 86400)}
    assert w["2025-W41"]["late_buys"] == 1 and w["2025-W41"]["big_premiums"] == 0
    assert (w["2025-W41"]["buys_under_24h"], w["2025-W41"]["buys_cond_failed"]) == (0, 1)
    assert w["2025-W41"]["rules"][8] == {"status": rc.VIOLATED, "violated": 1, "checked": 1, "unknown": 1}
    assert w["2025-W40"]["big_premiums"] == 1 and w["2025-W42"]["late_buys"] == 2
    assert (w["2025-W42"]["buys_under_24h"], w["2025-W42"]["buys_cond_failed"]) == (1, 1)
    # a trade opened on Sunday closes on Monday with a −$250 loss: the stop day is in the next week, with no openings
    sun = datetime(2025, 10, 12, 20, tzinfo=UTC).timestamp()
    w = rc.weekly_violations([_t(1, "SOL", "long", sun, sun + 6 * H, -250.0)], now_ts=sun + 86400)
    assert [(x["week"], x["n_trades"], x["days_stopped"]) for x in w] == [("2025-W42", 0, 1), ("2025-W41", 1, 0)]
    assert all(r["status"] == rc.NA for r in w[0]["rules"].values())


def test_an_option_row_without_a_dated_symbol_may_give_its_expiry():
    # a planned purchase from /check: the underlying, tag 'option', the delivery as expiry_ts
    def row(tags, h):
        return {**_t("p", "BTC", "long", D, None, None, tags=tags, size=1.0, entry=80.0, status="open"), "expiry_ts": D + h * H}

    zones = {h: _by_id(rc.trade_checks([row(["option"], h)], now_ts=D))["p"] for h in (12, 36, 100)}
    assert [zones[h]["buy_zone"] for h in (12, 36, 100)] == [rc.ZONE_BAN, rc.ZONE_COND, rc.ZONE_FREE]
    assert [zones[h]["rules"][8] for h in (12, 36, 100)] == [rc.VIOLATED, rc.VIOLATED, rc.OK]  # 36 h: no thesis
    # without the 'option' tag the field means nothing: a linear BTC row, as a journal row with such a key would be
    lin = _by_id(rc.trade_checks([row([], 12)], now_ts=D))["p"]
    assert lin["buy_zone"] is None and lin["rules"][8] == rc.NA


# ---------------------------------------------------------------- rules 6 and 7, before a trade only


def _new(symbol, side, entry, thesis=None, tags=None):
    """A planned row as analytics.check_command.as_journal_row gives it (id 'check', open at D)."""
    return {**_t("check", symbol, side, D, None, None, tags=tags or [], entry=entry, status="open"), "thesis": thesis}


def test_rule_6_applies_to_an_alt_long_only_and_never_has_a_status():
    assert rc.alt_long_reason(_new("SOLUSDT", "long", 180.0)) == {"applies": True, "thesis": False}
    assert rc.alt_long_reason(_new("kPEPE", "long", 0.01, thesis="листинг на Binance"))["thesis"] is True
    assert rc.alt_long_reason(_new("SOL", "long", 180.0, thesis="   "))["thesis"] is False  # blank is no thesis
    # an import's placeholder is no thesis (owner_thesis)
    assert rc.alt_long_reason(_new("SOL", "long", 1.0, thesis="імпорт з Bybit: теза не записана", tags=["import"]))["thesis"] is False
    for sym, side, tags in (
        ("SOL", "short", []),
        ("BTCUSDT", "long", []),
        ("ETH", "long", []),
        ("xyz:TSLA", "long", []),  # HIP-3: not a crypto alt, as in rules 2 and 3
        ("SOL-27NOV26-200-C", "long", []),
        ("SOL", "long", ["option"]),
    ):
        assert rc.alt_long_reason(_new(sym, side, 1.0, tags=tags))["applies"] is False, sym
    assert set(rc.alt_long_reason(_new("SOL", "long", 1.0))) == {"applies", "thesis"}  # no status: never a pass


def test_rule_7_averaging_half_long_and_short():
    sol = _t(1, "SOLUSDT", "long", D - 5 * H, None, None, tags=BYBIT, entry=185.0, status="open")
    # a long: a new entry below the open one adds to a losing position; at or above it is not averaging a loser
    a = rc.averaging_check([sol], _new("SOL", "long", 180.0))
    assert a["status"] == rc.VIOLATED and a["worse"] == [{"id": 1, "symbol": "SOLUSDT", "entry": 185.0}] and a["better"] == []
    assert rc.averaging_check([sol], _new("SOL/USDT:USDT", "long", 185.0))["status"] == rc.OK  # the same price: not worse
    assert rc.averaging_check([sol], _new("SOL", "long", 190.0))["status"] == rc.OK
    # a short: mirrored
    short = {**sol, "side": "short"}
    assert rc.averaging_check([short], _new("SOL", "short", 190.0))["status"] == rc.VIOLATED
    assert rc.averaging_check([short], _new("SOL", "short", 180.0))["status"] == rc.OK
    # one worse among several is enough; better ones are listed apart
    two = [sol, {**sol, "id": 2, "entry": 170.0}]
    a = rc.averaging_check(two, _new("SOL", "long", 180.0))
    assert a["status"] == rc.VIOLATED and [x["id"] for x in a["worse"]] == [1] and [x["id"] for x in a["better"]] == [2]


def test_rule_7_applies_only_to_open_linear_rows_on_the_same_asset_and_side():
    sol = _t(1, "SOLUSDT", "long", D - 5 * H, None, None, tags=BYBIT, entry=185.0, status="open")
    new = _new("SOL", "long", 180.0)
    others = [
        {**sol, "status": "closed", "closed_ts": int(D - H), "pnl": -5.0},  # closed: no position to average into
        {**sol, "side": "short"},  # the other side: not averaging
        {**sol, "symbol": "AVAXUSDT"},  # another asset
        {**sol, "symbol": "SOL-27NOV26-200-C", "tags": '["telegram", "option"]'},  # an option
        {**sol, "symbol": "xyz:SOL"},  # a HIP-3 symbol is not the crypto asset
        {**sol, "status": "cancelled"},
    ]
    assert rc.averaging_check(others, new) == {"status": rc.NA, "worse": [], "better": [], "unknown": []}
    # 1000PEPE on a CEX and kPEPE on Hyperliquid are one asset (base_asset)
    pepe = _t(2, "1000PEPEUSDT", "long", D - H, None, None, entry=0.012, status="open")
    assert rc.averaging_check([pepe], _new("kPEPE", "long", 0.011))["status"] == rc.VIOLATED
    # the new row itself, if passed, is not compared with itself
    assert rc.averaging_check([{**sol, "id": "check", "entry": 190.0}], new)["status"] == rc.NA
    # an option or a row without a side: rule 7 is not checked here
    assert rc.averaging_check([sol], _new("SOL-27NOV26-200-C", "long", 5.0))["status"] == rc.NA
    assert rc.averaging_check([sol], _new("SOL", None, 180.0))["status"] == rc.NA


def test_rule_7_unknown_is_never_ok():
    sol = _t(1, "SOLUSDT", "long", D - 5 * H, None, None, tags=BYBIT, entry=185.0, status="open")
    no_entry = {**sol, "id": 2, "entry": None}
    # an open row without an entry cannot be compared: unknown, unless another proves a violation
    assert rc.averaging_check([no_entry], _new("SOL", "long", 190.0))["status"] == rc.UNKNOWN
    assert rc.averaging_check([no_entry, {**sol, "entry": 170.0}], _new("SOL", "long", 190.0))["status"] == rc.UNKNOWN
    assert rc.averaging_check([no_entry, sol], _new("SOL", "long", 180.0))["status"] == rc.VIOLATED
    # the journal not read: unknown for a linear trade, still na for an option
    assert rc.averaging_check(None, _new("SOL", "long", 180.0))["status"] == rc.UNKNOWN
    assert rc.averaging_check(None, _new("SOL-27NOV26-200-C", "long", 5.0))["status"] == rc.NA


def test_rules_6_and_7_stay_out_of_the_journal_checks():
    # the weekly report and the compliance tile count rules 1, 2, 3, 4, 5 and 8 only
    assert rc.RULES == (1, 2, 3, 4, 5, 8)
    rows = [
        _t(1, "SOLUSDT", "long", D - 5 * H, None, None, entry=185.0, status="open"),
        _t(2, "SOLUSDT", "long", D - H, None, None, entry=180.0, status="open"),  # an add below the first: averaging
    ]
    assert all(set(c["rules"]) == set(rc.RULES) for c in rc.trade_checks(rows, now_ts=D))


# ---------------------------------------------------------------- rules 6 and 7 on the journal, apart from RULES

TG = '["telegram"]'  # a /trade row: its entry is the price at the opening


def _averaging_rows():
    """Rule 7's averaging half judged at each opening; /trade rows unless tagged otherwise. Expectations in the test."""
    return [
        _t(1, "SOLUSDT", "long", D, D + 10 * H, -50.0, TG, entry=185.0),
        _t(2, "SOL", "long", D + 2 * H, D + 10 * H, -20.0, TG, entry=180.0),  # SOL 1 open at 185: averaging
        _t(3, "SOLUSDT", "long", D + 3 * H, D + 4 * H, 5.0, TG, entry=190.0),  # above both open entries: not averaging
        _t(4, "SOLUSDT", "long", D + 10 * H, D + 11 * H, 1.0, TG, entry=170.0),  # 1 and 2 closed at that second: nothing open
        _t(5, "AVAXUSDT", "short", D, None, None, TG, entry=20.0, status="open"),
        _t(6, "AVAX", "short", D + H, D + 2 * H, -3.0, TG, entry=21.0),  # a short: above the open entry is averaging
        _t(7, "DOGEUSDT", "long", D, D + 5 * H, -9.0, HL, entry=0.2),  # an import: its entry averages later fills
        _t(8, "DOGE", "long", D + H, D + 2 * H, -1.0, TG, entry=0.1),  # below it, but the import's entry is no price: unknown
        _t(9, "XRPUSDT", "long", D + 6 * H, D + 6 * H, -4.0, BYBIT, entry=3.0),  # Bybit: no opening time, closed at 06:00
        _t(10, "XRP", "long", D + 5 * H, D + 7 * H, -2.0, TG, entry=2.0),  # XRP 9 may have been open at 05:00: unknown
        _t(11, "XRP", "long", D + 8 * H, D + 9 * H, 1.0, TG, entry=1.0),  # 9 closed before 08:00; 10 closed at 07:00: na
        _t(12, "ETHUSDT", "long", D, D + 3 * H, -5.0, TG, entry=4000.0),
        _t(13, "ETH", "long", D, D + H, -1.0, TG, entry=3900.0),  # the same second: the order cannot be told
        _t(14, "BTCUSDT", "long", D + 2 * H, D + 2 * H, -6.0, BYBIT, entry=90000.0),  # no opening time, BTC 15 opened before its close
        _t(15, "BTCUSDT", "long", D + H, D + 3 * H, 2.0, TG, entry=91000.0),
        _t(16, "SOL-17OCT25-200-C", "long", D + 2 * H, D + 3 * H, -1.0, '["option"]', entry=1.0, size=0.1),  # an option
    ]


def test_rule_7_on_the_journal_judged_at_each_opening():
    c = _by_id(rc.trade_checks(_averaging_rows(), now_ts=D + 20 * H))
    st = {i: c[i]["averaging"] for i in c}
    assert st == {
        1: rc.NA,  # nothing of SOL long open before it (no lookahead: 2 and 3 opened later)
        2: rc.VIOLATED,
        3: rc.OK,
        4: rc.NA,
        5: rc.NA,
        6: rc.VIOLATED,
        7: rc.NA,
        8: rc.UNKNOWN,
        9: rc.UNKNOWN,  # its opening is some time before 06:00: XRP 10 (opened 05:00) may have been open then
        10: rc.UNKNOWN,
        11: rc.NA,
        12: rc.UNKNOWN,
        13: rc.UNKNOWN,
        14: rc.UNKNOWN,
        15: rc.UNKNOWN,  # BTC 14 has no opening time and closed after 01:00: maybe open
        16: rc.NA,
    }
    assert c[2]["averaging_into"] == [1] and c[6]["averaging_into"] == [5] and c[8]["averaging_into"] == []
    # a short at or below the open entry, a long at or above it: not averaging a loser (this half only)
    rows = _averaging_rows()[:6]
    rows[5] = {**rows[5], "entry": 20.0}
    assert _by_id(rc.trade_checks(rows, now_ts=D + 20 * H))[6]["averaging"] == rc.OK
    # an open row is held up to now_ts inclusive: a row opened after now is not compared with it
    late = _t(17, "AVAX", "short", D + 30 * H, D + 31 * H, 1.0, TG, entry=25.0)
    assert _by_id(rc.trade_checks([*_averaging_rows()[4:5], late], now_ts=D + 30 * H))[17]["averaging"] == rc.VIOLATED
    assert _by_id(rc.trade_checks([*_averaging_rows()[4:5], late], now_ts=D + 29 * H))[17]["averaging"] == rc.NA


def test_rule_7_a_late_close_keeps_a_past_averaging_violated():
    # a /trade row forgotten open (the position long closed on the venue) and a cheaper add-on a month later
    forgotten = _t(41, "SOLUSDT", "long", D - 30 * 24 * H, None, None, TG, entry=200.0, status="open")
    add = _t(42, "SOL", "long", D, D + H, -4.0, TG, entry=150.0)
    assert _by_id(rc.trade_checks([forgotten, add], now_ts=D + 2 * H))[42]["averaging"] == rc.VIOLATED
    # /close stamps closed_ts with the command's time, after the add-on: the row was still open then, so it stays
    late = {**forgotten, "status": "closed", "closed_ts": int(D + 10 * 24 * H), "exit": 160.0, "pnl": -40.0}
    c = _by_id(rc.trade_checks([late, add], now_ts=D + 10 * 24 * H))[42]
    assert c["averaging"] == rc.VIOLATED and c["averaging_into"] == [41]
    # only the real close time (journal_close with closed_ts, before the add-on) takes the past violation away
    real = {**late, "closed_ts": int(D - 20 * 24 * H)}
    assert _by_id(rc.trade_checks([real, add], now_ts=D + 10 * 24 * H))[42]["averaging"] == rc.NA


def test_rules_6_and_7_in_the_weekly_report_apart_from_the_violation_counts():
    rows = _averaging_rows() + [
        {**_t(20, "PEPE", "long", D + 4 * H, D + 5 * H, 3.0, TG), "thesis": "листинг на Upbit"},
        {**_t(21, "WIF", "long", D + 4 * H, D + 5 * H, 3.0, BYBIT), "thesis": "імпорт з Bybit: теза не записана"},
        {**_t(22, "SUI", "long", D + 4 * H, D + 5 * H, 3.0, TG), "thesis": "  "},
        {**_t(23, "xyz:TSLA", "long", D + 4 * H, D + 5 * H, 3.0, TG)},  # HIP-3: not a crypto alt
    ]
    now = D + 20 * H
    c = _by_id(rc.trade_checks(rows, now_ts=now))
    assert {i: c[i]["alt_long_thesis"] for i in (1, 5, 7, 12, 16, 20, 21, 22, 23)} == {
        1: False,
        5: None,  # a short
        7: False,
        12: None,  # a major
        16: None,  # an option
        20: True,
        21: False,  # an import's placeholder is no thesis
        22: False,
        23: None,
    }
    (w,) = rc.weekly_violations(rows, now_ts=now)
    # alt longs: SOL 1-4, DOGE 7-8, XRP 9-11, PEPE, WIF, SUI = 12; with a thesis only PEPE; imports DOGE 7, XRP 9, WIF
    assert (w["r6_alt_longs"], w["r6_no_thesis"], w["r6_no_thesis_import"]) == (12, 11, 3)
    assert w["r7_averaging"] == {"status": rc.VIOLATED, "violated": 2, "checked": 3, "unknown": 7}
    assert w["pnl_averaging"] == pytest.approx(-23.0)
    # rules 6 and 7 move nothing in the existing counts or in the share «by the rules»: the two trades that averaged
    # (2, 6) break none of RULES, so they are neither in n_violating nor in the tile's «violated»
    assert all(set(x["rules"]) == set(rc.RULES) for x in c.values())
    assert not any(st == rc.VIOLATED for i in (2, 6) for st in c[i]["rules"].values())
    exact = {i for i in c if any(st == rc.VIOLATED and not (n == 4 and c[i]["approx"]) for n, st in c[i]["rules"].items())}
    assert w["n_violating"] == len(exact) and 2 not in exact and 6 not in exact
    assert rc.compliance_summary(rows, now_ts=now)["n_violated"] == len(exact)
    # the thesis column changes rule 6 only
    plain = rc.weekly_violations([{k: v for k, v in r.items() if k != "thesis"} for r in rows], now_ts=now)[0]
    assert plain["r6_no_thesis"] == 12 and {k: v for k, v in plain.items() if k != "r6_no_thesis"} == {
        k: v for k, v in w.items() if k != "r6_no_thesis"
    }


def _mv(old, new, ts=D + H):
    return {"ts": int(ts), "old_stop": old, "new_stop": new}


@pytest.mark.parametrize(
    ("side", "old", "new", "status"),
    [
        ("long", 170.0, 165.0, rc.VIOLATED),  # a long's stop lowered: more risk
        ("long", 170.0, 175.0, rc.OK),  # tightened
        ("long", 170.0, 185.0, rc.OK),  # past the entry (a profit lock): still a tightening
        ("long", 170.0, 170.0, rc.OK),  # the same price adds no risk
        ("short", 190.0, 195.0, rc.VIOLATED),  # a short's stop raised: more risk
        ("short", 190.0, 185.0, rc.OK),
        ("long", None, 165.0, rc.UNKNOWN),  # no stop recorded before: the exchange's stop is not known
        ("long", 170.0, None, rc.UNKNOWN),
        ("long", 0.0, 165.0, rc.UNKNOWN),
        ("long", float("nan"), 165.0, rc.UNKNOWN),
        ("long", True, 165.0, rc.UNKNOWN),
        (None, 170.0, 165.0, rc.UNKNOWN),
        ("buy", 170.0, 165.0, rc.UNKNOWN),
    ],
)
def test_rule_7_one_stop_move(side, old, new, status):
    assert rc.stop_move_status(side, old, new) == status


def test_rule_7_stop_moves_of_a_trade():
    e = 180.0
    assert rc.stop_moves_status("long", None, entry=e) == (rc.UNKNOWN, 0)  # nothing recorded is never ok
    assert rc.stop_moves_status("long", [], entry=e) == (rc.UNKNOWN, 0)
    assert rc.stop_moves_status("long", "[]", entry=e) == (rc.UNKNOWN, 0)  # not a list: none recorded
    assert rc.stop_moves_status("long", [_mv(170.0, 175.0), _mv(175.0, 180.0)], entry=e) == (rc.OK, 0)
    # one move away among tightenings violates; the count is of the moves that added risk
    assert rc.stop_moves_status("long", [_mv(170.0, 175.0), _mv(175.0, 168.0), _mv(168.0, 160.0)], entry=e) == (rc.VIOLATED, 2)
    assert rc.stop_moves_status("short", [_mv(190.0, 195.0)], entry=e) == (rc.VIOLATED, 1)
    # a trade without a stop at the opening: the first move cannot be judged, later ones can
    assert rc.stop_moves_status("long", [_mv(None, 170.0), _mv(170.0, 175.0)], entry=e) == (rc.UNKNOWN, 0)
    assert rc.stop_moves_status("long", [_mv(None, 170.0), _mv(170.0, 160.0)], entry=e) == (rc.VIOLATED, 1)
    # options and rows without a side: the rule is checked for linear trades only
    assert rc.stop_moves_status("long", [_mv(170.0, 160.0)], entry=e, option=True) == (rc.NA, 0)
    assert rc.stop_moves_status(None, [_mv(170.0, 160.0)], entry=e) == (rc.NA, 0)


def test_rule_7_first_move_from_a_journal_stop_on_the_wrong_side_is_unknown():
    # a long at 180 with 190 in the journal (rule 1: «stop above the entry», unknown): 190 -> 175 is most likely
    # 170 -> 175 with a typo, so no proven violation; the same for a stop at the entry and for a short
    assert rc.stop_moves_status("long", [_mv(190.0, 175.0)], entry=180.0) == (rc.UNKNOWN, 0)
    assert rc.stop_moves_status("long", [_mv(180.0, 175.0)], entry=180.0) == (rc.UNKNOWN, 0)
    assert rc.stop_moves_status("short", [_mv(170.0, 185.0)], entry=180.0) == (rc.UNKNOWN, 0)
    assert rc.stop_move_statuses("long", [_mv(190.0, 175.0)], 180.0) == [rc.UNKNOWN]
    # only the first move: later moves start from a stop the owner recorded, so a loosening there is proven
    assert rc.stop_move_statuses("long", [_mv(190.0, 175.0), _mv(175.0, 165.0)], 180.0) == [rc.UNKNOWN, rc.VIOLATED]
    assert rc.stop_moves_status("long", [_mv(190.0, 175.0), _mv(175.0, 165.0)], entry=180.0) == (rc.VIOLATED, 1)
    # no entry to compare with: the first move is not proven either
    for entry in (None, 0.0, float("nan"), True):
        assert rc.stop_moves_status("long", [_mv(170.0, 160.0)], entry=entry) == (rc.UNKNOWN, 0), entry
    # a journal stop on the loss side keeps the first move judged
    assert rc.stop_move_statuses("long", [_mv(170.0, 160.0)], 180.0) == [rc.VIOLATED]
    assert rc.stop_move_statuses("short", [_mv(190.0, 185.0)], 180.0) == [rc.OK]


def test_rule_7_any_loosening_counts_even_of_a_stop_in_profit():
    # the owner's rule as worded: a stop locked past the entry and then given back is a move away (finding 3:
    # documented, not changed)
    assert rc.stop_move_statuses("long", [_mv(170.0, 190.0), _mv(190.0, 185.0)], 180.0) == [rc.OK, rc.VIOLATED]
    assert rc.stop_moves_status("short", [_mv(190.0, 170.0), _mv(170.0, 175.0)], entry=180.0) == (rc.VIOLATED, 1)


def _stop_move_rows():
    """Rule 7's stop half: rows with the moves /movestop recorded (as dashboard.journal_with_stop_moves attaches them)."""
    return [
        {**_t(31, "SOL", "long", D, D + 5 * H, -40.0, TG, entry=180.0, stop=170.0), "stop_moves": [_mv(170.0, 160.0)]},
        {**_t(32, "SOL", "short", D + H, D + 6 * H, 12.0, TG, entry=190.0, stop=195.0), "stop_moves": [_mv(195.0, 188.0)]},
        {**_t(33, "ETH", "long", D + H, None, None, TG, entry=4000.0, stop=3900.0, status="open"), "stop_moves": [_mv(3900.0, 3850.0)]},
        _t(34, "BTC", "long", D + 2 * H, D + 3 * H, -5.0, TG, entry=90000.0, stop=89000.0),  # no move recorded
        {**_t(35, "AVAX", "long", D + 2 * H, D + 3 * H, 2.0, TG, entry=20.0), "stop_moves": [_mv(None, 19.0)]},  # no stop before
        {**_t(36, "SOL-17OCT25-200-C", "long", D, D + H, -1.0, '["option"]', size=0.1), "stop_moves": [_mv(2.0, 1.0)]},
        # a journal stop above a long's entry (a typo, rule 1 unknown): its first move is unknown, not «moved away»
        {**_t(37, "SOL", "long", D + 3 * H, D + 4 * H, 3.0, TG, entry=180.0, stop=190.0), "stop_moves": [_mv(190.0, 175.0)]},
    ]


def test_rule_7_stop_half_on_the_journal_and_in_the_weekly_report():
    rows = _stop_move_rows()
    now = D + 20 * H
    c = _by_id(rc.trade_checks(rows, now_ts=now))
    assert {i: (c[i]["stop_moved"], c[i]["stop_moves_away"]) for i in c} == {
        31: (rc.VIOLATED, 1),
        32: (rc.OK, 0),
        33: (rc.VIOLATED, 1),
        34: (rc.UNKNOWN, 0),
        35: (rc.UNKNOWN, 0),
        36: (rc.NA, 0),
        37: (rc.UNKNOWN, 0),
    }
    assert c[37]["rules"][1] == rc.UNKNOWN and c[37]["wrong_side"] == "stop above the entry of a long"
    (w,) = rc.weekly_violations(rows, now_ts=now)
    assert w["r7_stop"] == {"status": rc.VIOLATED, "violated": 2, "checked": 3, "unknown": 3}
    assert w["pnl_stop_moved"] == pytest.approx(-40.0)  # 33 is still open: no P&L
    # the stop half moves nothing in RULES, «точно порушили» or the share «by the rules»
    plain = [{k: v for k, v in r.items() if k != "stop_moves"} for r in rows]
    for a, b in zip(rc.trade_checks(rows, now_ts=now), rc.trade_checks(plain, now_ts=now), strict=True):
        assert a["rules"] == b["rules"]
    (p,) = rc.weekly_violations(plain, now_ts=now)
    assert {k: v for k, v in p.items() if k not in ("r7_stop", "pnl_stop_moved")} == {
        k: v for k, v in w.items() if k not in ("r7_stop", "pnl_stop_moved")
    }
    assert p["r7_stop"] == {"status": rc.UNKNOWN, "violated": 0, "checked": 0, "unknown": 6} and p["pnl_stop_moved"] is None
    assert rc.compliance_summary(rows, now_ts=now) == rc.compliance_summary(plain, now_ts=now)
    # the journal's own stop stays the one at the opening: rule 1 is judged on it (180 - 170 = $10 risk), not on 160
    assert c[31]["rules"][1] == rc.OK


# ---------------------------------------------------------------- rule 3, the liquidation half (before a trade only)


@pytest.mark.parametrize(
    ("side", "entry", "stop", "liq", "status", "multiple"),
    [
        ("long", 180.0, 170.0, 150.0, rc.OK, 3.0),
        ("long", 180.0, 170.0, 160.0, rc.OK, 2.0),  # exactly 2x passes
        ("long", 180.0, 170.0, 160.01, rc.VIOLATED, 1.999),
        ("long", 180.0, 170.0, 165.0, rc.VIOLATED, 1.5),  # liquidated before the stop is even reached
        ("short", 84000.0, 85000.0, 86000.0, rc.OK, 2.0),
        ("short", 84000.0, 85000.0, 85500.0, rc.VIOLATED, 1.5),
        # typed decimals: (1.1 - 0.9) / (1.1 - 1.0) is 1.999999999999999 in floats, still the 2x boundary
        ("long", 1.1, 1.0, 0.9, rc.OK, 2.0),
        ("short", 0.1, 0.2, 0.3, rc.OK, 2.0),
    ],
)
def test_liquidation_half_of_rule_3(side, entry, stop, liq, status, multiple):
    r = rc.liquidation_check(side, entry, stop, liq)
    assert r["status"] == status and r["multiple"] == pytest.approx(multiple, rel=1e-9) and r["liq"] == liq and r["why"] is None


def test_liquidation_half_is_never_ok_without_the_data():
    assert rc.liquidation_check("long", 180.0, 170.0, None) == {"status": rc.UNKNOWN, "multiple": None, "liq": None, "why": "no_liq"}
    assert rc.liquidation_check("long", 180.0, None, 150.0)["why"] == "no_stop"
    assert rc.liquidation_check("long", 180.0, 170.0, 150.0, option=True)["status"] == rc.NA
    for args in (
        ("long", 180.0, 170.0, 190.0),  # a long is liquidated below the entry
        ("short", 180.0, 190.0, 170.0),
        ("long", 180.0, 170.0, 180.0),  # at the entry
        ("long", 180.0, 190.0, 150.0),  # the stop on the wrong side
        ("long", 180.0, 170.0, float("nan")),
        ("long", 180.0, 170.0, float("inf")),
        ("long", 180.0, 170.0, -150.0),
        ("long", 180.0, 170.0, 0.0),
        ("long", None, 170.0, 150.0),
        (None, 180.0, 170.0, 150.0),
        ("long", 180.0, 170.0, "150"),
        ("long", 180.0, 170.0, True),
    ):
        r = rc.liquidation_check(*args)
        assert r["status"] == rc.UNKNOWN and r["multiple"] is None and r["why"] == "bad_input", args


@pytest.mark.parametrize(
    ("notional", "liq", "status"),
    [
        (rc.OK, rc.OK, rc.OK),
        (rc.NA, rc.OK, rc.OK),  # BTC / ETH: the notional half does not apply
        (rc.UNKNOWN, rc.OK, rc.UNKNOWN),  # a liquidation pass alone is no pass on rule 3
        (rc.VIOLATED, rc.OK, rc.VIOLATED),
        (rc.OK, rc.UNKNOWN, rc.UNKNOWN),  # no liq given: never ok
        (rc.NA, rc.UNKNOWN, rc.UNKNOWN),
        (rc.OK, rc.VIOLATED, rc.VIOLATED),
        (rc.UNKNOWN, rc.VIOLATED, rc.VIOLATED),
        (rc.NA, rc.NA, rc.NA),  # an option
    ],
)
def test_rule3_pretrade_status_joins_the_halves(notional, liq, status):
    assert rc.rule3_pretrade_status(notional, liq) == status
