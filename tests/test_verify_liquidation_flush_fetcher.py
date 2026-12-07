"""scripts/verify_liquidation_flush.py: the per-file JSON cache ``Fetcher`` shared by a dozen verify_* scripts.

Two fetch processes on the same cache (e.g. a forward and a ``--reverse`` run) used to write through the same
``<name>.tmp`` file: the second ``replace`` found it gone and the process died with FileNotFoundError
(review docs/reviews/2026-12-06-oi-depth-fragility.md, finding 6).
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_liquidation_flush as vlf  # noqa: E402

from tradedesk.core.errors import ProviderError  # noqa: E402


def _replace_after_both_writes(monkeypatch, n: int) -> None:
    """Hold every temp-file rename until ``n`` writers have written theirs: the interleaving of two processes
    (write A, write B, rename A, rename B) made deterministic."""
    barrier = asyncio.Barrier(n)
    real = asyncio.to_thread

    async def to_thread(func, /, *args, **kwargs):
        if getattr(func, "__name__", "") == "replace":
            await barrier.wait()
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(vlf.asyncio, "to_thread", to_thread)


def test_two_fetchers_writing_the_same_file_both_finish(tmp_path, monkeypatch):
    _replace_after_both_writes(monkeypatch, 2)
    path = tmp_path / "k1m" / "BTCUSDT" / "2025-10-10.json"
    a, b = vlf.Fetcher(None, tmp_path), vlf.Fetcher(None, tmp_path)  # two "processes" on one cache

    async def go():
        return [[1, 2.0, 3.0]]

    async def both():
        await asyncio.gather(a.one(path, go), b.one(path, go))

    asyncio.run(both())  # old code: FileNotFoundError on the second rename
    assert a.done == b.done == 1
    assert vlf.read_json(path) == [[1, 2.0, 3.0]]
    assert sorted(p.name for p in path.parent.iterdir()) == ["2025-10-10.json"]  # no temp file left behind


def test_temp_name_carries_the_pid_and_never_matches_the_cache_glob(tmp_path, monkeypatch):
    seen = []
    real = Path.replace

    def spy(self, target):
        seen.append(self.name)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    monkeypatch.setattr(vlf.os, "getpid", lambda: 4242)
    path = tmp_path / "k5m" / "ETHUSDT" / "2025-01.json"

    async def go():
        return []

    asyncio.run(vlf.Fetcher(None, tmp_path).one(path, go))
    assert len(seen) == 1 and seen[0].startswith("2025-01.4242.") and seen[0].endswith(".tmp")
    assert [p.name for p in path.parent.glob("*.json")] == ["2025-01.json"]  # what load_5m / load_daily read


def test_failed_write_removes_its_temp_file(tmp_path, monkeypatch):
    def boom(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", boom)
    path = tmp_path / "x" / "a.json"

    async def go():
        return {"k": 1}

    fx = vlf.Fetcher(None, tmp_path)
    try:
        asyncio.run(fx.one(path, go))
    except OSError:
        pass
    else:
        raise AssertionError("the OSError must reach the caller")
    assert list(path.parent.iterdir()) == [] and fx.done == 0


def test_provider_failure_transient_is_not_cached_and_unavailable_is_cached_as_null(tmp_path):
    fx = vlf.Fetcher(None, tmp_path)
    p_net, p_gone = tmp_path / "a" / "net.json", tmp_path / "a" / "gone.json"

    async def net():
        raise ProviderError("binance_vision", "network", "reset")

    async def gone():
        raise ProviderError("binance_vision", "data_unavailable", "404")

    async def run():
        await fx.one(p_net, net)
        await fx.one(p_gone, gone)

    asyncio.run(run())
    assert not p_net.exists() and fx.errors == {"network": 1}  # a rerun fetches it again
    assert vlf.read_json(p_gone) is None and fx.done == 1
    assert sorted(p.name for p in p_gone.parent.iterdir()) == ["gone.json"]
