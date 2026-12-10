"""S14: is the trend condition still met on the entry candle? (weekly audit 08.12, bookkeeping, no R).

The S14 detector (``course_s14_ema.find_signals(..., "sweep")``) checks ``trend_ok`` on the bar of the impulse peak k
(up to ``impulse_bars`` bars before the signal), while the comment shown to the owner says «тренд висхідний — 10+
закриттів за EMA21, EMA21 росте…» as if it held at entry. This module recomputes the trend on the signal bar i (the entry
is at its close) from the candles the live scan saw. Registration: ``docs/ideas/IDEA-20261030-demo-setups-depth.md``,
section «Попередня реєстрація: S14, гілка 1d і trend_ok на свічці входу», part C. Pure functions, no I/O: the candles
come in, and only bars that open at or before ``signal_ts`` are used (time is the parameter).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import median

import numpy as np

from .course_s14_ema import Bars, Params, find_signals, indicators, trend_ok
from .demo_vs_backtest import LIVE_WINDOW

SHARE_LARGE = 0.20  # registered: >= 20 % of a side's reproduced trades with trend_ok false on the entry bar


@dataclass(frozen=True)
class EntryTrend:
    reproduced: bool  # the detector gives an S14 signal on the signal bar of this window
    at_entry: bool | None  # trend_ok on the signal bar i (None: the bar is not in the candles)
    at_prev: bool | None  # trend_ok on bar i - 1
    at_peak: bool | None  # trend_ok on the impulse peak k (True for every reproduced signal)
    run_entry: int | None  # closes in a row above EMA21 up to bar i
    mid_rising_entry: bool | None  # EMA21 rising (in the trade's direction) on bar i
    bars_from_peak: int | None  # i - k


NONE = EntryTrend(False, None, None, None, None, None, None)


def window_upto(bars: Bars, signal_ts: int, window: int = LIVE_WINDOW) -> Bars | None:
    """The last ``window`` bars opening at or before ``signal_ts``; None when the signal bar is not among them."""
    j = int(np.searchsorted(bars.t, signal_ts, side="right"))
    if j == 0 or int(bars.t[j - 1]) != signal_ts:
        return None
    return bars.slice(max(0, j - window), j)


def entry_trend(bars: Bars, side: str, signal_ts: int, p: Params, window: int = LIVE_WINDOW) -> EntryTrend:
    """Trend flags of one S14 trade on its signal bar (module docstring). ``bars``: candles of the trade's timeframe;
    bars after ``signal_ts`` are ignored. ``side``: 'long' or 'short' (shorts on the mirrored bars, as ``s14_all``)."""
    if side not in ("long", "short"):
        raise ValueError(side)
    win = window_upto(bars, signal_ts, window)
    if win is None or len(win) < 2:
        return NONE
    bb = win if side == "long" else win.mirrored()
    ind = indicators(bb, p)
    i = len(bb) - 1
    sig = next((s for s in find_signals(bb, ind, p, variant="sweep") if s.idx == i), None)
    k = sig.hi_idx if sig is not None else int(ind.hi_idx[i])
    return EntryTrend(
        reproduced=sig is not None,
        at_entry=trend_ok(ind, i, p),
        at_prev=trend_ok(ind, i - 1, p),
        at_peak=trend_ok(ind, k, p) if k >= 0 else None,
        run_entry=int(ind.above_run[i]),
        mid_rising_entry=bool(ind.e_mid[i] > ind.e_mid[i - 1]),
        bars_from_peak=(i - k) if k >= 0 else None,
    )


@dataclass(frozen=True)
class TrendCount:
    n: int  # trades counted
    no_data: int  # signal bar not in the candles
    not_reproduced: int  # candles there, detector gives no signal on that bar (outside the share)
    reproduced: int
    off_entry: int  # reproduced with trend_ok false on the entry bar
    off_prev: int  # ... on the bar before it
    off_both: int  # off on the entry bar and on the bar before it (the trend was gone before the entry bar)
    off_entry_only: int  # off on the entry bar, met on the bar before it (the entry bar itself breaks it)
    off_prev_only: int  # off on the bar before, met again on the entry bar
    run_broken: int  # ... closes in a row above EMA21 < trend_bars on the entry bar
    mid_not_rising: int  # ... EMA21 not rising on the entry bar
    peak_not_ok: int  # reproduced with trend_ok false on the peak: must be 0 (code check)
    from_peak_median: float | None
    from_peak_max: int | None

    @property
    def share(self) -> float | None:
        return self.off_entry / self.reproduced if self.reproduced else None

    @property
    def large(self) -> bool | None:
        s = self.share
        return None if s is None else s >= SHARE_LARGE


def count(results: Iterable[EntryTrend], trend_bars: int) -> TrendCount:
    rs = list(results)
    rep = [r for r in rs if r.reproduced]
    gaps = [r.bars_from_peak for r in rep if r.bars_from_peak is not None]
    return TrendCount(
        n=len(rs),
        no_data=sum(1 for r in rs if r.at_entry is None),
        not_reproduced=sum(1 for r in rs if not r.reproduced and r.at_entry is not None),
        reproduced=len(rep),
        off_entry=sum(1 for r in rep if r.at_entry is False),
        off_prev=sum(1 for r in rep if r.at_prev is False),
        off_both=sum(1 for r in rep if r.at_entry is False and r.at_prev is False),
        off_entry_only=sum(1 for r in rep if r.at_entry is False and r.at_prev is True),
        off_prev_only=sum(1 for r in rep if r.at_entry is True and r.at_prev is False),
        run_broken=sum(1 for r in rep if (r.run_entry or 0) < trend_bars),
        mid_not_rising=sum(1 for r in rep if r.mid_rising_entry is False),
        peak_not_ok=sum(1 for r in rep if r.at_peak is not True),
        from_peak_median=float(median(gaps)) if gaps else None,
        from_peak_max=max(gaps) if gaps else None,
    )


DAY_MS = 86_400_000


def finite_rows(t_ms: np.ndarray, r: np.ndarray) -> tuple[np.ndarray, int]:
    """Part A.3 bookkeeping: (R of the rows with a finite R, in time order; UTC days of those same rows). A row with
    R = NaN drops out of both, so the day count matches n."""
    t = np.asarray(t_ms, dtype=np.int64)
    v = np.asarray(r, dtype=float)
    order = np.argsort(t, kind="stable")
    t, v = t[order], v[order]
    fin = np.isfinite(v)
    return v[fin], int(np.unique(t[fin] // DAY_MS).size)


def non_overlapping_windows(n: int, size: int) -> int:
    """How many disjoint windows of ``size`` fit in ``n`` rows (the rolling band's independent count)."""
    return n // size if size > 0 else 0


def count_text(label: str, c: TrendCount) -> str:
    """One Ukrainian line (no R)."""
    if not c.reproduced:
        return f"{label}: n {c.n}, відтворено 0 (немає свічки {c.no_data}, детектор не дав сигналу {c.not_reproduced})"
    share = c.share or 0.0
    flag = "ВЕЛИКА (≥ 20 %)" if c.large else "мала (< 20 %)"
    med = "—" if c.from_peak_median is None else f"{c.from_peak_median:g}"
    return (
        f"{label}: n {c.n}, відтворено {c.reproduced} (немає свічки {c.no_data}, не відтворено {c.not_reproduced}); "
        f"trend_ok невиконано на свічці входу {c.off_entry} ({share:.0%}, {flag}), на попередній {c.off_prev} "
        f"(хибний на обох {c.off_both}, лише на вході {c.off_entry_only}, лише на попередній {c.off_prev_only}); "
        f"серія закриттів за EMA21 обірвана {c.run_broken}, EMA21 не росте {c.mid_not_rising}; "
        f"від вершини імпульсу свічок: медіана {med}, макс. {c.from_peak_max}; перевірка: trend_ok на вершині хибний {c.peak_not_ok}"
    )


# Part A (next S14 reconciliation): the 1d branch apart. Registered thresholds of A.4 and B.
BRANCH_MIN_N = 30  # A.4: closed 1d trades before the 1d row is read against its band
BRANCH_MIN_BARS = 10  # A.4: distinct 1d signal bars before the same
PLACEBO_MIN_SHORTS = 30  # B: closed 1d shorts before the same-candle placebo of the 1d shorts is run
SHORTS_BAND_MIN_N = 30  # amendment 10.12 (before the first gated reading): closed 1d shorts before the shorts row is read
REF_BAND_N = 30  # A.3: the reference band while A.4 does not apply


def bar_key(timeframe: str, signal_ts: int) -> str:
    """A.1 cluster «signal bar» = (timeframe, signal_ts): a 1d bar and a 4h bar of the same day are different clusters."""
    return f"{timeframe}|{int(signal_ts)}"


def branch_gate(n_1d: int, bars_1d: int) -> bool:
    """A.4: the 1d row is compared with its band only with >= 30 closed 1d trades and >= 10 distinct 1d signal bars."""
    return n_1d >= BRANCH_MIN_N and bars_1d >= BRANCH_MIN_BARS


@dataclass(frozen=True)
class BandReading:
    n_fact: int  # demo rows with a finite R that the band is for (the n of r_band when the gate holds)
    mean: float | None  # their mean R
    band_n: int  # n of the band: n_fact when the gate holds, else REF_BAND_N (reference only)
    band: dict[str, float]  # setup_passport.r_band output
    windows: int  # non-overlapping windows of band_n in the passport rows
    applies: bool  # A.4 gate (branch_gate) held
    reading: str  # 'above' / 'inside' / 'below' (vs the rolling p95 / p5), 'no_band', 'no_demo' or 'descriptive'


_NAN = float("nan")
NO_BAND = {"iid_p5": _NAN, "iid_p50": _NAN, "iid_p95": _NAN, "roll_p5": _NAN, "roll_p50": _NAN, "roll_p95": _NAN, "windows": 0.0}


def band_reading(
    passport_r: Iterable[float], demo_r: Iterable[float], applies: bool, *, reps: int = 10_000, seed: int = 20261030
) -> BandReading:
    """A.3 / A.4: the passport band of the 1d rows set against the demo mean.

    ``passport_r``: passport R of the band rows in time order (``finite_rows`` output); ``demo_r``: R of the compared
    demo rows (non-finite ones are dropped; order does not matter). With ``applies`` (``branch_gate``) the band is
    ``r_band(passport_r, n_fact)`` (amendment 09.12: the actual n, not 30) and the mean is read against the rolling
    5th / 95th percentile; without it the n = 30 band is a reference and nothing is compared."""
    from .setup_passport import r_band  # noqa: PLC0415 - keeps this module light for the count stage

    pv = np.asarray(list(passport_r), dtype=float)
    pv = pv[np.isfinite(pv)]
    dv = np.asarray(list(demo_r), dtype=float)
    dv = dv[np.isfinite(dv)]
    n = int(dv.size)
    mean = float(dv.mean()) if n else None
    if applies and n == 0:  # gate met by the other side only (e.g. 1d longs): no demo rows of this side, no n_fact band
        return BandReading(0, None, 0, dict(NO_BAND), 0, applies, "no_demo")
    band_n = n if applies else REF_BAND_N
    band = r_band(pv, band_n, reps=reps, seed=seed)
    windows = non_overlapping_windows(int(pv.size), band_n)
    if not applies:
        reading = "descriptive"
    elif not band["windows"] or mean is None:
        reading = "no_band"
    elif mean > band["roll_p95"]:
        reading = "above"
    elif mean < band["roll_p5"]:
        reading = "below"
    else:
        reading = "inside"
    return BandReading(n, mean, band_n, band, windows, applies, reading)


READING_TEXT = {
    "above": "вище 95-го перцентиля ковзної смуги → «1d вище паспорта»: не перевага, а підстава для плацебо 1d (п. B) і нової картки лише після нього",
    "inside": "всередині ковзної смуги → нічого не змінюємо",
    "below": "нижче 5-го перцентиля ковзної смуги → питання власнику (Q-…, пише координатор) про паузу гілки 1d; читати разом із кількістю неперекривних вікон",
    "no_band": "рядків паспорта менше за n_факт → смуги нема, висновку про 1d нема",
    "descriptive": "лише описово: 1d-угод < 30 або 1d-свічок < 10, зі смугою не порівнюється, висновку про 1d нема",
    "no_demo": "1d-угод цієї сторони зі скінченним R нема → смуги для n_факт нема, висновку нема",
}


def band_text(label: str, b: BandReading, passport_n: int) -> str:
    """One Ukrainian line of a band reading (the demo mean is printed only when the band is read, A.4)."""
    bd = b.band
    if b.reading == "no_demo":
        band = f"рядків паспорта {passport_n}, смугу не будуємо"
    elif not bd["windows"]:
        band = f"смуга n {b.band_n}: рядків паспорта {passport_n} < n — смуги нема"
    else:
        band = (
            f"смуга n {b.band_n} з {passport_n} рядків паспорта: i.i.d. {bd['iid_p5']:+.3f} / {bd['iid_p50']:+.3f} / {bd['iid_p95']:+.3f}, "
            f"ковзні {int(bd['windows'])} вікон {bd['roll_p5']:+.3f} / {bd['roll_p50']:+.3f} / {bd['roll_p95']:+.3f} "
            f"(неперекривних вікон {b.windows})"
        )
    head = f"{label}: n_факт {b.n_fact}"
    if b.applies and b.mean is not None:
        head += f", середнє демо {b.mean:+.3f}"
    return f"{head}; {band} → {READING_TEXT[b.reading]}"


# band_1d_rows.json (written by verify_s14_1d_branch.py --stage band, read by the S14 reconciliation): format marker and
# the check numbers of the passport verdict sample it was cut from (OOS top-250: n 1868, E[R] -0.049, report 30.10).
BAND_FILE_FORMAT = 1
BAND_FILE_SETUP = "S14"
PASSPORT_CHECK_N = 1868
PASSPORT_CHECK_MEAN = -0.049


_MAX_EXACT_INT = 2**53  # larger ints do not round-trip through float64 (and overflow np.isfinite past int64)


def _finite_number(x: object) -> bool:
    """A finite float, or a non-bool int a float64 holds exactly (a 400-digit int from a foreign file is not one)."""
    if isinstance(x, bool):
        return False
    if isinstance(x, float):
        return math.isfinite(x)
    return isinstance(x, int) and abs(x) < _MAX_EXACT_INT


def band_file_problem(doc: object) -> str | None:
    """Why a parsed ``band_1d_rows.json`` must not be used (None: usable). Checks the format, the setup, the passport
    check numbers (n exact, mean to 3 decimals) and that every row set is a list of finite numbers. Never raises: an
    unexpected value gives a problem string."""
    try:
        return _band_file_problem(doc)
    except (TypeError, ValueError, OverflowError) as e:
        return f"не перевіряється ({type(e).__name__})"


def _band_file_problem(doc: object) -> str | None:
    if not isinstance(doc, dict):
        return "не об'єкт JSON"
    if doc.get("format") != BAND_FILE_FORMAT:
        return f"формат {doc.get('format')!r}, очікується {BAND_FILE_FORMAT}"
    if doc.get("setup") != BAND_FILE_SETUP:
        return f"сетап {doc.get('setup')!r}, очікується {BAND_FILE_SETUP}"
    pc = doc.get("passport_check")
    if not isinstance(pc, dict) or not isinstance(pc.get("n"), int) or not isinstance(pc.get("mean"), int | float):
        return "нема контрольних чисел паспорта (passport_check)"
    if not (_finite_number(pc["n"]) and _finite_number(pc["mean"])):
        return "контроль паспорта: n або mean — не скінченне число в межах float64"
    if pc["n"] != PASSPORT_CHECK_N or round(float(pc["mean"]), 3) != PASSPORT_CHECK_MEAN:
        return f"контроль паспорта n {pc['n']}, {float(pc['mean']):+.3f}; очікується {PASSPORT_CHECK_N}, {PASSPORT_CHECK_MEAN:+.3f}"
    rows = doc.get("rows")
    if not isinstance(rows, dict):
        return "нема rows"
    for lab, pr in rows.items():
        r = pr.get("r") if isinstance(pr, dict) else None
        if not isinstance(r, list) or not all(_finite_number(x) for x in r):
            return f"rows[{lab!r}].r — не список скінченних чисел"
    return None
