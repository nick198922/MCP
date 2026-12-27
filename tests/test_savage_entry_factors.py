"""Tests of analytics/savage_entry_factors.py (card IDEA-20261219-savage-system, item 4): selection, AUC, no lookahead."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import math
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


def test_runner_defaults_frozen_cut_and_required_trades():
    """Critic B 26.12, blocker 1: the default cut is the frozen 2026-10-29, --select needs an explicit trade table."""
    mod = _runner()
    assert mod.SPLIT == datetime(2026, 10, 29, tzinfo=UTC)
    assert mod.SHARE_FALLBACK == date(2026, 11, 10)
    a = mod.parse_args(["--select", "--trades", "/tmp/t.parquet"])
    assert a.split is None and a.trades == "/tmp/t.parquet"
    with pytest.raises(SystemExit):
        mod.parse_args(["--select"])
    with pytest.raises(SystemExit):
        mod.parse_args(["--run"])
    assert mod.parse_args(["--run", "--trades", "/tmp/t.parquet"]).run is True


def _gate_inputs():
    """Synthetic select json + controls tsv: 3 test trades (ids 5, 6, 7; id 7 without controls), 1 train trade."""
    sel = {
        "freeze": "2026-12-27",
        "split": "2026-10-29",
        "trades_sha256": "rows",
        "covered_t0": [[1, "2026-10-28 15:00"], [5, "2026-10-29 14:00"], [6, "2026-11-02 15:10"], [7, "2026-11-03 15:20"]],
        "modes": {"M": {"train": {"n": 1}, "test": {"n": 3}}},
    }
    ctl = (
        "M\ttrain\t1\t+1\t2026-05-06T15:42Z\nM\ttest\t5\t+1\t2026-11-10T15:00Z\nM\ttest\t6\t-1\t2026-11-11T15:00Z\n"
        "C1\ttest\t7\t+1\t2026-11-12T15:00Z\n"
    )
    reg = {
        "freeze": "2026-12-27",
        "split": "2026-10-29",
        "trades_file_sha256": "file",
        "trades_rows_sha256": "rows",
        "controls_sha256": hashlib.sha256(ctl.encode()).hexdigest(),
        "n_train": 1,
        "n_test": 3,
        "n_paired_test": 2,
        "k0_test_ids": (7,),
    }
    sel["sha256_all"] = reg["controls_sha256"]
    return sel, ctl, reg


def test_run_gate_opens_only_on_registered_inputs():
    """Amendment 27.12 (7): --run opens only when freeze, cut, hashes, 72/34-style counts and k_i = 0 ids match."""
    mod = _runner()
    sel, ctl, reg = _gate_inputs()
    problems, ids = mod.run_gate(sel, ctl, "file", reg)
    assert problems == []
    assert ids == {"paired_test_ids": [5, 6], "k0_test_ids": [7], "k0_train_ids": []}  # a C1-only control does not pair under M
    assert mod.run_gate(sel, ctl, "other", reg)[0]  # trade table changed
    assert mod.run_gate({**sel, "freeze": "2026-12-28"}, ctl, "file", reg)[0]
    assert mod.run_gate(sel, ctl + "M\ttest\t7\t+1\t2026-11-12T15:05Z\n", "file", reg)[0]  # controls changed
    assert mod.run_gate(sel, ctl, "file", {**reg, "n_paired_test": 3})[0]
    assert mod.run_gate(sel, ctl, "file", {**reg, "k0_test_ids": (6,)})[0]
    assert mod.run_gate(sel, ctl, "file", {**reg, "paired_test_ids": (5, 6)})[0] == []
    assert mod.run_gate(sel, ctl, "file", {**reg, "paired_test_ids": (5, 7)})[0]
    assert mod.run_gate(sel, ctl, "file", {**reg, "k0_train_ids": (1,)})[0]


def test_run_gate_checks_select_robust_and_book_digest():
    """Critic B 27.12, blocker 3 and note 4: select json file sha256, robustness lists and the spot-book digest are
    pinned; a registered key without its input refuses."""
    mod = _runner()
    sel, ctl, reg = _gate_inputs()
    rob = "M_gap15\ttest\t5\t+1\t2026-11-10T15:30Z\n"
    sel["robust"] = {"sha256_all": hashlib.sha256(rob.encode()).hexdigest()}
    reg = {**reg, "select_sha256": "sel", "robust_sha256": sel["robust"]["sha256_all"], "book_digest": "book"}
    kw = {"select_sha256": "sel", "robust_text": rob, "book": "book"}
    assert mod.run_gate(sel, ctl, "file", reg, **kw)[0] == []
    assert mod.run_gate(sel, ctl, "file", reg, **{**kw, "book": "refolded"})[0]
    assert mod.run_gate(sel, ctl, "file", reg, **{**kw, "book": None})[0]
    assert mod.run_gate(sel, ctl, "file", reg, **{**kw, "select_sha256": "x"})[0]
    assert mod.run_gate(sel, ctl, "file", reg, **{**kw, "robust_text": rob + rob})[0]
    assert mod.run_gate(sel, ctl, "file", reg, **{**kw, "robust_text": None})[0]


def test_run_gate_refuses_malformed_inputs_cleanly():
    """Critic B 27.12, note 6: a non-numeric id in the TSV or a broken JSON is a mismatch, not a traceback."""
    mod = _runner()
    sel, ctl, reg = _gate_inputs()
    problems, ids = mod.run_gate(sel, ctl + "M\ttest\tabc\t+1\t2026-11-12T15:05Z\n", "file", reg)
    assert problems and problems[0].startswith("malformed") and ids == {}
    assert mod.run_gate({**sel, "covered_t0": [[1, "not a time"]]}, ctl, "file", reg)[0][0].startswith("malformed")
    assert mod.run_gate([], ctl, "file", reg)[0][0].startswith("malformed")


def test_book_digest_scope_and_change(tmp_path):
    """book_digest hashes the top-level files of the trade and control day folders only; a refold changes it."""
    mod = _runner()
    sel, ctl, _ = _gate_inputs()
    days = mod.gate_days(sel, ctl)
    assert days == ["2026-05-06", "2026-10-28", "2026-10-29", "2026-11-02", "2026-11-03", "2026-11-10", "2026-11-11", "2026-11-12"]
    (tmp_path / "2026-11-10").mkdir()
    (tmp_path / "2026-11-10" / "15.json").write_text('{"fold_version": 2}')
    (tmp_path / "2026-12-01").mkdir()  # outside the scope
    (tmp_path / "2026-12-01" / "15.json").write_text("x")
    d1, n1 = mod.book_digest(tmp_path, days)
    line = "2026-11-10/15.json\t" + hashlib.sha256(b'{"fold_version": 2}').hexdigest() + "\n"
    assert (d1, n1) == (hashlib.sha256(line.encode()).hexdigest(), 1)
    (tmp_path / "2026-12-01" / "15.json").write_text("y")
    assert mod.book_digest(tmp_path, days)[0] == d1
    (tmp_path / "2026-11-10" / "15.json").write_text('{"fold_version": 3}')
    assert mod.book_digest(tmp_path, days)[0] != d1


def test_run_registration_pins_n32():
    """The registered run of 27.12: 32 paired test trades, ids 216 and 244 with k_i = 0 apart, controls ff98608d."""
    mod = _runner()
    r = mod.RUN_REG
    assert (r["freeze"], r["split"], r["n_train"], r["n_test"], r["n_paired_test"]) == ("2026-12-27", "2026-10-29", 72, 34, 32)
    assert r["k0_test_ids"] == (216, 244) and r["controls_sha256"].startswith("ff98608d")
    assert r["n_test"] - len(r["k0_test_ids"]) == r["n_paired_test"]
    assert len(r["paired_test_ids"]) == 32 and len(set(r["paired_test_ids"])) == 32
    assert not set(r["paired_test_ids"]) & set(r["k0_test_ids"]) and r["k0_train_ids"] == (142,)
    assert r["select_sha256"].startswith("3e6b50e5") and r["robust_sha256"].startswith("b2c5e1d6")
    assert r["book_digest"] == "7c74bd73f08fc999476005f4af874eda7e070fe3b81e87c40f2b8bfbd5cc04eb"
    assert r["power_fit_075"] >= 0.80 and r["power_sha256"].startswith("1265625c")


def test_power_script_builds_frozen_structure():
    """savage_entry_power.build_parts: k_i = 0 trades left out, weights 1/k_i, test days = NYSE days cut .. freeze-1."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "savage_entry_power.py"
    spec = importlib.util.spec_from_file_location("savage_entry_power_script", path)
    pw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pw)
    sel, ctl, _ = _gate_inputs()
    ctl += "M\ttest\t5\t+1\t2026-11-12T15:00Z\n"
    test, train, info = pw.build_parts(sel, ctl, date(2026, 10, 29), date(2026, 12, 27))
    assert info["test"]["trades"] == 2 and info["train"]["trades"] == 1  # id 7 (C1 only) has k_i = 0 under M
    assert test.n_days == len(pw.v.nyse_days(date(2026, 10, 29), date(2026, 12, 26)))
    assert sorted(test.w0.tolist()) == [0.5, 0.5, 1.0] and test.d1.tolist() == [0, 2]
    assert train.d0.tolist() == [0] and train.d1[0] == train.n_days - 1  # first train day = the control day 2026-05-06


def test_gate_power_analytic_limits():
    """gate_power: with no signal the gate almost never passes; with a huge one it always does; the vectorised
    bootstrap lower bound agrees with day_block_bootstrap on the same draws' estimator."""
    rng = np.random.default_rng(1)
    d1 = np.repeat(np.arange(16), 2)
    d0 = np.repeat(np.arange(32), 5)
    part = sef.PowerPart(40, d1, d0, np.full(160, 0.2))
    p0, _ = sef.gate_power("direct", 0.5, 0.3, part, part, np.random.default_rng(2), n_sim=200, n_boot=100)
    p1, _ = sef.gate_power("direct", 0.99, 0.0, part, part, np.random.default_rng(3), n_sim=50, n_boot=100)
    pf, _ = sef.gate_power("fit", 0.99, 0.0, part, part, np.random.default_rng(4), n_sim=20, n_boot=100)
    assert p0 < 0.05 and p1 == 1.0 and pf == 1.0
    s1, s0 = rng.normal(1, 1, 32), rng.normal(0, 1, 160)
    lo_v, dr = sef.bootstrap_lower(s1, d1, s0, part.w0, d0, 40, np.random.default_rng(5), 4000)
    lo_l, _, _ = sef.day_block_bootstrap(s1, d1, s0, part.w0, d0, 40, np.random.default_rng(6), 4000)
    assert dr == 0.0 and abs(lo_v - lo_l) < 0.02
    with pytest.raises(ValueError):
        sef.gate_power("other", 0.7, 0.3, part, part, rng, n_sim=1)


def test_fit_l2_logistic_matches_penalised_optimum():
    """At the optimum the gradient of mean log-lik - lam/2 ||beta||^2 vanishes; the intercept is not penalised."""
    rng = np.random.default_rng(7)
    x = rng.normal(size=(300, 3))
    y = (x[:, 0] + rng.normal(size=300) > 0).astype(float)
    b = sef.fit_l2_logistic(x, y, lam=0.1)
    xa = np.column_stack([np.ones(300), x])
    pr = 1 / (1 + np.exp(-(xa @ b)))
    g = xa.T @ (pr - y) / 300 + np.r_[0.0, 0.1 * b[1:]]
    assert np.abs(g).max() < 1e-8 and b[1] > 0.5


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


def _day_minutes(days_and_counts: list[tuple[date, int]]) -> list[int]:
    out = []
    for d, k in days_and_counts:
        base = int(datetime(d.year, d.month, d.day, 15, tzinfo=UTC).timestamp()) // 60
        out += [base + i for i in range(k)]
    return out


def test_share_cut_rules():
    days = [date(2026, 1, d) for d in range(1, 31)]
    # 100 trades, 10 per day on days 1..10 -> the 30 % cut is day 8 (30 test trades) but N = 34 shifts it to day 7
    ts = _day_minutes([(date(2026, 1, d), 10) for d in range(1, 11)])
    c = sef.share_cut(ts, days, date(2026, 1, 9))
    assert (c.day, c.rule, c.n_train, c.n_test) == (date(2026, 1, 7), "n_min", 60, 40)
    # 200 trades: 30 % = 60 test trades -> day 15 of 20, train 140, the share binds
    ts2 = _day_minutes([(date(2026, 1, d), 10) for d in range(1, 21)])
    c2 = sef.share_cut(ts2, days, date(2026, 1, 9))
    assert (c2.day, c2.rule, c2.n_train, c2.n_test) == (date(2026, 1, 15), "share", 140, 60)
    # 90 trades: 34 test would leave 56 < 60 train -> fallback day with its counts
    ts3 = _day_minutes([(date(2026, 1, d), 10) for d in range(1, 10)])
    c3 = sef.share_cut(ts3, days, date(2026, 1, 9))
    assert (c3.day, c3.rule, c3.n_train, c3.n_test) == (date(2026, 1, 9), "fallback", 80, 10)


def test_share_cut_only_sees_times_not_order():
    days = [date(2026, 1, d) for d in range(1, 31)]
    ts = _day_minutes([(date(2026, 1, d), 10) for d in range(1, 21)])
    assert sef.share_cut(ts[::-1], days, date(2026, 1, 9)) == sef.share_cut(ts, days, date(2026, 1, 9))


def test_archive_parser_rules():
    m = _archive_module()
    assert m.entry_time("≈2026-12-03T13:03Z") == ("2026-12-03T13:03", 2)
    assert m.entry_time("~2026-07-23T14:12Z..14:18Z (Bybit card)") == ("2026-07-23T14:12", 6)
    assert m.entry_time("2026-09-07T14:50:12Z") == ("2026-09-07T14:50", 1)
    assert m.entry_time("15:51") is None
    assert m.first_price("TradeLocker 63 511 (spoken)") == 63511.0
    assert m.first_price("Binance first touch of 51,734.3 after") == 51734.3
    assert m.first_price("3 BTC at 10x") is None
    assert m.symbol_of({"venue": "Bybit (USDT perp)"}) == "BYBIT:BTCUSDT.P"
    assert m.symbol_of({"exchange": None}) == "BINANCE:BTCUSDT.P"


def _archive_module():
    spec = importlib.util.spec_from_file_location(
        "ssta", Path(__file__).resolve().parents[1] / "scripts" / "savage_stream_trades_archive.py"
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_archive_parser_null_and_between():
    """Critic B 26.12, blocker 2: the annotator's explicit 'null' / 'not legible' / 'between' (notes.json rows)."""
    m = _archive_module()
    # 33H_WQ4oGL4 n2 (id 36): the time is declined, the 15:15 candle is a candidate, not a reading
    t36 = "null: position tool from the 15:15 15m candle, entry label ~68 850; [2:01:46] = 15:46:43 - so either an add"
    assert m.read_time(t36, "2026-03-26") == (None, "")
    # 6qD1kmjdB74 n1 (id 37): a 37-minute window, not 15:25 at 2 min
    t37 = (
        "between ≈15:25 (first 68 114 on Binance; tool already at 68 114.4 at 15:27:04) and 16:02 (chat post); "
        "price at 16:02 was 68 140-68 290 - null within that window"
    )
    assert m.read_time(t37, "2026-04-07")[0] == ("2026-04-07T15:25", 37)
    # yqCQjiDuvoQ n2: 'null: between ...' stays missing (null wins)
    assert m.read_time("null: between the BE hit ~16:08 and ... = 16:25:24", "2026-03-19") == (None, "")
    # tUCRb8Gjp0Y n3: seconds are cut, width from the minutes
    t3 = "between 17:59:03 (frame t08342 still shows the old tool) and 18:15:32 ('Да, я перезашёл')"
    assert m.read_time(t3, "2026-02-19")[0] == ("2026-02-19T17:59", 16)
    assert m.between_time("between 2026-12-16T16:58:20Z and 17:06Z") == ("2026-12-16T16:58", 8)
    assert m.between_time("між 14:53 і 15:26", "2026-03-12") == ("2026-03-12T14:53", 33)
    assert m.between_time("between 14:53 and 15:26") is None  # bare clocks need the stream date
    # a 'between' in parentheses after a time read first is not a range (video timestamps)
    t_vid = "~2026-07-23T14:29Z..14:30Z (between [13:02] closed and [14:05] re-entered)"
    assert m.read_time(t_vid, "2026-07-23") == (("2026-07-23T14:29", 1), "")
    # 5_4u6jTFmQs n2 (id 82): the price is declined -> no entry price
    assert m.price_field("null (Bybit 65 066-65 130 in 14:29-14:30)") is None
    # 8BcrAJNPDtQ n1 (id 253): the stop is not legible -> empty stop, so no fill check
    assert m.price_field("not legible (red axis labels 59,364 and 59,161.9 = day low)") is None
    assert m.price_field("  NULL; a red line ≈80,7xx, survived the 80,716.0 low") is None
    # a 'null' later in the text does not void a value read first
    assert m.price_field("tool stop 81,619.7 (from tool entry ≈82,043) — null for the real position") == 81619.7
    assert m.price_field(68114) == 68114.0
    assert m.is_null("nullable 65 000") is False


# ---------------------------------------------------------------- factor stage (step 3 of amendment 27.12 (7))

T0 = 29_500_000  # an epoch minute (2026-02-01 UTC); synthetic data only
T0_MS = T0 * 60_000


def _agg(rows):
    """aggTrades columns from (ts_ms, price, qty, is_buyer_maker) tuples."""
    ts, px, q, ibm = zip(*rows, strict=True)
    return {
        "ts_ms": np.array(ts, dtype=np.int64),
        "price": np.array(px, float),
        "qty": np.array(q, float),
        "is_buyer_maker": np.array(ibm, bool),
    }


def test_taker_imbalance_window_is_closed_before_t0():
    a = _agg([(T0_MS - 60_000, 100.0, 3.0, False), (T0_MS - 1, 100.0, 1.0, True), (T0_MS, 100.0, 50.0, True)])
    assert sef.taker_imbalance(a, T0_MS - 15 * 60_000, T0_MS) == pytest.approx((300 - 100) / 400)
    assert sef.taker_imbalance(a, T0_MS - 15 * 60_000, T0_MS - 120_000) is None  # no trades -> missing, not 0
    assert sef.taker_imbalance(None, 0, T0_MS) is None


def test_large_net_share_and_poc_offset():
    # a sweep: two aggTrades of one taker in the same ms (3000 + 3000 BTC at 100 = 600 000 USD) is one large order
    a = _agg([(T0_MS - 5000, 100.0, 3000.0, False), (T0_MS - 5000, 100.0, 3000.0, False), (T0_MS - 4000, 100.0, 1000.0, True)])
    assert sef.large_net_share(a, T0_MS - 900_000, T0_MS) == pytest.approx(600_000 / 700_000)
    b = _agg([(T0_MS - 9000, 103.0, 5.0, False), (T0_MS - 8000, 107.0, 5.0, True), (T0_MS - 7000, 121.0, 1.0, False)])
    # most base volume in the level [100, 110): POC centre 105
    assert sef.poc_offset(b, T0_MS - 3_600_000, T0_MS, 110.0) == pytest.approx((110 - 105) / 110)
    assert sef.poc_offset(b, T0_MS - 3_600_000, T0_MS, None) is None


def test_volume_ratio_log_analytic():
    q = dict.fromkeys(range(T0 - 1455, T0), 1.0)
    for m in range(T0 - 15, T0):
        q[m] = 2.0
    q[T0] = 1e9  # the t0 minute is never read
    assert sef.volume_ratio_log(q, T0) == pytest.approx(math.log(2.0))
    del q[T0 - 1000]
    assert sef.volume_ratio_log(q, T0) is None


def _bars(n_prior=1600, r_prior=0.001, r_last=0.002):
    """Geometric closes: constant 1m log return r_prior up to t0-61, then r_last; high = close + 1, low = close - 1."""
    close, lp = {}, math.log(100.0)
    for m in range(T0 - n_prior, T0 + 5):
        lp += r_last if m >= T0 - 60 else r_prior
        close[m] = math.exp(lp)
    high = {m: c + 1 for m, c in close.items()}
    low = {m: c - 1 for m, c in close.items()}
    return sef.Bars1m(close, high, low, dict.fromkeys(close, 1.0))


def test_price_factors_analytic():
    b = _bars()
    q = sef.price_factors(b, T0, 1)
    c = b.close
    assert q["Q1"] == pytest.approx(c[T0 - 1] / c[T0 - 16] - 1)
    assert q["Q2"] == pytest.approx(c[T0 - 1] / c[T0 - 61] - 1)
    assert q["Q5"] == pytest.approx(math.log(2.0))  # RMS 0.002 over RMS 0.001
    hi = max(c[m] for m in range(T0 - 60, T0)) + 1
    lo = min(c[m] for m in range(T0 - 60, T0)) - 1
    assert q["Q4"] == pytest.approx((hi - lo) / c[T0 - 1])
    block_low = min(c[m] for m in range(T0 - 61, T0 - 1)) - 1
    assert q["Q3"] == pytest.approx((block_low - (c[T0 - 1] - 1)) / c[T0 - 1])
    s = sef.price_factors(b, T0, -1)
    assert s["Q1"] == pytest.approx(-q["Q1"]) and s["Q4"] == q["Q4"] and s["Q5"] == q["Q5"]
    block_high = max(c[m] for m in range(T0 - 61, T0 - 1)) + 1
    assert s["Q3"] == pytest.approx((c[T0 - 1] + 1 - block_high) / c[T0 - 1])


def _book_rows(warm_minute=None):
    rows = {}
    for m in range(T0 - 40, T0 + 3):
        rows[m] = {"ts": m * 60, "bid_usd_05": 300.0, "ask_usd_05": 100.0, "bid_usd_1": 500.0, "ask_usd_1": 500.0,
                   "walls_bid": 3, "walls_ask": 1, "source": "snapshot", "warm_s": None}  # fmt: skip
    rows[T0 - 16] = {**rows[T0 - 16], "bid_usd_05": 100.0, "ask_usd_05": 100.0}
    if warm_minute is not None:
        rows[warm_minute] = {**rows[warm_minute], "source": "warm", "warm_s": 10}
    return rows


def _walls():
    lo = (T0 - 30) * 60_000
    return [
        {"side": "bid", "reason": "withdrawn", "close_ms": lo},  # at the window start: in
        {"side": "bid", "reason": "withdrawn", "close_ms": T0_MS - 1},
        {"side": "ask", "reason": "withdrawn", "close_ms": T0_MS - 60_000},
        {"side": "ask", "reason": "pulled_near", "close_ms": T0_MS - 60_000},  # not withdrawn: out
        {"side": "ask", "reason": "withdrawn", "close_ms": T0_MS},  # at t0: out
        {"side": "ask", "reason": "withdrawn", "close_ms": lo - 1},  # before the window: out
    ]


def test_book_factors_and_p12_coverage_rule():
    f = sef.book_factors(_book_rows(), _walls(), T0)
    assert f["P8"] == pytest.approx(0.5) and f["P9"] == pytest.approx(0.0)
    assert f["P10"] == pytest.approx(0.5) and f["P11"] == 2.0 and f["P12"] == 1.0
    assert sef.book_factors(_book_rows(), None, T0)["P12"] is None  # a wall file missing -> unknown, not 0
    g = sef.book_factors(_book_rows(warm_minute=T0 - 31), _walls(), T0)
    assert g["P12"] is None and g["P8"] == pytest.approx(0.5)  # a warm-up row inside t0-31 .. t0-1
    h = sef.book_factors(_book_rows(warm_minute=T0 - 1), _walls(), T0)
    assert h["P8"] is None and h["P11"] is None and h["P10"] is None
    ok_warm = _book_rows()
    ok_warm[T0 - 1] = {**ok_warm[T0 - 1], "source": "warm", "warm_s": 3600}  # warmed up long enough: usable
    assert sef.book_factors(ok_warm, _walls(), T0)["P8"] == pytest.approx(0.5)


def _inputs(after=False):
    """Full synthetic inputs at T0; ``after`` changes every value at or after t0 (and nothing before)."""
    rng = np.random.default_rng(7)
    ts = np.sort(rng.integers(T0_MS - 3_600_000, T0_MS + 600_000, 4000))
    px = 100.0 + rng.normal(0, 0.5, len(ts))
    q = rng.exponential(2.0, len(ts))
    q[::500] = 8000.0  # some large orders
    ibm = rng.random(len(ts)) < 0.45
    if after:
        late = ts >= T0_MS
        px[late] += 50.0
        q[late] *= 10
        ibm[late] = ~ibm[late]
    agg_um = {"ts_ms": ts, "price": px, "qty": q, "is_buyer_maker": ibm}
    agg_spot = {"ts_ms": ts, "price": px * 1.001, "qty": q[::-1].copy(), "is_buyer_maker": ibm[::-1].copy()}
    b = _bars()
    rows = _book_rows()
    walls = _walls()
    if after:
        for m in list(b.close):
            if m >= T0:
                b.close[m] *= 2  # type: ignore[index]
                b.high[m] *= 3  # type: ignore[index]
                b.qvol[m] = 1e9  # type: ignore[index]
        for m in rows:
            if m >= T0:
                rows[m] = {**rows[m], "bid_usd_05": 1.0, "walls_bid": 99}
        walls = [*walls, {"side": "bid", "reason": "withdrawn", "close_ms": T0_MS + 5}]
    return b, agg_um, agg_spot, rows, walls


def test_entry_factors_no_lookahead_and_side_sign():
    """Only closed data before t0: changing every value at or after t0 leaves all factors unchanged."""
    b, um, sp, rows, walls = _inputs()
    f = sef.entry_factors(T0, 1, b, um, sp, rows, walls)
    assert set(f) == set(sef.P_NAMES) | set(sef.Q_NAMES)
    assert all(v is not None for v in f.values())
    assert f["P4"] == pytest.approx(f["P2"] - f["P1"])
    assert f["P6"] != 0.0  # the large orders are inside the window
    g = sef.entry_factors(T0, 1, *_inputs(after=True))
    assert g == pytest.approx(f)
    s = sef.entry_factors(T0, -1, b, um, sp, rows, walls)
    for n in (*sef.P_NAMES, "Q1", "Q2"):
        want = f[n] if n not in sef.SIGNED else -f[n]
        assert s[n] == pytest.approx(want), n
    assert s["Q4"] == f["Q4"] and s["Q5"] == f["Q5"] and s["P5"] == f["P5"]
    miss = sef.entry_factors(T0, 1, b, None, sp, rows, walls)
    assert miss["P1"] is None and miss["P4"] is None and miss["P6"] is None and miss["P2"] is not None
    with pytest.raises(ValueError):
        sef.entry_factors(T0, 0, b, um, sp, rows, walls)


def _obs(tid, y, x, day=date(2026, 11, 2), own=True):
    return sef.Obs(tid, y, T0 + tid * 100 + y, day, {"P1": x, "P2": 0.0}, own)


def test_fit_standardises_on_train_only_and_test_does_not_change_it():
    rng = np.random.default_rng(3)
    train = [_obs(i, 1, 1.0 + rng.normal()) for i in range(30)] + [_obs(i, 0, rng.normal() * 3 + 10) for i in range(30) for _ in range(2)]
    fit = sef.fit_model(train, ["P1", "P2"])
    xs = np.array([o.x["P1"] for o in train])
    assert fit.mean[0] == pytest.approx(xs.mean()) and fit.sd[0] == pytest.approx(xs.std())
    assert fit.sd[1] == 1.0  # constant factor: SD 0 -> 1, its coefficient stays 0
    assert abs(fit.beta[2]) < 1e-9
    test_a = [_obs(100, 1, 5.0), _obs(100, 0, 0.0)]
    test_b = [_obs(100, 1, 500.0), _obs(100, 0, -40.0)]
    f1, _ = sef.model_auc(train, test_a, ["P1", "P2"], [date(2026, 11, 2)], n_boot=0)
    f2, _ = sef.model_auc(train, test_b, ["P1", "P2"], [date(2026, 11, 2)], n_boot=0)
    assert np.allclose(f1.beta, f2.beta) and np.allclose(f1.mean, f2.mean)
    sc = sef.score(fit, test_a)
    assert sc[0] == pytest.approx((5.0 - fit.mean[0]) / fit.sd[0] * fit.beta[1])


def test_evaluate_weights_bootstrap_and_missing_rows():
    d1, d2 = date(2026, 11, 2), date(2026, 11, 3)
    # trade 1 (k = 1) beats its control; trade 2 (k = 2) loses to one of its two controls and beats the other
    obs = [_obs(1, 1, 5.0, d1), _obs(1, 0, 1.0, d1), _obs(2, 1, 3.0, d2), _obs(2, 0, 4.0, d2), _obs(2, 0, 2.0, d2)]
    r = sef.evaluate([o.x["P1"] for o in obs], obs, [d1, d2], n_boot=200)
    # weights: control of 1 -> 1, controls of 2 -> 0.5 each; sum w0 = 2
    want = ((1 * 1 + 1 * 0.5 + 1 * 0.5) + (1 * 1 + 0 * 0.5 + 1 * 0.5)) / (2 * 2)
    assert r.auc == pytest.approx(want) and r.n_trades == 2 and r.n_controls == 3 and r.n_trade_days == 2
    assert r.lo <= r.auc <= r.hi and 0 <= r.dropped < 1
    with pytest.raises(ValueError):
        sef.evaluate([1.0, 0.0], obs[:2], [d2])  # a row outside the bootstrap days
    # a missing factor drops the trade row (no replacement); its controls stay, the trade count shrinks
    gone = [*obs[:2], sef.Obs(2, 1, 0, d2, {"P1": None, "P2": 0.0}), *obs[3:]]
    rows = sef.paired(sef.complete(gone, ["P1"]))
    assert sum(o.y for o in rows) == 1 and sum(1 - o.y for o in rows) == 3
    # perfect separation: AUC 1 and a degenerate CI at 1
    sep = [_obs(i, 1, 10.0 + i, d1 if i % 2 else d2) for i in range(4)] + [_obs(i, 0, float(i), d1 if i % 2 else d2) for i in range(4)]
    r2 = sef.evaluate([o.x["P1"] for o in sep], sep, [d1, d2], n_boot=100)
    assert r2.auc == 1.0 and r2.lo == 1.0 and r2.hi == 1.0


def test_gate_verdict_logic():
    ok = sef.gate_verdict(0.70, 0.56, 0.824, 0.65)
    assert ok[0] == "✓" and "item 5 may start" in ok[1]
    assert "publication" in sef.gate_verdict(0.70, 0.56, 0.824, 0.55)[1]
    assert "publication" in sef.gate_verdict(0.70, 0.56, 0.824, None)[1]
    assert sef.gate_verdict(0.65, 0.5501, 0.5)[0] == "✓"  # passing the gate does not depend on power
    assert sef.gate_verdict(0.649, 0.60, 0.824)[0] == "✗"
    assert sef.gate_verdict(0.80, 0.55, 0.824)[0] == "✗"  # the lower bound must be strictly above 0.55
    assert sef.gate_verdict(0.60, 0.50, 0.79)[0] == "◯"
    assert sef.gate_verdict(float("nan"), float("nan"), 0.9)[0] == "◯"


def test_own_bucket_top_days_and_false_stability():
    d1, d2, d3 = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)
    obs = [
        _obs(1, 1, 1.0, d1),
        _obs(1, 0, 0.0, d1, own=False),
        _obs(2, 1, 1.0, d2),
        _obs(2, 0, 0.0, d2),
        _obs(3, 1, 1.0, d2),
        _obs(3, 0, 0.0, d3),
    ]
    ob = sef.own_bucket(obs)
    assert {o.tid for o in ob if o.y == 1} == {2, 3} and all(o.own for o in ob)
    assert sef.top_trade_days(obs) == [d2, d1]
    wd = sef.without_days(obs, [d2])
    assert {o.tid for o in wd if o.y == 1} == {1}
    assert sef.false_stable_any(15) == pytest.approx(1 - (1 - 0.046 * 0.18) ** 15)
    assert 0.11 < sef.false_stable_any(15) < 0.14


def _synthetic_run(signal=1.5, seed=11):
    """Trades / lists / factor table of a synthetic run: train Aug-Oct 2026, test Nov-Dec 2026, P1 carries the signal."""
    mod = _runner()
    rng = np.random.default_rng(seed)
    split, freeze = date(2026, 10, 29), date(2026, 12, 27)
    tr_days = mod.nyse_days(date(2026, 8, 3), date(2026, 10, 28))[:50]
    te_days = mod.nyse_days(split, date(2026, 12, 24))[:30]
    trades, lists, table = {}, {k: {} for k in ("M", "C1", "C2", "M_K10", "M_gap15", "M_t0cons")}, {}

    def put(m, side, y):
        x = {n: float(rng.normal()) for n in sef.P_NAMES + sef.Q_NAMES}
        x["P1"] += signal * y
        table[(m, side)] = x

    tid = 0
    for part, days in (("train", tr_days), ("test", te_days)):
        for d in days:
            tid += 1
            t0 = int(datetime(d.year, d.month, d.day, 15, 0, tzinfo=UTC).timestamp()) // 60
            side = 1 if tid % 3 else -1
            trades[tid] = {"t0": t0, "side": side, "part": part, "live": tid % 2 == 0, "ann": False,
                           "t0cons": t0 - 2, "z": (0.001, -0.002), "brk": tid % 4 == 0}  # fmt: skip
            put(t0, side, 1)
            put(t0 - 2, side, 1)
            if tid in (7, 60):  # k_i = 0: no controls in any list
                continue
            ctl = [t0 + 7 + 6 * j for j in range(3)]
            for m in ctl:
                put(m, side, 0)
            for mode in lists:
                lists[mode][tid] = {"part": part, "side": side, "minutes": list(ctl)}
    return mod, trades, lists, table, split, freeze


def test_analyse_on_synthetic_data_end_to_end():
    mod, trades, lists, table, split, freeze = _synthetic_run()
    res = mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.824, sd=(0.001, 0.002), n_boot=100)
    assert res["bootstrap_days"][2] == 40
    assert res["main"]["auc"] > 0.75 and res["verdict"][0] == "✓"
    assert {k["id"] for k in res["k0"]} == {7, 60}
    assert res["k0"][0]["z_sd"] == pytest.approx([1.0, -1.0])
    assert res["robust"]["z_dedup15"]["status"].startswith("not computed")
    for key in mod.ROBUST_LABELS:
        assert key in res["robust"], key
    assert res["single"]["P1"]["stable"] is True and "P1" in res["stable"]
    assert "Q1" not in res["single"] and "Q1" in res["single_C2"]
    # a missing factor on one paired test trade: the actual n shrinks, no replacement
    t_miss = next(t for t, v in trades.items() if v["part"] == "test" and t in lists["M"])
    table[(trades[t_miss]["t0"], trades[t_miss]["side"])]["P12"] = None
    res2 = mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.824, n_boot=0)
    assert res2["dropped_test_ids"] == [t_miss] and res2["n_paired_test_complete"] == res["n_paired_test_complete"] - 1
    assert res2["coverage"]["test_trades"]["P12"] == 1
    meta = {"run_day": "2026-12-28", "code": "abc", "command": "cmd", "n_boot": 100, "seed": sef.SEED, "power_direct_070": 0.677,
            "power_fit_075": 0.824, "data": {"days": 3}, "raw": ["verdict ✓"]}  # fmt: skip
    text = mod.write_report(res, meta)
    assert "## Вердикт" in text and "**✓**" in text and "(6а)" in text and "0.677" in text and "| 7 | train |" in text
    assert "(з) дедуплікація 15 хв" in text and "P5 (обсяг" in text


def test_analyse_without_signal_fails_gate_as_registered():
    mod, trades, lists, table, split, freeze = _synthetic_run(signal=0.0, seed=5)
    res = mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.824, n_boot=200)
    assert res["verdict"][0] == "✗"
    res2 = mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.70, n_boot=200)
    assert res2["verdict"][0] == "◯"


def test_parse_lists_and_frozen_trades_refuse_inconsistent_inputs():
    mod = _runner()
    text = "M\ttest\t5\t+1\t2026-11-02T15:10Z\nM\ttest\t5\t+1\t2026-11-03T15:10Z\nC2\ttrain\t1\t-1\t2026-10-01T15:00Z\n"
    lists = mod.parse_lists(text)
    assert lists["M"][5]["minutes"] == [mod._iso_minute("2026-11-02T15:10Z"), mod._iso_minute("2026-11-03T15:10Z")]
    with pytest.raises(ValueError):
        mod.parse_lists(text + "M\ttest\t5\t-1\t2026-11-04T15:10Z\n")
    t0 = mod._t0_minute("2026-11-02 15:00")
    rows = [{"id": 5, "side": "long", "fill_ms": t0 * 60_000, "entry_ms": None, "prec": 1, "live": True, "ann": None}]
    split_min = mod._t0_minute("2026-10-29 00:00")
    tr = mod.frozen_trades({"covered_t0": [[5, "2026-11-02 15:00"]]}, rows, lists, split_min)
    assert tr[5]["part"] == "test" and tr[5]["t0cons"] is None and tr[5]["live"] is True
    with pytest.raises(ValueError):
        mod.frozen_trades({"covered_t0": [[5, "2026-11-02 15:01"]]}, rows, lists, split_min)
    with pytest.raises(ValueError):
        mod.frozen_trades({"covered_t0": [[6, "2026-11-02 15:00"]]}, rows, lists, split_min)
    with pytest.raises(ValueError):  # side of the table differs from the frozen list
        mod.frozen_trades({"covered_t0": [[5, "2026-11-02 15:00"]]}, [{**rows[0], "side": "short"}], lists, split_min)
    with pytest.raises(ValueError):
        mod.frozen_trades({"covered_t0": [[5, "2026-11-02 15:00"]]}, [{**rows[0], "side": 1}], lists, split_min)
    ev = mod.needed_events(tr, lists)
    assert ev[t0] == {1} and ev[mod._iso_minute("2026-10-01T15:00Z")] == {-1}


def test_collect_factors_wiring_on_a_fake_runtime(tmp_path):
    """I/O wiring of the factor stage with a fake runtime and a synthetic fold (no network, no real file)."""
    mod = _runner()
    from tradedesk.analytics.spot_book_history import FOLD_VERSION

    m = mod._t0_minute("2026-11-02 15:00")
    calls = {"vision": [], "agg": []}

    class Vision:
        async def um_klines_daily(self, sym, interval, day):
            calls["vision"].append(day)
            a = mod._t0_minute(f"{day} 00:00")
            return SimpleNamespace(
                data=[[(a + i) * 60_000, 100.0, 101.0 + i % 3, 99.0, 100.0 + (i % 7) * 0.1, 1.0, 100.0 + i % 5] for i in range(1440)]
            )

    class Agg:
        async def windows(self, market, symbol, wins, skip_missing=False):
            calls["agg"].append((market, len(wins)))
            out = []
            for a, z in wins:
                ts = np.arange(a, z, 10_000, dtype=np.int64)
                out.append({"start_ms": a, "end_ms": z, "ts_ms": ts, "price": np.full(len(ts), 100.0), "qty": np.ones(len(ts)),
                            "is_buyer_maker": np.arange(len(ts)) % 3 == 0, "missing": [] if market == "um" else ["x"],
                            "blocks_downloaded": 0, "blocks_cached": 1})  # fmt: skip
            return SimpleNamespace(data=out)

    rt = SimpleNamespace(binance_vision=Vision(), binance_aggtrades=Agg())
    book = tmp_path / "book"
    for h in (14, 15):
        d = book / "2026-11-02"
        d.mkdir(parents=True, exist_ok=True)
        a = mod._t0_minute(f"2026-11-02 {h:02d}:00")
        rows = [{"ts": (a + i) * 60, "bid_usd_05": 2.0, "ask_usd_05": 1.0, "bid_usd_1": 1.0, "ask_usd_1": 1.0, "walls_bid": 1,
                 "walls_ask": 0, "source": "snapshot", "warm_s": None} for i in range(60)]  # fmt: skip
        (d / f"{h:02d}.json").write_text(json.dumps({"fold_version": FOLD_VERSION, "rows": rows, "walls": []}))
    trades = {1: {"t0": m, "side": 1, "part": "test", "live": True, "ann": None, "t0cons": None}}
    table, cov = asyncio.run(mod.collect_factors(rt, {m: {1, -1}}, trades, tmp_path / "cache", book))
    f = table[(m, 1)]
    assert f["P1"] == pytest.approx(table[(m, -1)]["P1"] * -1) and f["P1"] > 0
    assert f["P2"] is None and f["P4"] is None  # spot day missing in the fake archive -> missing, not 0
    assert f["P8"] == pytest.approx(1 / 3) and f["P12"] == 0.0 and f["P5"] is not None and f["Q5"] is not None
    assert sorted(calls["vision"]) == ["2026-11-01", "2026-11-02"] and ("um", 1) in calls["agg"]
    assert cov["agg_missing"]["spot"] == 1 and cov["k1m_days"] == 2 and cov["book_files_bad_or_absent"] == 0
    assert trades[1]["z"] is not None and trades[1]["brk"] in (True, False)
    assert (tmp_path / "cache" / "k1m_full" / "2026-11-02.json").exists()
    assert cov["k1m_gaps"] == {} and cov["warm_by_minute"] == {m: 0.0}
    # --train-dry guard: a cut at the next 00:00 UTC passes, an event at/after the cut raises before any read
    n_vision = len(calls["vision"])
    table2, _ = asyncio.run(
        mod.collect_factors(rt, {m: {1}}, trades, tmp_path / "cache", book, cutoff_min=mod._t0_minute("2026-11-03 00:00"))
    )
    assert table2[(m, 1)] == table[(m, 1)]
    with pytest.raises(AssertionError):
        asyncio.run(mod.collect_factors(rt, {m: {1}}, trades, tmp_path / "c2", book, cutoff_min=mod._t0_minute("2026-11-02 00:00")))
    assert len(calls["vision"]) == n_vision  # cached days, and nothing read for the refused call
    # a day of the 1m archive short of 1440 minutes is reported
    (tmp_path / "cache" / "k1m_full" / "2026-11-01.json").unlink()

    class ShortVision(Vision):
        async def um_klines_daily(self, sym, interval, day):
            f = await super().um_klines_daily(sym, interval, day)
            return SimpleNamespace(data=f.data[:-3])

    rt2 = SimpleNamespace(binance_vision=ShortVision(), binance_aggtrades=Agg())
    _, cov3 = asyncio.run(mod.collect_factors(rt2, {m: {1}}, trades, tmp_path / "cache", book))
    assert cov3["k1m_gaps"] == {"2026-11-01": 3}


def _mini_obs():
    d1, d2, d3 = date(2026, 10, 30), date(2026, 11, 3), date(2026, 11, 4)
    o = lambda tid, y, d: sef.Obs(tid, y, 0, d, {"P1": 1.0})  # noqa: E731
    train = [o(1, 1, d1), o(1, 0, d1), o(1, 0, d3)]
    test = [o(2, 1, d3), o(2, 0, d1), o(2, 0, d2), o(2, 0, d3)]
    return {"train": train, "test": test}, d2


def test_drop_cross_cut_rule_and_orphans():
    obs, cut = _mini_obs()
    out, dropped = sef.drop_cross_cut(obs, cut)
    assert dropped == {"train": 1, "test": 1}
    assert [(o.y, o.day) for o in out["train"]] == [(1, date(2026, 10, 30)), (0, date(2026, 10, 30))]
    assert [o.day for o in out["test"] if o.y == 0] == [date(2026, 11, 3), date(2026, 11, 4)]  # the cut day stays in test
    assert sef.obs_weights(out["test"]).tolist() == [1.0, 0.5, 0.5]  # 1/k_i after the drop
    assert sef.orphan_controls(out["test"]) == 0 and sef.orphan_controls(out["test"][1:]) == 2


def test_warm_row_share():
    t0 = 1000
    rows = {x: {"source": "warm", "warm_s": 10**6} for x in range(t0 - 31, t0 - 21)}  # 10 usable warm rows
    rows.update({x: {"source": "snapshot"} for x in range(t0 - 21, t0)})
    rows[t0 - 1] = {"source": "warm", "warm_s": 1}  # in warm-up: not usable, not counted
    rows[t0] = {"source": "warm", "warm_s": 10**6}  # at t0: never read
    assert sef.warm_row_share(rows, t0) == pytest.approx(10 / 31)


def test_robust_cut_drops_controls_across_the_new_cut():
    """Critic C 27.12, blocker 1: controls of test trades chosen before the new cut must not kill row (д)."""
    mod, trades, lists, table, split, freeze = _synthetic_run()
    early = mnt(2026, 10, 30, 15, 40)  # a test-part day before the cut 2026-11-03
    late = mnt(2026, 11, 5, 15, 40)  # a test-part day after it
    cut_min = mnt(2026, 11, 3, 0, 0)
    moved_test = moved_train = 0
    for tid, t in trades.items():
        if tid not in lists["M"] or t["part"] != "test":
            continue
        m = early + tid if t["t0"] >= cut_min else late + tid
        table[(m, t["side"])] = dict.fromkeys(sef.P_NAMES + sef.Q_NAMES, 0.0)
        lists["M"][tid] = {**lists["M"][tid], "minutes": [*lists["M"][tid]["minutes"], m]}
        moved_test += m < cut_min
        moved_train += m >= cut_min
    assert moved_test > 0 and moved_train > 0
    res = mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.824, n_boot=50)
    row = res["robust"]["d_cut_2026-11-03"]
    assert "auc" in row and math.isfinite(row["auc"]), row
    assert row["cross_cut_dropped"] == {"train": moved_train, "test": moved_test}
    assert "auc" in res["robust"]["d_cut_2026-11-16"]


def test_main_row_not_computed_raises_instead_of_a_verdict():
    mod, trades, lists, table, split, freeze = _synthetic_run()
    for t in trades.values():
        if t["part"] == "test":
            table[(t["t0"], t["side"])]["P3"] = None
    with pytest.raises(mod.MainRowError):
        mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.824, n_boot=0)


def _meta():
    return {"run_day": "2026-12-28", "code": "abc", "command": "cmd", "n_boot": 50, "seed": sef.SEED, "power_direct_070": 0.677,
            "power_fit_075": 0.824, "data": {"days": 3, "k1m_gaps": {"2026-11-02": 2}, "agg_missing": {"um": 0}}, "raw": ["x"]}  # fmt: skip


def test_finish_run_is_atomic_and_report_rebuilds_from_json(tmp_path, monkeypatch):
    mod, trades, lists, table, split, freeze = _synthetic_run()
    warm = {mi: 0.25 for (mi, _s) in table}
    res = mod.analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=0.824, n_boot=50, warm=warm)
    out_json, report = tmp_path / "run.json", tmp_path / "report.md"
    text = mod.finish_run(res, _meta(), trades, table, out_json, report)
    assert report.read_text() == text and json.loads(out_json.read_text())["report_text"] == text
    assert "0.808 на 34" in text and "mde_v3.txt" in text and "2026-11-02: −2" in text and "25.0%" in text
    assert "сезонність не виключено" in text and "ознаки добової сезонності нема" not in text
    assert "чия угода випала" in text and "(е) рахується не на всіх угодах" in text and "повтором не є" in text
    report.unlink()
    assert mod.report_from_json(out_json, report) == 0 and report.read_text() == text  # byte for byte
    report.write_text("edited")
    assert mod.report_from_json(out_json, report) == 2 and report.read_text() == "edited"  # never overwrites
    # an exception while building the report leaves no file at all
    out2, rep2 = tmp_path / "run2.json", tmp_path / "report2.md"

    def boom(res, meta):
        raise KeyError("x")

    monkeypatch.setattr(mod, "write_report", boom)
    with pytest.raises(KeyError):
        mod.finish_run(res, _meta(), trades, table, out2, rep2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["report.md", "run.json"]


def test_train_part_refuses_entries_at_or_after_the_cut():
    mod, trades, lists, table, split, freeze = _synthetic_run()
    split_min = mnt(2026, 10, 29, 0, 0)
    tr, ls, ev = mod.train_part(trades, lists, split_min)
    assert tr and all(t["t0"] < split_min for t in tr.values()) and max(ev) < split_min
    assert all(e["part"] == "train" for lst in ls.values() for e in lst.values())
    tid = next(t for t, v in trades.items() if v["part"] == "test" and t in lists["M"])
    bad = {**lists, "M": {**lists["M"], tid: {**lists["M"][tid], "part": "train"}}}
    with pytest.raises(AssertionError):
        mod.train_part(trades, bad, split_min)
    tid2 = next(t for t, v in trades.items() if v["part"] == "train" and t in lists["M"])
    late = {**lists, "C2": {**lists["C2"], tid2: {**lists["C2"][tid2], "minutes": [split_min + 600]}}}
    with pytest.raises(AssertionError):  # a train control at/after the cut
        mod.train_part(trades, late, split_min)
    book = mod.BookStore(Path("/nonexistent"), cutoff_min=split_min)
    with pytest.raises(AssertionError):
        book.inputs(split_min + 5)
