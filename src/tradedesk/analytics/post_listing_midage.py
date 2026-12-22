"""Post-listing mid-age decay: short a young USDT-M perp from age 30 to age 90 days against a mature-alt basket.

Pure functions (no I/O). Time is passed in as UTC day indices (``ms // DAY_MS``); age 0 is the day of the perp's
first traded daily bar. Returns are decimals on notional (0.05 = 5 %). Reuses the bar, leg and basket helpers of
``listing_drift``. Idea card: docs/ideas/IDEA-20261025-post-listing-midage-decay-short.md.

Step 0 (power gate) deliberately exposes no mean of the outcome: :func:`power_gate` returns n, clusters, SD,
ICC, design effect, n_eff and the MDE only.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from tradedesk.analytics.listing_drift import (
    DailyBars,
    basket_return,
    cr1_se,
    design_effect,
    icc_anova,
    liq_threshold,
    mde,
    short_leg,
)

ENTRY_AGE = 30
HOLD_DAYS = 60
PLACEBO_AGE = 150
MIN_TURNOVER = 5_000_000.0
GATE_N = 150
GATE_MDE = 0.06


def window_days(first_day: int, *, entry_age: int = ENTRY_AGE, hold: int = HOLD_DAYS) -> tuple[int, int]:
    """(entry day, planned exit day): open of age ``entry_age`` to close of age ``entry_age + hold - 1``."""
    e = first_day + entry_age
    return e, e + hold - 1


def median_turnover(qv: Mapping[int, float], entry: int, *, window: int = 30, min_days: int = 20) -> float | None:
    """Median daily quote volume (USD) over the ``window`` days strictly before ``entry``; None if too few days."""
    vals = [qv[d] for d in range(entry - window, entry) if d in qv]
    if len(vals) < min_days:
        return None
    return statistics.median(vals)


@dataclass(frozen=True)
class RelativeLeg:
    entry: int
    exit: int
    short_pnl: float  # short price P&L on notional (floored by the liquidation rule)
    basket_ret: float  # long basket return open(entry) -> close(exit)
    rel: float  # short_pnl + basket_ret: hedged price P&L on the short's notional, before funding and costs
    liquidated: bool
    truncated: bool
    mae: float


def relative_short(
    coin: DailyBars,
    members: Sequence[str],
    bars: Mapping[str, DailyBars],
    entry: int,
    hold: int,
    *,
    leverage: float = 1.0,
) -> RelativeLeg | None:
    """Short ``coin`` from open(entry) for ``hold`` days, long the equal-weight basket of ``members`` on the same
    notional until the same exit day (the liquidation day if the short is liquidated).

    Liquidation: an adverse move of ``liq_threshold(leverage)`` closes the short with a loss of ``1 / leverage``
    of notional (all the margin). Uses only bars in [entry; entry + hold - 1]."""
    leg = short_leg(coin, entry, hold, liq_move=liq_threshold(leverage), liq_loss=1.0 / leverage)
    if leg is None:
        return None
    rb = basket_return(members, bars, entry, leg.exit)
    if rb is None:
        return None
    return RelativeLeg(entry, leg.exit, leg.pnl, rb, leg.pnl + rb, leg.liquidated, leg.truncated, leg.mae)


@dataclass(frozen=True)
class Gate:
    n: int
    clusters: int
    sd: float
    icc: float
    deff: float
    n_eff: float
    mde_icc: float  # z * sd / sqrt(n_eff)
    mde_cr1: float  # z * cluster-robust SE of the mean
    n_min: int
    mde_max: float

    @property
    def passed(self) -> bool:
        """n >= n_min and both MDE estimates <= mde_max (conservative when they disagree)."""
        return self.n >= self.n_min and self.mde_icc <= self.mde_max and self.mde_cr1 <= self.mde_max


def power_gate(
    values: Sequence[float], clusters: Sequence[object], *, n_min: int = GATE_N, mde_max: float = GATE_MDE, z: float = 2.8
) -> Gate:
    """Power gate without the mean: SD, ANOVA ICC over ``clusters``, design effect, n_eff = n / deff, MDE."""
    n = len(values)
    if n < 2:
        return Gate(n, len(set(clusters)), float("nan"), 0.0, 1.0, float(n), math.inf, math.inf, n_min, mde_max)
    sd = statistics.stdev(values)
    icc = icc_anova(values, clusters)
    deff = design_effect(clusters, icc)
    se = cr1_se(values, clusters)
    return Gate(
        n=n,
        clusters=len(set(clusters)),
        sd=sd,
        icc=icc,
        deff=deff,
        n_eff=n / deff,
        mde_icc=mde(sd, n, deff, z=z),
        mde_cr1=z * se if math.isfinite(se) else math.inf,
        n_min=n_min,
        mde_max=mde_max,
    )


# Pooled re-test (profit-search item 2, 22.12.2026): Bybit-only listings added to the Binance events.
# Reference dispersion of the registered primary cell from step 0 (2026-10-28): SD 49.8 pp, month ICC 0.051.
REF_SD = 0.498
REF_ICC = 0.051


def bybit_kline_rows(rows: Sequence[Sequence[object]]) -> list[list[float]]:
    """Bybit v5 ``/market/kline`` list (``[start_ms, o, h, l, c, volume, turnover]`` strings, newest first) ->
    ascending archive-layout rows ``[open_ms, o, h, l, c, base_vol, quote_vol]`` for :meth:`DailyBars.from_rows`.
    Malformed or non-finite rows are skipped; a repeated start time keeps the last one seen."""
    out: dict[int, list[float]] = {}
    for r in rows:
        if len(r) < 7:
            continue
        try:
            vals = [float(str(x)) for x in r[:7]]
        except ValueError:
            continue
        if not all(math.isfinite(v) for v in vals):
            continue
        out[int(vals[0])] = vals
    return [out[k] for k in sorted(out)]


# Same asset under another ticker on Bybit (normalised asset) and on Binance USDT-M (normalised asset), found by the
# critic on 22.12.2026 among the Bybit-only events; ticker matching alone misses them.
BYBIT_BINANCE_ALIASES: dict[str, str] = {
    "PUMPFUN": "PUMP",
    "BEAM": "BEAMX",
    "TSTBSC": "TST",
    "SOLAYER": "LAYER",
    "NEIROCTO": "NEIROETH",  # 1000NEIROCTOUSDT on Bybit
}


# Non-crypto underlyings among Bybit USDT linear contracts (checked 22.12.2026 against the archive list: listing date
# 2026 and a stock-like price, e.g. MA 658.79, BA 161.29, GE 347.85; tiny-price homonyms such as BP 0.62, CP, DNA, FB,
# J, K, ES are crypto and stay). Gold/silver/copper tokens, FX pairs and a crypto cross are excluded too.
TRADFI_COMMODITY_BASES = frozenset({"XAUT", "PAXG", "XAU", "XAG", "GOLD", "SILVER", "XCU"})
TRADFI_FX_CROSS_BASES = frozenset({"EURUSD", "GBPUSD", "USDJPY", "ETHBTC"})
TRADFI_STOCK_BASES = frozenset(
    "AAL ADI AEHR AMZU ANDD ANUU ARKK AXP BA BIIB BILI BMNU BTDR CGNX CIFR CLSK CONL CORZ DAMD DANGOTE DUOL FISV FN "
    "FUTU GE GILD GLXY GIGADEVICE HUAHONG ILMN INFQ INTU ISRG IVV JD KR KRE LAOPU LENOVO LI LMT LULU MA MAGS MEITU "
    "MNST MO MPWR MSFU MXL NCLD NOKIA NVD NXPI OKTA OUST PBR PEP PG POET QBTS RBLX REGN RIOT SDGR SENSETIME SHEIN SMIC "
    "SMTC SNDQ SPOT SPXL TJX TLT TMO TSEM TTMI UMC VIST WSM XLF XLI XLK XLP XLU XLV XP YINN YOFC YPF".split()
)


def is_tradfi_base(base: str) -> bool:
    """True for a Bybit contract base that is not a crypto asset: stock/ETF tokens (an explicit list and the
    ``STOCK`` / ``XSTOCK`` suffixes, e.g. ``AMDSTOCK``, ``4STOCK``), commodity tokens, FX pairs and ``ETHBTC``.
    A list, not a classifier: a stock token listed after 22.12.2026 under a plain ticker is not caught."""
    b = base.upper()
    return (
        b in TRADFI_COMMODITY_BASES
        or b in TRADFI_FX_CROSS_BASES
        or b in TRADFI_STOCK_BASES
        or (b.endswith("STOCK") and len(b) > len("STOCK"))
    )


def bybit_only(
    bybit_assets: Mapping[str, str],
    binance_assets: set[str],
    aliases: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Bybit symbol -> asset for assets that never had a Binance USDT-M perp (the conservative pooling rule: an asset
    seen on Binance at any time stays a Binance event or is left out).

    Matching is by normalised ticker plus the explicit ``aliases`` map (Bybit asset -> Binance asset, default
    :data:`BYBIT_BINANCE_ALIASES`). A renamed or re-ticked asset that is not in the map is NOT caught, so the result
    is an upper bound on truly Bybit-only assets."""
    al = BYBIT_BINANCE_ALIASES if aliases is None else aliases
    return {s: a for s, a in bybit_assets.items() if a not in binance_assets and al.get(a, a) not in binance_assets}


def projected_mde(clusters: Sequence[object], *, sd: float = REF_SD, icc: float = REF_ICC, z: float = 2.8) -> float:
    """MDE of a sample with these cluster labels at a reference SD and ICC (counts only, no outcome): the design
    effect grows with the size-weighted mean cluster size, so pooling more events into the same months is not free."""
    return mde(sd, len(clusters), design_effect(clusters, icc), z=z)
