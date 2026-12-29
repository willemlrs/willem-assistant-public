from datetime import datetime, timedelta

import pytest

from core import alerts
from core.ai_engine import AIEngineError, DailyBudgetReached
from core.google_auth import GoogleAuthError
from workflows.common import attempt


def _plain(prop, kind):
    return "".join(part["text"]["content"] for part in prop[kind])


def _text(props):
    """Toute l'alerte en une ligne, après contrôle des propriétés fixes."""
    assert props["Routine"] == {"select": {"name": "willem-assistant"}}
    assert props["Pour"] == {"people": [{"object": "user", "id": alerts.alerts_user_id()}]}
    reason, action = _plain(props["Raison"], "rich_text"), _plain(props["Quoi faire"], "rich_text")
    title = _plain(props["Alerte"], "title")
    assert title.split(" ÉCHEC : ")[1] == alerts.short_reason(reason)
    return f"{title.split(' ÉCHEC : ')[0]} ÉCHEC : {reason} — {action}"


def test_alert_page_has_title_routine_reason_what_to_do_and_is_assigned(no_real_alerts):
    posted, notified = no_real_alerts
    alerts.start("morning", dry_run=False)
    assert alerts.report(AIEngineError("Anthropic — erreur 529 : overloaded")) == "envoyée"
    props = posted[0]
    assert set(props) == {"Alerte", "Routine", "Raison", "Quoi faire", "Pour"}
    assert _plain(props["Alerte"], "title").startswith("Briefing du matin ÉCHEC :")
    assert "529" in _plain(props["Raison"], "rich_text")
    assert "ANTHROPIC_API_KEY" in _plain(props["Quoi faire"], "rich_text")
    assert notified == []


def test_at_most_one_comment_per_cause_and_per_day(no_real_alerts, monkeypatch):
    posted, _ = no_real_alerts
    credits = AIEngineError("Anthropic — erreur 400 : Your credit balance is too low to access the Anthropic API.")
    assert alerts.report(credits) == "envoyée"
    assert alerts.report(credits) == "déjà envoyée"
    assert alerts.report(GoogleAuthError("[work] Jeton expiré ou révoqué")) == "envoyée"  # autre cause
    assert [_text(r).split("ÉCHEC : ")[1].split(" —")[0] for r in posted] == [
        "crédits Anthropic épuisés", "jeton Google expiré ou révoqué (work)",
    ]
    assert "python main.py --auth work" in _text(posted[1])

    tomorrow = datetime.now(alerts.settings.timezone()).date() + timedelta(days=1)
    monkeypatch.setattr(alerts, "_today", lambda: tomorrow)
    assert alerts.report(credits) == "envoyée"  # le lendemain, de nouveau


def test_notion_down_falls_back_to_macos_notification_and_retries_later(no_real_alerts, monkeypatch):
    posted, notified = no_real_alerts

    def down(rich):
        raise ConnectionError("Notion injoignable")

    monkeypatch.setattr(alerts, "poster", down)
    alerts.start("evening", dry_run=False)
    assert alerts.report(DailyBudgetReached()) == "notification"
    assert notified and notified[0][0] == "willem-assistant – Triage du soir" and "ÉCHEC" in notified[0][1]
    monkeypatch.setattr(alerts, "poster", posted.append)
    assert alerts.report(DailyBudgetReached()) == "envoyée"  # non marquée : retentée au prochain échec


def test_dry_run_posts_nothing(no_real_alerts):
    posted, notified = no_real_alerts
    alerts.start("morning", dry_run=True)
    assert alerts.report(RuntimeError("boum")) == "dry-run" and posted == [] and notified == []


def test_any_failed_step_of_a_routine_is_reported(no_real_alerts):
    posted, _ = no_real_alerts
    alerts.start("evening", dry_run=False)
    warnings = []

    def boom():
        raise KeyError("x")

    assert attempt("Inbox Notion", boom, warnings) is None
    assert warnings and "Triage du soir ÉCHEC : Inbox Notion : KeyError" in _text(posted[0])


def test_coffre_update_failure_is_reported(no_real_alerts, tmp_path, monkeypatch):
    from workflows import project_coffre

    posted, _ = no_real_alerts
    monkeypatch.delenv("PROJECT_COFFRE_DIR", raising=False)
    (tmp_path / "copie" / ".git").mkdir(parents=True)

    def fail(args):
        raise project_coffre.ProjectCoffreError("fatal: unable to access 'https://github.com/…'")

    monkeypatch.setattr(project_coffre, "_run", fail)
    alerts.start("morning", dry_run=False)
    path, note = project_coffre.ensure_coffre(tmp_path / "copie")
    assert note.startswith("Copie locale non rafraîchie")
    assert "Briefing du matin ÉCHEC : mise à jour du clone du coffre en échec" in _text(posted[0])


def test_a_crashing_routine_is_reported_then_still_fails(no_real_alerts, monkeypatch):
    import main

    posted, _ = no_real_alerts

    def crash(*_, **__):
        raise ZeroDivisionError("division by zero")

    monkeypatch.setattr(main, "_run_evening", crash)
    with pytest.raises(ZeroDivisionError):
        main.main(["--evening"])
    assert "Triage du soir ÉCHEC : ZeroDivisionError : division by zero — voir logs/assistant.log" in _text(posted[0])


def test_long_reasons_are_shortened_in_the_title_only(no_real_alerts):
    posted, _ = no_real_alerts
    alerts.report(RuntimeError("x" * 300))
    title = _plain(posted[0]["Alerte"], "title")
    assert title.endswith("…") and len(title.split(" ÉCHEC : ")[1]) == alerts.SHORT_REASON
    assert "x" * 300 in _plain(posted[0]["Raison"], "rich_text")
