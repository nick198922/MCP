"""``BinanceSpot.agg_trades_range``: REST ``/api/v3/aggTrades`` paging for a recent window (Savage detector, slice 3).

The mock exchange serves the 20 contiguous real BTCUSDT spot trades around 09:25 ET on 2026-12-18
(``fixtures/binance_spot_aggtrades_2026-12-18.json``) by time (``startTime``/``endTime``, both inclusive) or by
``fromId``, as Binance does; ``AGG_PAGE`` is cut to 3 so the walk takes several pages.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers import binance_spot as bs
from tradedesk.providers.binance_spot import BinanceSpot

FX = json.loads((Path(__file__).parent / "fixtures" / "binance_spot_aggtrades_2026-12-18.json").read_text())
ROWS = FX["rows"]
PRE_OPEN = FX["pre_open_ms"]
H = 3_600_000


def exchange(rows: list[dict], calls: list[dict], fail_on: int | None = None):
    def handler(req: httpx.Request) -> httpx.Response:
        q = dict(req.url.params)
        calls.append(q)
        if fail_on is not None and len(calls) == fail_on:
            return httpx.Response(503, text="down")
        n = int(q["limit"])
        if "fromId" in q:
            page = [r for r in rows if r["a"] >= int(q["fromId"])][:n]
        else:
            page = [r for r in rows if int(q["startTime"]) <= r["T"] <= int(q["endTime"])][:n]
        return httpx.Response(200, json=page)

    return handler


def spot(handler) -> BinanceSpot:
    return BinanceSpot(Http("binance_spot", "https://x.test", rate=1000, burst=1000, retries=0, transport=httpx.MockTransport(handler)))


@pytest.fixture(autouse=True)
def small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bs, "AGG_PAGE", 3)


async def test_walks_by_time_then_from_id_and_stops_at_the_window_end() -> None:
    calls: list[dict] = []
    f = await spot(exchange(ROWS, calls)).agg_trades_range("BTCUSDT", ROWS[0]["T"], PRE_OPEN)
    want = [r for r in ROWS if r["T"] < PRE_OPEN]
    assert len(want) == 12 and f.data["ts_ms"].tolist() == [r["T"] for r in want]
    assert f.data["price"].tolist() == [float(r["p"]) for r in want] and f.data["qty"].tolist() == [float(r["q"]) for r in want]
    assert f.data["is_buyer_maker"].tolist() == [r["m"] for r in want]
    # Page 1 by time (endTime inclusive, so end - 1), then fromId; page 5 reaches 09:25 ET and ends the walk.
    assert calls[0] == {"symbol": "BTCUSDT", "startTime": str(ROWS[0]["T"]), "endTime": str(PRE_OPEN - 1), "limit": "3"}
    assert [c.get("fromId") for c in calls[1:]] == [str(ROWS[i]["a"]) for i in (3, 6, 9, 12)]
    assert f.evidence.args["pages"] == 5 and f.evidence.provider == "binance_spot"


async def test_an_hour_without_trades_moves_on_and_the_newest_trade_ends_the_walk() -> None:
    calls: list[dict] = []
    end = ROWS[-1]["T"] + 1  # past the newest trade the exchange has
    f = await spot(exchange(ROWS, calls)).agg_trades_range("BTCUSDT", ROWS[0]["T"] - 2 * H, end)
    assert f.data["ts_ms"].tolist() == [r["T"] for r in ROWS]
    assert [c.get("startTime") for c in calls[:3]] == [str(ROWS[0]["T"] - 2 * H), str(ROWS[0]["T"] - H), str(ROWS[0]["T"])]
    assert len(calls) == 3 + 6  # two empty hours, then 20 trades in pages of 3 (the last one short)


async def test_a_short_page_by_time_inside_the_window_goes_on_by_from_id() -> None:
    """A 2 h window whose first hour holds only 2 trades: the by-time page is short but ``slice_end`` is before the
    window end, so the walk goes on by ``fromId`` into the second hour instead of ending with 2 trades (review
    2026-12-20 slice 3, item 5)."""
    rows = ROWS[:2] + [{**r, "T": r["T"] + H} for r in ROWS[2:]]  # ids stay contiguous, 18 trades move an hour on
    start = ROWS[0]["T"]
    calls: list[dict] = []
    f = await spot(exchange(rows, calls)).agg_trades_range("BTCUSDT", start, start + 2 * H)
    assert f.data["ts_ms"].tolist() == [r["T"] for r in rows] and len(rows) == 20
    assert calls[0]["startTime"] == str(start) and calls[0]["endTime"] == str(start + H - 1)  # 2 trades, short
    # Then only fromId pages: 18 trades in 6 full pages of 3 and an empty one (no newer trade) that ends the walk.
    assert [c.get("fromId") for c in calls[1:]] == [str(rows[i]["a"]) for i in (2, 5, 8, 11, 14, 17)] + [str(rows[-1]["a"] + 1)]
    assert not any("startTime" in c for c in calls[1:]) and f.evidence.args["pages"] == 8


@pytest.mark.parametrize(("fail_on", "max_pages", "reason"), [(2, bs.AGG_MAX_PAGES, "backend_error"), (None, 2, "data_unavailable")])
async def test_a_failed_later_page_or_too_many_pages_raise_instead_of_a_partial_block(
    fail_on: int | None, max_pages: int, reason: str
) -> None:
    with pytest.raises(ProviderError) as e:
        await spot(exchange(ROWS, [], fail_on)).agg_trades_range("BTCUSDT", ROWS[0]["T"], PRE_OPEN, max_pages=max_pages)
    assert e.value.reason == reason


@pytest.mark.parametrize(
    "body",
    [
        [ROWS[0], {**ROWS[1], "p": "NaN"}],
        [ROWS[0], {**ROWS[1], "q": "0"}],
        [ROWS[0], {**ROWS[1], "m": "true"}],
        [ROWS[0], {**ROWS[1], "T": True}],
        [ROWS[0], {**ROWS[1], "p": True}],  # float(True) would be a price of 1.0
        [ROWS[0], {**ROWS[1], "q": True}],
        [ROWS[0], {**ROWS[1], "p": 44200.5}],  # Binance sends strings; a number is another shape
        [ROWS[0], {k: v for k, v in ROWS[1].items() if k != "a"}],
        [ROWS[0], [1, 2, 3]],
        {"code": -1121, "msg": "Invalid symbol."},
    ],
)
async def test_a_malformed_answer_is_a_backend_error(body: object) -> None:
    with pytest.raises(ProviderError) as e:
        await spot(lambda req: httpx.Response(200, json=body)).agg_trades_range("BTCUSDT", ROWS[0]["T"], PRE_OPEN)
    assert e.value.reason == "backend_error"


async def test_ids_that_do_not_advance_or_skip_and_a_bad_window_raise() -> None:
    def stuck(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=ROWS[:3])  # the same page whatever fromId says

    with pytest.raises(ProviderError, match="ids are not contiguous"):
        await spot(stuck).agg_trades_range("BTCUSDT", ROWS[0]["T"], PRE_OPEN)
    # A gap, between pages (the fromId page starts later than asked) or inside one, is an incomplete block.
    for rows in (ROWS[:3] + ROWS[4:], ROWS[:1] + ROWS[2:]):
        with pytest.raises(ProviderError, match="ids are not contiguous"):
            await spot(exchange(rows, [])).agg_trades_range("BTCUSDT", ROWS[0]["T"], PRE_OPEN)
    with pytest.raises(ProviderError) as e:
        await spot(stuck).agg_trades_range("BTCUSDT", PRE_OPEN, PRE_OPEN)
    assert e.value.reason == "config"
