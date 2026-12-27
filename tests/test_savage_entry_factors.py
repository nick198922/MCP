"""Tests of analytics/savage_entry_factors.py (card IDEA-20261219-savage-system, item 4): selection, AUC, no lookahead."""

from __future__ import annotations

import asyncio
import hashlib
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
