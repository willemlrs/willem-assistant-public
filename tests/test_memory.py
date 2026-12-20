import json
import re
import zipfile
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from core import claude_history
from core.claude_history import HistoryError, load_code_sessions, load_export
from core.notion_client import NotionConfig, PageBlock, PageContent, WillemNotionClient
from tests.fakes import child_page, default_fake
from workflows import memory

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=TZ)


def _export(tmp_path):
    conversations = [
        {
            "uuid": "c1", "name": "Suivi relation Alex Doe (Example Co)",
            "created_at": "2026-09-19T18:00:00Z", "updated_at": "2026-09-24T18:00:00Z",
            "chat_messages": [
                {"sender": "human", "content": [{"type": "text", "text": "Aide-moi à relancer Alex"}]},
                {"sender": "assistant", "content": [{"type": "text", "text": "Voici un brouillon…"}]},
            ],
        },
        {"uuid": "old", "name": "Vieux", "updated_at": "2025-01-01T00:00:00Z",
         "chat_messages": [{"sender": "human", "text": "ancien"}]},
        {"uuid": "empty", "name": "Vide", "updated_at": "2026-09-20T00:00:00Z", "chat_messages": []},
    ]
    path = tmp_path / "export.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("data-2026/conversations.json", json.dumps(conversations))
        archive.writestr("data-2026/users.json", "[]")
    return path


def _code_session(root):
    folder = root / "-Users-alex-Projects-app"
    folder.mkdir(parents=True)
    lines = [
        {"type": "user", "timestamp": "2026-09-28T16:00:00Z", "message": {"role": "user", "content": "Ajoute le checkout Stripe"}},
        {"type": "user", "isMeta": True, "timestamp": "2026-09-28T16:00:01Z", "message": {"role": "user", "content": "meta"}},
        {"type": "user", "timestamp": "2026-09-28T16:00:02Z", "message": {"role": "user", "content": "<command-name>/clear</command-name>"}},
        {"type": "assistant", "timestamp": "2026-09-28T16:01:00Z", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "secret"}]}},
        {"type": "user", "timestamp": "2026-09-28T16:02:00Z", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "assistant", "timestamp": "2026-09-28T16:03:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Checkout Stripe ajouté, PR ouverte."}]}},
        {"type": "ai-title", "aiTitle": "Checkout Stripe"},
        {"type": "pr-link", "prUrl": "https://github.com/example/app/pull/42"},
    ]
    (folder / "s1.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n", encoding="utf-8")


def test_load_export_filters_old_and_empty(tmp_path):
    [conversation] = load_export(_export(tmp_path), since=datetime(2026, 8, 1, tzinfo=TZ))
    assert conversation.title == "Suivi relation Alex Doe (Example Co)"
    assert conversation.messages == [("human", "Aide-moi à relancer Alex"), ("assistant", "Voici un brouillon…")]


def test_manifest_finds_archives_next_to_it(tmp_path):
    zipped = _export(tmp_path)
    zipped.rename(tmp_path / "conversations-000.zip")
    with zipfile.ZipFile(tmp_path / "memories-000.zip", "w") as archive:
        archive.writestr("memories.json", json.dumps([{"content": "Alex vit à Example City"}]))
    manifest = tmp_path / "manifest-abc.json"
    manifest.write_text(json.dumps({"data_files": [
        {"category": "conversations", "filename": "conversations-000.zip"},
        {"category": "memories", "filename": "memories-000.zip"},
        {"category": "projects", "filename": "projects-000.zip"},
    ]}))
    files = claude_history.resolve_export(manifest)
    assert files.missing == ["projects-000.zip"]
    assert "Example City" in claude_history.load_side_text(files.get("memories"), limit=1000)
    assert [c.id for c in load_export(manifest, since=datetime(2026, 8, 1, tzinfo=TZ))] == ["c1"]


def test_manifest_accepts_archives_unzipped_by_safari(tmp_path):
    with zipfile.ZipFile(_export(tmp_path)) as archive:
        (tmp_path / "conversations.json").write_bytes(archive.read("data-2026/conversations.json"))
    (tmp_path / "memories").mkdir()
    (tmp_path / "memories" / "m.json").write_text(json.dumps({"memory": "Sam est cofondateur"}))
    manifest = tmp_path / "manifest-abc.json"
    manifest.write_text(json.dumps({"data_files": [
        {"category": "conversations", "filename": "conversations-000.zip"},
        {"category": "memories", "filename": "memories-000.zip"},
    ]}))
    files = claude_history.resolve_export(manifest)
    assert files.missing == []
    assert "Sam" in claude_history.load_side_text(files.get("memories"), limit=1000)
    assert len(load_export(manifest)) == 2


def test_manifest_without_conversations_says_what_to_download(tmp_path):
    manifest = tmp_path / "manifest-abc.json"
    manifest.write_text(json.dumps({"data_files": [{"category": "conversations", "filename": "conversations-000.zip"}]}))
    with pytest.raises(HistoryError, match="conversations-000.zip"):
        load_export(manifest)


def test_load_export_rejects_unknown_file(tmp_path):
    bad = tmp_path / "x.txt"
    bad.write_text("?")
    with pytest.raises(HistoryError):
        load_export(bad)


def test_code_session_keeps_only_real_exchanges(tmp_path):
    _code_session(claude_history.CLAUDE_CODE_PROJECTS)
    [session] = load_code_sessions(datetime(2020, 1, 1, tzinfo=TZ))
    assert session.title == "Checkout Stripe" and session.project == "Projects/app"
    assert session.messages == [("human", "Ajoute le checkout Stripe"), ("assistant", "Checkout Stripe ajouté, PR ouverte.")]
    assert session.links == ["https://github.com/example/app/pull/42"]


def test_transcript_keeps_the_end_of_long_conversations():
    conv = claude_history.Conversation("x", "t", "chat", NOW, messages=[("human", "début " * 500), ("assistant", "CONCLUSION")])
    text = conv.transcript(1000)
    assert len(text) < 1100 and text.endswith("CONCLUSION") and "omis" in text


def test_journal_keeps_recent_dated_entries():
    content = PageContent("j", "Journal Claude", None, [
        PageBlock("0", "paragraph", "Page tenue par Claude Chat…", 0),
        PageBlock("1", "heading_3", "2026-09-20 — Vieux sujet", 0),
        PageBlock("2", "bulleted_list_item", "Fait : ancien", 0),
        PageBlock("3", "heading_3", "28/09/2026 — Relance Alex", 0),
        PageBlock("4", "bulleted_list_item", "Fait : e-mail envoyé", 0),
        PageBlock("5", "bulleted_list_item", "détail", 1),
    ])
    text = memory.journal_entries(content, date(2026, 9, 22))
    assert "Relance Alex" in text and "e-mail envoyé" in text and "  - détail" in text
    assert "ancien" not in text and "Page tenue" not in text


class FakeEngine:
    def __init__(self):
        self.structured_calls = 0
        self.completions = []

    def structured(self, system, user, tool, **_):
        self.structured_calls += 1
        keys = re.findall(r"## (K\d+) —", user)
        return {"conversations": [
            {"cle": k, "sujet": "Relance Alex", "resume": "Alex relance Alex Doe.",
             "fait": ["E-mail à Alex envoyé"], "a_faire": ["Attendre la réponse d'Alex"], "personnes": ["Alex Doe — Example Co"]}
            for k in keys
        ]}

    def complete(self, system, user, *, max_tokens=None):
        self.completions.append(user)
        return "## En bref\n- utilisateur\n## Personnes clés\n- Alex Doe — Example Co"


@pytest.fixture
def notion(monkeypatch, tmp_path):
    monkeypatch.setattr(memory.settings, "project_path", lambda p: tmp_path / p)
    fake = default_fake()
    return fake, WillemNotionClient(NotionConfig(token="t", timezone=TZ), client=fake)


def test_import_builds_memory_page_and_caches_summaries(notion, tmp_path):
    fake, client = notion
    _code_session(claude_history.CLAUDE_CODE_PROJECTS)
    engine = FakeEngine()
    result = memory.import_export(_export(tmp_path), engine=engine, notion=client, days=60, now=NOW)
    assert (result.chats, result.code_sessions) == (1, 1)
    assert "[Claude Code Projects/app]" in engine.completions[0] and "E-mail à Alex envoyé" in engine.completions[0]
    created = [p for k, p in fake.writes if k == "create"]
    assert created[-1]["parent"] == {"type": "page_id", "page_id": "root"}
    assert created[-1]["properties"]["title"]["title"][0]["text"]["content"] == memory.MEMORY_TITLE
    assert (tmp_path / "state/memoire.md").read_text(encoding="utf-8").startswith("## En bref")

    memory.import_export(_export(tmp_path), engine=engine, notion=client, days=60, now=NOW)
    assert engine.structured_calls == 1


def test_refresh_memory_does_nothing_without_news(notion):
    _, client = notion
    engine = FakeEngine()
    assert memory.refresh_memory(engine, client, journal="", code_work=[], objectives="", now=NOW) is None
    assert engine.completions == []


def test_refresh_memory_reuses_page_edited_by_willem(notion):
    fake, client = notion
    fake.block_store["root"] = [child_page("mem", memory.MEMORY_TITLE)]
    fake.block_store["mem"] = [{"id": "b", "type": "paragraph", "has_children": False,
                                "paragraph": {"rich_text": [{"plain_text": "Correction : Riley = Example Club"}]}}]
    fake.page_store["mem"] = {"object": "page", "id": "mem", "url": "u", "properties": {}}
    engine = FakeEngine()
    memory.refresh_memory(engine, client, journal="## 2026-09-28 — X\n- Fait : Y", code_work=[], objectives="", now=NOW)
    assert "Correction : Riley = Example Club" in engine.completions[0]
    assert memory.refresh_memory(engine, client, journal="## 2026-09-28 — X\n- Fait : Y", code_work=[], objectives="", now=NOW) is None
