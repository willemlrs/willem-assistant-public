import json
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from core.accounts import Account
from core.ai_engine import AIEngineError, Briefing
from core.models import CalendarEvent, MailMessage, ProviderError
from core.notion_client import NotionConfig, WillemNotionClient
from tests.fakes import child_page, default_fake, objective_page, titled_page
from workflows import morning_briefing

TZ = ZoneInfo("Europe/Paris")
DAY = date(2026, 9, 25)
ACCOUNTS = [
    Account("work", "google", "alex@example.com"),
    Account("perso", "google", "alex@example.com", calendar=False),
    Account("outlook", "microsoft", "alex@example.com"),
]


class FakeCalendar:
    def __init__(self, account, fail=False):
        self.account, self.fail = account, fail

    def get_events(self, start, end):
        self.window = (start, end)
        if self.fail:
            raise ProviderError(f"[{self.account}] jeton expiré")
        return [CalendarEvent(f"e-{self.account}", self.account, f"RDV {self.account}",
                              datetime(2026, 9, 25, 12, tzinfo=TZ), datetime(2026, 9, 25, 13, tzinfo=TZ))]


class FakeMail:
    def __init__(self, account):
        self.account = account

    def list_messages(self, since, *, until=None, unread_only=False, limit=50, sent=False):
        if sent:
            if self.account != "work":
                return []
            return [MailMessage("s-1", "work", "google", "t", "Alex <alex@example.com>", "Re: Suivi Example Co",
                                datetime(2026, 9, 24, 16, tzinfo=TZ), snippet="Hi Alex, following up",
                                to=["Alex Doe <alex.doe@example.com>"])]
        assert unread_only
        return [
            MailMessage(f"m-{self.account}", self.account, "google", "t", "Alex <alex.doe@example.com>",
                        f"Contrat {self.account}", datetime(2026, 9, 25, 5, tzinfo=TZ), snippet="On signe ?"),
            MailMessage(f"a-{self.account}", self.account, "google", "t", "Google <no-reply@accounts.google.com>",
                        "Alerte de sécurité", datetime(2026, 9, 25, 4, tzinfo=TZ), snippet="Nouvelle connexion"),
        ]


class FakeAI:
    def __init__(self, fail=False):
        self.fail = fail
        self.received = {}
        self.reconcile_input = ""

    def structured(self, system, user, tool, **_):
        self.reconcile_input = user
        keys = re.findall(r"- (C\d+) : .*Relance Alex Doe", user)
        return {"entrees": [{"cle": k, "preuve": "E-mail envoyé à Alex le 24/09"} for k in keys]}

    def morning_briefing(self, **kwargs):
        if self.fail:
            raise AIEngineError("Anthropic — erreur 529 : overloaded")
        self.received = kwargs
        return Briefing("Journée Example Co chargée", "## Top 3 du jour\n- **Relancer Alex**", "fake")


@pytest.fixture
def wired(monkeypatch, tmp_path):
    fake_notion = default_fake()
    state = {"ai": FakeAI(), "notion": fake_notion, "failing_calendars": set(), "calendars": []}
    monkeypatch.setattr(morning_briefing.settings, "timezone", lambda: TZ)
    monkeypatch.setattr(morning_briefing.settings, "project_path", lambda p: tmp_path / p)
    monkeypatch.setattr(
        morning_briefing.NotionConfig, "from_env",
        classmethod(lambda cls, dry_run=None: NotionConfig(token="t", timezone=TZ, dry_run=bool(dry_run))),
    )
    monkeypatch.setattr(
        morning_briefing, "WillemNotionClient", lambda config: WillemNotionClient(config, client=fake_notion)
    )
    monkeypatch.setattr(morning_briefing, "load_accounts", lambda: ACCOUNTS)
    monkeypatch.setattr(
        morning_briefing.providers, "calendar_provider",
        lambda a: state["calendars"].append(cal := FakeCalendar(a.label, fail=a.label in state["failing_calendars"])) or cal,
    )
    monkeypatch.setattr(morning_briefing.providers, "mail_provider", lambda a, dry_run=False: FakeMail(a.label))
    monkeypatch.setattr(morning_briefing.AIEngine, "from_env", classmethod(lambda cls: state["ai"]))
    monkeypatch.setattr(morning_briefing, "read_project", lambda today, notion=None: "")
    return state


def test_full_briefing_reads_every_account(wired):
    result = morning_briefing.run(DAY, dry_run=False)
    received = wired["ai"].received
    assert "work — Vendredi 25/09 12:00–13:00 — RDV work" in received["events"]
    assert "Premier relevé Notion" in received["progress"]
    assert "outlook —" in received["events"] and "perso —" not in received["events"]
    start, end = wired["calendars"][0].window
    assert (end - start).days == 14
    assert all(f"Contrat {label}" in received["emails"] for label in ("work", "perso", "outlook"))
    assert "Veille tardive" in received["tasks"] and "(en retard)" in received["tasks"]
    assert "Vouvoyer Example Co" in received["rules"]
    assert "podcast" in received["inbox"]
    assert result.notion_url == "https://notion.example/new-page"
    assert result.warnings == []
    assert "Journée Example Co chargée" in result.local_path.read_text(encoding="utf-8")


def test_done_task_is_closed_and_not_repeated(wired):
    recent = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    wired["notion"].objectives = [
        objective_page("o1", "Réécrire à Alex", "Fait", edited=recent),
        objective_page("o2", "Relancer Pat et Sam", "En cours"),
        objective_page("o3", "Vieux truc", "Fait", edited="2026-08-01T10:00:00.000Z"),
    ]
    result = morning_briefing.run(DAY, dry_run=False)
    received = wired["ai"].received
    assert "Relance Alex Doe" not in received["tasks"]
    assert "Relancer Pat et Sam" in received["objectives"] and "Réécrire à Alex" not in received["objectives"]
    assert "Objectif clos" in received["activity"] and "Vieux truc" not in received["activity"]
    assert "E-mail envoyé" in received["activity"] and "Alex Doe <alex.doe@example.com>" in received["activity"]
    assert "following up" in received["activity"]
    updates = [p for k, p in wired["notion"].writes if k == "update" and p.get("page_id") == "p4"]
    assert updates and updates[0]["properties"]["Statut"]["select"]["name"] == "Fait"
    assert "clôturées automatiquement" in result.local_path.read_text(encoding="utf-8")


def test_security_alerts_never_reach_the_briefing(wired):
    morning_briefing.run(DAY, dry_run=True)
    assert "Alerte de sécurité" not in wired["ai"].received["emails"]


def test_one_failing_account_does_not_block_the_others(wired):
    wired["failing_calendars"].add("outlook")
    result = morning_briefing.run(DAY, dry_run=True)
    assert "RDV work" in wired["ai"].received["events"]
    assert any("Agenda [outlook]" in w for w in result.warnings)


def test_dry_run_writes_nothing_to_notion(wired):
    result = morning_briefing.run(DAY, dry_run=True)
    assert wired["notion"].writes == []
    assert result.notion_url is None
    assert result.local_path.exists()


def test_rerun_same_day_replaces_notion_page(wired):
    wired["notion"].block_store["briefings"] = [child_page("old", "Briefing du vendredi 25 septembre 2026")]
    morning_briefing.run(DAY, dry_run=False)
    trashed = [p for k, p in wired["notion"].writes if k == "update" and p.get("page_id") == "old"]
    assert trashed and trashed[0]["in_trash"] is True


def test_edited_briefing_is_kept_and_remembered(wired, tmp_path):
    title = "Briefing du vendredi 25 septembre 2026"
    notion = wired["notion"]
    notion.block_store["briefings"] = [child_page("old", title)]
    notion.page_store["old"] = {**titled_page("old", title), "url": "https://notion.example/old"}
    notion.block_store["old"] = [{
        "id": "b1", "type": "paragraph", "has_children": False,
        "paragraph": {"rich_text": [{"plain_text": "Ligne corrigée"}]},
    }]
    folder = tmp_path / "briefings"
    folder.mkdir()
    (folder / "2026-09-25.generated.txt").write_text("Ligne originale\n", encoding="utf-8")

    result = morning_briefing.run(DAY, dry_run=False)

    trashed = [p for k, p in notion.writes if k == "update" and p.get("in_trash") and p.get("page_id") == "old"]
    assert trashed == []
    assert result.notion_url == "https://notion.example/old"
    notes = (tmp_path / "state" / "questions.json").read_text(encoding="utf-8")
    assert "Ligne corrigée" in notes and "Ligne originale" in notes


def test_wrong_weekdays_are_rewritten_before_publication(wired):
    wired["ai"].morning_briefing = lambda **_: Briefing(
        "BAN deadline demain (02/10 23h59)",
        "## 🎯 Top 3 du jour\n- x\n\n## 📅 Agenda\n**Dimanche 06/10**\n- Riley : call lundi 07/10 09h.\n",
        "fake",
    )
    result = morning_briefing.run(date(2026, 10, 2), dry_run=True)
    text = result.local_path.read_text(encoding="utf-8")
    assert "**Mardi 06/10**" in text
    assert "call mercredi 07/10 09h." in text
    assert "aujourd'hui (02/10 23h59)" in text
    assert "Dimanche 06/10" not in text


def test_new_workspace_page_is_seen_and_private_pages_are_not(wired, tmp_path):
    morning_briefing.run(DAY, dry_run=True)
    folder = tmp_path / "state" / "notion-snapshots"
    (folder / f"{DAY.isoformat()}.json").rename(folder / "2026-09-24.json")
    wired["notion"].page_store["launch"] = {
        **titled_page("launch", "Product Launch 2027"),
        "parent": {"type": "page_id", "page_id": "other"},
        "last_edited_time": "2026-09-25T18:00:00.000Z",
    }
    wired["notion"].page_store.pop("other")

    result = morning_briefing.run(DAY, dry_run=True)

    text = result.local_path.read_text(encoding="utf-8")
    section = text.split("## 📈 Depuis hier", 1)[1]
    assert "Nouvelle page : **Product Launch 2027**" in section
    assert "retirée : **Inbox archive**" in section
    assert "Inbox" not in section.split("Inbox archive")[0]
    assert "Briefings" not in section and "Règles" not in section
    saved = json.loads((folder / f"{DAY.isoformat()}.json").read_text(encoding="utf-8"))
    ids = {item["id"] for item in saved["items"]}
    assert saved["scope"] == "workspace"
    assert {"launch", "ds-cal"} <= ids
    assert "inbox" not in ids and "rules" not in ids and "briefings" not in ids


def test_project_coffre_reaches_the_briefing(wired, monkeypatch):
    monkeypatch.setattr(morning_briefing, "read_project", lambda today, notion=None: "Call Jordan déplacé au 27/10.")
    morning_briefing.run(DAY, dry_run=True)
    assert wired["ai"].received["project"] == "Call Jordan déplacé au 27/10."


def test_morning_prompt_uses_the_example_profile_sections():
    from core.ai_engine import morning_system_prompt

    prompt = morning_system_prompt("règle")
    assert "## Work" in prompt and "## Personal" in prompt
    assert prompt.index("## Work") < prompt.index("## Personal")
    assert "Alex Doe" in prompt
    assert "Alex Doe" in prompt


def test_ai_failure_still_delivers_raw_briefing(wired):
    wired["ai"] = FakeAI(fail=True)
    result = morning_briefing.run(DAY, dry_run=True)
    assert not result.briefing.generated_by_ai
    assert "RDV work" in result.briefing.markdown and "Contrat outlook" in result.briefing.markdown
    assert any("Synthèse Claude" in w for w in result.warnings)
