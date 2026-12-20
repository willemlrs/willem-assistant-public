import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from core.accounts import Account
from core.ai_engine import AIEngineError
from core.models import DraftRef, MailMessage
from core.notion_client import NotionConfig, PageBlock, PageContent, WillemNotionClient
from core.triage import EMAIL_TOOL, INBOX_TOOL, InboxItem, parse_when, triage_emails, triage_inbox
from tests.fakes import default_fake, rich
from workflows import evening_triage

TZ = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 9, 29, 19, 0, tzinfo=TZ)
ACCOUNTS = [Account("work", "google", "alex@example.com"), Account("outlook", "microsoft", "alex@example.com")]


def mail(msg_id, account, subject, sender="Alex <alex.doe@example.com>"):
    return MailMessage(msg_id, account, "google", f"t-{msg_id}", sender, subject,
                       datetime(2026, 9, 29, 15, tzinfo=TZ), snippet="…", body=f"Corps de {subject}")


class FakeMailbox:
    def __init__(self, account, messages, statuses):
        self.account, self.messages, self.statuses = account, messages, statuses
        self.drafts = []

    def list_messages(self, since, *, until=None, unread_only=False, limit=50, sent=False):
        if sent:
            return []
        assert not unread_only
        return list(self.messages)

    def reply_status(self, message):
        return self.statuses.get(message.id)

    def create_reply_draft(self, message, body):
        self.drafts.append((message.id, body))
        return DraftRef(self.account, f"d-{message.id}", "https://mail/draft", False)


DECISIONS = {
    "Contrat Example Co": {"categorie": "À répondre", "raison": "Alex attend un retour", "brouillon": "Bonjour Alex,\nMerci.",
                    "taches": [{"titre": "Relancer Alex Doe (Example Co)", "type": "Email à envoyer",
                                "date": "2026-10-02T10:00", "lie_a": "Alex Doe (Example Co)"}]},
    "Newsletter": {"categorie": "À ignorer", "raison": "newsletter"},
    "Question": {"categorie": "En attente", "raison": "À voir", "a_arbitrer": True},
}


class FakeEngine:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def structured(self, system, user, tool, *, max_tokens=8000):
        self.calls.append((tool["name"], user))
        if self.fail:
            raise AIEngineError("Anthropic — erreur 529 : overloaded")
        if tool["name"] == EMAIL_TOOL["name"]:
            found = re.findall(r"## (E\d+) — compte \[[^\]]+\].*?Objet : ([^\n]*)", user, re.S)
            return {"emails": [{"cle": key, **DECISIONS[subject]} for key, subject in found]}
        keys = re.findall(r"- (I\d+) :", user)
        return {"elements": [
            {"cle": k, "action": "calendrier", "raison": "rdv",
             "tache": {"titre": "Appel Bruno", "type": "RDV", "date": "2026-10-01T10:00", "lie_a": "Bruno"}}
            for k in keys
        ]}


@pytest.fixture
def wired(monkeypatch, tmp_path):
    notion = default_fake()
    notion.block_store["inbox"] = [
        {"id": "i0", "type": "paragraph", "has_children": False, "paragraph": {"rich_text": rich("Note ici en vrac.")}},
        {"id": "h1", "type": "heading_2", "has_children": False, "heading_2": {"rich_text": rich("À traiter")}},
        {"id": "i1", "type": "bulleted_list_item", "has_children": False,
         "bulleted_list_item": {"rich_text": rich("Appel Bruno jeudi 10h")}},
        {"id": "i2", "type": "bulleted_list_item", "has_children": False, "bulleted_list_item": {"rich_text": []}},
    ]
    boxes = {
        "work": FakeMailbox("work", [mail("m1", "work", "Contrat Example Co"), mail("m2", "work", "Newsletter")], {}),
        "outlook": FakeMailbox("outlook", [mail("m3", "outlook", "Question"), mail("m4", "outlook", "Déjà vu")],
                               {"m4": "replied"}),
    }
    ctx = {"notion": notion, "boxes": boxes, "engine": FakeEngine(), "dry_run_flags": []}

    def mail_provider(account, dry_run=False):
        ctx["dry_run_flags"].append(dry_run)
        return boxes[account.label]

    monkeypatch.delenv("EVENING_CREATE_DRAFTS", raising=False)
    monkeypatch.setattr(evening_triage.settings, "timezone", lambda: TZ)
    monkeypatch.setattr(evening_triage.settings, "project_path", lambda p: tmp_path / p)
    monkeypatch.setattr(
        evening_triage.NotionConfig, "from_env",
        classmethod(lambda cls, dry_run=None: NotionConfig(token="t", timezone=TZ, dry_run=bool(dry_run))),
    )
    monkeypatch.setattr(evening_triage, "WillemNotionClient", lambda config: WillemNotionClient(config, client=notion))
    monkeypatch.setattr(evening_triage, "load_accounts", lambda: ACCOUNTS)
    monkeypatch.setattr(evening_triage.providers, "mail_provider", mail_provider)
    monkeypatch.setattr(evening_triage.AIEngine, "from_env", classmethod(lambda cls: ctx["engine"]))
    return ctx


def _creates(notion):
    return [p for kind, p in notion.writes if kind == "create" and p["parent"]["type"] == "data_source_id"]


def test_full_evening_run(wired):
    result = evening_triage.run(dry_run=False, now=NOW)
    assert result.complete
    email_calls = [u for name, u in wired["engine"].calls if name == EMAIL_TOOL["name"]]
    assert len(email_calls) == 1 and "Déjà vu" not in email_calls[0]
    assert wired["boxes"]["work"].drafts == [("m1", "Bonjour Alex,\nMerci.")]
    assert wired["boxes"]["outlook"].drafts == []

    titles = [p["properties"]["Titre"]["title"][0]["text"]["content"] for p in _creates(wired["notion"])]
    assert titles == ["Relancer Alex Doe (Example Co)", "Appel Bruno"]
    assert ("delete", {"block_id": "i1"}) in wired["notion"].writes
    assert all(p.get("block_id") != "i0" for k, p in wired["notion"].writes if k == "delete")

    report = result.markdown
    assert "## À arbitrer" in report and "Question" in report
    assert "brouillon prêt" in report and "déjà répondu" in report
    assert "Triage du soir du" in wired["notion"].writes[-1][1]["properties"]["title"]["title"][0]["text"]["content"]


def test_second_run_skips_already_processed(wired):
    evening_triage.run(dry_run=False, now=NOW)
    wired["engine"].calls.clear()
    result = evening_triage.run(dry_run=False, now=NOW.replace(hour=21))
    assert [n for n, _ in wired["engine"].calls] == []
    assert len(wired["boxes"]["work"].drafts) == 1
    assert result.complete and result.decisions == []


def test_dry_run_writes_nothing(wired, tmp_path):
    result = evening_triage.run(dry_run=True, now=NOW)
    assert wired["notion"].writes == []
    assert set(wired["dry_run_flags"]) == {True}
    assert not (tmp_path / "state").exists() or not any((tmp_path / "state").iterdir())
    assert result.local_path.exists() and "dry-run" in result.markdown


def test_drafts_can_be_disabled(wired, monkeypatch):
    monkeypatch.setenv("EVENING_CREATE_DRAFTS", "false")
    result = evening_triage.run(dry_run=False, now=NOW)
    assert wired["boxes"]["work"].drafts == []
    assert "Réponses proposées" in result.markdown and "> Bonjour Alex," in result.markdown


def test_existing_draft_is_not_duplicated(wired):
    wired["boxes"]["work"].statuses["m1"] = "draft"
    result = evening_triage.run(dry_run=False, now=NOW)
    assert wired["boxes"]["work"].drafts == []
    assert "un brouillon existait déjà" in result.markdown


def test_claude_failure_marks_nothing_processed(wired):
    wired["engine"] = FakeEngine(fail=True)
    result = evening_triage.run(dry_run=False, now=NOW)
    assert not result.complete
    assert not any(k == "delete" for k, _ in wired["notion"].writes)
    assert any("Tri des e-mails" in w for w in result.warnings)
    wired["engine"] = FakeEngine()
    retry = evening_triage.run(dry_run=False, now=NOW.replace(hour=21))
    assert retry.complete and len(retry.decisions) == 3


def test_section_items_without_heading_keeps_only_list_items():
    content = PageContent("p", "Inbox", None, [
        PageBlock("a", "paragraph", "Instructions", 0),
        PageBlock("b", "to_do", "Rappeler la banque", 0),
        PageBlock("c", "paragraph", "avant vendredi", 1),
    ])
    assert content.section_items("À traiter") == [("b", "Rappeler la banque — avant vendredi")]


def test_triage_rejects_incomplete_answers():
    class Partial:
        def structured(self, *a, **k):
            return {"emails": [{"cle": "E1", "categorie": "Info", "raison": "ok"}, {"cle": "E9", "categorie": "Info", "raison": "?"}]}

    msgs = [mail("m1", "work", "A"), mail("m2", "work", "B")]
    with pytest.raises(AIEngineError, match="E2"):
        triage_emails(Partial(), msgs, today=date(2026, 9, 29), rules="", open_entries="", tz=TZ)


def test_never_drafts_to_automated_sender():
    class Eager:
        def structured(self, *a, **k):
            return {"emails": [{"cle": "E1", "categorie": "À répondre", "raison": "sondage", "brouillon": "Oui !"}]}

    msgs = [mail("m1", "school", "Sondage", sender="Chat <no-reply@example.com>")]
    [decision] = triage_emails(Eager(), msgs, today=date(2026, 9, 29), rules="", open_entries="", tz=TZ)
    assert decision.category == "Info" and decision.draft == ""


def test_inbox_item_without_task_is_kept():
    class Vague:
        def structured(self, system, user, tool, **k):
            assert tool["name"] == INBOX_TOOL["name"]
            return {"elements": [{"cle": "I1", "action": "calendrier", "raison": "?"}]}

    [decision] = triage_inbox(Vague(), [InboxItem("x", "truc")], today=date(2026, 9, 29), rules="", open_entries="", tz=TZ)
    assert decision.action == "garder"


def test_parse_when():
    assert parse_when("2026-10-02", TZ) == date(2026, 10, 2)
    assert parse_when("2026-10-02T10:00", TZ) == datetime(2026, 10, 2, 10, tzinfo=TZ)
    assert parse_when("jeudi", TZ) is None and parse_when("", TZ) is None
