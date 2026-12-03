"""Point-in-time views over the CoinGecko history (BACKLOG «Завантажувач історії CoinGecko для кванта», first slice).

Pure functions over rows already in memory; reading the files (``~/private/data/coingecko/``: ``weekly.csv``,
``daily.csv``, ``perp_universe.csv``) and the collector tables (``supply_snapshot``, ``global_snapshot``) lives in
``scripts/coingecko_universe.py``. Dates are UTC calendar days passed in; nothing reads the clock.

- ``snapshot_point_day`` / ``merge_series``: the seam between the history pull and the collector. A history point
  dated D is CoinGecko's 00:00 UTC D value (about the close of D-1). A collector row is a snapshot taken during its UTC
  day (the last run of the day wins, usually 22:20-23:20 UTC; today's row is partial and still changes), so it is
  known only by 00:00 of the next day: it becomes the point of ``date(ts) + 1``. ``merge_series`` keeps history points
  before ``SNAPSHOT_FROM`` and collector points (by that point day) from it on, so the snapshot of 2026-11-01 is the
  point of 2026-11-02. With ``only_ids`` (the ``daily.csv`` coins) the collector adds no coin the history lacks.
  The history's own last row (dated 2026-11-02 in both files) is not a 00:00 value: it is CoinGecko's live value at
  pull time (BTC matches the Binance 21:00-22:00 UTC hour of 2026-11-02, about 2 % off the 00:00 open), so it is a
  lookahead point; ``merge_series`` drops it with every history point dated from the cutover on. Earlier BTC points
  match the Binance 00:00 open of their date within 0.16 % (checked 2026-12-03 on 2026-10-23..11-01).
- ``universe_at``: top-N coins by market cap as known on a date. Only points with ``day <= on`` are looked at (no
  lookahead), and a coin counts only while its last point is at most ``max_age_days`` old, so a delisted / dead coin is
  in the universe up to its last point and drops out after it. Dead coins are present in the pull only if they had a
  Binance USDT-M perp (the top-1000 list itself is the one of 2026-11-02: survivorship remains for the rest). The
  ranking itself is lookahead-prone before ``SNAPSHOT_FROM``: CoinGecko's historical mcap is price x a supply it revises
  retroactively, so who is "top-N on a date" partly rests on later corrections. Stablecoins and wrapped / liquid-staking
  tokens (USDT, USDC, stETH, WBTC...) are ranked like any coin; pass their ids in ``exclude`` (a source is
  ``category_members.csv``, itself a 2026-11-02 snapshot, so categories of dead or renamed coins can be missing).
- ``supply_series`` / ``supply_at``: circulating supply of one coin as one series: ``mcap / price`` from the history
  before ``SNAPSHOT_FROM`` (CoinGecko revises supply retroactively, so this part can hold later corrections: lookahead-
  prone), then the collector's point-in-time ``circulating_supply``. The two methods can differ at the seam; every point
  carries its ``source`` so a jump across the seam can be told apart from a real one. Measured on 2026-11-02 (955
  coins in both): median ratio 1.0000, 5-95 % range 0.992-1.002, but 12 coins have max(ratio, 1/ratio) > 1.1: a supply
  jump on the seam day is a method change until checked, not an unlock.
- ``dominance_at``: BTC / ETH share of the total crypto market cap (decimals, 0.57 = 57 %): from the weekly history
  (coin mcap / ``_global`` mcap on the same day), and from ``global_snapshot`` from ``SNAPSHOT_FROM`` on. The two differ
  in level at the seam (``source`` says which one was used): on 2026-11-02, at about the same hour, the history ratio
  gave BTC 0.5735 / ETH 0.1018 and CoinGecko's ``/global`` 0.5927 / 0.1054 (``/global``'s total market cap is ~3.6 %
  lower than the history ``_global``), so BTC dominance steps up by ~0.02 across the seam with no market move behind
  it. ``global_snapshot`` starts with the snapshot of 2026-11-02 (point 2026-11-03), so on 2026-11-02 itself
  dominance is the 2026-10-26 history value.
- ``perp_id_map``: perp ticker (base) -> CoinGecko id, keeping only price-checked mappings (``price_ok``,
  ``price_ok_current``); a base mapped to two different ids is dropped as ambiguous. In the real file (2026-11-02) bases
  are lower-case, ``venue`` is ``binance`` or ``hl_or_bybit``, and 281 of 719 rows are price-checked (``price_ok`` 238,
  ``price_ok_current`` 43); the 425 ``top1000_symbol`` rows are not trusted.

Timing: a CoinGecko point at date D 00:00 UTC is about the exchange daily close of D-1.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

GLOBAL_ID = "_global"  # the total-market row of weekly.csv (price_usd = mcap there)
SNAPSHOT_FROM = date(2026, 11, 2)  # end of the history pull; collector points take over from this (point) day
PRICE_OK_PREFIX = "price_ok"  # perp_universe.csv mappings checked against exchange prices: price_ok, price_ok_current


@dataclass(frozen=True, slots=True)
class CapPoint:
    """One history point (weekly.csv / daily.csv row): USD market cap and price at ``day`` 00:00 UTC."""

    coin_id: str
    day: date
    mcap_usd: float | None
    price_usd: float | None


@dataclass(frozen=True, slots=True)
class SupplySnapshot:
    """One ``supply_snapshot`` row reduced to what the supply series needs: circulating supply in coins."""

    coin_id: str
    day: date
    circulating_supply: float | None


@dataclass(frozen=True, slots=True)
class GlobalSnapshot:
    """One ``global_snapshot`` row: BTC / ETH dominance as decimal shares of the total market cap."""

    day: date
    btc_dominance: float | None
    eth_dominance: float | None


@dataclass(frozen=True, slots=True)
class CollectorRow:
    """One collector row as stored: a ``supply_snapshot`` row of a coin, or a ``global_snapshot`` row with ``coin_id`` =
    ``GLOBAL_ID``, ``mcap_usd`` = ``price_usd`` = total market cap and the dominance shares (decimals)."""

    coin_id: str
    ts: int  # unix seconds of the snapshot
    mcap_usd: float | None
    price_usd: float | None
    circulating_supply: float | None = None
    btc_dominance: float | None = None
    eth_dominance: float | None = None


@dataclass(frozen=True, slots=True)
class Merged:
    series: dict[str, list[CapPoint]]  # per coin, day-sorted: history before the cutover, collector points from it on
    supply: dict[str, list[SupplySnapshot]]  # collector supply per coin, point days >= cutover, day-sorted
    global_snaps: list[GlobalSnapshot]  # collector dominance, point days >= cutover, day-sorted


@dataclass(frozen=True, slots=True)
class PerpMapRow:
    """One ``perp_universe.csv`` row: exchange perp base -> CoinGecko id, with the mapping's check status. A short CSV
    row leaves fields ``None``; such a row is never trusted."""

    base: str | None
    cg_id: str | None
    venue: str | None
    mapping: str | None


@dataclass(frozen=True, slots=True)
class RankedCoin:
    rank: int  # 1 = largest market cap
    coin_id: str
    day: date  # day of the point used (<= the requested date)
    mcap_usd: float
    price_usd: float


@dataclass(frozen=True, slots=True)
class SupplyPoint:
    day: date
    supply: float  # coins
    source: str  # "mcap_price" (history, mcap / price) | "snapshot" (collector circulating_supply)


@dataclass(frozen=True, slots=True)
class Dominance:
    day: date  # day of the data used (<= the requested date)
    btc: float | None  # decimal share
    eth: float | None
    source: str  # "history" (coin mcap / _global mcap) | "snapshot" (global_snapshot)


def _pos(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


def by_coin(points: Iterable[CapPoint]) -> dict[str, list[CapPoint]]:
    """Group points per coin, sorted by day; a repeated (coin, day) keeps the last one given."""
    out: dict[str, dict[date, CapPoint]] = {}
    for p in points:
        out.setdefault(p.coin_id, {})[p.day] = p
    return {cid: [days[d] for d in sorted(days)] for cid, days in out.items()}


def snapshot_point_day(ts: int) -> date:
    """Point day of a collector snapshot taken at unix second ``ts``: its UTC date + 1, i.e. the value is treated as
    known at 00:00 UTC of the next day, like a history point (dated D = CoinGecko's value at 00:00 D)."""
    return datetime.fromtimestamp(ts, UTC).date() + timedelta(days=1)


def collector_days(on: date, today: date, cutover: date = SNAPSHOT_FROM) -> tuple[date, date]:
    """UTC snapshot days (the collector's ``day`` column) to read for a run on ``on``, inclusive: from ``cutover - 1``
    (its snapshot is the point of the cutover day) to ``min(on, today) - 1``. Today's row is partial and still changes,
    so it is never read, even for an ``on`` after ``today`` (such a run sees points up to ``today`` only and stays
    reproducible). ``lo > hi`` (nothing to read) when ``on`` is before the cutover."""
    return cutover - timedelta(days=1), min(on, today) - timedelta(days=1)


def merge_series(
    history: Iterable[CapPoint],
    collector: Iterable[CollectorRow],
    cutover: date = SNAPSHOT_FROM,
    only_ids: Collection[str] | None = None,
) -> Merged:
    """Join the history pull and the collector into one point-in-time dataset.

    History points with ``day < cutover`` are kept as they are; each collector row becomes a point dated
    ``snapshot_point_day(ts)`` and is kept when that day is ``>= cutover``. A coin row gives a cap point and a supply
    snapshot; a ``GLOBAL_ID`` row gives the ``_global`` cap point and a dominance snapshot. ``only_ids``: collector coin
    rows outside it are dropped (``_global`` is always kept), so a history limited to some coins (``daily.csv``) does not
    gain new coins at the seam. Two collector rows on the same point day: the later ``ts`` wins."""
    caps = [p for p in history if p.day < cutover]
    supply: dict[str, list[SupplySnapshot]] = {}
    glob: dict[date, GlobalSnapshot] = {}
    for r in sorted(collector, key=lambda r: r.ts):
        d = snapshot_point_day(r.ts)
        if d < cutover:
            continue
        if r.coin_id == GLOBAL_ID:
            glob[d] = GlobalSnapshot(d, r.btc_dominance, r.eth_dominance)
        elif only_ids is not None and r.coin_id not in only_ids:
            continue
        else:
            supply.setdefault(r.coin_id, []).append(SupplySnapshot(r.coin_id, d, r.circulating_supply))
        caps.append(CapPoint(r.coin_id, d, r.mcap_usd, r.price_usd))
    return Merged(
        series=by_coin(caps),
        supply={cid: list({s.day: s for s in rows}.values()) for cid, rows in supply.items()},
        global_snaps=[glob[d] for d in sorted(glob)],
    )


def _last_on_or_before(series: Sequence, on: date) -> int:
    """Index of the last element with ``.day <= on`` in a day-sorted sequence, or -1."""
    lo, hi = 0, len(series)
    while lo < hi:
        mid = (lo + hi) // 2
        if series[mid].day <= on:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


def _last_valid(series: Sequence[CapPoint], on: date, max_age_days: int) -> CapPoint | None:
    """The latest point with ``day <= on`` whose mcap and price are both positive, if not older than ``max_age_days``."""
    oldest = on - timedelta(days=max_age_days)
    i = _last_on_or_before(series, on)
    while i >= 0 and series[i].day >= oldest:
        p = series[i]
        if _pos(p.mcap_usd) and _pos(p.price_usd):
            return p
        i -= 1
    return None


def universe_at(
    series: Mapping[str, Sequence[CapPoint]],
    on: date,
    top_n: int,
    max_age_days: int = 7,
    exclude: Collection[str] = (),
) -> list[RankedCoin]:
    """Top ``top_n`` coins by market cap as known on ``on``.

    ``series``: per-coin points sorted by day (``by_coin`` / ``merge_series``). For each coin the latest point with
    ``day <= on`` and both mcap and price positive is used, if it is at most ``max_age_days`` old (7 fits the weekly
    Monday points; a coin whose data stopped drops out a week after its last point). ``_global`` and the ids in
    ``exclude`` (e.g. stablecoins, wrapped tokens) are never ranked. Ties in market cap are ordered by coin id. Fewer
    than ``top_n`` coins -> all of them. Raises ``ValueError`` on ``top_n < 1`` or ``max_age_days < 0``.
    Lookahead caveat: before ``SNAPSHOT_FROM`` the mcap behind the ranking uses CoinGecko's retroactively revised supply.
    """
    if top_n < 1:
        raise ValueError("top_n must be >= 1")
    if max_age_days < 0:
        raise ValueError("max_age_days must be >= 0")
    live = []
    for cid, s in series.items():
        if cid == GLOBAL_ID or cid in exclude:
            continue
        p = _last_valid(s, on, max_age_days)
        if p is not None:
            live.append(p)
    live.sort(key=lambda p: (-p.mcap_usd, p.coin_id))
    return [RankedCoin(i + 1, p.coin_id, p.day, p.mcap_usd, p.price_usd) for i, p in enumerate(live[:top_n])]


def supply_series(history: Iterable[CapPoint], snapshots: Iterable[SupplySnapshot], cutover: date = SNAPSHOT_FROM) -> list[SupplyPoint]:
    """Circulating supply of one coin as one day-sorted series: ``mcap / price`` from ``history`` for days before
    ``cutover``, then ``circulating_supply`` from ``snapshots`` for days from ``cutover`` on. Points without a positive
    mcap, price or supply are skipped; a repeated day keeps the last one given. Pass the rows of one coin only."""
    out: dict[date, SupplyPoint] = {}
    for p in history:
        if p.day < cutover and _pos(p.mcap_usd) and _pos(p.price_usd):
            out[p.day] = SupplyPoint(p.day, p.mcap_usd / p.price_usd, "mcap_price")
    for s in snapshots:
        if s.day >= cutover and _pos(s.circulating_supply):
            out[s.day] = SupplyPoint(s.day, s.circulating_supply, "snapshot")
    return [out[d] for d in sorted(out)]


def supply_at(series: Sequence[SupplyPoint], on: date, max_age_days: int = 7) -> SupplyPoint | None:
    """The latest point of a ``supply_series`` with ``day <= on``, if at most ``max_age_days`` old; else None."""
    i = _last_on_or_before(series, on)
    if i < 0 or series[i].day < on - timedelta(days=max_age_days):
        return None
    return series[i]


def dominance_at(
    series: Mapping[str, Sequence[CapPoint]],
    snapshots: Sequence[GlobalSnapshot],
    on: date,
    max_age_days: int = 7,
    btc_id: str = "bitcoin",
    eth_id: str = "ethereum",
) -> Dominance | None:
    """BTC / ETH dominance (decimal shares) as known on ``on``.

    A ``global_snapshot`` row (``snapshots`` sorted by day) with ``day <= on``, at most ``max_age_days`` old, wins;
    otherwise the history ratio on the latest ``_global`` point with ``day <= on``: coin mcap / total mcap on that same
    day (a coin without a point that day -> None for it). None when neither source has data that fresh."""
    oldest = on - timedelta(days=max_age_days)
    i = _last_on_or_before(snapshots, on)
    while i >= 0 and snapshots[i].day >= oldest:
        g = snapshots[i]
        if _pos(g.btc_dominance) or _pos(g.eth_dominance):
            return Dominance(g.day, g.btc_dominance, g.eth_dominance, "snapshot")
        i -= 1
    total = _last_valid(series.get(GLOBAL_ID, ()), on, max_age_days)
    if total is None:
        return None

    def share(cid: str) -> float | None:
        s = series.get(cid, ())
        j = _last_on_or_before(s, total.day)
        if j < 0 or s[j].day != total.day or not _pos(s[j].mcap_usd):
            return None
        return s[j].mcap_usd / total.mcap_usd

    return Dominance(total.day, share(btc_id), share(eth_id), "history")


def perp_id_map(rows: Iterable[PerpMapRow], venue: str | None = None) -> dict[str, str]:
    """Perp base (upper-case) -> CoinGecko id from ``perp_universe.csv`` rows whose ``mapping`` starts with
    ``price_ok`` (``price_ok``, ``price_ok_current``); ``top1000_symbol``, ``mismatch``, ``no_binance_klines`` are not
    trusted. ``venue`` keeps only that venue's rows. A base mapped to two different ids is dropped (ambiguous). A row
    with an empty or ``None`` base, id or mapping (a short CSV row) is skipped."""
    ids: dict[str, set[str]] = {}
    for r in rows:
        if not r.base or not r.cg_id or not (r.mapping or "").startswith(PRICE_OK_PREFIX):
            continue
        if venue is not None and r.venue != venue:
            continue
        ids.setdefault(r.base.upper(), set()).add(r.cg_id)
    return {base: next(iter(s)) for base, s in sorted(ids.items()) if len(s) == 1}
