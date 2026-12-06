"""perps_funding_history when a venue changes a symbol's funding interval inside the window (BACKLOG, critic of item 572).

Real sample: Binance BIGTIME/USDT:USDT, 31 days fetched 2026-12-06 (tests/fixtures/binance_funding_history_BIGTIME_2026-12-06.json):
121 gaps of 4 h, 106 of 1 h, one 2 h gap at the 1 h -> 4 h switch, 27 of 4 h, 43 of 1 h. Before the fix the median gap
(2 h, a gap no payment ran at) was reported as `interval_hours`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conftest import FakeEx, make_transports
from tradedesk.analytics.derivatives import detect_interval_hours, funding_cadences, summarise_funding_history
from tradedesk.config import Settings
from tradedesk.runtime import Runtime

H = 3_600_000
T0 = 1_790_000_000_000
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "binance_funding_history_BIGTIME_2026-12-06.json").read_text())
ROWS = FIXTURE["rows"]


def _steps(start: int, hours: float, n: int, rate: float) -> list[dict]:
    """``n`` payments ``hours`` apart starting one interval after ``start``."""
    step = int(hours * H)
    return [{"ts_ms": start + (i + 1) * step, "rate": rate} for i in range(n)]


# ---------- funding_cadences (pure) ----------
def test_cadences_single_interval_with_jitter_and_a_hole():
    ts = [T0 + i * 8 * H + (i % 3) for i in range(30)]  # ms jitter like Binance's fundingTime
    assert funding_cadences(ts) == [8.0]
    holed = ts[:10] + ts[11:]  # one missing payment = one 16 h gap, not an interval
    assert funding_cadences(holed) == [8.0]


def test_cadences_switch_with_an_odd_gap():
    four = [T0 + i * 4 * H for i in range(10)]
    one = [four[-1] + (i + 1) * H for i in range(10)]
    back = [one[-1] + 2 * H + i * 4 * H for i in range(10)]  # one 2 h gap at the switch back, then 4 h
    assert funding_cadences(four + one + back) == [4.0, 1.0, 4.0]
    assert funding_cadences(four[:3]) == []  # two gaps: too short to call an interval
    assert funding_cadences([]) == [] and funding_cadences([T0]) == []


# ---------- summarise_funding_history ----------
def test_summary_regular_series_unchanged():
    rows = _steps(T0, 8.0, 90, 0.0001)
    s = summarise_funding_history(rows)
    assert s["interval_hours"] == 8.0 and s["intervals_hours"] == [8.0]
    assert s["carry_annualized"] == pytest.approx(0.0001 * 3 * 365, rel=1e-12)


def test_summary_mixed_series_reports_latest_interval_and_exact_carry():
    r = 0.0001  # per 4 h; then r / 4 per 1 h: the same income per day
    four = _steps(T0, 4.0, 40, r)
    one = _steps(four[-1]["ts_ms"], 1.0, 50, r / 4)  # more 1 h gaps than 4 h ones: the median would be 1 h
    s = summarise_funding_history(four + one)
    assert s["intervals_hours"] == [4.0, 1.0]
    assert s["interval_hours"] == 1.0
    # sum of payments 40 r + 50 r / 4 over (39 * 4 + 50) h + the first payment's own 4 h = 210 h -> r / 4 per hour
    assert s["carry_annualized"] == pytest.approx(r / 4 * 8760, rel=1e-12)
    assert s["latest_annualized"] == pytest.approx(r / 4 * 8760, rel=1e-12)


def test_summary_right_after_a_switch_reports_the_latest_payment_interval():
    """OKX BIGTIME live 2026-12-06: 1 h payments, then one 4 h payment of about four hourly rates. The new 4 h interval
    has no 3-gap run yet, so `intervals_hours` still ends at 1 h, but `interval_hours` matches `latest_annualized`."""
    r = 0.0001
    four = _steps(T0, 4.0, 20, r)
    one = _steps(four[-1]["ts_ms"], 1.0, 20, r / 4)
    last = _steps(one[-1]["ts_ms"], 4.0, 1, r)
    s = summarise_funding_history(four + one + last)
    assert s["intervals_hours"] == [4.0, 1.0]
    assert s["interval_hours"] == 4.0
    assert s["latest_annualized"] == pytest.approx(r / 4 * 8760, rel=1e-12)
    # the given interval (Hyperliquid passes 1.0) is kept as is
    assert summarise_funding_history(four + one + last, interval_hours=1.0)["interval_hours"] == 1.0


def test_summary_on_the_real_bigtime_sample():
    entries = [{"ts_ms": x["timestamp"], "rate": x["fundingRate"]} for x in ROWS]
    assert len(entries) == 299
    # the bug the BACKLOG item saw: the median gap is the single 2 h switch gap
    assert detect_interval_hours(entries) == pytest.approx(2.0, abs=1e-5)
    s = summarise_funding_history(entries)
    assert s["intervals_hours"] == [4.0, 1.0, 4.0, 1.0]
    assert s["interval_hours"] == 1.0
    total = sum(x["rate"] for x in entries)
    span_h = (entries[-1]["ts_ms"] - entries[0]["ts_ms"]) / H + 4.0  # the series starts at 4 h
    assert s["carry_annualized"] == pytest.approx(total * 8760 / span_h, rel=1e-9)
    last_gap_h = (entries[-1]["ts_ms"] - entries[-2]["ts_ms"]) / H
    assert last_gap_h == pytest.approx(1.0, abs=1e-5)
    assert s["latest_annualized"] == pytest.approx(entries[-1]["rate"] * 8760 / last_gap_h, rel=1e-12)


# ---------- the tool ----------
class _Bigtime(FakeEx):
    """Binance serves the real BIGTIME rows (first `limit` rows from `since`, like the venue); other venues as FakeEx."""

    async def fetch_funding_rate_history(self, symbol, since=None, limit=500, params=None):
        if self.id != "binanceusdm" or not symbol.startswith("BIGTIME/"):
            return await super().fetch_funding_rate_history(symbol, since, limit, params)
        return [{"symbol": symbol, **x} for x in ROWS if x["timestamp"] >= (since or 0)][:limit]


async def _call(state, base: str, now: datetime) -> dict:
    from mcp import Client

    from tradedesk.server import build_server

    rt = Runtime(
        Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=""),
        transports=make_transports(state),
        exchange_factory=_Bigtime,
    )
    rt.now = lambda: now
    try:
        srv, _ = build_server(rt)
        async with Client(srv) as c:
            res = await c.call_tool(
                "perps_funding_history", {"base": base, "exchanges": ["binanceusdm"], "include_hyperliquid": False, "days_back": 31}
            )
        return res.structured_content
    finally:
        await rt.aclose()


async def test_tool_regular_interval_has_no_switch_warning(state):
    from conftest import NOW

    env = await _call(state, "BTC", NOW)
    assert env["ok"]
    row = env["data"]["venues"][0]
    assert row["interval_hours"] == 8.0 and row["intervals_hours"] == [8.0]
    assert not any("funding interval changed" in w for w in env["warnings"])


async def test_tool_mixed_interval_warns_and_reports_latest_interval(state):
    now = datetime.fromtimestamp((ROWS[-1]["timestamp"] + 30 * 60_000) / 1000, tz=UTC)
    env = await _call(state, "BIGTIME", now)
    assert env["ok"]
    row = env["data"]["venues"][0]
    assert row["count"] == 299
    assert row["interval_hours"] == 1.0
    assert row["intervals_hours"] == [4.0, 1.0, 4.0, 1.0]
    warn = [w for w in env["warnings"] if "funding interval changed" in w]
    assert len(warn) == 1
    assert "binanceusdm BIGTIME/USDT:USDT" in warn[0] and "4h -> 1h -> 4h -> 1h" in warn[0]
    assert "z_score_latest" in warn[0] and "carry_annualized" in warn[0]
