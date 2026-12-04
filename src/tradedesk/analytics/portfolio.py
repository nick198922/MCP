"""Pure portfolio-level helpers.

A ``position`` is a dict with at least ``side`` (``long`` | ``short``), ``size``
(> 0) and per-contract ``delta`` / ``gamma`` / ``vega`` / ``theta``. ``mark`` is
in quote currency per contract and used by notional-value aggregation. The
sign convention: longs contribute greeks as-is; shorts flip the sign.

Greeks must be in a consistent set of units (Deribit / our Black-76
convention: delta in coins, i.e. \\$ per \\$1 spot move; gamma = change of
delta per \\$1 spot move; vega in \\$ per 1 vol point, i.e. 1 percentage point
of IV; theta in \\$ per calendar day) — the aggregator does not try to translate.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from typing import Any


def _sign(side: str) -> int:
    return 1 if side == "long" else -1 if side == "short" else 0


def _f(x: Any) -> float | None:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def aggregate_greeks(positions: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Net delta / gamma / vega / theta plus notional_usd across positions.

    ``size`` is required; a missing greek is treated as 0 so partial data still
    gives you a sensible sum. Returns per-greek totals and a per-instrument
    breakdown (dict keyed by instrument).
    """
    totals = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "notional_usd": 0.0, "count": 0}
    per_instrument: dict[str, dict[str, float]] = {}
    for p in positions:
        side = p.get("side")
        sign = _sign(side)
        if sign == 0:
            continue
        size = _f(p.get("size")) or 0.0
        if size <= 0:
            continue
        totals["count"] += 1
        mult = sign * size
        d = _f(p.get("delta")) or 0.0
        g = _f(p.get("gamma")) or 0.0
        v = _f(p.get("vega")) or 0.0
        t = _f(p.get("theta")) or 0.0
        mark = _f(p.get("mark")) or 0.0
        totals["delta"] += d * mult
        totals["gamma"] += g * mult
        totals["vega"] += v * mult
        totals["theta"] += t * mult
        totals["notional_usd"] += mark * size  # size (always positive) times mark USD
        row = per_instrument.setdefault(
            p.get("instrument") or "<unknown>", {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "size_signed": 0.0}
        )
        row["delta"] += d * mult
        row["gamma"] += g * mult
        row["vega"] += v * mult
        row["theta"] += t * mult
        row["size_signed"] += mult
    return {"totals": totals, "per_instrument": per_instrument}


# Kinds whose mark is the price of the underlying itself (an option's mark is its premium), in the order a spot is
# taken from them: a spot mark is the price itself, a perp mark stays near it, a dated future's mark carries its basis.
LINEAR_KINDS = ("spot", "perp", "future")


# Quotes whose price is a USD price (a stablecoin counts as USD, as elsewhere in the desk; USDT0 is the bridged USDT
# that Hyperliquid pairs and HIP-3 dexes quote in).
USD_QUOTES = frozenset({"USD", "USDT", "USDT0", "USDC", "USDE", "USDH", "FDUSD"})


# Stored marks of the linear legs of one underlying that differ by more than this (highest / lowest - 1) get a warning:
# a mark is entered by hand with positions_add and never refreshed, so an old spot holding can sit far from a new perp.
MARK_DIVERGENCE = 0.05

# How to give a position its delta: the store has no update, so it is closed and added again.
_READD = (
    "close them and add them again with delta (positions_close, then positions_add with the original opened_ts, or the "
    "new row reads as opened now; the closed row stays in the history)"
)


def underlying_of(instrument: Any) -> str:
    """Underlying asset of an instrument name, upper-cased.

    * A ccxt name gives its whole base before '/': BTC/USDT:USDT -> BTC. ccxt spells a Hyperliquid HIP-3 perp
      'XYZ-TSLA/USDC:USDC' (the dex's ':' turned into '-'), which gives XYZ:TSLA, as the native name does.
    * A Hyperliquid HIP-3 name 'dex:NAME' (a ':' and no '/') is kept whole: xyz:TSLA -> XYZ:TSLA. One dex lists many
      assets (stocks, gold), so the dex alone would read xyz:TSLA and xyz:NVDA as one asset.
    * Otherwise the leading token before '-' or '_': BTC-30OCT26-82000-C, BTC-PERPETUAL and BTC_USDC-PERPETUAL give BTC.
    * A name with none of '/', ':', '-', '_' that ends in USDT or USDC after a non-empty base (Binance / Bybit
      spelling) gives that base: BTCUSDT -> BTC, 1000PEPEUSDT -> 1000PEPE, so a BTCUSDT spot nets with a BTC/USDT:USDT
      perp. No other quote is guessed (ETHBTC could be ETH/BTC or ETHB/TC), so such a name, a bare USDT and a dated
      BTCUSDT-26DEC26 (leading token BTCUSDT) stay whole; two spellings of one coin then read as two underlyings,
      which only makes the spot check stricter. A stablecoin wrapper spelled joined reads the same way: SUSDC is S,
      AUSDC is A, so it would net with an S / A perp; store such a token with a '/' name (SUSDC/USD) to keep it apart.
    * A Binance USD-M dated future, exactly <joined name>_<6 digits> (BTCUSDT_261226, ETHUSDC_270326), reads as its
      joined name: BTCUSDT_261226 -> BTC, so it nets with a BTC perp. Not COIN-M BTCUSD_261226 (inverse, sized in
      contracts, not coins): USD is not a joined quote, so it stays BTCUSD. Not affected either: ETHBTC_261226 (BTC
      is not a joined quote) and Deribit ETH_BTC (no 6-digit expiry); they read by the leading token (ETHBTC, ETH)."""
    s = str(instrument or "").strip().upper()
    if "/" in s:
        return s.split("/", 1)[0].replace("-", ":")
    if ":" in s:
        return s
    if joined := _joined_usd_pair(s):
        return joined[0]
    return re.split(r"[-_]", s, maxsplit=1)[0]


# Quote suffixes read off a name with no separator (BTCUSDT). Only these two: other quotes are ambiguous (ETHBTC).
_JOINED_QUOTES = ("USDT", "USDC")

# A Binance USD-M delivery contract: a joined name, '_' and the yymmdd expiry (BTCUSDT_261226). Item 526.
_DATED_SUFFIX = re.compile(r"([^/:\-_]+)_[0-9]{6}")


def _joined_usd_pair(s: str) -> tuple[str, str] | None:
    """(base, quote) of an upper-cased name with no '/', ':', '-' or '_' that ends in USDT / USDC after a non-empty
    base, or of such a name followed by '_' and 6 digits (BTCUSDT_261226 -> BTC, USDT); else None."""
    if dated := _DATED_SUFFIX.fullmatch(s):
        s = dated.group(1)
    if any(c in s for c in "/:-_"):
        return None
    for q in _JOINED_QUOTES:
        if s.endswith(q) and len(s) > len(q):
            return s[: -len(q)], q
    return None


def quote_of(instrument: Any) -> str | None:
    """Quote asset when the name states one: ETH/BTC -> BTC, BTC/USDT:USDT -> USDT, Deribit ETH_BTC and
    BTC_USDC-PERPETUAL -> BTC, USDC, a joined BTCUSDT / BTCUSDC and a Binance dated BTCUSDT_261226 -> USDT / USDC
    (see ``underlying_of``). None when the
    name has no quote (BTC-PERPETUAL, a HIP-3 xyz:TSLA, ETHBTC): its mark is taken as USD, the convention of
    positions_add."""
    s = str(instrument or "").strip().upper()
    if "/" in s:
        return s.split("/", 1)[1].split(":", 1)[0] or None
    if ":" in s:
        return None
    if joined := _joined_usd_pair(s):
        return joined[1]
    head = s.split("-", 1)[0]
    if "_" not in head:
        return None
    return head.split("_", 1)[1] or None


def _legs(positions: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Positions that count: a long / short side and size > 0 (as in aggregate_greeks)."""
    return [p for p in positions if _sign(p.get("side")) != 0 and (_f(p.get("size")) or 0.0) > 0]


def _spot_sensitive(p: dict[str, Any]) -> bool:
    return bool(_f(p.get("delta")) or _f(p.get("gamma")))


# A net delta / gamma whose size is within this fraction of the summed leg sizes is float noise, i.e. zero
# (0.1 + 0.2 long against 0.3 short nets to 5.6e-17, not 0).
NET_ZERO_REL_TOL = 1e-9


def _nets_to_zero(covered: list[dict[str, Any]]) -> bool:
    """True when the legs with a delta net to delta 0 and gamma 0 on every underlying (sign·size·greek summed per
    underlying; a net within ``NET_ZERO_REL_TOL`` of the gross is 0). True for no legs or legs with delta and gamma 0.
    A net in coins means nothing across underlyings, so BTC long against ETH short does not count as flat.
    False when a term or the gross overflows (finite but extreme size / greeks): the caller's non-finite check then
    rejects the result, instead of an overflow reading as flat."""
    by_und: dict[str, list[tuple[float, float]]] = {}
    for p in covered:
        m = _sign(p.get("side")) * (_f(p.get("size")) or 0.0)
        term = (m * (_f(p.get("delta")) or 0.0), m * (_f(p.get("gamma")) or 0.0))
        by_und.setdefault(underlying_of(p.get("instrument")), []).append(term)
    for terms in by_und.values():
        for xs in ([t[0] for t in terms], [t[1] for t in terms]):
            # Plain sum, not math.fsum: fsum raises on overflow (OverflowError) and on inf - inf (ValueError), and a
            # tool must never raise. With a finite gross every partial sum is finite too.
            gross = sum(abs(x) for x in xs)
            if not math.isfinite(gross):
                return False
            if abs(sum(xs)) > NET_ZERO_REL_TOL * gross:
                return False
    return True


def _leg_names(legs: list[dict[str, Any]], cap: int = 10) -> str:
    names = [f"{p.get('instrument') or '<unknown>'}" + (f" (id {p['id']})" if p.get("id") is not None else "") for p in legs]
    more = f" and {len(names) - cap} more" if len(names) > cap else ""
    return ", ".join(names[:cap]) + more


def spot_basis(positions: Iterable[dict[str, Any]], reference_spot: float | None = None) -> dict[str, Any]:
    """The spot that turns d_spot_pct into a USD move, and whether it can be trusted.

    Only legs with a non-zero delta or gamma need a spot. Returns ``spot`` (None when none can be trusted),
    ``source``, ``underlyings`` (of those legs), ``problem`` (why spot scenarios cannot be computed, else None),
    ``problem_field`` (what is missing: ``reference_spot`` or ``delta``), ``warning`` (a caveat on a spot that is used
    anyway, else None), ``no_delta`` (names of the open legs with no delta stored) and ``partial`` (a caveat when some,
    not all, legs have no delta, else None).

    * Every open leg moves with spot (perp, future, spot and option alike), so a leg with no delta stored (None, not an
      explicit 0) has an unknown spot move, not a zero one. When no leg has a delta, or the legs that have one net to
      delta and gamma 0 on each underlying (each leg 0, or a hedged pair; see ``_nets_to_zero``), spot scenarios cannot
      be computed (``problem``, whatever the spot): a covered part that moves by exactly 0 would read as a flat book.
      Otherwise, when some legs lack a delta, spot scenarios cover only the others (``partial``).
    * An explicit ``reference_spot`` is always used; legs on several underlyings get a warning, because every leg then
      gets the same USD move.
    * Otherwise a spot is derived only from the stored mark of a spot / perp / future leg (in that order of preference:
      a dated future's mark carries its basis) when every spot-sensitive leg has that one underlying. An option's mark
      is its premium, never the underlying's price, and the mark of a pair quoted in another coin (ETH/BTC) is not a
      USD price either. When the USD marks of that underlying's spot / perp / future legs differ by more than
      ``MARK_DIVERGENCE``, the spot is still taken in that order, with a ``warning``.
    """
    legs = _legs(positions)
    sensitive = [p for p in legs if _spot_sensitive(p)]
    unds = sorted({underlying_of(p.get("instrument")) for p in sensitive})
    no_delta = [p for p in legs if _f(p.get("delta")) is None]
    out: dict[str, Any] = {
        "spot": None,
        "source": None,
        "underlyings": unds,
        "problem": None,
        "problem_field": None,
        "warning": None,
        "no_delta": [p.get("instrument") for p in no_delta],
        "partial": None,
    }
    if reference_spot is not None:
        out.update(spot=float(reference_spot), source="reference_spot")
    # Review 515, remark 1: when every leg with a delta has delta and gamma 0, the covered part moves by exactly 0, and
    # a spot leg with delta 0 beside a 5 BTC perp without delta read as a flat book. Item 519: so did a hedged pair (spot
    # long against perp short) beside a leg without delta, so the net of the covered legs is judged, not each leg.
    covered = [p for p in legs if _f(p.get("delta")) is not None]
    if no_delta and _nets_to_zero(covered):
        out["problem_field"] = "delta"
        if len(no_delta) == len(legs):
            who = f"no open position has a delta stored ({_leg_names(no_delta)})"
        else:
            others = (
                "the others have delta and gamma 0"
                if not any(_spot_sensitive(p) for p in covered)
                else "the delta and gamma of the others net to 0 (they hedge each other), so their spot PnL is 0"
            )
            who = f"{len(no_delta)} of {len(legs)} open positions have no delta stored ({_leg_names(no_delta)}) and {others}"
        out["problem"] = f"{who}, so the PnL of a spot move is unknown, not zero; {_READD}"
        return out
    if no_delta:
        out["partial"] = (
            f"{len(no_delta)} of {len(legs)} open positions have no delta stored ({_leg_names(no_delta)}): spot-move "
            "pnl_usd leaves out their delta term (their stored gamma, vega and theta still count), so it covers only "
            f"part of the spot exposure; {_READD}"
        )
    if reference_spot is not None:
        if len(unds) > 1:
            out["warning"] = (
                f"reference_spot {reference_spot:g} is applied to legs on several underlyings ({', '.join(unds)}): every leg "
                "gets the same USD move, so spot-scenario PnL is wrong for legs whose underlying trades at another price; "
                "filter by instrument or tag and run one underlying at a time"
            )
        return out
    if not sensitive:
        return out  # no delta / gamma: the spot term is zero whatever the spot
    if len(unds) > 1:
        out["problem_field"] = "reference_spot"
        out["problem"] = (
            f"legs with delta / gamma span several underlyings ({', '.join(unds)}), and one spot cannot turn a percent move "
            "into USD for all of them; filter by instrument or tag to one underlying and pass reference_spot"
        )
        return out
    und = unds[0]
    linear: list[tuple[dict[str, Any], float]] = []  # (leg, USD mark) of the spot / perp / future legs of und
    for p in legs:
        mark = _f(p.get("mark"))
        usd = (quote := quote_of(p.get("instrument"))) is None or quote in USD_QUOTES
        if p.get("kind") in LINEAR_KINDS and underlying_of(p.get("instrument")) == und and usd and mark and mark > 0:
            linear.append((p, mark))
    if not linear:
        out["problem_field"] = "reference_spot"
        out["problem"] = (
            f"no perp / future / spot position on {und or 'the underlying'} carries a mark in USD (an option's mark is its "
            "premium, and a pair quoted in another coin such as ETH/BTC is not a USD price); pass reference_spot (the "
            "underlying's price in USD)"
        )
        return out
    # spot before perp before future; within a kind, the first leg (newest first from the store): min keeps the first
    p, mark = min(linear, key=lambda pm: LINEAR_KINDS.index(pm[0]["kind"]))
    out.update(spot=mark, source=f"mark of {p.get('instrument')} ({p['kind']})")
    (lo, lo_mark), (hi, hi_mark) = min(linear, key=lambda pm: pm[1]), max(linear, key=lambda pm: pm[1])
    if hi_mark > lo_mark * (1 + MARK_DIVERGENCE):  # review 515, remark 2: an old spot mark beat a fresh perp silently
        out["warning"] = (
            f"stored marks of the {und} spot / perp / future positions differ by {hi_mark / lo_mark - 1:.1%} "
            f"({lo.get('instrument')} {lo_mark:g}, {hi.get('instrument')} {hi_mark:g}): spot scenarios use {mark:g} from "
            f"{p.get('instrument')}, a mark entered with positions_add, not a live price, so it may be stale (a dated "
            "future's mark also carries its basis); pass reference_spot (the underlying's current price in USD)"
        )
    return out


def scenario_pnl(
    positions: Iterable[dict[str, Any]],
    *,
    d_spot_pct: float = 0.0,
    d_vol_points: float = 0.0,
    reference_spot: float | None = None,
    days: float = 0.0,
) -> dict[str, Any]:
    """Second-order PnL approximation at the net-greeks level.

    PnL = Σ_i sign_i · size_i · (delta_i · dSpot + ½ · gamma_i · dSpot²
          + vega_i · d_vol_points + theta_i · days)

    * ``d_spot_pct`` is the move as a decimal fraction (0.10 = +10 %). It is
      converted to an absolute USD move with ``reference_spot`` (see
      ``spot_basis`` for choosing one). Without it, a spot move on legs with a
      delta or gamma has no USD size: their ``pnl`` and ``total_pnl`` are None
      (never a silent zero move). This is an approximation; it does NOT
      re-price option legs.
    * ``d_vol_points`` is the IV shift in vol points, i.e. percentage points of
      IV (5.0 = 50 % -> 55 %), matching vega per 1 vol point; not a decimal.
    * ``days`` optionally decays positions via their theta.
    """
    rows = list(positions)
    no_spot = reference_spot is None and d_spot_pct != 0
    d_spot = None if no_spot else (reference_spot or 0.0) * d_spot_pct

    total: float | None = 0.0
    per_leg: list[dict[str, Any]] = []
    for p in _legs(rows):
        sign = _sign(p.get("side"))
        size = _f(p.get("size")) or 0.0
        d = _f(p.get("delta")) or 0.0
        g = _f(p.get("gamma")) or 0.0
        v = _f(p.get("vega")) or 0.0
        th = _f(p.get("theta")) or 0.0
        if d_spot is None and (d or g):
            pnl = None
        else:
            ds = d_spot or 0.0
            pnl = sign * size * (d * ds + 0.5 * g * ds * ds + v * d_vol_points + th * days)
        total = None if total is None or pnl is None else total + pnl
        per_leg.append({"instrument": p.get("instrument"), "pnl": pnl})
    return {
        "d_spot_pct": d_spot_pct,
        "d_spot_abs": d_spot,
        "d_vol_points": d_vol_points,
        "days": days,
        "reference_spot": reference_spot,
        "total_pnl": total,
        "per_leg": per_leg,
    }
