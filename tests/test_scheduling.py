from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import main
from core import state

TZ = ZoneInfo("America/Los_Angeles")


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setattr(main.settings, "project_path", lambda p: tmp_path / p)


@pytest.mark.parametrize("hour", [6, 7, 8, 10, 12])
def test_runs_during_morning_window(hour):
    assert main.scheduled_should_run(datetime(2026, 9, 29, hour, 30, tzinfo=TZ)) is None


def test_stops_after_noon():
    assert "12h59" in main.scheduled_should_run(datetime(2026, 9, 29, 13, 0, tzinfo=TZ))


def test_skips_once_today_succeeded():
    state.mark_done("morning", datetime(2026, 9, 29).date())
    assert "déjà réussie" in main.scheduled_should_run(datetime(2026, 9, 29, 8, 0, tzinfo=TZ))
    assert main.scheduled_should_run(datetime(2026, 9, 30, 6, 0, tzinfo=TZ)) is None


@pytest.mark.parametrize("hour", [19, 21, 23])
def test_runs_during_evening_window(hour):
    assert main.scheduled_should_run(datetime(2026, 9, 29, hour, 5, tzinfo=TZ), "evening") is None


@pytest.mark.parametrize("hour", [2, 18])
def test_evening_never_runs_outside_window(hour):
    assert main.scheduled_should_run(datetime(2026, 9, 29, hour, 5, tzinfo=TZ), "evening") is not None


def test_routines_have_independent_markers():
    state.mark_done("morning", datetime(2026, 9, 29).date())
    assert main.scheduled_should_run(datetime(2026, 9, 29, 19, 0, tzinfo=TZ), "evening") is None


def test_processed_entries_are_pruned():
    now = datetime(2026, 9, 29, 20, 0, tzinfo=TZ)
    state.save_processed(
        "evening",
        {"a:1": {"at": "2026-09-01T20:00:00-07:00"}, "a:2": {"at": now.isoformat()}},
        now,
    )
    assert set(state.load_processed("evening")) == {"a:2"}
