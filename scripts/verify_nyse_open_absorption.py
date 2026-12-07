"""False move at the NYSE open, absorbed and broken the other way (IDEA-20261207-nyse-open-absorption), Binance USD-M
perps, 5m, NYSE days 2021-01-04 .. 2026-11-30. The card's «Попередня реєстрація» fixes every rule. Stages:

    uv run python scripts/verify_nyse_open_absorption.py --stage fetch
    uv run python scripts/verify_nyse_open_absorption.py --stage count
    uv run python scripts/verify_nyse_open_absorption.py --stage report

``count`` (stage 0) counts entries, sides and stop widths; it never computes an exit. ``report`` is the one registered
run with outcomes. Data: 5m kline zips of data.binance.vision through rt.binance_vision (monthly, or daily when a month
is not published yet), one JSON per symbol-month {"rows": [[open_ms, o, h, l, c, base_vol, quote_vol], ...]} under
--cache-dir. The older OHLC-only cache of verify_session_stop_hunt.py is read for a comparison only. No keys, no orders.
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import statistics
import time
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import verify_session_stop_hunt as ssh
from common_helpers import needs_fetch, read_json, rss_mb, write_json
from verify_catalyst_scalp import NYSE_HOLIDAYS as HOLIDAYS_2021_2026_09
from verify_session_stop_hunt import CORE, EXTRA, HDR, RHO, emit, fmt_ci, q, sel

from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci, without_top_days
from tradedesk.analytics.nyse_open_absorption import Clock, Entry, find_entry, hour_shares, manage, nyse_clock, split_days, verdict
from tradedesk.analytics.per_asset import heterogeneity, permutation_q, persistence
from tradedesk.analytics.session_stop_hunt import MARKET_SIDE, Bars, cluster_bootstrap_diff, design_effect
from tradedesk.analytics.tradfi_offhours import NYSE_HOLIDAYS
from tradedesk.core.errors import ProviderError
from tradedesk.server import build_server

FIRST_DAY, LAST_DAY, SPLIT = date(2021, 1, 4), date(2026, 11, 30), "2024-01-01"
HOLIDAYS = NYSE_HOLIDAYS | HOLIDAYS_2021_2026_09
HALF_DAYS = frozenset(
    "2021-11-26 2022-11-25 2023-07-03 2023-11-24 2024-07-03 2024-11-29 2024-12-24 2025-07-03 2025-11-28 2025-12-24 2026-11-27".split()
)
SHIFTS = (6, 12, 18)
PLACEBO = tuple(f"+{h}h" for h in SHIFTS)
SEED = 20261207
SD_R, MIN_N_EFF = 1.2, 600  # the card's power section
# name -> (block start, find_entry arguments, manage arguments); the first is the registered rule
VARIANTS: dict[str, tuple[tuple[int, int], dict[str, Any], dict[str, Any]]] = {
    "main": ((8, 30), {}, {}),
    "ціль 1R": ((8, 30), {}, {"target_r": 1.0}),
    "ціль 2R": ((8, 30), {}, {"target_r": 2.0}),
    "90 % на 1.5R, решта з беззбитком": ((8, 30), {}, {"runner": 0.1}),
    "вхід на POC блока": ((8, 30), {"level": "poc"}, {}),
    "вхід на межі перших 30 хв": ((8, 30), {"level": "or30"}, {}),
    "вхід за закриттям 5m": ((8, 30), {"trigger": "close"}, {}),
    "блок 09:00–09:30": ((9, 0), {}, {}),
    "без підлоги ризику": ((8, 30), {"min_risk": 0.0}, {}),
    "сприятливе прочитання свічок": ((8, 30), {}, {"favourable": True}),
}
REASONS = ("ok", "gap", "no_sweep", "both_first", "no_absorption", "tiny_stop")


def months() -> list[tuple[int, int]]:
    return [(y, m) for y in range(2021, 2027) for m in range(1, 13) if (y, m) <= (LAST_DAY.year, LAST_DAY.month)]


def path(cache: Path, s: str, y: int, m: int) -> Path:
    return cache / "k5m" / s / f"{y:04d}-{m:02d}.json"


async def fetch(cache: Path, syms: list[str]) -> None:
    _, rt = build_server()
    sem = asyncio.Semaphore(8)
    failed: list[str] = []
    jobs = [(s, y, m) for s in syms for y, m in months() if needs_fetch(path(cache, s, y, m))]
    emit(f"[fetch] {len(jobs)} of {len(syms) * len(months())} files to fetch")
    t0, done = time.time(), 0

    async def one(s: str, y: int, m: int) -> None:
        nonlocal done
        async with sem:
            try:
                try:
                    rows = (await rt.binance_vision.um_klines_monthly(s, "5m", y, m)).data
                except ProviderError as e:
                    if e.reason != "data_unavailable":
                        raise
                    rows = []
                    for d in range(1, calendar.monthrange(y, m)[1] + 1):
                        rows += (await rt.binance_vision.um_klines_daily(s, "5m", f"{y:04d}-{m:02d}-{d:02d}")).data
                    emit(f"  [fetch] {s} {y:04d}-{m:02d} from daily files")
            except ProviderError as e:
                failed.append(f"{s} {y:04d}-{m:02d} {e.reason}")
                return  # not cached: a rerun retries
        write_json(path(cache, s, y, m), {"rows": rows})
        done += 1
        if done % 40 == 0:
            el = time.time() - t0
            emit(f"  [fetch] {done}/{len(jobs)} in {el:.0f}s, eta {el / done * (len(jobs) - done):.0f}s, rss {rss_mb():.0f} MB")

    try:
        await asyncio.gather(*[one(*j) for j in jobs])
    finally:
        await rt.aclose()
    emit(f"[fetch] done {done}; failed: {failed or 'none'}")


def load(cache: Path, sym: str) -> tuple[Bars, np.ndarray, np.ndarray]:
    """(bars, base volume, quote volume). A missing month stops the run: it would silently drop days."""
    parts = []
    for y, m in months():
        rows = read_json(path(cache, sym, y, m))["rows"]
        if rows:
            parts.append(np.asarray(rows, dtype=float))
    a = np.concatenate(parts)
    a = a[np.unique(a[:, 0], return_index=True)[1]]
    return Bars.from_rows(a[:, :5]), a[:, 5], a[:, 6]


def anchors(block: tuple[int, int] = (8, 30)) -> dict[str, list[Clock]]:
    days, weekend = split_days(FIRST_DAY, LAST_DAY, HOLIDAYS)
    out = {"nyse": [nyse_clock(d, 0, block) for d in days]}
    out |= {f"+{h}h": [nyse_clock(d, h, block) for d in days] for h in SHIFTS}
    return out | {"weekend": [nyse_clock(d, 0, block) for d in weekend]}


def entry_row(e: Entry, sym: str, anchor: str, day: str) -> dict[str, Any]:
    cost = 2 * MARKET_SIDE / e.stop_pct  # both sides at the entry price: known before the exit
    return {"sym": sym, "anchor": anchor, "day": day, "side": "long" if e.side > 0 else "short", "stop_pct": e.stop_pct, "cost0": cost}


# ---------------------------------------------------------------- stage 0


def sanity(sym: str, b: Bars, old: Path) -> None:
    def iso(t: float) -> str:
        return datetime.fromtimestamp(t / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")

    dt = np.diff(b.t)
    holes = [f"{iso(b.t[i])} +{int(dt[i]) // ssh.BAR_MS - 1}" for i in np.flatnonzero(dt != ssh.BAR_MS)]
    bad = int(np.sum((b.h < np.maximum(b.o, b.c)) | (b.low > np.minimum(b.o, b.c)) | (b.low <= 0)))
    n = diff = 0
    for y, m in months():
        p = old / sym / f"{y:04d}-{m:02d}.json"
        rows = read_json(p) if p.exists() else None
        if rows:
            a = np.asarray(rows, dtype=float)
            i = np.searchsorted(b.t, a[:, 0])
            i = np.minimum(i, b.t.size - 1)
            same = np.column_stack([b.t[i], b.o[i], b.h[i], b.low[i], b.c[i]]) == a[:, :5]
            n, diff = n + len(a), diff + int(np.sum(~same.all(axis=1)))
    i = min(b.t.size - 1, int(np.searchsorted(b.t, datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)))
    emit(f"- {sym}: {b.t.size} барів {iso(b.t[0])} … {iso(b.t[-1])}; дірок {len(holes)} ({'; '.join(holes[:4]) or '—'})")
    emit(f"  некоректних OHLC {bad}; проти старого кешу {n} барів, розбіжностей {diff}; open {iso(b.t[i])} {b.o[i]:g}")


def power(rows: list[dict[str, Any]]) -> tuple[float, float, float]:
    """(design effect, effective n, MDE in R) with the card's rho and SD."""
    deff = design_effect(list(Counter(r["day"] for r in rows).values()), RHO)
    n_eff = len(rows) / deff
    return deff, n_eff, 2.8 * SD_R / n_eff**0.5 if n_eff else float("nan")


def stage_count(cache: Path, syms: list[str], old: Path) -> None:
    an = anchors()
    rows: list[dict[str, Any]] = []
    reasons: dict[tuple[str, str], Counter[str]] = {}
    emit("# Стадія 0: частоти, бік і ширина стопу (жодного виходу з угоди не пораховано)\n\n## Дані")
    for s in syms:
        b, _, _ = load(cache, s)
        sanity(s, b, old)
        for name, clocks in an.items():
            c = reasons[(s, name)] = Counter()
            for ck in clocks:
                e, _, why = find_entry(b, ck)
                c[why] += 1
                if e is not None:
                    rows.append(entry_row(e, s, name, ck.day))
        del b
    write_json(cache / "stage0_entries.json", {"rows": rows})

    emit(f"\n## Відсів, годинник NYSE ({len(an['nyse'])} днів)\n| актив | " + " | ".join(REASONS) + " | частка днів з угодою |")
    emit("|---" * (len(REASONS) + 2) + "|")
    for s in syms:
        c = reasons[(s, "nyse")]
        emit(f"| {s} | " + " | ".join(str(c[k]) for k in REASONS) + f" | {c['ok'] / len(an['nyse']):.1%} |")

    emit("\n## Угоди\n| вибірка | n | лонг / шорт | стоп p10 / медіана / p90 | витрати в R: медіана / середнє |\n|---|---|---|---|---|")

    def out(label: str, rs: list[dict[str, Any]]) -> None:
        w, c, k = [r["stop_pct"] for r in rs], [r["cost0"] for r in rs], Counter(r["side"] for r in rs)
        if rs:
            widths = f"{q(w, 0.1):.2%} / {q(w, 0.5):.2%} / {q(w, 0.9):.2%}"
            emit(f"| {label} | {len(rs)} | {k['long']} / {k['short']} | {widths} | {q(c, 0.5):.3f} / {statistics.fmean(c):.3f} |")

    ny = sel(rows, anchor="nyse")
    for s in syms:
        out(f"NYSE {s}", sel(ny, sym=s))
    for y in range(FIRST_DAY.year, LAST_DAY.year + 1):
        out(f"NYSE {y}, усі", [r for r in ny if r["day"].startswith(str(y))])
    for name in an:
        out(f"{name}, BTC+ETH+SOL", sel(rows, anchor=name, sym=CORE))
        out(f"{name}, усі", sel(rows, anchor=name))

    emit("\n## Потужність (ρ = 0.7, SD = 1.2)\n| список | угод | дат | ефект дизайну | ефективне n | MDE |\n|---|---|---|---|---|---|")
    core = sel(ny, sym=CORE)
    for label, rs in (("BTC+ETH+SOL", core), ("усі", ny)):
        deff, n_eff, mde = power(rs)
        emit(f"| {label} | {len(rs)} | {len({r['day'] for r in rs})} | {deff:.2f} | {n_eff:.0f} | {mde:.3f}R |")
    n_eff = power(core)[1]
    final = CORE + EXTRA if n_eff < MIN_N_EFF else CORE
    emit(f"\nПравило картки: ефективне n {n_eff:.0f} {'<' if n_eff < MIN_N_EFF else '≥'} {MIN_N_EFF} → активи: {', '.join(final)}")


# ---------------------------------------------------------------- the registered run


def collect(cache: Path, syms: list[str]) -> tuple[list[dict[str, Any]], dict[str, list[np.ndarray]]]:
    rows: list[dict[str, Any]] = []
    hours: dict[str, list[np.ndarray]] = {}
    an = {blk: anchors(blk) for blk in {v[0] for v in VARIANTS.values()}}
    days, _ = split_days(FIRST_DAY, LAST_DAY, HOLIDAYS)
    for s in syms:
        t0 = time.time()
        b, vol, qvol = load(cache, s)
        for var, (blk, fkw, mkw) in VARIANTS.items():
            for name, clocks in an[blk].items():
                if name != "nyse" and var not in ("main", "без підлоги ризику"):
                    continue
                for ck in clocks:
                    e, day, _ = find_entry(b, ck, vol=vol, **fkw)
                    if e is None or day is None:
                        continue
                    r = manage(e, day, **mkw)
                    res = {"var": var, "r_gross": r.r_gross, "cost_r": r.cost_r, "r_net": r.r_net}
                    rows.append({**entry_row(e, s, name, ck.day), **res, "exit": r.exit_kind, "amb": r.ambiguous})
        hours[s] = [x for x in (hour_shares(b, qvol, d) for d in days) if x is not None]
        del b, vol, qvol
        emit(f"  [run] {s} in {time.time() - t0:.0f}s, rows {len(rows)}, rss {rss_mb():.0f} MB")
    return rows, hours


def mean_ci(rs: list[dict[str, Any]], key: str, n_boot: int) -> tuple[float, tuple[float, float] | None]:
    v = [r[key] for r in rs]
    return statistics.fmean(v), cluster_bootstrap_ci(v, [r["day"] for r in rs], n_boot=n_boot, seed=SEED)


def line(label: str, rs: list[dict[str, Any]], n_boot: int = 5000) -> None:
    if not rs:
        emit(f"| {label} | 0 | — | — | — | — | — |")
        return
    (g, gci), (n, nci) = mean_ci(rs, "r_gross", n_boot), mean_ci(rs, "r_net", n_boot)
    win = sum(r["r_gross"] > 0 for r in rs) / len(rs)
    emit(f"| {label} | {len(rs)} | {win:.1%} | {g:+.3f} | {fmt_ci(gci)} | {n:+.3f} | {fmt_ci(nci)} |")


def diff(a: list[dict[str, Any]], b: list[dict[str, Any]], key: str = "r_net") -> dict[str, Any]:
    return cluster_bootstrap_diff([r[key] for r in a], [r["day"] for r in a], [r[key] for r in b], [r["day"] for r in b], seed=SEED)


def stage_report(cache: Path, syms: list[str]) -> None:
    rows, hours = collect(cache, syms)
    write_json(cache / "trades.json", {"rows": rows})
    main, plc = sel(rows, var="main", anchor="nyse"), sel(rows, var="main", anchor=PLACEBO)
    emit(
        f"# Результат\nАктиви: {', '.join(syms)}; дні NYSE {FIRST_DAY} … {LAST_DAY}; R на ризик угоди.\n\n## Основний тест і плацебо\n{HDR}"
    )
    line("NYSE, усі активи", main, 10_000)
    line("плацебо разом", plc, 10_000)
    for name in PLACEBO:
        line(f"плацебо {name}", sel(plc, anchor=name))
    line("вихідні, той самий годинник", sel(rows, var="main", anchor="weekend"))
    sat = [r for r in plc if not (r["anchor"] == "+18h" and date.fromisoformat(r["day"]).weekday() == 4)]
    line("плацебо без п'ятниці +18 год", sat)
    emit("\n| NYSE − плацебо | net | 95 % CI | gross | 95 % CI |\n|---|---|---|---|---|")
    nofl = sel(rows, var="без підлоги ризику")
    pairs = [("усі зсуви (основна)", main, plc)] + [(n, main, sel(plc, anchor=n)) for n in PLACEBO]
    pairs += [("без п'ятниці +18 год", main, sat), ("без підлоги ризику", sel(nofl, anchor="nyse"), sel(nofl, anchor=PLACEBO))]
    for label, a, b in pairs:
        dn, dg = diff(a, b), diff(a, b, "r_gross")
        emit(f"| {label} | {dn['diff']:+.3f} | {fmt_ci(dn['ci'])} | {dg['diff']:+.3f} | {fmt_ci(dg['ci'])} |")
    (m, ci), d = mean_ci(main, "r_net", 10_000), diff(main, plc)
    if ci is None or d["ci"] is None:
        raise SystemExit("not enough trades for the registered test")
    code, why = verdict(m, ci, d["diff"], d["ci"])
    g = diff(main, plc, "r_gross")["ci"]
    note = "; CI різниці gross містить 0: перевагу години над плацебо без витрат не показано" if g[0] <= 0 <= g[1] else ""
    emit(f"\n**Вердикт за реєстрацією: {code}** — {why}{note}")

    emit(f"\n## Стійкість (вердикту не змінює)\n{HDR}")
    if set(syms) != set(CORE):
        line("BTC+ETH+SOL", sel(main, sym=CORE))
    for s in syms:
        line(s, sel(main, sym=s))
    line("лонг", sel(main, side="long"))
    line("шорт", sel(main, side="short"))
    line("2021–2023", [r for r in main if r["day"] < SPLIT])
    line("2024-01 …", [r for r in main if r["day"] >= SPLIT])
    line("без коротких днів NYSE", [r for r in main if r["day"] not in HALF_DAYS])
    for var in list(VARIANTS)[1:]:
        line(var, sel(rows, var=var, anchor="nyse"))
    for mult in (0.5, 1.5, 2.0):
        line(f"витрати × {mult:g}", [{**r, "r_net": r["r_gross"] - mult * r["cost_r"]} for r in main])
    for k in (5, 10, 20):
        _, _, drop = without_top_days([r["r_net"] for r in main], [r["day"] for r in main], k)
        line(f"без {k} найкращих днів", [r for r in main if r["day"] not in set(drop)])

    rn, cr = [r["r_net"] for r in main], [r["cost_r"] for r in main]
    sd, (deff, n_eff, _) = statistics.pstdev(rn), power(main)
    emit(f"\n- виходи: {dict(Counter(r['exit'] for r in main))}; неоднозначних свічок {sum(r['amb'] for r in main)} з {len(main)}")
    emit(
        f"- витрати в R: медіана {q(cr, 0.5):.3f}, середнє {statistics.fmean(cr):.3f}; стоп: медіана {q([r['stop_pct'] for r in main], 0.5):.2%}"
    )
    emit(f"- SD(R net) {sd:.2f}, ефект дизайну {deff:.2f}, ефективне n {n_eff:.0f}, MDE {2.8 * sd / n_eff**0.5:.3f}R")

    names, dates = [r["sym"] for r in main], [r["day"] for r in main]
    h, pq = heterogeneity(rn, names), permutation_q(rn, names, dates, seed=SEED)
    emit(f"\n## Перевірка по активах\n- Q {h['q']:.2f}, df {h['df']}, p {h['p']}, I² {h['i2']:.0%}; p перестановки в межах дати {pq['p']}")
    p = persistence(rn, names, dates, [x < SPLIT for x in dates], seed=SEED)
    emit(f"- найкращі до 2024: {p['top']}; після: {p['top_oos_mean']:+.3f} {fmt_ci(p['top_oos_ci'])}, решта {p['rest_oos_mean']:+.3f}")
    emit(f"- різниця після 2024 {p['diff']:+.3f} {fmt_ci(p['diff_ci'])}, ρ рангів {p['rho']:.2f} (n = {p['rho_n']})")

    emit("\n## Години доби (описово; година 12 = 09:30–10:30 Нью-Йорка), середнє за днями")
    emit(
        "| актив | днів | обсяг: перша година NYSE / максимум інших / рівна частка | квадрати дохідностей | діапазон години / доби |\n|---|---|---|---|---|"
    )
    for s in syms:
        a = np.mean(hours[s], axis=0)
        rest = np.delete(a, 12, axis=0).max(axis=0)
        emit(
            f"| {s} | {len(hours[s])} | {a[12, 0]:.1%} / {rest[0]:.1%} / {1 / 24:.1%} | {a[12, 1]:.1%} / {rest[1]:.1%} | {a[12, 2]:.1%} / {rest[2]:.1%} |"
        )
    write_json(cache / "hours.json", {s: np.mean(x, axis=0).tolist() for s, x in hours.items()})


def main() -> None:
    root = Path.home() / ".cache/tradedesk-agents"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("fetch", "count", "report"), required=True)
    ap.add_argument("--cache-dir", type=Path, default=root / "nyse_open_absorption")
    ap.add_argument("--old-cache", type=Path, default=root / "session_stop_hunt/k5m", help="read only, for the OHLC comparison")
    ap.add_argument("--symbols", help="default: BTC, ETH, SOL for report (stage 0 kept the card's list), all six otherwise")
    a = ap.parse_args()
    cache = a.cache_dir.expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    syms = [s.strip().upper() for s in (a.symbols or ",".join(CORE if a.stage == "report" else CORE + EXTRA)).split(",") if s.strip()]
    with (cache / f"{a.stage}.md").open("w") as fh:
        ssh.OUT["fh"] = fh
        t0 = time.time()
        if a.stage == "fetch":
            asyncio.run(fetch(cache, syms))
        elif a.stage == "count":
            stage_count(cache, syms, a.old_cache.expanduser())
        else:
            stage_report(cache, syms)
        emit(f"\n[{a.stage}] finished in {time.time() - t0:.0f}s, peak rss {rss_mb():.0f} MB")
        ssh.OUT["fh"] = None


if __name__ == "__main__":
    main()
