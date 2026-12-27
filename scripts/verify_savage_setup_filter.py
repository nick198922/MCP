"""Item 5 of docs/ideas/IDEA-20261219-savage-system.md: the setup with the entry filter ("Реєстрація п. 5", 27.12).

Stages (step (3) of the registration's order; the trade rules live in ``analytics/savage_setup_filter.py``):

``--tau``  scores of the base-situation events of the train days only, no exits and no trade simulation: checks the
           frozen model P (sha256 of ``run_2026-12-27.json`` and ``controls_2026-12-27.tsv``, beta reproduced by
           ``fit_model(paired(complete(train)))`` within 1e-8) and the frozen tau day list (sha256; 2025-07-04 dropped by
           code), builds the events per day (C1 in ET [06:30, 12:30), 30-min same-side dedup, all 12 factors with P12 on
           walls with ``close_ms + GRACE_MS <= t0``), and writes ``tau_<freeze>.json``: tau by the registered rule,
           the sha256 of the event list it is the median of, the robustness thresholds (г) and (ґ), skip counts by
           source. ``--limit-days N`` / ``--day-range FROM:TO`` only warm the per-day factor cache and print counts
           (no score, no tau).
``--e1``   the single E1 run (test days 2026-10-29 .. 2026-12-24) and ``--e2`` (plus forward days from 2026-12-28).
           Both refuse until ``TAU_REG`` and ``E1_REG`` below hold the committed tau and digests, the code files are
           clean against HEAD and the frozen inputs match; E2 also waits for its trigger (>= 200 filter trades or
           2027-03-31). Output ``e1_<day>.json`` / ``e2_<day>.json`` in the cache (never overwritten).

Network only through the runtime providers (``build_server()``): ``rt.binance_vision.um_klines_daily`` (1m USD-M, cache
``savage_entry_factors/k1m_full``), ``rt.binance_aggtrades.windows`` (aggTrades [t0-60, t0), USD-M and spot) and
``rt.exchanges.funding_rate_history_range`` (Binance USD-M funding, E stages only). The spot-book fold is read from
``~/.cache/tradedesk-agents/spot_book/BTCUSDT/<day>/<HH>.json``.

Usage:
  uv run python scripts/verify_savage_setup_filter.py --tau [--limit-days N | --day-range FROM:TO]
  uv run python scripts/verify_savage_setup_filter.py --e1 | --e2
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_savage_entry_factors as v  # noqa: E402

from tradedesk.analytics import savage_entry_factors as sef  # noqa: E402
from tradedesk.analytics import savage_setup_filter as ssf  # noqa: E402
from tradedesk.analytics.savage_detector import HOLIDAYS  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE = v.CACHE_ROOT / "savage_p5"
EF_CACHE = v.CACHE_ROOT / "savage_entry_factors"
FREEZE = "2026-12-27"
FACTORS_VERSION = 1  # per-day factor cache format; bump when the event or factor code changes
TRAIN_FROM, TRAIN_TO = date(2025, 6, 28), date(2026, 10, 28)
TEST_FROM, TEST_TO = date(2026, 10, 29), date(2026, 12, 24)
FORWARD_FROM = date(2026, 12, 28)
E2_TRIGGER_N, E2_TRIGGER_DATE = 200, date(2027, 3, 31)
SEED, N_BOOT, LEVEL = 20261227, 10_000, 0.975
SD_R, DESIGN = 1.2, 1.3  # registration, "Потужність, до даних"
CODE_FILES = (
    "scripts/verify_savage_setup_filter.py",
    "src/tradedesk/analytics/savage_setup_filter.py",
    "scripts/verify_savage_entry_factors.py",
    "src/tradedesk/analytics/savage_entry_factors.py",
    # the result also depends on these (calendars, GRACE_MS, the spot-book fold; critic C 27.12, item 2)
    "src/tradedesk/analytics/savage_detector.py",
    "src/tradedesk/analytics/tradfi_offhours.py",
    "src/tradedesk/analytics/book_walls.py",
    "scripts/spot_book_fold.py",
)
NO_1M_MIN_AGE_DAYS = 3  # a 404 for a day younger than this may be "not published yet": raised, never cached
# Frozen inputs named in the registration ("Що фіксується sha256 до E1").
MODEL_REG = {
    "run_json_sha256": "15f579b18f5e77d2b434d5dc9f5f37ee6c09c746d084c86ff00d24b62cd0eb69",
    "controls_sha256": "ff98608d6c4dbb1d4728e9673de967a688e16e645c3f6ca951981bf19a7b3670",
    "beta_tol": 1e-8,
    "tau_days_sha256": "6031bbf6632f28505bcb196dd32b7892fdc7ba6a25226cac3af044cff32fb883",
    "n_tau_days_file": 207,
    "n_tau_days": 206,
}
# Filled from the --tau output and committed (card, step (3)) before E1; None keeps --e1 / --e2 closed.
TAU_REG: dict[str, object] = {
    "tau": -0.09075590387317221,
    "rule": "snapshot",
    "events_sha256": "67deca6ece9a00d17714dee272c172707ede63f1ceb324c843580448e67a086f",
    "tau_json_sha256": "babc2c420ae44295113cc7c727202f8ae92d79d99420104821cc9ca6f9083578",
}
# Filled after the 21-24.12 fold and committed before E1 (sha256 over test-day files; see test_digests()).
E1_REG: dict[str, object] = {
    "test_book_digest": "3f4eb84dc5600bdf080fc6212f6d487a10ee687f646effa60f81095b857b7376",
    "test_k1m_digest": "94fd7834c6e8f96e83083c149b552f612f1a5cd364de06b11976ee7b467a38fb",
    "registration_commit": "cd4e37c8",  # last edit of the registration text (critic B 27.12, blocker 1); first was 627f7c7c
}


def log(msg: str) -> None:
    v.log(msg)


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def code_state() -> str:
    """HEAD with '+dirty' when any item-5 code file differs from it or is not tracked (``git diff`` does not see an
    untracked file; critic C 27.12, item 2)."""
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", *CODE_FILES], cwd=ROOT).returncode != 0
        untracked = subprocess.run(["git", "ls-files", "--error-unmatch", "--", *CODE_FILES], cwd=ROOT, capture_output=True).returncode != 0
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return head + ("+dirty" if dirty or untracked else "")


LOADED_CODE = code_state()  # read once at import, when every CODE_FILES module is loaded (critic B re-review 3, item 8)
_PINNED_CODE: str | None = None  # set by run_e from LOADED_CODE: the code this process actually loaded


def code_stamp() -> str:
    """The code state stamped on cached days and on the result: pinned at the start of an E run, so a commit that
    lands in the shared clone mid-run cannot relabel days computed by the older code (critic B re-review 27.12, item 6)."""
    return _PINNED_CODE or code_state()


def iso(m: int) -> str:
    return sef.minute_dt(m).strftime("%Y-%m-%dT%H:%MZ")


# ---------------------------------------------------------------- frozen model P


def load_model(ef_cache: Path) -> tuple[sef.Fit, list[float], list[float], list[str]]:
    """Model P of item 4 reproduced from the frozen run JSON and control list. Returns (fit, scores and weights of the
    train M controls for robustness (ґ), problems). Any problem keeps every stage closed."""
    run_p, ctl_p = ef_cache / f"run_{FREEZE}.json", ef_cache / f"controls_{FREEZE}.tsv"
    probs = [f"missing {p}" for p in (run_p, ctl_p) if not p.exists()]
    if probs:
        return None, [], [], probs  # type: ignore[return-value]
    if sha256_file(run_p) != MODEL_REG["run_json_sha256"]:
        probs.append(f"{run_p.name} sha256 differs from the registration")
    if sha256_file(ctl_p) != MODEL_REG["controls_sha256"]:
        probs.append(f"{ctl_p.name} sha256 differs from the registration")
    j = json.loads(run_p.read_text())
    table = {(int(m), int(s)): f for m, s, f in j["factors"]}
    trades = {int(k): t for k, t in j["trades"].items()}
    lists = v.parse_lists(ctl_p.read_text())
    split_min = int(datetime(TEST_FROM.year, TEST_FROM.month, TEST_FROM.day, tzinfo=UTC).timestamp()) // 60
    train = sef.paired(sef.complete(v.build_obs(trades, lists["M"], table, split_min)["train"], sef.P_NAMES))
    fit = sef.fit_model(train, sef.P_NAMES)
    d_beta = float(np.max(np.abs(fit.beta - np.asarray(j["result"]["model"]["beta"], dtype=float))))
    if not d_beta <= MODEL_REG["beta_tol"]:
        probs.append(f"reproduced beta differs by {d_beta:.3g} > {MODEL_REG['beta_tol']}")
    log(f"model P: n trades {fit.n_trades}, controls {fit.n_controls}, max |d beta| {d_beta:.3g}")
    w = sef.obs_weights(train)
    ctl = [(o, wi) for o, wi in zip(train, w, strict=True) if o.y == 0]
    return fit, [ssf.linear_score(fit, o.x) for o, _ in ctl], [float(wi) for _, wi in ctl], probs


def load_tau_days(cache: Path) -> tuple[list[date], list[str]]:
    p = cache / f"tau_days_{FREEZE}.json"
    if not p.exists():
        return [], [f"missing {p}"]
    probs = [] if sha256_file(p) == MODEL_REG["tau_days_sha256"] else [f"{p.name} sha256 differs from the registration"]
    raw = json.loads(p.read_text())["days"]
    days = ssf.tau_days(raw)
    if len(raw) != MODEL_REG["n_tau_days_file"] or len(days) != MODEL_REG["n_tau_days"]:
        probs.append(f"tau days: {len(raw)} in the file, {len(days)} used (expected 207 / 206)")
    if any(not TRAIN_FROM <= d <= TRAIN_TO for d in days):
        probs.append("a tau day lies outside the train period")
    return days, probs


# ---------------------------------------------------------------- per-day events and factors


async def day_bars(rt, d: date) -> dict[int, list[float]]:
    """1m USD-M bars of UTC days D-1 and D by minute: [open, high, low, close, quote volume]."""
    out: dict[int, list[float]] = {}
    for x in (d - timedelta(days=1), d):
        for r in await v.k1m_full_day(rt, x, EF_CACHE):
            out[int(r[0]) // 60_000] = [r[1], r[2], r[3], r[4], r[6]]
    return out


def as_ohlc(bars: dict[int, list[float]]) -> tuple[ssf.Ohlc, sef.Bars1m]:
    o, h, lo, c, q = ({k: r[i] for k, r in bars.items()} for i in range(5))
    return ssf.Ohlc(o, h, lo, c), sef.Bars1m(c, h, lo, q)


def read_day_doc(p: Path, day: date | None = None) -> dict | None:
    """Cached per-day document of the current ``FACTORS_VERSION``, or None (absent, truncated or unreadable JSON, old
    version): the day is then computed again."""
    if not p.exists():
        return None
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("version") != FACTORS_VERSION:
        return None
    # Test and forward days must come from the current code (critic B 27.12, blocker 2): a restart after a code change
    # without a version bump must not mix days of two code states. Train (tau) days were cached before this rule.
    if day is not None and day >= TEST_FROM and doc.get("code") != code_stamp():
        return None
    return doc


def archive_absent(e: Exception, d: date, today: date) -> bool:
    """True only for the archive's genuine "file not there" answer (HTTP 404 -> ``data_unavailable``) for a day old
    enough to be published. Timeouts, 5xx, 429, bad zips and a 404 of a recent day are failures, not an absent day
    (critic C 27.12, blocker 1)."""
    return getattr(e, "reason", None) == "data_unavailable" and (today - d).days >= NO_1M_MIN_AGE_DAYS


async def day_record(rt, d: date, cache: Path, book_dir: Path, *, today: date | None = None) -> dict:
    """Events of ET day ``d`` after dedup with their 12 factors, snapshot flag and skip reasons; per-day JSON cache
    (written atomically). No score and no exit here. Only an archive 404 of a published day is cached as ``no_1m``;
    any other ``ProviderError`` propagates and leaves the cache untouched."""
    from tradedesk.core.errors import ProviderError

    p = cache / "factors" / f"{d}.json"
    doc = read_day_doc(p, d)
    if doc is not None:
        return doc
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        bars = await day_bars(rt, d)
    except ProviderError as e:
        if not archive_absent(e, d, today or datetime.now(UTC).date()):
            raise
        doc = {"day": str(d), "version": FACTORS_VERSION, "no_1m": f"{e.reason}: {e.detail}", "events": [], "code": code_stamp()}
        v._atomic_write(p, json.dumps(doc))
        return doc
    ohlc, b1 = as_ohlc(bars)
    events = ssf.dedup_events(ssf.day_signals(ohlc, d, HOLIDAYS))
    ms = sorted({e.minute for e in events})
    agg: dict[str, dict] = {"um": {}, "spot": {}}
    for market in agg:
        if ms:
            agg[market], _ = await v.agg_windows(rt, market, ms)
    book = v.BookStore(book_dir)
    out = []
    for e in events:
        rows, walls = book.inputs(e.minute)
        x = ssf.p5_factors(e.minute, e.side, b1, agg["um"][e.minute], agg["spot"][e.minute], rows, walls)
        out.append({"m": e.minute, "side": e.side, "x": x, "snap": ssf.snapshot_row(rows, e.minute), "reasons": ssf.missing_reasons(x)})
    doc = {"day": str(d), "version": FACTORS_VERSION, "events": out, "book_files_bad": book.n_bad, "code": code_stamp()}
    v._atomic_write(p, json.dumps(doc))
    return doc


def events_of(doc: dict) -> list[ssf.Event]:
    d = date.fromisoformat(doc["day"])
    return [ssf.Event(int(e["m"]), int(e["side"]), d) for e in doc["events"]]


async def collect(rt, days: list[date], cache: Path, book_dir: Path) -> list[dict]:
    t0, docs = time.time(), []
    for i, d in enumerate(days):
        docs.append(await day_record(rt, d, cache, book_dir))
        if (i + 1) % 10 == 0 or i + 1 == len(days):
            n = sum(len(x["events"]) for x in docs)
            log(f"days {i + 1}/{len(days)} ({d}), events {n}, {time.time() - t0:.0f}s")
    return docs


def no_1m_days(docs: list[dict]) -> list[str]:
    """Days cached as absent from the 1m archive; E stages refuse on any (critic C 27.12, blocker 1 (d))."""
    return [str(doc["day"]) for doc in docs if "no_1m" in doc]


def coverage_counts(docs: list[dict]) -> dict:
    c: Counter = Counter()
    for doc in docs:
        c["days"] += 1
        c["days_no_1m"] += "no_1m" in doc
        for e in doc["events"]:
            # reasons recomputed from the cached factors (the split book_rows / book_wall came after the cache was
            # warmed; the factor values and the complete / skipped split are the same, critic C 27.12, item 5)
            reasons = ssf.missing_reasons(e["x"])
            c["events"] += 1
            c["complete"] += not reasons
            c["complete_snapshot"] += (not reasons) and e["snap"] is True
            for r in reasons:
                c[f"skip_{r}"] += 1
    return dict(c)


# ---------------------------------------------------------------- --tau


def run_tau(a: argparse.Namespace) -> int:
    cache = Path(a.cache_dir).expanduser()
    fit, ctl_s, ctl_w, probs = load_model(EF_CACHE)
    days, p2 = load_tau_days(cache)
    probs += p2
    if probs:
        print("--tau refuses:\n  " + "\n  ".join(probs), file=sys.stderr)
        return 2
    partial = bool(a.limit_days or a.day_range)
    if a.day_range:
        lo, hi = (date.fromisoformat(x) for x in a.day_range.split(":"))
        days = [d for d in days if lo <= d <= hi]
    if a.limit_days:
        days = days[: a.limit_days]
    out = cache / f"tau_{FREEZE}.json"
    if not partial and out.exists():
        print(f"--tau refuses: {out} exists (tau is fixed once; delete it only with a written reason)", file=sys.stderr)
        return 2
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log(f"--tau over {len(days)} train days{' (partial: counts only)' if partial else ''}")
    docs = asyncio.run(collect(rt, days, cache, Path(a.book_dir).expanduser()))
    cov = coverage_counts(docs)
    print(json.dumps(cov, sort_keys=True))
    if partial:
        return 0
    rows = [(e["m"], e["side"], ssf.linear_score(fit, e["x"]), e["snap"]) for doc in docs for e in doc["events"] if not e["reasons"]]
    t = ssf.tau_from_events(rows)
    used = {(m, s) for m, s in t.used}
    used_scores = [r[2] for r in rows if (r[0], r[1]) in used]
    lines = "".join(f"{iso(m)}\t{s:+d}\n" for m, s in t.used)
    res = {
        "freeze": FREEZE,
        "code": code_state(),
        "tau": t.tau,
        "rule": t.rule,
        "n_used": t.n_used,
        "n_snapshot": t.n_snapshot,
        "n_complete": t.n_complete,
        "events_sha256": hashlib.sha256(lines.encode()).hexdigest(),
        "robust": {
            "g_upper_third": float(np.quantile(used_scores, 2 / 3)),
            "g_upper_quarter": float(np.quantile(used_scores, 3 / 4)),
            "gg_weighted_median_M_controls": ssf.weighted_median(ctl_s, ctl_w),
        },
        "coverage": cov,
        "inputs": dict(MODEL_REG),
        "used_events": lines.splitlines(),
    }
    v._atomic_write(out, json.dumps(res, indent=1))
    print(json.dumps({k: res[k] for k in ("tau", "rule", "n_used", "n_snapshot", "n_complete", "events_sha256", "robust")}, indent=1))
    log(f"wrote {out} sha256 {sha256_file(out)}; put tau, rule, events_sha256 and this sha256 into TAU_REG and the card")
    return 0


# ---------------------------------------------------------------- E stages


def nyse(a: date, b: date) -> list[date]:
    return v.nyse_days(a, b)


def test_digests(days: list[date], book_dir: Path) -> dict[str, str]:
    """Book digest of the test days (``v.book_digest``) and sha256 over sorted lines '<day>\\t<sha256>' of the cached 1m
    files of the test days and their D-1."""
    need = sorted({x for d in days for x in (d - timedelta(days=1), d)})
    lines = []
    for x in need:
        p = EF_CACHE / "k1m_full" / f"{x}.json"
        lines.append(f"{x}\t{sha256_file(p) if p.exists() else 'absent'}\n")
    return {
        "test_book_digest": v.book_digest(book_dir, [str(d) for d in days])[0],
        "test_k1m_digest": hashlib.sha256("".join(lines).encode()).hexdigest(),
    }


def e_gate(cache: Path, book_dir: Path) -> list[str]:
    """Everything that must hold before E1 / E2 opens (registration, "Що фіксується sha256 до E1")."""
    probs = [f"TAU_REG[{k!r}] is not committed yet" for k, x in TAU_REG.items() if x is None]
    probs += [f"E1_REG[{k!r}] is not committed yet" for k, x in E1_REG.items() if x is None]
    if not re.fullmatch(r"[0-9a-f]{40}", LOADED_CODE) or code_state() != LOADED_CODE:
        probs.append(
            f"item-5 code differs from HEAD, is unknown, or changed since this process loaded it (loaded {LOADED_CODE}; "
            "commit first and restart; the run records the commit)"
        )
    if probs:
        return probs
    tp = cache / f"tau_{FREEZE}.json"
    if not tp.exists() or sha256_file(tp) != TAU_REG["tau_json_sha256"]:
        return [f"{tp.name} is absent or its sha256 differs from TAU_REG"]
    doc = json.loads(tp.read_text())
    for k in ("tau", "rule", "events_sha256"):
        if doc.get(k) != TAU_REG[k]:
            probs.append(f"{tp.name}: {k} differs from TAU_REG")
    got = test_digests(nyse(TEST_FROM, TEST_TO), book_dir)
    probs += [f"{k} differs from E1_REG (got {x})" for k, x in got.items() if x != E1_REG[k]]
    reg = str(E1_REG["registration_commit"])
    if subprocess.run(["git", "merge-base", "--is-ancestor", reg, "HEAD"], cwd=ROOT).returncode != 0:
        probs.append(f"registration commit {reg} is not an ancestor of HEAD")
    return probs


async def funding_rates(rt, a: date, b: date, cache: Path) -> dict[int, float]:
    """Binance USD-M BTCUSDT funding settlements of [a, b] by epoch minute (cached once complete)."""
    p = cache / f"funding_{a}_{b}.json"
    if p.exists():
        try:
            return {int(k): float(x) for k, x in json.loads(p.read_text()).items()}
        except (OSError, ValueError, AttributeError):
            pass  # truncated or foreign file: fetch again
    lo = int(datetime(a.year, a.month, a.day, tzinfo=UTC).timestamp() * 1000)
    hi = int(datetime(b.year, b.month, b.day, 23, 59, tzinfo=UTC).timestamp() * 1000)
    f = await rt.exchanges.funding_rate_history_range("binanceusdm", "BTC/USDT:USDT", lo, hi)
    out = {int(r["timestamp"]) // 60_000: float(r["fundingRate"]) for r in f.data["rows"] if r.get("fundingRate") is not None}
    if f.data.get("complete"):
        v._atomic_write(p, json.dumps(out))
    return out


def variants(tau: float, robust: dict) -> dict[str, dict]:
    """Main, base and every robustness variant of the registration ("Стійкість"); only 'main' gives the verdict."""
    base = {"tau": tau, "one_position": True, "sim": {}, "side": None, "cover": True}
    vs = {
        "main": base,
        "base": {**base, "tau": -np.inf},
        "a_t1_1R": {**base, "sim": {"t1_r": 1.0}},
        "a_t1_2R": {**base, "sim": {"t1_r": 2.0}},
        "b_all_at_t1": {**base, "sim": {"t1_share": 1.0}},
        "v_s_032": {**base, "sim": {"s": 0.0032}},
        "v_s_062": {**base, "sim": {"s": 0.0062}},
        "g_tau_third": {**base, "tau": robust["g_upper_third"]},
        "g_tau_quarter": {**base, "tau": robust["g_upper_quarter"]},
        "gg_tau_controls": {**base, "tau": robust["gg_weighted_median_M_controls"]},
        "d_no_one_position": {**base, "one_position": False},
        "e_maker": {**base, "sim": {"variant": "maker"}},
        "e_maker_base": {**base, "tau": -np.inf, "sim": {"variant": "maker"}},
        "ye_long": {**base, "side": 1},
        "ye_short": {**base, "side": -1},
        "z_cost_x1_5": {**base, "sim": {"cost_mult": 1.5}},
        "i_base_all_events": {**base, "tau": -np.inf, "cover": False},
    }
    return vs


def day_selection(spec: dict, d: date, evs: list[dict], ohlc: ssf.Ohlc, fit: sef.Fit, funding: dict[int, float]) -> ssf.Selection:
    """Steps (3)-(5) of one ET day for one variant (events are the cached dedup output of steps (1)-(2))."""
    end, fm = ssf.session_end_minute(d), ssf.funding_minute(d)
    events = [ssf.Event(e["m"], e["side"], d) for e in evs if spec["side"] in (None, e["side"])]
    sc = {(e["m"], e["side"]): ssf.linear_score(fit, e["x"]) for e in evs if not e["reasons"]}
    return ssf.select_trades(
        events,
        (lambda e: (e.minute, e.side) in sc) if spec["cover"] else (lambda e: True),
        lambda e: spec["tau"] == -np.inf or sc[(e.minute, e.side)] >= spec["tau"],
        lambda e: ssf.simulate_trade(ohlc, e.minute, e.side, end, funding_at=fm, funding_rate=funding.get(fm), **spec["sim"]),
        one_position=spec["one_position"],
    )


def run_variant(spec: dict, day_data: list[tuple[date, list[dict], ssf.Ohlc]], fit: sef.Fit, funding: dict[int, float]):
    trades, counts, fmiss = [], Counter(), 0
    for d, evs, ohlc in day_data:
        sel = day_selection(spec, d, evs, ohlc, fit, funding)
        counts.update(sel.counts)
        for _e, r in sel.trades:
            trades.append((d, r))
            fmiss += r.funding_missing
    counts["funding_missing"] = fmiss
    return trades, dict(counts)


def ci_of(days: list[date], *arms: list) -> dict:
    sums = [ssf.day_sums(days, [(d, r.r_net) for d, r in t if d in set(days)]) for t in arms]
    c = ssf.day_block_ci(sums, seed=SEED, n_boot=N_BOOT, level=LEVEL)
    return {"point": c.point, "lo": c.lo, "hi": c.hi, "n": c.n, "dropped": c.n_dropped}


def run_e(a: argparse.Namespace, stage: str) -> int:
    cache, book_dir = Path(a.cache_dir).expanduser(), Path(a.book_dir).expanduser()
    fit, _, _, probs = load_model(EF_CACHE)
    probs += e_gate(cache, book_dir)
    if probs:
        print(f"--{stage} refuses:\n  " + "\n  ".join(probs), file=sys.stderr)
        return 2
    global _PINNED_CODE
    _PINNED_CODE = LOADED_CODE
    out = cache / f"{stage}_{datetime.now(UTC).date()}.json"
    if any(cache.glob(f"{stage}_*.json")):
        print(f"--{stage} refuses: an {stage} output already exists in {cache} (the run is single)", file=sys.stderr)
        return 2
    tau_doc = json.loads((cache / f"tau_{FREEZE}.json").read_text())
    days = nyse(TEST_FROM, TEST_TO)
    fwd = nyse(FORWARD_FROM, datetime.now(UTC).date() - timedelta(days=2)) if stage == "e2" else []
    all_days = days + fwd
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    async def go():
        docs = await collect(rt, all_days, cache, book_dir)
        if no_1m_days(docs):
            return docs, {}, []
        funding = await funding_rates(rt, all_days[0], all_days[-1], cache)
        data = []
        for doc in docs:
            d = date.fromisoformat(doc["day"])
            data.append((d, doc["events"], as_ohlc(await day_bars(rt, d))[0]))
        return docs, funding, data

    docs, funding, data = asyncio.run(go())
    bad = no_1m_days(docs)
    if bad:
        print(f"--{stage} refuses: no 1m archive for {', '.join(bad)} (a data failure on an E day, not coverage)", file=sys.stderr)
        return 2
    res: dict = {"stage": stage, "code": code_stamp(), "tau": TAU_REG, "coverage": coverage_counts(docs), "rows": {}}
    if fwd:
        res["forward_digest"] = v.book_digest(book_dir, [str(d) for d in fwd])[0]
    trades_by: dict[str, list] = {}
    for name, spec in variants(float(TAU_REG["tau"]), tau_doc["robust"]).items():  # type: ignore[arg-type]
        try:
            trades_by[name], counts = run_variant(spec, data, fit, funding)
        except ssf.MissingBar as e:
            print(f"--{stage} stops: {e} (no rule for a missing bar in the registration; ask in the card)", file=sys.stderr)
            return 3
        res["rows"][name] = {"counts": counts, "ci": ci_of(all_days, trades_by[name])}
    main_n = len(trades_by["main"])
    if stage == "e2" and main_n < E2_TRIGGER_N and datetime.now(UTC).date() < E2_TRIGGER_DATE:
        print(f"--e2: trigger not met ({main_n} < {E2_TRIGGER_N} filter trades before {E2_TRIGGER_DATE}); nothing estimated")
        return 0
    res["increment"] = ci_of(all_days, trades_by["main"], trades_by["base"])
    res["increment_maker"] = ci_of(all_days, trades_by["e_maker"], trades_by["e_maker_base"])
    day_r = Counter()
    for d, r in trades_by["main"]:
        day_r[d] += r.r_net
    top2 = {d for d, _ in sorted(day_r.items(), key=lambda kv: -abs(kv[1]))[:2]}
    res["rows"]["zh_without_top2_days"] = {
        "ci": ci_of([d for d in all_days if d not in top2], trades_by["main"]),
        "days": sorted(map(str, top2)),
    }
    half = len(days) // 2
    res["rows"]["i_first_half"] = {"ci": ci_of(days[:half], trades_by["main"])}
    res["rows"]["i_second_half"] = {"ci": ci_of(days[half:], trades_by["main"])}
    if fwd:
        res["rows"]["yi_forward_only"] = {"ci": ci_of(fwd, trades_by["main"])}
        res["forward_point"] = res["rows"]["yi_forward_only"]["ci"]["point"]
    res["power"] = {
        "n": main_n,
        "mde": ssf.mde(SD_R, DESIGN, main_n),
        "power_reject_at_-0.33R": ssf.power_reject(-0.33, SD_R, DESIGN, main_n),
    }
    res["trades_main"] = [
        {
            "day": str(d),
            "m": iso(r.minute),
            "side": r.side,
            "r_net": r.r_net,
            "r_gross": r.r_gross,
            "cost_r": r.cost_r,
            "fund_r": r.funding_r,
            "exits": [[iso(f.minute), f.kind, f.share] for f in r.fills],
        }
        for d, r in trades_by["main"]
    ]
    if code_state() != _PINNED_CODE:
        print(f"--{stage} refuses to write: the code changed during the run ({_PINNED_CODE} -> {code_state()})", file=sys.stderr)
        return 2
    v._atomic_write(out, json.dumps(res, indent=1, default=str))
    for name, row in res["rows"].items():
        c = row["ci"]
        print(f"{name:24s} n {c['n']:4d}  E[R] {c['point']:+.3f}  97.5% CI [{c['lo']:+.3f}, {c['hi']:+.3f}]  dropped {c['dropped']}")
    print(f"increment (main - base): {res['increment']}")
    log(f"wrote {out}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--tau", action="store_true", help="tau from the train events (no exits)")
    g.add_argument("--e1", action="store_true", help="single E1 run (refuses until tau and digests are committed)")
    g.add_argument("--e2", action="store_true", help="E2 run on the trigger")
    p.add_argument("--limit-days", type=int, default=0, help="--tau: first N tau days only, counts only")
    p.add_argument("--day-range", default="", help="--tau: FROM:TO, warm the factor cache of those days, counts only")
    p.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    p.add_argument("--book-dir", default=str(v.BOOK))
    return p.parse_args(argv)


def main() -> int:
    a = parse_args()
    if a.tau:
        return run_tau(a)
    return run_e(a, "e1" if a.e1 else "e2")


if __name__ == "__main__":
    raise SystemExit(main())
