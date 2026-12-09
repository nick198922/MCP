"""scripts/verify_weekend_idio_perp2020.py without network: the calendar check of stage count (FIRST_SAT is a
Saturday, no early week starts before it) catches a shifted calendar."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import verify_weekend_idio_perp2020 as M  # noqa: E402


def _day(y: int, m: int, d: int) -> int:
    return int(datetime(y, m, d, tzinfo=UTC).timestamp()) // 86400


def test_constants_are_saturdays() -> None:
    assert M.FIRST_SAT == _day(2020, 1, 4)
    assert M.is_saturday(M.FIRST_SAT)
    assert M.is_saturday(M.LAST_SAT)
    assert (M.LAST_SAT - M.FIRST_SAT) % 7 == 0


def test_is_saturday_rejects_other_days() -> None:
    assert not M.is_saturday(M.FIRST_SAT + 1)  # Sunday 2020-01-05
    assert not M.is_saturday(_day(2020, 1, 3))  # Friday


def test_check_calendar_accepts_the_expected_weeks() -> None:
    M.check_calendar([{"sat": M.FIRST_SAT + 7 * k, "rows": []} for k in range(3)])


def test_check_calendar_rejects_a_week_before_first_sat() -> None:
    with pytest.raises(AssertionError, match="before FIRST_SAT"):
        M.check_calendar([{"sat": M.FIRST_SAT - 7, "rows": []}, {"sat": M.FIRST_SAT, "rows": []}])


def test_check_calendar_rejects_a_shifted_week() -> None:
    with pytest.raises(AssertionError, match="not a Saturday"):
        M.check_calendar([{"sat": M.FIRST_SAT + 1, "rows": []}])


def test_check_calendar_rejects_a_non_saturday_first_sat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(M, "FIRST_SAT", _day(2020, 1, 1))  # a Wednesday
    with pytest.raises(AssertionError, match="FIRST_SAT .* is not a Saturday"):
        M.check_calendar([{"sat": _day(2020, 1, 4), "rows": []}])


def test_check_calendar_rejects_empty_weeks() -> None:
    with pytest.raises(AssertionError, match="no weeks"):
        M.check_calendar([])


def _keep_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the reused modules' globals so monkeypatch restores them after configure() rewrites them."""
    for mod, names in ((M.fc, ("FIRST_MONTH", "LAST_MONTH")), (M.vwr, ("FIRST_SAT", "LAST_SAT"))):
        for name in names:
            monkeypatch.setattr(mod, name, getattr(mod, name))


def test_configure_points_the_calendar_at_2020(monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_globals(monkeypatch)
    M.configure()
    assert M.vwr.saturdays()[0] == M.FIRST_SAT == _day(2020, 1, 4)
    assert M.vwr.saturdays()[-1] == M.LAST_SAT == _day(2021, 10, 30)
    assert (M.fc.FIRST_MONTH, M.fc.LAST_MONTH) == ("2020-01", "2021-11")


def test_check_configured_catches_a_no_op_configure(monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_globals(monkeypatch)
    monkeypatch.setattr(M.vwr, "FIRST_SAT", _day(2021, 11, 6))  # the card's own calendar, as if configure() did nothing
    with pytest.raises(AssertionError, match="vwr calendar 2021-11-06"):
        M.check_configured()
