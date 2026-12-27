"""scripts/verify_liq_map_calibration.py: each cached metrics file is timed by its own stamp lag (reissued archive)."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_liq_map_calibration as v  # noqa: E402
from common_helpers import write_json  # noqa: E402

# Real BTCUSDT 2025-10-10 rows 18:00-23:55 UTC of both archive versions (first version downloaded 2026-10-24, reissued
# 2026-12-22) and the 1m closes of that day (the fixture the liquidation_map tool tests use).
FIX = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2025-10-10_18-24_old-vs-reissued_2026-12-24.json"
DAY_MS = 86_400_000
D10 = date(2025, 10, 10)
D09 = date(2025, 10, 9)
MAP_DAY = date(2025, 10, 11)  # map at 2025-10-11 00:00: lookback D-30..D-1 ends with 2025-10-10
AT_REISSUED = 1_760_140_500  # 2025-10-10 23:55: last row of the reissued file, stamp lag 0
AT_OLD = 1_760_140_800  # 2025-10-11 00:00: last row of the first-version file, stamp lag 5 min
START_09_OLD = 1_760_033_100  # 2025-10-09 18:05: first row of the first-version file served as 2025-10-09
START_09_REISSUED = 1_760_032_800  # 2025-10-09 18:00


def _fix() -> dict:
    return json.loads(FIX.read_text())


def _put(cache: Path, d: date, version: str, *, shift_ms: int = 0, klines: str = "ok") -> None:
    """Cache one day of metrics (``version`` rows of the fixture moved by ``shift_ms``) and, unless ``klines`` is
    "none", its 1m klines in the fetch stage's layout ([open_ms, open, high, low, close], the fixture keeps closes);
    ``klines="off"`` moves the klines a day away so no row can vote (undecided lag)."""
    f = _fix()
    rows = [[t + shift_ms, oi, val] for t, oi, val in f[f"metrics_{version}"]]
    write_json(v.metrics_path(cache, "BTCUSDT", d), {"v": v.CACHE_VERSION, "rows": rows})
    if klines == "none":
        return
    k_shift = shift_ms + (DAY_MS if klines == "off" else 0)
    k1m = [[t + k_shift, c, c, c, c] for t, c in f["k1m"]]
    write_json(v.klines_path(cache, "BTCUSDT", d), {"v": v.CACHE_VERSION, "rows": k1m})


def test_reissued_file_is_timed_by_its_own_lag(tmp_path: Path) -> None:
    _put(tmp_path, D10, "reissued")
    b = v.build_map(tmp_path, "BTC", MAP_DAY)
    assert b["ok"] and b["loaded"] == 1 and b["skipped"] == {}
    assert b["at_ts"] == AT_REISSUED
    assert b["m"]["start_ts"] == AT_REISSUED - 23 * 3600 - 55 * 60 + 18 * 3600


def test_first_version_file_keeps_its_5_min_lag(tmp_path: Path) -> None:
    _put(tmp_path, D10, "old")
    b = v.build_map(tmp_path, "BTC", MAP_DAY)
    assert b["ok"] and b["at_ts"] == AT_OLD


def test_mixed_cache_times_each_file_by_its_own_lag(tmp_path: Path) -> None:
    # A cache downloaded on two dates: 09 first version, 10 reissued, and the reverse.
    _put(tmp_path / "a", D09, "old", shift_ms=-DAY_MS)
    _put(tmp_path / "a", D10, "reissued")
    ts, _, _, loaded, skipped = v.series_for(tmp_path / "a", "BTCUSDT", MAP_DAY)
    assert (loaded, skipped) == (2, {})
    assert (ts[0], ts[-1]) == (START_09_OLD, AT_REISSUED)
    _put(tmp_path / "b", D09, "reissued", shift_ms=-DAY_MS)
    _put(tmp_path / "b", D10, "old")
    ts, _, _, loaded, _ = v.series_for(tmp_path / "b", "BTCUSDT", MAP_DAY)
    assert loaded == 2 and (ts[0], ts[-1]) == (START_09_REISSUED, AT_OLD)


def test_day_without_klines_or_with_undecided_lag_is_skipped_and_named(tmp_path: Path) -> None:
    _put(tmp_path, D09, "reissued", shift_ms=-DAY_MS, klines="off")
    _put(tmp_path, D10, "reissued", klines="none")
    ts, _, _, loaded, skipped = v.series_for(tmp_path, "BTCUSDT", MAP_DAY)
    assert (ts, loaded) == ([], 0)
    assert skipped == {v.LAG_UNDECIDED: ["2025-10-09"], v.NO_KLINES: ["2025-10-10"]}
    b = v.build_map(tmp_path, "BTC", MAP_DAY)
    assert not b["ok"] and "m" not in b
    assert v.excluded_reason(b, MAP_DAY) == f"D-1 metrics file skipped: {v.NO_KLINES}"
    lines = v.skip_lines([{"coin": "BTC", "date": "2025-10-11", "days_skipped": b["skipped"]}])
    assert lines[0].endswith("2 file-days (no 1m klines 1, stamp lag undecided 1)")
    assert lines[1:] == ["  skipped BTC 2025-10-09: stamp lag undecided", "  skipped BTC 2025-10-10: no 1m klines"]


def test_earlier_skipped_day_leaves_the_map_and_is_counted(tmp_path: Path) -> None:
    _put(tmp_path, D09, "old", shift_ms=-DAY_MS, klines="none")
    _put(tmp_path, D10, "reissued")
    b = v.build_map(tmp_path, "BTC", MAP_DAY)
    assert b["ok"] and b["loaded"] == 1 and b["at_ts"] == AT_REISSUED
    assert b["skipped"] == {v.NO_KLINES: ["2025-10-09"]}
    assert v.excluded_reason(b, MAP_DAY) is None
