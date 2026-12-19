"""scripts/sqlite_snapshot.py and the lock in scripts/backup.sh (daily backup failed 15-17.12: "database is locked")."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import sqlite_snapshot as ss  # noqa: E402


def _db(path: Path, rows: int = 2000) -> None:
    with sqlite3.connect(path) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t (i INTEGER PRIMARY KEY, v TEXT)")
        c.executemany("INSERT INTO t (v) VALUES (?)", [("x" * 200,)] * rows)
    c.close()


def test_snapshot_is_consistent_while_another_process_writes(tmp_path):
    src, dest = tmp_path / "live.sqlite", tmp_path / "stage" / "copy.sqlite"
    _db(src)
    stop = threading.Event()

    def writer() -> None:  # the collector: small commits all the time
        c = sqlite3.connect(src, timeout=30)
        while not stop.is_set():
            c.execute("INSERT INTO t (v) VALUES ('y')")
            c.commit()
        c.close()

    th = threading.Thread(target=writer)
    th.start()
    try:
        ss.snapshot(src, dest)
    finally:
        stop.set()
        th.join()
    with sqlite3.connect(dest) as c:
        assert c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] >= 2000
    c.close()
    assert [p.name for p in dest.parent.iterdir()] == ["copy.sqlite"]


def test_failed_snapshot_keeps_the_old_copy_and_no_part_file(tmp_path):
    dest = tmp_path / "copy.sqlite"
    dest.write_bytes(b"old")
    assert ss.main([str(tmp_path / "missing.sqlite"), str(dest)]) == 1
    assert dest.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["copy.sqlite"]


def test_usage():
    assert ss.main([]) == 2


@pytest.fixture
def fake_home(tmp_path):
    home = tmp_path / "home"
    (home / ".config/tradedesk").mkdir(parents=True)
    (home / ".config/tradedesk/restic.env").write_text("RESTIC_REPOSITORY=/nowhere\n")
    restic = home / ".local/bin/restic"
    restic.parent.mkdir(parents=True)
    restic.write_text('#!/bin/bash\necho "$@" >>"$HOME/restic.calls"\n')
    restic.chmod(0o755)
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "tradedesk.sqlite", rows=10)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "TRADEDESK_DATA_DIR": str(data),
    }
    return home, env


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(ROOT / "scripts/backup.sh"), "hourly"], env=env, capture_output=True, text=True, timeout=60)


def test_hourly_stages_the_database_and_runs_restic(fake_home):
    home, env = fake_home
    r = _run(env)
    assert r.returncode == 0, r.stderr
    staged = home / ".cache/tradedesk-backup/tradedesk.sqlite"
    with sqlite3.connect(staged) as c:
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 10
    c.close()
    assert (home / "restic.calls").read_text().startswith("backup --quiet --tag hourly")


def _restic_exits(home: Path, code: int, stderr: str) -> None:
    (home / ".local/bin/restic").write_text(f"#!/bin/bash\nprintf '%s' '{stderr}' >&2\nexit {code}\n")


def test_hourly_accepts_files_deleted_during_the_run(fake_home):
    # 19.12: a yt-inbox video was removed while restic ran; restic saved the snapshot and exited 3.
    home, env = fake_home
    _restic_exits(
        home,
        3,
        "error: lstat /home/x/private/yt-inbox/a.mp4: no such file or directory\nWarning: at least one source file could not be read\n",
    )
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "snapshot is saved" in r.stderr
    assert not (Path(env["XDG_STATE_HOME"]) / "tradedesk-backup.failed").exists()


@pytest.mark.parametrize(
    ("code", "stderr"),
    [
        (3, "error: open /home/x/private/a: permission denied\nWarning: at least one source file could not be read\n"),
        (
            3,
            "error: lstat /home/x/a.mp4: no such file or directory\n"
            "error: read /home/x/b: input/output error\n"
            "Warning: at least one source file could not be read\n",
        ),
        (3, "Warning: at least one source file could not be read\n"),
        (1, "error: lstat /home/x/a.mp4: no such file or directory\n"),
    ],
)
def test_hourly_still_fails_on_other_errors(fake_home, code, stderr):
    home, env = fake_home
    _restic_exits(home, code, stderr)
    r = _run(env)
    assert r.returncode == 1
    assert "backup hourly failed: restic backup" in r.stderr


def test_hourly_skips_while_another_backup_holds_the_lock(fake_home):
    home, env = fake_home
    stage = home / ".cache/tradedesk-backup"
    stage.mkdir(parents=True)
    with open(stage / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "skipped" in r.stdout
    assert not (home / "restic.calls").exists()
    assert not (stage / "tradedesk.sqlite").exists()
