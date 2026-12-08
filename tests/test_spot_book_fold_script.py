"""scripts/spot_book_fold.py: resume only over hours folded by the same version with the same parameters, and a broken
vendor file is dropped and marked instead of stopping the backfill (review docs/reviews/2026-12-08-cryptohftdata-provider.md,
items 3 and 4). The provider is served the real-shaped fixture described in tests/test_cryptohftdata.py."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow  # noqa: F401  (dev extra: the fold reads Parquet)

from tradedesk.analytics.spot_book_history import FOLD_VERSION
from tradedesk.config import Settings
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


async def _run(out: Path, body: bytes, hits: list[str], *extra: str) -> int:
    args = sbf.parse_args(["--start", "2026-12-07T14", "--end", "2026-12-07T15", "--warm-hours", "0", *extra])
    return await sbf.run(args, out, rt=_runtime(body, hits))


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
    assert not list((tmp_path / "raw").iterdir())  # not folded again and again on every resume
    assert await _run(tmp_path, broken, hits, "--min-warm-min", "0") == 0
    assert len(hits) == 1  # the marked hour is done
