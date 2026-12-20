import pytest

from core import claude_history, settings


@pytest.fixture(autouse=True)
def no_real_claude_code_sessions(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_history, "CLAUDE_CODE_PROJECTS", tmp_path / "claude-projects")


@pytest.fixture(autouse=True)
def no_real_state(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "project_path", lambda p: tmp_path / p)


@pytest.fixture(autouse=True)
def fake_alert_ids(monkeypatch):
    monkeypatch.setenv("ALERTS_DATABASE_ID", "00000000-0000-0000-0000-000000000001")
    monkeypatch.setenv("ALERTS_DATA_SOURCE_ID", "00000000-0000-0000-0000-000000000002")
    monkeypatch.setenv("ALERTS_USER_ID", "00000000-0000-0000-0000-000000000003")


@pytest.fixture(autouse=True)
def no_real_alerts(monkeypatch):
    """Jamais de vraie alerte Notion ni de notification macOS depuis les tests : on les retient ici."""
    from core import alerts

    posted, notified = [], []
    monkeypatch.setattr(alerts, "poster", posted.append)
    monkeypatch.setattr(alerts, "notifier", lambda *a: notified.append(a))
    monkeypatch.setitem(alerts._context, "routine", "willem-assistant")
    monkeypatch.setitem(alerts._context, "dry_run", False)
    return posted, notified
