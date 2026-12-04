"""Item 541 of the standing card: `trader_positions` lost 5 UTC hours in 7 days (2026-11-27..12-04) because the
scheduler waited the full period after each ~4 min run, so the run phase drifted ~4 min per hour until it stepped over
an hour boundary. A `fixed_rate` job waits only what is left of its period since the run started."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from conftest import NOW, FakeEx, make_transports
from tradedesk.collector import scheduler as sched_mod
from tradedesk.collector.scheduler import PeriodicJob, Scheduler, build_default_scheduler
from tradedesk.config import Settings
from tradedesk.runtime import Runtime

HOUR = 3600
T0 = 1_795_828_828.0  # 2026-11-28 01:20:28 UTC: a service start at :20, as on the server


def _drive(monkeypatch, job: PeriodicJob, run_seconds: float, runs: int) -> tuple[list[float], list[float]]:
    """Run ``job`` through ``Scheduler._run_job`` on a fake clock: each run takes ``run_seconds`` and each wait lasts its
    full timeout (the stop event is never set during it). Returns the run start times and the waits asked for."""
    clock = {"t": T0}
    starts: list[float] = []
    waits: list[float] = []
    monkeypatch.setattr(sched_mod, "time", SimpleNamespace(perf_counter=lambda: clock["t"], time=lambda: clock["t"]))
    sched = Scheduler(None, [job])  # type: ignore[arg-type]

    async def fn(_rt) -> int:
        starts.append(clock["t"])
        clock["t"] += run_seconds
        return 1

    job.fn = fn

    async def fake_wait_for(aw, timeout):  # noqa: ASYNC109  # the signature of asyncio.wait_for, which it replaces
        aw.close()  # the stop event's wait(): never awaited here
        waits.append(timeout)
        clock["t"] += timeout
        if len(starts) >= runs:
            sched._stop.set()
            return None
        raise TimeoutError

    class _Asyncio:  # the scheduler module's view of asyncio, with only wait_for replaced (the real module untouched)
        wait_for = staticmethod(fake_wait_for)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(sched_mod, "asyncio", _Asyncio())
    asyncio.run(sched._run_job(job))
    return starts, waits


def test_fixed_rate_job_keeps_one_run_per_utc_hour(monkeypatch):
    # 240 s runs, as measured for trader_positions (intervals of 3806-3996 s between runs, 2026-11-28..12-02).
    starts, waits = _drive(monkeypatch, PeriodicJob(name="trader_positions", period_seconds=HOUR, fn=None, fixed_rate=True), 240, 12)  # type: ignore[arg-type]
    assert [round(b - a, 6) for a, b in zip(starts, starts[1:], strict=False)] == [HOUR] * 11
    assert all(abs(w - (HOUR - 240)) < 1e-6 for w in waits)
    hours = [int(s) // HOUR for s in starts]
    assert hours == list(range(hours[0], hours[0] + 12))  # no UTC hour skipped


def test_end_to_start_wait_skipped_an_hour_before(monkeypatch):
    # The old behaviour, still the default for every other job: its schedule is unchanged.
    starts, waits = _drive(monkeypatch, PeriodicJob(name="other", period_seconds=HOUR, fn=None), 240, 12)  # type: ignore[arg-type]
    assert waits == [HOUR] * 12
    hours = [int(s) // HOUR for s in starts]
    assert len(set(hours)) == 12 and hours[-1] - hours[0] == 12  # 12 runs spread over 13 hours: one hour has none


def test_fixed_rate_overrun_starts_the_next_run_at_once(monkeypatch):
    _, waits = _drive(monkeypatch, PeriodicJob(name="slow", period_seconds=HOUR, fn=None, fixed_rate=True), HOUR + 300, 3)  # type: ignore[arg-type]
    assert waits == [0.0, 0.0, 0.0]


async def test_only_trader_positions_is_fixed_rate(state):
    settings = Settings(http_retries=1, http_retry_backoff=0.0, cache_scale=0.0, db_path=":memory:", collector_enabled=True)
    rt = Runtime(settings, transports=make_transports(state), exchange_factory=FakeEx)
    rt.now = lambda: NOW
    try:
        sched = build_default_scheduler(rt)
        assert sched is not None
        assert {j.name for j in sched.jobs if j.fixed_rate} == {"trader_positions"}
    finally:
        await rt.aclose()
