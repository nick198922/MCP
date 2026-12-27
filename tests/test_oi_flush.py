"""Tests for the OI-confirmed liquidation-flush analytics and the archive ``metrics`` parser
(IDEA-20261024-oi-confirmed-liquidation-flush)."""

from __future__ import annotations

import io
import json
import math
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest

from tradedesk.analytics.oi_flush import (
    OBS_LAG_MS,
    SEMANTICS_SWITCH_MS,
    archive_obs_times,
    basket,
    cluster_bootstrap_diff,
    cluster_se_diff,
    cluster_se_mean,
    effective_cluster_sd,
    file_obs_times,
    mde,
    observation_times,
    oi_at,
    oi_change,
    stamp_lag,
    units_consistent,
)
from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http
from tradedesk.providers.binance_vision import BinanceVision, parse_metrics_zip

FIX = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2025-10-10_2100-2135_2026-10-24.zip"
REISSUE_FIX = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2025-10-10_18-24_old-vs-reissued_2026-12-24.json"
PRE_SWITCH_FIX = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2024-01-11_12-18_pre-switch_2026-12-27.json"
MIN = 60_000


def _ms(h: int, m: int) -> int:
    return int(datetime(2025, 10, 10, h, m, tzinfo=UTC).timestamp() * 1000)


def _zip(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("X-metrics-2025-10-10.csv", text)
    return buf.getvalue()


# ---------------------------------------------------------------- parser (real sample)


def test_parse_real_sample() -> None:
    rows = parse_metrics_zip(FIX.read_bytes())
    assert len(rows) == 8
    assert rows[0][0] == _ms(21, 0)
    assert rows[0][1] == pytest.approx(91044.269)
    assert rows[0][2] == pytest.approx(10472132120.461727)
    assert [r[0] for r in rows] == [_ms(21, 5 * k) for k in range(8)]


def test_create_time_is_interval_start_on_cascade() -> None:
    """value / OI of the row stamped 21:15 is the price at ~21:20 (1m close 104311.2), not at 21:15 (112137.6)."""
    rows = {int(r[0]): r for r in parse_metrics_zip(FIX.read_bytes())}
    implied = rows[_ms(21, 15)][2] / rows[_ms(21, 15)][1]
    assert abs(implied / 104311.2 - 1) < 0.01
    assert abs(implied / 112137.6 - 1) > 0.05
    assert units_consistent(rows[_ms(21, 15)][1], rows[_ms(21, 15)][2], 104311.2)
    assert not units_consistent(rows[_ms(21, 15)][1], rows[_ms(21, 15)][2], 104.3112)  # x1000 multiplier mismatch


def test_parse_headerless_and_bad_rows() -> None:
    rows = parse_metrics_zip(_zip("2025-10-10 00:05:00,X,2,20,1,1,1,1\n2025-10-10 00:00:00,X,1,10,1,1,1,1\n"))
    assert [r[1] for r in rows] == [1.0, 2.0]  # sorted by time
    with pytest.raises(ProviderError):
        parse_metrics_zip(_zip("create_time,symbol,a,b\n2025-10-10 00:00:00,X,abc,1\n"))


async def test_provider_metrics_daily_path_and_404() -> None:
    blob = FIX.read_bytes()
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-10-10.zip":
            return httpx.Response(200, content=blob)
        return httpx.Response(404, text="<Error><Code>NoSuchKey</Code></Error>")

    tr = httpx.MockTransport(handler)
    v = BinanceVision(Http("binance_vision", "https://data.binance.vision", transport=tr), Http("s3", "https://s3", transport=tr))
    f = await v.um_metrics_daily("BTCUSDT", "2025-10-10")
    assert len(f.data) == 8 and f.evidence.provider == "binance_vision"
    with pytest.raises(ProviderError) as e:
        await v.um_metrics_daily("BTCUSDT", "2025-10-11")
    assert e.value.reason == "data_unavailable"
    n = len(seen)
    with pytest.raises(ProviderError):
        await v.um_metrics_daily("../x", "2025-10-10")
    with pytest.raises(ProviderError):
        await v.um_metrics_daily("BTCUSDT", "2025/10/10")
    assert len(seen) == n
    await v.aclose()


# ---------------------------------------------------------------- ΔOI on observation times


def _series() -> tuple[np.ndarray, np.ndarray]:
    rows = parse_metrics_zip(FIX.read_bytes())
    return observation_times([r[0] for r in rows]), np.array([r[1] for r in rows])


def test_oi_change_cascade_bar_by_hand() -> None:
    obs, oi = _series()
    assert obs[0] == _ms(21, 0) + OBS_LAG_MS
    # bar 21:20-21:25: OI at its end (row stamped 21:20) vs OI five minutes before it opened (row stamped 21:10)
    d = oi_change(obs, oi, _ms(21, 25), lookback_ms=10 * MIN, asof=_ms(21, 25))
    assert d == pytest.approx(89433.254 / 90545.522 - 1)
    assert oi_at(obs, oi, _ms(21, 25), asof=_ms(21, 25)) == pytest.approx(89433.254)


def test_oi_change_refuses_lookahead_and_gaps() -> None:
    obs, oi = _series()
    assert oi_change(obs, oi, _ms(21, 25), lookback_ms=10 * MIN, asof=_ms(21, 25) - 1) is None  # not yet observed
    assert oi_change(obs, oi, _ms(21, 2), lookback_ms=10 * MIN, asof=_ms(23, 0)) is None  # off-grid
    assert oi_change(obs, oi, _ms(21, 10), lookback_ms=10 * MIN, asof=_ms(23, 0)) is None  # before the first row


def test_oi_change_ignores_data_after_decision_time() -> None:
    obs, oi = _series()
    t = _ms(21, 25)
    before = oi_change(obs, oi, t, lookback_ms=10 * MIN, asof=t)
    oi2 = oi.copy()
    oi2[obs > t] *= 0.1  # rewrite every snapshot observed after the decision time
    assert oi_change(obs, oi2, t, lookback_ms=10 * MIN, asof=t) == before


def test_archive_obs_times_switch() -> None:
    sw = int(datetime(2024, 3, 4, tzinfo=UTC).timestamp() * 1000)
    assert sw == SEMANTICS_SWITCH_MS
    create = [sw - 10 * MIN, sw - 5 * MIN, sw, sw + 5 * MIN]
    obs = archive_obs_times(create)
    assert obs.tolist() == [sw - 10 * MIN, sw - 5 * MIN, sw + 5 * MIN, sw + 10 * MIN]
    assert np.all(np.diff(obs) > 0)
    # before the switch the snapshot at the bar end T is the row stamped T itself
    old = archive_obs_times([sw - 20 * MIN, sw - 15 * MIN, sw - 10 * MIN])
    assert oi_change(old, np.array([100.0, 90.0, 80.0]), sw - 10 * MIN, lookback_ms=10 * MIN, asof=sw - 10 * MIN) == pytest.approx(-0.2)
    # without a measured lag the first-version rule is unchanged
    assert archive_obs_times(create, lag_ms=None).tolist() == obs.tolist()


# ---------------------------------------------------------------- reissued archive (2026-12): per-file stamp lag


def _reissue() -> dict:
    return json.loads(REISSUE_FIX.read_text())


def _lag(rows: list[list[float]], k1m: list[list[float]], **kw) -> dict:
    a, k = np.array(rows, dtype=float), np.array(k1m, dtype=float)
    return stamp_lag(a[:, 0], a[:, 1], a[:, 2], k[:, 0], k[:, 1], **kw)


def test_reissued_rows_are_old_rows_stamped_five_minutes_later() -> None:
    fx = _reissue()
    old = {int(r[0]): r[1:] for r in fx["metrics_old"]}
    new = {int(r[0]): r[1:] for r in fx["metrics_reissued"]}
    shifted = [t for t in old if t + OBS_LAG_MS in new]
    assert len(shifted) >= 70
    assert sum(old[t] == new[t + OBS_LAG_MS] for t in shifted) / len(shifted) > 0.95


def test_stamp_lag_tells_the_two_versions_apart() -> None:
    fx = _reissue()
    old = _lag(fx["metrics_old"], fx["k1m"])
    new = _lag(fx["metrics_reissued"], fx["k1m"])
    assert old["lag_ms"] == OBS_LAG_MS and old["share"] > 0.8 and old["n_votes"] >= 60
    assert new["lag_ms"] == 0 and new["share"] > 0.8 and new["n_votes"] >= 60
    assert sum(old["votes"].values()) == old["n_votes"]


def test_measured_lag_gives_the_same_series_for_both_versions() -> None:
    """With each file's measured lag the cascade ΔOI is the same on both versions; the first-version rule applied to a
    reissued file (the bug) shifts it five minutes earlier, before the event bar."""
    fx = _reissue()
    t = _ms(21, 25)  # end of the 21:20 cascade bar

    def d_oi(rows: list[list[float]], lag_ms: int | None) -> float | None:
        a = np.array(rows, dtype=float)
        return oi_change(archive_obs_times(a[:, 0], lag_ms=lag_ms), a[:, 1], t, lookback_ms=10 * MIN, asof=t)

    lag_old = _lag(fx["metrics_old"], fx["k1m"])["lag_ms"]
    lag_new = _lag(fx["metrics_reissued"], fx["k1m"])["lag_ms"]
    ref = d_oi(fx["metrics_old"], None)  # first version, first-version rule
    assert ref is not None and ref == pytest.approx(89433.254 / 90545.522 - 1)
    assert d_oi(fx["metrics_old"], lag_old) == pytest.approx(ref)
    assert d_oi(fx["metrics_reissued"], lag_new) == pytest.approx(ref)
    assert d_oi(fx["metrics_reissued"], None) != pytest.approx(ref)


def test_stamp_lag_undecided_and_edge_rows() -> None:
    fx = _reissue()
    few = _lag(fx["metrics_reissued"][:10], fx["k1m"])
    assert few["lag_ms"] is None and 0 < few["n_votes"] < 50  # too few votes: no guess
    assert _lag(fx["metrics_reissued"][:10], fx["k1m"], min_votes=5)["lag_ms"] == 0
    none = stamp_lag([_ms(21, 0)], [1.0], [100.0], [], [])
    assert none == {"lag_ms": None, "votes": {0: 0, OBS_LAG_MS: 0}, "n_votes": 0, "share": None}
    c = [_ms(21, 0), _ms(21, 5), _ms(21, 10), _ms(21, 15)]
    ko = [_ms(20, 59), _ms(21, 4), _ms(21, 9), _ms(21, 14), _ms(21, 19)]
    kc = [100.0, 101.0, 102.0, 103.0, 103.0]
    # rows: at stamp, zero OI (skipped), NaN value (skipped), tie (close equidistant: no vote)
    r = stamp_lag(c, [1.0, 0.0, 1.0, 1.0], [100.0, 101.0, float("nan"), 103.5], ko, kc, min_votes=1)
    assert r["votes"] == {0: 1, OBS_LAG_MS: 0} and r["lag_ms"] == 0 and r["share"] == 1.0
    split = stamp_lag(c[:2], [1.0, 1.0], [100.0, 102.0], ko, kc, min_votes=1)
    assert split["votes"] == {0: 1, OBS_LAG_MS: 1} and split["lag_ms"] is None  # 50 % < min_share
    with pytest.raises(ValueError):
        stamp_lag(c, [1.0] * 4, [1.0] * 4, ko, kc, lags_ms=())


def test_file_obs_times_skips_an_undecided_file() -> None:
    """Review 24.12, remark 1: an undecided ``stamp_lag`` passed as ``archive_obs_times(lag_ms=None)`` silently applies
    the first-version rule (5 min late on a reissued file); ``file_obs_times`` returns None for it instead."""
    fx = _reissue()
    a = np.array(fx["metrics_reissued"], dtype=float)
    few = _lag(fx["metrics_reissued"][:10], fx["k1m"])
    assert few["lag_ms"] is None
    assert file_obs_times(a[:, 0], few) is None
    # the trap this guards against: the same None into archive_obs_times shifts post-switch rows by 5 min
    assert archive_obs_times(a[:, 0], lag_ms=few["lag_ms"]).tolist() == (a[:, 0].astype(np.int64) + OBS_LAG_MS).tolist()
    decided = _lag(fx["metrics_reissued"], fx["k1m"])
    assert file_obs_times(a[:, 0], decided).tolist() == archive_obs_times(a[:, 0], lag_ms=0).tolist()
    old = _lag(fx["metrics_old"], fx["k1m"])
    b = np.array(fx["metrics_old"], dtype=float)
    assert file_obs_times(b[:, 0], old).tolist() == archive_obs_times(b[:, 0], lag_ms=OBS_LAG_MS).tolist()


def test_stamp_lag_is_zero_on_a_real_pre_switch_file() -> None:
    """Review 24.12, remark 2: a real file from before 2024-03-04 (BTCUSDT 2024-01-11, 12:00-17:55 UTC, downloaded
    2026-12-27) measures lag 0, so per-file lags keep old days on the first-version rule (snapshot AT ``create_time``)."""
    fx = json.loads(PRE_SWITCH_FIX.read_text())
    a = np.array(fx["metrics"], dtype=float)
    assert len(a) == 72 and int(a[-1, 0]) < SEMANTICS_SWITCH_MS
    lag = _lag(fx["metrics"], fx["k1m"])
    assert lag["lag_ms"] == 0
    assert lag["votes"] == {0: 70, OBS_LAG_MS: 2} and lag["n_votes"] == 72
    obs = file_obs_times(a[:, 0], lag)
    assert obs is not None and obs.tolist() == a[:, 0].astype(np.int64).tolist()
    assert obs.tolist() == archive_obs_times(a[:, 0]).tolist()  # same as the first-version rule before the switch


def test_basket_boundaries() -> None:
    assert basket(-0.02) == "A"
    assert basket(-0.0201) == "A"
    assert basket(-0.0199) is None
    assert basket(-0.005) is None
    assert basket(-0.0049) == "B"
    assert basket(0.03) == "B"
    assert basket(None) is None
    assert basket(float("nan")) is None


# ---------------------------------------------------------------- cluster SE / MDE


def test_cluster_se_mean_matches_classic_se_for_singletons() -> None:
    x = [1.0, 2.0, 3.0, 4.0]
    s = math.sqrt(sum((v - 2.5) ** 2 for v in x) / 3)
    assert cluster_se_mean(x, ["a", "b", "c", "d"]) == pytest.approx(s / 2)


def test_cluster_se_mean_by_hand() -> None:
    # n = 3, mean 3; cluster sums of (x - m) / n: a = -2/3, b = +2/3; CR1 factor G/(G-1) = 2
    assert cluster_se_mean([1.0, 3.0, 5.0], ["a", "a", "b"]) == pytest.approx(4 / 3)
    assert cluster_se_mean([1.0, 2.0], ["a", "a"]) is None
    assert cluster_se_mean([], []) is None


def test_cluster_se_diff_shared_days_by_hand() -> None:
    # A = [1, 3], B = [2, 6] on days d1, d2: influences sum to +0.5 / -0.5 per day -> SE 1 (independent would be sqrt 5)
    assert cluster_se_diff([1.0, 3.0], ["d1", "d2"], [2.0, 6.0], ["d1", "d2"]) == pytest.approx(1.0)
    assert cluster_se_mean([1.0, 3.0], ["d1", "d2"]) == pytest.approx(1.0)
    assert cluster_se_mean([2.0, 6.0], ["d1", "d2"]) == pytest.approx(2.0)
    assert cluster_se_diff([], [], [1.0], ["d"]) is None


def test_cluster_bootstrap_diff_constant_groups_and_spread() -> None:
    # constant within groups: every resample gives exactly 3 - 1
    b = cluster_bootstrap_diff([3.0, 3.0], ["d1", "d2"], [1.0, 1.0, 1.0], ["d1", "d2", "d3"], n_boot=500)
    assert b.size > 0 and np.allclose(b, 2.0)
    rng = np.random.default_rng(1)
    days = [f"d{i}" for i in range(400)]
    xa, xb = rng.normal(0.01, 0.05, 400).tolist(), rng.normal(0.0, 0.05, 400).tolist()
    bb = cluster_bootstrap_diff(xa, days, xb, days, n_boot=2000)
    se = cluster_se_diff(xa, days, xb, days)
    assert se is not None and float(np.std(bb)) == pytest.approx(se, rel=0.1)
    assert cluster_bootstrap_diff([], [], [1.0], ["d"]).size == 0


def test_mde_and_effective_sd() -> None:
    assert mde(1.0) == pytest.approx(2.8016, abs=1e-4)
    assert mde(None) is None
    assert effective_cluster_sd(0.003, 400) == pytest.approx(0.06)
    assert effective_cluster_sd(None, 10) is None
