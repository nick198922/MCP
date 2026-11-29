"""The usage brakes do not fail open when the usage call fails (28.11: the cache fallback ended after an hour, the
loop sleeps exactly an hour between pace checks, so one failed call started a step at 85 % with every brake off)."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAST = "2000-01-01T00:00:00.123456+00:00"
AHEAD = "2999-01-01T00:00:00.123456+00:00"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("jq") is None, reason="bash and jq needed")


def _usage(tmp_path: Path, five: str, week: str, age: int = 7200, stale_max: str = "") -> dict | None:
    """usage_json with a cache `age` seconds old and no login (HOME is empty), so no call can succeed."""
    cache = tmp_path / "usage.json"
    cache.write_text(json.dumps({"five_hour": {"utilization": 98, "resets_at": five}, "seven_day": {"utilization": 85, "resets_at": week}}))
    then = time.time() - age
    os.utime(cache, (then, then))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LOG_DIR": str(tmp_path)}
    if stale_max:
        env["USAGE_STALE_MAX"] = stale_max
    script = f"set -euo pipefail\n. '{ROOT / 'scripts' / 'agents_usage.sh'}'\nusage_json"
    res = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True, timeout=60)
    return json.loads(res.stdout) if res.stdout.strip() else None


def test_an_old_answer_holds_while_its_windows_last(tmp_path):
    got = _usage(tmp_path, five=AHEAD, week=AHEAD)
    assert got is not None
    assert (got["five_hour"]["utilization"], got["seven_day"]["utilization"]) == (98, 85)


def test_an_ended_five_hour_window_counts_as_zero(tmp_path):
    got = _usage(tmp_path, five=PAST, week=AHEAD)
    assert got is not None
    assert got["five_hour"] == {"utilization": 0, "resets_at": None}
    assert got["seven_day"]["utilization"] == 85


def test_nothing_after_the_weekly_reset(tmp_path):
    assert _usage(tmp_path, five=PAST, week=PAST) is None


def test_the_status_line_limits_the_age(tmp_path):
    assert _usage(tmp_path, five=AHEAD, week=AHEAD, stale_max="3600") is None
    assert _usage(tmp_path, five=AHEAD, week=AHEAD, age=1800, stale_max="3600") is not None
