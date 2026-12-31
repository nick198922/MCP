"""Public liquidation streams: Binance / Bybit / OKX.

Binance USD-M (`!forceOrder@arr`) covers all perps (and, live 2026-12-05, the COIN-M inverse contracts too: their
size is in contracts, converted with ``binance_coinm_contract_sizes``) and needs no subscribe, but
sends at most the latest force-close per symbol each second (Binance docs), so
cascades are undercounted. Bybit v5 needs an explicit ``subscribe`` for each
``allLiquidation.<symbol>`` channel. OKX v5 streams every SWAP liquidation
through one ``liquidation-orders`` channel (filtered by ``instType``).

Payload shape (Binance docs, 2024-11):

.. code-block:: json

    {
      "e": "forceOrder",
      "E": 1568014460893,
      "o": {
        "s":  "BTCUSDT",
        "S":  "SELL",         // taker side; SELL = long got liquidated
        "o":  "LIMIT",
        "f":  "IOC",
        "q":  "0.014",        // original qty
        "p":  "9910",          // original limit price
        "ap": "9910",          // average fill price
        "X":  "FILLED",       // NEW / PARTIALLY_FILLED (still working) are dropped
        "l":  "0.014",        // qty of the LAST fill: not the liquidation size
        "z":  "0.014",        // accumulated filled qty: what we store
        "T":  1568014460893
      }
    }

Our side convention is the taker side of the force order: ``sell`` = a long got
liquidated, ``buy`` = a short got liquidated. Bybit reports the *position* side
instead (``Buy`` = a long got liquidated, docs v5 "All Liquidation"), so its
side is flipped. OKX swap/futures ``sz`` is in contracts, converted to coins
with the instrument's ``ctVal`` x ``ctMult`` (``okx_contract_specs``). Prices:
Binance average fill, Bybit bankruptcy price, OKX "liquidation mark price"
(near the mark).
"""

from __future__ import annotations

import json
import logging
import math
import random
import socket
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field, fields
from typing import Any

from ..analytics.liquidation_rows import BINANCE_COINM_CONTRACT_USD, BINANCE_COINM_MARK, BINANCE_VENUE, binance_coinm_base

# USD-M market streams moved under /market/ (checked 2026-10-17): the old /ws/ path still accepts the connection but
# sends nothing, not even btcusdt@aggTrade.
BINANCE_WS_URL = "wss://fstream.binance.com/market/ws/!forceOrder@arr"
BYBIT_WS_URL = "wss://stream.bybit.com/v5/public/linear"
# OKX notice on subscribe (2026-10-28): "WebSocket port 8443 will be retired soon. Please migrate to port 443."
OKX_WS_URL = "wss://ws.okx.com:443/ws/v5/public"
# Statuses of a force order that is still working: a later snapshot of the same order follows (see the parser).
BINANCE_WORKING = frozenset({"NEW", "PARTIALLY_FILLED"})
# Upper bound of a plausible event time in ms (year 2286): a finite but absurd `T` such as 1e30 would overflow SQLite's
# integer on insert and lose the whole batch.
MAX_TS_MS = 10**13
# Lower bound of a plausible event time in ms (2015-01-01 UTC, before any of these perp venues streamed liquidations):
# a tiny `T` such as 1 would store a garbage row dated 1970 that any full-table query of `liquidations` would pick up.
MIN_TS_MS = 1_420_070_400_000
# Reasons ``parse_binance_force_order`` tallies (``coinm_tally``): two COIN-M drops and one stored-as-linear signal.
COINM_UNKNOWN_SIZE = "unknown contract size"
COINM_BAD_USD = "contracts x size not a positive finite USD / qty"
ST2_LINEAR = "st=2 on a non-COIN-M symbol, stored as linear"


def binance_coinm_contract_sizes(exchange_info: Any) -> dict[str, float]:
    """``symbol -> USD per contract`` from Binance COIN-M ``GET /dapi/v1/exchangeInfo`` (``contractSize``).

    Live 2026-12-05 (tests/fixtures/binance_coinm_exchange_info_2026-12-05.json): 30 symbols, quoteAsset USD,
    contractSize 100 for BTC, 10 for the others. Rows not quoted in USD or without a positive finite size are left
    out. For such a symbol the parser takes the static table by base coin when it looks like COIN-M (*USD_PERP /
    *USD_YYMMDD; dropped if the base is not in the table either); any other symbol is not taken as COIN-M and is
    stored as a linear row. Anything else than the documented shape gives an empty mapping."""
    symbols = exchange_info.get("symbols") if isinstance(exchange_info, dict) else None
    sizes: dict[str, float] = {}
    for s in symbols if isinstance(symbols, list) else []:
        if not isinstance(s, dict) or s.get("quoteAsset") != "USD":
            continue
        sym, raw = s.get("symbol"), s.get("contractSize")
        size = None if isinstance(raw, bool) else _pos_float(raw)  # JSON true would read as 1 USD
        if isinstance(sym, str) and sym and size is not None and math.isfinite(size):
            sizes[sym] = size
    return sizes


def parse_binance_force_order(
    event: dict[str, Any],
    coinm_sizes: Mapping[str, float] | None = None,
    coinm_tally: Counter[tuple[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Translate one `!forceOrder@arr` payload into our internal shape.

    COIN-M: the USD-M stream also carries Binance COIN-M (inverse) liquidations (live 2026-12-05: BTCUSD_PERP,
    ETHUSD_PERP, TRXUSD_PERP; ``tests/fixtures/binance_force_order_coinm_2026-12-05.json``), whose ``q`` / ``l`` /
    ``z`` are contracts of a fixed USD face value. ``coinm_sizes`` (``binance_coinm_contract_sizes``) gives that value
    per symbol; a symbol missing there takes the static table by base coin (``BINANCE_COINM_CONTRACT_USD``, BTC 100,
    others 10 USD). Notional = contracts x size (USD), qty = notional / ``ap`` (coins), as OKX inverse; ``qty_src``
    gets ``BINANCE_COINM_MARK`` ('z:coinm'), so readers do not correct the row again (analytics/liquidation_rows.py).
    A message is taken as COIN-M when its symbol is in ``coinm_sizes`` or looks like one (*USD_PERP / *USD_YYMMDD);
    without a size it is dropped, never stored in contracts. ``st`` == 2 (undocumented; 2 on the 5 COIN-M and 1 on
    the 113 USD-M messages captured 2026-12-05) alone does not make a message COIN-M: such a message is stored as a
    linear one, so a change of that flag cannot silently drop USD-M rows. Until 2026-12-05 COIN-M rows were stored
    with qty in contracts and notional = contracts x price.

    ``coinm_tally`` (optional) counts ``(symbol, reason)`` for every COIN-M message dropped here
    (``COINM_UNKNOWN_SIZE``, ``COINM_BAD_USD``) and every ``st`` == 2 message stored as linear (``ST2_LINEAR``), so the
    collector can log them per window.

    Returns ``None`` for anything that is not a forceOrder with a filled quantity > 0 and the other fields we need
    (symbol, side, price, ts), and for still-working orders.

    Quantity = ``z`` (the order's accumulated filled quantity); never ``l``, the quantity of the order's LAST fill.
    Until 2026-11-28 this parser took ``l`` first, so stored Binance rows without ``qty_src`` are understated several
    times (raw capture 2026-11-28: ``l != z`` in 1945 of 2948 messages, the stored rows equalled the sum of ``l``, the
    sum of ``z`` equalled Coinalyze; docs/verification/2026-11-28-coinalyze-liq-check.md). ccxt's
    ``parse_ws_liquidation`` also reads ``l``. Notional = quantity x ``ap`` (the average price of all fills).

    Status ``X``: NEW / PARTIALLY_FILLED (still working) are dropped: the message carries no order id, so that
    snapshot and the order's later final one would count it twice. Any other status, or none, is a final snapshot
    and is stored when ``z`` > 0: a liquidation order is IOC, so EXPIRED / CANCELED with 0 < z < q is a real partial
    liquidation of ``z`` (the rest goes to the insurance fund / ADL) and no other row comes for it. ``q`` (original
    quantity) replaces a missing ``z`` only when ``X == "FILLED"`` (then q = z); for any other status ``q`` would
    overcount, so no ``z`` means no row. Unverified: every captured message so far was FILLED with ``z == q`` (2948 +
    132, 2026-11-28); no non-FILLED message has been seen, so that branch rests on the Binance docs and the IOC logic.
    ``qty_src`` in the row names the field used.
    """
    if not isinstance(event, dict) or event.get("e") != "forceOrder":
        return None
    o = event.get("o")
    if not isinstance(o, dict):
        return None
    status = o.get("X")
    if status is not None and not isinstance(status, str):
        return None  # a list / dict would raise in the set lookup below and fail the whole collector run
    if status in BINANCE_WORKING:
        return None
    if o.get("z") not in (None, ""):
        qty_src = "z"
    elif status == "FILLED":
        qty_src = "q"
    else:
        return None
    try:
        symbol = o["s"]
        side_raw = o["S"]
        qty = float(o[qty_src])
        price = float(o.get("ap") or o.get("p"))
        ts_raw = o.get("T") or event.get("E")
        ts_ms = int(ts_raw)  # JSON Infinity -> OverflowError
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not isinstance(symbol, str) or not symbol:  # null fails NOT NULL, a list / dict fails binding: batch lost
        return None
    if isinstance(ts_raw, bool):  # JSON true would become ts 0 (1970)
        return None
    if not (0 < qty < math.inf and 0 < price < math.inf) or not MIN_TS_MS <= ts_ms < MAX_TS_MS:  # also drops nan
        return None
    if not math.isfinite(qty * price):  # two finite but absurd factors
        return None
    side = "buy" if side_raw == "BUY" else "sell" if side_raw == "SELL" else None
    if side is None:
        return None
    notional = qty * price
    sizes = coinm_sizes or {}
    base = binance_coinm_base(symbol)
    if symbol in sizes or base is not None:
        size = sizes.get(symbol)
        if size is None and base is not None:
            size = BINANCE_COINM_CONTRACT_USD.get(base)
        if size is None:
            if coinm_tally is not None:
                coinm_tally[(symbol, COINM_UNKNOWN_SIZE)] += 1
            return None  # inverse with an unknown contract size: dropped, never stored in contracts
        notional = qty * size  # qty was contracts
        qty = notional / price
        qty_src += BINANCE_COINM_MARK
        if not (math.isfinite(notional) and 0 < qty < math.inf):
            if coinm_tally is not None:
                coinm_tally[(symbol, COINM_BAD_USD)] += 1
            return None
    elif o.get("st") == 2 and coinm_tally is not None:
        coinm_tally[(symbol, ST2_LINEAR)] += 1
    return {
        "ts": ts_ms // 1000,
        "venue": BINANCE_VENUE,
        "symbol": symbol,
        "side": side,
        "qty": qty,
        "price": price,
        "notional_usd": notional,
        "qty_src": qty_src,
    }


def parse_bybit_liquidation(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate a Bybit v5 ``allLiquidation.<symbol>`` message.

    Payload (docs v5 "All Liquidation", checked 2026-10-28):

    .. code-block:: json

        {"topic":"allLiquidation.ROSEUSDT","type":"snapshot","ts":1739502303204,
         "data":[{"T":1739502302929,"s":"ROSEUSDT","S":"Sell","v":"20000","p":"0.04499"}]}

    ``S`` is the **position** side: ``Buy`` = a long got liquidated (docs), the
    opposite of Binance's taker side, so it maps to our ``sell``. ``v`` is in
    the base coin on the linear (USDT/USDC) stream, ``p`` is the bankruptcy
    price. Returns a list because ``data`` may hold several rows.

    Never raises (a parser exception fails the collector run) and never returns a row the insert would reject (that
    loses the whole batch): an unexpected shape or an absurd value drops the message or the row, as in
    ``parse_binance_force_order``.
    """
    if not isinstance(event, dict):
        return []
    topic = event.get("topic") or ""
    if not isinstance(topic, str) or not topic.startswith("allLiquidation."):
        return []
    data = event.get("data")
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in data:
        try:
            symbol = item["s"]
            side_raw = item["S"]
            qty = float(item["v"])
            price = float(item["p"])
            ts_raw = item["T"]
            ts_ms = int(ts_raw)
        except (KeyError, TypeError, ValueError, OverflowError):  # JSON Infinity -> OverflowError
            continue
        if not isinstance(symbol, str) or not symbol:  # null / list / dict: the insert would reject the whole batch
            continue
        if isinstance(ts_raw, bool):  # JSON true would become ts 0 (1970)
            continue
        if not (0 < qty < math.inf and 0 < price < math.inf) or not MIN_TS_MS <= ts_ms < MAX_TS_MS:  # also drops nan
            continue
        if not math.isfinite(qty * price):  # two finite but absurd factors
            continue
        # Position side -> taker side of the force order: a liquidated long (Buy) is closed by a sell.
        side = {"buy": "sell", "sell": "buy"}.get(str(side_raw).lower())
        if side is None:
            continue
        rows.append(
            {
                "ts": ts_ms // 1000,
                "venue": "bybit",
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "price": price,
                "notional_usd": qty * price,
            }
        )
    return rows


def _pos_float(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def okx_contract_specs(instruments: list[Any]) -> dict[str, tuple[float, bool]]:
    """``instId -> (size per contract, inverse)`` from OKX ``/api/v5/public/instruments`` rows (SWAP / FUTURES).

    Size per contract is ``ctVal x ctMult`` (``ctMult`` empty = 1). Linear contracts must be valued in the base coin
    (``ctValCcy`` = first part of ``instId``, e.g. BTC-USDT-SWAP 0.01 BTC); inverse ones in USD (BTC-USD-SWAP 100 USD).
    Rows that do not fit (spot/margin rows without ``ctVal``, other value currencies) are left out, so their
    liquidations are dropped rather than stored with a wrong size.
    """
    specs: dict[str, tuple[float, bool]] = {}
    for ins in instruments:
        if not isinstance(ins, dict):
            continue
        inst_id = str(ins.get("instId") or "")
        parts = inst_id.split("-")
        ct_val = _pos_float(ins.get("ctVal"))
        ct_mult = _pos_float(ins.get("ctMult") or 1)
        if len(parts) < 2 or ct_val is None or ct_mult is None:
            continue
        ct_type, ccy = ins.get("ctType"), ins.get("ctValCcy")
        if ct_type == "linear" and ccy == parts[0]:
            specs[inst_id] = (ct_val * ct_mult, False)
        elif ct_type == "inverse" and ccy == "USD":
            specs[inst_id] = (ct_val * ct_mult, True)
    return specs


def parse_okx_liquidation(event: dict[str, Any], specs: Mapping[str, tuple[float, bool]]) -> list[dict[str, Any]]:
    """Translate an OKX v5 ``liquidation-orders`` message.

    Payload (docs v5 "Liquidation orders channel", checked 2026-10-28):

    .. code-block:: json

        {"arg":{"channel":"liquidation-orders","instType":"SWAP"},
         "data":[{"instId":"IOST-USDT-SWAP","instType":"SWAP","uly":"IOST-USDT","details":[
              {"bkLoss":"0","bkPx":"0.007831","ccy":"","posSide":"short","side":"buy",
               "sz":"13","ts":"1692266434010"}]}]}

    ``side`` is the order side that closed the position, which is our convention (``sell`` = a long got
    liquidated). ``posSide`` is ``long``/``short`` in hedge mode (must agree with ``side``, else the detail is
    dropped) or ``net``. ``sz`` is in **contracts** for SWAP/FUTURES: ``specs`` (``okx_contract_specs``) turns it
    into coins (linear: sz x ctVal; inverse: USD = sz x ctVal, coins = USD / price). Instruments missing from
    ``specs`` are dropped. ``bkPx`` is, per the docs, the "liquidation mark price" at which the position went to the
    liquidation account; live 2026-10-28 it sat inside the minute's mark range (unlike Bybit's bankruptcy price).

    Never raises and never returns a row the insert would reject, as ``parse_bybit_liquidation``.
    """
    if not isinstance(event, dict):
        return []
    arg = event.get("arg")
    if not isinstance(arg, dict) or arg.get("channel") != "liquidation-orders":
        return []
    data = event.get("data")
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for inst in data:
        if not isinstance(inst, dict):
            continue
        inst_id = inst.get("instId")
        if not isinstance(inst_id, str) or not inst_id:  # a list / dict is unhashable in specs.get
            continue
        spec = specs.get(inst_id)
        details = inst.get("details")
        if spec is None or not isinstance(details, list):
            continue
        per_contract, inverse = spec
        for d in details:
            try:
                contracts = float(d["sz"])
                price = float(d["bkPx"])
                ts_raw = d["ts"]
                ts_ms = int(ts_raw)
            except (KeyError, TypeError, ValueError, OverflowError):  # JSON Infinity -> OverflowError
                continue
            if isinstance(ts_raw, bool):  # JSON true would become ts 0 (1970)
                continue
            if not (0 < contracts < math.inf and 0 < price < math.inf) or not MIN_TS_MS <= ts_ms < MAX_TS_MS:  # also drops nan
                continue
            side = {"buy": "buy", "sell": "sell"}.get(str(d.get("side") or "").lower())
            pos_side = str(d.get("posSide") or "").lower()
            if side is None or (pos_side == "long" and side != "sell") or (pos_side == "short" and side != "buy"):
                continue
            if inverse:
                notional = contracts * per_contract
                qty = notional / price
            else:
                qty = contracts * per_contract
                notional = qty * price
            if not (math.isfinite(qty) and math.isfinite(notional)):  # finite but absurd factors
                continue
            rows.append(
                {
                    "ts": ts_ms // 1000,
                    "venue": "okx",
                    "symbol": inst_id,
                    "side": side,
                    "qty": qty,
                    "price": price,
                    "notional_usd": notional,
                }
            )
    return rows


# Connection settings. websockets' protocol keepalive pings every 20 s; the pong may take 30 s (default 20) because a
# long collector job can hold the event loop and a late pong is not a dead link (keepalive timeouts, 2026-11-07).
OPEN_TIMEOUT = 10.0
PING_INTERVAL = 20.0
PING_TIMEOUT = 30.0
CLOSE_TIMEOUT = 5.0
# Every stream connects over IPv4. Bybit (CloudFront), OKX and Coinbase (Cloudflare) also publish AAAA records and the
# server has IPv6, so their streams went over IPv6 and Binance (IPv4 only) over IPv4. On the same event loop and the
# same ping settings, Bybit / OKX / Coinbase dropped together several times an hour (keepalive ping timeout / reset)
# while Binance failed in 1 of 297 hours (2026-11-25). Suspected, not proven: the IPv6 connections to these CDNs. This
# switch tests that; IPv4 also lands on other CDN edges, so even a fix cannot tell the host, its upstream and the CDN's
# IPv6 edge apart. Criterion and rollback: docs/changes/2026-11-25-ws-stream-stalls.md. ``StreamStats.peer`` shows the
# address used.
WS_FAMILY = socket.AF_INET
# Application heartbeat after this many seconds without a message. OKX drops a connection that has pushed nothing for
# 30 s and wants the text "ping" (docs v5 "Overview / Connect"); Bybit asks for {"op":"ping"} every 20 s (docs v5
# "Connect / How to send the heartbeat packet"). Binance pings us itself.
HEARTBEAT_SECONDS = 20.0
# Reconnect backoff: base x 2^(n-1) for the n-th failure in a row, capped, times a jitter in [0.5, 1). The count
# resets once a connection has stayed up STABLE_SECONDS or until the end of the run window without failing.
BACKOFF_BASE = 1.0
BACKOFF_CAP = 60.0
STABLE_SECONDS = 60.0

log = logging.getLogger("tradedesk.collector")

HOUR = 3600
# Hourly connection tally of a stream (StreamStats.hours, table liquidation_stream_hour).
HOUR_KEYS = ("connected_s", "frames", "rows", "failures", "reconnects")


class StreamError(Exception):
    """The venue answered on the stream with an error (rejected subscription, bad op)."""


@dataclass
class StreamStats:
    """Per-stream counters kept across runs of a collector job; ``system_health`` shows them in ``collector[].stream``.

    ``failures`` counts every failed connection (handshake timeout, keepalive timeout, reset, venue error message);
    ``reconnects`` the connections opened after such a failure. ``last_message_ts`` (any frame, heartbeat replies
    included) against ``last_row_ts`` (last liquidation) separates a quiet market from a dead link. Timestamps are
    epoch seconds from ``clock`` (the collector passes ``rt.now``; providers do not read the wall clock), None without.

    With a clock the same events are also tallied per UTC hour in ``hours`` (hour start -> ``HOUR_KEYS`` counters:
    seconds with an open connection, split at hour boundaries, frames, rows, failures, reconnects); the collector
    moves them to the ``liquidation_stream_hour`` table after each run (``take_hours``), so they outlive a restart.
    """

    clock: Callable[[], float] | None = field(default=None, repr=False, compare=False)
    connected: bool = False
    connects: int = 0
    reconnects: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    frames: int = 0
    rows: int = 0
    last_failure: str | None = None
    last_failure_ts: float | None = None
    last_connect_ts: float | None = None
    last_message_ts: float | None = None
    last_row_ts: float | None = None
    connected_since: float | None = None  # clock stamp from which the open connection is not yet in ``hours``
    # Venue IP of the latest connection (':' in it = IPv6), so a failure can be tied to the address family.
    peer: str | None = None
    hours: dict[int, dict[str, float]] = field(default_factory=dict, repr=False, compare=False)

    def stamp(self) -> float | None:
        return self.clock() if self.clock is not None else None

    def as_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name not in ("clock", "hours")}

    def _bucket(self, ts: float) -> dict[str, float]:
        hour = int(ts // HOUR) * HOUR
        b = self.hours.get(hour)
        if b is None:
            b = self.hours[hour] = dict.fromkeys(HOUR_KEYS, 0)
        return b

    def count(self, key: str, ts: float | None) -> None:
        """Add one ``key`` event to the hour of ``ts`` (no clock -> nothing)."""
        if ts is not None:
            self._bucket(ts)[key] += 1

    def add_connected(self, start: float, end: float) -> None:
        """Credit [start, end) of open connection to ``hours``, split at UTC hour boundaries."""
        t = start
        while t < end:
            part_end = min(end, (int(t // HOUR) + 1) * HOUR)
            self._bucket(t)["connected_s"] += part_end - t
            t = part_end

    def close_segment(self) -> None:
        """The connection closed: credit its time since ``connected_since``."""
        start, self.connected_since = self.connected_since, None
        end = self.stamp() if start is not None else None
        if start is not None and end is not None:
            self.add_connected(start, end)

    def take_hours(self) -> dict[int, dict[str, float]]:
        """The hourly tallies since the last call, then cleared. A connection still open is credited up to now."""
        if self.connected_since is not None:
            now = self.stamp()
            if now is not None:
                self.add_connected(self.connected_since, now)
                self.connected_since = now
        out, self.hours = self.hours, {}
        return out

    def put_back_hours(self, hours: Mapping[int, Mapping[str, float]]) -> None:
        """Merge tallies back (their write failed), so the next run writes them."""
        for hour, b in hours.items():
            mine = self._bucket(hour)
            for k in HOUR_KEYS:
                mine[k] += b.get(k, 0)


def backoff_delay(failures: int, u: float, *, base: float = BACKOFF_BASE, cap: float = BACKOFF_CAP) -> float:
    """Seconds to wait before the next attempt after ``failures`` failures in a row (0 -> no wait).

    ``min(cap, base * 2**(failures - 1)) * (0.5 + u / 2)`` with ``u`` uniform in [0, 1): exponential with jitter, so
    the three streams (and a restarted server) do not reconnect in lockstep.
    """
    if failures <= 0:
        return 0.0
    return min(cap, base * 2.0 ** min(failures - 1, 30)) * (0.5 + 0.5 * u)


ERROR_TEXT_MAX = 200  # venue text is untrusted: bounded before it reaches logs and system_health


def _clip(text: str, limit: int = ERROR_TEXT_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _bybit_error(event: Any) -> str | None:
    if isinstance(event, dict) and event.get("success") is False:
        return _clip(f"bybit {event.get('op')}: {event.get('ret_msg')}")
    return None


def _okx_error(event: Any) -> str | None:
    if isinstance(event, dict) and event.get("event") == "error":
        return _clip(f"okx error {event.get('code')}: {event.get('msg')}")
    return None


async def _ws_consume(
    url: str,
    subscribe: dict[str, Any] | list[dict[str, Any]] | None,
    parser,
    *,
    max_seconds: float,
    stats: StreamStats | None = None,
    heartbeat: str | None = None,
    error_of: Callable[[Any], str | None] | None = None,
    connect: Callable[..., Any] | None = None,
    backoff_base: float = BACKOFF_BASE,
    backoff_cap: float = BACKOFF_CAP,
    stable_seconds: float = STABLE_SECONDS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    lifecycle: str | None = None,
    label: str = "liquidation",
    max_size: int | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Shared WS consumer for a bounded run window that survives disconnects.

    ``lifecycle`` (a feed name) also yields ``{"kind": "_open", "feed": lifecycle}`` after each connection opens and
    ``{"kind": "_drop", "feed": lifecycle, "error": ...}`` after each failure, not counted in ``rows``: a consumer that
    keeps state built from the stream (a local order book, providers/orderbook_stream.py) must rebuild it.
    ``label`` starts the failure log line (``"<label> stream <url> failed (N in a row): <error>"``); the default keeps
    the liquidation line that scripts/liquidation_gaps_vs_log.py parses, other streams pass their own.

    ``parser`` receives each decoded message; it may return a single row or a list of rows (or None / empty for
    messages that aren't events). A dropped connection, a failed handshake or an error message (``error_of``) is
    counted in ``stats`` and logged; the consumer waits ``backoff_delay`` and reconnects (and resubscribes) until the
    window ends. The wait is capped at half the window, so every run makes at least one attempt. The run raises the
    last error only when no connection opened in the whole window, so the scheduler still counts a venue that is
    down as a failed run. Any other exception (a parser bug) is not a dropped link and propagates.
    ``heartbeat`` is sent after ``heartbeat_seconds`` without a message. ``subscribe`` is one message or a list sent
    in order after each connect (Coinbase takes one channel per subscribe message). ``max_size`` raises websockets'
    1 MiB cap on an incoming message (Coinbase sends the whole book as one); None keeps the default.
    """
    import asyncio  # noqa: PLC0415

    import websockets  # noqa: PLC0415
    from websockets.exceptions import WebSocketException  # noqa: PLC0415

    if connect is None:
        connect = websockets.connect
    # Only network, protocol and venue errors mean a dropped link; a parser bug still fails the run.
    stream_errors = (OSError, TimeoutError, WebSocketException, StreamError)
    st = stats if stats is not None else StreamStats()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    cap = min(backoff_cap, max_seconds / 2)
    frame = {} if max_size is None else {"max_size": max_size}
    opened = False
    last_exc: Exception | None = None
    while True:
        delay = backoff_delay(st.consecutive_failures, random.random(), base=backoff_base, cap=cap)
        if loop.time() + delay >= deadline and (opened or last_exc is not None):
            break
        if delay > 0:
            await asyncio.sleep(delay)
        opened_at: float | None = None
        dropped: str | None = None
        try:
            async with connect(
                url,
                open_timeout=OPEN_TIMEOUT,
                ping_interval=PING_INTERVAL,
                ping_timeout=PING_TIMEOUT,
                close_timeout=CLOSE_TIMEOUT,
                family=WS_FAMILY,
                **frame,
            ) as ws:
                opened, opened_at = True, loop.time()
                st.connected, st.connects, st.last_connect_ts = True, st.connects + 1, st.stamp()
                st.connected_since = st.last_connect_ts
                addr = getattr(ws, "remote_address", None)
                st.peer = str(addr[0]) if isinstance(addr, tuple) and addr else None
                if st.consecutive_failures:
                    st.reconnects += 1
                    st.count("reconnects", st.last_connect_ts)
                if lifecycle is not None:
                    yield {"kind": "_open", "feed": lifecycle}
                for sub in subscribe if isinstance(subscribe, list) else [] if subscribe is None else [subscribe]:
                    await ws.send(json.dumps(sub))
                while True:
                    now = loop.time()
                    if st.consecutive_failures and now - opened_at >= stable_seconds:
                        st.consecutive_failures = 0
                    remaining = deadline - now
                    if remaining <= 0:
                        # Up until the end of the window without a failure counts as stable too: with the default
                        # 60 s window a connection never lives stable_seconds inside one run (2026-11-09 review).
                        st.consecutive_failures = 0
                        return
                    wait = remaining if heartbeat is None else min(remaining, heartbeat_seconds)
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=wait)
                    except TimeoutError:
                        if heartbeat is not None and deadline - loop.time() > 0:
                            await ws.send(heartbeat)
                        continue
                    st.last_message_ts = st.stamp()
                    st.frames += 1
                    st.count("frames", st.last_message_ts)
                    try:
                        event = json.loads(raw)
                    except (TypeError, ValueError, RecursionError):
                        continue  # OKX answers "ping" with a plain "pong"; a frame nested too deep is skipped too
                    err = error_of(event) if error_of is not None else None
                    if err is not None:
                        raise StreamError(err)
                    parsed = parser(event)
                    if not parsed:
                        continue
                    for row in [parsed] if isinstance(parsed, dict) else parsed:
                        st.last_row_ts = st.last_message_ts
                        st.rows += 1
                        st.count("rows", st.last_row_ts)
                        yield row
        except stream_errors as e:  # network / protocol / venue error: count it, back off, reconnect
            last_exc = e
            if opened_at is not None and loop.time() - opened_at >= stable_seconds:
                st.consecutive_failures = 0  # it had been stable: start the backoff over
            st.failures += 1
            st.consecutive_failures += 1
            st.last_failure, st.last_failure_ts = f"{type(e).__name__}: {e}", st.stamp()
            st.count("failures", st.last_failure_ts)
            log.warning(
                "%s stream %s failed (%d in a row): %s",
                label,
                url,
                st.consecutive_failures,
                st.last_failure,
                extra={"stream": url, "error": st.last_failure},
            )
            dropped = st.last_failure
        finally:
            st.connected = False
            st.close_segment()
        if lifecycle is not None and dropped is not None:
            yield {"kind": "_drop", "feed": lifecycle, "error": dropped}
    if not opened and last_exc is not None:
        raise last_exc


async def binance_liquidation_stream(
    *,
    coinm_sizes: Mapping[str, float] | None = None,
    coinm_tally: Counter[tuple[str, str]] | None = None,
    max_seconds: float = 60.0,
    stats: StreamStats | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Async-iterate parsed liquidation rows from Binance for at most max_seconds. ``coinm_sizes`` comes from
    ``binance_coinm_contract_sizes`` and is read on every message (not copied), so the caller may fill it while the
    stream runs; COIN-M symbols missing there take the static table by base, the rest are dropped and counted in
    ``coinm_tally`` (see ``parse_binance_force_order``)."""
    sizes = coinm_sizes if coinm_sizes is not None else {}
    async for row in _ws_consume(
        BINANCE_WS_URL,
        None,
        lambda ev: parse_binance_force_order(ev, sizes, coinm_tally),
        max_seconds=max_seconds,
        stats=stats,
    ):
        yield row


async def bybit_liquidation_stream(
    symbols: list[str], *, max_seconds: float = 60.0, stats: StreamStats | None = None
) -> AsyncIterator[dict[str, Any]]:
    """Async-iterate parsed liquidation rows from Bybit. Requires an explicit
    list of symbols (Bybit v5 has no "all symbols" channel)."""
    sub = {"op": "subscribe", "args": [f"allLiquidation.{s}" for s in symbols]}
    async for row in _ws_consume(
        BYBIT_WS_URL,
        sub,
        parse_bybit_liquidation,
        max_seconds=max_seconds,
        stats=stats,
        heartbeat=json.dumps({"op": "ping"}),
        error_of=_bybit_error,
    ):
        yield row


async def okx_liquidation_stream(
    specs: Mapping[str, tuple[float, bool]], inst_type: str = "SWAP", *, max_seconds: float = 60.0, stats: StreamStats | None = None
) -> AsyncIterator[dict[str, Any]]:
    """Async-iterate parsed liquidation rows from OKX for one contract instType (SWAP / FUTURES). ``specs`` comes
    from ``okx_contract_specs`` on the same instType; liquidations of instruments not in it are dropped."""
    sub = {"op": "subscribe", "args": [{"channel": "liquidation-orders", "instType": inst_type}]}
    async for row in _ws_consume(
        OKX_WS_URL,
        sub,
        lambda ev: parse_okx_liquidation(ev, specs),
        max_seconds=max_seconds,
        stats=stats,
        heartbeat="ping",
        error_of=_okx_error,
    ):
        yield row
