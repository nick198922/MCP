"""The owner's trading rules (docs/knowledge/trading-strategy.md, «Правила власника», approved 2026-10-18) checked
before an option trade and, week by week, on the journal (IDEA-20261018-assistant). Pure: no I/O, time passed in.

Statuses: ``ok``, ``violated``, ``unknown`` (the data cannot tell) and ``na`` (the rule does not apply: nothing
bought, no trade of that kind). Amounts are USD; the deposit defaults to the card's ≈ $10 000 (1 % = $100).

Rules covered:

* 1 — risk per trade <= 1 % of the deposit. Option structure: the exact max loss at expiry (unbounded = violated:
  it needs a stop on the exchange or protective wings). Journal: size x |entry - stop| of a trade with a recorded
  stop, the premium paid for a bought option; venue imports carry no stop, so their linear rows are ``unknown``. A
  stop not on the loss side of the entry (a long needs stop < entry, a short stop > entry; a break-even stop at the
  entry included) is ``unknown`` too: a mistyped stop, or one moved since the opening (recorded moves, rule 7, never
  overwrite the journal's stop), so the risk at the opening cannot be told (``wrong_side`` names it).
* 2 — at most 3 alt longs open at once (alt = any base asset but BTC and ETH, options left out); opening a 4th
  distinct alt long violates it. Needs a real opening time (opened_ts < closed_ts, or still open): Bybit linear
  imports have none (opened_ts = closed_ts) and are ``unknown``. Hyperliquid HIP-3 symbols ('dex:ASSET', e.g.
  'xyz:TSLA': stocks, gold) are not crypto alts the rule is about: ``unknown`` and left out of the count. One
  asset under different venue names is one alt (base_asset: 'kPEPE' = '1000PEPEUSDT' = 'PEPE', 'PUMPFUN' = 'PUMP'). The
  "total open risk <= 3 %" half (open_risk, on the trades open now) sums rule 1's risk and needs stops.
* 3 — only its second half: the total notional of the open alt positions <= 2 deposits (≈ $20 000). The first
  half, the liquidation price at least 2x farther than the stop, is not checked on the journal: it has no
  liquidation price (before a trade, liquidation_check on a price the owner types). Alt as in rule 2 (options ``na``; HIP-3 ``unknown`` and left out of the sum), longs and shorts alike; notional = size x entry, USD at the
  opening (size is coins on Bybit linear, Binance USD-M, Hyperliquid and journal_add; Bybit inverse rows, tags
  'inverse' / 'inverse-classic', count USD contracts, so their notional is unknown). ``violated`` only when a lower
  bound of the open alt notional right after the trade opened, itself included, is over the cap, ``ok`` only when
  an upper bound is within it (exactly at the cap is within), else ``unknown``; open as in rule 2. Binance and
  Hyperliquid imports (tags 'binance' / 'hyperliquid' with 'import') store in size everything opened over the round
  trip (adds, re-entries) dated to the first fill, so their notional is an upper bound only: it can support ``ok``,
  never a ``violated`` (the lower bound leaves it out). A row without a real opening time (Bybit closed P&L) that
  closed at or after the moment checked may have been open then: no ``ok`` (no duration limit is assumed), never a
  ``violated`` by itself; such a row's own notional over the cap violates it (a closed-P&L size is at most the
  position's), else it is ``unknown``. An open alt without a notional leaves only the lower bound. Known limit: a
  /trade row and a venue import of the same position are two rows, so that notional counts twice. A pass on this
  half is not a pass on rule 3: compliance_summary counts rule 3 only when it is violated.
* 4 — day stop: after 2 losing trades in a row or a day's realized P&L <= -2 % of the deposit, no new trade that
  day. UTC day and closing order as in scripts/journal_rules.py that produced the rule's effect, but "in a row" is
  stricter than that script, which stopped the day after any 2 losses. A trade opened after the stop moment of its
  day violates it. A row without an opening time stands in with its close time: such a flag is approximate (the
  trade may have been opened long before the stop), counted in ``approx`` and kept apart from exact violations in
  the weekly totals. The "48 h pause after a big-loss day" half (pauses): the rule gives no threshold for a big
  loss, so the only loss threshold of rule 4 stands in, taken literally: a UTC day whose realized P&L (all trades
  closed that day, whatever the day stop) is <= -2 % of the deposit is a big-loss day, and "after the day" starts the
  pause at the end of that day, 00:00 UTC next day, for 48 h: [start, start + 48 h), so a trade opened exactly 48 h
  after the start is outside it. A trade opened inside a pause violates rule 4 (approximate without a real opening
  time, as the day stop). An assumption until the owner sets a threshold of his own (big_loss_pct, pause_hours).
* 5 — target >= 2 x the stop distance (R:R >= 2): rows with both stop and target, else ``unknown``. The direction
  is checked first: a long needs stop < entry < target, a short target < entry < stop; a stop or target on the
  wrong side (or at the entry) is ``unknown``, not an R:R (``wrong_side`` names it).
* 8 — options (owner, 22.10, Q-20261022-1): premium paid <= 1 % of the deposit per trade, and by the time from the
  purchase to the delivery (Deribit/Bybit 08:00 UTC, the date in the symbol) three zones: under 24 h — never buy
  (``violated``); 24-72 h (both ends included) — only when all three checks hold: (a) a recorded thesis (direction,
  reason and a target), (b) the move from spot to the nearest breakeven at expiry <= 1 sigma of the move at
  realized vol over the time left (RV x sqrt(T/365); RV = RV30, 30 daily closes, zero mean, x365: the same method
  as the forecast log's RV30 model, though the candle series may differ), (c) the option's IV <= 1.2 x RV; any
  check failed = ``violated``, a check without data =
  ``unknown``; over 72 h — the premium limit only. The 1-sigma and 1.2x thresholds are a starting choice, not a
  proven edge. A structure that nets a credit buys nothing on balance (``na``). Journal: bought option rows (side
  long); the time needs a real opening time, else ``unknown``. Imports carry neither a thesis nor IV: (a) fails
  without a thesis and a target (the importer's placeholder thesis, «…теза не записана» on an 'import' row, does
  not count; a thesis the owner later writes on that row does), and the journal has no spot or IV at the opening,
  so (b) and (c) stay ``unknown``.

Rules 6 and 7 and the liquidation half of rule 3 need data the journal has no column for (the reason for a long,
the liquidation price) or keeps only when the owner records it (stop moves): they stay out of RULES and
compliance_summary (the share «by the rules» and weekly_violations' n_violating keep their meaning). Their parts are
shown apart, in the pre-trade replies (and 6, 7 in the weekly counts):

* 3, its liquidation half, before a linear trade only (liquidation_check on the price the owner gives; nothing
  stored): the distance from the entry to the liquidation >= 2x the distance to the stop. rule3_pretrade_status
  joins it with the alt-notional half: a violation of either violates rule 3, a pass needs both halves to pass.

* 6 — a warning for an alt long (alt as in rules 2 and 3, longs only), saying whether a thesis is recorded: code
  cannot judge whether it is a reason outside the chart, so never a pass, and a missing thesis is no violation
  (imports carry none). Before a trade alt_long_reason; on the journal trade_checks' ``alt_long_thesis`` and the
  weekly counts.
* 7 — its averaging half only: adding to a losing position on the same asset and side. Before a trade
  averaging_check (the open rows' entries now); on the journal trade_checks' ``averaging``, judged at each opening
  from the opening and closing times of the other real trades (no lookahead past "was it open then"): ``violated``
  only when both entries are prices at their openings (no 'import' row: an import's entry averages its opening fills,
  later ones included) and both opening times are real; a row that may have been open then (no opening time, or an
  import's entry) gives ``unknown``, never a violation. Adds inside one imported round trip are not seen at all.
* 7 — its "do not move the stop away" half, on the journal only (trade_checks' ``stop_moved``, stop_moves_status):
  from the stop moves the owner recorded (/movestop: table journal_stop_moves, each move {ts, old_stop, new_stop};
  the journal's own ``stop`` stays the stop at the opening; moves cancelled by "/movestop ID undo" are left out by
  the loaders). A move that adds risk (a long's stop lowered, a short's raised) violates it, any loosening, even of a
  stop already past the entry in profit (the owner's rule as worded: "do not move the stop away"); a tightening (or
  the same price) is ``ok``; a trade without any recorded move is ``unknown``, never ``ok``: an unrecorded move on
  the exchange is invisible. A move from no recorded stop (old_stop NULL: the journal had none) cannot be judged, nor
  can the first move when the journal's stop it starts from is not on the loss side of the entry (rule 1's
  wrong_side: a mistyped stop, or one already moved on the exchange): ``unknown`` unless another move proves a
  violation. Options ``na``. Before a trade nothing is checked (a new trade has no moves).
The journal check judges every week against today's deposit, not the deposit of that week.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .funding_spread import normalize_asset
from .strategy import payoff_curve, payoff_extremes

OK, VIOLATED, UNKNOWN, NA = "ok", "violated", "unknown", "na"
DEPOSIT_USD = 10_000.0
RISK_PCT = 1.0  # rule 1, % of the deposit
MAX_ALT_LONGS = 3  # rule 2
OPEN_RISK_PCT = 3.0  # rule 2, total risk of the open trades, % of the deposit
ALT_NOTIONAL_DEPOSITS = 2.0  # rule 3, second half: total notional of the open alt positions, in deposits
LIQ_STOP_RATIO = 2.0  # rule 3, first half: entry-to-liquidation distance >= this x the entry-to-stop distance
DAY_LOSS_PCT = 2.0  # rule 4, % of the deposit
DAY_LOSING_STREAK = 2  # rule 4
BIG_LOSS_PCT = DAY_LOSS_PCT  # rule 4, 48 h pause: a UTC day's realized P&L <= -this % of the deposit (assumed threshold)
PAUSE_HOURS = 48.0  # rule 4: no new trade this many hours from the end of a big-loss day
MIN_RR = 2.0  # rule 5
PREMIUM_PCT = 1.0  # rule 8, % of the deposit
BUY_BAN_HOURS = 24.0  # rule 8: buying with less than this many hours to expiry violates it, whatever the reasons
BUY_COND_HOURS = 72.0  # rule 8: from BUY_BAN_HOURS up to this many hours (inclusive) only with all three checks
BE_MAX_SIGMA = 1.0  # rule 8 (b): breakeven move <= this many 1-sigma moves at RV over the time left
IV_MAX_RV = 1.2  # rule 8 (c): the bought option's IV <= this x RV
ZONE_BAN, ZONE_COND, ZONE_FREE = "under_24h", "1_3_days", "over_3_days"  # rule 8 zones by the time to expiry
IMPORT_THESIS_PLACEHOLDER = "теза не записана"  # scripts/bybit_import.py: "імпорт з Bybit: теза не записана"
MAJORS = frozenset({"BTC", "ETH"})
RULES = (1, 2, 3, 4, 5, 8)  # rule 3: the alt-notional half only
MIN_CHECKED = 30  # compliance_summary: under this many checked trades the share is descriptive only
DAY_S = 86400.0
_EPS = 1e-9
_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
_OPTION_RE = re.compile(r"([A-Z0-9]+)-(\d{1,2})([A-Z]{3})(\d{2})-\d+(?:[.d]\d+)?-[CP](?:-[A-Z]+)?")
_QUOTES = ("USDT", "USDC", "BUSD", "USD", "PERP")
# One asset, another ticker on some venue (after the multiplier is dropped): Bybit lists pump.fun's PUMP as PUMPFUN.
ASSET_ALIASES = {"PUMPFUN": "PUMP"}


def _num(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    v = float(x)
    return v if math.isfinite(v) else None


def option_expiry_ts(symbol: object) -> float | None:
    """Delivery time (unix s, 08:00 UTC) of an option symbol such as 'BTC-31OCT26-90000-C' (Deribit, Bybit; an
    optional settle suffix like '-USDT'); None for anything else."""
    m = _OPTION_RE.fullmatch(str(symbol or "").upper())
    if not m or m.group(3) not in _MONTHS:
        return None
    try:
        return datetime(2000 + int(m.group(4)), _MONTHS[m.group(3)], int(m.group(2)), 8, tzinfo=UTC).timestamp()
    except ValueError:
        return None


def is_hip3(symbol: object) -> bool:
    """A Hyperliquid HIP-3 symbol 'dex:ASSET' (e.g. 'xyz:TSLA'); a ccxt 'SOL/USDT:USDT' is not one."""
    s = str(symbol or "")
    return ":" in s and "/" not in s


def base_asset(symbol: object) -> str:
    """Underlying asset of a perp / spot symbol: 'SOLUSDT', 'SOL/USDT:USDT', 'SOL-PERP', 'SOL' -> 'SOL'; the asset
    after the dex of a HIP-3 symbol: 'xyz:TSLA' -> 'TSLA'. One asset under venue-specific names gets one name:
    contract multipliers are dropped (Hyperliquid 'kPEPE', CEX '1000PEPEUSDT', '1MBABYDOGE', 'SHIB1000' -> 'PEPE',
    'BABYDOGE', 'SHIB'; analytics.funding_spread.normalize_asset) and ASSET_ALIASES renames ('PUMPFUN' -> 'PUMP').
    The Hyperliquid 'k' needs its lower case: an upper-case 'KPEPE' stays as is (KAVA, KSM are real tickers)."""
    raw = str(symbol or "").strip()
    raw = raw.split(":")[-1] if is_hip3(raw) else raw.split("/")[0].split(":")[0]
    raw = raw.split("-")[0] if "-" in raw else raw
    s = raw.upper()
    for q in _QUOTES:
        if s.endswith(q) and len(s) > len(q):
            raw, s = raw[: -len(q)], s[: -len(q)]
            break
    asset, mult = normalize_asset(raw, "hyperliquid")  # only a lower-case 'k' prefix: 'kPEPE' -> PEPE
    if mult == 1:
        asset = normalize_asset(s, "cex")[0]  # numeric multipliers: '1000PEPE', '1MBABYDOGE', 'SHIB1000'
    return ASSET_ALIASES.get(asset, asset)


def _tags(raw: object) -> list[str]:
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return []
    return [str(x) for x in v if isinstance(x, str)] if isinstance(v, list) else []


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


def iso_week(ts: float) -> str:
    """ISO week of a unix timestamp (UTC), e.g. '2025-W41'."""
    y, w, _ = datetime.fromtimestamp(ts, UTC).isocalendar()
    return f"{y}-W{w:02d}"


def _status(violated: int, checked: int, unknown: int) -> str:
    if violated:
        return VIOLATED
    if checked:
        return OK
    return UNKNOWN if unknown else NA


def buy_zone(hours: float, ban_hours: float = BUY_BAN_HOURS, cond_hours: float = BUY_COND_HOURS) -> str:
    """Rule 8 zone of a purchase ``hours`` before the delivery: ZONE_BAN (< ban_hours, also past the delivery),
    ZONE_COND (ban_hours..cond_hours, both inclusive) or ZONE_FREE (> cond_hours)."""
    return ZONE_BAN if hours < ban_hours else ZONE_COND if hours <= cond_hours else ZONE_FREE


def thesis_check(thesis: object, target: object) -> tuple[str, str]:
    """Rule 8 (a): (status, detail); a thesis (direction and reason, non-empty text) and a target price both needed."""
    has_thesis = isinstance(thesis, str) and bool(thesis.strip())
    t = _num(target)
    has_target = t is not None and t > 0
    if has_thesis and has_target:
        return OK, "thesis and target recorded"
    miss = [w for w, ok in (("thesis", has_thesis), ("target", has_target)) if not ok]
    return VIOLATED, "no " + " and no ".join(miss)


def wrong_side(side: object, entry: object, stop: object, target: object) -> str | None:
    """Rules 1 and 5 on a linear trade: a stop or target not on its side of the entry, as a detail; None when every
    given price is on its side, or the side ('long' | 'short') or entry is unknown. A long needs stop < entry < target,
    a short target < entry < stop (as analytics.trade_command's stop_wrong_side / target_wrong_side). A stop at the
    entry (break-even) gets a detail of its own: it says nothing about the risk at the opening."""
    sign = 1.0 if side == "long" else -1.0 if side == "short" else None
    e, s, t = _num(entry), _num(stop), _num(target)
    if sign is None or e is None:
        return None
    out = []
    if s is not None and sign * (e - s) <= 0:
        out.append(
            "stop at the entry (break-even): the risk at the opening is not recorded"
            if s == e
            else f"stop {'above' if sign > 0 else 'below'} the entry of a {side}"
        )
    if t is not None and sign * (t - e) <= 0:
        out.append("target at the entry" if t == e else f"target {'below' if sign > 0 else 'above'} the entry of a {side}")
    return "; ".join(out) or None


def owner_thesis(thesis: object, tags: Sequence[str]) -> object:
    """The journal row's thesis as rule 8 (a) sees it: on an 'import' row the importer's placeholder (text with
    IMPORT_THESIS_PLACEHOLDER) is no thesis (None); any other text, including one the owner wrote later, counts."""
    if "import" in tags and isinstance(thesis, str) and IMPORT_THESIS_PLACEHOLDER in thesis:
        return None
    return thesis


def conditions_status(*statuses: str) -> str:
    """Rule 8 in the 1-3 day zone: any check failed = violated, else any without data = unknown, else ok."""
    return VIOLATED if VIOLATED in statuses else UNKNOWN if UNKNOWN in statuses else OK


def breakeven_move(legs: Sequence[Mapping[str, Any]], spot: float) -> float | None:
    """Smallest relative move from ``spot`` (fraction of it) to a price where the option legs' payoff at expiry
    turns strictly positive: 0.0 when it already is at ``spot``, None when it never is."""
    opts = [dict(lg) for lg in legs if lg.get("kind") in ("call", "put") and (_num(lg.get("size")) or 0.0) > 0]
    if not opts or spot <= 0:
        return None
    if payoff_curve(opts, [spot])[0] > 0:
        return 0.0
    kinks = [0.0] + sorted({float(lg["strike"]) for lg in opts})
    values = payoff_curve(opts, kinks)
    bes = []
    for i in range(1, len(kinks)):
        v0, v1 = values[i - 1], values[i]
        if (v0 > 0) != (v1 > 0):
            bes.append(kinks[i - 1] + (0.0 - v0) * (kinks[i] - kinks[i - 1]) / (v1 - v0))
    slope = sum((1.0 if lg.get("side") == "long" else -1.0) * float(lg.get("size") or 0.0) for lg in opts if lg["kind"] == "call")
    last = values[-1]
    if (last > 0) != (slope > 0 or (slope == 0 and last > 0)):
        bes.append(kinks[-1] - last / slope)
    return min(abs(b - spot) for b in bes) / spot if bes else None


# ---------------------------------------------------------------- before a trade: an option structure


def pre_trade_option(
    legs: Sequence[Mapping[str, Any]],
    *,
    now_ts: float,
    expiry_ts: float | None,
    deposit_usd: float = DEPOSIT_USD,
    risk_pct: float = RISK_PCT,
    premium_pct: float = PREMIUM_PCT,
    spot: float | None = None,
    rv: float | None = None,
    thesis: str | None = None,
    target: float | None = None,
    ban_hours: float = BUY_BAN_HOURS,
    cond_hours: float = BUY_COND_HOURS,
    be_max_sigma: float = BE_MAX_SIGMA,
    iv_max_rv: float = IV_MAX_RV,
) -> list[dict[str, Any]]:
    """Rules 1 and 8 on a planned option structure (legs in the analytics.strategy format: kind 'call' | 'put',
    side 'long' | 'short', size, strike, entry_premium in USD per unit, optional iv as a decimal). One dict per
    check: {rule, key, status, value, limit, detail}; ``key`` is 'risk' (max loss at expiry, USD), 'premium' (net
    premium paid, USD) or 'days_to_expiry' (days from ``now_ts`` to ``expiry_ts``; limit = the never-buy floor in
    days; plus ``zone``). In the 1-3 day zone three more rows follow, and 'days_to_expiry' carries their combined
    status: 'thesis' (value: thesis and target recorded), 'breakeven_move' (value: move from ``spot`` to the nearest
    breakeven at expiry, limit: be_max_sigma x ``rv`` x sqrt(days/365), both fractions of spot) and 'iv_vs_rv'
    (value: the highest IV among the bought legs, limit: iv_max_rv x ``rv``; decimals). ``rv`` is the trailing
    realized vol (decimal, RV30). Rule 8 is about paying premium: a structure that nets a credit (a sale, an iron
    condor) gives ``na`` for its checks."""
    dep = _num(deposit_usd)
    dep = dep if dep is not None and dep > 0 else None
    opts = [lg for lg in legs if lg.get("kind") in ("call", "put") and (_num(lg.get("size")) or 0.0) > 0]
    bought = [lg for lg in opts if lg.get("side") == "long"]
    out: list[dict[str, Any]] = []

    budget = dep * risk_pct / 100.0 if dep else None
    if not opts:
        out.append({"rule": 1, "key": "risk", "status": NA, "value": None, "limit": budget, "detail": "no option legs"})
    else:
        ext = payoff_extremes(list(legs))
        if ext["max_loss"] is None:
            out.append(
                {
                    "rule": 1,
                    "key": "risk",
                    "status": VIOLATED,
                    "value": None,
                    "limit": budget,
                    "detail": "loss unbounded at expiry: needs a stop on the exchange or protective wings",
                }
            )
        else:
            loss = max(0.0, -ext["max_loss"])
            st = UNKNOWN if budget is None else OK if loss <= budget * (1 + _EPS) else VIOLATED
            out.append({"rule": 1, "key": "risk", "status": st, "value": loss, "limit": budget, "detail": "max loss at expiry"})

    limit = dep * premium_pct / 100.0 if dep else None
    prems = [_num(lg.get("entry_premium")) for lg in opts]
    debit = None
    if bought and all(p is not None for p in prems):
        debit = sum((1.0 if lg.get("side") == "long" else -1.0) * float(lg["size"]) * float(p) for lg, p in zip(opts, prems, strict=True))  # type: ignore[arg-type]
    floor = ban_hours / 24.0
    if not bought or (debit is not None and debit <= 0):
        why = "nothing bought" if not bought else "net premium received"
        out.append({"rule": 8, "key": "premium", "status": NA, "value": debit, "limit": limit, "detail": why})
        out.append({"rule": 8, "key": "days_to_expiry", "status": NA, "value": None, "limit": floor, "zone": None, "detail": why})
        return out
    if debit is None or limit is None:
        out.append({"rule": 8, "key": "premium", "status": UNKNOWN, "value": debit, "limit": limit, "detail": "premium or deposit unknown"})
    else:
        st = OK if debit <= limit * (1 + _EPS) else VIOLATED
        out.append({"rule": 8, "key": "premium", "status": st, "value": debit, "limit": limit, "detail": "net premium paid"})

    if _num(expiry_ts) is None:
        out.append(
            {"rule": 8, "key": "days_to_expiry", "status": UNKNOWN, "value": None, "limit": floor, "zone": None, "detail": "expiry unknown"}
        )
        return out
    hours = (float(expiry_ts) - float(now_ts)) / 3600.0  # type: ignore[arg-type]
    days = hours / 24.0
    zone = buy_zone(hours, ban_hours, cond_hours)
    row = {"rule": 8, "key": "days_to_expiry", "value": days, "limit": floor, "zone": zone}
    if zone == ZONE_BAN:
        out.append({**row, "status": VIOLATED, "detail": "under 24 h to expiry: never buy"})
        return out
    if zone == ZONE_FREE:
        out.append({**row, "status": OK, "detail": "over 3 days to expiry: the premium limit only"})
        return out

    th_st, th_why = thesis_check(thesis, target)
    a = {"rule": 8, "key": "thesis", "status": th_st, "value": th_st == OK, "limit": None, "detail": th_why}
    s, r = _num(spot), _num(rv)
    s = s if s is not None and s > 0 else None
    r = r if r is not None and r > 0 else None
    rv_why = "RV30: 30 daily closes, zero mean, x365 (same method as the forecast log's RV30 model)"
    if debit is None:  # a leg without a premium: the payoff would treat it as free and understate the move
        b = {"rule": 8, "key": "breakeven_move", "status": UNKNOWN, "value": None, "limit": None, "detail": "premium unknown"}
    elif s is None or r is None:
        b = {"rule": 8, "key": "breakeven_move", "status": UNKNOWN, "value": None, "limit": None, "detail": "spot or RV unknown"}
    else:
        move, cap = breakeven_move(opts, s), be_max_sigma * r * math.sqrt(days / 365.0)
        if move is None:
            b_st, b_why = VIOLATED, "no breakeven: the structure never profits at expiry"
        else:
            b_st = OK if move <= cap * (1 + _EPS) else VIOLATED
            b_why = f"move to the nearest breakeven vs {be_max_sigma:g} sigma at RV over the time left; {rv_why}"
        b = {"rule": 8, "key": "breakeven_move", "status": b_st, "value": move, "limit": cap, "detail": b_why}
    ivs = [_num(lg.get("iv")) for lg in bought]
    if r is None or not ivs or any(v is None or v <= 0 for v in ivs):
        c = {"rule": 8, "key": "iv_vs_rv", "status": UNKNOWN, "value": None, "limit": None, "detail": "option IV or RV unknown"}
    else:
        iv = max(v for v in ivs if v is not None)
        cap_iv = iv_max_rv * r
        c_st = OK if iv <= cap_iv * (1 + _EPS) else VIOLATED
        c = {
            "rule": 8,
            "key": "iv_vs_rv",
            "status": c_st,
            "value": iv,
            "limit": cap_iv,
            "detail": f"highest bought IV vs {iv_max_rv:g} x RV; {rv_why}",
        }
    st = conditions_status(a["status"], b["status"], c["status"])
    out.append({**row, "status": st, "detail": "1-3 days to expiry: only with all three checks below"})
    out.extend((a, b, c))
    return out


# ---------------------------------------------------------------- the journal: per trade, then by ISO week


def _normalize(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i, t in enumerate(rows):
        status = t.get("status")
        opened = _num(t.get("opened_ts"))
        if status not in ("open", "closed") or opened is None:
            continue
        closed = _num(t.get("closed_ts")) if status == "closed" else None
        if status == "closed" and closed is None:
            closed = opened
        tags = _tags(t.get("tags"))
        symbol = str(t.get("symbol") or "")
        exp = option_expiry_ts(symbol)
        if exp is None and "option" in tags:  # a planned purchase (analytics.check_command) gives the delivery itself
            exp = _num(t.get("expiry_ts"))
        is_opt = exp is not None or "option" in tags
        size, entry = _num(t.get("size")), _num(t.get("entry"))
        coins = not is_opt and not any(g.startswith("inverse") for g in tags)  # Bybit inverse: size in USD contracts
        out.append(
            {
                "i": i,
                "id": t.get("id"),
                "symbol": symbol,
                "opened": opened,
                "closed": closed,
                "open_known": status == "open" or (closed is not None and closed > opened),
                "side": t.get("side"),
                "base": "" if is_opt else base_asset(symbol),
                "hip3": is_hip3(symbol),
                "option": is_opt,
                "expiry": exp,
                "size": size,
                "entry": entry,
                "notional": abs(size) * entry if coins and size is not None and entry is not None and entry > 0 else None,
                "notional_upper": "import" in tags and ("binance" in tags or "hyperliquid" in tags),  # size = all opened
                "imported": "import" in tags,  # a venue import: no thesis, entry = average of the opening fills
                "stop": _num(t.get("stop")),
                "target": _num(t.get("target")),
                "thesis": owner_thesis(t.get("thesis"), tags),
                "pnl": _num(t.get("pnl")) if status == "closed" else None,
                "stop_moves": t.get("stop_moves"),
            }
        )
    return out


def stop_move_status(side: object, old_stop: object, new_stop: object) -> str:
    """Rule 7, "do not move the stop away", on one recorded move of a linear trade: ``violated`` when it adds risk (a
    long's stop lowered, a short's raised), any loosening, even of a stop already past the entry in profit (the rule
    as the owner worded it; no exception for a profit lock given back), ``ok`` for a tightening or the same price,
    ``unknown`` without a side or with a stop that is not a positive finite number (old_stop None: no stop was
    recorded before the move, so whether the stop on the exchange went farther cannot be told). Knows no entry: the
    first move of a trade is judged by stop_move_statuses."""
    sign = 1.0 if side == "long" else -1.0 if side == "short" else None
    o, n = _num(old_stop), _num(new_stop)
    if sign is None or o is None or n is None or o <= 0 or n <= 0:
        return UNKNOWN
    return VIOLATED if sign * (o - n) > 0 else OK


def stop_move_statuses(side: object, moves: Sequence[Mapping[str, Any]], entry: object) -> list[str]:
    """stop_move_status of each recorded move of a trade, ``moves`` in recording order (journal_stop_moves.id,
    voided ones left out). The first move starts from the journal's stop: when that stop is not on the loss side of
    the entry (a long's at or above it, a short's at or below it: rule 1's wrong_side, a mistyped stop or one already
    moved on the exchange) or the entry is not a positive number, the first move is ``unknown``, never a proven
    violation. Later moves start from a stop the owner recorded and are judged as they are (a stop past the entry is
    a profit lock then)."""
    st = [stop_move_status(side, m.get("old_stop"), m.get("new_stop")) for m in moves]
    if st and st[0] != UNKNOWN:
        sign = 1.0 if side == "long" else -1.0
        e, o = _num(entry), _num(moves[0].get("old_stop"))
        if e is None or e <= 0 or o is None or sign * (e - o) <= 0:
            st[0] = UNKNOWN
    return st


def stop_moves_status(side: object, moves: object, *, entry: object = None, option: bool = False) -> tuple[str, int]:
    """Rule 7's stop half on a journal row: (status, how many recorded moves added risk). ``moves`` = the row's
    recorded stop moves in recording order (mappings with old_stop and new_stop; None or not a list = none recorded),
    ``entry`` the row's entry (needed to judge the first move, stop_move_statuses). ``na`` for an option or a row
    without a side; ``unknown`` with no recorded move (never ``ok``: an unrecorded move is invisible); ``violated``
    when any move added risk; else ``unknown`` when any move cannot be judged, else ``ok`` (every recorded move
    tightened: no pass on moves that were never recorded)."""
    if option or side not in ("long", "short"):
        return NA, 0
    ms = [m for m in moves if isinstance(m, Mapping)] if isinstance(moves, list) else []
    if not ms:
        return UNKNOWN, 0
    st = stop_move_statuses(side, ms, entry)
    away = st.count(VIOLATED)
    return (VIOLATED if away else UNKNOWN if UNKNOWN in st else OK), away


def day_stops(
    rows: Iterable[Mapping[str, Any]],
    *,
    deposit_usd: float = DEPOSIT_USD,
    day_loss_pct: float = DAY_LOSS_PCT,
    streak: int = DAY_LOSING_STREAK,
) -> dict[str, dict[str, Any]]:
    """Rule 4: {UTC day: {ts, reason}} for the days the stop was hit: the close (unix s) after which the day had
    ``streak`` losing trades in a row (closing order) or a realized P&L <= -day_loss_pct % of the deposit;
    reason 'streak' | 'day_loss' | 'both'."""
    return _day_stops(_normalize(rows), deposit_usd * day_loss_pct / 100.0, streak)


def _day_stops(xs: list[dict[str, Any]], day_loss: float, streak: int) -> dict[str, dict[str, Any]]:
    closed = sorted((x for x in xs if x["closed"] is not None and x["pnl"] is not None), key=lambda x: (x["closed"], x["i"]))
    stops: dict[str, dict[str, Any]] = {}
    run: dict[str, tuple[int, float]] = {}
    for x in closed:
        day = utc_day(x["closed"])
        if day in stops:
            continue
        n, cum = run.get(day, (0, 0.0))
        n = n + 1 if x["pnl"] < 0 else 0
        cum += x["pnl"]
        run[day] = (n, cum)
        hit_streak, hit_loss = n >= streak, cum <= -day_loss + _EPS
        if hit_streak or hit_loss:
            stops[day] = {"ts": x["closed"], "reason": "both" if hit_streak and hit_loss else "streak" if hit_streak else "day_loss"}
    return stops


def pauses(
    rows: Iterable[Mapping[str, Any]],
    *,
    deposit_usd: float = DEPOSIT_USD,
    big_loss_pct: float = BIG_LOSS_PCT,
    pause_hours: float = PAUSE_HOURS,
) -> dict[str, dict[str, Any]]:
    """Rule 4, the 48 h pause: {UTC day: {pnl, start, end}} for the big-loss days, those whose realized P&L (the sum
    over every trade closed that day, USD) is <= -big_loss_pct % of the deposit; the pause runs from the end of the day
    (``start``, 00:00 UTC next day, unix s) to ``end`` = start + pause_hours, end excluded. The threshold is an
    assumption (the rule names none): rule 4's own -2 % by default."""
    return _pauses(_normalize(rows), deposit_usd * big_loss_pct / 100.0, pause_hours * 3600.0)


def _pauses(xs: list[dict[str, Any]], big_loss: float, pause_s: float) -> dict[str, dict[str, Any]]:
    closed = sorted((x for x in xs if x["closed"] is not None and x["pnl"] is not None), key=lambda x: (x["closed"], x["i"]))
    days: dict[str, list[float]] = {}  # day -> [realized P&L, start of the next UTC day]
    for x in closed:
        d = days.setdefault(utc_day(x["closed"]), [0.0, (math.floor(x["closed"] / DAY_S) + 1) * DAY_S])
        d[0] += x["pnl"]
    return {day: {"pnl": p, "start": s, "end": s + pause_s} for day, (p, s) in sorted(days.items()) if p <= -big_loss + _EPS}


def in_pause(ps: Mapping[str, Mapping[str, Any]], ts: float) -> dict[str, Any] | None:
    """The pause of ``pauses`` holding ``ts`` (start <= ts < end) as {day, pnl, start, end}; of overlapping ones (big
    losses on days in a row) the one that ends last; None outside every pause."""
    hit = [{"day": day, **p} for day, p in ps.items() if p["start"] <= ts < p["end"]]
    return max(hit, key=lambda p: (p["end"], p["day"])) if hit else None


def trade_checks(
    rows: Iterable[Mapping[str, Any]],
    *,
    now_ts: float,
    deposit_usd: float = DEPOSIT_USD,
    risk_pct: float = RISK_PCT,
    max_alt_longs: int = MAX_ALT_LONGS,
    alt_notional_deposits: float = ALT_NOTIONAL_DEPOSITS,
    day_loss_pct: float = DAY_LOSS_PCT,
    streak: int = DAY_LOSING_STREAK,
    min_rr: float = MIN_RR,
    premium_pct: float = PREMIUM_PCT,
    ban_hours: float = BUY_BAN_HOURS,
    cond_hours: float = BUY_COND_HOURS,
    big_loss_pct: float = BIG_LOSS_PCT,
    pause_hours: float = PAUSE_HOURS,
) -> list[dict[str, Any]]:
    """Each open or closed journal row (pass the owner's real trades: no airdrop, no *-paper rows) with the status of
    rules 1, 2, 3 (its alt-notional half only), 4, 5 and 8: {id, week, opened_ts, pnl, rules: {n: status}, approx:
    rule 4 judged on the close time, alt_longs: distinct alt longs open right after this one opened (rule 2, or None),
    notional: size x entry of this row (USD, None for an option or without the data), alt_notional: the known notional
    of the alt positions open right after this one opened, itself included (rule 3, or None without a real opening
    time; the upper bound when nothing is unknown), alt_notional_exact: its part without Binance / Hyperliquid
    imports (the lower bound), alt_notional_upper: how many of them are such imports, alt_notional_unknown: how many
    have no notional, alt_maybe_open: rows without an opening time closed at or after it, buy_zone, buy_conditions,
    late_buy, big_premium, wrong_side: a stop or target not on its side of the entry (see wrong_side; rules 1 and 5
    are then ``unknown``), else None, pause: the 48 h pause the opening fell in (in_pause: {day, pnl, start, end}),
    else None}. Rule 4 is violated by an opening after the day stop of its day or inside a pause.
    For a bought option: ``buy_zone`` is the rule 8 zone of the opening (None without a real
    opening time or expiry), ``buy_conditions`` the three checks in the 1-3 day zone ({thesis, breakeven_move,
    iv_vs_rv}: statuses; the journal has no spot or IV at the opening, so the last two are ``unknown``), ``late_buy``
    True when the timing broke the rule (under 24 h, or 1-3 days with a check failed), None when it cannot tell.
    ``week`` is the ISO week (UTC) of the opening; open trades count up to ``now_ts``. A row tagged 'option' whose
    symbol carries no date may give its delivery as ``expiry_ts`` (unix s): a planned purchase checked from Telegram
    (/check, analytics.check_command); journal rows have no such column, so their checks do not change.
    Rules 6 and 7, apart from ``rules`` (not in RULES, so they move no trade between compliance classes):
    ``alt_long_thesis`` (rule 6: None unless the row is an alt long, else whether a thesis is recorded; a warning,
    never a pass or a violation), ``imported`` (an 'import' row), ``averaging`` (rule 7, its averaging half: a status,
    see _averaging_at_open), ``averaging_into`` (ids of the open rows it averaged into, oldest first), ``stop_moved``
    (rule 7, its stop half: stop_moves_status on the row's ``stop_moves``, the moves recorded by /movestop; a row
    without that key has none recorded, ``unknown``) and ``stop_moves_away`` (how many of them added risk)."""
    xs = _normalize(rows)
    risk_cap = deposit_usd * risk_pct / 100.0
    prem_cap = deposit_usd * premium_pct / 100.0
    stops = _day_stops(xs, deposit_usd * day_loss_pct / 100.0, streak)
    pz = _pauses(xs, deposit_usd * big_loss_pct / 100.0, pause_hours * 3600.0)
    alt_n = _alt_long_counts(xs, now_ts)
    notional_cap = deposit_usd * alt_notional_deposits
    alt_usd = _alt_notionals(xs, now_ts)
    avg = _averaging_at_open(xs, now_ts)
    out = []
    for x in xs:
        r: dict[int, str] = {}
        long_opt = x["option"] and x["side"] == "long"
        premium = x["size"] * x["entry"] if long_opt and x["size"] is not None and x["entry"] is not None else None
        side_why = None if x["option"] else wrong_side(x["side"], x["entry"], x["stop"], x["target"])
        th = x["thesis"]
        alt_thesis = isinstance(th, str) and bool(th.strip()) if _is_alt(x) and x["side"] == "long" else None
        # rule 1: a bought option risks its premium; anything else needs a recorded stop on the loss side
        risk = _risk(x)
        r[1] = UNKNOWN if risk is None else OK if risk <= risk_cap * (1 + _EPS) else VIOLATED
        # rule 2
        if x["option"] or x["side"] != "long" or x["base"] in MAJORS or not x["base"]:
            r[2] = NA
        elif x["hip3"] or x["i"] not in alt_n:
            r[2] = UNKNOWN
        else:
            r[2] = VIOLATED if alt_n[x["i"]][1] else OK
        # rule 3, the alt-notional half only: violated by a lower bound over the cap, ok by an upper bound within it
        open_usd, exact_usd, n_upper, n_no_usd, n_maybe = alt_usd.get(x["i"], (None, None, 0, 0, 0))
        own_exact = None if x["notional_upper"] else x["notional"]
        over = notional_cap * (1 + _EPS)
        if x["option"] or not x["base"] or x["base"] in MAJORS:
            r[3] = NA
        elif not _is_alt(x):  # HIP-3 (stocks, gold: left out of the sum) or no side
            r[3] = UNKNOWN
        elif (own_exact or 0.0) > over or (exact_usd or 0.0) > over:
            r[3] = VIOLATED
        else:
            r[3] = UNKNOWN if open_usd is None or n_no_usd or n_maybe or open_usd > over else OK
        # rule 4: after the day stop of the opening's day, or inside a 48 h pause after a big-loss day
        stop = stops.get(utc_day(x["opened"]))
        pause = in_pause(pz, x["opened"])
        r[4] = VIOLATED if (stop is not None and x["opened"] > stop["ts"]) or pause is not None else OK
        # rule 5: a stop or target on the wrong side of the entry gives no R:R
        if x["option"]:
            r[5] = NA
        elif None in (x["stop"], x["target"], x["entry"]) or x["entry"] == x["stop"] or side_why is not None:
            r[5] = UNKNOWN
        else:
            r[5] = OK if abs(x["target"] - x["entry"]) / abs(x["entry"] - x["stop"]) >= min_rr - _EPS else VIOLATED
        # rule 8
        late = big = zone = conds = None
        if long_opt:
            big = None if premium is None else premium > prem_cap * (1 + _EPS)
            if x["expiry"] is not None and x["open_known"]:
                zone = buy_zone((x["expiry"] - x["opened"]) / 3600.0, ban_hours, cond_hours)
            if zone == ZONE_COND:
                conds = {"thesis": thesis_check(x["thesis"], x["target"])[0], "breakeven_move": UNKNOWN, "iv_vs_rv": UNKNOWN}
                cst = conditions_status(*conds.values())
                late = True if cst == VIOLATED else None if cst == UNKNOWN else False
            elif zone is not None:
                late = zone == ZONE_BAN
            r[8] = VIOLATED if late or big else UNKNOWN if late is None or big is None else OK
        else:
            r[8] = NA
        moved, n_away = stop_moves_status(x["side"], x["stop_moves"], entry=x["entry"], option=x["option"])
        out.append(
            {
                "id": x["id"],
                "week": iso_week(x["opened"]),
                "opened_ts": x["opened"],
                "pnl": x["pnl"],
                "rules": r,
                "approx": r[4] == VIOLATED and not x["open_known"],
                "alt_longs": alt_n[x["i"]][0] if x["i"] in alt_n else None,
                "notional": x["notional"],
                "alt_notional": open_usd,
                "alt_notional_exact": exact_usd,
                "alt_notional_upper": n_upper,
                "alt_notional_unknown": n_no_usd,
                "alt_maybe_open": n_maybe,
                "buy_zone": zone,
                "buy_conditions": conds,
                "late_buy": late,
                "big_premium": big,
                "wrong_side": side_why,
                "pause": pause,
                "alt_long_thesis": alt_thesis,
                "imported": x["imported"],
                "averaging": avg[x["i"]][0],
                "averaging_into": avg[x["i"]][1],
                "stop_moved": moved,
                "stop_moves_away": n_away,
            }
        )
    return out


def _averaging_at_open(xs: list[dict[str, Any]], now_ts: float) -> dict[int, tuple[str, list[Any]]]:
    """Rule 7, its averaging half, on the journal: {row index: (status, ids of the rows it averaged into)}. A linear row
    (not an option, with a side) is compared with the other rows of the same asset (base_asset; HIP-3 apart) and side
    that were open when it opened: opened strictly before it and closed after that moment (an open one held up to
    ``now_ts``, inclusive). Such a row whose entry the new entry is worse for (a long: lower; a short: higher) is a
    losing position the trade averaged into, ``violated``; at or better than every such entry, ``ok`` (this half only).
    No violation on missing data, ``unknown`` instead: a row without a real opening time (Bybit closed P&L: its
    opening is somewhere before its close) is unknown against any row of the asset and side not opened after its close,
    and as another row it may have been open whenever it closed after the opening; an entry that is not the price at
    the opening (an 'import' row: the average of its opening fills, later ones included), a missing entry, or a row
    opened in the same second (the order cannot be told). ``na``: an option, no side, or nothing of that asset and side
    open then. Uses only what was known at the opening (which rows were open, at what price), no later price."""
    groups: dict[tuple[str, bool, str], list[dict[str, Any]]] = {}
    for x in xs:
        if not x["option"] and x["base"] and x["side"] in ("long", "short"):
            groups.setdefault((x["base"], x["hip3"], x["side"]), []).append(x)
    out: dict[int, tuple[str, list[Any]]] = {x["i"]: (NA, []) for x in xs}
    for g in groups.values():
        g = sorted(g, key=lambda x: (x["opened"], x["i"]))
        for x in g:
            sign = 1.0 if x["side"] == "long" else -1.0
            new = x["entry"] if x["entry"] is not None and x["entry"] > 0 else None
            worse: list[Any] = []
            n_unknown = n_better = 0
            for y in g:
                if y is x:
                    continue
                if not x["open_known"]:  # opened at some time before its close: any row not opened after it may overlap
                    if not (y["open_known"] and y["opened"] >= x["closed"]):
                        n_unknown += 1
                    continue
                t = x["opened"]
                if not y["open_known"]:  # opened at some time before its close: maybe open at t
                    n_unknown += 1 if y["closed"] > t else 0
                    continue
                held = y["closed"] > t if y["closed"] is not None else t <= max(float(now_ts), y["opened"])
                if y["opened"] > t or not held:
                    continue
                e = y["entry"] if y["entry"] is not None and y["entry"] > 0 else None
                if y["opened"] == t or x["imported"] or y["imported"] or e is None or new is None:
                    n_unknown += 1
                elif sign * (e - new) > 0:
                    worse.append(y["id"])
                else:
                    n_better += 1
            st = VIOLATED if worse else UNKNOWN if n_unknown else OK if n_better else NA
            out[x["i"]] = (st, worse)
    return out


def _risk(x: Mapping[str, Any]) -> float | None:
    """Rule 1 risk (USD) of a normalized row: the premium of a bought option, size x |entry - stop| of anything else
    with a recorded stop on the loss side; None when the row cannot tell (no stop, a stop at or past the entry, a sold
    option)."""
    if x["option"] and x["side"] == "long":
        return x["size"] * x["entry"] if x["size"] is not None and x["entry"] is not None else None
    if x["option"] or None in (x["stop"], x["size"], x["entry"]):
        return None
    if wrong_side(x["side"], x["entry"], x["stop"], None) is not None:
        return None
    return x["size"] * abs(x["entry"] - x["stop"])


def open_risk(
    rows: Iterable[Mapping[str, Any]],
    *,
    deposit_usd: float = DEPOSIT_USD,
    open_risk_pct: float = OPEN_RISK_PCT,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Rule 2, first half: the total risk of the trades open now (status 'open'; pass the owner's real trades) <=
    open_risk_pct % of the deposit. {status, total: USD over the open trades whose rule 1 risk is known, limit,
    n_open, n_unknown: open trades without a stop on the loss side (or a sold option), expired: [{id, symbol}]}.
    ``violated`` once the known part alone is over the limit, else ``unknown`` while any open risk is unknown, else
    ``ok``; ``na`` with nothing open. The risk is to the recorded stop: a stop moved since, slippage or a gap are not
    seen. With ``now_ts`` (unix s) an option still 'open' in the journal whose delivery (option_expiry_ts, 08:00 UTC)
    is before ``now_ts`` carries no risk any more: it is left out of total, n_open and n_unknown and listed in
    ``expired`` (the journal row is stale and should be closed); without ``now_ts`` nothing is treated as expired and
    ``expired`` is empty. An option whose delivery cannot be read stays in, as before."""
    xs, expired = [], []
    for x in _normalize(rows):
        if x["closed"] is not None:
            continue
        if now_ts is not None and x["option"] and x["expiry"] is not None and x["expiry"] < now_ts:
            expired.append({"id": x["id"], "symbol": x["symbol"]})
        else:
            xs.append(x)
    risks = [_risk(x) for x in xs]
    total = sum(v for v in risks if v is not None)
    limit = deposit_usd * open_risk_pct / 100.0
    n_unknown = sum(1 for v in risks if v is None)
    if not xs:
        st = NA
    elif total > limit * (1 + _EPS):
        st = VIOLATED
    else:
        st = UNKNOWN if n_unknown else OK
    return {"status": st, "total": total, "limit": limit, "n_open": len(xs), "n_unknown": n_unknown, "expired": expired}


def _alt_long_counts(xs: list[dict[str, Any]], now_ts: float, cap: int = MAX_ALT_LONGS) -> dict[int, tuple[int, bool]]:
    """Rule 2 sweep over alt longs with a real opening time: {row index: (distinct alt longs open right after it
    opened, it opened a new alt beyond ``cap``)}. A second row of an alt already open adds no new long. A closed trade
    is held until its close (exclusive), an open one up to ``now_ts`` inclusive, so a trade opened at ``now_ts`` (a
    /trade from Telegram) still sees the open ones."""
    alts = sorted(
        (
            x
            for x in xs
            if not x["option"] and x["side"] == "long" and x["base"] and x["base"] not in MAJORS and x["open_known"] and not x["hip3"]
        ),
        key=lambda x: (x["opened"], x["i"]),
    )
    active: list[tuple[float, str, bool]] = []
    out: dict[int, tuple[int, bool]] = {}
    for x in alts:
        t = x["opened"]
        active = [(end, b, still) for end, b, still in active if end > t or (still and end >= t)]
        held = {b for _, b, _ in active}
        new = x["base"] not in held
        n = len(held) + (1 if new else 0)
        out[x["i"]] = (n, new and n > cap)
        still_open = x["closed"] is None
        active.append((max(float(now_ts), t) if still_open else x["closed"], x["base"], still_open))
    return out


def _is_alt(x: Mapping[str, Any]) -> bool:
    """Rule 3: a non-option position in an alt (any base asset but BTC and ETH; HIP-3 left out), long or short."""
    return not x["option"] and bool(x["base"]) and x["base"] not in MAJORS and not x["hip3"] and x["side"] in ("long", "short")


def _alt_notionals(xs: list[dict[str, Any]], now_ts: float) -> dict[int, tuple[float, float, int, int, int]]:
    """Rule 3 sweep over alt positions with a real opening time: {row index: (known notional of the alt positions open
    right after it opened, itself included, USD; its part without upper-bound imports; how many upper-bound imports;
    how many have no notional; alt rows without an opening time closed at or after it)}. Held as in _alt_long_counts."""
    alts = sorted((x for x in xs if _is_alt(x) and x["open_known"]), key=lambda x: (x["opened"], x["i"]))
    untimed = [x["closed"] for x in xs if _is_alt(x) and not x["open_known"]]
    active: list[tuple[float, float | None, bool, bool]] = []
    out: dict[int, tuple[float, float, int, int, int]] = {}
    for x in alts:
        t = x["opened"]
        active = [a for a in active if a[0] > t or (a[3] and a[0] >= t)]
        still_open = x["closed"] is None
        active.append((max(float(now_ts), t) if still_open else x["closed"], x["notional"], x["notional_upper"], still_open))
        known = [(n, up) for _, n, up, _ in active if n is not None]
        out[x["i"]] = (
            sum(n for n, _ in known),
            sum(n for n, up in known if not up),
            sum(1 for _, up in known if up),
            len(active) - len(known),
            sum(1 for c in untimed if c >= t),
        )
    return out


def weekly_violations(rows: Iterable[Mapping[str, Any]], *, now_ts: float, **params: Any) -> list[dict[str, Any]]:
    """Rule violations by ISO week of the opening (UTC), newest first: {week, n_trades, rules: {n: {status, violated,
    checked, unknown}}, days_stopped, big_loss_days, paused, approx, max_alt_longs, late_buys, buys_under_24h,
    buys_cond_failed, big_premiums, n_violating, pnl_violating, n_violating_approx, pnl_violating_approx}. Rule 8:
    ``late_buys`` = ``buys_under_24h`` (never buy) + ``buys_cond_failed`` (1-3 days with a check failed). Rule 4:
    ``big_loss_days`` = big-loss days of the week (pauses, by the week of the day itself), ``paused`` = trades with a
    real opening time opened inside a 48 h pause (those without one are in ``approx``).
    ``checked`` = trades the rule applies to with enough data, ``unknown`` = applies but the data cannot tell; for
    rule 3 both are about its alt-notional half only (the liquidation distance is never checked). Exact and approximate are kept apart: rule 4's ``violated`` / ``checked`` leave out the flags judged on the close
    time (``approx`` counts those); ``n_violating`` / ``pnl_violating`` are the trades with at least one exact
    violation and their closed P&L, ``n_violating_approx`` / ``pnl_violating_approx`` the trades whose only
    violation is an approximate rule 4 (P&L sums are None when no such trade has a P&L).
    Rules 6 and 7 apart, in no count above (n_violating keeps its meaning): ``r6_alt_longs`` = alt longs opened in the
    week, ``r6_no_thesis`` = those without a recorded thesis (a warning, not a violation), ``r6_no_thesis_import`` = of
    those, venue imports (they never carry one); ``r7_averaging`` = {status, violated, checked, unknown} of rule 7's
    averaging half (trade_checks' ``averaging``), ``pnl_averaging`` = the closed P&L of the trades that averaged (None
    when none has one); ``r7_stop`` = the same counts of rule 7's stop half (trade_checks' ``stop_moved``: a trade
    without a recorded move is unknown), ``pnl_stop_moved`` = the closed P&L of the trades whose stop was moved away
    (None when none has one). A move counts in the week of its trade's opening, not of the move.
    ``params`` are trade_checks' thresholds (deposit_usd, risk_pct, ...)."""
    rows = list(rows)
    checks = trade_checks(rows, now_ts=now_ts, **params)
    dep = float(params.get("deposit_usd", DEPOSIT_USD))
    stops = day_stops(
        rows, deposit_usd=dep, day_loss_pct=params.get("day_loss_pct", DAY_LOSS_PCT), streak=params.get("streak", DAY_LOSING_STREAK)
    )
    pz = pauses(
        rows, deposit_usd=dep, big_loss_pct=params.get("big_loss_pct", BIG_LOSS_PCT), pause_hours=params.get("pause_hours", PAUSE_HOURS)
    )
    big_weeks = [iso_week(p["start"] - DAY_S) for p in pz.values()]  # the week of the big-loss day itself
    weeks: dict[str, list[dict[str, Any]]] = {}
    for c in checks:
        weeks.setdefault(c["week"], []).append(c)
    for s in stops.values():  # a stop hit by a trade opened the week before still shows in its own week
        weeks.setdefault(iso_week(s["ts"]), [])
    for wk in big_weeks:
        weeks.setdefault(wk, [])
    out = []
    for wk in sorted(weeks, reverse=True):
        cs = weeks[wk]
        rules = {}
        for n in RULES:
            st = [c["rules"][n] for c in cs if not (n == 4 and c["approx"])]  # rule 4 on the close time: apart
            v, k, u = st.count(VIOLATED), st.count(OK) + st.count(VIOLATED), st.count(UNKNOWN)
            rules[n] = {"status": _status(v, k, u), "violated": v, "checked": k, "unknown": u}
        bad = [c for c in cs if _exact_violation(c)]
        bad_approx = [c for c in cs if c["approx"] and not _exact_violation(c)]
        pnls = [c["pnl"] for c in bad if c["pnl"] is not None]
        pnls_approx = [c["pnl"] for c in bad_approx if c["pnl"] is not None]
        alts = [c["alt_longs"] for c in cs if c["alt_longs"] is not None]
        r6 = [c for c in cs if c["alt_long_thesis"] is not None]
        r6_no = [c for c in r6 if not c["alt_long_thesis"]]
        avg = [c["averaging"] for c in cs]
        v7, u7 = avg.count(VIOLATED), avg.count(UNKNOWN)
        pnls7 = [c["pnl"] for c in cs if c["averaging"] == VIOLATED and c["pnl"] is not None]
        sm = [c["stop_moved"] for c in cs]
        vs, ks = sm.count(VIOLATED), sm.count(VIOLATED) + sm.count(OK)
        pnls_s = [c["pnl"] for c in cs if c["stop_moved"] == VIOLATED and c["pnl"] is not None]
        out.append(
            {
                "week": wk,
                "n_trades": len(cs),
                "rules": rules,
                "days_stopped": sum(1 for s in stops.values() if iso_week(s["ts"]) == wk),
                "big_loss_days": big_weeks.count(wk),
                "paused": sum(1 for c in cs if c["pause"] is not None and not c["approx"]),
                "approx": sum(1 for c in cs if c["approx"]),
                "max_alt_longs": max(alts) if alts else None,
                "late_buys": sum(1 for c in cs if c["late_buy"]),
                "buys_under_24h": sum(1 for c in cs if c["buy_zone"] == ZONE_BAN),
                "buys_cond_failed": sum(1 for c in cs if c["buy_zone"] == ZONE_COND and c["late_buy"]),
                "big_premiums": sum(1 for c in cs if c["big_premium"]),
                "n_violating": len(bad),
                "pnl_violating": sum(pnls) if pnls else None,
                "n_violating_approx": len(bad_approx),
                "pnl_violating_approx": sum(pnls_approx) if pnls_approx else None,
                "r6_alt_longs": len(r6),
                "r6_no_thesis": len(r6_no),
                "r6_no_thesis_import": sum(1 for c in r6_no if c["imported"]),
                "r7_averaging": {
                    "status": _status(v7, v7 + avg.count(OK), u7),
                    "violated": v7,
                    "checked": v7 + avg.count(OK),
                    "unknown": u7,
                },
                "pnl_averaging": sum(pnls7) if pnls7 else None,
                "r7_stop": {"status": _status(vs, ks, sm.count(UNKNOWN)), "violated": vs, "checked": ks, "unknown": sm.count(UNKNOWN)},
                "pnl_stop_moved": sum(pnls_s) if pnls_s else None,
            }
        )
    return out


def _exact_violation(c: Mapping[str, Any]) -> bool:
    """A trade_checks row breaks a rule for sure: any violation but a rule 4 judged on the close time."""
    return any(st == VIOLATED and not (n == 4 and c["approx"]) for n, st in c["rules"].items())


def compliance_summary(
    rows: Iterable[Mapping[str, Any]], *, now_ts: float, min_checked: int = MIN_CHECKED, **params: Any
) -> dict[str, Any]:
    """The share of trades "by the rules" over the whole journal (pass the owner's real trades, as to
    weekly_violations). Each trade_checks row falls in exactly one class: ``violated`` (at least one exact violation),
    ``approx`` (its only violation is rule 4 judged on the close time), ``unknown`` (no violation, but a rule that
    applies cannot be told: no stop, no target, no opening time; unknown is not compliant) or ``ok`` (every rule that
    applies was checked and held). Rule 3 is only half checked (alt notional, not the liquidation distance), so it
    counts only when violated: its ``ok`` or ``unknown`` never moves a trade between classes. Rules 6 and 7 are not
    counted at all (trade_checks keeps them out of ``rules``): the share keeps its meaning. {n_trades, n_checked = n_ok + n_violated, n_ok, n_violated, n_unknown, n_approx,
    share_ok = n_ok / n_checked (None with nothing checked), enough: n_checked >= min_checked}. A rule-compliance
    count, not a measure of edge. ``params`` are trade_checks' thresholds (deposit_usd, risk_pct, ...)."""
    n_ok = n_bad = n_unknown = n_approx = 0
    checks = trade_checks(rows, now_ts=now_ts, **params)
    for c in checks:
        if _exact_violation(c):
            n_bad += 1
        elif c["approx"]:
            n_approx += 1
        elif any(st == UNKNOWN for n, st in c["rules"].items() if n != 3):  # rule 3: half checked, counts only violated
            n_unknown += 1
        else:
            n_ok += 1
    n_checked = n_ok + n_bad
    return {
        "n_trades": len(checks),
        "n_checked": n_checked,
        "n_ok": n_ok,
        "n_violated": n_bad,
        "n_unknown": n_unknown,
        "n_approx": n_approx,
        "share_ok": n_ok / n_checked if n_checked else None,
        "enough": n_checked >= min_checked,
    }


# ---------------------------------------------------------------- before a trade: rules 3 (liquidation), 6 and 7 (pre-trade replies only)


def liquidation_check(
    side: object, entry: object, stop: object, liq: object, *, option: bool = False, ratio: float = LIQ_STOP_RATIO
) -> dict[str, Any]:
    """Rule 3, its liquidation half, on a planned linear trade: the liquidation price ``liq`` (USD, as the venue shows
    it for the position; the owner types it, nothing is stored) at least ``ratio`` x as far from the entry as the
    stop: |entry - liq| >= ratio x |entry - stop|, exactly ratio x passes (float noise of the typed decimals is
    tolerated, as rule 5's R:R). {status, multiple: |entry - liq| / |entry - stop| (None unless judged), liq, why:
    None | 'option' | 'no_liq' | 'no_stop' | 'bad_input'}. ``na`` for an option (no liquidation of a bought one);
    ``unknown`` without a liquidation price (never ``ok``), without a stop, or with a side, entry, stop or liq that is
    missing, not a positive finite number or on the wrong side of the entry (a long's stop and liquidation below it, a
    short's above: analytics.trade_command / check_command refuse those before this). One half: a pass is no pass
    on rule 3 (rule3_pretrade_status)."""
    out: dict[str, Any] = {"status": UNKNOWN, "multiple": None, "liq": None, "why": None}
    if option:
        return {**out, "status": NA, "why": "option"}
    sign = 1.0 if side == "long" else -1.0 if side == "short" else None
    e, s, lq = (v if v is not None and v > 0 else None for v in (_num(entry), _num(stop), _num(liq)))
    out["liq"] = lq
    if liq is None:
        return {**out, "why": "no_liq"}
    if sign is None or e is None or lq is None or sign * (e - lq) <= 0:
        return {**out, "why": "bad_input"}
    if stop is None:
        return {**out, "why": "no_stop"}
    if s is None or sign * (e - s) <= 0:
        return {**out, "why": "bad_input"}
    m = abs(e - lq) / abs(e - s)
    return {**out, "status": OK if m >= ratio - _EPS else VIOLATED, "multiple": m}


def rule3_pretrade_status(notional: str, liquidation: str) -> str:
    """Rule 3 before a trade from its two halves (statuses): the alt-notional one (trade_checks' rules[3], ``na`` for
    BTC, ETH and options) and liquidation_check's. Violated when either is; ``ok`` only when both pass or do not
    apply and at least one passes (so a liquidation pass never makes it ``ok`` while the notional half is violated or
    unknown, nor without a liquidation price); ``na`` when neither applies; else ``unknown``."""
    pair = (notional, liquidation)
    if VIOLATED in pair:
        return VIOLATED
    if pair == (NA, NA):
        return NA
    return OK if all(s in (OK, NA) for s in pair) else UNKNOWN


def alt_long_reason(trade: Mapping[str, Any]) -> dict[str, Any]:
    """Rule 6 on a planned or just recorded journal row (the shape trade_checks reads): a long in an alt (any base
    asset but BTC and ETH; options and HIP-3 symbols left out, as in rules 2 and 3) needs a reason outside the chart
    (news, a funding skew, an event). {applies: the row is an alt long, thesis: a thesis is recorded (owner_thesis: an
    import's placeholder is none)}. Code cannot judge whether the thesis is such a reason, so there is no status: a
    reply shows a warning, never a pass. Rule 6 is not in RULES (compliance_summary); the weekly report counts it
    apart (trade_checks' alt_long_thesis, the same test)."""
    xs = _normalize([trade])
    if not xs:
        return {"applies": False, "thesis": False}
    x = xs[0]
    th = x["thesis"]
    return {"applies": _is_alt(x) and x["side"] == "long", "thesis": isinstance(th, str) and bool(th.strip())}


def averaging_check(rows: Iterable[Mapping[str, Any]] | None, trade: Mapping[str, Any]) -> dict[str, Any]:
    """Rule 7, its averaging half only, on a planned or just recorded linear row ``trade`` against the journal ``rows``
    (pass the owner's real trades without that row: no airdrop, no *-paper rows; None = the journal was not read).
    Each row still open, not an option, on the same asset (base_asset; HIP-3 and crypto apart) and the same side is
    compared by its entry: one the new entry is worse for (a long: the new entry below it; a short: above it) is a
    losing position the trade averages into, ``violated``. New entries at or better than every such entry are ``ok``
    for this half only: adding at a better price is not averaging a loser. An open row without an entry is ``unknown``
    unless another proves a violation; so is a linear trade when the journal was not read. ``na``: an option (rule 7
    is checked for linear trades only), no side, or nothing open on that asset and side. {status, worse, better,
    unknown: [{id, symbol, entry}] of the matching open rows, oldest opening first}.
    "Do not move the stop" is not checked here (a planned trade has no moves; on the journal: stop_moves_status, from
    the moves the owner recorded), so ``ok`` is no pass on rule 7. Known
    limits: a row's entry stands for its position's average entry (a /trade row is one fill, a Bybit import's open
    round trip averages its opening fills); one position recorded twice (a /trade row and its venue import) is two
    rows, each compared. Rule 7 is not in RULES (compliance_summary); the weekly report judges it apart, at each
    opening and stricter on the entries (_averaging_at_open: an import's entry, which averages later fills, gives
    ``unknown`` there)."""
    out: dict[str, Any] = {"status": NA, "worse": [], "better": [], "unknown": []}
    xs = _normalize([trade])
    if not xs:
        return out
    n = xs[0]
    sign = 1.0 if n["side"] == "long" else -1.0 if n["side"] == "short" else None
    if n["option"] or not n["base"] or sign is None:
        return out
    if rows is None:
        out["status"] = UNKNOWN
        return out
    new = n["entry"] if n["entry"] is not None and n["entry"] > 0 else None
    for x in sorted(_normalize(rows), key=lambda x: (x["opened"], x["i"])):  # oldest first, whatever the journal's order
        if x["closed"] is not None or x["option"] or x["side"] != n["side"] or x["base"] != n["base"] or x["hip3"] != n["hip3"]:
            continue
        if n["id"] is not None and x["id"] == n["id"]:
            continue
        e = x["entry"] if x["entry"] is not None and x["entry"] > 0 else None
        item = {"id": x["id"], "symbol": x["symbol"], "entry": e}
        if e is None or new is None:
            out["unknown"].append(item)
        elif sign * (e - new) > 0:
            out["worse"].append(item)
        else:
            out["better"].append(item)
    if out["worse"]:
        out["status"] = VIOLATED
    elif out["unknown"]:
        out["status"] = UNKNOWN
    elif out["better"]:
        out["status"] = OK
    return out
