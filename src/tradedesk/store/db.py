"""aiosqlite-backed store with PRAGMA user_version migrations.

Thread-safety: aiosqlite serialises calls through one background thread per
connection, so a single ``Store`` instance can be shared across async tasks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import sqlite3
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import aiosqlite

from .schema import MIGRATIONS

# Tag filter: one whole top-level element of the stored `tags` JSON equals the bound tag (ASCII case-insensitive, as
# the LIKE filter it replaces). json_each decodes the \u escapes json.dumps writes, so non-ASCII tags match in old and
# new rows, and `%` / `_` are plain characters. Text that is not valid JSON reads as no tags instead of failing the query.
_TAG_MATCH = "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(tags) THEN tags ELSE '[]' END) WHERE value = ? COLLATE NOCASE)"


def _sql_number(v: Any) -> int | float | None:
    """``v`` when SQLite can store it as a plain number (an int in signed 64-bit, a finite float), else None: a bool,
    inf / nan (SQLite writes inf as Infinity), an int outside signed 64-bit (OverflowError on the whole executemany),
    or a value of another type."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if -(2**63) <= v < 2**63 else None
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    return None


def _parse_journal_row(row: dict[str, Any]) -> dict[str, Any]:
    tags = row.get("tags")
    if isinstance(tags, str):
        try:
            row["tags"] = json.loads(tags)
        except (TypeError, ValueError, RecursionError):  # RecursionError: a deeply nested array ("[[[...") from another writer
            row["tags"] = []
    return row


def _parse_rule_row(row: dict[str, Any]) -> dict[str, Any]:
    """`enabled` as a bool only when it is the integer 0 or 1 (what rule_insert writes; SQLite INTEGER affinity also turns
    the text "0" / "1" into one). Any other value another writer left (text "false", 2, 0.5, a blob) stays as it is, so
    the rules tools skip the row instead of bool() reading it as "enabled"."""
    v = row.get("enabled")
    if type(v) is int and v in (0, 1):
        row["enabled"] = bool(v)
    return row


def _parse_position_row(row: dict[str, Any]) -> dict[str, Any]:
    return _parse_journal_row(row)  # same tags handling


def _parse_carry_paper_row(row: dict[str, Any]) -> dict[str, Any]:
    for k in ("tags", "entry_flags"):
        v = row.get(k)
        if isinstance(v, str):
            try:
                row[k] = json.loads(v)
            except (TypeError, ValueError, RecursionError):  # deep nesting raised out of carry_paper_* (item 355)
                row[k] = []
    for k in ("stopped", "entry_tradable"):
        if row.get(k) is not None:
            row[k] = bool(row[k])
    return row


def _parse_json_cols(row: dict[str, Any], cols: tuple[str, ...]) -> dict[str, Any]:
    for k in cols:
        v = row.get(k)
        if isinstance(v, str):
            try:
                row[k] = json.loads(v)
            except (TypeError, ValueError, RecursionError):  # deep nesting raised out of plan_* / rec_paper (item 355)
                row[k] = None
    return row


_DEMO_TRADE_MUTABLE = frozenset(
    {
        "status",
        "order_id",
        "fill",
        "opened_ts",
        "exit",
        "closed_ts",
        "pnl_usd",
        "r_multiple",
        "exit_reason",
        "be_ts",
        "be_stop",
        "journal_id",
        "plan_id",
        "qty",
        "risk_usd",
        "entry_order",
        "entry_px",
        "entry_kind",
        "tp_link",
        "exit_order",
        "exit_px",
        "exit_ts",
        "exit_kind",
        "fees_usd",
        "note",
        "gone_ts",
    }
)

_DEMO_OPTION_MUTABLE = frozenset(
    {
        "status",
        "entry_order",
        "entry_n",
        "entry_px",
        "qty",
        "risk_usd",
        "fill",
        "fee_open",
        "fee_open_bound",
        "opened_ts",
        "exit_reason",
        "exit_ts",
        "exit_phase",
        "exit_order",
        "exit_n",
        "exit_px",
        "exit_kind",
        "exit_links",
        "exit",
        "fee_close",
        "closed_ts",
        "pnl_usd",
        "r_multiple",
        "journal_id",
        "note",
    }
)


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._conn: aiosqlite.Connection | None = None
        self._tx_lock: asyncio.Lock | None = None
        # trader_positions change-log cutover per venue: (first 'closed' row ts, cutover ts), see _trader_delta_start;
        # valid only for the connection it was read on (_delta_conn).
        self._delta_starts: dict[str, tuple[int, int]] = {}
        self._delta_conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        """Open the connection, enable WAL, apply pending migrations."""
        if self._conn is not None:
            return
        self._tx_lock = asyncio.Lock()  # serialises multi-statement transactions on the shared connection
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        try:
            await self._wal()
            await self._conn.execute("PRAGMA synchronous=NORMAL")
            await self._conn.execute("PRAGMA foreign_keys=ON")
            await self._migrate()
        except BaseException:
            await self._conn.close()  # a half-open store would skip migrations on the next init()
            self._conn = None
            raise

    async def _wal(self) -> None:
        # Switching a NEW file to WAL takes an exclusive lock and SQLite answers "database is locked" at once, without
        # the busy timeout, while another process does the same: retry briefly (an existing WAL file never needs it).
        for attempt in range(40):
            try:
                await self.conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 39:
                    raise
                await asyncio.sleep(0.05)

    async def _migrate(self) -> None:
        # Python sqlite3 opens no implicit transaction before DDL, so without an explicit
        # BEGIN each ALTER TABLE would commit on its own and a crash mid-block would leave
        # the columns without the version bump ("duplicate column" on the next start).
        # user_version lives in the db header and is rolled back together with the block.
        # The version is read again under the write lock: another process (the service, a script, a test worker) may
        # have applied the block while this one waited for BEGIN IMMEDIATE.
        conn = self.conn
        current = await self._user_version()
        for v in sorted(MIGRATIONS):
            if v <= current:
                continue
            await conn.execute("BEGIN IMMEDIATE")
            current = await self._user_version()
            if v <= current:
                await conn.rollback()
                continue
            try:
                for stmt in MIGRATIONS[v]:
                    await conn.execute(stmt)
                await conn.execute(f"PRAGMA user_version = {v}")
            except BaseException:
                await conn.rollback()
                raise
            await conn.commit()

    async def _user_version(self) -> int:
        cur = await self.conn.execute("PRAGMA user_version")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def aclose(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Store not initialised; call Store.init() first")
        return self._conn

    async def version(self) -> int:
        cur = await self.conn.execute("PRAGMA user_version")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def table_count(self, table: str) -> int:
        cur = await self.conn.execute(f"SELECT COUNT(*) FROM {table}")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    @contextlib.asynccontextmanager
    async def _write(self) -> AsyncIterator[aiosqlite.Connection]:
        """One write on the shared connection: commit when the block ends, roll back and re-raise on any error.

        Python sqlite3 opens a transaction implicitly before INSERT/UPDATE/DELETE; a statement that fails (a UNIQUE or
        foreign key violation, disk I/O) would otherwise leave it open with the database write lock held, and other
        writers (the collector process) would get "database is locked" until something else commits. The block runs
        under ``_tx_lock`` so no other task's write lands inside this transaction: the commit never publishes someone
        else's half-built rows and the rollback never undoes them.

        The rollback is unconditional: when the task is cancelled while its statement still waits in aiosqlite's queue,
        ``in_transaction`` is not yet set, but the statement runs later and opens a transaction. A queued ``rollback()``
        runs after it and undoes it; with no open transaction it is a no-op."""
        conn = self.conn
        async with self._tx_lock or asyncio.Lock():
            try:
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    # ---------- writes ----------

    async def insert_atm_term(self, ts: int, currency: str, rows: list[dict[str, Any]]) -> int:
        """Idempotent per (ts, currency, expiry): REPLACE semantics."""
        if not rows:
            return 0
        payload = [
            (
                ts,
                currency,
                r["expiry"],
                float(r["days"]),
                float(r["forward"]),
                float(r["atm_iv"]),
                r.get("rr25"),
                r.get("fly25"),
                r.get("rr10"),
                r.get("fly10"),
            )
            for r in rows
        ]
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO atm_term (ts, currency, expiry, days, forward, atm_iv, rr25, fly25, rr10, fly10)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def insert_funding(self, ts: int, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload = [
            (ts, r["venue"], r["base"], float(r["rate_per_interval"]), float(r["interval_hours"]), float(r["annualized"])) for r in rows
        ]
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO funding_hist (ts, venue, base, rate_per_interval, interval_hours, annualized) VALUES (?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def insert_basis(self, ts: int, currency: str, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload = [(ts, currency, r["expiry"], float(r["days"]), float(r["basis_pct"]), r.get("annualized_simple")) for r in rows]
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO basis_hist (ts, currency, expiry, days, basis_pct, annualized_simple) VALUES (?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def insert_snapshot(self, ts: int, kind: str, payload: dict[str, Any]) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "INSERT INTO snapshots (ts, kind, payload) VALUES (?,?,?)",
                (ts, kind, json.dumps(payload, separators=(",", ":"))),
            )
        return int(cur.lastrowid or 0)

    # ---------- reads ----------

    async def atm_term_series(self, currency: str, expiry: str, since_ts: int, until_ts: int) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT ts, days, forward, atm_iv, rr25, fly25, rr10, fly10 FROM atm_term"
            " WHERE currency = ? AND expiry = ? AND ts >= ? AND ts <= ? ORDER BY ts",
            (currency, expiry, since_ts, until_ts),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def funding_series(self, venue: str, base: str, since_ts: int, until_ts: int) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT ts, rate_per_interval, interval_hours, annualized FROM funding_hist"
            " WHERE venue = ? AND base = ? AND ts >= ? AND ts <= ? ORDER BY ts",
            (venue, base, since_ts, until_ts),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def basis_series(self, currency: str, expiry: str, since_ts: int, until_ts: int) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT ts, days, basis_pct, annualized_simple FROM basis_hist"
            " WHERE currency = ? AND expiry = ? AND ts >= ? AND ts <= ? ORDER BY ts",
            (currency, expiry, since_ts, until_ts),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def insert_supply_snapshot(self, day: str, ts: int, rows: list[dict[str, Any]]) -> int:
        """CoinGecko ``/coins/markets`` rows for one UTC day. Idempotent per (day, coin_id): a later snapshot of the
        same day replaces the earlier one. Rows without an id or symbol are skipped."""

        def num(v: Any) -> float | None:
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        payload = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("id") or not r.get("symbol"):
                continue
            rank = r.get("market_cap_rank")
            payload.append(
                (
                    day,
                    str(r["id"]),
                    ts,
                    str(r["symbol"]).upper(),
                    r.get("name"),
                    int(rank) if isinstance(rank, int) else None,
                    num(r.get("current_price")),
                    num(r.get("market_cap")),
                    num(r.get("fully_diluted_valuation")),
                    num(r.get("total_volume")),
                    num(r.get("circulating_supply")),
                    num(r.get("total_supply")),
                    num(r.get("max_supply")),
                    r.get("last_updated"),
                )
            )
        if not payload:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO supply_snapshot (day, coin_id, ts, symbol, name, market_cap_rank, price, market_cap, fdv, "
                "volume_24h, circulating_supply, total_supply, max_supply, last_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def insert_global_snapshot(self, day: str, ts: int, data: dict[str, Any]) -> int:
        """CoinGecko ``/global`` ``data`` object for one UTC day; percentages are stored as decimal shares. Returns 1 when
        a row was written, 0 when the object has no total market cap in USD."""

        def num(v: Any) -> float | None:
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        def usd(key: str) -> float | None:
            d = data.get(key)
            return num(d.get("usd")) if isinstance(d, dict) else None

        def pct(v: Any) -> float | None:
            x = num(v)
            return x / 100.0 if x is not None else None

        mcap = usd("total_market_cap")
        if mcap is None:
            return 0
        share = data.get("market_cap_percentage") if isinstance(data.get("market_cap_percentage"), dict) else {}
        active = data.get("active_cryptocurrencies")
        async with self._write():
            await self.conn.execute(
                "INSERT OR REPLACE INTO global_snapshot (day, ts, total_market_cap, total_volume, btc_dominance, eth_dominance, "
                "mcap_change_24h, active_cryptocurrencies) VALUES (?,?,?,?,?,?,?,?)",
                (
                    day,
                    ts,
                    mcap,
                    usd("total_volume"),
                    pct(share.get("btc")),
                    pct(share.get("eth")),
                    pct(data.get("market_cap_change_percentage_24h_usd")),
                    int(active) if isinstance(active, int) and not isinstance(active, bool) else None,
                ),
            )
        return 1

    PM_GAP_COLUMNS = (
        "market_id asset kind direction strike event_slug question end_ts window_start hours_to_end yes_bid yes_ask yes_bid_usd "
        "yes_ask_usd no_bid no_ask no_bid_usd no_ask_usd volume_usd fee_rate fee_exp rules rules_hash rules_standard path_high "
        "path_low binance_last model_prob model_note model_iv model_expiry expiry_gap_hours model_covered spot dvol book_ts surface_ts "
        "model_forward"
    ).split()

    async def insert_pm_gap(self, ts: int, rows: list[dict[str, Any]]) -> int:
        """Open Polymarket BTC/ETH price markets with the options-implied probability; idempotent per (ts, market_id)."""
        if not rows:
            return 0
        cols = self.PM_GAP_COLUMNS
        # The resolution text is long and changes rarely (Polymarket appends clarifications): the hash is in every row, the
        # text only when it differs from the previous snapshot's hash of the same market (index (market_id, ts)).
        rows = [r for r in rows if r.get("market_id")]
        prev: dict[str, str | None] = {}
        for r in rows:
            mid = r["market_id"]
            cur = await self.conn.execute(
                "SELECT rules_hash FROM pm_gap_snapshot WHERE market_id = ? AND ts < ? AND rules_hash IS NOT NULL ORDER BY ts DESC LIMIT 1",
                (mid, ts),
            )
            got = await cur.fetchone()
            prev[mid] = got[0] if got else None
        rows = [{**r, "rules": None} if r.get("rules_hash") is not None and prev[r["market_id"]] == r["rules_hash"] else r for r in rows]
        payload = [(ts, *(r.get(c) for c in cols)) for r in rows]
        marks = ",".join("?" * (len(cols) + 1))
        async with self._write():
            await self.conn.executemany(f"INSERT OR REPLACE INTO pm_gap_snapshot (ts, {', '.join(cols)}) VALUES ({marks})", payload)
        return len(payload)

    OPTION_XVENUE_COLUMNS = (
        "currency expiry_ts tau_hours strike opt d_instrument b_symbol "
        "d_bid d_ask d_bid_size d_ask_size d_bid_iv d_ask_iv d_mark_iv d_index d_underlying d_ts_ms "
        "b_bid b_ask b_bid_size b_ask_size b_bid_iv b_ask_iv b_mark_iv b_index b_underlying b_ts_ms "
        "reg_atm d_recv_ms b_recv_ms d_miss b_miss"
    ).split()

    async def insert_option_xvenue(self, ts: int, rows: list[dict[str, Any]], mode: str = "hourly") -> int:
        """Deribit <-> Bybit daily option quotes of one snapshot; idempotent per (ts, currency, strike, opt). ``mode``:
        'hourly' (the registered sample) or 'minute' (the window after a crossing), stored on every row."""
        if mode not in ("hourly", "minute"):
            raise ValueError(f"unknown option_xvenue mode {mode!r}")
        cols = self.OPTION_XVENUE_COLUMNS
        payload = [
            (ts, mode, *(r.get(c) for c in cols)) for r in rows if r.get("currency") and r.get("strike") is not None and r.get("opt")
        ]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 2))
        async with self._write():
            await self.conn.executemany(
                f"INSERT OR REPLACE INTO option_xvenue_snapshot (ts, mode, {', '.join(cols)}) VALUES ({marks})", payload
            )
        return len(payload)

    async def option_xvenue_rows(self, since_ts: int = 0) -> list[dict[str, Any]]:
        """Stored snapshot rows with ts >= ``since_ts``, oldest first."""
        cur = await self.conn.execute("SELECT * FROM option_xvenue_snapshot WHERE ts >= ? ORDER BY ts, currency, strike, opt", (since_ts,))
        return [dict(r) for r in await cur.fetchall()]

    TRADFI_SPREAD_COLUMNS = "bid ask mark_price index_price book_ms premium_ms".split()

    async def insert_tradfi_spread(self, ts: int, rows: list[dict[str, Any]]) -> int:
        """One minute snapshot of TradFi perp quotes; idempotent per (ts, symbol)."""
        cols = self.TRADFI_SPREAD_COLUMNS
        payload = [(ts, r["symbol"], *(r.get(c) for c in cols)) for r in rows if r.get("symbol")]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 2))
        async with self._write():
            await self.conn.executemany(f"INSERT OR REPLACE INTO tradfi_spread (ts, symbol, {', '.join(cols)}) VALUES ({marks})", payload)
        return len(payload)

    async def tradfi_spread_rows(self, since_ts: int = 0, symbol: str | None = None) -> list[dict[str, Any]]:
        """Stored rows with ts >= ``since_ts`` (optionally one ``symbol``), oldest first."""
        sql, args = "SELECT * FROM tradfi_spread WHERE ts >= ?", [since_ts]
        if symbol is not None:
            sql += " AND symbol = ?"
            args.append(symbol)
        cur = await self.conn.execute(sql + " ORDER BY ts, symbol", args)
        return [dict(r) for r in await cur.fetchall()]

    HL_OI_CAP_COLUMNS = "at_cap oi_usd funding mark oracle vol24h".split()

    async def insert_hl_oi_cap_snapshot(self, ts: int, fetched_ts: int, rows: list[dict[str, Any]]) -> int:
        """One hourly Hyperliquid OI-cap snapshot. Idempotent per (ts, coin): the first snapshot of an hour is kept and
        a repeat for the same ``ts`` writes nothing (returns the rows actually inserted)."""
        cols = self.HL_OI_CAP_COLUMNS
        payload = [(ts, r["coin"], *(r.get(c) for c in cols), fetched_ts) for r in rows if r.get("coin") and r.get("at_cap") is not None]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 3))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                f"INSERT OR IGNORE INTO hl_oi_cap_snapshot (ts, coin, {', '.join(cols)}, fetched_ts) VALUES ({marks})", payload
            )
        return self.conn.total_changes - before

    async def hl_oi_cap_has_hour(self, ts: int) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM hl_oi_cap_snapshot WHERE ts = ? LIMIT 1", (ts,))
        return await cur.fetchone() is not None

    async def hl_oi_cap_rows(self, since_ts: int = 0, coin: str | None = None) -> list[dict[str, Any]]:
        """Stored rows with ts >= ``since_ts`` (optionally one ``coin``), oldest first."""
        sql, args = "SELECT * FROM hl_oi_cap_snapshot WHERE ts >= ?", [since_ts]
        if coin is not None:
            sql += " AND coin = ?"
            args.append(coin)
        cur = await self.conn.execute(sql + " ORDER BY ts, coin", args)
        return [dict(r) for r in await cur.fetchall()]

    HIP4_COLUMNS = (
        "underlying expiry_ms target yes_time_ms yes_bid yes_ask yes_bid_band_usd yes_ask_band_usd yes_levels no_time_ms "
        "no_bid no_ask no_bid_band_usd no_ask_band_usd no_levels mark deribit_expiry deribit_ts deribit_forward deribit_iv "
        "deribit_covered deribit_prob deribit_prob_flat missing"
    ).split()

    HIP4_NUMERIC = frozenset(HIP4_COLUMNS) - {"underlying", "yes_levels", "no_levels", "deribit_expiry", "missing"}

    async def insert_hip4_snapshot(self, ts: int, rows: list[dict[str, Any]]) -> int:
        """One run of the HIP-4 collector, a row per series. Idempotent per (ts, outcome): a repeat writes nothing
        (returns the rows actually inserted). ``*_levels`` and ``missing`` are stored as JSON text. A row whose outcome
        is not an int inside the SQLite INTEGER range is dropped, so it cannot fail the whole batch. Any other numeric
        field that is not a number SQLite can hold (an int outside signed 64-bit, a bool, inf / nan, a non-number) is
        stored as NULL; a row left without underlying, expiry_ms or target is dropped."""
        cols = self.HIP4_COLUMNS
        payload = []
        for r in rows:
            o = r.get("outcome")
            if not isinstance(o, int) or isinstance(o, bool) or not 0 <= o < 2**63:
                continue
            r = {c: _sql_number(r.get(c)) if c in self.HIP4_NUMERIC else r.get(c) for c in cols}
            if not r["underlying"] or r["expiry_ms"] is None or r["target"] is None:
                continue
            vals = [json.dumps(r[c]) if c in ("yes_levels", "no_levels") and r[c] is not None else r[c] for c in cols]
            vals[-1] = json.dumps(r["missing"] or {}, sort_keys=True)
            payload.append((ts, o, *vals))
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 2))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(f"INSERT OR IGNORE INTO hip4_snapshot (ts, outcome, {', '.join(cols)}) VALUES ({marks})", payload)
        return self.conn.total_changes - before

    async def hip4_rows(self, since_ts: int = 0, underlying: str | None = None) -> list[dict[str, Any]]:
        """Stored HIP-4 snapshot rows with ts >= ``since_ts`` (optionally one ``underlying``), oldest first; JSON
        columns decoded."""
        sql, args = "SELECT * FROM hip4_snapshot WHERE ts >= ?", [since_ts]
        if underlying is not None:
            sql += " AND underlying = ?"
            args.append(underlying)
        cur = await self.conn.execute(sql + " ORDER BY ts, outcome", args)
        return [_parse_json_cols(dict(r), ("yes_levels", "no_levels", "missing")) for r in await cur.fetchall()]

    HIP4_CANDLE_COLUMNS = "open high low close volume trades".split()

    async def insert_hip4_candle(self, underlying: str, fetched_ts: int, candle: dict[str, Any]) -> int:
        """The underlying's 05:50 UTC 1m candle (analytics/hip4.pick_candle); the first one stored for a minute is kept."""
        cols = self.HIP4_CANDLE_COLUMNS
        marks = ",".join("?" * (len(cols) + 3))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.execute(
                f"INSERT OR IGNORE INTO hip4_candle (underlying, open_ms, {', '.join(cols)}, fetched_ts) VALUES ({marks})",
                (underlying, candle["open_ms"], *(candle.get(c) for c in cols), fetched_ts),
            )
        return self.conn.total_changes - before

    async def hip4_candle_has(self, underlying: str, open_ms: int) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM hip4_candle WHERE underlying = ? AND open_ms = ?", (underlying, open_ms))
        return await cur.fetchone() is not None

    async def hip4_candles(self, underlying: str | None = None) -> list[dict[str, Any]]:
        """Stored 05:50 UTC candles (optionally one ``underlying``), oldest first."""
        sql, args = "SELECT * FROM hip4_candle", []
        if underlying is not None:
            sql += " WHERE underlying = ?"
            args.append(underlying)
        cur = await self.conn.execute(sql + " ORDER BY open_ms, underlying", args)
        return [dict(r) for r in await cur.fetchall()]

    MARGIN_BORROW_COLUMNS = "borrow repay borrow_usd repay_usd".split()

    async def insert_margin_borrow(self, ts: int, fetched_ts: int, rows: list[dict[str, Any]]) -> int:
        """One Binance margin borrow / repay snapshot (``ts`` = its calculationTime, unix s). Idempotent per (ts, asset):
        a repeated calculationTime writes nothing (returns the rows actually inserted)."""
        cols = self.MARGIN_BORROW_COLUMNS
        payload = [(ts, r["asset"], *(r[c] for c in cols), fetched_ts) for r in rows]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 3))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                f"INSERT OR IGNORE INTO margin_borrow_snapshot (ts, asset, {', '.join(cols)}, fetched_ts) VALUES ({marks})", payload
            )
        return self.conn.total_changes - before

    async def margin_borrow_has_hour(self, hour: int) -> bool:
        """Whether a snapshot whose calculationTime lies in the UTC hour starting at ``hour`` is stored."""
        cur = await self.conn.execute("SELECT 1 FROM margin_borrow_snapshot WHERE ts >= ? AND ts < ? LIMIT 1", (hour, hour + 3600))
        return await cur.fetchone() is not None

    async def margin_borrow_near(self, target_ts: int, tolerance_s: int) -> list[dict[str, Any]]:
        """The rows of the stored snapshot closest to ``target_ts``, at most ``tolerance_s`` away; [] without one."""
        cur = await self.conn.execute(
            "SELECT ts FROM margin_borrow_snapshot WHERE ts BETWEEN ? AND ? ORDER BY ABS(ts - ?), ts LIMIT 1",
            (target_ts - tolerance_s, target_ts + tolerance_s, target_ts),
        )
        found = await cur.fetchone()
        if found is None:
            return []
        cur = await self.conn.execute("SELECT * FROM margin_borrow_snapshot WHERE ts = ? ORDER BY asset", (found[0],))
        return [dict(r) for r in await cur.fetchall()]

    MARGIN_SIGNAL_FILLED = ("entry_px", "entry_px_ts", "px_1d", "px_3d", "px_7d", "ret_1d", "ret_3d", "ret_7d")

    async def insert_margin_signal_events(self, snapshot_ts: int, entry_ts: int, events: list[dict[str, Any]], missing: str) -> int:
        """Scanner events of one snapshot (analytics/margin_borrow.signal_events), prices still empty. Idempotent per
        (asset, snapshot_ts): a repeat writes nothing (returns the rows actually inserted)."""
        payload = [(e["asset"], snapshot_ts, entry_ts, e["borrow_usd"], e["repay_usd"], e["net_usd"], e["ratio"], missing) for e in events]
        if not payload:
            return 0
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                "INSERT OR IGNORE INTO margin_signal_event (asset, snapshot_ts, entry_ts, borrow_usd, repay_usd, net_usd, ratio, missing) "
                "VALUES (?,?,?,?,?,?,?,?)",
                payload,
            )
        return self.conn.total_changes - before

    async def margin_signal_last_ts(self, now_ts: int) -> tuple[dict[str, int], int]:
        """(asset -> snapshot ts of its latest stored scanner event, for the 24 h dedup; the number of rows left out).
        Only integer snapshot_ts at or before ``now_ts`` count: MAX over mixed types would return another writer's text,
        and a time after the clock would silence the coin until then."""
        cur = await self.conn.execute(
            "SELECT asset, MAX(CASE WHEN typeof(snapshot_ts) = 'integer' AND snapshot_ts <= ? THEN snapshot_ts END), "
            "SUM(typeof(snapshot_ts) <> 'integer' OR snapshot_ts > ? OR typeof(asset) <> 'text') "
            "FROM margin_signal_event GROUP BY asset",
            (now_ts, now_ts),
        )
        last, bad = {}, 0
        for asset, ts, n_bad in await cur.fetchall():
            bad += n_bad
            if isinstance(asset, str) and isinstance(ts, int):
                last[asset] = ts
        return last, bad

    async def margin_signal_pending(self) -> list[dict[str, Any]]:
        """Scanner events with a price still to fetch (done = 0), oldest entry first."""
        cur = await self.conn.execute("SELECT * FROM margin_signal_event WHERE done = 0 ORDER BY entry_ts, asset")
        return [dict(r) for r in await cur.fetchall()]

    async def update_margin_signal(self, asset: str, snapshot_ts: int, values: dict[str, Any], missing: str, done: bool) -> None:
        """Fill prices / results of one event (only the MARGIN_SIGNAL_FILLED columns), its `missing` JSON and `done`."""
        cols = [c for c in self.MARGIN_SIGNAL_FILLED if c in values]
        sets = "".join(f"{c} = ?, " for c in cols)
        async with self._write():
            await self.conn.execute(
                f"UPDATE margin_signal_event SET {sets}missing = ?, done = ? WHERE asset = ? AND snapshot_ts = ?",
                (*(values[c] for c in cols), missing, int(done), asset, snapshot_ts),
            )

    async def margin_signal_events(self, since_ts: int, asset: str | None = None) -> list[dict[str, Any]]:
        """Scanner events with entry_ts >= ``since_ts`` (optionally one ``asset``), newest first."""
        sql, args = "SELECT * FROM margin_signal_event WHERE entry_ts >= ?", [since_ts]
        if asset is not None:
            sql += " AND asset = ?"
            args.append(asset)
        cur = await self.conn.execute(sql + " ORDER BY entry_ts DESC, net_usd DESC", args)
        return [dict(r) for r in await cur.fetchall()]

    PM_CPI_COLUMNS = (
        "created_ts updated_ts status late cf_tries cf_fetches cf_fetch_ts cf_year_ts cf_month_ts cf_year_sha cf_month_sha "
        "cf_year_ref cf_month_ref cf_stamp_year cf_stamp_month cf_last_day_year cf_last_day_month cf_fresh target "
        "mom_target prev_target yoy_headline_pct yoy_core_pct mom_headline_pct mom_core_pct prev_yoy_headline_pct "
        "prev_yoy_core_pct prev_mom_headline_pct prev_mom_core_pct cf_points cf_year_z cf_month_z books_tries books_ts "
        "books_paired n_events n_brackets n_quoted books books_early books_depth_z missing"
    ).split()

    async def pm_cpi_row(self, day: str) -> dict[str, Any] | None:
        """The ``pm_cpi_snapshot`` row of one UTC day ('YYYY-MM-DD'), blobs included; None when there is none."""
        cur = await self.conn.execute("SELECT * FROM pm_cpi_snapshot WHERE day = ?", (day,))
        r = await cur.fetchone()
        return dict(r) if r is not None else None

    async def pm_cpi_file_source(self, day: str, kind: str) -> tuple[str, str | None] | None:
        """(day, sha256) of the latest row before ``day`` that stores the nowcast file of ``kind`` ('year' | 'month')
        itself (``cf_<kind>_z`` not NULL); None when there is none. The job stores a download whose bytes equal that
        file only as a reference to that day."""
        if kind not in ("year", "month"):
            raise ValueError(f"unknown nowcast file {kind!r}")
        cur = await self.conn.execute(
            f"SELECT day, cf_{kind}_sha FROM pm_cpi_snapshot WHERE day < ? AND cf_{kind}_z IS NOT NULL ORDER BY day DESC LIMIT 1",
            (day,),
        )
        r = await cur.fetchone()
        return (r[0], r[1]) if r is not None else None

    async def pm_cpi_sha_day(self, day: str, kind: str, sha: str) -> str | None:
        """The latest day before ``day`` whose row holds the nowcast file of ``kind`` ('year' | 'month') with this
        sha256, stored or referenced; None when no earlier row has those bytes (item 482, finding 2 of review C2)."""
        if kind not in ("year", "month"):
            raise ValueError(f"unknown nowcast file {kind!r}")
        cur = await self.conn.execute(
            f"SELECT day FROM pm_cpi_snapshot WHERE day < ? AND cf_{kind}_sha = ? ORDER BY day DESC LIMIT 1", (day, sha)
        )
        r = await cur.fetchone()
        return r[0] if r is not None else None

    async def upsert_pm_cpi(self, row: dict[str, Any]) -> int:
        """Write the day's row: insert, or replace every column but ``day`` and ``created_ts``. The collector builds the
        full row from the stored one, so what a later tick did not fetch is written back unchanged."""
        cols = self.PM_CPI_COLUMNS
        zero = {"late", "cf_tries", "cf_fetches", "books_tries", "n_events", "n_brackets", "n_quoted"}  # NOT NULL counters
        values = [row.get(c) if row.get(c) is not None or c not in zero else 0 for c in cols]
        sets = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "created_ts")
        async with self._write():
            before = self.conn.total_changes
            await self.conn.execute(
                f"INSERT INTO pm_cpi_snapshot (day, {', '.join(cols)}) VALUES ({','.join('?' * (len(cols) + 1))}) "
                f"ON CONFLICT(day) DO UPDATE SET {sets}",
                (row["day"], *values),
            )
        return self.conn.total_changes - before

    OPTION_LEG_COLUMNS = (
        "ts expiry_ts tau_days spot forward opt instrument target strike dist floor src "
        "bid ask mark mark_iv bid_iv ask_iv bid_size ask_size delta quote_ts_ms open_interest volume"
    ).split()

    async def insert_option_legs(self, day: str, rows: list[dict[str, Any]]) -> int:
        """Leg quotes of the weekly condor for one UTC ``day``. Idempotent per (day, currency, role): the first snapshot
        is kept and a repeat writes nothing (returns the rows actually inserted)."""
        cols = self.OPTION_LEG_COLUMNS
        payload = [(day, r["currency"], r["role"], *(r.get(c) for c in cols)) for r in rows if r.get("currency") and r.get("role")]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 3))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                f"INSERT OR IGNORE INTO option_leg_snapshot (day, currency, role, {', '.join(cols)}) VALUES ({marks})", payload
            )
        return self.conn.total_changes - before

    OPTION_LEG_QUOTE_COLUMNS = "src bid ask mark mark_iv bid_iv ask_iv bid_size ask_size delta quote_ts_ms open_interest volume".split()

    async def requote_option_legs(self, day: str, rows: list[dict[str, Any]]) -> int:
        """Replace the book-summary quote of legs already stored for ``day`` by a ticker quote read later in the same run
        (collector/option_legs.py, second pass over rate-limited tickers). Only a row with ``src = 'summary'`` and the
        same ``ts`` and instrument is touched, and only its quote columns (``OPTION_LEG_QUOTE_COLUMNS``): ``ts``, the
        expiry, strike, target, dist and forward stay as first written. No row is inserted. Returns the rows updated."""
        cols = self.OPTION_LEG_QUOTE_COLUMNS
        keys = ("currency", "role", "ts", "instrument")
        payload = [
            (*(r.get(c) for c in cols), day, *(r[k] for k in keys))
            for r in rows
            if r.get("src") == "ticker" and all(r.get(k) for k in keys)
        ]
        if not payload:
            return 0
        sets = ", ".join(f"{c} = ?" for c in cols)
        where = "day = ? AND currency = ? AND role = ? AND ts = ? AND instrument = ? AND src = 'summary'"
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(f"UPDATE option_leg_snapshot SET {sets} WHERE {where}", payload)
        return self.conn.total_changes - before

    async def option_legs_has_day(self, day: str, currency: str) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM option_leg_snapshot WHERE day = ? AND currency = ? LIMIT 1", (day, currency))
        return await cur.fetchone() is not None

    async def option_leg_rows(self, since_day: str = "", currency: str | None = None) -> list[dict[str, Any]]:
        """Stored rows with day >= ``since_day`` (optionally one ``currency``), oldest first."""
        sql, args = "SELECT * FROM option_leg_snapshot WHERE day >= ?", [since_day]
        if currency is not None:
            sql += " AND currency = ?"
            args.append(currency)
        cur = await self.conn.execute(sql + " ORDER BY day, currency, strike, opt, role", args)
        return [dict(r) for r in await cur.fetchall()]

    COINGECKO_TRENDING_COLUMNS = (
        "coin_id coin_num symbol name market_cap_rank score price_usd price_btc change_24h market_cap_usd volume_usd"
    ).split()

    async def insert_coingecko_trending(self, ts: int, fetched_ts: int, rows: list[dict[str, Any]]) -> int:
        """One hourly CoinGecko trending snapshot. Idempotent per (ts, rank): the first snapshot of an hour is kept and a
        repeat for the same ``ts`` writes nothing (returns the rows actually inserted)."""
        cols = self.COINGECKO_TRENDING_COLUMNS
        payload = [(ts, r["rank"], *(r.get(c) for c in cols), fetched_ts) for r in rows if r.get("rank") and r.get("coin_id")]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 3))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                f"INSERT OR IGNORE INTO coingecko_trending (ts, rank, {', '.join(cols)}, fetched_ts) VALUES ({marks})", payload
            )
        return self.conn.total_changes - before

    async def coingecko_trending_has_hour(self, ts: int) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM coingecko_trending WHERE ts = ? LIMIT 1", (ts,))
        return await cur.fetchone() is not None

    async def coingecko_trending_rows(self, since_ts: int = 0, coin_id: str | None = None) -> list[dict[str, Any]]:
        """Stored rows with ts >= ``since_ts`` (optionally one ``coin_id``), oldest first, by rank."""
        sql, args = "SELECT * FROM coingecko_trending WHERE ts >= ?", [since_ts]
        if coin_id is not None:
            sql += " AND coin_id = ?"
            args.append(coin_id)
        cur = await self.conn.execute(sql + " ORDER BY ts, rank", args)
        return [dict(r) for r in await cur.fetchall()]

    FLOW_SNAPSHOT_COLUMNS = (
        "mid reach_bid reach_ask bid_usd_10bp ask_usd_10bp bid_usd_50bp ask_usd_50bp bid_usd_100bp ask_usd_100bp "
        "oi_coins oi_usd funding_rate funding_hours funding_annualized long_share missing"
    ).split()

    @staticmethod
    def _flow_gaps_sql(col: str) -> str:
        """SQL: how many parts a flow_snapshot ``missing`` value names, not counting ``funding_interval`` (an interval the
        venue does not list; 8 h is assumed and a retry would not find it either). 0 = a complete row."""
        return (
            f"(CASE WHEN {col} IS NULL THEN 0 ELSE length({col}) - length(replace({col}, ',', '')) + 1"
            f" - (instr({col}, 'funding_interval') > 0) END)"
        )

    async def insert_flow_snapshot(self, ts: int, fetched_ts: int, rows: list[dict[str, Any]]) -> int:
        """Rows of one hourly flow snapshot (each with ``base``, ``venue``, ``market``), one per (ts, base, venue, market).
        A stored row is replaced only by one with fewer missing parts (see :meth:`_flow_gaps_sql`), whole, with this
        ``fetched_ts``; a complete row is final and a repeat writes nothing. Returns the rows inserted or replaced."""
        cols = self.FLOW_SNAPSHOT_COLUMNS
        payload = [
            (ts, r["base"], r["venue"], r["market"], *(r.get(c) for c in cols), fetched_ts)
            for r in rows
            if r.get("base") and r.get("venue") and r.get("market")
        ]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 5))
        sets = ", ".join(f"{c} = excluded.{c}" for c in (*cols, "fetched_ts"))
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                f"INSERT INTO flow_snapshot (ts, base, venue, market, {', '.join(cols)}, fetched_ts) VALUES ({marks})"
                f" ON CONFLICT(ts, base, venue, market) DO UPDATE SET {sets}"
                f" WHERE {self._flow_gaps_sql('excluded.missing')} < {self._flow_gaps_sql('flow_snapshot.missing')}",
                payload,
            )
        return self.conn.total_changes - before

    async def flow_snapshot_keys(self, ts: int) -> set[tuple[str, str, str]]:
        """(base, venue, market) with a complete row for the hour ``ts`` (no missing part but ``funding_interval``);
        a partial row is not counted, so the collector fetches that key again and may replace it."""
        cur = await self.conn.execute(
            f"SELECT base, venue, market FROM flow_snapshot WHERE ts = ? AND {self._flow_gaps_sql('missing')} = 0", (ts,)
        )
        return {(r[0], r[1], r[2]) for r in await cur.fetchall()}

    async def flow_snapshot_rows(self, since_ts: int = 0, base: str | None = None) -> list[dict[str, Any]]:
        """Stored rows with ts >= ``since_ts`` (optionally one ``base``), oldest first."""
        sql, args = "SELECT * FROM flow_snapshot WHERE ts >= ?", [since_ts]
        if base is not None:
            sql += " AND base = ?"
            args.append(base)
        cur = await self.conn.execute(sql + " ORDER BY ts, base, venue, market", args)
        return [dict(r) for r in await cur.fetchall()]

    COINALYZE_HISTORY_COLUMNS = "open high low close ratio long_share short_share liq_long_usd liq_short_usd".split()

    async def insert_coinalyze_history(self, symbol: str, metric: str, rows: list[dict[str, Any]], fetched_ts: int) -> int:
        """Daily Coinalyze bars of one series; idempotent per (symbol, metric, ts): a repeated bar replaces the old one."""
        if metric not in ("oi_usd", "funding", "long_short", "liq_usd"):
            raise ValueError(f"unknown coinalyze metric {metric!r}")
        cols = self.COINALYZE_HISTORY_COLUMNS
        payload = [(symbol, metric, int(r["ts"]), *(r.get(c) for c in cols), fetched_ts) for r in rows if r.get("ts") is not None]
        if not payload:
            return 0
        marks = ",".join("?" * (len(cols) + 4))
        async with self._write():
            await self.conn.executemany(
                f"INSERT OR REPLACE INTO coinalyze_history (symbol, metric, ts, {', '.join(cols)}, fetched_ts) VALUES ({marks})", payload
            )
        return len(payload)

    async def coinalyze_history_last_ts(self, symbol: str, metric: str) -> int | None:
        cur = await self.conn.execute("SELECT MAX(ts) FROM coinalyze_history WHERE symbol = ? AND metric = ?", (symbol, metric))
        row = await cur.fetchone()
        return None if row is None or row[0] is None else int(row[0])

    async def coinalyze_history_rows(self, symbol: str, metric: str, since_ts: int = 0) -> list[dict[str, Any]]:
        """Stored bars of one series with ts >= ``since_ts``, oldest first.

        ``liq_usd`` rows have level breaks (schema 45 comment): ``.6`` rows before 2025-03-07 are not comparable with
        later ones nor with each other across ~2024-10-31; ``.A`` levels across ~2026-04-13 may not be comparable."""
        cur = await self.conn.execute(
            "SELECT * FROM coinalyze_history WHERE symbol = ? AND metric = ? AND ts >= ? ORDER BY ts", (symbol, metric, since_ts)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def pm_gap_outcome_pending(self, ended_before: int, ended_after: int, limit: int) -> list[dict[str, Any]]:
        """Snapshotted markets that ended in [``ended_after``, ``ended_before``] and still need a fetch: no settled
        outcome yet, or (threshold markets) no Binance close for the cross-check yet. Fewest attempts first, then the
        latest end, so markets Gamma never settles cannot crowd fresh ones out of the batch."""
        cur = await self.conn.execute(
            "SELECT s.market_id, s.asset, s.kind, s.strike, s.end_ts, o.outcome_yes, o.binance_close_end, o.binance_close_next"
            " FROM (SELECT market_id, MAX(asset) AS asset, MAX(kind) AS kind, MAX(strike) AS strike, MAX(end_ts) AS end_ts"
            "       FROM pm_gap_snapshot WHERE end_ts <= ? AND end_ts >= ? GROUP BY market_id) s"
            " LEFT JOIN pm_gap_outcome o ON o.market_id = s.market_id"
            " WHERE o.market_id IS NULL OR o.outcome_yes IS NULL"
            "    OR (s.kind = 'above' AND (o.binance_close_end IS NULL OR o.binance_close_next IS NULL))"
            " ORDER BY COALESCE(o.attempts, 0), s.end_ts DESC, s.market_id LIMIT ?",
            (ended_before, ended_after, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def upsert_pm_gap_outcome(self, row: dict[str, Any], now_ts: int) -> None:
        """Record one fetch attempt. A settled outcome, a Binance close, the Gamma close time (``closed_ts``) or the
        moment the market was found gone early (``gone_ts``), once stored, is never overwritten. An early-close record
        (``collector.pm_gap.record_closures``) is an attempt too: it adds 1 to ``attempts``, so after its end such a
        market, if still unresolved, sits slightly behind untried ones in :meth:`pm_gap_outcome_pending`."""
        async with self._write():
            await self.conn.execute(
                "INSERT INTO pm_gap_outcome (market_id, asset, kind, strike, end_ts, outcome_yes, outcome_prices, outcomes,"
                " binance_close_end, binance_close_next, attempts, checked_ts, resolved_ts, closed_ts, gone_ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)"
                " ON CONFLICT(market_id) DO UPDATE SET"
                " outcome_yes = COALESCE(outcome_yes, excluded.outcome_yes),"
                " outcome_prices = COALESCE(excluded.outcome_prices, outcome_prices),"
                " outcomes = COALESCE(excluded.outcomes, outcomes),"
                " binance_close_end = COALESCE(binance_close_end, excluded.binance_close_end),"
                " binance_close_next = COALESCE(binance_close_next, excluded.binance_close_next),"
                " attempts = attempts + 1, checked_ts = excluded.checked_ts,"
                " resolved_ts = COALESCE(resolved_ts, excluded.resolved_ts),"
                " closed_ts = COALESCE(closed_ts, excluded.closed_ts),"
                " gone_ts = COALESCE(gone_ts, excluded.gone_ts)",
                (
                    row["market_id"], row["asset"], row["kind"], row["strike"], row["end_ts"], row.get("outcome_yes"),
                    row.get("outcome_prices"), row.get("outcomes"), row.get("binance_close_end"), row.get("binance_close_next"),
                    now_ts, now_ts if row.get("outcome_yes") is not None else None, row.get("closed_ts"), row.get("gone_ts"),
                ),
            )  # fmt: skip

    async def pm_gap_gone_pending(self, snap_ts: int, seen_after: int, limit: int) -> list[dict[str, Any]]:
        """Markets last listed in a snapshot in [``seen_after``, ``snap_ts``) (so absent from the snapshot at ``snap_ts``)
        whose end is still after ``snap_ts`` and that have no ``gone_ts`` yet: candidates for an early close. Latest
        seen first. ``last_seen_ts`` is the last snapshot that listed the market."""
        cur = await self.conn.execute(
            "SELECT s.market_id, s.asset, s.kind, s.strike, s.end_ts, s.last_seen_ts"
            " FROM (SELECT market_id, MAX(asset) AS asset, MAX(kind) AS kind, MAX(strike) AS strike, MAX(end_ts) AS end_ts,"
            "       MAX(ts) AS last_seen_ts FROM pm_gap_snapshot WHERE ts >= ? GROUP BY market_id) s"
            " LEFT JOIN pm_gap_outcome o ON o.market_id = s.market_id"
            " WHERE s.last_seen_ts < ? AND s.end_ts > ? AND o.gone_ts IS NULL"
            " ORDER BY s.last_seen_ts DESC, s.market_id LIMIT ?",
            (seen_after, snap_ts, snap_ts, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def insert_trader_snapshot(self, day: str, ts: int, venue: str, rows: list[dict[str, Any]]) -> int:
        """Leaderboard rows of one venue for one UTC day; idempotent per (day, venue, account). ``rank_month`` is
        computed here by ``pnl_month`` (descending) among the rows given."""
        ranked = sorted(rows, key=lambda r: -(r.get("pnl_month") or float("-inf")))
        payload = [
            (
                day,
                venue,
                str(r["account"]).lower(),
                ts,
                r.get("name"),
                r.get("account_value"),
                r.get("pnl_day"),
                r.get("pnl_week"),
                r.get("pnl_month"),
                r.get("pnl_all"),
                r.get("roi_month"),
                r.get("roi_all"),
                r.get("vlm_month"),
                i + 1 if r.get("pnl_month") is not None else None,
            )
            for i, r in enumerate(ranked)
            if r.get("account")
        ]
        if not payload:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO trader_snapshot (day, venue, account, ts, name, account_value, pnl_day, pnl_week, pnl_month, "
                "pnl_all, roi_month, roi_all, vlm_month, rank_month) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def trader_accounts_since(self, venue: str, since_day: str, min_account_usd: float) -> set[str]:
        """Accounts of ``venue`` stored worth at least ``min_account_usd`` on some day >= ``since_day`` (YYYY-MM-DD)."""
        cur = await self.conn.execute(
            "SELECT DISTINCT account FROM trader_snapshot WHERE venue = ? AND day >= ? AND account_value >= ?",
            (venue, since_day, min_account_usd),
        )
        return {r[0] for r in await cur.fetchall()}

    async def tracked_traders(self, venue: str, top_n: int, min_account_usd: float = 0.0) -> list[str]:
        """Accounts to watch from the latest snapshot of ``venue``: the top ``top_n`` by month PnL and the top ``top_n``
        by all-time PnL (Hyperliquid: among accounts worth at least ``min_account_usd``)."""
        cur = await self.conn.execute("SELECT MAX(day) FROM trader_snapshot WHERE venue = ?", (venue,))
        row = await cur.fetchone()
        if not row or row[0] is None:
            return []
        out: list[str] = []
        for col in ("pnl_month", "pnl_all"):
            cur = await self.conn.execute(
                f"SELECT account FROM trader_snapshot WHERE venue = ? AND day = ? AND {col} IS NOT NULL "
                f"AND COALESCE(account_value, ?) >= ? ORDER BY {col} DESC LIMIT ?",
                (venue, row[0], min_account_usd, min_account_usd, top_n),
            )
            out += [r[0] for r in await cur.fetchall() if r[0] not in out]
        return out

    async def record_trader_positions(
        self, ts: int, venue: str, account: str, positions: list[dict[str, Any]], *, rewrite_min_usd: float | None = None
    ) -> int:
        """Record what changed in ``account``'s positions since the last observation: every position at the first one
        (baseline), later only those opened, changed (side, or size to 4 significant digits) or closed (side
        'closed', size 0). With ``rewrite_min_usd`` every position whose |value_usd| is at least that is also written
        when it did not change (its current size, value_usd, liq_px ...: a fresh liq_px at every run); replaying such
        a repeat changes nothing but those values and the row's ts. The diff of the next observation is unaffected: it
        compares with the stored last full set. Returns the rows written (0: nothing to write)."""

        def key(p: dict[str, Any]) -> str:
            return f"{p['side']}:{float(p.get('size') or 0):.4g}"

        def rewrite(p: dict[str, Any]) -> bool:
            return rewrite_min_usd is not None and abs(float(p.get("value_usd") or 0)) >= rewrite_min_usd

        now = {str(p["market"]): p for p in positions}
        cur = await self.conn.execute(
            "SELECT digest, positions_json FROM trader_position_state WHERE venue = ? AND account = ?", (venue, account)
        )
        prev_row = await cur.fetchone()
        prev: dict[str, dict[str, Any]] = {}
        if prev_row and prev_row[1]:
            try:
                prev = {str(p["market"]): p for p in json.loads(prev_row[1])}
            except (ValueError, TypeError, KeyError, RecursionError):  # RecursionError: a cell nested ~10000 deep (item 361)
                prev = {}
        changed = [p for m, p in now.items() if m not in prev or key(prev[m]) != key(p) or rewrite(p)]
        closed = [{"market": m, "side": "closed", "size": 0.0, "title": p.get("title")} for m, p in prev.items() if m not in now]
        rows = changed + closed
        digest = "|".join(sorted(f"{m}:{key(p)}" for m, p in now.items())) or "flat"
        if prev_row and prev_row[0] == digest and not rows:
            return 0
        async with self._write():
            if rows:
                await self.conn.executemany(
                    "INSERT OR REPLACE INTO trader_positions (ts, venue, account, market, side, size, entry_px, value_usd, upnl, "
                    "leverage, liq_px, title) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            ts,
                            venue,
                            account,
                            str(p["market"]),
                            str(p["side"]),
                            p.get("size"),
                            p.get("entry_px"),
                            p.get("value_usd"),
                            p.get("upnl"),
                            p.get("leverage"),
                            p.get("liq_px"),
                            p.get("title"),
                        )
                        for p in rows
                    ],
                )
            await self.conn.execute(
                "INSERT OR REPLACE INTO trader_position_state (venue, account, digest, ts, positions_json) VALUES (?,?,?,?,?)",
                (venue, account, digest, ts, json.dumps(list(now.values()), separators=(",", ":"))),
            )
        hit = self._delta_starts.get(venue)
        if rows and hit is not None and ts < hit[0]:  # a row before the first 'closed' one may move the cutover
            self._delta_starts.pop(venue, None)
        return len(rows)

    async def start_trader_polls(self, ts: int, venue: str, accounts: list[str]) -> int:
        """Poll markers of one collector run, in one transaction: ok = 0 for every account the run intends to poll
        (written before its first request). Returns the markers written."""
        if not accounts:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO trader_polls (venue, ts, account, ok) VALUES (?,?,?,0)", [(venue, ts, a) for a in accounts]
            )
        return len(accounts)

    async def last_trader_poll_accounts(self, venue: str) -> list[str]:
        """The accounts the latest run of ``venue`` intended to poll (its poll markers, ok or not); [] without one."""
        cur = await self.conn.execute(
            "SELECT account FROM trader_polls WHERE venue = ? AND ts = (SELECT MAX(ts) FROM trader_polls WHERE venue = ?) ORDER BY account",
            (venue, venue),
        )
        return [r[0] for r in await cur.fetchall()]

    async def trader_positions_as_of(
        self, venue: str, markets: list[str], at_ts: int, max_age_s: int, *, min_share: float = 0.9
    ) -> dict[str, Any] | None:
        """Open positions in ``markets`` of the accounts that a collector run at or before ``at_ts`` (and not older
        than ``max_age_s``) polled successfully (``trader_polls`` ok = 1), as of that run; None without such a run.

        The run: the latest one in the window where at least ``min_share`` of its poll markers are ok, else (only
        partial runs: a restart, kill or a burst of 429 leaves the rest at ok = 0 for good) the one with the most ok
        accounts. Returns ``run_ts``, ``accounts`` (polled ok), ``intended`` (the run's markers) and ``rows``
        [{account, market, side, size, value_usd, liq_px, ts}] (``ts`` = the row's own time: liq_px is as of then).

        ``trader_positions`` is a change log since schema 12 (an account's first row group after the cutover is its
        full baseline, later rows are changes, a close is side 'closed'), so a position's state at the run is its
        latest row at or before it, counted only from the account's baseline on. Rows before schema 12 were full
        snapshots without 'closed' rows: a position that vanished from one would otherwise stay open for good. The
        cutover is found as ``analytics.smart_money.detect_delta_start`` does (the venue's last row time before its
        first 'closed' row); a log without any 'closed' row is taken as a change log from its first row."""
        cur = await self.conn.execute(
            "SELECT ts, SUM(ok), COUNT(*) FROM trader_polls WHERE venue = ? AND ts <= ? AND ts >= ? GROUP BY ts ORDER BY ts DESC",
            (venue, at_ts, at_ts - max_age_s),
        )
        runs = [(int(t), int(ok or 0), int(n)) for t, ok, n in await cur.fetchall() if ok]
        if not runs:
            return None
        full = [x for x in runs if x[1] >= min_share * x[2]]
        run_ts, accounts, intended = full[0] if full else max(runs, key=lambda x: (x[1], x[0]))
        out: dict[str, Any] = {"run_ts": run_ts, "accounts": accounts, "intended": intended, "rows": []}
        if not markets:  # `IN ()` is an SQL syntax error
            return out
        delta_start = await self._trader_delta_start(venue)
        marks = ",".join("?" * len(markets))
        cur = await self.conn.execute(
            "SELECT t.account, t.market, t.side, t.size, t.value_usd, t.liq_px, t.ts FROM trader_positions t JOIN ("
            "  SELECT tp.account, tp.market, MAX(tp.ts) AS ts FROM trader_polls p JOIN trader_positions tp"
            "  ON tp.venue = p.venue AND tp.account = p.account"
            f"  WHERE p.venue = ? AND p.ts = ? AND p.ok = 1 AND tp.ts <= ? AND tp.market IN ({marks})"
            "  AND tp.ts >= (SELECT MIN(b.ts) FROM trader_positions b WHERE b.venue = tp.venue AND b.account = tp.account"
            "  AND b.ts >= ?)"
            "  GROUP BY tp.account, tp.market"
            ") m ON t.account = m.account AND t.market = m.market AND t.ts = m.ts "
            "WHERE t.venue = ? AND t.side IN ('long', 'short') ORDER BY t.account, t.market",
            (venue, run_ts, run_ts, *markets, delta_start, venue),
        )
        cols = ("account", "market", "side", "size", "value_usd", "liq_px", "ts")
        out["rows"] = [dict(zip(cols, r, strict=True)) for r in await cur.fetchall()]
        return out

    async def _trader_delta_start(self, venue: str) -> int:
        """The cutover of ``venue``'s trader_positions to a change log (see ``trader_positions_as_of``); 0 without any
        'closed' row.

        Finding the first 'closed' row scans the whole table (no index on ``side``; ~1 s on 1M rows, review 2026-12-11
        item 7), and once a 'closed' row exists the cutover is history: it is read once per connection and kept. A hit
        is checked by two primary-key lookups (both rows it rests on still exist), so a table emptied or rebuilt under
        the same connection is scanned again; a new connection (``aclose`` + ``init``, or one attached directly) starts
        empty, and this instance's own writes before the first 'closed' row drop the venue (``record_trader_positions``).
        No 'closed' row is not kept: the collector (another process) may write the first one at any time."""
        conn = self.conn
        if self._delta_conn is not conn:
            self._delta_conn, self._delta_starts = conn, {}
        hit = self._delta_starts.get(venue)
        if hit is not None:
            first_closed, delta_start = hit
            cur = await conn.execute(
                "SELECT EXISTS (SELECT 1 FROM trader_positions WHERE ts = ? AND venue = ? AND side = 'closed'),"
                " EXISTS (SELECT 1 FROM trader_positions WHERE ts = ? AND venue = ?)",
                (first_closed, venue, delta_start, venue),
            )
            row = await cur.fetchone()
            if row is not None and row[0] and row[1]:
                return delta_start
            self._delta_starts.pop(venue, None)
        cur = await conn.execute("SELECT MIN(ts) FROM trader_positions WHERE venue = ? AND side = 'closed'", (venue,))
        first_closed = (await cur.fetchone())[0]
        if first_closed is None:
            return 0
        cur = await conn.execute("SELECT MAX(ts) FROM trader_positions WHERE venue = ? AND ts < ?", (venue, first_closed))
        before = (await cur.fetchone())[0]
        delta_start = before if before is not None else first_closed
        if self._delta_conn is conn:  # not when the connection was swapped while this read ran
            self._delta_starts[venue] = (int(first_closed), int(delta_start))
        return delta_start

    async def set_trader_poll_ok(self, ts: int, venue: str, account: str) -> None:
        """The run's request for ``account`` succeeded and its position rows are written: its marker becomes ok = 1."""
        async with self._write():
            await self.conn.execute("UPDATE trader_polls SET ok = 1 WHERE venue = ? AND ts = ? AND account = ?", (venue, ts, account))

    async def prune(self, table: str, cutoff_ts: int) -> int:
        """Delete rows with ts < cutoff_ts. Returns the number of rows deleted."""
        if table not in {
            "atm_term",
            "funding_hist",
            "basis_hist",
            "snapshots",
            "alerts",
            "liquidations",
            "ohlcv_hist",
            "option_xvenue_snapshot",
            "coinalyze_history",
            "tradfi_spread",
            "margin_borrow_snapshot",
            "book_wall_open",
        }:
            raise ValueError(f"unknown table {table!r}")
        async with self._write():
            cur = await self.conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff_ts,))
        return cur.rowcount or 0

    # ---------- alerts ----------

    async def insert_alert(
        self,
        *,
        rule_id: str,
        ts: int,
        payload: dict[str, Any],
        channel: str,
        delivered: bool,
        delivery_error: str | None = None,
    ) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "INSERT INTO alerts (rule_id, ts, payload, channel, delivered, delivery_error) VALUES (?,?,?,?,?,?)",
                (rule_id, ts, json.dumps(payload, separators=(",", ":")), channel, 1 if delivered else 0, delivery_error),
            )
        return int(cur.lastrowid or 0)

    async def last_alert_ts(self, rule_id: str) -> int | None:
        cur = await self.conn.execute("SELECT MAX(ts) FROM alerts WHERE rule_id = ?", (rule_id,))
        row = await cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None

    async def last_alerts_with_prefix(self, prefix: str) -> list[dict[str, Any]]:
        """The newest stored row (rule_id, ts, payload) of every rule whose id starts with ``prefix``."""
        cur = await self.conn.execute(
            "SELECT rule_id, ts, payload FROM alerts WHERE id IN "
            "(SELECT MAX(id) FROM alerts WHERE substr(rule_id, 1, ?) = ? GROUP BY rule_id)",
            (len(prefix), prefix),
        )
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["payload"] = json.loads(d["payload"])
            except (TypeError, ValueError, RecursionError):  # RecursionError: ~10000 levels failed every alerts tick (item 358)
                d["payload"] = None
            out.append(d)
        return out

    async def journal_insert(
        self,
        *,
        opened_ts: int,
        symbol: str,
        side: str,
        size: float,
        entry: float,
        stop: float | None = None,
        target: float | None = None,
        thesis: str | None = None,
        tags: list[str] | None = None,
    ) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "INSERT INTO journal (opened_ts, symbol, side, size, entry, stop, target, thesis, tags, status) "
                "VALUES (?,?,?,?,?,?,?,?,?, 'open')",
                (opened_ts, symbol, side, float(size), float(entry), stop, target, thesis, json.dumps(tags or [])),
            )
        return int(cur.lastrowid or 0)

    async def journal_update_close(
        self,
        trade_id: int,
        *,
        closed_ts: int,
        status: str,
        exit_: float | None,
        outcome: str | None,
        pnl: float | None,
        r_multiple: float | None,
        note: str | None,
    ) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE journal SET closed_ts = ?, status = ?, exit = ?, outcome = ?, pnl = ?, r_multiple = ?, note = ? WHERE id = ?",
                (closed_ts, status, exit_, outcome, pnl, r_multiple, note, trade_id),
            )
        return cur.rowcount or 0

    async def journal_get(self, trade_id: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM journal WHERE id = ?", (trade_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        return _parse_journal_row(dict(row))

    async def journal_list(
        self,
        *,
        status: str | None = None,
        symbol: str | None = None,
        tag: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if symbol:
            where.append("symbol = ?")
            params.append(symbol)
        if tag:
            where.append(_TAG_MATCH)
            params.append(tag)
        sql = "SELECT * FROM journal"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY opened_ts DESC LIMIT ?"
        params.append(limit)
        cur = await self.conn.execute(sql, params)
        rows = await cur.fetchall()
        return [_parse_journal_row(dict(r)) for r in rows]

    # ---------- carry_paper (paper perp-perp carry pairs, local bookkeeping only) ----------

    async def carry_paper_insert(self, **f: Any) -> int:
        cols = (
            "opened_ts base symbol long_venue short_venue qty notional_usd long_entry short_entry entry_trailing_spread_apr "
            "entry_current_spread_apr leverage stop_move lookback_days exit_apr slippage note"
        ).split()
        f.setdefault("slippage", 0.0005)
        vals = [f.get(c) for c in cols]
        cols += ["entry_flags", "entry_tradable", "tags"]
        tradable = f.get("entry_tradable")
        vals += [json.dumps(f.get("entry_flags") or []), None if tradable is None else int(bool(tradable)), json.dumps(f.get("tags") or [])]
        async with self._write():
            cur = await self.conn.execute(
                f"INSERT INTO carry_paper ({', '.join(cols)}, status) VALUES ({', '.join('?' * len(cols))}, 'open')", vals
            )
        return int(cur.lastrowid or 0)

    async def carry_paper_get(self, trade_id: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM carry_paper WHERE id = ?", (trade_id,))
        row = await cur.fetchone()
        return _parse_carry_paper_row(dict(row)) if row else None

    async def carry_paper_list(self, *, status: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        sql = "SELECT * FROM carry_paper" + (" WHERE status = ?" if status else "") + " ORDER BY opened_ts DESC, id DESC LIMIT ?"
        cur = await self.conn.execute(sql, [status, limit] if status else [limit])
        return [_parse_carry_paper_row(dict(r)) for r in await cur.fetchall()]

    async def carry_paper_close(
        self,
        trade_id: int,
        *,
        status: str,
        closed_ts: int,
        exit_reason: str,
        long_exit: float | None = None,
        short_exit: float | None = None,
        funding_pnl: float | None = None,
        price_pnl: float | None = None,
        costs: float | None = None,
        pnl_usd: float | None = None,
        return_on_notional: float | None = None,
        max_up: float | None = None,
        max_down: float | None = None,
        stopped: bool = False,
        stop_ts: int | None = None,
        journal: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> int:
        """Claim an open pair with one conditional UPDATE (``WHERE status='open'``) and, when ``journal`` is given,
        write its mirror row in the same transaction. Returns 1 when this call closed the pair, 0 when it was no
        longer open (nothing is written).

        The claim itself is atomic, so a pair is never closed twice. :meth:`_write` serialises this call against every
        other write method of this store, so no other task's write lands between the UPDATE and the commit, and any
        error or cancellation rolls the whole transaction back. Raw statements on ``conn`` that skip the lock are not
        isolated."""
        async with self._write() as conn:
            cur = await conn.execute(
                "UPDATE carry_paper SET status = ?, closed_ts = ?, stop_ts = ?, exit_reason = ?, long_exit = ?, short_exit = ?,"
                " funding_pnl = ?, price_pnl = ?, costs = ?, pnl_usd = ?, return_on_notional = ?, max_up = ?, max_down = ?,"
                " stopped = ?, note = COALESCE(?, note) WHERE id = ? AND status = 'open'",
                (
                    status, closed_ts, stop_ts, exit_reason, long_exit, short_exit, funding_pnl, price_pnl, costs, pnl_usd,
                    return_on_notional, max_up, max_down, 1 if stopped else 0, note, trade_id,
                ),
            )  # fmt: skip
            if not cur.rowcount:
                return 0  # no row matched: the commit in _write() has nothing to publish
            if journal is not None:
                j = await conn.execute(
                    "INSERT INTO journal (opened_ts, closed_ts, symbol, side, size, entry, thesis, tags, status, exit, outcome,"
                    " pnl, r_multiple, note) VALUES (?,?,?,?,?,?,?,?, 'closed', ?,?,?, NULL, ?)",
                    (
                        journal["opened_ts"], closed_ts, journal["symbol"], journal["side"], journal["size"], journal["entry"],
                        journal["thesis"], json.dumps(journal["tags"]), journal["exit"], journal["outcome"], journal["pnl"],
                        note,
                    ),
                )  # fmt: skip
                await conn.execute("UPDATE carry_paper SET journal_id = ? WHERE id = ?", (j.lastrowid, trade_id))
            return 1

    # ---------- rec_paper (paper trades of the assistant's option recommendations, bookkeeping only) ----------

    async def rec_paper_insert(self, **f: Any) -> int:
        cols = (
            "opened_ts currency structure expiry_ts spot forward t_years premium_per_btc entry_fees_per_btc max_loss_per_btc "
            "risk_basis size_btc deposit_usd risk_pct risk_usd note method_mean_pct method_q05_pct regime trigger"
        ).split()
        vals = [f.get(c) for c in cols]
        cols += ["legs", "within_risk", "label", "source"]
        vals += [json.dumps(f["legs"]), int(bool(f["within_risk"])), f.get("label") or "hypothesis", f.get("source") or "manual"]
        async with self._write():
            cur = await self.conn.execute(
                f"INSERT INTO rec_paper ({', '.join(cols)}, status) VALUES ({', '.join('?' * len(cols))}, 'open')", vals
            )
        return int(cur.lastrowid or 0)

    async def rec_paper_list(self, *, status: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rec_paper" + (" WHERE status = ?" if status else "") + " ORDER BY opened_ts DESC, id DESC LIMIT ?"
        cur = await self.conn.execute(sql, [status, limit] if status else [limit])
        rows = [_parse_json_cols(dict(r), ("legs",)) for r in await cur.fetchall()]
        for row in rows:
            row["within_risk"] = bool(row["within_risk"])
        return rows

    async def rec_paper_get(self, trade_id: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM rec_paper WHERE id = ?", (trade_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        out = _parse_json_cols(dict(row), ("legs",))
        out["within_risk"] = bool(out["within_risk"])
        return out

    async def rec_paper_settle(
        self,
        trade_id: int,
        *,
        settled_ts: int,
        delivery_price: float,
        pnl_usd: float,
        pnl_pct_spot: float,
        r_worst_case: float | None,
        r_study: float | None,
    ) -> int:
        """Settle an open paper trade with one conditional UPDATE; 1 when this call settled it, 0 when it was not open."""
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE rec_paper SET status = 'settled', settled_ts = ?, delivery_price = ?, pnl_usd = ?, pnl_pct_spot = ?,"
                " r_worst_case = ?, r_study = ? WHERE id = ? AND status = 'open'",
                (settled_ts, delivery_price, pnl_usd, pnl_pct_spot, r_worst_case, r_study, trade_id),
            )
        return int(cur.rowcount or 0)

    # ---------- forecast_log (the assistant's daily risk-neutral range forecasts, scored at delivery) ----------

    _FORECAST_COLS = tuple("day issued_ts asset kind expiry_ts spot forward atm_iv t_years lo hi prob ref_prob rv30 prob_rv".split())

    async def forecast_insert_many(self, rows: list[dict[str, Any]]) -> int:
        """Insert forecasts in one commit; a (day, asset, kind) already stored is skipped. Returns the rows written."""
        cols = [*self._FORECAST_COLS, "covered"]
        sql = f"INSERT OR IGNORE INTO forecast_log ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        n = 0
        async with self._write():
            for row in rows:
                cur = await self.conn.execute(sql, [*(row.get(c) for c in self._FORECAST_COLS), int(bool(row.get("covered")))])
                n += int(cur.rowcount or 0)
        return n

    async def forecast_has_day(self, day: str, asset: str) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM forecast_log WHERE day = ? AND asset = ? LIMIT 1", (day, asset))
        return await cur.fetchone() is not None

    async def forecast_list(self, *, status: str | None = None, asset: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        for col, v in (("status", status), ("asset", asset)):
            if v:
                where.append(f"{col} = ?")
                params.append(v)
        sql = (
            "SELECT * FROM forecast_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY issued_ts DESC, id DESC LIMIT ?"
        )
        cur = await self.conn.execute(sql, [*params, limit])
        rows = [dict(r) for r in await cur.fetchall()]
        for row in rows:
            row["covered"] = bool(row["covered"])
        return rows

    async def forecast_settle(
        self, row_id: int, *, settled_ts: int, delivery_price: float, outcome: int, brier: float, brier_rv: float | None = None
    ) -> int:
        """Settle an open forecast with one conditional UPDATE; 1 when this call settled it, 0 when it was not open."""
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE forecast_log SET status = 'settled', settled_ts = ?, delivery_price = ?, outcome = ?, brier = ?, brier_rv = ?"
                " WHERE id = ? AND status = 'open'",
                (settled_ts, delivery_price, outcome, brier, brier_rv, row_id),
            )
        return int(cur.rowcount or 0)

    # ---------- radar_surface (daily Deribit surface at 19:00 UTC for the assistant's radar) ----------

    async def radar_insert(self, row: dict[str, Any]) -> int:
        """Insert one `analytics.radar.radar_row` (plus ``asset``, ``created_ts``); a stored (day, asset) is kept. Returns 0/1."""
        atm = row.get("atm") or {}
        vals = (
            row["day"],
            row["asset"],
            int(row["ts"]),
            float(row["spot"]),
            atm.get("7"),
            atm.get("30"),
            atm.get("90"),
            atm.get("180"),
            row.get("put_skew_25"),
            row.get("rr_25"),
            json.dumps(row.get("smile") or {}),
            json.dumps(row.get("expiries") or []),
            int(row.get("n_prints") or 0),
            row["method"],
            int(row["created_ts"]),
        )
        async with self._write():
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO radar_surface (day, asset, ts, spot, atm_7d, atm_30d, atm_90d, atm_180d, put_skew_25, rr_25,"
                " smile, expiries, n_prints, method, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                vals,
            )
        return int(cur.rowcount or 0)

    async def radar_days(self, asset: str, *, since: str = "") -> set[str]:
        """Stored days (YYYY-MM-DD) of an asset on or after ``since``."""
        cur = await self.conn.execute("SELECT day FROM radar_surface WHERE asset = ? AND day >= ?", (asset, since))
        return {r[0] for r in await cur.fetchall()}

    async def radar_list(self, asset: str, *, since: str = "", limit: int = 1000) -> list[dict[str, Any]]:
        """Rows of an asset on or after ``since``, oldest first; ``smile`` and ``expiries`` decoded from JSON (None when a
        cell is not valid JSON or nests too deep to parse: one such row hid the whole archive from the snapshot, item 358)."""
        cur = await self.conn.execute(
            "SELECT * FROM (SELECT * FROM radar_surface WHERE asset = ? AND day >= ? ORDER BY day DESC LIMIT ?) ORDER BY day",
            (asset, since, limit),
        )
        return [_parse_json_cols(dict(r), ("smile", "expiries")) for r in await cur.fetchall()]

    # ---------- cycle_regime_log (daily cycle regime journal, IDEA-20261028-btc-cycle-regime-gauge step 2) ----------

    CYCLE_REGIME_LOG_COLUMNS = (
        "date base state trend trend_confirmed close perp_close sma365 price_to_sma sma_slope_30d drawdown_365d "
        "dist_30d_low rsi14 basis7 funding7 premium7 components missing version created_ts"
    ).split()

    async def cycle_regime_log_insert(self, row: dict[str, Any]) -> int:
        """Insert one `analytics.cycle_regime_journal.log_row`; a stored (date, base) is never replaced. Returns 0/1."""
        cols = self.CYCLE_REGIME_LOG_COLUMNS
        async with self._write():
            cur = await self.conn.execute(
                f"INSERT OR IGNORE INTO cycle_regime_log ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [row.get(c) for c in cols],
            )
        return int(cur.rowcount or 0)

    async def cycle_regime_log_dates(self, base: str, *, since: str = "") -> set[str]:
        """Stored dates (YYYY-MM-DD) of a base on or after ``since``."""
        cur = await self.conn.execute("SELECT date FROM cycle_regime_log WHERE base = ? AND date >= ?", (base, since))
        return {r[0] for r in await cur.fetchall()}

    async def cycle_regime_log_rows(self, base: str, *, since: str = "") -> list[dict[str, Any]]:
        """Rows of a base on or after ``since``, oldest first; ``components`` decoded from JSON."""
        cur = await self.conn.execute("SELECT * FROM cycle_regime_log WHERE base = ? AND date >= ? ORDER BY date", (base, since))
        return [_parse_json_cols(dict(r), ("components",)) for r in await cur.fetchall()]

    # ---------- trade_plan (the assistant's trade plans, scored on candles; bookkeeping only) ----------

    async def plan_insert(self, **f: Any) -> int:
        cols = ("created_ts exchange symbol instrument side entry_type entry stop target expires_ts verdict thesis rec_paper_id").split()
        vals = [f.get(c) for c in cols]
        cols += ["rules", "tags"]
        vals += [json.dumps(f.get("rules") or {}), json.dumps(f.get("tags") or [])]
        async with self._write():
            cur = await self.conn.execute(
                f"INSERT INTO trade_plan ({', '.join(cols)}, status) VALUES ({', '.join('?' * len(cols))}, 'open')", vals
            )
        return int(cur.lastrowid or 0)

    async def plan_get(self, plan_id: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM trade_plan WHERE id = ?", (plan_id,))
        row = await cur.fetchone()
        return _parse_json_cols(dict(row), ("rules", "tags")) if row else None

    async def plan_list(
        self,
        *,
        status: str | None = None,
        verdict: str | None = None,
        tag: str | None = None,
        symbol: str | None = None,
        limit: int = 500,
        exclude_tag: str | None = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        for col, v in (("status", status), ("verdict", verdict), ("symbol", symbol)):
            if v:
                where.append(f"{col} = ?")
                params.append(v)
        if tag:
            where.append(_TAG_MATCH)
            params.append(tag)
        if exclude_tag:
            where.append(f"NOT {_TAG_MATCH}")
            params.append(exclude_tag)
        sql = "SELECT * FROM trade_plan" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY created_ts DESC, id DESC LIMIT ?"
        cur = await self.conn.execute(sql, [*params, limit])
        return [_parse_json_cols(dict(r), ("rules", "tags")) for r in await cur.fetchall()]

    async def plan_set_fill(self, plan_id: int, *, filled_ts: int, fill: float, timeframe: str) -> int:
        """Record the paper fill of a plan that is still open."""
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE trade_plan SET filled_ts = ?, fill = ?, timeframe = ? WHERE id = ? AND status = 'open'",
                (filled_ts, fill, timeframe, plan_id),
            )
        return int(cur.rowcount or 0)

    async def plan_resolve(
        self,
        plan_id: int,
        *,
        outcome: str,
        resolved_ts: int,
        filled_ts: int | None,
        fill: float | None,
        exit_: float | None,
        r_result: float | None,
        timeframe: str | None,
        note: str | None,
    ) -> int:
        """Resolve an open plan with one conditional UPDATE; 1 when this call resolved it, 0 when it was not open."""
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE trade_plan SET status = 'resolved', outcome = ?, resolved_ts = ?, filled_ts = ?, fill = ?, exit = ?,"
                " r_result = ?, timeframe = ?, resolve_note = ? WHERE id = ? AND status = 'open'",
                (outcome, resolved_ts, filled_ts, fill, exit_, r_result, timeframe, note, plan_id),
            )
        return int(cur.rowcount or 0)

    async def plan_link_journal(self, plan_id: int, journal_id: int) -> int:
        async with self._write():
            cur = await self.conn.execute("UPDATE trade_plan SET journal_id = ? WHERE id = ?", (journal_id, plan_id))
        return int(cur.rowcount or 0)

    # ---------- cp_*: forward paper engine for the carry strategies (bookkeeping only, no orders) ----------

    async def cp_cycle_get(self, strategy: str, cycle_ts: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM cp_cycle WHERE strategy = ? AND cycle_ts = ?", (strategy, cycle_ts))
        row = await cur.fetchone()
        return _parse_json_cols(dict(row), ("payload",)) if row else None

    async def cp_cycles(self, strategy: str, limit: int = 200, *, status: str | None = None) -> list[dict[str, Any]]:
        """Cycles newest first; ``status`` ('done' / 'skipped') filters before the limit."""
        sql = "SELECT * FROM cp_cycle WHERE strategy = ?" + (" AND status = ?" if status else "") + " ORDER BY cycle_ts DESC LIMIT ?"
        cur = await self.conn.execute(sql, (strategy, status, limit) if status else (strategy, limit))
        return [_parse_json_cols(dict(r), ("payload",)) for r in await cur.fetchall()]

    async def cp_positions(self, strategy: str, status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM cp_position WHERE strategy = ?" + (" AND status = ?" if status else "") + " ORDER BY opened_ts, trade_id LIMIT ?"
        )
        cur = await self.conn.execute(sql, [strategy, status, limit] if status else [strategy, limit])
        return [_parse_json_cols(dict(r), ("state", "trade")) for r in await cur.fetchall()]

    async def cp_logs(
        self, strategy: str, kind: str, *, trade_id: str | None = None, cycle_ts: int | None = None, limit: int | None = 5000
    ) -> list[dict[str, Any]]:
        """Log rows oldest first; ``limit=None`` reads all of them (for aggregates over the whole history)."""
        sql = "SELECT * FROM cp_log WHERE strategy = ? AND kind = ?"
        args: list[Any] = [strategy, kind]
        if trade_id:
            sql += " AND trade_id = ?"
            args.append(trade_id)
        if cycle_ts is not None:
            sql += " AND cycle_ts = ?"
            args.append(cycle_ts)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        cur = await self.conn.execute(sql, args)
        return [_parse_json_cols(dict(r), ("payload",)) for r in await cur.fetchall()]

    async def cp_latest_marks(self, strategy: str) -> list[dict[str, Any]]:
        """The latest 'mark' row (highest id) of every trade of a strategy, ordered by id; no row-count cap."""
        cur = await self.conn.execute(
            "SELECT l.* FROM cp_log l JOIN (SELECT MAX(id) AS id FROM cp_log WHERE strategy = ? AND kind = 'mark' GROUP BY trade_id) m"
            " ON l.id = m.id ORDER BY l.id",
            (strategy,),
        )
        return [_parse_json_cols(dict(r), ("payload",)) for r in await cur.fetchall()]

    async def cp_log_add(self, logs: list[dict[str, Any]]) -> int:
        """Append log rows outside a cycle commit (e.g. a failed attempt)."""
        if not logs:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT INTO cp_log (strategy, cycle_ts, kind, trade_id, payload) VALUES (?,?,?,?,?)",
                [(x["strategy"], x["cycle_ts"], x["kind"], x.get("trade_id"), json.dumps(x["payload"])) for x in logs],
            )
        return len(logs)

    async def cp_cycle_commit(self, cycle: dict[str, Any], positions: list[dict[str, Any]], logs: list[dict[str, Any]]) -> bool:
        """Write one engine cycle in a single transaction: the cycle row, position upserts (a closed position may
        carry a ``journal`` mirror row), and log rows. Returns False, writing nothing, when the cycle already exists.
        Runs in :meth:`_write`: any error or cancellation rolls the whole cycle back."""
        async with self._write() as conn:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO cp_cycle (strategy, cycle_ts, status, reason, started_ms, finished_ms, git_sha, params_hash, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    cycle["strategy"], cycle["cycle_ts"], cycle["status"], cycle.get("reason"), cycle.get("started_ms"),
                    cycle.get("finished_ms"), cycle.get("git_sha"), cycle.get("params_hash"), json.dumps(cycle.get("payload") or {}),
                ),
            )  # fmt: skip
            if not cur.rowcount:
                return False  # the cycle exists: nothing was inserted, the commit in _write() publishes nothing
            for p in positions:
                journal_id = None
                j = p.get("journal")
                if j is not None:
                    jc = await conn.execute(
                        "INSERT INTO journal (opened_ts, closed_ts, symbol, side, size, entry, thesis, tags, status, exit, outcome,"
                        " pnl, r_multiple, note) VALUES (?,?,?,?,?,?,?,?, 'closed', ?,?,?, NULL, NULL)",
                        (
                            j["opened_ts"], j["closed_ts"], j["symbol"], j["side"], j["size"], j["entry"], j["thesis"],
                            json.dumps(j["tags"]), j["exit"], j["outcome"], j["pnl"],
                        ),
                    )  # fmt: skip
                    journal_id = jc.lastrowid
                await conn.execute(
                    "INSERT INTO cp_position (trade_id, strategy, symbol, status, opened_ts, closed_ts, slot_notional, state, trade,"
                    " exit_reason, journal_id) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(trade_id) DO UPDATE SET status = excluded.status,"
                    " closed_ts = excluded.closed_ts, state = excluded.state, trade = excluded.trade, exit_reason = excluded.exit_reason,"
                    " journal_id = COALESCE(excluded.journal_id, journal_id)",
                    (
                        p["trade_id"], p["strategy"], p["symbol"], p["status"], p["opened_ts"], p.get("closed_ts"), p["slot_notional"],
                        json.dumps(p["state"]), json.dumps(p["trade"]) if p.get("trade") is not None else None, p.get("exit_reason"),
                        journal_id,
                    ),
                )  # fmt: skip
            if logs:
                await conn.executemany(
                    "INSERT INTO cp_log (strategy, cycle_ts, kind, trade_id, payload) VALUES (?,?,?,?,?)",
                    [(x["strategy"], x["cycle_ts"], x["kind"], x.get("trade_id"), json.dumps(x["payload"])) for x in logs],
                )
            return True

    async def cp_funding_state(self, venue: str, symbol: str) -> dict[str, int] | None:
        """Cached funding history of one symbol: ``covered_from`` / ``covered_to`` and the newest stored payment ``last_ts``."""
        cur = await self.conn.execute("SELECT covered_from, covered_to FROM cp_funding_cov WHERE venue = ? AND symbol = ?", (venue, symbol))
        cov = await cur.fetchone()
        if cov is None:
            return None
        cur = await self.conn.execute("SELECT MAX(ts) AS m FROM cp_funding WHERE venue = ? AND symbol = ?", (venue, symbol))
        last = await cur.fetchone()
        return {
            "covered_from": int(cov["covered_from"]),
            "covered_to": int(cov["covered_to"]),
            "last_ts": int(last["m"]) if last and last["m"] else 0,
        }

    async def cp_funding_rows(self, venue: str, symbol: str, since: int, until: int) -> list[tuple[int, float]]:
        cur = await self.conn.execute(
            "SELECT ts, rate FROM cp_funding WHERE venue = ? AND symbol = ? AND ts >= ? AND ts <= ? ORDER BY ts",
            (venue, symbol, since, until),
        )
        return [(int(r["ts"]), float(r["rate"])) for r in await cur.fetchall()]

    async def cp_funding_put(
        self, venue: str, symbol: str, rows: list[tuple[int, float]], *, covered_from: int | None, covered_to: int | None
    ) -> None:
        """Store payments (idempotent). ``covered_*`` None leaves the coverage unchanged (an incomplete fetch)."""
        async with self._write():  # under _tx_lock: do not commit another task's half-built transaction
            if rows:
                await self.conn.executemany(
                    "INSERT OR REPLACE INTO cp_funding (venue, symbol, ts, rate) VALUES (?,?,?,?)",
                    [(venue, symbol, ts, r) for ts, r in rows],
                )
            if covered_from is not None and covered_to is not None:
                await self.conn.execute(
                    "INSERT INTO cp_funding_cov (venue, symbol, covered_from, covered_to) VALUES (?,?,?,?) ON CONFLICT(venue, symbol)"
                    " DO UPDATE SET covered_from = MIN(covered_from, excluded.covered_from),"
                    " covered_to = MAX(covered_to, excluded.covered_to)",
                    (venue, symbol, covered_from, covered_to),
                )

    # ---------- rules (DSL) ----------

    async def rule_insert(
        self,
        *,
        name: str,
        expr: str,
        message: str | None,
        cooldown_seconds: int,
        enabled: bool,
        created_ts: int,
    ) -> int:
        async with self._write():  # a duplicate name raises IntegrityError and is rolled back
            cur = await self.conn.execute(
                "INSERT INTO rules (name, enabled, expr, message, cooldown_seconds, created_ts) VALUES (?,?,?,?,?,?)",
                (name, 1 if enabled else 0, expr, message, int(cooldown_seconds), int(created_ts)),
            )
        return int(cur.lastrowid or 0)

    async def rule_get(self, rule_id: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        return _parse_rule_row(dict(row))

    async def rule_set_enabled(self, rule_id: int, enabled: bool, *, ts: int) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE rules SET enabled = ?, disabled_ts = ? WHERE id = ?",
                (1 if enabled else 0, (None if enabled else ts), rule_id),
            )
        return cur.rowcount or 0

    async def rule_delete(self, rule_id: int) -> int:
        async with self._write():
            cur = await self.conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
        return cur.rowcount or 0

    async def rules_list(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY name"
        cur = await self.conn.execute(sql)
        return [_parse_rule_row(dict(r)) for r in await cur.fetchall()]

    # ---------- events (macro calendar) ----------

    async def event_insert(
        self,
        *,
        ts: int,
        kind: str,
        label: str,
        impact: str = "medium",
        meta: dict[str, Any] | None = None,
        ignore_duplicate: bool = True,
    ) -> int:
        """Insert one event. With ``ignore_duplicate`` (default) the UNIQUE
        (ts, kind, label) constraint drops repeats silently; returns the row's
        id if inserted, else 0."""
        verb = "INSERT OR IGNORE" if ignore_duplicate else "INSERT"
        async with self._write():
            cur = await self.conn.execute(
                f"{verb} INTO events (ts, kind, label, impact, meta) VALUES (?,?,?,?,?)",
                (int(ts), kind, label, impact, json.dumps(meta) if meta else None),
            )
        # `lastrowid` sticks around across INSERT OR IGNORE no-ops, so gate on rowcount.
        return int(cur.lastrowid or 0) if (cur.rowcount or 0) > 0 else 0

    async def events_insert_many(self, rows: list[dict[str, Any]]) -> int:
        """Bulk upsert with UNIQUE-based idempotency. Returns the number of
        new rows (SQLite's ``total_changes`` delta)."""
        if not rows:
            return 0
        payload = []
        for r in rows:
            try:
                payload.append(
                    (
                        int(r["ts"]),
                        str(r["kind"]),
                        str(r["label"]),
                        str(r.get("impact") or "medium"),
                        json.dumps(r["meta"]) if r.get("meta") else None,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        async with self._write():
            before = self.conn.total_changes
            await self.conn.executemany(
                "INSERT OR IGNORE INTO events (ts, kind, label, impact, meta) VALUES (?,?,?,?,?)",
                payload,
            )
        return self.conn.total_changes - before

    async def events_list(
        self,
        *,
        kind: str | None = None,
        impact: str | None = None,
        since_ts: int | None = None,
        until_ts: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if impact:
            where.append("impact = ?")
            params.append(impact)
        if since_ts is not None:
            where.append("ts >= ?")
            params.append(int(since_ts))
        if until_ts is not None:
            where.append("ts <= ?")
            params.append(int(until_ts))
        sql = "SELECT id, ts, kind, label, impact, meta FROM events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts LIMIT ?"
        params.append(int(limit))
        cur = await self.conn.execute(sql, params)
        rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            m = d.get("meta")
            if isinstance(m, str):
                try:
                    d["meta"] = json.loads(m)
                except (TypeError, ValueError, RecursionError):  # RecursionError: ~10000 levels raised out of events_* (item 358)
                    pass
            out.append(d)
        return out

    async def event_count(self, kind: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM events"
        params: list[Any] = []
        if kind:
            sql += " WHERE kind = ?"
            params.append(kind)
        cur = await self.conn.execute(sql, params)
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    # ---------- ohlcv history ----------

    async def insert_ohlcv_batch(self, venue: str, symbol: str, timeframe: str, bars: list[Any]) -> int:
        """Insert ccxt-shaped bars ``[[ts_ms, o, h, l, c, v], ...]``. Idempotent per
        (venue, symbol, timeframe, ts) — later rows for the same ts replace earlier ones.
        """
        if not bars:
            return 0
        payload = []
        for b in bars:
            if isinstance(b, (list, tuple)) and len(b) >= 6:
                payload.append((venue, symbol, timeframe, int(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])))
            elif isinstance(b, dict) and "close" in b:
                payload.append(
                    (
                        venue,
                        symbol,
                        timeframe,
                        int(b.get("ts") or b.get("timestamp") or 0),
                        float(b.get("open") or b["close"]),
                        float(b.get("high") or b["close"]),
                        float(b.get("low") or b["close"]),
                        float(b["close"]),
                        float(b.get("volume") or 0.0),
                    )
                )
        if not payload:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT OR REPLACE INTO ohlcv_hist (venue, symbol, timeframe, ts, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def ohlcv_range(
        self,
        *,
        venue: str,
        symbol: str,
        timeframe: str,
        since_ts: int = 0,
        until_ts: int | None = None,
        limit: int | None = None,
        newest: bool = False,
    ) -> list[dict[str, Any]]:
        """Bars in ascending `ts` order. With `newest=True`, `limit` keeps the latest bars instead of the oldest."""
        where = ["venue = ?", "symbol = ?", "timeframe = ?", "ts >= ?"]
        params: list[Any] = [venue, symbol, timeframe, since_ts]
        if until_ts is not None:
            where.append("ts <= ?")
            params.append(until_ts)
        order = "DESC" if newest else "ASC"
        sql = "SELECT ts, open, high, low, close, volume FROM ohlcv_hist WHERE " + " AND ".join(where) + f" ORDER BY ts {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        cur = await self.conn.execute(sql, params)
        rows = await cur.fetchall()
        out = [dict(r) for r in rows]
        if newest:
            out.reverse()
        return out

    async def ohlcv_last_ts(self, venue: str, symbol: str, timeframe: str) -> int | None:
        cur = await self.conn.execute(
            "SELECT MAX(ts) FROM ohlcv_hist WHERE venue = ? AND symbol = ? AND timeframe = ?",
            (venue, symbol, timeframe),
        )
        row = await cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None

    # ---------- liquidations ----------

    async def insert_liquidations(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload = [
            (
                int(r["ts"]),
                r["venue"],
                r["symbol"],
                r["side"],
                float(r["qty"]),
                float(r["price"]),
                float(r["notional_usd"]),
                # Binance: 'z' / 'q' (COIN-M: 'z:coinm' / 'q:coinm', converted from contracts); NULL = not marked
                # (other venues, Binance rows of the old parser)
                r.get("qty_src"),
            )
            for r in rows
        ]
        async with self._write():
            await self.conn.executemany(
                "INSERT INTO liquidations (ts, venue, symbol, side, qty, price, notional_usd, qty_src) VALUES (?,?,?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def add_liquidation_stream_hours(self, exchange: str, hours: Mapping[int, Mapping[str, float]]) -> int:
        """Add the hourly connection tallies of one liquidation stream (StreamStats.take_hours: UTC hour start ->
        connected_s / frames / rows / failures / reconnects) to ``liquidation_stream_hour``; an existing hour is summed,
        not replaced. Returns the number of hours written."""
        payload = [
            (
                exchange,
                int(hour),
                float(b.get("connected_s", 0)),
                int(b.get("frames", 0)),
                int(b.get("rows", 0)),
                int(b.get("failures", 0)),
                int(b.get("reconnects", 0)),
            )
            for hour, b in sorted(hours.items())
        ]
        if not payload:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT INTO liquidation_stream_hour (exchange, hour_ts, connected_s, frames, rows, failures, reconnects)"
                " VALUES (?,?,?,?,?,?,?) ON CONFLICT(exchange, hour_ts) DO UPDATE SET"
                " connected_s = connected_s + excluded.connected_s, frames = frames + excluded.frames,"
                " rows = rows + excluded.rows, failures = failures + excluded.failures,"
                " reconnects = reconnects + excluded.reconnects",
                payload,
            )
        return len(payload)

    # ---------- order-book walls (collector/book_walls.py) ----------

    BOOK_WALL_COLUMNS = (
        "venue", "symbol", "side", "price", "open_ms", "close_ms", "size_open", "size_max", "size_end", "threshold",
        "dist_open", "dist_min", "dist_close", "mid_close", "traded", "reason", "gaps",
    )  # fmt: skip
    BOOK_DEPTH_COLUMNS = (
        "venue", "symbol", "ts", "mid", "spread", "bid_05", "bid_1", "bid_2", "ask_05", "ask_1", "ask_2",
        "bid_view", "ask_view", "walls_bid", "walls_ask", "gaps", "short_walls",
    )  # fmt: skip

    async def insert_book_wall_events(self, rows: list[Mapping[str, Any]]) -> int:
        """Closed walls (analytics.book_walls.EVENT_KEYS) into ``book_wall_event``; returns the rows written."""
        if not rows:
            return 0
        payload = [tuple(r.get(c) for c in self.BOOK_WALL_COLUMNS) for r in rows]
        async with self._write():
            await self.conn.executemany(
                "INSERT INTO book_wall_event (venue, symbol, side, price, open_ms, close_ms, size_open, size_max, size_end,"
                " threshold, dist_open, dist_min, dist_close, mid_close, traded, reason, gaps)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                payload,
            )
        return len(payload)

    async def insert_book_depth(self, rows: list[Mapping[str, Any]]) -> int:
        """Minute depth rows into ``book_depth_minute`` (no open-walls snapshot; see ``insert_book_minutes``)."""
        n, _ = await self.insert_book_minutes(rows, [])
        return n

    BOOK_WALL_OPEN_COLUMNS = (
        "venue", "symbol", "ts", "side", "price", "open_ms", "size_open", "size_max", "size_now", "threshold", "dist_now", "gaps",
        "state_ms",
    )  # fmt: skip

    async def insert_book_minutes(
        self, depth: list[Mapping[str, Any]], walls_open: list[Mapping[str, Any]]
    ) -> tuple[int, Exception | None]:
        """Minute depth rows into ``book_depth_minute`` and the open walls of the same book states into ``book_wall_open``,
        in ONE transaction, so no process (a restart after a kill) ever sees one without the other (critic review
        2026-12-29, blocker 1: two commits let a restart inside the minute mix two book states). Returns (depth rows
        given, the snapshot's error or None). A snapshot row without ``state_ms`` stores NULL there.

        A minute already stored (the collector restarted inside it) keeps its first book state and adds the new row's
        ``gaps`` and ``short_walls``: replacing it lost the counts of the earlier stretch (critic bench 06.12; the walls
        test reads these counters). Its snapshot is skipped for the same reason (the minute keeps the walls of its first
        state); a repeated snapshot row is ignored. The snapshot goes first, under a SAVEPOINT: a failed snapshot
        statement is rolled back alone and returned, and the depth rows are still written. Any other error or a cancel
        rolls back both and raises; so does a snapshot error that already rolled back the whole transaction (its own
        error is raised, not the lost savepoint's)."""
        if not depth and not walls_open:
            return 0, None
        error: Exception | None = None
        async with self._write() as conn:
            if not conn.in_transaction:
                # The legacy sqlite3 mode opens no transaction before SAVEPOINT, and RELEASE of an outermost savepoint
                # commits: without this BEGIN the snapshot would be its own commit again.
                await conn.execute("BEGIN IMMEDIATE")
            if walls_open:
                payload = [
                    (*(r.get(c) for c in self.BOOK_WALL_OPEN_COLUMNS), r.get("venue"), r.get("symbol"), r.get("ts")) for r in walls_open
                ]
                await conn.execute("SAVEPOINT book_wall_open")
                try:
                    await conn.executemany(
                        "INSERT OR IGNORE INTO book_wall_open (venue, symbol, ts, side, price, open_ms, size_open, size_max,"
                        " size_now, threshold, dist_now, gaps, state_ms) SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?"
                        " WHERE NOT EXISTS (SELECT 1 FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts = ?)",
                        payload,
                    )
                except Exception as e:  # noqa: BLE001 - the snapshot must not stop the minute rows
                    error = e
                    try:
                        await conn.execute("ROLLBACK TO book_wall_open")
                        await conn.execute("RELEASE book_wall_open")
                    except Exception as gone:
                        # The error rolled back the whole transaction (disk full, RAISE(ROLLBACK)) and the savepoint
                        # with it: raise the real cause, not "no such savepoint" (review 2026-12-29, finding 6).
                        raise e from gone
                else:
                    await conn.execute("RELEASE book_wall_open")
            if depth:
                await conn.executemany(
                    "INSERT INTO book_depth_minute (venue, symbol, ts, mid, spread, bid_05, bid_1, bid_2, ask_05,"
                    " ask_1, ask_2, bid_view, ask_view, walls_bid, walls_ask, gaps, short_walls)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT (venue, symbol, ts) DO UPDATE SET"
                    " gaps = CASE WHEN gaps IS NULL AND excluded.gaps IS NULL THEN NULL"
                    " ELSE COALESCE(gaps, 0) + COALESCE(excluded.gaps, 0) END,"
                    " short_walls = CASE WHEN short_walls IS NULL AND excluded.short_walls IS NULL THEN NULL"
                    " ELSE COALESCE(short_walls, 0) + COALESCE(excluded.short_walls, 0) END",
                    [tuple(r.get(c) for c in self.BOOK_DEPTH_COLUMNS) for r in depth],
                )
        return len(depth), error

    async def book_wall_events(
        self, *, since_ms: int = 0, until_ms: int | None = None, venue: str | None = None, symbol: str | None = None
    ) -> list[dict[str, Any]]:
        """Stored walls closed in [since_ms, until_ms], oldest close first."""
        where, params = ["close_ms >= ?"], [int(since_ms)]
        if until_ms is not None:
            where.append("close_ms <= ?")
            params.append(int(until_ms))
        if venue:
            where.append("venue = ?")
            params.append(venue)
        if symbol:
            where.append("symbol = ?")
            params.append(symbol)
        cur = await self.conn.execute(
            "SELECT venue, symbol, side, price, open_ms, close_ms, size_open, size_max, size_end, threshold, dist_open,"
            " dist_min, dist_close, mid_close, traded, reason, gaps FROM book_wall_event WHERE "
            + " AND ".join(where)
            + " ORDER BY close_ms, id",
            params,
        )
        return [dict(r) for r in await cur.fetchall()]

    async def book_depth_rows(self, *, since_ts: int = 0, venue: str | None = None, symbol: str | None = None) -> list[dict[str, Any]]:
        """Stored minute depth rows from ``since_ts`` (unix s), oldest first."""
        where, params = ["ts >= ?"], [int(since_ts)]
        if venue:
            where.append("venue = ?")
            params.append(venue)
        if symbol:
            where.append("symbol = ?")
            params.append(symbol)
        cur = await self.conn.execute(
            "SELECT venue, symbol, ts, mid, spread, bid_05, bid_1, bid_2, ask_05, ask_1, ask_2, bid_view, ask_view,"
            " walls_bid, walls_ask, gaps, short_walls FROM book_depth_minute WHERE " + " AND ".join(where) + " ORDER BY ts, venue, symbol",
            params,
        )
        return [dict(r) for r in await cur.fetchall()]

    async def add_book_stream_hours(self, stream: str, hours: Mapping[int, Mapping[str, float]]) -> int:
        """Hourly connection tallies of one book stream ('binance:depth', ...) into ``book_stream_hour``; an existing
        hour is summed (as ``add_liquidation_stream_hours``). Returns the number of hours written."""
        payload = [
            (
                stream,
                int(hour),
                float(b.get("connected_s", 0)),
                int(b.get("frames", 0)),
                int(b.get("rows", 0)),
                int(b.get("failures", 0)),
                int(b.get("reconnects", 0)),
            )
            for hour, b in sorted(hours.items())
        ]
        if not payload:
            return 0
        async with self._write():
            await self.conn.executemany(
                "INSERT INTO book_stream_hour (stream, hour_ts, connected_s, frames, rows, failures, reconnects)"
                " VALUES (?,?,?,?,?,?,?) ON CONFLICT(stream, hour_ts) DO UPDATE SET"
                " connected_s = connected_s + excluded.connected_s, frames = frames + excluded.frames,"
                " rows = rows + excluded.rows, failures = failures + excluded.failures,"
                " reconnects = reconnects + excluded.reconnects",
                payload,
            )
        return len(payload)

    async def liquidations_in_window(
        self,
        *,
        since_ts: int,
        until_ts: int,
        venue: str | None = None,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        where = ["ts >= ?", "ts <= ?"]
        params: list[Any] = [since_ts, until_ts]
        if venue:
            where.append("venue = ?")
            params.append(venue)
        if symbol:
            where.append("symbol = ?")
            params.append(symbol)
        sql = (
            "SELECT ts, venue, symbol, side, qty, price, notional_usd, qty_src FROM liquidations WHERE "
            + " AND ".join(where)
            + " ORDER BY ts"
        )
        cur = await self.conn.execute(sql, params)
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def liquidations_last_ts(self, *, until_ts: int, venue: str | None = None) -> Any:
        """``ts`` (unix s) of the newest stored liquidation in 0 .. ``until_ts``, for one venue or all (any symbol), or
        None when there is none. Rows stamped after ``until_ts`` (clock skew, another writer) are not counted; a text or
        blob ts sorts above every number in SQLite and fails ``<=``, so the result is a number or None."""
        where = ["ts >= 0", "ts <= ?"]
        params: list[Any] = [until_ts]
        if venue:
            where.append("venue = ?")
            params.append(venue)
        cur = await self.conn.execute("SELECT MAX(ts) FROM liquidations WHERE " + " AND ".join(where), params)
        row = await cur.fetchone()
        return row[0] if row else None

    async def liquidation_stream_last_hour(self, *, until_ts: int, exchanges: Sequence[str] | None = None) -> Any:
        """Start (unix s) of the newest UTC hour in 0 .. ``until_ts`` in which ``liquidation_stream_hour`` shows an open
        connection (connected_s > 0) for ``exchanges`` (None = any; () = none, nothing is read), or None."""
        if exchanges is not None and not exchanges:
            return None
        where = ["hour_ts >= 0", "hour_ts <= ?", "typeof(connected_s) IN ('integer', 'real')", "connected_s > 0"]
        params: list[Any] = [until_ts]
        if exchanges:
            where.append(f"exchange IN ({','.join('?' * len(exchanges))})")
            params.extend(exchanges)
        cur = await self.conn.execute("SELECT MAX(hour_ts) FROM liquidation_stream_hour WHERE " + " AND ".join(where), params)
        row = await cur.fetchone()
        return row[0] if row else None

    async def liquidation_stream_window(self, *, since_ts: int, until_ts: int, exchanges: Sequence[str]) -> dict[str, Any]:
        """The connection journal of ``exchanges`` for a window (analytics.liquidation_feed.link_coverage): ``first`` =
        exchange -> its oldest hour in 0 .. ``until_ts`` (any row: where its journal starts); ``hours`` = (exchange,
        hour_ts, connected_s) of the hours that may overlap [``since_ts``, ``until_ts``] with a numeric connected_s.
        ``scripts/savage_detector.py`` ``Store.liquidation_journal`` copies this SQL (a sync read-only connection):
        change both together; ``tests/test_savage_detector.py`` runs the two on one database."""
        if not exchanges:
            return {"first": {}, "hours": []}
        marks = ",".join("?" * len(exchanges))
        cur = await self.conn.execute(
            f"SELECT exchange, MIN(hour_ts) FROM liquidation_stream_hour WHERE hour_ts >= 0 AND hour_ts <= ?"
            f" AND exchange IN ({marks}) GROUP BY exchange",
            [until_ts, *exchanges],
        )
        first = {r[0]: r[1] for r in await cur.fetchall()}
        cur = await self.conn.execute(
            "SELECT exchange, hour_ts, connected_s FROM liquidation_stream_hour WHERE hour_ts > ? AND hour_ts <= ?"
            f" AND typeof(connected_s) IN ('integer', 'real') AND exchange IN ({marks}) ORDER BY exchange, hour_ts",
            [since_ts - 3600, until_ts, *exchanges],
        )
        return {"first": first, "hours": [tuple(r) for r in await cur.fetchall()]}

    # ---------- positions ----------

    async def position_insert(
        self,
        *,
        opened_ts: int,
        instrument: str,
        kind: str,
        side: str,
        size: float,
        entry: float | None,
        mark: float | None,
        delta: float | None,
        gamma: float | None,
        vega: float | None,
        theta: float | None,
        tags: list[str] | None,
        source: str = "manual",
        venue: str | None = None,
        external_id: str | None = None,
        note: str | None = None,
    ) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "INSERT INTO positions (opened_ts, source, venue, external_id, instrument, kind, side, size, entry, mark,"
                " delta, gamma, vega, theta, tags, status, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'open', ?)",
                (
                    opened_ts,
                    source,
                    venue,
                    external_id,
                    instrument,
                    kind,
                    side,
                    float(size),
                    entry,
                    mark,
                    delta,
                    gamma,
                    vega,
                    theta,
                    json.dumps(tags or []),
                    note,
                ),
            )
        return int(cur.lastrowid or 0)

    async def position_get(self, position_id: int) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM positions WHERE id = ?", (position_id,))
        row = await cur.fetchone()
        return _parse_position_row(dict(row)) if row else None

    async def position_update_close(self, position_id: int, closed_ts: int, note: str | None = None) -> int:
        async with self._write():
            cur = await self.conn.execute(
                "UPDATE positions SET status = 'closed', closed_ts = ?, note = COALESCE(?, note) WHERE id = ?",
                (closed_ts, note, position_id),
            )
        return cur.rowcount or 0

    async def positions_list(
        self,
        *,
        status: str | None = None,
        instrument: str | None = None,
        tag: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if instrument:
            where.append("instrument = ?")
            params.append(instrument)
        if tag:
            where.append(_TAG_MATCH)
            params.append(tag)
        sql = "SELECT * FROM positions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY opened_ts DESC LIMIT ?"
        params.append(limit)
        cur = await self.conn.execute(sql, params)
        rows = await cur.fetchall()
        return [_parse_position_row(dict(r)) for r in rows]

    async def recent_alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT id, rule_id, ts, payload, channel, delivered, delivery_error FROM alerts ORDER BY ts DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d["payload"])
            except (TypeError, ValueError, RecursionError):  # RecursionError: ~10000 levels raised out of alerts_recent (item 358)
                pass
            d["delivered"] = bool(d["delivered"])
            out.append(d)
        return out

    # ---------- demo execution (schema 19, ADR 0007) ----------

    async def exec_audit_add(
        self,
        ts: int,
        venue: str,
        kind: str,
        *,
        link_id: str | None = None,
        symbol: str | None = None,
        setup: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        """Append one row to the append-only audit log (triggers refuse UPDATE and DELETE)."""
        async with self._write():
            cur = await self.conn.execute(
                "INSERT INTO exec_audit (ts, venue, kind, link_id, symbol, setup, payload) VALUES (?,?,?,?,?,?,?)",
                (ts, venue, kind, link_id, symbol, setup, json.dumps(payload or {}, default=str)),
            )
        return int(cur.lastrowid or 0)

    async def exec_audit_list(self, since_ts: int = 0, kinds: tuple[str, ...] = (), limit: int = 500) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM exec_audit WHERE ts >= ?", [since_ts]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params += list(kinds)
        cur = await self.conn.execute(sql + " ORDER BY id DESC LIMIT ?", [*params, limit])
        return [_parse_json_cols(dict(r), ("payload",)) for r in await cur.fetchall()]

    async def demo_trade_insert(self, row: dict[str, Any]) -> None:
        cols = [c for c in row if c.isidentifier()]
        async with self._write():
            await self.conn.execute(
                f"INSERT INTO demo_trade ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols]
            )

    async def demo_trade_update(self, link_id: str, **fields: Any) -> int:
        if not fields:
            return 0
        bad = set(fields) - _DEMO_TRADE_MUTABLE
        if bad:
            raise ValueError(f"demo_trade: not updatable {sorted(bad)}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        async with self._write():
            cur = await self.conn.execute(f"UPDATE demo_trade SET {sets} WHERE link_id = ?", [*fields.values(), link_id])
        return cur.rowcount or 0

    async def demo_trade_list(self, statuses: tuple[str, ...] = (), limit: int = 500) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM demo_trade", []
        if statuses:
            sql += f" WHERE status IN ({','.join('?' * len(statuses))})"
            params = list(statuses)
        cur = await self.conn.execute(sql + " ORDER BY signal_ts DESC LIMIT ?", [*params, limit])
        return [dict(r) for r in await cur.fetchall()]

    # ---------- demo option leg (schema 28, owner 23.10) ----------

    async def demo_option_insert(self, row: dict[str, Any]) -> None:
        cols = [c for c in row if c.isidentifier()]
        async with self._write():
            await self.conn.execute(
                f"INSERT INTO demo_option_leg ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols]
            )

    async def demo_option_update(self, link_id: str, **fields: Any) -> int:
        if not fields:
            return 0
        bad = set(fields) - _DEMO_OPTION_MUTABLE
        if bad:
            raise ValueError(f"demo_option_leg: not updatable {sorted(bad)}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        async with self._write():
            cur = await self.conn.execute(f"UPDATE demo_option_leg SET {sets} WHERE link_id = ?", [*fields.values(), link_id])
        return cur.rowcount or 0

    async def demo_option_list(self, statuses: tuple[str, ...] = (), limit: int = 500) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM demo_option_leg", []
        if statuses:
            sql += f" WHERE status IN ({','.join('?' * len(statuses))})"
            params = list(statuses)
        cur = await self.conn.execute(sql + " ORDER BY signal_ts DESC, placed_ts DESC LIMIT ?", [*params, limit])
        return [dict(r) for r in await cur.fetchall()]
