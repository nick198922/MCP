"""execution/demo_trader.py and bybit_demo.py against a fake venue (no network): selection, maker entries (re-quote,
market rest, missed), target limits, shadow plans, lost order answers, closes, time exit, break-even, kill-switch,
failures after the order."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

import ccxt
import numpy as np
import pytest

from tradedesk.analytics import setup_signals as ss
from tradedesk.execution import bybit_demo, demo_trader, orders
from tradedesk.execution.bybit_demo import CROSS, BybitDemo, DemoOnlyError, MarketInfo, RiskTier
from tradedesk.execution.guard import DEFAULT, TAKER_FEE
from tradedesk.store import Store

BTC, ETH = "BTC/USDT:USDT", "ETH/USDT:USDT"
H4, D1 = ss.TF_MS["4h"], ss.TF_MS["1d"]
T0 = 1_792_000_000_000 // D1 * D1  # a UTC midnight
SECRET = "SECRET123KEY"


def _rising_rows(n: int, bar_ms: int, end_ms: int) -> list[list[float]]:
    c = np.linspace(80_000, 100_000, n)
    return [[end_ms - (n - k) * bar_ms, c[k], c[k] * 1.01, c[k] * 0.99, c[k], 1.0] for k in range(n)]


def _sig(setup="S14", side="long", tf="4h", entry=100_000.0, stop=98_000.0, target=106_000.0, ts=T0 - H4) -> ss.LiveSignal:
    return ss.LiveSignal(setup, side, tf, ts, entry, stop, target, f"{setup} коментар", {"atr14": 500.0})


class FakeVenue(BybitDemo):
    def __init__(self, now: int):
        super().__init__(SECRET, "SECRET456SEC", factory=lambda k, s: SimpleNamespace())
        self.now = now
        self.last = {BTC: 100_000.0, ETH: 4_000.0}
        self.book = {BTC: (99_990.0, 100_010.0), ETH: (3_999.0, 4_001.0)}
        self.tp_fail: BaseException | None = None
        self.pos: dict = {}
        self.orders: list = []
        self.by_link: dict = {}
        self.pnl_rows: list = []
        self.windows: list = []
        self.stops: list = []
        self.fail: BaseException | None = None
        self.place_lands = False  # with ``fail``: the order reached the venue anyway (lost answer)
        self.positions_fail = False
        self.mode = CROSS
        self.mode_changes = 0
        self.prepare_fail: BaseException | None = None

    async def aclose(self):
        pass

    async def positions(self):
        if self.positions_fail:
            raise ccxt.NetworkError("timeout")
        return dict(self.pos)

    async def market(self, symbol):
        return MarketInfo(symbol, symbol.split("/")[0] + "USDT", 0.001, 0.001, 0.1)

    async def last_price(self, symbol):
        return self.last[symbol]

    async def quote(self, symbol):
        return self.book[symbol]

    async def equity_usd(self):
        return 10_000.0

    async def turnovers(self):
        # one crypto coin: the patched scan gives every coin the same signal
        return [(BTC, 5e9, ""), ("USDC/USDT:USDT", 9e9, ""), ("NVDA/USDT:USDT", 8e9, "stock")]

    async def risk_tier(self, symbol):
        return RiskTier(0.005, 100.0, 2_000_000.0)

    async def margin_mode(self):
        return self.mode

    async def ensure_cross(self, change=True):
        was = self.mode
        if was != CROSS and change:
            self.mode, self.mode_changes = CROSS, self.mode_changes + 1
        return was

    async def ohlcv(self, symbol, tf, limit=1000):
        return _rising_rows(300, ss.TF_MS[tf], self.now - 60_000)

    async def prepare(self, symbol, leverage):
        self.orders.append(("prepare", symbol, leverage))
        if self.prepare_fail is not None:
            raise self.prepare_fail

    def _fill(self, symbol, side, qty, link_id, px=None, status="Filled", stop=None):
        px = px or self.last[symbol]
        stop = stop or (self.by_link.get(link_id) or {}).get("stop")
        old = self.pos.get(symbol)
        q0, e0 = (old["contracts"], old["entryPrice"]) if old else (0.0, 0.0)
        q = round(q0 + qty, 9)
        self.pos[symbol] = {
            "symbol": symbol, "contracts": q, "entryPrice": (q0 * e0 + qty * px) / q, "markPrice": px, "stopLossPrice": stop or (old or {}).get("stopLossPrice"),
            "maintenanceMargin": q * px * 0.005,
        }  # fmt: skip
        o = self.by_link.setdefault(link_id, {"orderId": "o-" + link_id, "qty": str(qty), "cumExecQty": "0"})
        o.update(orderStatus=status, cumExecQty=str(float(o["cumExecQty"]) + qty), avgPrice=str(px), updatedTime=str(self.now))

    def fill_limit(self, link_id, qty=None):
        """The resting limit trades (fully, or ``qty`` of it)."""
        o = self.by_link[link_id]
        rest = float(o["qty"]) - float(o["cumExecQty"])
        q = rest if qty is None else qty
        self._fill(o["symbol"], o["side"], q, link_id, float(o["price"]), "Filled" if q >= rest - 1e-12 else "PartiallyFilled")

    async def place_bracket(self, symbol, side, qty, stop, target, link_id, price=None):
        self.orders.append(("limit" if price else "bracket", symbol, side, qty, stop, target, link_id, price))
        if self.fail is not None:
            if self.place_lands:
                self._fill(symbol, side, qty, link_id, price, stop=stop)
            raise self.fail
        if price is None:
            self._fill(symbol, side, qty, link_id, stop=stop)
        else:
            self.by_link[link_id] = {
                "orderId": "o-" + link_id, "orderStatus": "New", "qty": str(qty), "cumExecQty": "0", "price": price,
                "symbol": symbol, "side": side, "stop": stop,
            }  # fmt: skip
        return {"id": "o-" + link_id}

    async def place_reduce_limit(self, symbol, side, qty, price, link_id, post_only):
        self.orders.append(("reduce", symbol, side, qty, price, link_id, post_only))
        if self.tp_fail is not None and link_id.startswith("tp-"):
            raise self.tp_fail
        self.by_link[link_id] = {"orderId": "o-" + link_id, "orderStatus": "New", "qty": str(qty), "cumExecQty": "0", "price": price}
        return {"id": "o-" + link_id}

    async def amend(self, symbol, link_id, price, qty=None):
        self.orders.append(("amend", symbol, link_id, price, qty))
        self.by_link[link_id]["price"] = price
        if qty is not None:
            self.by_link[link_id]["qty"] = str(qty)
        return {}

    async def cancel(self, symbol, link_id):
        self.orders.append(("cancel", symbol, link_id))
        o = self.by_link.get(link_id)
        if not o or o["orderStatus"] not in ("New", "PartiallyFilled"):
            return False
        o["orderStatus"] = "Cancelled"
        return True

    async def set_take_profit(self, symbol, target):
        self.orders.append(("tp_market", symbol, target))
        return {}

    async def order_by_link(self, market_id, link_id):
        return self.by_link.get(link_id)

    async def set_stop(self, symbol, stop):
        self.stops.append((symbol, stop))
        if symbol in self.pos:
            self.pos[symbol]["stopLossPrice"] = stop
        return {}

    async def close_position(self, symbol, side, qty, link_id):
        self.orders.append(("close", symbol, qty, link_id))
        return {"id": "c-1"}

    def kinds(self, *names):
        return [o for o in self.orders if o[0] in names]

    async def closed_pnl(self, market_id, start_ms, end_ms):
        self.windows.append((start_ms, end_ms))
        assert end_ms - max(start_ms, end_ms - bybit_demo.CLOSED_PNL_WINDOW_MS) <= 7 * D1  # Bybit's limit
        lo = max(start_ms, end_ms - bybit_demo.CLOSED_PNL_WINDOW_MS)
        return [r for r in self.pnl_rows if lo <= int(r["updatedTime"]) <= end_ms]


@pytest.fixture
async def world(tmp_path, monkeypatch, migrated_db):
    monkeypatch.setattr(demo_trader, "HALT_FILE", tmp_path / "demo.halt")
    off = tmp_path / "demo-options.off"  # the futures tests run without the option leg (tests/test_demo_option_leg.py)
    off.write_text("off")
    monkeypatch.setattr(demo_trader, "OPTIONS_OFF_FILE", off)
    signals: dict = {"4h": [_sig()], "1d": []}
    monkeypatch.setattr(demo_trader, "scan", lambda bars, tf, setups: list(signals.get(tf, [])))
    store = Store(migrated_db)  # tmp_path/tradedesk.sqlite, a copy of the migrated template (tests/conftest.py)
    await store.init()  # still runs: WAL, pragmas, and a migration check that finds nothing pending
    msgs: list[str] = []

    async def notify(t):
        msgs.append(t)

    now = T0 + 60_000
    w = SimpleNamespace(store=store, venue=FakeVenue(now), now=now, msgs=msgs, notify=notify, tmp=tmp_path, signals=signals)

    async def run(at=None, **kw):
        at = at or w.now
        w.venue.now = at
        return await demo_trader.cycle(store, w.venue, at, notify, **kw)

    async def manage(at):
        w.venue.now = at
        return await demo_trader.manage_only(store, w.venue, at, notify)

    async def enter(at=None):
        """The hourly run places the limit, it fills, the minute job completes the entry."""
        at = at or w.now
        res = await run(at)
        w.venue.fill_limit((await store.demo_trade_list(("pending",)))[0]["link_id"])
        await manage(at + 60_000)
        return res

    w.run, w.manage, w.enter = run, manage, enter
    yield w
    await store.aclose()


async def _plans(store):
    cur = await store.conn.execute("SELECT verdict, tags, entry, stop, target FROM trade_plan ORDER BY id")
    return [dict(r) for r in await cur.fetchall()]


async def test_entry_is_a_maker_limit_then_journaled_with_a_target_limit(world):
    w = world
    res = await w.run()
    assert res["sent"] == 1 and res["errors"] == 0, res
    assert ("prepare", BTC, 20) in w.venue.orders  # BTC tier 20x
    _, sym, side, qty, stop, target, lid, px = w.venue.kinds("limit")[0]
    assert (sym, side, target, px) == (BTC, "long", None, 99_990.0) and len(lid) <= 36  # post-only at the bid, no market TP
    assert qty * (100_000 - stop + TAKER_FEE * (100_000 + stop)) <= DEFAULT.risk_usd  # $100 at the stop with fees
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "pending" and t["leverage"] == 20 and t["score"] >= 2 and t["plan_id"] and not t["journal_id"]
    plans = await _plans(w.store)
    assert len(plans) == 1 and plans[0]["verdict"] == "enter" and "demo:taken" in plans[0]["tags"]
    assert any("Демо: вхід S14 лонг BTC/USDT" in m and "Лімітний ордер (мейкер) по 99,990" in m and "Бали:" in m for m in w.msgs)
    res = await w.manage(w.now + 60_000)  # still the best bid: nothing to do
    assert w.venue.kinds("amend", "cancel", "reduce") == []
    w.venue.fill_limit(lid)
    res = await w.manage(w.now + 120_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["fill"] == 99_990.0 and t["entry_kind"] == "maker" and t["journal_id"]
    assert t["risk_usd"] <= DEFAULT.risk_usd and t["tp_link"] == "tp-" + lid[3:]
    assert {"demo-paper", "bybit-demo", "setup:S14", "auto"} <= set((await w.store.journal_get(t["journal_id"]))["tags"])
    assert w.venue.kinds("reduce") == [("reduce", BTC, "long", qty, t["target"], "tp-" + lid[3:], False)]
    assert any("виконано лімітом (мейкер)" in m and "лімітка" in m for m in w.msgs)
    await w.run(w.now + 3_600_000)  # the next hourly run does not trade the same signal again
    assert len(w.venue.kinds("limit", "bracket")) == 1


async def test_quote_moving_away_is_followed_then_the_rest_goes_to_the_market(world):
    w = world
    await w.run()
    t = (await w.store.demo_trade_list())[0]
    w.venue.book[BTC] = (100_190.0, 100_210.0)  # +0.1R: re-quote at the new bid, size shrinks for the same $100
    await w.manage(w.now + 60_000)
    (_, _, lid, px, qty), *_ = w.venue.kinds("amend")
    assert (lid, px) == (t["link_id"], 100_190.0) and qty < t["qty"]
    assert (await w.store.demo_trade_list())[0]["entry_px"] == 100_190.0
    w.venue.fill_limit(lid, qty=qty / 2)  # half fills, the rest waits
    await w.manage(w.now + orders.ENTRY_WAIT_MS + 60_000)  # too long: cancel the rest, send it at the market
    assert ("cancel", BTC, lid) in w.venue.orders
    _, _, _, mqty, _, target, em, price = w.venue.kinds("bracket")[0]
    assert em == "em-" + lid[3:] and target is None and price is None and 0 < mqty < qty
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["entry_kind"] == "mixed" and t["risk_usd"] <= DEFAULT.risk_usd * 1.0001
    assert any("частково лімітом, решта по ринку" in m for m in w.msgs)


async def test_price_running_away_cancels_the_entry_as_missed(world):
    w = world
    await w.run()
    lid = (await w.store.demo_trade_list())[0]["link_id"]
    w.venue.book[BTC] = (100_800.0, 100_810.0)  # +0.4R toward the target
    await w.manage(w.now + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert ("cancel", BTC, lid) in w.venue.orders and not w.venue.kinds("bracket", "amend")
    assert t["status"] == "missed" and "ran" in t["note"] and not t["journal_id"]
    assert any("не виконано" in m and "ціна пішла до цілі" in m for m in w.msgs)
    assert await w.store.exec_audit_list(kinds=("missed",))


async def test_partial_fill_kept_when_the_price_runs_away(world):
    w = world
    await w.run()
    t = (await w.store.demo_trade_list())[0]
    w.venue.fill_limit(t["link_id"], qty=0.01)
    w.venue.book[BTC] = (100_800.0, 100_810.0)
    await w.manage(w.now + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["qty"] == pytest.approx(0.01) and t["entry_kind"] == "maker"
    assert t["risk_usd"] == pytest.approx(0.01 * (99_990 - t["stop"] + TAKER_FEE * (99_990 + t["stop"])))
    assert w.venue.kinds("reduce")[0][3] == pytest.approx(0.01)  # the target limit covers the filled size only


async def test_post_only_cancelled_by_the_venue_goes_to_the_market_when_still_near(world):
    w = world
    await w.run()
    lid = (await w.store.demo_trade_list())[0]["link_id"]
    w.venue.by_link[lid]["orderStatus"] = "Cancelled"  # the book moved: post-only would have taken
    await w.manage(w.now + 60_000)
    assert w.venue.kinds("bracket")[0][6] == "em-" + lid[3:]
    assert (await w.store.demo_trade_list())[0]["entry_kind"] == "taker"


async def test_refused_target_limit_falls_back_to_the_market_take_profit(world):
    w = world
    w.venue.tp_fail = ccxt.InvalidOrder("reduce-only refused")
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["tp_link"] is None and w.venue.kinds("tp_market") == [("tp_market", BTC, t["target"])]


async def test_daily_cap_and_low_score_are_skipped_and_shadowed(world, monkeypatch):
    w = world
    for k in range(demo_trader.DEFAULT.max_trades_per_day):  # all the day's slots taken
        await w.store.demo_trade_insert(
            {
                "link_id": f"old{k}",
                "venue": "bybit-demo",
                "symbol": f"X{k}/USDT:USDT",
                "side": "long",
                "setup": "S3",
                "timeframe": "4h",
                "signal_ts": T0,
                "entry": 1.0,
                "stop": 0.99,
                "target": 1.05,
                "qty": 1.0,
                "leverage": 5,
                "risk_usd": 1.0,
                "comment": "-",
                "status": "closed",
                "opened_ts": T0 + 1,
                "closed_ts": T0 + 2,
                "pnl_usd": -1.0,  # losses: the risk of the day is spent
            }
        )
    res = await w.run()
    assert res["sent"] == 0 and res.get("skipped") == 1
    skipped = await w.store.exec_audit_list(kinds=("skipped",))
    assert "trades at risk today" in " ".join(skipped[0]["payload"]["violations"])
    assert (await _plans(w.store))[0]["verdict"] == "skip"

    monkeypatch.setattr(demo_trader, "score", lambda *a, **k: ss.Score(1, ("x",)))
    w.signals["4h"] = [_sig(ts=T0 - 2 * H4 + H4)]
    w.signals["4h"] = [_sig(setup="S16")]
    await w.store.conn.execute("DELETE FROM demo_trade")
    await w.store.conn.commit()
    res = await w.run()
    assert res["sent"] == 0 and res.get("skipped") == 1
    assert "score 1 < 2" in str((await w.store.exec_audit_list(kinds=("skipped",)))[0]["payload"])


async def test_best_scored_first_and_one_trade_per_coin(world, monkeypatch):
    w = world
    w.signals["4h"] = [_sig(setup="S3", target=104_500.0), _sig(setup="S14", target=110_000.0)]
    res = await w.run()
    assert res["sent"] == 1 and len(w.venue.kinds("limit")) == 1
    assert (await w.store.demo_trade_list())[0]["target"] == 110_000.0  # the higher R:R signal won
    assert res.get("skipped") == 1  # the other one: already in BTC


async def test_close_reads_a_7_day_window_and_closes_journal_with_r(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    w.venue.by_link[t["tp_link"]]["orderStatus"] = "Filled"
    later = w.now + 9 * D1  # more than 7 days later: the window must still be legal and contain the close
    w.venue.pnl_rows = [
        {
            "closedPnl": str(2 * t["risk_usd"]),
            "avgExitPrice": str(t["target"]),
            "updatedTime": str(later - 3_600_000),
            "openFee": "1.0",
            "closeFee": "1.1",
        }
    ]
    w.signals["4h"] = []
    res = await w.run(later)
    assert res["closed"] == 1
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "closed" and t["exit_reason"] == "target" and t["r_multiple"] == pytest.approx(2.0)
    assert t["exit_kind"] == "maker" and t["fees_usd"] == pytest.approx(2.1)
    assert (await w.store.journal_get(t["journal_id"]))["outcome"] == "win"
    assert any("✅ Демо: закрито S14" in m and "+2.00R" in m and "комісії 2.10 USD" in m for m in w.msgs)


async def test_close_older_than_the_latest_7_day_window_is_still_found(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    w.venue.pnl_rows = [{"closedPnl": str(-t["risk_usd"]), "avgExitPrice": str(t["stop"]), "updatedTime": str(t["opened_ts"] + D1)}]
    w.signals["4h"] = []
    await w.run(t["opened_ts"] + 12 * D1)  # the close is 11 days old: only the windows before the latest hold it
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "closed" and t["exit_reason"] == "stop"
    assert all(hi - lo <= 7 * D1 for lo, hi in w.venue.windows)


async def test_stop_hit_before_the_cycle_that_saw_the_fill_is_matched_by_entry_price(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    before = str(t["opened_ts"] - 5 * 60_000)
    w.venue.pnl_rows = [{"closedPnl": "50", "avgEntryPrice": str(t["fill"] * 1.05), "avgExitPrice": "1", "updatedTime": before}]
    w.signals["4h"] = []
    await w.run(w.now + 3_600_000)
    assert (await w.store.demo_trade_list())[0]["status"] == "open"  # an earlier trade's close in the symbol: not ours
    w.venue.pnl_rows.append(
        {"closedPnl": str(-t["risk_usd"]), "avgEntryPrice": str(t["fill"]), "avgExitPrice": str(t["stop"]), "updatedTime": before}
    )
    await w.run(w.now + 2 * 3_600_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "closed" and t["exit_reason"] == "stop" and t["pnl_usd"] == pytest.approx(-t["risk_usd"])


async def test_open_trade_without_position_or_close_is_orphaned_once_with_an_alert(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    w.signals["4h"] = []
    await w.run(t["opened_ts"] + 3_600_000)
    assert (await w.store.demo_trade_list())[0]["status"] == "open"  # the close may still be on its way
    await w.run(t["opened_ts"] + 2 * D1)
    assert (await w.store.demo_trade_list())[0]["status"] == "orphaned"
    assert sum("orphaned" in m for m in w.msgs) == 1
    await w.run(t["opened_ts"] + 3 * D1)
    assert sum("orphaned" in m for m in w.msgs) == 1


async def test_orphan_cancels_the_orders_left_on_the_book(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    assert t["tp_link"]
    w.venue.pos.clear()
    w.signals["4h"] = []
    await w.run(t["opened_ts"] + 3_600_000)
    await w.run(t["opened_ts"] + 2 * D1)
    assert (await w.store.demo_trade_list())[0]["status"] == "orphaned"
    assert ("cancel", BTC, t["tp_link"]) in w.venue.orders


async def test_day_before_orphan_counts_from_the_position_going_missing_not_the_fill(world):
    """PR #643 review: a trade held for days whose close the venue reports late is closed with its loss, not orphaned."""
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.signals["4h"] = []
    await w.run(t["opened_ts"] + 3 * D1)  # held for three days, the position is there
    assert (await w.store.demo_trade_list())[0]["gone_ts"] is None
    w.venue.pos.clear()
    gone = t["opened_ts"] + 3 * D1 + 3_600_000
    await w.run(gone)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["gone_ts"] == gone  # the close may still be on its way
    w.venue.pnl_rows = [{"closedPnl": str(-t["risk_usd"]), "avgExitPrice": str(t["stop"]), "updatedTime": str(gone)}]
    await w.run(gone + 2 * 3_600_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "closed" and t["pnl_usd"] == pytest.approx(-t["risk_usd"]) and t["exit_reason"] == "stop"
    assert not any("orphaned" in m for m in w.msgs)


async def test_position_back_after_a_gap_restarts_the_orphan_clock(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    held = dict(w.venue.pos)
    w.signals["4h"] = []
    w.venue.pos.clear()
    await w.run(t["opened_ts"] + 3_600_000)
    assert (await w.store.demo_trade_list())[0]["gone_ts"]
    w.venue.pos.update(held)
    await w.run(t["opened_ts"] + 2 * 3_600_000)
    assert (await w.store.demo_trade_list())[0]["gone_ts"] is None
    w.venue.pos.clear()
    await w.run(t["opened_ts"] + 2 * D1)  # a day after the fill, but the position went missing just now
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["gone_ts"] == t["opened_ts"] + 2 * D1


@pytest.mark.parametrize("second_read", ["position_is_back", "fails"])
async def test_one_empty_position_read_never_orphans_a_trade(world, monkeypatch, second_read):
    """A position missing from one read, then present (or a read that fails) must leave the trade open."""
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    held = dict(w.venue.pos)
    w.venue.pos.clear()
    w.signals["4h"] = []
    reads = []
    real = w.venue.positions

    async def flaky():
        reads.append(1)
        if len(reads) == 1:
            return await real()
        if second_read == "fails":
            raise ccxt.NetworkError("timeout")
        return held

    await w.run(t["opened_ts"] + 3_600_000)  # the first cycle without the position starts the clock
    monkeypatch.setattr(w.venue, "positions", flaky)
    await w.run(t["opened_ts"] + 2 * D1)
    assert len(reads) >= 2
    assert (await w.store.demo_trade_list())[0]["status"] == "open"
    assert not any("orphaned" in m for m in w.msgs)


@pytest.mark.parametrize("failing_window", [0, 1])
async def test_closed_pnl_failure_never_orphans_a_trade(world, monkeypatch, failing_window):
    """An orphan frees the coin and the risk in the guard's books, so a failed read must not look like «no close»."""
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    w.signals["4h"] = []
    await w.run(t["opened_ts"] + 3_600_000)  # the first cycle without the position starts the clock
    calls = []
    real = w.venue.closed_pnl

    async def flaky(market_id, start_ms, end_ms):
        calls.append(start_ms)
        if len(calls) - 1 == failing_window:
            raise RuntimeError("closed-pnl read failed")
        return await real(market_id, start_ms, end_ms)

    monkeypatch.setattr(w.venue, "closed_pnl", flaky)
    await w.run(t["opened_ts"] + 10 * D1)  # over a day old and more than one 7-day window to read
    assert len(calls) == failing_window + 1  # the read stopped at the failure
    assert (await w.store.demo_trade_list())[0]["status"] == "open"
    assert not any("orphaned" in m for m in w.msgs)


async def test_stop_close_cancels_the_target_limit_left_on_the_book(world):
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    w.venue.pnl_rows = [{"closedPnl": str(-t["risk_usd"]), "avgExitPrice": str(t["stop"]), "updatedTime": str(w.now + 600_000)}]
    w.signals["4h"] = []
    await w.run(w.now + 3_600_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["exit_reason"] == "stop" and t["exit_kind"] == "taker" and t["fees_usd"] is None
    assert ("cancel", BTC, t["tp_link"]) in w.venue.orders


async def test_time_exit_rests_a_limit_first_then_goes_to_the_market(world):
    w = world
    await w.enter()
    w.signals["4h"] = []
    t0 = w.now + demo_trader.MAX_HOLD_MS["4h"] + 120_000  # the hold counts from the fill (a minute after the run)
    res = await w.run(t0)
    lid = (await w.store.demo_trade_list())[0]["link_id"]
    assert res["time_exits"] == 1 and ("cancel", BTC, "tp-" + lid[3:]) in w.venue.orders  # the target limit goes
    assert w.venue.kinds("reduce")[-1][4:] == (100_010.0, "xl-" + lid[3:], True)  # a long sells at the ask, post-only
    assert not w.venue.kinds("close")
    w.venue.book[BTC] = (99_900.0, 99_920.0)
    await w.manage(t0 + 60_000)  # the ask fell: re-quote
    assert w.venue.kinds("amend")[-1][2:4] == ("xl-" + lid[3:], 99_920.0)
    await w.manage(t0 + orders.EXIT_WAIT_MS)  # not filled in time: market
    close = w.venue.kinds("close")
    assert len(close) == 1 and close[0][3] == "tx-" + lid[3:]
    t = (await w.store.demo_trade_list())[0]
    assert t["exit_reason"] == "time" and t["exit_kind"] == "taker"
    await w.manage(t0 + orders.EXIT_WAIT_MS + 60_000)
    assert len(w.venue.kinds("close")) == 1  # sent once


async def test_time_exit_near_the_stop_goes_to_the_market_at_once(world):
    w = world
    await w.enter()
    w.signals["4h"] = []
    t = (await w.store.demo_trade_list())[0]
    w.venue.book[BTC] = (t["stop"] + 100, t["stop"] + 120)  # within 0.25R of the stop
    await w.run(w.now + demo_trader.MAX_HOLD_MS["4h"] + 120_000)
    assert len(w.venue.kinds("close")) == 1 and not [o for o in w.venue.kinds("reduce") if o[5].startswith("xl-")]


async def test_lost_answer_keeps_unknown_and_the_next_sync_recovers_the_fill(world):
    w = world
    w.venue.fail, w.venue.place_lands = ccxt.RequestTimeout("timeout"), True  # the limit landed and filled
    res = await w.run()
    assert res.get("unknown") == 1 and (await w.store.demo_trade_list())[0]["status"] == "unknown"
    w.venue.fail = None
    w.signals["4h"] = [_sig(tf="4h", ts=T0 - H4)]  # same signal again: must not be re-entered
    await w.run(w.now + 3_600_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["fill"] == 99_990.0 and t["journal_id"] and t["entry_kind"] == "maker"
    assert len(w.venue.kinds("limit", "bracket")) == 1


async def test_unknown_order_the_venue_never_saw_becomes_rejected(world):
    w = world
    w.venue.fail = ccxt.RequestTimeout("timeout")
    await w.run()
    w.venue.fail = None
    w.signals["4h"] = []
    await w.run(w.now + demo_trader.UNKNOWN_GRACE_MS + 60_000)
    assert (await w.store.demo_trade_list())[0]["status"] == "rejected"


async def test_explicit_refusal_is_rejected_without_secrets(world):
    w = world
    w.venue.fail = ccxt.InsufficientFunds(f"bybit {{'retMsg': 'insufficient', 'api_key': '{SECRET}'}} origin_string[1{SECRET}x]")
    res = await w.run()
    assert res.get("rejected") == 1
    rej = await w.store.exec_audit_list(kinds=("rejected",))
    assert rej and SECRET not in str(rej)


async def test_failure_after_the_order_does_not_double_the_coin(world, monkeypatch):
    w = world
    w.signals["4h"] = [_sig()]
    w.signals["1d"] = [_sig(tf="1d", ts=T0 - D1, setup="S16")]

    async def broken(**kw):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(w.store, "journal_insert", broken)

    async def bad_notify(t):
        raise RuntimeError("telegram down")

    res = await demo_trader.cycle(w.store, w.venue, w.now, bad_notify)
    assert len(w.venue.kinds("limit")) == 1 and res["errors"] >= 1
    t = (await w.store.demo_trade_list(("pending",)))[0]
    assert t["symbol"] == BTC
    w.venue.fill_limit(t["link_id"])
    res = await demo_trader.manage_only(w.store, w.venue, w.now + 60_000, bad_notify)
    t = (await w.store.demo_trade_list(("open",)))[0]
    assert res["errors"] >= 2 and t["tp_link"] and not t["journal_id"]  # the journal failed, the target is still there


async def test_breakeven_half_the_way_to_the_target_once(world):
    w = world
    await w.enter()
    w.signals["4h"] = []
    w.venue.pos[BTC]["markPrice"] = 102_000.0  # a third of the way from 99 990 to 106 000 (+40 % ROE at 20x): not yet
    res = await demo_trader.manage_only(w.store, w.venue, w.now + 60_000, w.notify)
    assert res["breakeven"] == 0 and not w.venue.stops
    w.venue.pos[BTC]["markPrice"] = 103_100.0  # 52 % of the way
    res = await demo_trader.manage_only(w.store, w.venue, w.now + 120_000, w.notify)
    assert res["breakeven"] == 1 and w.venue.stops == [(BTC, pytest.approx(99_990 * (1 + 2 * TAKER_FEE), abs=0.1))]
    assert w.venue.stops[0][1] >= 99_990 * (1 + 2 * TAKER_FEE) - 1e-6  # rounded away from the entry
    await demo_trader.manage_only(w.store, w.venue, w.now + 180_000, w.notify)
    assert len(w.venue.stops) == 1  # once per trade
    assert any("беззбиток" in m and "пройдено 52 % шляху до цілі (+1.6R)" in m for m in w.msgs)
    t = (await w.store.demo_trade_list())[0]
    w.venue.pos.clear()
    w.venue.pnl_rows = [{"closedPnl": "-0.5", "avgExitPrice": str(t["be_stop"]), "updatedTime": str(w.now + 600_000)}]
    await w.run(w.now + 3_600_000)
    assert (await w.store.demo_trade_list())[0]["exit_reason"] == "breakeven"


async def test_kill_switch_refuses_but_still_shadows(world):
    w = world
    (w.tmp / "demo.halt").write_text("stop")
    res = await w.run()
    assert res["sent"] == 0 and res.get("refused") == 1 and not w.venue.kinds("limit", "bracket")
    assert "kill-switch" in str(await w.store.exec_audit_list(kinds=("refused",)))
    assert (await _plans(w.store))[0]["verdict"] == "skip"


async def test_unreadable_positions_skip_everything(world):
    w = world
    w.venue.positions_fail = True
    res = await w.run()
    assert res["errors"] == 1 and res["skipped_entries"] and not w.venue.orders


async def test_dry_run_sends_nothing_and_marks_its_audit(world):
    w = world
    res = await w.run(dry_run=True)
    assert res.get("would_send") == 1 and not w.venue.kinds("limit", "bracket")
    kinds = {a["kind"] for a in await w.store.exec_audit_list()}
    assert kinds and all(k.startswith("dry_") for k in kinds) and await _plans(w.store) == []
    res = await w.run()  # a real run afterwards still takes the signal
    assert res["sent"] == 1


async def test_stale_signal_is_ignored(world):
    w = world
    res = await w.run(w.now + 3 * 3_600_000)
    assert res["signals"] == 0 and not w.venue.orders


async def test_audit_log_is_append_only(tmp_path):
    s = Store(tmp_path / "a.sqlite")
    await s.init()
    try:
        await s.exec_audit_add(1, "bybit-demo", "signal", payload={"x": 1})
        for sql in ("UPDATE exec_audit SET kind = 'x'", "DELETE FROM exec_audit"):
            with pytest.raises(Exception, match="append-only"):
                await s.conn.execute(sql)
    finally:
        await s.aclose()


@pytest.mark.parametrize(
    "ex",
    [
        SimpleNamespace(
            options={"enableDemoTrading": True},
            hostname="bybit.com",
            urls={"api": {"public": "https://api.bybit.com", "private": "https://api.bybit.com"}},
        ),
        SimpleNamespace(
            options={"enableDemoTrading": False}, hostname="bybit.com", urls={"api": {"private": "https://api-demo.{hostname}"}}
        ),
        SimpleNamespace(options={"enableDemoTrading": True}, hostname="evil.com", urls={"api": {"private": "https://api-demo.{hostname}"}}),
        SimpleNamespace(
            options={"enableDemoTrading": True},
            hostname="bybit.com",
            urls={"api": {"a": "https://api-demo.{hostname}", "b": "https://api.bybit.com"}},
        ),
    ],
)
async def test_client_refuses_private_calls_off_the_demo_host(ex):
    c = BybitDemo("k", "s", factory=lambda k, s: ex)
    calls = (
        c.positions(),
        c.place_bracket(BTC, "long", 0.01, 1.0, 2.0, "x"),
        c.set_stop("BTCUSDT", 1.0),
        c.equity_usd(),
        c.apply_demo_funds(1),
    )
    for call in calls:
        with pytest.raises(DemoOnlyError):
            await call


async def test_real_factory_points_only_at_the_demo_host():
    c = BybitDemo("k", "s")
    try:
        c._demo_only()  # no exception
    finally:
        await c.aclose()


def test_is_refusal_tells_venue_answers_from_network_errors():
    assert bybit_demo.is_refusal(ccxt.InsufficientFunds("x")) and bybit_demo.is_refusal(ccxt.InvalidOrder("x"))
    assert not bybit_demo.is_refusal(ccxt.RequestTimeout("x")) and not bybit_demo.is_refusal(ccxt.NetworkError("x"))
    assert not bybit_demo.is_refusal(RuntimeError("x"))


def test_keys_file(tmp_path):
    p = tmp_path / "k.env"
    assert bybit_demo.load_keys(p) is None
    p.write_text("BYBIT_DEMO_API_KEY=abc\nBYBIT_DEMO_API_SECRET=def\n")
    assert bybit_demo.load_keys(p) == ("abc", "def")


async def test_breakeven_already_on_the_venue_is_only_recorded(world):
    """The stop moved but the DB write failed last minute: the next run records it without a second venue call."""
    w = world
    await w.enter()
    w.venue.pos[BTC].update(markPrice=103_100.0, stopLossPrice=100_200.0)
    res = await demo_trader.manage_only(w.store, w.venue, w.now + 60_000, w.notify)
    assert res["breakeven"] == 1 and w.venue.stops == [] and (await w.store.demo_trade_list())[0]["be_ts"]


async def test_account_is_switched_to_cross_once_and_stocks_are_out(world):
    w = world
    w.venue.mode = "ISOLATED_MARGIN"
    res = await w.run()
    assert w.venue.mode_changes == 1 and res["universe"] == 1 and res["sent"] == 1
    assert (await w.store.exec_audit_list(kinds=("margin_mode",)))[0]["payload"]["was"] == "ISOLATED_MARGIN"
    await w.run(w.now + 3_600_000)
    assert w.venue.mode_changes == 1


async def test_failure_before_the_order_refuses_the_signal_once(world):
    w = world
    w.venue.prepare_fail = ccxt.ExchangeError("leverage not allowed")
    res = await w.run()
    assert res.get("refused") == 1 and res["sent"] == 0 and not w.venue.kinds("limit", "bracket")
    assert await w.store.demo_trade_list() == []
    w.venue.prepare_fail = None
    res = await w.run(w.now + 600_000)
    assert res["sent"] == 0  # one shot: the refused signal is not retried


async def test_dry_run_does_not_touch_open_trades(world):
    w = world
    await w.enter()
    w.venue.pos[BTC]["markPrice"] = 101_600.0
    w.signals["4h"] = []
    n = len(w.venue.orders)
    await w.run(w.now + demo_trader.MAX_HOLD_MS["4h"] + 1, dry_run=True)
    assert w.venue.orders[n:] == [] and w.venue.stops == []
    assert (await w.store.demo_trade_list())[0]["exit_reason"] is None


async def _today(store, k, **kw):
    row = {
        "link_id": f"d{k}", "venue": "bybit-demo", "symbol": f"X{k}/USDT:USDT", "side": "long", "setup": "S3", "timeframe": "4h",
        "signal_ts": T0, "entry": 1.0, "stop": 0.99, "target": 1.05, "qty": 1.0, "leverage": 5, "risk_usd": 1.0, "comment": "-",
        "status": "open", "opened_ts": T0 + 1,
    }  # fmt: skip
    await store.demo_trade_insert({**row, **kw})


async def test_break_even_frees_a_slot_of_the_daily_cap(world):
    """Owner 22.10: five entries today, two of them with the stop at break-even and one closed at break-even: three
    slots are free again; a loss keeps its slot."""
    w = world
    await _today(w.store, 0, be_ts=T0 + 2, be_stop=1.001)
    await _today(w.store, 1, be_ts=T0 + 2, be_stop=1.001)
    await _today(w.store, 2, status="closed", closed_ts=T0 + 3, pnl_usd=-0.05)  # break-even exit: slippage only
    await _today(w.store, 3, status="closed", closed_ts=T0 + 3, pnl_usd=-1.0)  # a stop: keeps its slot
    await _today(w.store, 4)
    res = await w.run()
    assert res["sent"] == 1 and res["trades_today"] == 2 and res["entries_today"] == 5


async def test_s12_rejected_by_the_backtest_is_scanned_and_traded_under_the_same_caps(world, monkeypatch):
    """BACKLOG 0.5 item "в": S12 joins the demo with its own setup tag; the guard and the daily caps apply as to the rest."""
    w = world
    asked: list = []

    def scan(bars, tf, setups):
        asked.append(tuple(setups))
        return list(w.signals.get(tf, []))

    monkeypatch.setattr(demo_trader, "scan", scan)
    assert demo_trader.SETUPS == ("S14", "S16", "S3", "S12", "S38", "S39", "S40", "S28", "S17")
    w.signals["4h"] = [_sig(setup="S12", target=104_500.0)]
    await w.enter()
    assert asked and all(a == demo_trader.ACTIVE_SETUPS for a in asked)
    t = (await w.store.demo_trade_list())[0]
    assert t["setup"] == "S12" and t["status"] == "open" and t["link_id"].startswith("td-S12-l-4h-BTC-")
    assert "setup:S12" in (await w.store.journal_get(t["journal_id"]))["tags"]
    assert any("Демо: вхід S12 лонг BTC/USDT" in m for m in w.msgs)
    plans = await _plans(w.store)
    assert "setup:S12" in plans[0]["tags"] and plans[0]["verdict"] == "enter"
    # the day's slots: S12's own 2 and the reserve of 3 (S3's trades above its own 2) at risk, a new S12 signal waits
    await w.store.conn.execute("DELETE FROM demo_trade")
    await w.store.conn.commit()
    for k in range(7):
        await _today(w.store, k, setup="S12" if k < 2 else "S3")
    w.venue.pos.clear()
    w.signals["4h"] = [_sig(setup="S12", target=104_500.0, ts=T0)]
    res = await w.run(T0 + H4 + 60_000)
    assert res["sent"] == 0 and res.get("skipped") == 1
    skipped = await w.store.exec_audit_list(kinds=("skipped",))
    assert skipped[0]["setup"] == "S12" and "trades at risk today" in " ".join(skipped[0]["payload"]["violations"])


def _coins(w, n: int) -> list[str]:
    """``n`` crypto coins at the same price as BTC in the fake venue's universe (the patched scan gives each the same
    signals)."""
    coins = [f"C{k}/USDT:USDT" for k in range(n)]
    for s in coins:
        w.venue.last[s], w.venue.book[s] = 100_000.0, (99_990.0, 100_010.0)

    async def turnovers():
        return [(s, 1e9 - k, "") for k, s in enumerate(coins)]

    w.venue.turnovers = turnovers
    return coins


async def test_every_setup_has_two_slots_and_the_reserve_goes_best_first(world):
    """Owner 27.10 (Q-20261025-1/2): S12 ranks first on every coin here, yet takes its 2 slots and the reserve of 3;
    S3 still gets its own 2 slots, and the skipped signals of both say why."""
    w = world
    assert (demo_trader.OWN_SLOTS, demo_trader.RESERVE_SLOTS) == (2, 3)
    assert demo_trader.DEFAULT.max_trades_per_day == demo_trader.OWN_SLOTS * len(demo_trader.SETUPS) + demo_trader.RESERVE_SLOTS

    async def rich():
        return 100_000.0  # the size caps of the guard stay out of this test

    w.venue.equity_usd = rich
    _coins(w, 9)
    w.signals["4h"] = [_sig(setup="S12", target=106_000.0), _sig(setup="S3", target=104_000.0)]
    res = await w.run()
    sent = [o[6] for o in w.venue.kinds("limit")]
    assert res["sent"] == 7 and sorted(lid.split("-")[1] for lid in sent) == ["S12"] * 5 + ["S3"] * 2
    assert {lid.split("-")[4] for lid in sent if "-S12-" in lid} == {"C0", "C1", "C2", "C3", "C4"}  # best first
    skipped = {a["link_id"]: a["payload"]["violations"] for a in await w.store.exec_audit_list(kinds=("skipped",))}
    full = [v for lid, v in skipped.items() if "-C7-" in lid or "-C8-" in lid]
    assert len(full) == 4 and all(any("slots and the reserve of 3 are taken" in x for x in v) for v in full)


async def test_slots_count_todays_trades_at_risk_and_fail_closed(world, monkeypatch):
    """Two S12 trades at risk today fill its own slots and five S3 trades the reserve; a break-even frees a slot (the
    daily-slot rule); an unreadable book keeps every setup out."""
    w = world
    await _today(w.store, 0, setup="S12")
    await _today(w.store, 1, setup="S12", status="closed", closed_ts=T0 + 3, pnl_usd=-1.0)  # a stop keeps its slot
    await _today(w.store, 2, setup="S12", be_ts=T0 + 2, be_stop=1.001)  # break-even: free
    for k in range(3, 8):
        await _today(w.store, k, setup="S3")  # S3: its 2 slots and the reserve of 3
    _coins(w, 1)
    w.signals["4h"] = [_sig(setup="S12", target=106_000.0), _sig(setup="S14", target=104_000.0)]
    res = await w.run()
    assert res["sent"] == 1 and w.venue.kinds("limit")[0][6].startswith("td-S14-l-4h-C0-")
    (sk,) = await w.store.exec_audit_list(kinds=("skipped",))
    assert sk["setup"] == "S12" and any("2 S12 trades at risk today" in x for x in sk["payload"]["violations"])
    # one S3 trade reaches break-even: a reserve slot frees and the next S12 signal takes it
    await w.store.conn.execute("UPDATE demo_trade SET be_ts = ?, be_stop = 1.001 WHERE link_id = 'd3'", (T0 + 5,))
    await w.store.conn.commit()
    before = len(w.venue.kinds("limit"))
    _coins(w, 3)
    w.signals["4h"] = [_sig(setup="S12", target=106_000.0, ts=T0)]
    res = await w.run(T0 + H4 + 60_000)
    new = [o[6] for o in w.venue.kinds("limit")[before:]]
    assert res["sent"] == 1 and len(new) == 1 and new[0].startswith("td-S12-l-4h-")

    async def broken(ctx):
        raise RuntimeError("db locked")

    monkeypatch.setattr(demo_trader, "_setup_slots", broken)
    before = len(w.venue.kinds("limit"))
    _coins(w, 4)
    w.signals["4h"] = [_sig(setup="S16", target=106_000.0, ts=T0 + H4)]
    res = await w.run(T0 + 2 * H4 + 60_000)
    assert res["sent"] == 0 and len(w.venue.kinds("limit")) == before and res["errors"] >= 1


async def test_s3_with_its_sample_keeps_its_own_slots_and_leaves_the_reserve(world, monkeypatch):
    """Owner 29.10: once S3 has 30 closed demo trades it keeps its 2 own slots, best first, but no longer takes the
    reserve, which S12 then gets in full; an unreadable sample count also keeps S3 off the reserve (fail closed)."""
    w = world
    assert demo_trader.SAMPLE_DONE == {"S3": 30}

    async def rich():
        return 100_000.0

    w.venue.equity_usd = rich
    for k in range(30):  # an earlier day's closed S3 trades: the sample, no slot today
        await _today(w.store, 100 + k, status="closed", opened_ts=T0 - 3 * 86_400_000, closed_ts=T0 - 2 * 86_400_000, pnl_usd=-1.0)
    _coins(w, 9)
    w.signals["4h"] = [_sig(setup="S3", target=106_000.0), _sig(setup="S12", target=104_000.0)]
    res = await w.run()
    sent = [o[6] for o in w.venue.kinds("limit")]
    assert res["sent"] == 7 and sorted(lid.split("-")[1] for lid in sent) == ["S12"] * 5 + ["S3"] * 2
    assert {lid.split("-")[4] for lid in sent if "-S3-" in lid} == {"C0", "C1"}  # its best two
    skipped = [a["payload"]["violations"] for a in await w.store.exec_audit_list(kinds=("skipped",)) if a["setup"] == "S3"]
    assert skipped and all(any("sample of 30 closed trades is done" in x for x in v) for v in skipped)

    assert demo_trader._setup_cap("S3", Counter({"S3": 2}), frozenset()) == []  # before the sample: the reserve is open
    assert demo_trader._setup_cap("S3", Counter({"S3": 1}), frozenset({"S3"})) == []  # own slots stay

    async def broken(ctx):
        raise RuntimeError("db locked")

    monkeypatch.setattr(demo_trader, "_sampled", broken)
    await w.store.conn.execute("DELETE FROM demo_trade")
    await w.store.conn.commit()
    for k in range(2):
        await _today(w.store, k, setup="S3")
    before = len(w.venue.kinds("limit"))
    _coins(w, 2)
    w.signals["4h"] = [_sig(setup="S3", target=106_000.0, ts=T0)]
    res = await w.run(T0 + H4 + 60_000)
    assert res["sent"] == 0 and len(w.venue.kinds("limit")) == before and res["errors"] >= 1


async def test_rare_setups_scan_the_thinner_coins_and_s3_s12_stay_on_the_5m_list(world, monkeypatch):
    """Owner 29.10 (ADR 0007 p. 8): a coin with $2M of turnover is scanned for the rare setups only, and the guard takes
    it as part of the universe; a coin under $1M is not scanned at all."""
    w = world

    def scan(b, tf, setups):
        return [x for x in w.signals.get(tf, []) if x.setup in setups]

    seen: list[tuple[str, tuple[str, ...]]] = []
    real = demo_trader._candidates

    async def spy(ctx, uni, state, core=None):
        seen.append((tuple(uni), tuple(core or ())))
        return await real(ctx, uni, state, core)

    monkeypatch.setattr(demo_trader, "scan", scan)
    monkeypatch.setattr(demo_trader, "_candidates", spy)
    thin, tiny = "THIN/USDT:USDT", "TINY/USDT:USDT"
    for s in (thin, tiny):
        w.venue.last[s], w.venue.book[s] = 100_000.0, (99_990.0, 100_010.0)

    async def turnovers():
        return [("BTC/USDT:USDT", 1e9, ""), (thin, 2e6, ""), (tiny, 5e5, "")]

    w.venue.turnovers = turnovers
    w.signals["4h"] = [_sig(setup="S12", target=104_000.0), _sig(setup="S14", target=110_000.0)]
    res = await w.run()
    ((uni, core),) = seen
    assert core == ("BTC/USDT:USDT",) and uni == ("BTC/USDT:USDT", thin) and res["universe_wide"] == 2
    entered = sorted((t["setup"], t["symbol"]) for t in await w.store.demo_trade_list())
    assert ("S14", thin) in entered and ("S12", thin) not in entered and all(s != tiny for _, s in entered)
    signals = {(x["setup"], x["symbol"]) for x in await w.store.exec_audit_list(kinds=("signal",))}
    assert ("S12", "BTC/USDT:USDT") in signals and ("S12", thin) not in signals and ("S14", thin) in signals


async def test_the_trade_row_carries_the_rule_version_of_the_placing_code(world):
    """BACKLOG demo item «б»: the trader writes the setup's version at placement (schema 35); before the first epoch
    (the fake clock is 14.10) there is none."""
    from tradedesk.analytics import setup_versions as sv

    v8 = sv.EPOCHS[7].from_ms
    assert demo_trader._version("S28", v8) == "v8" and demo_trader._version("S3", v8) == "v3"
    assert demo_trader._version("S12", v8) == "v7" and demo_trader._version("S3", sv.EPOCHS[0].from_ms - 1) is None
    w = world
    w.signals["4h"] = [_sig(setup="S14", target=110_000.0)]
    await w.enter()
    (t,) = await w.store.demo_trade_list()
    assert "version" in t and t["version"] is None


async def test_s17_trades_on_1d_only_keeps_its_own_slots_without_the_reserve_and_holds_20_days(world, monkeypatch):
    """Owner 31.10 (Q-20261031-1 «3Б», ADR 0007 p. 5): an S17 signal on 4h is ignored, on 1d it enters; with its 2 own
    slots taken it waits instead of taking the reserve; its hold is 20 days, not the 1d default of 30. S12 scans the v4
    detector again (Q-20261030-2 «1А»)."""
    assert ss.DETECTORS["S12"] is ss.s12
    assert demo_trader.hold_ms("S17", "1d") == 20 * D1 and demo_trader.hold_ms("S3", "1d") == 30 * D1
    assert demo_trader.hold_ms("S3", "4h") == 7 * D1 and demo_trader.hold_ms(None, None) == 7 * D1
    assert demo_trader._setup_cap("S17", Counter({"S17": 2}), frozenset()) and not demo_trader._setup_cap("S17", Counter({"S17": 1}))
    assert demo_trader._setup_cap("S14", Counter({"S14": 2}), frozenset()) == []  # the others still reach the reserve
    w = world

    def scan(b, tf, setups):
        return [x for x in w.signals.get(tf, []) if x.setup in setups]

    monkeypatch.setattr(demo_trader, "scan", scan)
    w.signals["4h"] = [_sig(setup="S17", target=110_000.0)]
    res = await w.run()
    assert res["sent"] == 0 and not await w.store.demo_trade_list()
    w.signals["4h"] = []
    w.signals["1d"] = [_sig(setup="S17", tf="1d", ts=T0 - D1, target=110_000.0)]
    await w.enter()
    (t,) = await w.store.demo_trade_list()
    assert t["setup"] == "S17" and t["timeframe"] == "1d" and t["status"] == "open"


def _short(setup: str, ts: int = T0 - H4) -> ss.LiveSignal:
    """A short with R:R 5 (two score points from R:R alone; the fake candles rise, so no trend point)."""
    return _sig(setup=setup, side="short", stop=102_000.0, target=90_000.0, ts=ts)


async def test_short_setups_s38_s39_are_traded_with_their_tags_under_the_same_caps(world):
    """IDEA-20261024-short-setups-demo step 3: S38 and S39 enter as shorts with their own setup tag, journal and shadow
    plan; S39 has no per-bar cap, but its own 2 slots and then the reserve of 3 (owner 27.10, Q-20261025-2): the sixth
    S39 short is skipped by them."""
    w = world
    w.signals["4h"] = [_short("S39")]
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    assert t["setup"] == "S39" and t["side"] == "short" and t["status"] == "open" and t["link_id"].startswith("td-S39-s-4h-BTC-")
    assert "setup:S39" in (await w.store.journal_get(t["journal_id"]))["tags"]
    assert any("Демо: вхід S39 шорт BTC/USDT" in m for m in w.msgs)
    assert "setup:S39" in (await _plans(w.store))[0]["tags"]
    await w.store.conn.execute("DELETE FROM demo_trade")
    await w.store.conn.commit()
    w.venue.pos.clear()
    _coins(w, 6)
    w.signals["4h"] = [_short("S39", ts=T0)]
    res = await w.run(T0 + H4 + 60_000)
    sent = [o[6] for o in w.venue.kinds("limit")[1:]]
    assert res["sent"] == 5 and all(lid.startswith("td-S39-s-4h-") for lid in sent)
    (sk,) = await w.store.exec_audit_list(kinds=("skipped",))
    assert sk["setup"] == "S39" and any("reserve of 3 are taken" in x for x in sk["payload"]["violations"])
    assert not any("per bar" in x for x in sk["payload"]["violations"])


async def test_s38_takes_at_most_two_shorts_per_4h_bar(world):
    """Owner 25.10: S38 ranks first on every coin here, yet only two of its shorts of one 4h bar enter; the other
    coins get their S3 signal, and the skipped S38 shorts say why."""
    w = world
    assert demo_trader.BAR_CAP == {"S38": 2}
    _coins(w, 5)
    w.signals["4h"] = [_short("S38"), _sig(setup="S3", target=104_000.0)]
    res = await w.run()
    sent = [o[6] for o in w.venue.kinds("limit")]
    assert res["sent"] == 5 and sorted(lid.split("-")[1] for lid in sent) == ["S3", "S3", "S3", "S38", "S38"]
    assert {lid.split("-")[4] for lid in sent if "-S38-" in lid} == {"C0", "C1"}  # the best two, then the cap
    skipped = {a["link_id"]: a["payload"]["violations"] for a in await w.store.exec_audit_list(kinds=("skipped",))}
    s38 = [v for lid, v in skipped.items() if "-S38-" in lid]
    assert len(s38) == 3 and all(any("2 S38 entries on this 4h bar = S38 cap 2 per bar" in x for x in v) for v in s38)
    assert not any("per bar" in x for lid, v in skipped.items() if "-S3-" in lid for x in v)  # other setups: no cap


async def test_s38_bar_cap_counts_the_book_and_fails_closed(world, monkeypatch):
    """Two S38 entries of a bar in the book close that bar for S38 (a break-even does not reopen it), the next bar is
    open again; an unreadable book keeps S38 out rather than uncapped, the other setups still trade."""
    w = world
    await _today(w.store, 0, setup="S38", side="short", signal_ts=T0 - H4, be_ts=T0 + 2, be_stop=0.999)
    await _today(w.store, 1, setup="S38", side="short", signal_ts=T0 - H4, status="closed", closed_ts=T0 + 3, pnl_usd=2.0)
    await _today(w.store, 2, setup="S38", side="short", signal_ts=T0 - H4, status="missed")  # never entered: not counted
    _coins(w, 2)
    w.signals["4h"] = [_short("S38")]
    res = await w.run()
    assert res["sent"] == 0 and res.get("skipped") == 2
    sk = await w.store.exec_audit_list(kinds=("skipped",))
    assert all(any("2 S38 entries on this 4h bar" in x for x in a["payload"]["violations"]) for a in sk)
    # the next 4h bar: a fresh cap of two
    _coins(w, 3)
    w.signals["4h"] = [_short("S38", ts=T0)]
    res = await w.run(T0 + H4 + 60_000)
    new = [o[6] for o in w.venue.kinds("limit")]
    assert res["sent"] == 2 and len(new) == 2 and all(lid.startswith("td-S38-s-4h-") for lid in new)

    async def broken(ctx):
        raise RuntimeError("db locked")

    monkeypatch.setattr(demo_trader, "_bar_entries", broken)
    before = len(w.venue.kinds("limit"))
    _coins(w, 4)
    w.signals["4h"] = [_short("S38", ts=T0 + H4), _sig(setup="S3", target=104_000.0, ts=T0 + H4)]
    res = await w.run(T0 + 2 * H4 + 60_000)
    new = [o[6] for o in w.venue.kinds("limit")[before:]]
    assert res["sent"] >= 1 and new and all(lid.startswith("td-S3-") for lid in new) and res["errors"] >= 1
    sk = [a for a in await w.store.exec_audit_list(kinds=("skipped",)) if a["link_id"].startswith("td-S38-") and "-C3-" in a["link_id"]]
    assert sk and any("book not read" in x for x in sk[0]["payload"]["violations"])


async def test_hard_ceiling_of_entries_per_day(world):
    w = world
    n = demo_trader.DEFAULT.max_entries_per_day
    for k in range(n):
        await _today(w.store, k, status="closed", closed_ts=T0 + 3, pnl_usd=0.0)  # no risk left, but the ceiling of entries reached
    res = await w.run()
    assert res["sent"] == 0 and f"{n} entries today = max" in str(await w.store.exec_audit_list(kinds=("skipped",)))


# ---------------------------------------------------------------- S12 v7: a limit resting at the gap's middle (owner 26.10)

REST_UNTIL = T0 + 20 * H4  # the gap bar (T0 - H4 .. T0) closes at T0; the limit lives 20 bars


def _rest(entry=99_000.0, stop=98_000.0, target=102_000.0, ts=T0 - H4) -> ss.LiveSignal:
    ind = {"atr14": 500.0, "fvg_mid": entry, "rest_until_ms": float(ts + H4 + 20 * H4)}
    return ss.LiveSignal("S12", "long", "4h", ts, entry, stop, target, "S12 лімітка заздалегідь", ind)


async def test_s12_resting_limit_waits_at_the_level_past_the_maker_window_then_fills(world):
    w = world
    w.signals["4h"] = [_rest()]
    res = await w.run()
    assert res["sent"] == 1, res
    _, sym, side, qty, stop, target, lid, px = w.venue.kinds("limit")[0]
    assert (sym, side, px, stop, target) == (BTC, "long", 99_000.0, 98_000.0, None)  # at the level, stop attached
    assert qty * (99_000 - stop + TAKER_FEE * (99_000 + stop)) <= DEFAULT.risk_usd  # sized at the level, not the price
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "pending" and t["rest_until"] == REST_UNTIL and t["entry"] == 99_000.0
    cur = await w.store.conn.execute("SELECT entry_type, expires_ts FROM trade_plan")
    plan = dict(await cur.fetchone())
    assert plan == {"entry_type": "limit", "expires_ts": (REST_UNTIL + demo_trader.MAX_HOLD_MS["4h"]) // 1000}
    assert any("лімітка заздалегідь на рівні, живе до" in m for m in w.msgs)
    # far from the price, hours past the 10-minute maker window: no re-quote, no cancel, no market rest
    for k in (1, 30, 600):
        await w.manage(w.now + k * 60_000)
    assert not w.venue.kinds("amend", "cancel", "bracket")
    assert (await w.store.demo_trade_list())[0]["status"] == "pending"
    w.venue.fill_limit(lid)
    fill_at = w.now + 2 * D1
    await w.manage(fill_at)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["fill"] == 99_000.0 and t["entry_kind"] == "maker" and t["opened_ts"] == fill_at
    assert w.venue.kinds("reduce")[0][4] == 102_000.0 and t["journal_id"]  # the target limit, the journal row


async def test_s12_resting_limit_expires_untouched_or_is_cut_by_the_kill_switch(world):
    w = world
    w.signals["4h"] = [_rest()]
    await w.run()
    lid = (await w.store.demo_trade_list())[0]["link_id"]
    await w.manage(REST_UNTIL - 60_000)
    assert not w.venue.kinds("cancel")
    await w.manage(REST_UNTIL)
    t = (await w.store.demo_trade_list())[0]
    assert ("cancel", BTC, lid) in w.venue.orders and t["status"] == "missed" and t["note"] == "the resting limit expired untouched"
    assert (await w.store.exec_audit_list(kinds=("expired",)))[0]["payload"]["limit"] == 99_000.0
    assert any("ціна до неї так і не дійшла" in m for m in w.msgs) and not t["journal_id"]
    # a new one, then the kill-switch: the resting order is not a position, so it goes at once
    await w.store.conn.execute("DELETE FROM demo_trade")
    await w.store.conn.commit()
    w.signals["4h"] = [_rest(ts=T0)]
    await w.run(T0 + H4 + 60_000)
    (w.tmp / "demo.halt").write_text("stop")
    await w.manage(T0 + H4 + 120_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "missed" and t["note"].startswith("kill-switch") and any("зупинку нових входів" in m for m in w.msgs)


async def test_s12_resting_partial_fill_starts_the_trade_at_once(world):
    w = world
    w.signals["4h"] = [_rest()]
    await w.run()
    lid = (await w.store.demo_trade_list())[0]["link_id"]
    w.venue.fill_limit(lid, qty=0.01)
    await w.manage(w.now + 3_600_000)
    t = (await w.store.demo_trade_list())[0]
    assert ("cancel", BTC, lid) in w.venue.orders and t["status"] == "open" and t["qty"] == pytest.approx(0.01)
    assert w.venue.kinds("reduce")[0][3] == pytest.approx(0.01)


async def test_s12_resting_refused_when_the_price_is_already_at_the_level(world):
    w = world
    w.venue.last[BTC] = 98_900.0  # below the long limit: post-only would take
    w.signals["4h"] = [_rest()]
    res = await w.run()
    assert res["sent"] == 0 and res.get("refused") == 1 and not w.venue.kinds("limit")
    assert "already at the resting level" in str(await w.store.exec_audit_list(kinds=("refused",)))


async def test_s12_resting_order_holds_its_slot_on_the_next_days(world):
    w = world
    w.signals["4h"] = [_rest()]
    await w.run()
    w.signals["4h"] = []
    res = await w.run(T0 + D1 + 60_000)  # the next UTC day: still on the book, still one of the day's slots
    assert res["trades_today"] == 1 and res["entries_today"] == 1
    t = (await w.store.demo_trade_list())[0]
    assert demo_trader._today(t, T0 + D1) and not demo_trader._today({**t, "status": "missed"}, T0 + D1)


async def test_demo_funds_request_is_usdt_add_only_and_capped():
    sent = []

    async def apply(params):
        sent.append(params)
        return {"retCode": 0}

    ex = SimpleNamespace(
        options={"enableDemoTrading": True},
        hostname="bybit.com",
        urls={"api": {"private": "https://api-demo.{hostname}"}},
        privatePostV5AccountDemoApplyMoney=apply,
    )
    c = BybitDemo("k", "s", factory=lambda k, s: ex)
    assert (await c.apply_demo_funds(40_250.7))["retCode"] == 0
    assert sent == [{"adjustType": 0, "utaDemoApplyMoney": [{"coin": "USDT", "amountStr": "40250"}]}]
    for bad in (0, -5, bybit_demo.DEMO_FUNDS_MAX + 1):
        with pytest.raises(ValueError):
            await c.apply_demo_funds(bad)
    assert len(sent) == 1


def test_s28_takes_signals_from_score_1_the_rest_from_2():
    """Owner 10.11 (ADR 0007 addition 10.11): S28's fixed 2R target never earns an R:R point."""
    assert demo_trader.min_score("S28") == 1
    assert all(demo_trader.min_score(s) == demo_trader.MIN_SCORE == 2 for s in demo_trader.SETUPS if s != "S28")


def test_capacity_limits_follow_adr_0007_addition_10_11():
    from tradedesk.execution.guard import DEFAULT

    assert DEFAULT.max_open_positions == 25 and DEFAULT.max_open_risk_usd == 25 * DEFAULT.risk_usd == 2500.0
    assert DEFAULT.max_trades_per_day == 21 and DEFAULT.daily_max_loss_usd == 2100.0  # the day's limits are unchanged


async def test_fill_closed_before_the_next_step_is_booked_with_its_pnl(world):
    """Review 2026-12-05, finding 1 (S12 HYPE 22.11): the limit fills and the stop hits before the minute job looks. It
    was 'missed' with no P&L; now the trade is booked from the order's fill and settled from closed-pnl at once."""
    w = world
    await w.run()
    t = (await w.store.demo_trade_list())[0]
    w.venue.fill_limit(t["link_id"])
    w.venue.pos.pop(BTC)  # the stop took it before the next step
    loss = -t["risk_usd"]
    w.venue.pnl_rows = [
        {"closedPnl": str(loss), "avgEntryPrice": "99990", "avgExitPrice": str(t["stop"]), "updatedTime": str(w.now + 90_000)}
    ]
    await w.manage(w.now + 120_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "closed" and t["pnl_usd"] == pytest.approx(loss) and t["r_multiple"] == pytest.approx(-1.0, abs=0.01)
    assert t["exit_reason"] == "stop" and t["fill"] == 99_990.0 and "no position at the next step" in t["note"]
    assert t["closed_ts"] == w.now + 90_000  # the venue's close time, not the step's (finding 6)
    assert t["journal_id"] and (await w.store.journal_get(t["journal_id"]))["status"] == "closed"
    assert not w.venue.kinds("reduce")  # no target for a position that is gone
    assert any("закрито S14" in m and "стоп" in m for m in w.msgs)


async def test_fill_with_no_position_and_no_close_yet_waits_instead_of_missed(world):
    w = world
    await w.run()
    t = (await w.store.demo_trade_list())[0]
    w.venue.fill_limit(t["link_id"])
    w.venue.pos.pop(BTC)  # the venue shows the position late, or the close is not reported yet
    await w.manage(w.now + 120_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["gone_ts"] and t["qty"] > 0  # not 'missed': the hourly cycle settles it later


async def test_kill_switch_cancels_a_working_maker_entry(world):
    """Review 2026-12-05, finding 2: the kill-switch stopped the resting S12 limit, but a maker entry in its 10-minute
    window still re-quoted and went to the market."""
    w = world
    await w.run()
    lid = (await w.store.demo_trade_list())[0]["link_id"]
    (w.tmp / "demo.halt").write_text("stop")
    w.venue.book[BTC] = (100_190.0, 100_210.0)  # would re-quote without the switch
    await w.manage(w.now + orders.ENTRY_WAIT_MS + 60_000)  # and would go to the market after the window
    t = (await w.store.demo_trade_list())[0]
    assert ("cancel", BTC, lid) in w.venue.orders and not w.venue.kinds("amend", "bracket")
    assert t["status"] == "missed" and t["note"].startswith("kill-switch")
    assert any("зупинку нових входів" in m for m in w.msgs)


async def test_kill_switch_keeps_the_filled_part_of_an_entry(world):
    w = world
    await w.run()
    t = (await w.store.demo_trade_list())[0]
    w.venue.fill_limit(t["link_id"], qty=0.01)
    (w.tmp / "demo.halt").write_text("stop")
    await w.manage(w.now + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["qty"] == pytest.approx(0.01) and not w.venue.kinds("bracket")


async def test_lost_answer_is_resolved_by_the_minute_job(world):
    """Review 2026-12-05, finding 4: 'unknown' waited for the hourly cycle."""
    w = world
    w.venue.fail, w.venue.place_lands = ccxt.RequestTimeout("timeout"), True
    await w.run()
    w.venue.fail = None
    await w.manage(w.now + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["fill"] == 99_990.0


async def test_hourly_cycle_puts_back_a_lost_target_and_stop(world):
    """Review 2026-12-05, finding 3: nobody checked the target and the stop after the entry."""
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list())[0]
    await w.store.demo_trade_update(t["link_id"], tp_link=None)  # e.g. the process died between 'open' and the target
    w.venue.pos[BTC]["stopLossPrice"] = None  # the venue dropped the stop
    w.signals["4h"] = []
    n_reduce = len(w.venue.kinds("reduce"))
    await w.run(w.now + 3_600_000)
    t = (await w.store.demo_trade_list())[0]
    assert len(w.venue.kinds("reduce")) == n_reduce + 1 and t["tp_link"]
    assert w.venue.pos[BTC]["stopLossPrice"] == t["stop"]
    assert await w.store.exec_audit_list(kinds=("restored",))
    assert any("бракувало" in m for m in w.msgs)
    await w.run(w.now + 7_200_000)  # all in place: nothing more
    assert len(w.venue.kinds("reduce")) == n_reduce + 1


async def test_position_without_a_row_is_reported_once_a_day(world):
    """Review 2026-12-05, finding 5: a position the book does not explain only blocked its coin, silently."""
    w = world
    w.signals["4h"] = []
    w.venue.pos[ETH] = {"symbol": ETH, "contracts": 1.0, "entryPrice": 3_000.0, "markPrice": 3_000.0, "side": "short"}
    await w.run()
    await w.run(w.now + 3_600_000)
    rows = await w.store.exec_audit_list(kinds=("untracked",))
    assert len(rows) == 1 and rows[0]["symbol"] == ETH
    assert sum("трейдер її не веде" in m for m in w.msgs) == 1
    assert not w.venue.kinds("close", "reduce")  # it is reported, never touched


async def _chase_to_market(w, maker_qty=0.0, fail=None, lands=False):
    """Re-quote once, optionally fill part of the limit, then let the window run out: the rest goes to the market."""
    await w.run()
    t = (await w.store.demo_trade_list())[0]
    w.venue.book[BTC] = (100_190.0, 100_210.0)
    await w.manage(w.now + 60_000)
    if maker_qty:
        w.venue.fill_limit(t["link_id"], qty=maker_qty)
    w.venue.fail, w.venue.place_lands = fail, lands
    await w.manage(w.now + orders.ENTRY_WAIT_MS + 60_000)
    w.venue.fail, w.venue.place_lands = None, False
    assert w.venue.kinds("bracket"), "the rest should have gone to the market"
    return t["link_id"], orders.ENTRY_WAIT_MS + 60_000


async def test_refused_market_rest_with_nothing_filled_is_missed_not_a_phantom_trade(world):
    """Trader review of PR #1870: a market rest the venue refused (10001, BILL / BEAT / HUMA) was booked 'open' with the
    planned size. Now nothing filled → 'pending' within the grace, then 'missed', no journal, the coin is free."""
    w = world
    lid, at = await _chase_to_market(w, fail=ccxt.InvalidOrder("10001 max_qty"))
    await w.manage(w.now + at + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "pending" and not t["journal_id"]  # the venue may still show it within the grace
    await w.manage(w.now + at + demo_trader.UNKNOWN_GRACE_MS + 120_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "missed" and "refused the market rest" in t["note"] and not t["journal_id"]
    assert not await w.store.exec_audit_list(kinds=("filled",))
    assert any("ринковий добір" in m and "нічого не куплено" in m for m in w.msgs)


async def test_refused_market_rest_after_a_maker_part_books_only_the_part(world):
    w = world
    lid, at = await _chase_to_market(w, maker_qty=0.004, fail=ccxt.InvalidOrder("10001 max_qty"))
    w.venue.pos.pop(BTC)  # the stop took the part before the next step
    await w.manage(w.now + at + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert t["status"] == "open" and t["qty"] == pytest.approx(0.004) and t["fill"] == pytest.approx(100_190.0)


async def test_filled_market_rest_after_a_maker_part_books_the_sum(world):
    w = world
    # the rest filled, its answer was lost
    lid, at = await _chase_to_market(w, maker_qty=0.004, fail=ccxt.RequestTimeout("timeout"), lands=True)
    em = next(o for o in w.venue.kinds("bracket"))[6]
    rest = float(w.venue.by_link[em]["cumExecQty"])
    w.venue.pos.pop(BTC)
    await w.manage(w.now + at + 60_000)
    t = (await w.store.demo_trade_list())[0]
    assert rest > 0 and t["status"] == "open" and t["qty"] == pytest.approx(0.004 + rest)
    px_m = float(w.venue.by_link[em]["avgPrice"])
    assert t["fill"] == pytest.approx((0.004 * 100_190.0 + rest * px_m) / (0.004 + rest))


async def test_brackets_are_not_restored_on_a_position_of_the_other_side(world):
    """Trader review of PR #1870 (non-blocking): a position on the other side is not the trade's; ``_untracked`` reports it."""
    w = world
    await w.enter()
    t = (await w.store.demo_trade_list(("open",)))[0]
    other = {"buy": "sell", "sell": "buy", "Buy": "Sell", "Sell": "Buy", "long": "short", "short": "long"}[t["side"]]
    w.venue.pos[BTC].update(side=other, stopLossPrice=None)
    w.venue.stops.clear()
    await w.run(w.now + 3_600_000)
    assert not w.venue.stops


def test_s3_is_retired_from_scanning_but_keeps_its_slot_arithmetic():
    # Owner 2026-12-29 (Q-20261221-1, answer 2): S3 opens nothing new; the guard's daily cap and the slot split stay.
    assert demo_trader.RETIRED == frozenset({"S3"})
    assert "S3" in demo_trader.SETUPS and "S3" not in demo_trader.ACTIVE_SETUPS and "S3" not in demo_trader.WIDE_SETUPS
    assert demo_trader.ACTIVE_SETUPS == ("S14", "S16", "S12", "S38", "S39", "S40", "S28", "S17")
