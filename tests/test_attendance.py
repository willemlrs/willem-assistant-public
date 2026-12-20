from datetime import datetime
from zoneinfo import ZoneInfo

from core.attendance import is_committed, is_not_attending
from core.models import MailMessage
from core.notion_client import EntryType, NotionConfig, WillemNotionClient
from core.triage import TaskProposal, adjust_email_tasks
from core.usage import estimate_usd, over_budget, record, summary_line
from tests.fakes import calendar_page, default_fake
from workflows import commitments
from workflows.briefing_edits import describe_edit

TZ = ZoneInfo("Europe/Paris")


def test_only_accepted_or_owned_events_count():
    assert is_committed(response="accepted", is_organizer=False, other_attendees=2)
    assert is_committed(response="needsAction", is_organizer=True, other_attendees=2)
    assert is_committed(response=None, is_organizer=False, other_attendees=0)
    assert not is_committed(response="needsAction", is_organizer=False, other_attendees=1)
    assert not is_committed(response="tentative", is_organizer=False, other_attendees=1)
    assert not is_committed(response="tentativelyAccepted", is_organizer=False, other_attendees=1)
    assert not is_committed(response="declined", is_organizer=True, other_attendees=0)
    assert is_not_attending("Participer à Sample Career Workshop (School)")
    assert not is_not_attending("Sample Program 2")


def test_email_invitation_never_becomes_a_meeting():
    invite = MailMessage("1", "school", "google", "t", "Campus Career Office <noreply@example.com>",
                         "[YOU'RE INVITED] Sample Career Workshop", datetime(2026, 9, 28, tzinfo=TZ))
    person = MailMessage("2", "work", "google", "t", "Alex Doe <alex.doe@example.com>",
                         "Can we meet Tuesday?", datetime(2026, 9, 28, tzinfo=TZ))
    assert adjust_email_tasks(invite, [TaskProposal("Participer à Sample Career Workshop", EntryType.RDV.value)]) == []
    [task] = adjust_email_tasks(person, [TaskProposal("Call Jamie", EntryType.RDV.value)])
    assert task.entry_type == EntryType.TACHE.value
    assert task.title.startswith("Répondre à l'invitation")


def test_describe_edit_names_what_willem_changed():
    diff = describe_edit("Ligne originale", "Ligne corrigée")
    assert "Ligne originale" in diff and "Ligne corrigée" in diff
    assert describe_edit("pareil", "pareil") == ""


def test_level_up_entry_is_closed(monkeypatch, tmp_path):
    notion = default_fake()
    notion.entries.append(calendar_page("lvl", "Participer à Sample Career Workshop", "2026-10-06T15:00:00+02:00", entry_type="RDV"))
    monkeypatch.setattr("core.settings.project_path", lambda p: tmp_path / p)
    client = WillemNotionClient(NotionConfig(token="t", timezone=TZ, dry_run=False), client=notion)
    closed = commitments.close_skipped_events(client, datetime(2026, 9, 30, tzinfo=TZ), [])
    assert closed == ["Participer à Sample Career Workshop"]
    update = next(p for k, p in notion.writes if k == "update" and p.get("page_id") == "lvl")
    assert update["properties"]["Statut"]["select"]["name"] == "Fait"


def test_usage_stays_under_a_dollar_and_stops(monkeypatch, tmp_path):
    monkeypatch.setattr("core.settings.project_path", lambda p: tmp_path / p)
    # 200 000 tokens de sortie Haiku = 1 $.
    record("claude-haiku-4-5", output_tokens=200_000)
    assert estimate_usd("claude-haiku-4-5", output_tokens=200_000) == 1.0
    assert over_budget()
    assert "1.00 $" in summary_line()
    # Un modèle inconnu est compté au tarif Sonnet, pour ne pas sous-estimer.
    assert estimate_usd("claude-inconnu", input_tokens=1_000_000) == 3.0
    # Haiku 5.5 : 0,50 $ / MTok en sortie sous 100 000 tokens de prompt, 2,50 au-delà.
    assert estimate_usd("claude-haiku-5-5", output_tokens=2_000_000) == 1.0
    assert estimate_usd("claude-haiku-5-5", input_tokens=50_000) == 0.005
    assert estimate_usd("claude-haiku-5-5", input_tokens=200_000) == 0.1
