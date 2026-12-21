"""Tests of analytics/savage_entry_factors.py (card IDEA-20261219-savage-system, item 4): selection, AUC, no lookahead."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import time
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tradedesk.analytics import savage_entry_factors as sef

HOL = frozenset({date(2026, 11, 26)})


def mnt(y, mo, d, h, mi) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp()) // 60


def day_of(m: int) -> date:
    return sef.et_day_and_minute(m)[0]


def test_session_window_and_buckets():
    # 2026-11-10 is EST (UTC-5): 06:30 ET = 11:30 UTC, 12:30 ET = 17:30 UTC (exclusive).
    assert sef.in_session_window(mnt(2026, 11, 10, 11, 30), HOL)
    assert not sef.in_session_window(mnt(2026, 11, 10, 11, 29), HOL)
    assert not sef.in_session_window(mnt(2026, 11, 10, 17, 30), HOL)
    assert not sef.in_session_window(mnt(2026, 11, 26, 14, 0), HOL)  # Thanksgiving
    assert not sef.in_session_window(mnt(2026, 11, 14, 14, 0), HOL)  # Saturday
    assert sef.bucket_of(mnt(2026, 11, 10, 11, 30)) == 0
    assert sef.bucket_of(mnt(2026, 11, 10, 14, 30)) == 6  # 09:30 ET
    assert sef.bucket_of(mnt(2026, 11, 10, 17, 29)) == 11
    assert sef.bucket_of(mnt(2026, 11, 10, 17, 30)) is None
    # EDT (UTC-4) in October: 09:30 ET = 13:30 UTC
    assert sef.bucket_of(mnt(2026, 10, 20, 13, 30)) == 6


def test_trade_t0_is_min_of_fill_and_entry():
    assert sef.trade_t0(120_000 + 5, 60_000 * 5) == 2
    assert sef.trade_t0(None, 180_000) == 3
    assert sef.trade_t0(None, None) is None


def test_conservative_t0_is_entry_minus_precision():
    # entry 10:07:30 with precision 5 -> 10:02; fill ignored when the entry exists
    e = mnt(2026, 11, 10, 15, 7) * 60_000 + 30_000
    assert sef.conservative_t0(e, mnt(2026, 11, 10, 15, 1) * 60_000, 5) == mnt(2026, 11, 10, 15, 2)
    assert sef.conservative_t0(None, mnt(2026, 11, 10, 15, 1) * 60_000, 3) == mnt(2026, 11, 10, 14, 58)
    assert sef.conservative_t0(None, None, 5) is None


def test_eligible_and_dedup():
    base = mnt(2026, 11, 10, 14, 0)
    rows = [
        {"id": 1, "side": "long", "fill_ms": None, "entry_ms": base * 60_000, "prec": 1},
        {"id": 2, "side": "long", "fill_ms": None, "entry_ms": (base + 30) * 60_000, "prec": 1},  # joins 1 (<= 30)
        {"id": 3, "side": "long", "fill_ms": None, "entry_ms": (base + 61) * 60_000, "prec": 1},  # joins 2 (31 from 2? no)
        {"id": 4, "side": "short", "fill_ms": None, "entry_ms": (base + 10) * 60_000, "prec": 1},  # other side
        {"id": 5, "side": "long", "fill_ms": None, "entry_ms": (base + 5) * 60_000, "prec": 10},  # precision > 5
        {"id": 6, "side": "long", "fill_ms": None, "entry_ms": mnt(2026, 11, 10, 11, 0) * 60_000, "prec": 1},  # 06:00 ET
    ]
    el = sef.eligible(rows, HOL, freeze_minute=base + 10_000)
    assert [t.id for t in el] == [1, 4, 2, 3]
    kept, clusters = sef.dedup(el)
    # single linkage: 3 is 31 min after 2, which is a member of 1's cluster -> new cluster
    assert [t.id for t in kept] == [1, 4, 3]
    assert clusters == [[1, 2]]
    # freeze cuts later trades
    assert [t.id for t in sef.eligible(rows, HOL, freeze_minute=base + 1)] == [1]


def test_far_from_trades():
    tm = [1000, 2000]
    assert not sef.far_from_trades(1060, tm)
    assert sef.far_from_trades(1061, tm)
    assert not sef.far_from_trades(940, tm)
    assert sef.far_from_trades(939, tm)


def test_returns_and_c1_situation():
    close = {m: 100.0 for m in range(0, 200)}
    high = {m: 100.5 for m in range(0, 200)}
    low = {m: 99.5 for m in range(0, 200)}
    close[99], low[99] = 99.0, 98.9  # bar m-1 = 99 breaks the low of [39, 98]
    assert sef.returns_at(close, 100) == pytest.approx((-0.01, -0.01))
    assert sef.price_state(close, 100, -1) == pytest.approx((0.01, 0.01))
    assert sef.c1_situation(high, low, close, 100) == 1
    high[99] = 101.0  # both sides broken -> discard
    assert sef.c1_situation(high, low, close, 100) == 0
    high[99] = 100.5
    low = {m: 99.9 for m in range(0, 200)}
    high = {m: 100.1 for m in range(0, 200)}
    low[99] = 99.8  # range 0.3 % < 0.5 %
    assert sef.c1_situation(high, low, close, 100) == 0


def _setup():
    """Two train trades and one test trade at 09:30 ET bucket, candidates on other days."""
    split = mnt(2026, 11, 10, 0, 0)
    trades = [
        sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, 1),
        sef.Trade(2, mnt(2026, 11, 4, 14, 40), 1, -1),
        sef.Trade(3, mnt(2026, 11, 12, 14, 40), 1, 1),
    ]
    cands: dict[tuple[str, int], list[int]] = {}
    close: dict[int, float] = {}
    rng = np.random.default_rng(0)
    for dd in (2, 5, 6, 9, 11, 13, 16, 17):
        for mi in range(0, 30):
            m = mnt(2026, 11, dd, 14, 30 + mi) if mi < 30 else None
            cands.setdefault((sef.part_of(m, split), 6), []).append(m)
    for dd in range(1, 20):
        start = mnt(2026, 11, dd, 13, 0)
        px = 100.0
        for x in range(start, start + 180):
            px *= 1 + rng.normal(0, 0.001)
            close[x] = px
    for v in cands.values():
        v.sort()
    return split, trades, cands, close


@pytest.mark.parametrize("mode", ["M", "C2"])
def test_selection_is_deterministic_and_respects_constraints(mode):
    split, trades, cands, close = _setup()
    sd = sef.reference_sd(close, [m for (p, _), v in cands.items() if p == "train" for m in v])
    kw = {"close": close, "sd": sd} if mode == "M" else {}
    a = sef.select_controls(trades, split, cands, np.random.default_rng(sef.SEED), mode=mode, day_of=day_of, caliper=100.0, **kw)
    b = sef.select_controls(trades, split, cands, np.random.default_rng(sef.SEED), mode=mode, day_of=day_of, caliper=100.0, **kw)
    assert [s.controls for s in a] == [s.controls for s in b]
    assert sef.sha256_lines(sef.control_lines(mode, a)) == sef.sha256_lines(sef.control_lines(mode, b))
    allc = sorted(m for s in a for m in s.controls)
    assert len(allc) == len(set(allc))
    assert all(y - x >= sef.MIN_GAP_MIN for x, y in zip(allc, allc[1:], strict=False))
    for s in a:
        assert len({day_of(m) for m in s.controls}) == s.k <= sef.K
        assert all(sef.part_of(m, split) == s.part for m in s.controls)
    # train: 4 candidate days (11-02, 05, 06, 09) shared by 2 trades -> each gets <= 4, both on distinct minutes
    assert [s.k for s in a][:2] == [4, 4]
    assert a[2].k == 4  # test days 11, 13, 16, 17


def test_selection_m_sorts_by_distance_and_applies_caliper():
    split = mnt(2026, 11, 10, 0, 0)
    t = sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, 1)
    close = {}
    # trade state r15 = r60 = 0; candidate days differ by their 15-min move
    moves = {2: 0.002, 5: 0.0, 6: 0.001, 9: 0.05}
    cands = {("train", 6): []}
    for dd, mv in list(moves.items()) + [(3, 0.0)]:
        m = mnt(2026, 11, dd, 14, 40)
        for x in range(m - 61, m):
            close[x] = 100.0
        close[m - 1] = 100.0 * (1 + mv)
        if dd != 3:
            cands[("train", 6)].append(m)
    cands[("train", 6)].sort()
    sd = (0.001, 0.001)
    sel = sef.select_controls([t], split, cands, np.random.default_rng(1), mode="M", day_of=day_of, close=close, sd=sd, caliper=2.5)
    # distances (SD): day5 0, day6 sqrt(2), day2 2 sqrt(2) = 2.83 > 2.5, day9 far -> [day5, day6]
    assert [day_of(m).day for m in sel[0].controls] == [5, 6]
    assert sel[0].fallback  # k < 5 -> neighbour buckets searched


def test_selection_c1_filters_by_side():
    split = mnt(2026, 11, 10, 0, 0)
    t = sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, -1)
    ms = [mnt(2026, 11, dd, 14, 40) for dd in (2, 4, 5, 6)]
    situation = {ms[0]: 1, ms[1]: -1, ms[2]: -1, ms[3]: 0}
    sel = sef.select_controls([t], split, {("train", 6): ms}, np.random.default_rng(2), mode="C1", day_of=day_of, situation=situation)
    assert sorted(sel[0].controls) == [ms[1], ms[2]]
    assert sel[0].n_cand_own == 2


def test_train_selection_does_not_depend_on_test_data():
    """No lookahead: changing prices and candidates of the test part leaves the train controls unchanged."""
    split, trades, cands, close = _setup()
    sd = sef.reference_sd(close, [m for (p, _), v in cands.items() if p == "train" for m in v])
    a = sef.select_controls(trades, split, cands, np.random.default_rng(7), mode="M", day_of=day_of, close=close, sd=sd, caliper=5.0)
    close2 = {m: (v * 1.3 if m >= split else v) for m, v in close.items()}
    cands2 = {key: (v[:3] if key[0] == "test" else v) for key, v in cands.items()}
    b = sef.select_controls(trades, split, cands2, np.random.default_rng(7), mode="M", day_of=day_of, close=close2, sd=sd, caliper=5.0)
    assert [s.controls for s in a if s.part == "train"] == [s.controls for s in b if s.part == "train"]


def test_price_features_ignore_bars_at_and_after_m():
    close = {m: 100.0 + 0.01 * m for m in range(0, 300)}
    high = {m: v + 0.5 for m, v in close.items()}
    low = {m: v - 0.5 for m, v in close.items()}
    r, s = sef.returns_at(close, 200), sef.c1_situation(high, low, close, 200)
    for x in range(200, 300):
        close[x], high[x], low[x] = 1.0, 2.0, 0.5
    assert sef.returns_at(close, 200) == r
    assert sef.c1_situation(high, low, close, 200) == s


def test_weighted_auc_analytic():
    # unit weights: pairs (2>1, 2>3? no, 4>1, 4>3) = 3 of 4
    assert sef.weighted_auc([2, 4], [1, 3]) == pytest.approx(0.75)
    # ties count one half
    assert sef.weighted_auc([1], [1]) == pytest.approx(0.5)
    # control weights 1/k: trade A (k=1, control 3), trade B (k=2, controls 1, 1); scores A=2, B=4
    # control weights 1, 0.5, 0.5 -> sum 2; A beats the two 0.5 ones (1), B beats all (2) -> 3 / (2 * 2)
    assert sef.weighted_auc([2, 4], [3, 1, 1], w0=[1, 0.5, 0.5]) == pytest.approx(0.75)
    assert sef.weighted_auc([5, 6], [1, 2, 3]) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        sef.weighted_auc([], [1])


def test_day_block_bootstrap_perfect_separation_and_drops():
    rng = np.random.default_rng(sef.SEED)
    lo, hi, dropped = sef.day_block_bootstrap([5, 6], [0, 1], [1, 2, 3, 4], [1, 1, 1, 1], [0, 1, 2, 3], 4, rng, n_boot=200)
    assert lo == pytest.approx(1.0) and hi == pytest.approx(1.0)
    assert 0 < dropped < 0.5  # draws missing both trade days (0, 1): (2/4)^4 = 6 %
    rng = np.random.default_rng(3)
    s1 = rng.normal(0, 1, 40)
    s0 = rng.normal(0, 1, 200)
    lo, hi, _ = sef.day_block_bootstrap(s1, np.arange(40) % 20, s0, np.ones(200), np.arange(200) % 20, 20, rng, n_boot=300)
    assert lo < sef.weighted_auc(s1, s0) < hi


@pytest.fixture
def kyiv_tz(monkeypatch):
    """Process local zone = Europe/Kyiv (EET/EEST, as on the server); restored afterwards."""
    monkeypatch.setenv("TZ", "Europe/Kyiv")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_naive_trade_time_is_utc_whatever_the_local_zone(kyiv_tz):
    assert time.tzname[0] in ("EET", "EEST")
    assert sef.to_minute(sef.parse_utc_ms("2026-11-24T15:29")) == mnt(2026, 11, 24, 15, 29)
    assert sef.to_minute(sef.parse_utc_ms("2026-09-17T13:39:00")) == mnt(2026, 9, 17, 13, 39)  # EEST day
    assert sef.to_minute(sef.parse_utc_ms("2026-11-24T15:29Z")) == mnt(2026, 11, 24, 15, 29)
    assert sef.to_minute(sef.parse_utc_ms("2026-11-24T17:29+02:00")) == mnt(2026, 11, 24, 15, 29)
    assert sef.parse_utc_ms(None) is None and sef.parse_utc_ms("") is None
    # 15:29 UTC on 2026-11-24 (EST) is 10:29 ET: bucket 7 (10:00-10:30); read as EET it would be 13:29 UTC = 08:29 ET
    assert sef.bucket_of(sef.to_minute(sef.parse_utc_ms("2026-11-24T15:29"))) == 7


def _days_minutes(days, hh, mi):
    return [mnt(2026, 11, dd, hh, mi) for dd in days]


def test_fallback_not_used_when_own_bucket_fills():
    split = mnt(2026, 12, 1, 0, 0)
    t = sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, 1)  # EST: 09:40 ET, bucket 6
    cands = {
        ("train", 6): _days_minutes((2, 4, 5, 6, 9, 10), 14, 40),
        ("train", 5): _days_minutes((11, 12), 14, 10),
        ("train", 7): _days_minutes((13, 16), 15, 10),
    }
    sel = sef.select_controls([t], split, cands, np.random.default_rng(0), mode="C2", day_of=day_of)[0]
    assert sel.k == sef.K and not sel.fallback
    assert {sef.bucket_of(m) for m in sel.controls} == {6}


def test_fallback_order_earlier_then_later_bucket():
    split = mnt(2026, 12, 1, 0, 0)
    t = sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, 1)  # bucket 6
    cands = {
        ("train", 6): _days_minutes((2, 4), 14, 40),
        ("train", 5): _days_minutes((5, 6), 14, 10),  # 09:10 ET
        ("train", 7): _days_minutes((9, 10, 11, 12), 15, 10),  # 10:10 ET
    }
    sel = sef.select_controls([t], split, cands, np.random.default_rng(0), mode="C2", day_of=day_of)[0]
    assert sel.fallback and sel.k == 5 and sel.n_cand_own == 2
    assert [sef.bucket_of(m) for m in sel.controls] == [6, 6, 5, 5, 7]


def test_fallback_from_bucket_zero_does_not_look_below():
    split = mnt(2026, 12, 1, 0, 0)
    t = sef.Trade(1, mnt(2026, 11, 3, 11, 40), 1, 1)  # 06:40 ET, bucket 0
    cands = {
        ("train", 0): _days_minutes((2,), 11, 40),
        ("train", -1): _days_minutes((4, 5), 11, 10),  # never searched
        ("train", 1): _days_minutes((6,), 12, 10),
    }
    sel = sef.select_controls([t], split, cands, np.random.default_rng(0), mode="C2", day_of=day_of)[0]
    assert sorted(sef.bucket_of(m) for m in sel.controls) == [0, 1]


def test_one_day_per_trade_holds_across_neighbour_buckets():
    split = mnt(2026, 12, 1, 0, 0)
    t = sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, 1)
    cands = {("train", 6): _days_minutes((4,), 14, 40), ("train", 5): _days_minutes((4, 5), 14, 0)}
    sel = sef.select_controls([t], split, cands, np.random.default_rng(0), mode="C2", day_of=day_of)[0]
    assert sorted(day_of(m).day for m in sel.controls) == [4, 5]  # 11-04 09:00 ET skipped: day already used


@pytest.mark.parametrize(("gap", "k_second"), [(sef.MIN_GAP_MIN - 1, 0), (sef.MIN_GAP_MIN, 1)])
def test_min_gap_boundary_between_controls_of_different_trades(gap, k_second):
    assert sef.MIN_GAP_MIN == 5  # registration fix 21.12 (3)
    split = mnt(2026, 12, 1, 0, 0)
    t1, t2 = sef.Trade(1, mnt(2026, 11, 3, 14, 40), 1, 1), sef.Trade(2, mnt(2026, 11, 4, 14, 40), 1, -1)
    m0 = mnt(2026, 11, 5, 14, 30)
    cands = {("train", 6): [m0, m0 + gap]}
    s1, s2 = sef.select_controls([t1, t2], split, cands, np.random.default_rng(0), mode="C2", day_of=day_of)
    assert s1.k == 1  # one control per day per trade
    assert s2.k == k_second


def test_inputs_digest_is_order_free_and_sees_time_changes():
    rows = [
        {"id": 2, "side": "long", "fill_ms": None, "entry_ms": 120_000, "prec": 1},
        {"id": 1, "side": "short", "fill_ms": 60_000, "entry_ms": 61_000, "prec": 5},
    ]
    a = sef.inputs_digest(rows, HOL)
    assert a == sef.inputs_digest(rows[::-1], HOL)
    assert a["trades_sha256"] != sef.inputs_digest([rows[0], {**rows[1], "entry_ms": 180_000}], HOL)["trades_sha256"]
    assert a["holidays_sha256"] != sef.inputs_digest(rows, frozenset())["holidays_sha256"]


def _runner():
    path = Path(__file__).resolve().parents[1] / "scripts" / "verify_savage_entry_factors.py"
    spec = importlib.util.spec_from_file_location("verify_savage_entry_factors_script", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeFutures:
    def __init__(self, complete=True):
        self.calls, self.complete = [], complete

    async def klines_range(self, symbol, interval, a, z):
        self.calls.append((symbol, interval, a, z))
        return SimpleNamespace(data={"rows": [[a, "1", "2", "0.5", "1.5", "10"]], "complete": self.complete})


def test_fetch_klines_refetches_incomplete_cached_day(tmp_path):
    mod = _runner()
    d = date(2026, 11, 5)
    (tmp_path / "k1m_um").mkdir()
    p = tmp_path / "k1m_um" / f"{d}.json"
    p.write_text(json.dumps({"day": str(d), "complete": False, "rows": [[1, 1, 1, 1, 1, 1]]}))
    rt = SimpleNamespace(binance_futures=_FakeFutures())
    out = asyncio.run(mod.fetch_klines(rt, [d], tmp_path))
    assert len(rt.binance_futures.calls) == 1
    assert json.loads(p.read_text())["complete"] is True
    assert out[d][0][4] == 1.5
    # a complete cached day is not fetched again
    asyncio.run(mod.fetch_klines(rt, [d], tmp_path))
    assert len(rt.binance_futures.calls) == 1
    # complete: null (old files) is not trusted either
    p.write_text(json.dumps({"day": str(d), "complete": None, "rows": []}))
    assert mod.cached_day_rows(p) is None


def test_fetch_klines_does_not_cache_an_incomplete_day(tmp_path):
    mod = _runner()
    d = date(2026, 11, 5)
    rt = SimpleNamespace(binance_futures=_FakeFutures(complete=False))
    with pytest.raises(RuntimeError, match="incomplete"):
        asyncio.run(mod.fetch_klines(rt, [d], tmp_path))
    assert not (tmp_path / "k1m_um" / f"{d}.json").exists()


def test_book_minutes_ignores_other_fold_version(tmp_path):
    mod = _runner()
    d = date(2026, 11, 5)
    book = tmp_path / "book"
    (book / str(d)).mkdir(parents=True)
    ts = int(datetime(2026, 11, 5, 14, 5, tzinfo=UTC).timestamp())
    row = {"ts": ts, "source": "snapshot"}
    (book / str(d) / "14.json").write_text(json.dumps({"fold_version": mod.FOLD_VERSION, "rows": [row]}))
    (book / str(d) / "15.json").write_text(json.dumps({"fold_version": mod.FOLD_VERSION - 1, "rows": [{**row, "ts": ts + 3600}]}))
    good, hours = mod.book_minutes([d], tmp_path, book)
    assert hours == {mnt(2026, 11, 5, 14, 0)}
    assert good == {ts // 60: 0}


def test_balance_and_sha():
    close = {m: 100.0 for m in range(0, 400)}
    close[199] = 101.0  # trade at 200: r15 = r60 = 0.01
    t = sef.Trade(1, 200, 1, 1)
    s = sef.Selection(t, "train", controls=[300])  # control state 0
    b = sef.balance([s], close, (0.01, 0.01))
    assert b["n"] == 1 and b["d15"] == pytest.approx(-1.0) and b["abs60"] == pytest.approx(1.0)
    lines = sef.control_lines("M", [s])
    assert lines == ["M\ttrain\t1\t+1\t1970-01-01T05:00Z"]
    assert len(sef.sha256_lines(lines)) == 64
    assert sef.control_weights([s, sef.Selection(t, "train", controls=[10, 50])]) == [(300, 1.0), (10, 0.5), (50, 0.5)]
