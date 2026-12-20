"""scripts/spot_book_fold.py: resume only over hours folded by the same version with the same parameters, and a broken
vendor file is dropped and marked instead of stopping the backfill (review docs/reviews/2026-12-08-cryptohftdata-provider.md,
items 3 and 4). The provider is served the real-shaped fixture described in tests/test_cryptohftdata.py."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow  # noqa: F401  (dev extra: the fold reads Parquet)

from tradedesk.analytics.spot_book_history import FOLD_VERSION
from tradedesk.config import Settings
from tradedesk.core.http import MAX_REDIRECTS
from tradedesk.runtime import Runtime

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import spot_book_fold as sbf  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "cryptohftdata_binance_spot_BTCUSDT_2026-12-07T14_head40_2026-12-08.parquet"


def _runtime(body: bytes, hits: list[str]) -> Runtime:
    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.params.get("file", ""))
        return httpx.Response(200, content=body)

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
    rt.now = lambda: datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    return rt


NOW = datetime(2026, 12, 8, 12, 30, tzinfo=UTC)


async def _run(
    out: Path, body: bytes, hits: list[str], *extra: str, start: str = "2026-12-07T14", end: str = "2026-12-07T15", now: datetime = NOW
) -> int:
    args = sbf.parse_args(["--start", start, "--end", end, "--warm-hours", "0", *extra])
    return await sbf.run(args, out, rt=_runtime(body, hits), now=now)


async def test_resume_skips_only_the_same_version_and_params(tmp_path, capsys):
    blob = FIXTURE.read_bytes()
    dest = tmp_path / "BTCUSDT" / "2026-12-07" / "14.json"
    hits: list[str] = []
    assert await _run(tmp_path, blob, hits, "--min-warm-min", "0") == 0
    assert hits == ["binance_spot/2026-12-07/14/BTCUSDT_orderbook.parquet"]
    doc = json.loads(dest.read_text())
    assert doc["fold_version"] == FOLD_VERSION
    assert doc["params"] == {"exchange": "binance_spot", "min_warm_ms": 0, "keep": sbf.FULL_BOOK_KEEP, "warm_hours": 0}
    assert len(doc["rows"]) == 1 and doc["stats"]["rows"] == 2567
    assert not list((tmp_path / "raw").iterdir())  # raw file deleted after the fold

    # same version and parameters: skipped, nothing downloaded
    assert await _run(tmp_path, blob, hits, "--min-warm-min", "0") == 0
    assert len(hits) == 1

    # other parameters: stop before any download, the hour untouched
    before = dest.read_text()
    assert await _run(tmp_path, blob, hits, "--min-warm-min", "5") == 2
    assert len(hits) == 1 and dest.read_text() == before
    assert "--refold" in capsys.readouterr().err

    # another fold version (an older run): stop as well
    dest.write_text(json.dumps({**doc, "fold_version": FOLD_VERSION - 1}))
    assert await _run(tmp_path, blob, hits, "--min-warm-min", "0") == 2
    dest.write_text("{not json")  # a torn file counts as different, never as done
    assert await _run(tmp_path, blob, hits, "--min-warm-min", "0") == 2
    assert len(hits) == 1

    # --refold folds it again with this run's version and parameters
    assert await _run(tmp_path, blob, hits, "--min-warm-min", "5", "--refold") == 0
    assert len(hits) == 2
    doc = json.loads(dest.read_text())
    assert doc["fold_version"] == FOLD_VERSION and doc["params"]["min_warm_ms"] == 300_000


async def test_broken_vendor_file_is_dropped_and_marked(tmp_path):
    # PAR1 at both ends passes the download check; pyarrow then cannot read it
    broken = b"PAR1" + b"\x00garbage row group\x00" * 8 + b"PAR1"
    hits: list[str] = []
    assert await _run(tmp_path, broken, hits, "--min-warm-min", "0") == 0
    doc = json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "14.json").read_text())
    assert doc["bad"].startswith("bad Parquet file") and doc["rows"] == [] and doc["walls"] == []
    assert doc["fold_version"] == FOLD_VERSION
    assert not list((tmp_path / "raw").iterdir())  # the broken file is gone
    # a bad hour is not final: the next run asks again, and writes the real fold once the vendor's file is fine
    assert await _run(tmp_path, FIXTURE.read_bytes(), hits, "--min-warm-min", "0") == 0
    assert len(hits) == 2
    doc = json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "14.json").read_text())
    assert "bad" not in doc and len(doc["rows"]) == 1
    assert await _run(tmp_path, FIXTURE.read_bytes(), hits, "--min-warm-min", "0") == 0
    assert len(hits) == 2  # now final


async def test_missing_hour_is_retried_when_published(tmp_path):
    state = {"code": 404}
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.params.get("file", ""))
        return httpx.Response(404) if state["code"] == 404 else httpx.Response(200, content=FIXTURE.read_bytes())

    def rt() -> Runtime:
        r = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
        r.now = lambda: NOW
        return r

    args = sbf.parse_args(["--start", "2026-12-07T14", "--end", "2026-12-07T15", "--warm-hours", "0", "--min-warm-min", "0"])
    dest = tmp_path / "BTCUSDT" / "2026-12-07" / "14.json"
    assert await sbf.run(args, tmp_path, rt=rt(), now=NOW) == 0
    assert "missing" in json.loads(dest.read_text())
    state["code"] = 200
    assert await sbf.run(args, tmp_path, rt=rt(), now=NOW) == 0
    doc = json.loads(dest.read_text())
    assert "missing" not in doc and len(doc["rows"]) == 1 and len(hits) == 2


async def test_end_too_close_to_now_is_refused(tmp_path, capsys):
    hits: list[str] = []
    # now 12:30 -> latest end 10:00 on the 8th
    assert await _run(tmp_path, b"", hits, end="2026-12-08T11") == 2
    assert hits == [] and not list(tmp_path.iterdir())
    assert "may not be published" in capsys.readouterr().err
    # the latest allowed end is accepted; one hour before it is enough (each download waits 1 s on .pace)
    args = ("--min-warm-min", "0")
    assert await _run(tmp_path, FIXTURE.read_bytes(), hits, *args, start="2026-12-08T09", end="2026-12-08T10") == 0
    assert hits == ["binance_spot/2026-12-08/09/BTCUSDT_orderbook.parquet"]


async def test_schema_change_stops_the_run_without_marking_hours(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    renamed = tmp_path / "renamed.parquet"
    pq.write_table(pa.table({"received_time": [1], "qty": ["1.0"]}), renamed)
    hits: list[str] = []
    out = tmp_path / "out"
    assert await _run(out, renamed.read_bytes(), hits, "--min-warm-min", "0") == 1
    assert not (out / "BTCUSDT").exists()  # nothing written, nothing to repair by hand


async def test_scattered_bad_hours_do_not_stop_a_resume(tmp_path):
    broken = b"PAR1" + b"\x00garbage row group\x00" * 8 + b"PAR1"
    out = tmp_path / "BTCUSDT" / "2026-12-07"
    out.mkdir(parents=True)
    params = sbf.fold_params(sbf.parse_args(["--start", "x", "--end", "x", "--warm-hours", "0", "--min-warm-min", "0"]))
    for hh in range(14, 21):  # final hours, except bad at 15, 17 and 19
        doc = {"fold_version": FOLD_VERSION, "params": params, "rows": [], "walls": [], "stats": {}}
        if hh in (15, 17, 19):
            doc["bad"] = "bad Parquet file: X"
        (out / f"{hh}.json").write_text(json.dumps(doc))
    hits: list[str] = []
    assert await _run(tmp_path, broken, hits, "--min-warm-min", "0", end="2026-12-07T22") == 0  # 21 is new
    assert len(hits) == 4  # three retries + hour 21


def test_pace_spaces_downloads_across_processes(tmp_path):
    """Parallel fold processes share one request a second through <out>/.pace (card item 3): each thread here opens
    the lock file on its own, as a separate process would."""
    lock = tmp_path / sbf.PACE_FILE
    lock.write_text("not a time")  # a torn file reads as 'long ago'
    t0 = time.monotonic()
    threads = [threading.Thread(target=sbf.pace, args=(lock, 0.2)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - t0 >= 0.55  # 4 requests: the first at once, then three gaps of 0.2 s
    assert float(lock.read_text()) > 1e9  # the last request's wall-clock stamp, not the torn text


async def test_run_writes_the_pace_file_next_to_the_output(tmp_path):
    hits: list[str] = []
    assert await _run(tmp_path, FIXTURE.read_bytes(), hits, "--min-warm-min", "0") == 0
    assert len(hits) == 1 and float((tmp_path / sbf.PACE_FILE).read_text()) > 0


def _mark(tmp_path: Path, hh: int, key: str, warm_hours: int) -> None:
    out = tmp_path / "BTCUSDT" / "2026-12-07"
    out.mkdir(parents=True, exist_ok=True)
    params = sbf.fold_params(sbf.parse_args(["--start", "x", "--end", "x", "--warm-hours", str(warm_hours), "--min-warm-min", "0"]))
    doc = {"fold_version": FOLD_VERSION, "params": params, "rows": [], "walls": [], "stats": {}, key: "earlier run"}
    (out / f"{hh}.json").write_text(json.dumps(doc))


async def test_retried_hour_still_missing_costs_no_warm_up(tmp_path):
    """Review Q2: a missing hour retried on resume is fetched before the warm-up; still 404 -> one request, not three."""
    _mark(tmp_path, 14, "missing", warm_hours=2)
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.params.get("file", ""))
        return httpx.Response(404)

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
    rt.now = lambda: NOW
    args = sbf.parse_args(["--start", "2026-12-07T14", "--end", "2026-12-07T15", "--warm-hours", "2", "--min-warm-min", "0"])
    assert await sbf.run(args, tmp_path, rt=rt, now=NOW) == 0
    assert hits == ["binance_spot/2026-12-07/14/BTCUSDT_orderbook.parquet"]
    doc = json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "14.json").read_text())
    assert "missing" in doc and doc["fold_version"] == FOLD_VERSION


async def test_retried_hour_now_published_warms_up_then_folds(tmp_path):
    """The hour's file is there now: the warm-up runs (two earlier hours) and the hour is folded from the fetched file."""
    _mark(tmp_path, 14, "bad", warm_hours=2)
    hits: list[str] = []
    rt = _runtime(FIXTURE.read_bytes(), hits)
    args = sbf.parse_args(["--start", "2026-12-07T14", "--end", "2026-12-07T15", "--warm-hours", "2", "--min-warm-min", "0"])
    assert await sbf.run(args, tmp_path, rt=rt, now=NOW) == 0
    assert [f.split("/")[2] for f in hits] == ["14", "12", "13"]  # the hour first, then the warm-up
    doc = json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "14.json").read_text())
    assert "bad" not in doc and doc["file"]["kind"] != "local" and "fold_s" in doc["file"]
    assert not list((tmp_path / "raw").iterdir())


async def test_missing_hour_then_new_hour_warms_up_again(tmp_path):
    """After a retried hour that is still missing, the next hour of the run is not folded on a cold book: it warms up."""
    _mark(tmp_path, 14, "missing", warm_hours=1)

    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        f = req.url.params.get("file", "")
        hits.append(f)
        return httpx.Response(404) if "/14/" in f else httpx.Response(200, content=FIXTURE.read_bytes())

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
    rt.now = lambda: NOW
    args = sbf.parse_args(["--start", "2026-12-07T14", "--end", "2026-12-07T16", "--warm-hours", "1", "--min-warm-min", "0"])
    assert await sbf.run(args, tmp_path, rt=rt, now=NOW) == 0
    # 14 probed (404, no warm-up); 15 is new: its warm-up asks for 14 again (one more 404), then 15
    assert [f.split("/")[2] for f in hits] == ["14", "14", "15"]
    assert len(json.loads((tmp_path / "BTCUSDT" / "2026-12-07" / "15.json").read_text())["rows"]) == 1


async def _redirect_run(tmp_path: Path, location: str) -> tuple[int, list[str]]:
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        return httpx.Response(302, headers={"location": location})

    rt = Runtime(Settings(http_retries=0, cache_scale=0.0), transports={"cryptohftdata": httpx.MockTransport(handler)})
    rt.now = lambda: NOW
    args = sbf.parse_args(["--start", "2026-12-07T14", "--end", "2026-12-07T15", "--warm-hours", "0", "--min-warm-min", "0"])
    return await sbf.run(args, tmp_path, rt=rt, now=NOW), hits


async def test_redirect_to_short_ipv4_is_refused(tmp_path, capsys):
    """Review N1: ipaddress does not parse 127.1, the resolver would; core.http refuses such forms (the provider's
    client, no script-side hook)."""
    code, hits = await _redirect_run(tmp_path, "https://127.1/x")
    assert code == 1 and len(hits) == 1  # refused before the hop, no retry
    assert "short IPv4" in capsys.readouterr().err
    assert not (tmp_path / "BTCUSDT").exists()


async def test_redirect_hops_are_capped(tmp_path, capsys):
    """Review N2: an endless redirect stops after core.http's MAX_REDIRECTS hops instead of httpx's 20."""
    code, hits = await _redirect_run(tmp_path, "https://storage.example.com/next")
    assert code == 1 and len(hits) == 1 + MAX_REDIRECTS
    assert "TooManyRedirects" in capsys.readouterr().err


async def test_three_bad_hours_in_a_row_stop_the_run(tmp_path):
    broken = b"PAR1" + b"\x00garbage row group\x00" * 8 + b"PAR1"
    hits: list[str] = []
    assert await _run(tmp_path, broken, hits, "--min-warm-min", "0", end="2026-12-07T20") == 1
    assert len(hits) == 3


def _hours(a: str, b: str) -> list[datetime]:
    return [
        h
        for h in (
            datetime.fromtimestamp(t, UTC) for t in range(int(sbf.parse_hour(a).timestamp()), int(sbf.parse_hour(b).timestamp()), 3600)
        )
    ]


def test_window_hours_follow_new_york_dst_weekends_holidays_and_moments():
    summer = sbf.window_hours(_hours("2025-07-01T00", "2025-07-02T00"), 3, [], 1)  # EDT: 13:30 UTC +- 3 h
    assert [h.hour for h in summer] == list(range(10, 17))
    winter = sbf.window_hours(_hours("2025-12-01T00", "2025-12-02T00"), 3, [], 1)  # EST: 14:30 UTC +- 3 h
    assert [h.hour for h in winter] == list(range(11, 18))
    assert sbf.window_hours(_hours("2025-07-05T00", "2025-07-07T00"), 3, [], 1) == []  # Saturday and Sunday
    assert sbf.window_hours(_hours("2026-07-03T00", "2026-07-04T00"), 3, [], 1) == []  # NYSE holiday
    moment = [datetime(2025, 7, 5, 8, 30, tzinfo=UTC)]  # a Saturday moment +- 1 h: 07:30-09:30
    assert [h.hour for h in sbf.window_hours(_hours("2025-07-05T00", "2025-07-06T00"), 0, moment, 1)] == [7, 8, 9]
    both = sbf.window_hours(_hours("2025-07-01T00", "2025-07-02T00"), 3, [datetime(2025, 7, 1, 2, 0, tzinfo=UTC)], 0.5)
    assert [h.hour for h in both] == [1, 2, *range(10, 17)]
    bridged = sbf.window_hours(_hours("2025-07-01T00", "2025-07-02T00"), 3, [datetime(2025, 7, 1, 2, 0, tzinfo=UTC)], 0.5, bridge=7)
    assert [h.hour for h in bridged] == list(range(1, 17))  # gap 03..09 (7 h) folded instead of a new warm-up
    assert sbf.window_hours(_hours("2025-07-01T00", "2025-07-02T00"), 3, [datetime(2025, 7, 1, 2, 0, tzinfo=UTC)], 0.5, bridge=6) == both


async def test_nyse_window_folds_only_window_hours(tmp_path):
    blob = FIXTURE.read_bytes()
    hits: list[str] = []
    # 2026-12-07 is a Monday in EST: 09:30 New York = 14:30 UTC, +- 0.5 h keeps only hour 14 of 08..14
    code = await _run(tmp_path, blob, hits, "--min-warm-min", "0", "--nyse-window-h", "0.5", start="2026-12-07T08", end="2026-12-07T15")
    assert code == 0
    assert hits == ["binance_spot/2026-12-07/14/BTCUSDT_orderbook.parquet"]
    assert [p.name for p in (tmp_path / "BTCUSDT" / "2026-12-07").iterdir()] == ["14.json"]
