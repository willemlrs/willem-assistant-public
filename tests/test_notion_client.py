from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from core.notion_client import (
    EntryStatus,
    EntryType,
    NotionConfig,
    NotionConfigError,
    WillemNotionClient,
    markdown_to_blocks,
)
from tests.fakes import default_fake, titled_page

TZ = ZoneInfo("Europe/Paris")


def make_client(dry_run: bool, fake=None) -> tuple[WillemNotionClient, object]:
    fake = fake or default_fake()
    config = NotionConfig(token="test", timezone=TZ, dry_run=dry_run)
    return WillemNotionClient(config, client=fake), fake


def test_pages_are_found_by_title_across_workspace():
    notion, _ = make_client(dry_run=True)
    assert notion.rules_page_id == "rules"
    assert notion.inbox_page_id == "inbox"
    assert notion.read_rules().to_text() == "## Ton\n- Vouvoyer Example Co\n  - [x] Jamais d'envoi"


def test_ambiguous_title_asks_for_explicit_id():
    fake = default_fake()
    fake.page_store["inbox2"] = titled_page("inbox2", "Inbox")
    notion, _ = make_client(dry_run=True, fake=fake)
    with pytest.raises(NotionConfigError, match="NOTION_INBOX_PAGE_ID"):
        _ = notion.inbox_page_id


def test_day_query_respects_timezone():
    notion, _ = make_client(dry_run=True)
    titles = [e.title for e in notion.get_entries_for_day(date(2026, 9, 25))]
    assert titles == ["Call Example Co", "Préparer deck"]


def test_dry_run_never_writes():
    notion, fake = make_client(dry_run=True)
    notion.upsert_calendar_entry("Relance Alex Doe", entry_type=EntryType.EMAIL, linked_to="Alex Doe / Example Co")
    notion.create_calendar_entry("Nouvelle", when=date(2026, 9, 27))
    assert notion.create_briefing_page("Briefing", "## Top 3\n- **A**") is None
    assert fake.writes == []
    assert len(notion.journal) == 3 and all(r.dry_run for r in notion.journal)


def test_upsert_updates_existing_open_entry_and_keeps_status():
    notion, fake = make_client(dry_run=False)
    result = notion.upsert_calendar_entry(
        "Relance Alex Doe",
        when=datetime.combine(date(2026, 9, 26), time(10)),
        linked_to="Alex Doe / Example Co",
        notes="Relancer",
    )
    assert result.action == "updated"
    kind, payload = fake.writes[0]
    assert kind == "update" and payload["page_id"] == "p4"
    assert "Statut" not in payload["properties"]
    assert payload["properties"]["Date"]["date"]["start"] == "2026-09-26T10:00:00+02:00"


def test_upsert_creates_when_missing():
    notion, fake = make_client(dry_run=False)
    result = notion.upsert_calendar_entry("Inconnue", when=date(2026, 9, 27), entry_type=EntryType.TACHE)
    assert result.action == "created"
    kind, payload = fake.writes[0]
    assert payload["parent"] == {"type": "data_source_id", "data_source_id": "ds-cal"}
    assert payload["properties"]["Statut"] == {"select": {"name": EntryStatus.A_FAIRE.value}}


def test_briefing_page_is_created_under_briefings():
    notion, fake = make_client(dry_run=False)
    url = notion.create_briefing_page("Briefing", "## Top 3\n- **Call** Example Co")
    assert url == "https://notion.example/new-page"
    _, payload = fake.writes[0]
    assert payload["parent"] == {"type": "page_id", "page_id": "briefings"}


def test_markdown_to_blocks():
    blocks = markdown_to_blocks("## Titre\n- [ ] faire\n- **gras** puis texte\n1. un\n---\nPara")
    assert [b["type"] for b in blocks] == [
        "heading_2", "to_do", "bulleted_list_item", "numbered_list_item", "divider", "paragraph",
    ]
    bold = blocks[2]["bulleted_list_item"]["rich_text"]
    assert bold[0]["annotations"] == {"bold": True} and bold[0]["text"]["content"] == "gras"
