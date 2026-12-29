"""Per-file stamp lag of cached Binance archive ``metrics`` files, shared by verify_savage_confluence,
verify_taker_imbalance and verify_nyse_dump (item 632 of IDEA-20261102-standing-improvements).

Binance reissued the daily ``metrics`` files one by one in 2026-12 (``tradedesk.analytics.oi_flush``): a cache can
hold both versions, whose rows from 2024-03-04 on are observed 5 min apart, and only a file's own rows tell them apart
(``oi_flush.stamp_lag``: value / OI against the closes). ``MetricsLags.times`` times one cached file by its measured
lag, as ``tools.liq_map._file_times`` does. When there is no lag it never stays silent; ``lines()`` is what the
script's report must print, with a WARNING line for:
- a file cached without OI columns (before 2026-12-29): the lag cannot be measured, the file keeps the first-version
  rule (``archive_obs_times(lag_ms=None)``, what these scripts did before; 5 min late on a reissued file);
- an undecided vote (``stamp_lag`` gives None): the file is left out (``times`` returns None), never guessed.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any

import numpy as np

from tradedesk.analytics.oi_flush import MIN_MS, OBS_LAG_MS, archive_obs_times, file_obs_times, stamp_lag

NO_OI = "no_oi"
UNDECIDED = "undecided"
_WHY = {
    NO_OI: (
        "without OI columns (cached before 2026-12-29), timed by the first-version rule (create_time, +5 min from "
        "2024-03-04: 5 min late on a reissued file; delete those cache files and fetch again to measure)"
    ),
    UNDECIDED: "left out, undecided vote (oi_flush.stamp_lag: too few rows or bars, or no clear winner)",
}


def _col(rows: Sequence[Sequence[Any]], j: int) -> np.ndarray:
    return np.asarray([np.nan if r[j] is None else r[j] for r in rows], dtype=float)


class MetricsLags:
    """Times archive ``metrics`` files one by one by their own stamp lag and keeps what a report must say about them.

    ``bar_ms``: width of the bars passed to ``times`` (1 min or 5 min; the close of the bar ending at a stamp is the
    price ``stamp_lag`` compares, the same number for 1m and 5m bars)."""

    def __init__(self, bar_ms: int = MIN_MS) -> None:
        self.bar_ms = int(bar_ms)
        self.measured: Counter[int] = Counter()
        self.unmeasured: dict[str, list[str]] = {NO_OI: [], UNDECIDED: []}

    def times(
        self, name: str, rows: Sequence[Sequence[Any]], oi_col: int, bar_open_ms: np.ndarray, bar_close: np.ndarray
    ) -> np.ndarray | None:
        """Observation times (epoch ms, int64) of the rows of ONE non-empty daily file, or None to leave it out.

        ``rows``: ``[create_ms, ...]`` with ``sum_open_interest`` at ``oi_col`` and ``sum_open_interest_value`` right
        after it (rows shorter than that: a cache without OI, first-version rule); ``None`` reads as NaN.
        ``bar_open_ms`` (sorted) / ``bar_close``: bars of ``bar_ms`` covering the file's day, a wider span is sliced
        here. ``name`` labels the file in the warning."""
        c = np.asarray([r[0] for r in rows], dtype=np.int64)
        if len(rows[0]) <= oi_col + 1:
            self.unmeasured[NO_OI].append(name)
            return archive_obs_times(c)
        t = np.asarray(bar_open_ms, dtype=np.int64)
        i, j = np.searchsorted(t, [c.min() - self.bar_ms, c.max() + OBS_LAG_MS], side="left")
        # stamp_lag reads the close at create + lag from the 1m kline opening a minute earlier: shift wider bars
        ko = t[i : j + 1] + (self.bar_ms - MIN_MS)
        lag = stamp_lag(c, _col(rows, oi_col), _col(rows, oi_col + 1), ko, np.asarray(bar_close)[i : j + 1])
        obs = file_obs_times(c, lag)
        if obs is None:
            self.unmeasured[UNDECIDED].append(name)
        else:
            self.measured[int(lag["lag_ms"])] += 1
        return obs

    def warning(self) -> str | None:
        """The WARNING line when any file was not timed by its own lag, else None."""
        n = sum(len(v) for v in self.unmeasured.values())
        if not n:
            return None
        parts = [f"{len(names)} {_WHY[why]}, e.g. {', '.join(names[:3])}" for why, names in self.unmeasured.items() if names]
        total = n + sum(self.measured.values())
        return f"WARNING stamp lag: {n} of {total} metrics files not timed by their own lag: " + "; ".join(parts)

    def lines(self) -> list[str]:
        """Report lines: the measured lags per file, then the warning if there is one."""
        got = ", ".join(f"{lag // MIN_MS} min: {n}" for lag, n in sorted(self.measured.items())) or "none"
        w = self.warning()
        return [f"stamp lag measured per metrics file (oi_flush.stamp_lag): {got}"] + ([w] if w else [])

    def summary(self) -> dict[str, Any]:
        """JSON-ready record of the same: files per measured lag in minutes, files per reason without one (count and
        the first 20 names), the warning."""
        return {
            "measured_min": {str(lag // MIN_MS): n for lag, n in sorted(self.measured.items())},
            "unmeasured": {k: {"n": len(v), "first": v[:20]} for k, v in self.unmeasured.items()},
            "warning": self.warning(),
        }
