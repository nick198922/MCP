"""analytics.liquidation_feed: the staleness note of an empty liquidations_summary window (BACKLOG 6.53)."""

from __future__ import annotations

from tradedesk.analytics.liquidation_feed import (
    LINK_DOWN_AFTER_S,
    STALE_AFTER_S,
    empty_window_note,
    journal_exchanges,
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
