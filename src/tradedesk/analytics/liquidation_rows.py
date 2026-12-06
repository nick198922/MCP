"""Pure helpers on stored liquidation rows (table ``liquidations``). No I/O.

Binance rows written by the old parser (it stored ``l``, the quantity of the order's LAST fill) have ``qty_src``
NULL; the fixed parser (providers/liquidations.py, card IDEA-20261017-doubletop-to-ours, item 4d) marks its rows
``z`` / ``q``. The marker is written by the parser itself, so the boundary is exact whenever the fix was deployed.

Binance COIN-M (inverse) contracts come on the same USD-M ``!forceOrder@arr`` stream (live 2026-12-05: BTCUSD_PERP,
ETHUSD_261225, ...), stored under the same venue. Their quantity is in contracts of a fixed USD face value, but until
the 2026-12-05 fix the parser stored qty = contracts and notional = contracts x price, i.e. USD off by a factor
price / face value (BTCUSD_PERP at $44k and 100 USD a contract: 440 times too high; XRP at $0.5 and 10 USD: 20 times
too low). The fixed parser converts them (USD = contracts x face value,
qty = USD / price, as OKX inverse) and appends ``BINANCE_COINM_MARK`` to ``qty_src`` ('z:coinm'); rows without the
mark are corrected at read time by ``correct_binance_coinm``, never rewritten in the store.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, NamedTuple

BINANCE_VENUE = "binanceusdm"  # ccxt id stored in liquidations.venue

# Appended to ``qty_src`` by the fixed parser on COIN-M rows: their qty / notional are already coins / USD.
BINANCE_COINM_MARK = ":coinm"
# Binance COIN-M symbols: <BASE>USD_PERP and dated <BASE>USD_YYMMDD. USD-M dated contracts (BTCUSDT_261225) and USD-M
# pairs quoted in USD1 / U (BTCUSD1, BTCU) do not match: they are linear.
_COINM_SYMBOL = re.compile(r"([A-Z0-9]+)USD_(?:PERP|\d{6})")
# USD face value of one COIN-M contract by base coin, from Binance dapi/v1/exchangeInfo `contractSize` on 2026-12-05
# (tests/fixtures/binance_coinm_exchange_info_2026-12-05.json: BTC 100, the 19 other bases 10). Corrects stored rows
# of the old parser; the live parser takes exchangeInfo sizes first and falls back to this table for a symbol missing
# there (exchangeInfo down and nothing known from an earlier run). A base missing here is not guessed.
BINANCE_COINM_CONTRACT_USD: Mapping[str, float] = {
    "BTC": 100.0,
    **dict.fromkeys(
        (
            "AAVE",
            "ADA",
            "AVAX",
            "BCH",
            "BNB",
            "DOGE",
            "DOT",
            "ETC",
            "ETH",
            "FIL",
            "LINK",
            "LTC",
            "NEAR",
            "SOL",
            "SUI",
            "TRX",
            "UNI",
            "XLM",
            "XRP",
        ),
        10.0,
    ),
}


def binance_understated(rows: list[dict[str, Any]]) -> int:
    """How many rows are Binance rows written by the old parser, before its fix was deployed (``qty_src`` NULL).

    Those rows hold the last fill ``l`` instead of the order's filled quantity: qty and USD understated several
    times, the USD imbalance biased toward shorts (the l / z share differs by side)."""
    return sum(1 for row in rows if row.get("venue") == BINANCE_VENUE and row.get("qty_src") is None)


def binance_understated_note(n: int | None = None, of: int | None = None) -> str:
    """Caveat for ``binance_understated`` rows; without counts the text is fixed (the alerts job logs a note once)."""
    head = "Binance liquidation rows" if n is None else f"{n} of {of} Binance liquidation rows"
    return (
        f"{head} here were written by the old parser (before its 2026-11-28 fix was deployed; such rows have no "
        "qty_src): they hold only the last fill of each liquidation order (field `l`), so their qty and USD are "
        "understated several times (15-30 % of Coinalyze's coins over 2026-11-13..27) and the USD imbalance is biased "
        "toward shorts (buy); rankings by notional are affected too. These rows cannot be corrected; rows written by "
        "the fixed parser are not affected."
    )


def binance_coinm_base(symbol: Any) -> str | None:
    """Base coin of a Binance COIN-M symbol ('BTCUSD_PERP', 'ETHUSD_261225' -> 'BTC', 'ETH'); None for anything else."""
    m = _COINM_SYMBOL.fullmatch(symbol) if isinstance(symbol, str) else None
    return m.group(1) if m else None


class CoinmFix(NamedTuple):
    rows: list[dict[str, Any]]  # the input rows, old COIN-M rows replaced by corrected copies, unknown ones left out
    corrected: int  # old COIN-M rows converted here
    dropped: int  # old COIN-M rows left out: unknown contract size, or a qty / price that is not a positive number


def _pos(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if 0 < x < math.inf else None


def correct_binance_coinm(rows: list[dict[str, Any]], sizes: Mapping[str, float] = BINANCE_COINM_CONTRACT_USD) -> CoinmFix:
    """Read-time fix of Binance COIN-M rows stored before the 2026-12-05 parser fix.

    A row is such a row when its venue is ``binanceusdm``, its symbol is a COIN-M one (``binance_coinm_base``) and its
    ``qty_src`` does not end with ``BINANCE_COINM_MARK`` (the fixed parser's rows do; NULL, 'z' and 'q' do not). Its
    stored qty is contracts, so notional_usd = qty x ``sizes[base]`` (USD per contract) and qty = notional_usd / price
    (coins); price, ts, side are kept. The corrected copy carries ``coinm_corrected=True`` and is not converted
    again by a second call. A row whose base is not in ``sizes`` or whose qty / price is not a positive finite number
    is left out (counted in ``dropped``): never kept with its inflated notional. Every other row is passed through
    as is (same object). ``qty_src`` is kept, so ``binance_understated`` still flags old-parser rows (qty_src NULL:
    last fill ``l`` only, so still understated after this fix).
    """
    out: list[dict[str, Any]] = []
    corrected = dropped = 0
    for row in rows:
        src = row.get("qty_src")
        base = binance_coinm_base(row.get("symbol")) if row.get("venue") == BINANCE_VENUE else None
        if base is None or row.get("coinm_corrected") or (isinstance(src, str) and src.endswith(BINANCE_COINM_MARK)):
            out.append(row)
            continue
        size, contracts, price = sizes.get(base), _pos(row.get("qty")), _pos(row.get("price"))
        usd = contracts * size if size is not None and contracts is not None else None
        if usd is None or price is None or not math.isfinite(usd):
            dropped += 1
            continue
        out.append({**row, "qty": usd / price, "notional_usd": usd, "coinm_corrected": True})
        corrected += 1
    return CoinmFix(out, corrected, dropped)


def binance_coinm_note(corrected: int | None = None, dropped: int = 0) -> str:
    """Caveat for rows ``correct_binance_coinm`` converted or left out; without counts the text is fixed (rules)."""
    head = "Binance COIN-M liquidation rows" if corrected is None else f"{corrected + dropped} Binance COIN-M liquidation rows"
    text = (
        f"{head} (inverse *USD_PERP / *USD_YYMMDD, from the same stream) here were stored before the 2026-12-05 fix "
        "with qty in contracts and USD = contracts x price, off by a factor price / contract size (overstated "
        "hundreds of times for BTC and ETH, understated for coins under 10 USD); "
        "corrected at read time: USD = contracts x contract size (BTC 100 USD, others 10 USD, Binance exchangeInfo "
        "2026-12-05), qty = USD / price."
    )
    if corrected is None:
        text += " Such rows with an unknown contract size or a bad qty / price are left out."
    elif dropped:
        text += f" {dropped} of them (unknown contract size, or a bad qty / price) were left out."
    return text
