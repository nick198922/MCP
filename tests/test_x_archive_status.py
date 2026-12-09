import importlib.util
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location("x_archive_status", Path(__file__).resolve().parents[1] / "scripts" / "x_archive_status.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def test_report_counts_months(tmp_path):
    d = tmp_path / "x-Foo"
    d.mkdir()
    (d / "tweets.json").write_text(json.dumps([{"created_at": "2026-10-01"}, {"created_at": "2026-10-05"}, {"date": "2026-11-02"}]))
    (d / "state.json").write_text(json.dumps({"done_months": ["2026-09", "2026-10"]}))
    lines = mod.report(tmp_path, "Foo")
    assert "done_months: 2" in lines[1]
    assert "tweets: 3" in lines[2] and "('2026-10', 2)" in lines[2]


def test_report_missing_files_does_not_raise(tmp_path):
    lines = mod.report(tmp_path, "Nope")
    assert "ERR" in lines[0] and "state ERR" in lines[1] and "tweets ERR" in lines[2]
