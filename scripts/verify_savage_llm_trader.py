"""Item 13 of IDEA-20261219-savage-system: an LLM trader on Savage's rules (registration 28.12 in the card, fix round
of critic B 28.12).

Stages (one per call):

``snapshot``  builds the anonymous snapshot and prompt of every registered C1 event (item-5 events with all 12
              factors; L1 test window 2026-10-29 .. 2026-12-24, or with ``--forward-to D`` the next append-only forward
              batch: NYSE days after the last batch of run_reg.json ``forward_batches`` (from 2026-12-28) up to D, built
              no earlier than D + 2, to ``snapshots_fwd_<first>_<last>.jsonl``; the L1 file is never rebuilt) and writes
              them with the sha256 of each prompt to ``<cache>/snapshots_<tag>.jsonl`` plus a summary JSON. Reads the frozen rule set
              ``scripts/savage_llm_p13/rules.frozen.txt`` and refuses if it or the template differ from the pinned
              hashes. No model call, no exit, no R: it prints counts, coverage, leak-check results and hashes only.
``design``    the day-cluster design effect, measured on the item-5 base R of the L1 events (no model; prints SD,
              naive SE, bootstrap SE and their ratio only).
``probe``     one ``claude -p`` call OUTSIDE the sample (a fixed text, not a snapshot) with ``stream-json --verbose``
              (the only difference from the ``run`` argv, which uses ``json``; ``call_sha256`` describes ``run``) to show
              that the call has no tools and no MCP servers, which model and CLI version answer and how many input
              tokens the whole call carries; writes ``probe_<model>.json`` with the values for ``run_reg.json``.
``run``       calls ``claude -p`` once per event (answers cached by prompt sha256 and model; failures, cost ledger and
              the one-answer-per-event rule in ``ask_events``). Refuses unless the
              owner's key is set (``SAVAGE_LLM_RUN_APPROVED=Q-20261228-1`` and an answer in docs/QUESTIONS.md) and
              ``scripts/savage_llm_p13/run_reg.json`` pins the snapshot file, the registration commit (ancestor of
              HEAD, item-13 code unchanged since), the CLI version, the model ID and the call spec.
``score``     R of the model's trades, of the item-5 base on the same events, the random-skip null, the tail and
              slippage rows and the registered decision (after ``run``).

Network only through the runtime providers (``build_server()``): 1m USD-M (``verify_savage_entry_factors.
k1m_full_day``, cached), aggTrades windows (``agg_windows``), USD-M ``bookDepth`` (``rt.binance_vision``). The spot
fold is read from ``~/.cache/tradedesk-agents/spot_book/BTCUSDT``; wall events and minute rows of the collector from
its SQLite store (read-only). Cache: ``--cache-dir`` (default ``~/.cache/tradedesk-agents/savage_llm_trader``).
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import logging
import math
import os
import random
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_savage_entry_factors as v  # noqa: E402
import verify_savage_setup_filter as vsf  # noqa: E402

from tradedesk.analytics import savage_entry_factors as sef  # noqa: E402
from tradedesk.analytics import savage_llm_trader as lt  # noqa: E402
from tradedesk.analytics import savage_setup_filter as ssf  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
P13_DIR = ROOT / "scripts" / "savage_llm_p13"
RULES_FROZEN = P13_DIR / "rules.frozen.txt"
RUN_REG_FILE = P13_DIR / "run_reg.json"
QUESTIONS = ROOT / "docs" / "QUESTIONS.md"
DEFAULT_CACHE = v.CACHE_ROOT / "savage_llm_trader"
P5_CACHE = v.CACHE_ROOT / "savage_p5"
DB = Path("/var/lib/tradedesk-mcp/tradedesk.sqlite")
DB_VENUES = {"binance": "спот Binance", "binanceusdm": "USD-M Binance", "bybit": "перп Bybit"}
FOLD_VENUE = "спот Binance"
COLLECTOR_VENUES = ("USD-M Binance", "перп Bybit")  # row (в) "walls of the collector: yes / no"
# T-B1 (critic B 28.12, round 3): the deficit check of Bybit has no power (short_walls of the next row is 10-189 there),
# and on USD-M the allowance is weak too (round 4, R4-B1: short_walls of the next row in the "ok" events with deficit
# 1-2 was 1-69, e.g. 21 and 69), so USD-M and spot show open walls only at deficit 0 (lt.DEFICIT_UNEXPLAINED otherwise)
# and, round 5 (R5-B1), surplus 0 on each side (lt.SURPLUS_UNEXPLAINED otherwise);
# the hourly connection journals do not separate a quick restart from a normal hour (probe 28.12:
# min connected_s over streams < 3590 s in 711 of 774 hours; 2703-3588 s in the hours of m and m + 1 of the 11 events
# with restart_lost), so Bybit open walls
# are always "даних нема" (status lt.UNVERIFIED); its closed walls are still shown.
UNVERIFIED_VENUES = ("перп Bybit",)
FORWARD_FROM = date(2026, 12, 28)
CLAUDE = os.environ.get("CLAUDE_BIN", str(Path.home() / ".local" / "bin" / "claude"))
MODELS = ("sonnet", "opus")
ENV_DROP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")  # the plan only: an API key is never used
PILOT_N, PILOT_SEED = 20, 20261228
CALL_SECONDS = 180
MAX_ATTEMPTS = 3  # 1 call + 2 retries (pauses lt.RETRY_PAUSES_S) on a technical error tied to the prompt; see ask_events
MAX_COST_USD = {"sonnet": 25.0, "opus": 10.0}  # registration: hard caps in USD-equivalent of the claude -p envelope
SLIP_STRESS = 0.0002  # stress row: +2 bp adverse on stop and time exits
# Registration, "Потужність, до даних": the `design` stage gave SD 1.22 and a design effect 0.65 on the item-5 base of
# the 277 L1 events (28.12); the MDE uses max(1, measured) = 1.0 (was 1.3 before the measurement; critic B, item 14).
SD_R, DESIGN = 1.2, 1.0
PROBE_PROMPT = 'This is a connectivity probe, not a trade. Reply with {"action": "skip", "side": null, "stop_pct": null, "target_pct": null, "confidence": 0, "why": "probe"}.'
PROBE_MAX_INPUT_TOKENS = 3_000  # the whole call (system prompt + probe text): no coding prompt, no CLAUDE.md
P13_CODE_FILES = (
    "scripts/verify_savage_llm_trader.py",
    "src/tradedesk/analytics/savage_llm_trader.py",
    "scripts/savage_llm_p13/rules.frozen.txt",
    *vsf.CODE_FILES,
)


def log(msg: str) -> None:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg} (peak RSS {rss:.2f} GB)", flush=True)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def git(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=capture, text=True)


def code_state() -> str:
    """HEAD with '+dirty' when any item-13 file (and the item-5 code it reads) differs from HEAD or is untracked."""
    try:
        head = git("rev-parse", "HEAD").stdout.strip()
        dirty = git("diff", "--quiet", "HEAD", "--", *P13_CODE_FILES).returncode != 0
        untracked = git("ls-files", "--error-unmatch", "--", *P13_CODE_FILES).returncode != 0
    except OSError:
        return "unknown"
    return head + ("+dirty" if dirty or untracked else "")


def code_unchanged_since(commit: str) -> bool:
    """Item-13 code identical in the registration commit, HEAD and the working tree, and tracked."""
    return (
        git("diff", "--quiet", commit, "HEAD", "--", *P13_CODE_FILES).returncode == 0
        and git("diff", "--quiet", "HEAD", "--", *P13_CODE_FILES).returncode == 0
        and git("ls-files", "--error-unmatch", "--", *P13_CODE_FILES).returncode == 0
    )


def frozen_rules() -> str:
    """The frozen rule set; raises if its bytes or the template differ from the pinned hashes (critic B, blocker 3)."""
    raw = RULES_FROZEN.read_bytes()
    if sha256_bytes(raw) != lt.RULES_SHA256:
        raise SystemExit(f"{RULES_FROZEN} differs from RULES_SHA256: a new rule set is a new registration")
    if (
        sha256_bytes(lt.PROMPT_TEMPLATE.encode()) != lt.TEMPLATE_SHA256
        or sha256_bytes(lt.SYSTEM_PROMPT.encode()) != lt.SYSTEM_PROMPT_SHA256
    ):
        raise SystemExit("prompt template or system prompt differs from its pinned hash")
    return raw.decode("utf-8").rstrip("\n")


# ---------------------------------------------------------------- inputs


def registered_events(days: list[date], factors_dir: Path) -> tuple[list[tuple[date, int, int]], dict]:
    """(ET day, minute, C1 side) of item-5 events with all 12 factors, from the frozen per-day factor cache."""
    out, counts = [], {"days": len(days), "days_missing": [], "events": 0, "complete": 0}
    for d in days:
        p = factors_dir / f"{d}.json"
        if not p.exists():
            counts["days_missing"].append(str(d))
            continue
        doc = json.loads(p.read_text())
        for e in doc.get("events", []):
            counts["events"] += 1
            if ssf.complete_p(e["x"]):
                counts["complete"] += 1
                out.append((d, int(e["m"]), int(e["side"])))
    return out, counts


def db_walls(
    con: sqlite3.Connection, m: int
) -> tuple[dict[str, list[lt.Wall] | None], dict[str, bool], dict[str, str], dict[str, int | None], dict[str, int | None]]:
    """Wall events of the collector around m (closed in [m-30 min, m + 24 h]). Coverage by the collector's minute rows
    (``book_depth_minute``; critic B 28.12, blocker 6): any minute of [m-60, m) missing -> the venue is None ("даних
    нема"); any minute of [m, m + 24 h) missing -> open walls unknown (only closed ones shown). Round 2 (N-B1): a quick
    collector restart leaves no missing minute but drops the walls open at that moment, so the row of minute m (the
    collector's own count of walls open in memory) is compared with the walls restored from the events (open_ms <= t <
    close_ms, any distance); a deficit above ``short_walls`` of the next row -> open walls unknown ("restart_lost").
    Round 4 (R4-B1): on USD-M and spot any other deficit > 0 (absorbed by the allowance) -> open walls unknown
    ("deficit_unexplained", this venue only; Bybit keeps the allowance and becomes "unverified" anyway).
    Round 5 (R5-B1): on USD-M and spot open walls are shown only at an exact per-side match of the minute row and the
    restored walls; restored walls beyond the row on any side -> open walls unknown ("surplus_unexplained", this venue
    only), since a surplus could hide a missing wall on the same side. Round 3: a recovered wall open at m that closed after m + 24 h -> open walls unknown ("long_open", T-B4); then
    ``lt.process_wide_coverage``: restart_lost on any venue -> "restart_lost_process" on every other "ok" venue, and
    Bybit "ok" -> "unverified" (T-B1); open walls of all these are "даних нема". Returns walls, open-walls-ok, coverage status, the deficit and the surplus
    by venue label (None where not measured)."""
    walls: dict[str, list[lt.Wall] | None] = {}
    ok: dict[str, bool] = {}
    cov: dict[str, str] = {}
    deficit: dict[str, int | None] = {}
    surplus: dict[str, int | None] = {}
    t = m * sef.MINUTE_MS
    horizon_min = lt.OPEN_WALL_HORIZON_MS // sef.MINUTE_MS
    for venue, label in DB_VENUES.items():
        deficit[label] = surplus[label] = None
        mins = {
            ts // 60
            for (ts,) in con.execute(
                "SELECT ts FROM book_depth_minute WHERE venue=? AND symbol='BTCUSDT' AND ts >= ? AND ts < ?",
                (venue, (m - 60) * 60, (m + horizon_min) * 60),
            )
        }
        if not mins:
            walls[label], ok[label], cov[label] = None, False, "no_rows"
            continue
        if not lt.minutes_covered(mins, m - 60, m):
            walls[label], ok[label], cov[label] = None, False, "gap_before"
            continue
        post = lt.minutes_covered(mins, m, m + horizon_min)
        rows = con.execute(
            "SELECT side, price, open_ms, close_ms, size_open, size_max, reason FROM book_wall_event "
            "WHERE venue=? AND symbol='BTCUSDT' AND open_ms < ? AND close_ms >= ? AND close_ms <= ?",
            (venue, t, t - lt.WALL_RECENT_MIN * sef.MINUTE_MS, t + lt.OPEN_WALL_HORIZON_MS),
        ).fetchall()
        walls[label] = [lt.Wall(venue, *r) for r in rows]
        status = "ok" if post else "gap_after"
        if post:  # rows of minutes m and m + 1 exist
            cnt = dict(
                con.execute(
                    "SELECT side, COUNT(*) FROM book_wall_event WHERE venue=? AND symbol='BTCUSDT' AND open_ms <= ? AND close_ms > ? GROUP BY side",
                    (venue, t, t),
                ).fetchall()
            )
            mrow = {
                ts // 60: (wb, wa, sw)
                for ts, wb, wa, sw in con.execute(
                    "SELECT ts, walls_bid, walls_ask, short_walls FROM book_depth_minute WHERE venue=? AND symbol='BTCUSDT' AND ts IN (?, ?)",
                    (venue, m * 60, (m + 1) * 60),
                )
            }
            restored = (cnt.get("bid", 0), cnt.get("ask", 0))
            deficit[label], lost = lt.open_wall_deficit(mrow[m][:2], restored, mrow[m + 1][2])
            surplus[label] = lt.open_wall_surplus(mrow[m][:2], restored)
            strict = lt.strict_deficit_status(deficit[label], lost, label not in UNVERIFIED_VENUES, surplus[label])  # R4-B1, R5-B1
            if strict is not None:
                post, status = False, strict
            else:  # T-B4: a recovered wall closing after m + 24 h is not shown, so the shown rest would leak its life
                (n_long,) = con.execute(
                    "SELECT COUNT(*) FROM book_wall_event WHERE venue=? AND symbol='BTCUSDT' AND open_ms <= ? AND close_ms > ?",
                    (venue, t, t + lt.OPEN_WALL_HORIZON_MS),
                ).fetchone()
                if n_long:
                    post, status = False, lt.LONG_OPEN
        ok[label], cov[label] = post, status
    # T-B1: one process for all venues (a restart seen anywhere drops every venue's open walls); Bybit is never verified
    cov, ok = lt.process_wide_coverage(cov, ok, UNVERIFIED_VENUES)
    return walls, ok, cov, deficit, surplus


def fold_walls(ws: list[dict] | None) -> list[lt.Wall] | None:
    if ws is None:
        return None
    return [
        lt.Wall(
            "binance_spot",
            w["side"],
            float(w["price"]),
            int(w["open_ms"]),
            w.get("close_ms"),
            float(w["size_open"]),
            float(w["size_max"]),
            w.get("reason"),
        )
        for w in ws
        if w.get("open_ms") is not None
    ]


async def depth_day(rt, d: date, cache: Path) -> list[tuple[int, float, float]]:
    """USD-M bookDepth +-1 % of UTC day d: (ts s, bid notional, ask notional) per snapshot; per-day JSON cache."""
    p = cache / "depth" / f"{d}.json"
    if p.exists():
        return [tuple(x) for x in json.loads(p.read_text())]  # type: ignore[misc]
    p.parent.mkdir(parents=True, exist_ok=True)
    data = (await rt.binance_vision.um_book_depth_daily("BTCUSDT", str(d))).data
    ts, pct, notional = data["ts"], data["pct"], data["notional"]
    by: dict[int, list[float]] = {}
    for t, q, n in zip(ts.tolist(), pct.tolist(), notional.tolist(), strict=True):
        if q in (-1.0, 1.0):
            by.setdefault(int(t), [math.nan, math.nan])[0 if q < 0 else 1] = n
    rows = [(t, b, a) for t, (b, a) in sorted(by.items()) if math.isfinite(b) and math.isfinite(a)]
    v._atomic_write(p, json.dumps(rows))
    return rows


async def day_snapshots(
    rt, d: date, evs: list[tuple[date, int, int]], cache: Path, book: v.BookStore, rules: str, con: sqlite3.Connection
) -> list[dict]:
    bars = await vsf.day_bars(rt, d)
    _, b1 = vsf.as_ohlc(bars)
    ms = [m for _, m, _ in evs]
    agg = {mk: (await v.agg_windows(rt, mk, ms))[0] for mk in ("um", "spot")}
    depth: list[tuple[int, float, float]] = []
    for k in range(3, -1, -1):
        depth += await depth_day(rt, d - timedelta(days=k), cache)
    session_end = ssf.EARLY_END_ET if d in ssf.SHORT_DAYS else ssf.SESSION_END_ET  # the minute `score` exits at
    out = []
    for _, m, side in evs:
        t = m * sef.MINUTE_MS
        w15, w60 = t - 15 * sef.MINUTE_MS, t - 60 * sef.MINUTE_MS
        rows, fw = book.inputs(m)
        walls, ok, cov, deficit, surplus = db_walls(con, m)
        if walls[FOLD_VENUE] is None:
            walls[FOLD_VENUE], ok[FOLD_VENUE] = fold_walls(fw), False
        inp = lt.SnapshotInputs(
            m=m,
            bars=bars,
            taker={
                "usdm_15m": sef.taker_imbalance(agg["um"][m], w15, t),
                "spot_15m": sef.taker_imbalance(agg["spot"][m], w15, t),
                "usdm_60m": sef.taker_imbalance(agg["um"][m], w60, t),
                "spot_60m": sef.taker_imbalance(agg["spot"][m], w60, t),
            },
            poc60_offset=sef.poc_offset(agg["um"][m], w60, t, b1.close.get(m - 1)),
            large15=sef.large_net_share(agg["um"][m], w15, t),
            vol_ratio=sef.volume_ratio_log(b1.qvol, m),
            spot_book=rows,
            walls=walls,
            open_walls_ok=ok,
            depth=depth,
            session_end=session_end,
        )
        snap = lt.build_snapshot(inp)
        prompt = lt.build_prompt(lt.render_snapshot(snap), rules)
        src = {k: ("none" if w is None else ("open+closed" if ok.get(k) else "closed only")) for k, w in walls.items()}
        out.append(
            {
                "day": str(d),
                "m": m,
                "c1_side": side,
                "prompt_sha256": lt.prompt_sha256(prompt),
                "leaks": lt.leaks(prompt),
                "wall_sources": src,
                "collector_coverage": cov,
                "open_wall_deficit": deficit,
                "open_wall_surplus": surplus,
                "prompt": prompt,
            }
        )
    return out


# ---------------------------------------------------------------- stages


def window_days(a: argparse.Namespace) -> list[date]:
    """L1 days, or the next append-only forward batch (N-B5): NYSE days after the last day of the last batch in
    run_reg.json ``forward_batches`` up to ``--forward-to``, built no earlier than that day + 2."""
    if a.forward_to:
        batches = load_run_reg().get("forward_batches") or []
        prev = date.fromisoformat(batches[-1]["last_day"]) if batches else None
        to = date.fromisoformat(a.forward_to)
        try:
            days = lt.forward_batch_days(vsf.nyse(FORWARD_FROM, to), prev, to, datetime.now(UTC).date())
        except ValueError as e:
            raise SystemExit(f"forward batch refused: {e}") from e
    else:
        days = vsf.nyse(vsf.TEST_FROM, vsf.TEST_TO)
    if a.smoke_days:
        days = days[: a.smoke_days]
    return days


def run_snapshot(a: argparse.Namespace) -> int:
    cache = Path(a.cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    rules = frozen_rules()
    days = window_days(a)
    evs, counts = registered_events(days, P5_CACHE / "factors")
    if counts["days_missing"]:
        print(f"factor cache lacks days {counts['days_missing']}: forward days need verify_savage_setup_filter first")
        return 2
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    book = v.BookStore(Path(a.book_dir).expanduser())
    t0, recs = time.time(), []
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

    async def go() -> None:
        by_day: dict[date, list] = {}
        for e in evs:
            by_day.setdefault(e[0], []).append(e)
        for i, d in enumerate(sorted(by_day)):
            recs.extend(await day_snapshots(rt, d, by_day[d], cache, book, rules, con))
            log(f"day {i + 1}/{len(by_day)} {d}: snapshots {len(recs)}, {time.time() - t0:.0f}s")

    try:
        asyncio.run(go())
    finally:
        con.close()
    tag = f"smoke{a.smoke_days}" if a.smoke_days else (f"fwd_{days[0]}_{days[-1]}" if a.forward_to else "test")
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in recs).encode()
    out = cache / f"snapshots_{tag}.jsonl"
    v._atomic_write(out, body.decode())

    def tally(key: str) -> dict:
        res: dict[str, dict[str, int]] = {}
        for r in recs:
            for k, x in r[key].items():
                res.setdefault(k, {}).setdefault(x, 0)
                res[k][x] += 1
        return {k: dict(sorted(x.items())) for k, x in sorted(res.items())}

    def tally_raw(key: str) -> dict[str, dict]:
        res: dict[str, dict] = {}
        for r in recs:
            for k, x in r[key].items():
                res.setdefault(k, {}).setdefault(x, 0)
                res[k][x] += 1
        return dict(sorted(res.items()))

    summary = {
        "prompt_version": lt.PROMPT_VERSION,
        "counts": counts,
        "snapshots": len(recs),
        "with_leaks": sum(1 for r in recs if r["leaks"]),
        "rules_sha256": lt.RULES_SHA256,
        "template_sha256": lt.TEMPLATE_SHA256,
        "system_prompt_sha256": lt.SYSTEM_PROMPT_SHA256,
        "snapshots_sha256": sha256_bytes(body),
        "wall_sources": tally("wall_sources"),
        "collector_coverage": tally("collector_coverage"),
        # N-B1: deficit of walls open in the collector's memory at m against the stored events, by venue (value: count of
        # events), and the events whose open walls became "даних нема" because of it
        "open_wall_deficit": {
            k: {str(x): n for x, n in sorted(c.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))}
            for k, c in tally_raw("open_wall_deficit").items()
        },
        # round 5 (R5-B1): restored walls beyond the minute row (sum over sides), by venue (value: count of events)
        "open_wall_surplus": {
            k: {str(x): n for x, n in sorted(c.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))}
            for k, c in tally_raw("open_wall_surplus").items()
        },
        "restart_lost_events": {k: sum(1 for r in recs if r["collector_coverage"].get(k) == "restart_lost") for k in DB_VENUES.values()},
        "restart_lost_any_collector_perp": sum(
            1 for r in recs if any(r["collector_coverage"].get(k) == "restart_lost" for k in COLLECTOR_VENUES)
        ),
        # round 3 (T-B1, T-B4): events with restart_lost on any venue (open walls of all venues "даних нема"), the
        # venues whose open walls are never shown, and events with a recovered wall living past m + 24 h
        "restart_lost_any_venue": sum(1 for r in recs if "restart_lost" in r["collector_coverage"].values()),
        "unverified_venues": list(UNVERIFIED_VENUES),
        "long_open_events": {k: sum(1 for r in recs if r["collector_coverage"].get(k) == lt.LONG_OPEN) for k in DB_VENUES.values()},
        # round 4 (R4-B1): deficit > 0 absorbed by the allowance on USD-M / spot, and the events whose "даних нема" depends
        # on the future (long_open or deficit_unexplained on any venue; the L2 report gives the result without them too)
        "deficit_unexplained_events": {
            k: sum(1 for r in recs if r["collector_coverage"].get(k) == lt.DEFICIT_UNEXPLAINED) for k in DB_VENUES.values()
        },
        "surplus_unexplained_events": {
            k: sum(1 for r in recs if r["collector_coverage"].get(k) == lt.SURPLUS_UNEXPLAINED) for k in DB_VENUES.values()
        },
        "future_dependent_no_data_events": sum(1 for r in recs if lt.future_dependent(r["collector_coverage"])),
        "open_walls_shown_events": {k: sum(1 for r in recs if r["collector_coverage"].get(k) == "ok") for k in DB_VENUES.values()},
        "days": [str(days[0]), str(days[-1])] if days else None,
        "short_day_snapshots": sum(1 for r in recs if date.fromisoformat(r["day"]) in ssf.SHORT_DAYS),
        "prompt_chars_median": int(np.median([len(r["prompt"]) for r in recs])) if recs else 0,
        "code": code_state(),
    }
    v._atomic_write(cache / f"snapshots_{tag}.summary.json", json.dumps(summary, indent=1, ensure_ascii=False))
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["with_leaks"] == 0 else 3


def load_bars(days: list[date]) -> dict[date, ssf.Ohlc]:
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    async def go() -> dict[date, ssf.Ohlc]:
        return {d: vsf.as_ohlc(await vsf.day_bars(rt, d))[0] for d in days}

    return asyncio.run(go())


def run_design(a: argparse.Namespace) -> int:
    """Design effect of day clustering on the item-5 base (taker) of the L1 events (critic B 28.12, item 14)."""
    recs = [json.loads(x) for x in (Path(a.cache_dir).expanduser() / "snapshots_test.jsonl").read_text().splitlines()]
    days = vsf.nyse(vsf.TEST_FROM, vsf.TEST_TO)
    ohlc = load_bars(sorted({date.fromisoformat(r["day"]) for r in recs}))
    trades = []
    for r in recs:
        d = date.fromisoformat(r["day"])
        g, c = lt.base_trade(ohlc[d], int(r["m"]), r["c1_side"], ssf.session_end_minute(d), lt.BYBIT_TAKER)
        trades.append((d, g - c))
    res = lt.design_effect_trades(days, trades, seed=PILOT_SEED)
    out = {k: (round(x, 4) if isinstance(x, float) else x) for k, x in res.items()}
    v._atomic_write(Path(a.cache_dir).expanduser() / "design_effect.json", json.dumps(out, indent=1))
    print(json.dumps(out))
    return 0


def call_argv(model_id: str, verbose: bool = False) -> list[str]:
    """argv of one isolated call (critic B 28.12, blocker 2): no tools, no MCP servers, no user / local settings, our
    own system prompt instead of the coding one; the prompt goes on stdin, cwd is an empty temp dir."""
    argv = [CLAUDE, "-p", "--output-format", "stream-json" if verbose else "json", "--model", model_id]
    argv += ["--tools", "", "--strict-mcp-config", "--setting-sources", "project", "--system-prompt", lt.SYSTEM_PROMPT]
    argv += ["--permission-mode", "dontAsk"]
    return argv + (["--verbose"] if verbose else [])


def call_sha256() -> str:
    """Hash of the call spec without the binary path and the model ID (both pinned separately in run_reg.json)."""
    spec = {"argv": call_argv("<MODEL>")[1:], "stdin": "prompt", "cwd": "empty temp dir", "env_drop": list(ENV_DROP)}
    return sha256_bytes(json.dumps(spec, sort_keys=True).encode())


def cli_version() -> str | None:
    try:
        return subprocess.run([CLAUDE, "--version"], capture_output=True, text=True, timeout=30).stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def ask_model(prompt: str, model_id: str, verbose: bool = False) -> dict:
    """One isolated `claude -p` call; returns the envelope fields (and the ``init`` message with ``verbose``)."""
    env = {k: x for k, x in os.environ.items() if k not in ENV_DROP}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            run = subprocess.run(
                call_argv(model_id, verbose), input=prompt, cwd=tmp, env=env, capture_output=True, text=True, timeout=CALL_SECONDS
            )
    except subprocess.TimeoutExpired:
        return {"is_error": True, "timeout": True, "result": f"timeout {CALL_SECONDS}s"}  # scope "prompt" (lt.failure_scope)
    except OSError as e:
        return {"is_error": True, "no_envelope": True, "result": f"OSError {e}"}  # CLI missing: scope "global"
    keys = ("result", "is_error", "usage", "total_cost_usd", "modelUsage", "num_turns")
    try:
        if not verbose:
            doc = json.loads(run.stdout)
            return {k: doc.get(k) for k in keys}
        msgs = [json.loads(x) for x in run.stdout.splitlines() if x.strip()]
        init = next((x for x in msgs if x.get("type") == "system" and x.get("subtype") == "init"), {})
        res = next((x for x in msgs if x.get("type") == "result"), {})
        return {**{k: res.get(k) for k in keys}, "init": init}
    except (ValueError, AttributeError):  # non-JSON / no envelope (a non-zero exit without JSON): scope "global"
        return {"is_error": True, "no_envelope": True, "returncode": run.returncode, "result": (run.stdout or run.stderr)[-2000:]}


def owner_key() -> list[str]:
    md = QUESTIONS.read_text(encoding="utf-8")
    return lt.approval_problems(os.environ.get(lt.APPROVAL_ENV), lt.owner_answer(md, lt.APPROVAL_QID), lt.owner_status(md, lt.APPROVAL_QID))


def run_probe(a: argparse.Namespace) -> int:
    """One call outside the sample; prints pass / fail of every isolation check and the values for run_reg.json."""
    probs = owner_key()
    if not a.model_id:
        probs.append("--model-id (the full model ID) is required")
    if probs:
        print("refusing to call the model:\n  " + "\n  ".join(probs))
        return 2
    frozen_rules()
    env = ask_model(PROBE_PROMPT, a.model_id, verbose=True)
    init = env.get("init") or {}
    usage = env.get("usage") or {}
    n_in = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    checks = {
        "no_error": not env.get("is_error"),
        "tools_empty": init.get("tools") == [],
        "mcp_servers_empty": init.get("mcp_servers") == [],
        "init_model_is_pinned": init.get("model") == a.model_id,
        "num_turns_1": env.get("num_turns") == 1,
        "model_usage_only_pinned": set(env.get("modelUsage") or {}) == {a.model_id},
        f"input_tokens_le_{PROBE_MAX_INPUT_TOKENS}": n_in <= PROBE_MAX_INPUT_TOKENS,
    }
    out = {
        "model": a.model,
        "model_id": a.model_id,
        "cli_version": cli_version(),
        "init_claude_code_version": init.get("claude_code_version"),
        "call_sha256": call_sha256(),
        "input_tokens_total": n_in,
        "init": {k: init.get(k) for k in ("tools", "mcp_servers", "model", "permissionMode", "slash_commands", "apiKeySource")},
        "checks": checks,
        "all_ok": all(checks.values()),
        "at": datetime.now(UTC).isoformat(),
    }
    cache = Path(a.cache_dir).expanduser()
    v._atomic_write(cache / f"probe_{a.model}.json", json.dumps(out, indent=1, ensure_ascii=False))
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["all_ok"] else 3


def load_run_reg() -> dict:
    return json.loads(RUN_REG_FILE.read_text(encoding="utf-8"))


def run_gate(snap_file: Path, model: str) -> list[str]:
    reg = load_run_reg()
    commit = str(reg.get("registration_commit") or "")
    ancestor = bool(commit) and git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0
    md = QUESTIONS.read_text(encoding="utf-8")
    return lt.gate_problems(
        reg,
        model=model,
        env_value=os.environ.get(lt.APPROVAL_ENV),
        answer=lt.owner_answer(md, lt.APPROVAL_QID),
        status=lt.owner_status(md, lt.APPROVAL_QID),
        snap_sha=sha256_bytes(snap_file.read_bytes()) if snap_file.exists() else "",
        snap_name=snap_file.name,
        ancestor_ok=ancestor,
        code_unchanged=bool(commit) and code_unchanged_since(commit),
        cli_version=cli_version() if reg.get("cli_version") else None,
        call_sha=call_sha256(),
    )


def run_model(a: argparse.Namespace) -> int:
    cache = Path(a.cache_dir).expanduser()
    snap_file = cache / a.snapshots
    probs = run_gate(snap_file, a.model)
    if probs:
        print("refusing to call the model:\n  " + "\n  ".join(probs))
        return 2
    frozen_rules()
    model_id, csha = load_run_reg()["model_ids"][a.model], call_sha256()
    recs = [json.loads(x) for x in snap_file.read_text().splitlines()]
    if a.model == "opus":  # pilot only: 20 L1 events drawn once with a fixed seed
        recs = sorted(random.Random(PILOT_SEED).sample(recs, PILOT_N), key=lambda r: r["m"])
    ans_dir = cache / "answers" / a.model
    ans_dir.mkdir(parents=True, exist_ok=True)
    rc = ask_events(recs, ans_dir, cache / "answers" / f"{a.model}.ledger.jsonl", model=a.model, model_id=model_id, call_sha=csha,
                    max_cost=a.max_cost_usd, limit=a.limit)  # fmt: skip
    answers = sorted(ans_dir.glob("*.json"))
    log(f"answers dir sha256 {sha256_bytes(b''.join(x.read_bytes() for x in answers))} ({len(answers)} files)")
    return rc


def read_answers(ans_dir: Path) -> dict[str, dict]:
    """Answer files by prompt sha256."""
    return {p.stem: json.loads(p.read_text()) for p in sorted(ans_dir.glob("*.json"))}


def ask_events(
    recs: list[dict],
    ans_dir: Path,
    ledger: Path,
    *,
    model: str,
    model_id: str,
    call_sha: str,
    max_cost: float,
    limit: int = 0,
    ask=None,
    sleep=time.sleep,
) -> int:
    """The calling loop of ``run`` (critic B 28.12, round 2: N-B2, N-B3, N-B5). Every attempt is appended to ``ledger``
    (its cost counts towards ``max_cost`` over all launches). Up to MAX_ATTEMPTS per event with pauses RETRY_PAUSES_S.
    A "global" failure (``lt.failure_scope``: limit, auth, network, non-JSON) stops at once with nothing written for the
    event; so do two consecutive failed events (neither is written). A failed event is written as ``failed`` only when
    the event processed next in this launch (or, for the last one, the one before it) got a valid answer. Refuses (2)
    before any call if an event already has an answer under another prompt sha256. Round 3: a valid envelope whose
    answer is not single-turn or not of the pinned model (``lt.answer_problem`` "turns" / "model") stops as "global"
    (T-B2); the whole loop holds an exclusive ``flock`` on ``ans_dir/.run.lock`` (busy -> 2) and never overwrites an
    existing answer file (T-B3); a timed-out attempt is charged ``lt.timeout_charge`` (N8). Returns 0 done / limit
    reached, 2 refused, 4 stopped on a failure, 5 stopped on the cost cap."""
    lock = (ans_dir / ".run.lock").open("a")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"refusing: another run holds {ans_dir / '.run.lock'}")
            return 2
        return _ask_events_locked(recs, ans_dir, ledger, model=model, model_id=model_id, call_sha=call_sha,
                                  max_cost=max_cost, limit=limit, ask=ask or ask_model, sleep=sleep)  # fmt: skip
    finally:
        lock.close()  # releases the lock


def _write_new(p: Path, doc: dict) -> bool:
    """Write an answer file only if it does not exist yet (T-B3: the first answer of an event is never replaced)."""
    if p.exists():
        log(f"WARNING: {p.name} already exists (another writer?): kept, the new answer is not written")
        return False
    v._atomic_write(p, json.dumps(doc, ensure_ascii=False))
    return True


def _ask_events_locked(
    recs: list[dict], ans_dir: Path, ledger: Path, *, model: str, model_id: str, call_sha: str, max_cost: float, limit: int, ask, sleep
) -> int:
    have = read_answers(ans_dir)
    answered: dict[tuple[str, int], set[str]] = {}
    for sha, doc in have.items():
        if doc.get("day") is not None:
            answered.setdefault((str(doc["day"]), int(doc["m"])), set()).add(sha)
    clash = lt.answer_conflicts(recs, answered)
    if clash:
        print(f"refusing: {len(clash)} events already answered under another prompt sha256, e.g. {clash[:3]}")
        return 2
    led = [json.loads(x) for x in ledger.read_text().splitlines() if x.strip()] if ledger.exists() else []
    spent = lt.spent_usd(led, list(have.values()))
    t0, calls, retries, rc, timeouts = time.time(), 0, 0, 0, 0
    pending: tuple[Path, dict, bool] | None = None  # a failed event waiting for the next event (and whether the one before was ok)
    last_ok = False
    todo = [r for r in recs if r["prompt_sha256"] not in have]
    log(f"run {model}: {len(todo)} events to ask of {len(recs)}, spent so far {spent:.2f} USD-equivalent")
    for i, r in enumerate(todo):
        if spent >= max_cost:
            log(f"stop: cost cap, spent {spent:.2f} >= {max_cost:.2f} USD-equivalent")
            rc = 5
            break
        if limit and calls >= limit:
            log(f"stop: --limit {limit} calls")
            break
        env: dict = {}
        cost, scope, attempt = 0.0, None, 0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if attempt > 1:
                sleep(lt.RETRY_PAUSES_S[attempt - 2])
            env = ask(r["prompt"], model_id)
            calls += 1
            timed_out = bool(env.get("timeout"))
            c = lt.timeout_charge(led) if timed_out else float(env.get("total_cost_usd") or 0.0)  # N8
            cost += c
            spent += c
            entry = {"prompt_sha256": r["prompt_sha256"], "attempt": attempt, "total_cost_usd": c, "is_error": bool(env.get("is_error")),
                     "timeout": timed_out, "at": datetime.now(UTC).isoformat()}  # fmt: skip
            led.append(entry)
            timeouts += timed_out
            with ledger.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
            scope = lt.failure_scope(env)
            if scope is None:
                break
            if scope == "global":
                break
            retries += attempt < MAX_ATTEMPTS
        p = ans_dir / f"{r['prompt_sha256']}.json"
        doc = {"model": model, "model_id": model_id, "call_sha256": call_sha, "prompt_sha256": r["prompt_sha256"], "day": str(r["day"]),
               "m": int(r["m"]), "attempts": attempt, "cost_usd_attempts": cost, "at": datetime.now(UTC).isoformat(), **env}  # fmt: skip
        why = lt.answer_problem(doc, model_id, call_sha) if scope is None else None
        if why in ("model", "turns"):  # T-B2: the CLI answered with another model / several turns: not about this prompt
            log(f"stop: valid envelope but answer_problem {why!r} (modelUsage {sorted(env.get('modelUsage') or {})}, "
                f"num_turns {env.get('num_turns')}); nothing written, rerun continues")  # fmt: skip
            rc = 4
            break
        if scope == "global":
            log(f"stop: failure not tied to the prompt ({str(env.get('result'))[:200]!r}); nothing written, rerun continues")
            rc = 4
            break
        if scope == "prompt":
            if pending is not None:
                log("stop: two consecutive events failed; neither is written, rerun continues")
                pending, rc = None, 4
                break
            pending = (p, {**doc, "failed": True}, last_ok)
            last_ok = False
            log(f"{i + 1}/{len(todo)} FAILED (attempts {attempt}), held until the next event; spent {spent:.2f}")
            continue
        if pending is not None:  # the failure held on one prompt only: an invalid skip, never asked again
            _write_new(pending[0], pending[1])
            pending = None
        _write_new(p, doc)
        last_ok = True
        log(f"{i + 1}/{len(todo)} ok (attempts {attempt}), spent {spent:.2f}, retries {retries}, {time.time() - t0:.0f}s")
    else:
        if pending is not None and pending[2]:  # the last event failed alone: the one before it in this launch was valid
            _write_new(pending[0], pending[1])
    log(f"run {model}: {calls} calls, {timeouts} timed out (charged at the median valid cost), spent {spent:.2f}")
    return rc


def ci_of(days: list[date], pairs: list[tuple[date, float]], level: float) -> dict:
    return vars(ssf.day_block_ci([ssf.day_sums(days, pairs)], seed=PILOT_SEED, level=level))


def run_score(a: argparse.Namespace) -> int:
    """R of the registered comparisons (after ``run``) and the registered decision rule. ``--snapshots`` may list the
    L1 file and forward files (comma-separated): with a forward file this is look L2."""
    cache = Path(a.cache_dir).expanduser()
    names = [x.strip() for x in a.snapshots.split(",") if x.strip()]
    reg = load_run_reg()
    model_id = (reg.get("model_ids") or {}).get(a.model)
    if not model_id or not reg.get("call_sha256"):
        print("run_reg.json has no pinned model ID / call spec: nothing to score")
        return 2
    recs = [json.loads(x) for n in names for x in (cache / n).read_text().splitlines()]
    ans_dir = cache / "answers" / a.model
    days = sorted({date.fromisoformat(r["day"]) for r in recs})
    # every NYSE day of the window is a block, with or without entries (registration)
    all_days = vsf.nyse(vsf.TEST_FROM, vsf.TEST_TO) + (vsf.nyse(FORWARD_FROM, max(days)) if max(days) >= FORWARD_FROM else [])
    ohlc = load_bars(days)
    rows, missing, invalid = [], 0, {}
    pairs, dup = lt.first_answers(recs, read_answers(ans_dir))  # one answer per (day, m): the first written (N-B5)
    for r, ans in pairs:
        d, m = date.fromisoformat(r["day"]), int(r["m"])
        if ans is None:
            missing += 1
            continue
        why = lt.answer_problem(ans, model_id, reg["call_sha256"])
        dec = None if why else lt.parse_decision(str(ans.get("result") or ""))
        if why is None and dec is None:
            why = "schema"
        if why:
            invalid[why] = invalid.get(why, 0) + 1
        end = ssf.session_end_minute(d)
        walls = any(r["wall_sources"].get(k) != "none" for k in COLLECTOR_VENUES)
        row = {"day": d, "m": m, "dec": why or dec.action, "walls": walls, "fwd": d >= FORWARD_FROM}  # type: ignore[union-attr]
        row["fut"] = lt.future_dependent(r["collector_coverage"])  # R4-B1: "даних нема" that depends on the future
        for name, fees in (("taker", lt.BYBIT_TAKER), ("maker", lt.BYBIT_MAKER)):
            g, c = lt.base_trade(ohlc[d], m, r["c1_side"], end, fees)
            row[f"base_{name}"] = g - c
            if dec is not None and dec.action == "enter":
                g, c = lt.model_trade(ohlc[d], m, dec, end, fees)
                row[f"model_{name}"], row[f"model_{name}_gross"] = g - c, g
        if dec is not None and dec.action == "enter":
            g, c = lt.model_trade(ohlc[d], m, dec, end, lt.BYBIT_TAKER, slip=SLIP_STRESS)
            row["model_taker_slip"] = g - c
            row["model_taker_bps"] = lt.net_bps(row["model_taker"], dec.stop_pct)  # type: ignore[arg-type]
            row["same_side"] = dec.side == r["c1_side"]
        rows.append(row)
    ent = [x for x in rows if "model_taker" in x]
    out: dict[str, object] = {"look": "L2" if any(x["fwd"] for x in rows) else "L1", "events": len(rows), "no_answer": missing}
    out["duplicate_records_dropped"] = dup
    led_p = cache / "answers" / f"{a.model}.ledger.jsonl"  # N8, N9: one ledger per model over L1, pilot and every L2 batch
    led = [json.loads(x) for x in led_p.read_text().splitlines() if x.strip()] if led_p.exists() else []
    out["ledger"] = {"attempts": len(led), "timeouts": sum(1 for x in led if x.get("timeout")),
                     "spent_usd": round(sum(float(x.get("total_cost_usd") or 0.0) for x in led), 4)}  # fmt: skip
    out |= {"invalid": invalid, "entries": len(ent), "skips": sum(x["dec"] == "skip" for x in rows)}
    out["future_dependent_no_data"] = {"events": sum(x["fut"] for x in rows), "entries": sum(x["fut"] for x in ent)}
    for name in ("taker", "maker"):
        arm_m = ssf.day_sums(all_days, [(x["day"], x[f"model_{name}"]) for x in ent])
        arm_b = ssf.day_sums(all_days, [(x["day"], x[f"base_{name}"]) for x in rows])
        out[f"model_{name}"] = vars(ssf.day_block_ci([arm_m], seed=PILOT_SEED, level=a.level))
        out[f"base_{name}"] = vars(ssf.day_block_ci([arm_b], seed=PILOT_SEED, level=a.level))
        out[f"model_minus_base_{name}"] = vars(ssf.day_block_ci([arm_m, arm_b], seed=PILOT_SEED, level=a.level))
    ex3 = [ent[i] for i in lt.drop_top_abs([x["model_taker"] for x in ent], 3)]
    if ent:
        out["model_taker_slip2bp"] = ci_of(all_days, [(x["day"], x["model_taker_slip"]) for x in ent], a.level)
        out["model_taker_without_top3_abs"] = ci_of(all_days, [(x["day"], x["model_taker"]) for x in ex3], a.level) if ex3 else None
        out["model_taker_bps"] = ci_of(all_days, [(x["day"], x["model_taker_bps"]) for x in ent], a.level)
        base_all = [x["base_taker"] for x in rows]
        null = lt.random_skip_means(base_all, len(ent))
        filt = float(np.mean([x["base_taker"] for x in ent]))
        out["filter_only_base_on_entries_taker"] = filt
        out["random_skip_p_upper"] = float((null >= filt).mean())
        out["random_skip_p95"] = float(np.percentile(null, 95))
        out["model_gross_taker_mean"] = float(np.mean([x["model_taker_gross"] for x in ent]))
        out["same_side_share"] = float(np.mean([x["same_side"] for x in ent]))
        for flag, label in ((True, "walls_yes"), (False, "walls_no")):  # row (в)
            sub = [x["model_taker"] for x in ent if x["walls"] is flag]
            out[f"model_taker_{label}"] = {"n": len(sub), "mean": float(np.mean(sub)) if sub else None}
        sub_f = [(x["day"], x["model_taker"]) for x in ent if not x["fut"]]  # R4-B1: without future-dependent no-data events
        out["model_taker_without_future_dependent"] = ci_of(all_days, sub_f, a.level) if sub_f else None
        fwd = [x["model_taker"] for x in ent if x["fwd"]]
        out["forward_only_point"] = float(np.mean(fwd)) if fwd else None
        out["forward_only_n"] = len(fwd)
    out["mde_at_entries"] = lt.mde(SD_R, DESIGN, len(ent))
    if missing:
        out["decision"] = "incomplete: events without an answer file (run not finished)"
    elif not ent:
        out["decision"] = "◯ мало входів (0)"
    else:
        ci = out["model_taker"]
        ex_mean = float(np.mean([x["model_taker"] for x in ex3])) if ex3 else float("nan")
        out["decision"] = lt.verdict(str(out["look"]), len(ent), ci["lo"], ci["hi"], ex_mean, out.get("forward_only_point"))  # type: ignore[index,arg-type]
        mb = out["model_minus_base_taker"]
        if out["decision"].startswith("✓") and (mb["point"] <= 0 or filt <= out["random_skip_p95"]):  # type: ignore[index,operator]
            out["decision_note"] = "плюс дає не вибір моделі: різниця з базою ≤ 0 або фільтр не вище 95-го перцентиля випадкового пропуску"
    v._atomic_write(cache / f"score_{a.model}_{'+'.join(names)}.json", json.dumps(out, default=str, indent=1, ensure_ascii=False))
    print(json.dumps(out, default=str, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=("snapshot", "design", "probe", "run", "score"))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    ap.add_argument("--book-dir", default=str(v.BOOK))
    ap.add_argument("--smoke-days", type=int, default=0, help="snapshot: first N days only (counts, no R)")
    ap.add_argument("--forward-to", default=None, help="snapshot: next append-only forward batch up to this ISO date (L2)")
    ap.add_argument("--snapshots", default="snapshots_test.jsonl", help="run: snapshot file; score: comma-separated files")
    ap.add_argument("--model", choices=MODELS, default="sonnet")
    ap.add_argument("--model-id", default=None, help="probe: the full model ID to pin (run takes it from run_reg.json)")
    ap.add_argument("--max-cost-usd", type=float, default=None, help="run: stop at this reported cost (registered: sonnet 25, opus 10)")
    ap.add_argument("--limit", type=int, default=0, help="run: at most N new calls")
    ap.add_argument("--level", type=float, default=0.975, help="score: CI level (registration: 0.975 per look)")
    a = ap.parse_args()
    if a.max_cost_usd is None:
        a.max_cost_usd = MAX_COST_USD[a.model]
    stages = {"snapshot": run_snapshot, "design": run_design, "probe": run_probe, "run": run_model, "score": run_score}
    return stages[a.stage](a)


if __name__ == "__main__":
    sys.exit(main())
