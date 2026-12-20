from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core import state
from core.notion_client import NotionConfig, WillemNotionClient, markdown_to_blocks
from tests.fakes import child_page, default_fake, rich, titled_page
from workflows import questions

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 9, 30, 6, 0, tzinfo=TZ)


def block(block_id, kind, text, *, children=False, checked=None):
    payload = {"rich_text": rich(text)}
    if kind == "to_do":
        payload["checked"] = bool(checked)
    return {"id": block_id, "type": kind, "has_children": children, kind: payload}


def open_question(text, asked="2026-09-29T19:00:00-07:00"):
    return {"question": text, "asked": asked}


@pytest.fixture
def page():
    fake = default_fake()
    fake.block_store["root"] = [child_page("qp", questions.TITLE)]
    fake.page_store["qp"] = titled_page("qp", questions.TITLE)
    fake.block_store["qp"] = [
        block("intro", "paragraph", "L'assistant pose ici ses questions…"),
        block("hq", "heading_2", questions.QUESTIONS_HEADING),
        block("q1", "to_do", "29/09 — Sample Conference : es-tu finaliste ?", children=True),
        block("q2", "to_do", "29/09 — Alex a répondu ? → oui, call jeudi 14h"),
        block("q3", "to_do", "29/09 — Morgan reprend la chambre ?", checked=True),
        block("q4", "to_do", "26/09 — Le deck est prêt ?"),
        block("q5", "to_do", "29/09 — Jordan Hale, tu y vas ?"),
        block("q5-answer", "paragraph", "non, annulé"),
        block("hi", "heading_2", questions.INFOS_HEADING),
        block("i1", "bulleted_list_item", "Riley veut le deck avant vendredi", children=True),
    ]
    fake.block_store["q1"] = [block("q1-a", "paragraph", "Oui, finaliste !")]
    fake.block_store["i1"] = [block("i1-a", "paragraph", "par mail")]
    state.save_json(questions.STATE, {"open": {
        "q1": open_question("29/09 — Sample Conference : es-tu finaliste ?"),
        "q2": open_question("29/09 — Alex a répondu ?"),
        "q3": open_question("29/09 — Morgan reprend la chambre ?"),
        "q4": open_question("26/09 — Le deck est prêt ?", asked="2026-09-26T06:00:00-07:00"),
        "q5": open_question("29/09 — Jordan Hale, tu y vas ?"),
        "q6": open_question("28/09 — Question supprimée par Alex ?"),
    }})
    return fake, WillemNotionClient(NotionConfig(token="t", timezone=TZ), client=fake)


class Engine:
    def __init__(self, apply=None, ask=None, fail=False):
        self.apply = apply or {"faits": [], "clore": [], "deplacer": [], "taches": []}
        self.ask = ask or {"questions": []}
        self.fail = fail
        self.users = []

    def structured(self, system, user, tool, **_):
        self.users.append(user)
        if self.fail:
            from core.ai_engine import AIEngineError
            raise AIEngineError("Anthropic indisponible")
        return self.apply if tool["name"] == questions.APPLY_TOOL["name"] else self.ask


def test_parse_page_reads_every_way_of_answering(page):
    fake, client = page
    parsed = questions.parse_page(client.read_page("qp"), state.load_json(questions.STATE)["open"])
    answers = {a.block_id: a.answer for a in parsed.answers}
    assert answers == {
        "q1": "Oui, finaliste !",
        "q2": "oui, call jeudi 14h",
        "q3": "Oui (case cochée)",
        "q5": "non, annulé",
    }
    assert next(a for a in parsed.asked if a.block_id == "q5").block_ids == ["q5", "q5-answer"]
    assert [a.block_id for a in parsed.asked if not a.answer] == ["q4"]
    assert parsed.infos == [("i1", "Riley veut le deck avant vendredi — par mail")]
    assert parsed.removed == ["28/09 — Question supprimée par Alex ?"]
    assert parsed.questions_heading == "hq"


def test_answers_update_calendar_then_leave_the_page(page):
    fake, client = page
    engine = Engine(apply={
        "faits": ["Alex est finaliste de Sample Conference."],
        "clore": [{"cle": "C4", "raison": "Alex a répondu"}],
        "deplacer": [{"cle": "C1", "raison": "call décalé", "date": "2026-10-01T14:00"}],
        "taches": [{"titre": "Envoyer le deck à Riley", "type": "Tâche", "date": "2026-10-02"}],
    })
    warnings = []
    report = questions.process_answers(client, engine, entries=None, objectives="", now=NOW, warnings=warnings)

    assert warnings == []
    assert "Réponse : Oui, finaliste !" in engine.users[0] and "Riley veut le deck" in engine.users[0]
    assert [c.title for c in report.closed] == ["Relance Alex Doe"] and report.closed_ids == ["p4"]
    assert [c.title for c in report.moved] == ["Call Example Co"]
    assert [c.title for c in report.created] == ["Envoyer le deck à Riley"]
    deleted = {p["block_id"] for k, p in fake.writes if k == "delete"}
    assert deleted == {"q1", "q2", "q3", "q5", "q5-answer", "i1", "q4"}
    assert report.expired == ["26/09 — Le deck est prêt ?"] and report.pending == []

    saved = state.load_json(questions.STATE)
    assert saved["open"] == {}
    assert saved["notes"] == [{"date": "2026-09-30", "text": "Alex est finaliste de Sample Conference."}]
    assert "- 30/09 : Alex est finaliste" in report.notes_text()
    assert {h["outcome"] for h in saved["history"]} == {"répondue", "sans réponse", "retirée par Alex"}
    markdown = report.markdown(dry_run=False)
    assert "prises en compte" in markdown and "clôturé : **Relance Alex Doe**" in markdown


def test_answers_stay_on_the_page_when_claude_is_down(page):
    fake, client = page
    warnings = []
    report = questions.process_answers(client, Engine(fail=True), entries=[], objectives="", now=NOW, warnings=warnings)
    deleted = {p["block_id"] for k, p in fake.writes if k == "delete"}
    assert deleted == {"q4"}
    assert set(state.load_json(questions.STATE)["open"]) == {"q1", "q2", "q3", "q5"}
    assert "Pas encore prises en compte" in report.markdown(dry_run=False)
    assert warnings


def test_new_questions_go_after_the_last_open_one(page):
    fake, client = page
    engine = Engine(fail=True)
    report = questions.process_answers(client, engine, entries=[], objectives="", now=NOW, warnings=[])
    engine.fail = False
    engine.ask = {"questions": ["Sam Reed : 30/09 ou 02/10 ?", "Q2", "Q3"]}
    questions.ask_questions(client, engine, report, context="# Contexte", now=NOW, warnings=[])

    [append] = [p for k, p in fake.writes if k == "append"]
    assert append["after"] == "q5-answer"
    assert [b["type"] for b in append["children"]] == ["to_do"]
    assert report.asked == ["30/09 — Sam Reed : 30/09 ou 02/10 ?"]
    assert "Questions déjà posées" in engine.users[-1]
    assert len(state.load_json(questions.STATE)["open"]) == questions.MAX_OPEN
    assert "Sam Reed" in report.markdown(dry_run=False)

    later = questions.process_answers(client, engine, entries=[], objectives="", now=NOW.replace(hour=8), warnings=[])
    assert len(later.state["open"]) < questions.MAX_OPEN
    calls = len(engine.users)
    questions.ask_questions(client, engine, later, context="", now=NOW.replace(hour=8), warnings=[])
    assert len(engine.users) == calls


def test_first_run_creates_the_page(page):
    fake, client = page
    fake.block_store["root"] = []
    fake.page_store["new-page"] = titled_page("new-page", questions.TITLE)
    state.save_json(questions.STATE, {})
    report = questions.process_answers(client, Engine(), entries=[], objectives="", now=NOW, warnings=[])
    [created] = [p for k, p in fake.writes if k == "create"]
    assert created["properties"]["title"]["title"][0]["text"]["content"] == questions.TITLE
    assert report.state["page"]["id"] == "new-page"


def test_dry_run_changes_nothing(page):
    fake, _ = page
    client = WillemNotionClient(NotionConfig(token="t", timezone=TZ, dry_run=True), client=fake)
    before = state.load_json(questions.STATE)
    engine = Engine(ask={"questions": ["Q ?"]})
    report = questions.process_answers(client, engine, entries=[], objectives="", now=NOW, warnings=[])
    questions.ask_questions(client, engine, report, context="", now=NOW, warnings=[])
    assert [k for k, _ in fake.writes] == []
    assert state.load_json(questions.STATE) == before
    assert "(simulation)" in report.markdown(dry_run=True)


def test_sent_mail_is_given_to_the_question_round():
    text = questions.sent_mail_context(
        "- 29/09 12:50 School → riley@example.com : « Re: you're a Finalist! » — all three events",
        ["E-mails envoyés [workmail] indisponible — timeout"],
    )
    assert "all three events" in text and "ne pas poser de question" in text
    assert "Ne demande jamais si un e-mail a été envoyé" in questions.ASK_SYSTEM


def test_markdown_links_become_notion_links():
    [paragraph] = markdown_to_blocks("Réponds dans [Questions](https://notion.example/qp), **vite**.")
    parts = paragraph["paragraph"]["rich_text"]
    assert parts[1]["text"] == {"content": "Questions", "link": {"url": "https://notion.example/qp"}}
    assert parts[3]["annotations"] == {"bold": True}
