"""scripts/disk_report.py: read-only disk report (item 589 of docs/ideas/IDEA-20261102-standing-improvements.md)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "disk_report.py"
_spec = importlib.util.spec_from_file_location("disk_report", _SCRIPT)
dr = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("disk_report", dr)  # dataclasses look the module up by name
_spec.loader.exec_module(dr)

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
GIB = 1024**3


def _write(p: Path, n: int) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(os.urandom(n))  # random: no sparse or compressed blocks
    return p


def _report(pct_used: int, targets: list[dict]) -> dict:
    used = pct_used * GIB
    return {
        "as_of": "2026-12-09T10:00:00Z",
        "disk": {"mount": "/", "total": 100 * GIB, "used": used, "free": 100 * GIB - used, "pct": float(pct_used)},
        "threshold_pct": 80.0,
        "warning": dr.is_warning(float(pct_used)),
        "targets": targets,
    }


# ---- pure logic ----


def test_usage_pct_is_the_df_share():
    assert dr.usage_pct(62, 38) == pytest.approx(62.0)
    assert dr.usage_pct(50, 25) == pytest.approx(200 / 3)  # reserved blocks are left out, as in df
    assert dr.usage_pct(0, 0) is None


@pytest.mark.parametrize(("pct", "warn"), [(79.9, False), (80.0, True), (95.0, True), (None, False)])
def test_threshold(pct, warn):
    assert dr.is_warning(pct, 80.0) is warn


def test_fmt_bytes():
    assert dr.fmt_bytes(None) == "n/a"
    assert dr.fmt_bytes(512) == "512 B"
    assert dr.fmt_bytes(1536) == "1.5 KiB"
    assert dr.fmt_bytes(3 * 1024**2) == "3.0 MiB"
    assert dr.fmt_bytes(120 * GIB) == "120.0 GiB"
    assert dr.fmt_bytes(5000 * GIB) == "5000.0 GiB"


def test_summary_line_ranks_top_level_targets_and_lists_na():
    targets = [
        {"label": "data", "path": "/d", "bytes": 60 * GIB, "unreadable": 0, "within": None},
        {"label": "backups", "path": "/d/b", "bytes": 59 * GIB, "unreadable": 0, "within": "data"},  # nested: skipped
        {"label": "cache", "path": "/c", "bytes": 30 * GIB, "unreadable": 2, "within": None},
        {"label": "private", "path": "/p", "bytes": 12 * GIB, "unreadable": 0, "within": None},
        {"label": "tiny", "path": "/t", "bytes": 1, "unreadable": 0, "within": None},
        {"label": "gone", "path": "/g", "bytes": None, "error": "немає", "unreadable": 0, "within": None},
    ]
    line = dr.summary_line(_report(62, targets))
    assert line == ("Диск 62.0 % (62.0 GiB з 100.0 GiB); найбільші: data 60.0 GiB, cache >= 30.0 GiB, private 12.0 GiB; n/a: gone")
    assert "\n" not in line


def test_summary_and_text_warn_at_the_threshold():
    r = _report(80, [])
    assert r["warning"]
    assert dr.summary_line(r).startswith("WARNING: Диск 80.0 %")
    assert "WARNING: диск / зайнято 80.0 % (поріг 80 %)" in dr.render_text(r)
    calm = _report(62, [])
    assert "WARNING" not in dr.render_text(calm) and "WARNING" not in dr.summary_line(calm)


def test_build_report_without_disk_reading():
    r = dr.build_report({"mount": "/nope", "error": "немає"}, [], NOW)
    assert r["disk"]["pct"] is None and r["warning"] is False
    assert "Диск /nope: n/a (немає)" in dr.render_text(r)
    assert dr.summary_line(r) == "Диск n/a"


# ---- walking a tree (tmp_path) ----


def test_measure_sizes_top_children_and_hardlinks(tmp_path):
    root = tmp_path / "data"
    _write(root / "big" / "a.bin", 300_000)
    _write(root / "big" / "sub" / "b.bin", 200_000)
    c = _write(root / "small" / "c.bin", 100_000)
    os.link(c, root / "small" / "c-link.bin")  # same inode: counted once
    _write(root / "top.bin", 150_000)
    (root / "loop").symlink_to(tmp_path)  # not followed (counted as an entry of its own few bytes)

    e = dr.measure(dr.Target("data", root), top=2)
    assert e.error is None and e.unreadable == 0
    assert e.files == 5  # a.bin, b.bin, one name of c.bin, top.bin and the symlink
    assert 750_000 <= e.bytes < 750_000 + 100_000  # data plus directory and tail blocks, c.bin once
    assert [c["name"] for c in e.top] == ["big/", "top.bin"]
    assert e.top[0]["bytes"] >= 500_000


def test_missing_and_unreadable_paths_are_na(tmp_path):
    gone = dr.measure(dr.Target("gone", tmp_path / "nope"))
    assert gone.bytes is None and gone.error == "немає"

    locked = tmp_path / "locked"
    _write(locked / "x.bin", 1000)
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):  # root ignores the mode
            pytest.skip("running as root")
        e = dr.measure(dr.Target("locked", locked))
        assert e.bytes is None and e.error == "немає доступу"
    finally:
        locked.chmod(0o700)


def test_unreadable_subdir_gives_a_lower_bound(tmp_path):
    root = tmp_path / "r"
    _write(root / "ok" / "a.bin", 40_000)
    sub = root / "secret"
    _write(sub / "b.bin", 40_000)
    sub.chmod(0)
    try:
        if os.access(sub, os.R_OK):
            pytest.skip("running as root")
        e = dr.measure(dr.Target("r", root))
        assert e.unreadable == 1 and e.bytes is not None and e.bytes >= 40_000
        assert dr.fmt_size(dr.asdict(e)).startswith(">= ")
    finally:
        sub.chmod(0o700)


class _FailingScandir:
    """``os.scandir`` stand-in that yields the real entries of one directory, then fails mid-listing (EIO)."""

    def __init__(self, real, path):
        self._it = real(path)
        self._n = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._it.close()

    def __iter__(self):
        return self

    def __next__(self):
        if self._n >= 1:
            raise OSError(5, "Input/output error")
        self._n += 1
        return next(self._it)


def test_readdir_error_mid_listing_gives_a_lower_bound(tmp_path, monkeypatch):
    root = tmp_path / "r"
    _write(root / "ok" / "a.bin", 40_000)
    sub = root / "flaky"
    _write(sub / "b.bin", 40_000)
    _write(sub / "c.bin", 40_000)
    real = os.scandir

    def scandir(path):
        return _FailingScandir(real, path) if os.fspath(path) == str(sub) else real(path)

    monkeypatch.setattr(dr.os, "scandir", scandir)
    e = dr.measure(dr.Target("r", root))
    assert e.error is None and e.unreadable == 1
    assert e.files == 2  # a.bin and the one name listed before the failure
    assert e.bytes >= 80_000  # partial count kept as a lower bound
    assert dr.fmt_size(dr.asdict(e)).startswith(">= ")


class _OtherDev:
    """A stat result of another device (a mount point), the rest of the fields as given."""

    def __init__(self, st):
        self._st = st
        self.st_dev = st.st_dev + 1

    def __getattr__(self, name):
        return getattr(self._st, name)


class _Entry:
    """``os.DirEntry`` stand-in whose stat reports another device (a file system mounted there)."""

    def __init__(self, real):
        self._e = real
        self.name, self.path = real.name, real.path

    def is_dir(self, follow_symlinks=True):
        return self._e.is_dir(follow_symlinks=follow_symlinks)

    def stat(self, follow_symlinks=True):
        return _OtherDev(self._e.stat(follow_symlinks=follow_symlinks))


def _mounts_at(monkeypatch, *mounts: Path) -> None:
    real = os.scandir
    names = {str(m) for m in mounts}

    class _Scan:
        def __init__(self, path):
            self._it = real(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._it.close()

        def __iter__(self):
            return (_Entry(e) if e.path in names else e for e in self._it)

    monkeypatch.setattr(dr.os, "scandir", _Scan)


def test_other_file_systems_inside_are_skipped_like_du_x(tmp_path, monkeypatch):
    """Review 2026-12-09-disk-report, point 3: a volume mounted under a target is not this disk's share."""
    root = tmp_path / "data"
    _write(root / "a.bin", 40_000)
    _write(root / "mnt" / "huge.bin", 400_000)  # a mount point right under the target
    _write(root / "deep" / "b.bin", 40_000)
    _write(root / "deep" / "vol" / "huge.bin", 400_000)  # and one further down
    _mounts_at(monkeypatch, root / "mnt", root / "deep" / "vol")
    e = dr.measure(dr.Target("data", root))
    assert e.error is None and e.other_fs == 2 and e.files == 2
    assert 80_000 <= e.bytes < 200_000  # neither huge.bin
    assert [c["name"] for c in e.top] == ["deep/", "a.bin"]  # the mount point is not listed
    r = dr.build_report({"mount": "/", "total": 100, "used": 50, "free": 50}, [e], NOW)
    assert "інших томів пропущено: 2" in dr.render_text(r)


def test_targets_resolving_to_one_path_are_not_counted_twice(tmp_path):
    """Review point 4: a symlinked target that lands on (or inside) another target is marked within it."""
    data = tmp_path / "data"
    _write(data / "x.bin", 100_000)
    _write(data / "sub" / "y.bin", 50_000)
    (tmp_path / "alias").symlink_to(data)
    (tmp_path / "inner").symlink_to(data / "sub")
    _write(tmp_path / "other" / "z.bin", 10_000)
    targets = [
        dr.Target("inner", tmp_path / "inner"),  # nested, listed before its container
        dr.Target("data", data),
        dr.Target("alias", tmp_path / "alias"),  # the same path as "data", later: the copy
        dr.Target("other", tmp_path / "other"),
        dr.Target("gone", tmp_path / "data-nope"),  # a prefix of "data" as a string, not a parent
    ]
    r = dr.collect(targets, str(tmp_path), now=NOW)
    by = {t["label"]: t for t in r["targets"]}
    assert by["inner"]["within"] == "data" and by["alias"]["within"] == "data"
    assert by["data"]["within"] is None and by["other"]["within"] is None and by["gone"]["within"] is None
    line = dr.summary_line(r, n=5)
    assert line.count("data ") == 1 and "alias" not in line and "inner" not in line and "other " in line


def test_mark_nested_keeps_given_within_and_skips_na_containers():
    a = dr.Entry("a", "/a", bytes=None, error="немає", real="/x")
    b = dr.Entry("b", "/b", bytes=10, real="/x/y")
    c = dr.Entry("c", "/c", bytes=5, within="b", real="/z")
    dr.mark_nested([a, b, c])
    assert b.within is None  # an n/a container counts nothing, so b stays in the summary
    assert c.within == "b"
    root = dr.Entry("root", "/", bytes=1, real="/")
    d = dr.Entry("d", "/d", bytes=1, real="/d")
    dr.mark_nested([d, root])
    assert d.within == "root" and root.within is None


def _bytes_name(d: Path) -> str:
    """Create ``\\xff\\xfe.bin`` (not UTF-8) in ``d``; skip where the file system refuses such names."""
    d.mkdir(parents=True, exist_ok=True)
    try:
        with open(os.path.join(os.fsencode(d), b"\xff\xfe.bin"), "wb") as f:
            f.write(os.urandom(50_000))
    except OSError:
        pytest.skip("file system rejects non-UTF-8 names")
    return os.fsdecode(b"\xff\xfe.bin")


def test_non_utf8_name_does_not_break_out(tmp_path, capsys):
    home = tmp_path / "home"
    _bytes_name(home / ".cache" / "tradedesk-agents")
    args = ["--home", str(home), "--agent-home", str(tmp_path / "a"), "--data-dir", str(tmp_path / "v"), "--mount", str(tmp_path)]
    out = tmp_path / "disk.txt"
    assert dr.main([*args, "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert out.read_text(encoding="utf-8") == printed
    assert "\\xff\\xfe.bin" in printed

    assert dr.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    by = {t["label"]: t for t in data["targets"]}
    assert by["agents cache"]["top"][0]["name"] == "\\xff\\xfe.bin"


def test_collect_on_tmp_tree_never_raises(tmp_path):
    _write(tmp_path / "home" / "private" / "p.bin", 20_000)
    targets = dr.default_targets(tmp_path / "home", tmp_path / "var", tmp_path / "agent")
    r = dr.collect(targets, str(tmp_path), now=NOW)
    by = {t["label"]: t for t in r["targets"]}
    assert by["private"]["bytes"] >= 20_000
    assert by["collector data"]["bytes"] is None and by["collector data"]["error"] == "немає"
    assert by["db backups"]["within"] == "collector data"
    assert r["disk"]["pct"] is not None and r["as_of"] == "2026-12-09T10:00:00Z"
    assert "n/a" in dr.summary_line(r)


def test_doctor_line_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(dr, "collect", boom)
    assert dr.doctor_line() == "Диск: звіт не вдався (RuntimeError)"


# ---- CLI ----


def test_main_out_and_json(tmp_path, capsys):
    home = tmp_path / "home"
    _write(home / ".cache" / "tradedesk-agents" / "x.bin", 30_000)
    args = ["--home", str(home), "--agent-home", str(tmp_path / "a"), "--data-dir", str(tmp_path / "v"), "--mount", str(tmp_path)]

    out = tmp_path / "rep" / "disk.txt"
    assert dr.main([*args, "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert out.read_text(encoding="utf-8") == printed
    assert "agents cache:" in printed and "x.bin" in printed and "n/a (немає)" in printed

    assert dr.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["summary"].startswith(("Диск ", "WARNING: Диск "))
    assert {t["label"] for t in data["targets"]} >= {"private", "agents cache", "collector data", "claude sessions"}

    assert dr.main([*args, "--summary", "--threshold", "0"]) == 0
    assert capsys.readouterr().out.startswith("WARNING: Диск ")


def test_main_out_failure_returns_1(tmp_path, capsys):
    blocker = _write(tmp_path / "file", 1)
    dirs = ["--home", str(tmp_path), "--agent-home", str(tmp_path), "--data-dir", str(tmp_path / "v"), "--mount", str(tmp_path)]
    rc = dr.main([*dirs, "--summary", "--out", str(blocker / "x.txt")])
    assert rc == 1
    assert "--out:" in capsys.readouterr().err
