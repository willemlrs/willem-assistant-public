from types import SimpleNamespace
from zoneinfo import ZoneInfo

import anthropic
import httpx
import pytest
from notion_client import RequestTimeoutError

from core import notion_client as notion_module
from core.ai_engine import AIEngine, AIEngineError
from core.notion_client import NotionAPIError, NotionConfig, WillemNotionClient
from core.triage import RECONCILE_TOOL
from tests.fakes import default_fake


def _bad_request(message):
    response = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return anthropic.BadRequestError(message, response=response, body=None)


class FakeMessages:
    def __init__(self, reject_forced=True):
        self.reject_forced = reject_forced
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["tool_choice"]["type"] == "tool" and self.reject_forced:
            raise _bad_request('tool_choice: type "tool" and "any" are not supported for this model.')
        block = SimpleNamespace(type="tool_use", input={"entrees": []})
        return SimpleNamespace(content=[block], stop_reason="tool_use")


def _engine(messages):
    engine = AIEngine("sk-test", "claude-test")
    engine._client = SimpleNamespace(messages=messages)
    return engine


def test_structured_falls_back_when_model_refuses_forced_tool():
    messages = FakeMessages()
    engine = _engine(messages)
    assert engine.structured("sys", "user", RECONCILE_TOOL) == {"entrees": []}
    assert engine.structured("sys", "user", RECONCILE_TOOL) == {"entrees": []}
    kinds = [c["tool_choice"]["type"] for c in messages.calls]
    assert kinds == ["tool", "auto", "auto"]
    assert "UNIQUEMENT en appelant l'outil" in messages.calls[1]["system"]


def test_haiku_5_keeps_room_for_thinking_then_the_answer():
    messages = FakeMessages(reject_forced=False)
    seen = []

    def create(**kwargs):
        seen.append(kwargs)
        if len(seen) == 1:
            block = SimpleNamespace(type="thinking", thinking="…")
            return SimpleNamespace(content=[block], stop_reason="max_tokens")
        block = SimpleNamespace(type="text", text="RÉSUMÉ : ok\n\n## 🎯 Top 3 du jour\n- Perso")
        return SimpleNamespace(content=[block], stop_reason="end_turn")

    messages.create = create
    engine = _engine(messages)
    engine.model = "claude-haiku-5-5"
    assert engine.complete("sys", "user", max_tokens=4_000).startswith("RÉSUMÉ")
    assert seen[0]["max_tokens"] == 16_000
    assert seen[0]["thinking"] == {"type": "adaptive"}
    assert seen[0]["output_config"] == {"effort": "medium"}
    assert seen[1]["max_tokens"] == 28_000


def test_older_haiku_does_not_send_thinking_params():
    messages = FakeMessages(reject_forced=False)

    def create(**kwargs):
        messages.calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="bonjour")], stop_reason="end_turn")

    messages.create = create
    engine = _engine(messages)
    engine.model = "claude-haiku-4-5"
    assert engine.complete("sys", "user", max_tokens=4_000) == "bonjour"
    assert messages.calls[0]["max_tokens"] == 4_000
    assert "thinking" not in messages.calls[0]
    assert "output_config" not in messages.calls[0]


def test_structured_fails_when_claude_answers_in_text():
    messages = FakeMessages(reject_forced=False)
    messages.create = lambda **k: SimpleNamespace(content=[SimpleNamespace(type="text", text="bof")], stop_reason="end_turn")
    with pytest.raises(AIEngineError, match="aucune réponse structurée"):
        _engine(messages).structured("sys", "user", RECONCILE_TOOL)


def test_notion_read_is_retried_after_timeout(monkeypatch):
    monkeypatch.setattr(notion_module, "_sleep", lambda s: None)
    fake = default_fake()
    original, failures = fake.search, [RequestTimeoutError()]

    def flaky_search(**kwargs):
        if failures:
            raise failures.pop()
        return original(**kwargs)

    fake.search = flaky_search
    client = WillemNotionClient(NotionConfig(token="t", timezone=ZoneInfo("UTC")), client=fake)
    assert client.read_rules().blocks


def test_notion_creation_is_never_retried(monkeypatch):
    monkeypatch.setattr(notion_module, "_sleep", lambda s: None)
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        raise RequestTimeoutError()

    client = WillemNotionClient(NotionConfig(token="t", timezone=ZoneInfo("UTC")), client=default_fake())
    with pytest.raises(NotionAPIError):
        client._call("création", create, parent={})
    assert len(calls) == 1


def test_microsoft_requests_always_have_a_timeout(monkeypatch):
    import requests

    from core import microsoft_auth

    seen = []
    monkeypatch.setattr(requests.Session, "request", lambda self, *a, **k: seen.append(k.get("timeout")))
    session = microsoft_auth._TimeoutSession()
    session.post("https://login.microsoftonline.com/x", timeout=None)  # ce que fait MSAL au renouvellement du jeton
    session.get("https://login.microsoftonline.com/x")
    session.get("https://login.microsoftonline.com/x", timeout=5)
    assert seen == [microsoft_auth.HTTP_TIMEOUT, microsoft_auth.HTTP_TIMEOUT, 5]
