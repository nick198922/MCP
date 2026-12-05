"""analytics.liquidation_feed: the staleness note of an empty liquidations_summary window (BACKLOG 6.53)."""

from __future__ import annotations

from tradedesk.analytics.liquidation_feed import (
    COVERAGE_GAP_FRAC,
    COVERAGE_GAP_MIN_S,
    JOURNAL_LAG_S,
    LINK_DOWN_AFTER_S,
    STALE_AFTER_S,
    coverage_note,
    empty_window_note,
    journal_exchanges,
    link_coverage,
    link_down,
)

NOW_TS = 1_796_464_800  # 2026-12-05 10:00 UTC, an hour start


def _note(age: int, link_hour_ts: int | None = None, window_s: int = 600) -> str | None:
    return empty_window_note(now_ts=NOW_TS, window_s=window_s, last_row_ts=NOW_TS - age, link_hour_ts=link_hour_ts, scope="venue 'bybit'")


def test_journal_exchanges():
    assert journal_exchanges(None) is None and journal_exchanges("") is None
    assert journal_exchanges("binanceusdm") == ("binance",) and journal_exchanges("okx") == ("okx",)
    assert journal_exchanges("deribit") == ()


def test_rows_only_threshold():
    assert _note(STALE_AFTER_S) is None  # Bybit's longest venue-wide gap was 2.8 h: 6 h is not crossed by a quiet market
    w = _note(STALE_AFTER_S + 1)
    assert w is not None and w.startswith("No liquidation stored for venue 'bybit' for 6.0 h (newest row at 2026-12-05 03:59 UTC)")
    assert "cannot be told apart from rows alone" in w
    assert "for 3.0 days" in (_note(3 * 86400) or "")


def test_row_inside_the_window_is_silent():
    # Only the symbol filter is quiet: the venue has a row inside the window and the journal does not show the link down
    # (a row newer than the journal's hour means its write failed, not the stream).
    assert _note(500, link_hour_ts=NOW_TS - 10 * 3600) is None
    assert _note(86_400, window_s=86_400) is None
    assert _note(20 * 3600, link_hour_ts=NOW_TS - 3600, window_s=86_400) is None


def test_row_inside_the_window_with_link_down_warns():
    # Review blocker 2: a 24 h window with a symbol filter, the venue's newest row 20 h ago, no open link for 18 h. The
    # row being inside the window does not make the window covered.
    w = _note(20 * 3600, link_hour_ts=NOW_TS - 19 * 3600, window_s=86_400)
    assert w is not None and w.startswith("The window is not fully covered for venue 'bybit'")
    assert "no open link after 2026-12-04 16:00 UTC" in w and "looks stopped" in w and "not covered" in w
    assert "No liquidation stored" not in w


def test_journal_link_down():
    old_hour = NOW_TS - 3 * 3600 - 1  # its end is 2 h + 1 s ago
    w = _note(LINK_DOWN_AFTER_S + 1, link_hour_ts=old_hour)
    assert w is not None and "looks stopped" in w and "no open link after" in w
    assert _note(LINK_DOWN_AFTER_S + 1, link_hour_ts=NOW_TS - 3 * 3600) is None  # end exactly 2 h ago: not yet
    # Rows newer than the journal (its write failing) are not called a stopped collector.
    assert _note(LINK_DOWN_AFTER_S, link_hour_ts=old_hour) is None


def test_journal_link_up_and_no_rows():
    assert _note(STALE_AFTER_S, link_hour_ts=NOW_TS - 3600) is None
    w = _note(STALE_AFTER_S + 1, link_hour_ts=NOW_TS - 3600)
    assert w is not None and "quiet market" in w and "looks stopped" not in w
    assert "as measured 2026-12-05" in w


def test_journal_newest_hour_is_not_coverage_of_the_gap():
    # Review blocker 1: a row 20 h old and only the current hour in the journal (the collector just came back after a
    # 20 h stop). The note must not conclude the stream was up through the gap.
    w = _note(20 * 3600, link_hour_ts=NOW_TS)
    assert w is not None and w.startswith("No liquidation stored for venue 'bybit' for 20.0 h")
    assert "stream was up" not in w and "link open in the hour from 2026-12-05 10:00 UTC" in w
    assert "does not show whether the link was open through the rest of the gap" in w
    assert "has just come back" in w and "cannot be told apart" in w


# ---------- link_coverage / coverage_note (item 565) ----------

H = 3600
EXCHANGES = ("binance", "bybit", "okx")


def _cov(now_ts, window_s, hours, first=None, exchanges=EXCHANGES):
    first = first if first is not None else dict.fromkeys(exchanges, now_ts - 30 * 86400)
    return {c["exchange"]: c for c in link_coverage(now_ts=now_ts, window_s=window_s, exchanges=exchanges, first_hour=first, hours=hours)}


def _full(ex, start, end, connected=3600.0):
    return [(ex, h, connected) for h in range(start, end, H)]


def test_link_down_is_the_stop_condition_of_the_note():
    old_hour = NOW_TS - 3 * H - 1
    assert link_down(now_ts=NOW_TS, last_row_ts=NOW_TS - LINK_DOWN_AFTER_S - 1, link_hour_ts=old_hour)
    assert not link_down(now_ts=NOW_TS, last_row_ts=NOW_TS - LINK_DOWN_AFTER_S, link_hour_ts=old_hour)
    assert not link_down(now_ts=NOW_TS, last_row_ts=NOW_TS - 5 * H, link_hour_ts=NOW_TS - 3 * H)
    assert not link_down(now_ts=NOW_TS, last_row_ts=0, link_hour_ts=None)


def test_healthy_collector_with_hourly_restarts_is_silent():
    # 24 h at 10:30 UTC; every hour 3,550 s connected (an hourly restart costs ~50 s since 2026-12-04), the current hour
    # journaled up to 10:20. The newest 15 min are pending, not counted as down.
    now = NOW_TS + 1800
    hours = [(ex, h, 3550.0) for ex in EXCHANGES for h in range(NOW_TS - 24 * H, NOW_TS, H)]
    hours += [(ex, NOW_TS, 1200.0) for ex in EXCHANGES]
    cov = _cov(now, 86_400, hours)
    c = cov["bybit"]
    assert c["checked_s"] == 86_400 - JOURNAL_LAG_S and c["pending_s"] == JOURNAL_LAG_S and c["unknown_s"] == 0
    # 10:30-11:00 of yesterday: 1,800 s of its 3,550; 23 whole hours; 10:00-10:15 today: 900 s of its 1,200.
    assert c["connected_s"] == 1800 + 23 * 3550 + 900 and c["not_connected_s"] == 1150
    assert abs(c["connected_fraction"] - 84_350 / 85_500) < 1e-4
    assert coverage_note(cov.values()) is None


def test_stream_down_for_hours_then_back_is_named_per_exchange():
    # The case of item 565: Bybit down 02:00-08:00 inside a 24 h window, back since; Binance and OKX up all along. The
    # staleness note only sees the newest connected hour (the current one), so it is silent.
    now = NOW_TS + 1800
    up = [(ex, h, 3550.0) for ex in ("binance", "okx") for h in range(NOW_TS - 24 * H, NOW_TS + H, H)]
    bybit = [("bybit", h, 3550.0) for h in range(NOW_TS - 24 * H, NOW_TS + H, H) if not NOW_TS - 8 * H <= h < NOW_TS - 2 * H]
    assert empty_window_note(now_ts=now, window_s=86_400, last_row_ts=now - 3 * H, link_hour_ts=NOW_TS, scope="any venue") is None
    cov = _cov(now, 86_400, up + bybit)
    assert cov["bybit"]["not_connected_s"] >= 6 * H and cov["binance"]["not_connected_s"] < COVERAGE_GAP_MIN_S
    w = coverage_note(cov.values())
    assert w is not None and "bybit 6.2 h of 23.8 h checked" in w and "binance" not in w and "okx" not in w
    assert "not a quiet market" in w and "lower bound" in w and "unknown, not down" in w and "newest 15 min" in w


def test_threshold_needs_an_hour_and_a_fifth_of_the_checked_span():
    window = 5 * H + JOURNAL_LAG_S  # checked: 04:45 .. 09:45 = 5 h
    hours = _full("okx", NOW_TS - 6 * H, NOW_TS)
    gap = [r for r in hours if r[1] != NOW_TS - 4 * H]  # 06:00 missing: 3,600 s of 18,000 = 20 %
    cov = _cov(NOW_TS, window, gap, exchanges=("okx",))
    assert cov["okx"]["checked_s"] == 5 * H and cov["okx"]["not_connected_s"] == 3600
    assert "okx 1.0 h of 5.0 h checked" in (coverage_note(cov.values()) or "")
    almost = [*gap, ("okx", NOW_TS - 4 * H, 1.0)]
    assert coverage_note(_cov(NOW_TS, window, almost, exchanges=("okx",)).values()) is None
    # One hour down in a 24 h window (4 %) is under the 20 % share.
    day = [r for r in _full("okx", NOW_TS - 25 * H, NOW_TS) if r[1] != NOW_TS - 4 * H]
    cov = _cov(NOW_TS, 86_400, day, exchanges=("okx",))
    assert cov["okx"]["not_connected_s"] == 3600 and coverage_note(cov.values()) is None


def test_unknown_before_the_journal_and_without_one_never_warns():
    now = NOW_TS + 1800
    hours = _full("binance", NOW_TS - 3 * H, NOW_TS + H)
    cov = _cov(now, 86_400, hours, first={"binance": NOW_TS - 3 * H})  # bybit / okx: no journal at all
    b = cov["binance"]
    assert b["unknown_s"] == 86_400 - 3 * H - 1800 and b["checked_s"] == 3 * H + 1800 - JOURNAL_LAG_S
    assert b["not_connected_s"] == 0 and b["connected_fraction"] == 1.0
    for ex in ("bybit", "okx"):
        assert cov[ex] == {
            "exchange": ex, "checked_s": 0, "connected_s": 0, "not_connected_s": 0, "unknown_s": 86_400, "pending_s": 0,
            "connected_fraction": None, "down_run_h": 0, "down_run_from_ts": None,
        }  # fmt: skip
    assert coverage_note(cov.values()) is None
    # A short window lies inside the journal lag: nothing checked, all pending.
    short = _cov(now, 600, hours)["binance"]
    assert short["checked_s"] == 0 and short["pending_s"] == 600 and short["connected_fraction"] is None


def test_partial_hours_are_capped_and_bad_rows_skipped():
    # The window's first hour overlaps it by 600 s: its 3,600 s count for 600 (connected time is not placed in the hour).
    now, window = NOW_TS + JOURNAL_LAG_S, H + 600 + JOURNAL_LAG_S  # checked: 08:50 .. 10:00
    cov = _cov(now, window, [("okx", NOW_TS - 2 * H, 3600.0), ("okx", NOW_TS - H, 3600.0)], exchanges=("okx",))
    assert cov["okx"]["checked_s"] == H + 600 and cov["okx"]["connected_s"] == H + 600
    junk = [
        ("okx", NOW_TS - H, float("nan")),
        ("okx", NOW_TS - H, True),
        ("okx", "x", 3600.0),
        (b"okx", NOW_TS - H, 3600.0),
        ("deribit", NOW_TS - H, 3600.0),
        ("okx", NOW_TS - 2 * H, -50.0),
        ("okx", NOW_TS - H + 1800, 3600.0),  # not hour-aligned (another writer): with the next row, capped at checked
        ("okx", NOW_TS - H, 3600.0),
    ]
    c = _cov(now, window, junk, first={"okx": float("inf")}, exchanges=("okx",))["okx"]
    assert c["unknown_s"] == window and c["checked_s"] == 0  # a non-finite journal start reads as no journal
    c = _cov(now, window, junk, exchanges=("okx",))["okx"]
    assert c["connected_s"] == c["checked_s"] == H + 600 and c["not_connected_s"] == 0


# ---------- whole hours under 30 min in a row (review C of item 565, finding 1) ----------


def _day_with_okx_down(down: range) -> list[tuple[str, int, float]]:
    """25 h of journal for every exchange up to 10:00 (3,550 s an hour: an hourly restart), the current hour journaled up
    to 10:20 (1,200 s); OKX has no row for the hours in ``down``. Only OKX is down, no venue filter."""
    rows = [(ex, h, 3550.0) for ex in EXCHANGES for h in range(NOW_TS - 25 * H, NOW_TS, H)]
    rows += [(ex, NOW_TS, 1200.0) for ex in EXCHANGES]
    return [r for r in rows if not (r[0] == "okx" and r[1] in down)]


def _share_rule_is_silent(c) -> bool:
    # The first rule alone (1 h and 20 % of the checked span): what the code had before this rule.
    return c["not_connected_s"] < COVERAGE_GAP_MIN_S or c["not_connected_s"] < COVERAGE_GAP_FRAC * c["checked_s"]


def test_okx_down_4h_inside_a_day_and_back_is_named():
    now = NOW_TS + 1800  # 10:30 UTC; OKX down 02:00-06:00
    cov = _cov(now, 86_400, _day_with_okx_down(range(NOW_TS - 8 * H, NOW_TS - 4 * H, H)))
    okx = cov["okx"]
    assert okx["not_connected_s"] == 15_350 and okx["checked_s"] == 85_500 and _share_rule_is_silent(okx)
    assert okx["down_run_h"] == 4 and okx["down_run_from_ts"] == NOW_TS - 8 * H
    assert cov["binance"]["down_run_h"] == cov["bybit"]["down_run_h"] == 0
    w = coverage_note(cov.values())
    assert w is not None
    assert "okx 4.3 h of 23.8 h checked, 4 whole UTC hours in a row from 2026-12-05 02:00 UTC each under 30 min connected" in w
    assert "binance" not in w and "bybit" not in w


def test_okx_dead_for_the_last_4_5h_is_named_while_others_are_up():
    now = NOW_TS + 1800  # OKX's newest connected hour 05:00; binance / bybit up to now
    cov = _cov(now, 86_400, _day_with_okx_down(range(NOW_TS - 4 * H, NOW_TS + H, H)))
    okx = cov["okx"]
    assert okx["not_connected_s"] == 16_250 and _share_rule_is_silent(okx)
    assert okx["down_run_h"] == 4 and okx["down_run_from_ts"] == NOW_TS - 4 * H  # 06:00-10:00; 10:00 is not whole yet
    # Without a venue filter the newest connected hour is a live exchange's: the stop note cannot see OKX.
    assert not link_down(now_ts=now, last_row_ts=now - 600, link_hour_ts=NOW_TS)
    w = coverage_note(cov.values())
    assert w is not None and "okx 4.5 h of 23.8 h checked, 4 whole UTC hours in a row from 2026-12-05 06:00 UTC" in w


def test_okx_down_2h_inside_12h_is_named():
    now = NOW_TS + 1800  # 12 h window from 22:30; OKX down 04:00-06:00
    cov = _cov(now, 12 * H, _day_with_okx_down(range(NOW_TS - 6 * H, NOW_TS - 4 * H, H)))
    okx = cov["okx"]
    assert okx["not_connected_s"] == 7650 and _share_rule_is_silent(okx)
    assert okx["down_run_h"] == 2 and okx["down_run_from_ts"] == NOW_TS - 6 * H
    w = coverage_note(cov.values())
    assert w is not None and "okx 2.1 h of 11.8 h checked, 2 whole UTC hours in a row from 2026-12-05 04:00 UTC" in w


def test_down_run_needs_two_whole_hours_each_under_half_connected():
    now = NOW_TS + 1800
    base = [r for r in _day_with_okx_down(range(0)) if r[0] == "okx"]

    def run(patch: dict[int, float], window: int = 12 * H):
        rows = [(ex, h, patch.get(h, c)) for ex, h, c in base]
        c = _cov(now, window, rows, exchanges=("okx",))["okx"]
        return c["down_run_h"], coverage_note([c])

    two = {NOW_TS - 6 * H: 1800.0, NOW_TS - 5 * H: 1800.0}  # exactly half connected: not down
    assert run(two) == (0, None)
    assert run({NOW_TS - 6 * H: 1799.0, NOW_TS - 5 * H: 1799.0})[0] == 2
    assert run({NOW_TS - 6 * H: 0.0})[0] == 1 and run({NOW_TS - 6 * H: 0.0})[1] is None  # one hour: the share rule decides
    # Hours that are not whole inside the checked span do not count: 10:00 (pending part) and the window's first hour.
    assert run({NOW_TS: 0.0, NOW_TS - H: 0.0})[0] == 1
    assert run({NOW_TS - 12 * H: 0.0, NOW_TS - 11 * H: 0.0})[0] == 1  # 22:00 overlaps a 12 h window from 22:30 by 30 min
    # A window under 2 h 15 min never has two whole hours checked.
    assert run({NOW_TS - 2 * H: 0.0, NOW_TS - H: 0.0}, window=2 * H + JOURNAL_LAG_S - 1)[0] == 1


def test_first_journal_hour_is_unknown_before_its_connected_seconds():
    # Review C finding 2: OKX's journal starts at 08:40 (its first hour, 08:00, has 1,200 s connected). The 20 min of
    # 08:00 before it are unknown, not down.
    now = NOW_TS + 1800  # 6 h window from 04:30, checked to 10:15
    rows = [("okx", NOW_TS - 2 * H, 1200.0), ("okx", NOW_TS - H, 3550.0), ("okx", NOW_TS, 1200.0)]
    c = _cov(now, 6 * H, rows, first={"okx": NOW_TS - 2 * H}, exchanges=("okx",))["okx"]
    assert c["unknown_s"] == 4 * H + 600 and c["checked_s"] == 5700  # 08:40 .. 10:15
    assert c["connected_s"] == 1200 + 3550 + 900 and c["not_connected_s"] == 50
    # A slow start (first hour 600 s, the next 1,000 s) is one whole hour under 30 min, not two.
    slow = [("okx", NOW_TS - 2 * H, 600.0), ("okx", NOW_TS - H, 1000.0), ("okx", NOW_TS, 1200.0)]
    c = _cov(now, 6 * H, slow, first={"okx": NOW_TS - 2 * H}, exchanges=("okx",))["okx"]
    assert c["down_run_h"] == 1 and c["unknown_s"] == 4 * H + 1200 and coverage_note([c]) is None
    # A first hour without a numeric row is unknown as a whole.
    c = _cov(now, 6 * H, rows[1:], first={"okx": NOW_TS - 2 * H}, exchanges=("okx",))["okx"]
    assert c["unknown_s"] == 4 * H + 1800 and c["checked_s"] == H + 900 and c["not_connected_s"] == 50
