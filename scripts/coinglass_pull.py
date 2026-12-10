"""One-month CoinGlass API pull (Hobbyist plan) for the owner's own research: a fixed, short list of series, not a mirror.

    uv run python scripts/coinglass_pull.py --save-key   # owner, once: asks for the key (hidden), checks it, saves it 0600
    uv run python scripts/coinglass_pull.py --probe      # first and last day of the key series, about 10 requests
    uv run python scripts/coinglass_pull.py              # everything; stop and start again at will, finished files stay

Key: COINGLASS_API_KEY from the environment, else ~/.config/tradedesk/coinglass.env. It goes only into the CG-API-KEY
header and is never printed. Output: ~/private/data/coinglass/<series>.json.gz = {"path", "params", "fetched_at", "rows"
or "data"}. Outside git: the data is for personal use and is not redistributed.

Live on 2026-12-08 (Hobbyist): the depth endpoints refuse a window that ends long ago ("time error": 600 days back works,
720 does not) but return the whole history in one request that ends now, ignoring ``limit``; hence ``Series.whole``. The
other series are paged. Days before a series began can come as ZEROS, not as missing rows (futures depth before 2024-04-25,
liquidations before 2020-12-23): drop them before any statistics. BTC depth starts 2024-04-25 at 1 %, June to September
2024 at 0.5 % and 2 %.

Taken from the official reference (github.com/coinglass-official/coinglass-api-skills, read 2026-12-08), the rest NOT
checked live: paths, parameters, 1000 rows a page, 30 requests a minute, history by plan (Hobbyist: 1d all, 12h 360
days, 4h 180 days). ``time`` comes in seconds on some endpoints and milliseconds on others; saved as milliseconds (bar
open by their examples). Values are saved as received, the units differ by endpoint: check ``interest_rate`` ("daily
Interest rate") against Binance before using it. The unfinished last bar is dropped. The borrow list is the coins that
CoinGlass lists on Binance spot today, so coins delisted earlier may be missing (survivorship).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import gzip
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)

from tradedesk.core.errors import ProviderError
from tradedesk.core.http import Http

BASE = "https://open-api-v4.coinglass.com"
KEY_NAME = "COINGLASS_API_KEY"
ENV_FILE = Path.home() / ".config" / "tradedesk" / "coinglass.env"
OUT_DIR = Path.home() / "private" / "data" / "coinglass"
RATE = 27 / 60  # requests a second: under the Hobbyist limit of 30 a minute
PAGE = 1000
DAY_MS = 86_400_000
STEP_MS = {"4h": DAY_MS // 6, "12h": DAY_MS // 2, "1d": DAY_MS}
HISTORY_DAYS = {"4h": 180, "12h": 360}  # 1d: everything since FLOOR_MS
FLOOR_MS = int(datetime(2019, 1, 1, tzinfo=UTC).timestamp() * 1000)
PAIRS_PATH = "/api/spot/supported-exchange-pairs"
BORROW_PATH = "/api/borrow-interest-rate/history"
# "ALL" gives no rows on the taker and liquidation endpoints (it works on depth), so the venues are named.
SPOT_VENUES = "Binance,OKX,Bybit,Coinbase"
PERP_VENUES = "Binance,OKX,Bybit"
INTERVALS = ("1d", "12h", "4h")


@dataclass(frozen=True)
class Series:
    """``interval`` set: a time series. None: one request, the answer is saved as it is."""

    name: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    interval: str | None = None
    whole: bool = False  # one request for the whole history instead of pages


def fixed_series() -> list[Series]:
    """Everything except the per-coin borrow rates, most useful first."""
    out: list[Series] = []
    for coin in ("BTC", "ETH", "SOL"):
        for interval in INTERVALS:
            for market in ("spot", "futures"):
                for venues in ("ALL", "Binance"):
                    for rng in ("0.5", "1", "2"):
                        out.append(
                            Series(
                                f"depth_{market}_{venues.lower()}_{coin}_r{rng}_{interval}",
                                f"/api/{market}/orderbook/aggregated-ask-bids-history",
                                {"exchange_list": venues, "symbol": coin, "range": rng},
                                interval,
                                whole=True,
                            )
                        )
            sym = {"symbol": coin}
            spot, perp = {**sym, "exchange_list": SPOT_VENUES}, {**sym, "exchange_list": PERP_VENUES}
            out += [
                Series(f"taker_spot_{coin}_{interval}", "/api/spot/aggregated-taker-buy-sell-volume/history", spot, interval),
                Series(f"taker_futures_{coin}_{interval}", "/api/futures/aggregated-taker-buy-sell-volume/history", perp, interval),
                Series(f"liquidations_{coin}_{interval}", "/api/futures/liquidation/aggregated-history", perp, interval),
                Series(f"oi_{coin}_{interval}", "/api/futures/open-interest/aggregated-history", sym, interval),
            ]
    for interval in INTERVALS:
        out.append(Series(f"coinbase_premium_{interval}", "/api/coinbase-premium-index", {}, interval))
        for coin in ("BTC", "ETH"):
            out.append(Series(f"bitfinex_margin_{coin}_{interval}", "/api/bitfinex-margin-long-short", {"symbol": coin}, interval))
    for coin in ("bitcoin", "ethereum", "solana", "xrp"):
        out.append(Series(f"etf_flows_{coin}", f"/api/etf/{coin}/flow-history"))
    for coin in ("BTC", "ETH"):
        out.append(Series(f"exchange_balance_{coin}", "/api/exchange/balance/chart", {"symbol": coin}))
    return out


def borrow_series(pairs: Any) -> list[Series]:
    """Margin borrow rate on Binance for every base coin in CoinGlass's own list of Binance spot pairs."""
    rows = pairs.get("Binance") if isinstance(pairs, dict) else None
    # Names become file names: plain letters and digits only, so nothing in the answer can point outside the folder.
    names = {str(r.get("base_asset")) for r in rows or [] if isinstance(r, dict)}
    coins = sorted(c for c in names if c.isascii() and c.isalnum() and len(c) <= 20 and c != "None")
    return [
        Series(f"borrow_binance_{c}_{interval}", BORROW_PATH, {"exchange": "Binance", "symbol": c}, interval)
        for interval in ("1d", "4h")
        for c in coins
    ]


def body_check(body: Any) -> tuple[str, str] | None:
    """CoinGlass reports failures inside HTTP 200: anything but code "0" is one."""
    if not isinstance(body, dict):
        return "backend_error", "the answer is not an object"
    code, msg = str(body.get("code")), str(body.get("msg"))
    if code == "0":
        return None
    if "upgrade" in msg.lower() or "plan" in msg.lower():
        return "provider_tier", f"code {code}: {msg}"
    if "api key" in msg.lower():  # live 2026-12-08: {"code":"400","msg":"Invalid API key provided"}, not the documented 401
        return "auth", f"code {code}: {msg}"
    reason = {"401": "auth", "429": "rate_limited"}.get(code, "backend_error")
    return reason, f"code {code}: {msg}"


def to_ms(t: Any) -> int:
    v = int(t)
    return v if v > 100_000_000_000 else v * 1000


async def get(http: Http, path: str, params: dict[str, Any]) -> Any:
    return (await http.get_json(path, params=params, check=body_check)).data.get("data")


async def fetch_series(http: Http, s: Series, now_ms: int) -> list[dict[str, Any]]:
    """Closed bars, oldest first. Pages go back in time until a page brings nothing older: an empty page, the plan's
    history limit, or a server that ignores the window."""
    assert s.interval is not None
    step = STEP_MS[s.interval]
    days = HISTORY_DAYS.get(s.interval)
    floor = now_ms - days * DAY_MS if days else FLOOR_MS
    rows: dict[int, dict[str, Any]] = {}
    end = now_ms
    while end > floor:
        start = floor if s.whole else max(floor, end - PAGE * step)
        params = {**s.params, "interval": s.interval, "limit": PAGE, "start_time": start, "end_time": end}
        page = await get(http, s.path, params)
        fresh = {}
        for r in page or []:
            t = to_ms(r["time"])
            if t <= end and t not in rows:
                fresh[t] = {**r, "time": t}
        rows |= fresh
        if not fresh or s.whole:
            break
        end = min(fresh) - 1
    return [rows[t] for t in sorted(rows) if t + step <= now_ms]


def save(path: Path, obj: dict[str, Any]) -> None:
    """Through a temporary file: an interrupted run never leaves half a file that the next run would skip. The temp
    name is unique per process and call (``cmn.unique_tmp``) and is removed on error."""
    tmp = cmn.unique_tmp(path)
    try:
        with gzip.open(tmp, "wt") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def pull(http: Http, series: list[Series], out: Path, now_ms: int) -> tuple[int, list[str]]:
    """``(saved, failures)``. A refused key stops the run (ProviderError); any other failure is listed and skipped, its
    file is not written, so the next run tries it again."""
    saved, failed = 0, []
    for i, s in enumerate(series, 1):
        target = out / f"{s.name}.json.gz"
        if target.exists():
            continue
        head = {"path": s.path, "params": {**s.params, "interval": s.interval}, "fetched_at": now_ms}
        try:
            if s.interval is None:
                obj, note = {**head, "data": await get(http, s.path, dict(s.params))}, "saved"
            else:
                rows = await fetch_series(http, s, now_ms)
                obj, note = {**head, "rows": rows}, describe(rows)
        except ProviderError as e:
            if e.reason == "auth":
                raise
            failed.append(f"{s.name}: {e.reason}: {e.detail}")
            print(f"[{i}/{len(series)}] {failed[-1]}", flush=True)
            continue
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            failed.append(f"{s.name}: unexpected answer: {type(e).__name__}")
            print(f"[{i}/{len(series)}] {failed[-1]}", flush=True)
            continue
        save(target, obj)
        saved += 1
        print(f"[{i}/{len(series)}] {s.name}: {note}", flush=True)
    return saved, failed


def describe(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "no data"
    first, last = (datetime.fromtimestamp(rows[i]["time"] / 1000, UTC).date() for i in (0, -1))
    return f"{len(rows)} rows, {first} .. {last}"


async def probe(http: Http, now_ms: int) -> None:
    """What decides whether the month was worth it: how far back daily spot depth and borrow rates go."""
    depth = [s for s in fixed_series() if s.name in ("depth_spot_all_BTC_r1_1d", "depth_spot_all_ETH_r1_1d")]
    borrow = [Series(f"borrow_{c}", BORROW_PATH, {"exchange": "Binance", "symbol": c}, "1d") for c in ("BTC", "STRK")]
    for s in depth + borrow:
        try:
            print(f"{s.name}: {describe(await fetch_series(http, s, now_ms))}", flush=True)
        except ProviderError as e:
            print(f"{s.name}: {e.reason}: {e.detail}", flush=True)


def load_key() -> str | None:
    if os.environ.get(KEY_NAME):
        return os.environ[KEY_NAME].strip()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            name, _, value = line.partition("=")
            if name.strip() == KEY_NAME:
                return value.strip() or None
    return None


def store_key(key: str) -> None:
    ENV_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"{KEY_NAME}={key}\n")
    os.chmod(ENV_FILE, 0o600)


def client(key: str, **kw: Any) -> Http:
    return Http(
        "coinglass",
        BASE,
        headers={"CG-API-KEY": key},
        **{"rate": RATE, "burst": 1, "timeout": 30.0, "retries": 4, "backoff_base": 2.0} | kw,
    )


async def run(args: argparse.Namespace, key: str) -> int:
    http = client(key)
    now_ms = int(time.time() * 1000)
    try:
        sub = await get(http, "/api/user/account/subscription", {}) or {}
        expires = datetime.fromtimestamp(to_ms(sub["expire_time"]) / 1000, UTC).date() if sub.get("expire_time") else "?"
        print(f"plan: {sub.get('level')}, until {expires}, expired: {sub.get('expired')}", flush=True)
        if args.save_key:
            store_key(key)
            print(f"saved: {ENV_FILE} (0600)")
            return 0
        if args.probe:
            await probe(http, now_ms)
            return 0
        args.out.mkdir(parents=True, exist_ok=True)
        series = fixed_series() + borrow_series(await get(http, PAIRS_PATH, {}))
        saved, failed = await pull(http, series, args.out, now_ms)
        print(f"done: {saved} saved now, {len(failed)} failed, {len(series)} in the list, {args.out}")
        return 1 if failed else 0
    except ProviderError as e:
        print(f"CoinGlass: {e.reason}: {e.detail}", file=sys.stderr)
        return 1
    finally:
        await http.aclose()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--save-key", action="store_true")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--out", type=Path, default=OUT_DIR)
    args = p.parse_args()
    key = getpass.getpass("CoinGlass API key (hidden while you type): ").strip() if args.save_key else load_key()
    if not key or not key.isascii() or not key.isalnum():
        print("No usable CoinGlass key (letters and digits): run with --save-key", file=sys.stderr)
        return 1
    return asyncio.run(run(args, key))


if __name__ == "__main__":
    sys.exit(main())
