import base64
import email
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from core import microsoft_auth
from core.accounts import Account, AccountConfigError, load_accounts
from core.gmail_client import GmailClient
from core.models import ProviderError
from core.outlook_client import OutlookClient

TZ = ZoneInfo("Europe/Paris")
ROOT = Path(__file__).resolve().parent.parent
SINCE = datetime(2026, 9, 24, 6, tzinfo=TZ)


# -- Comptes --------------------------------------------------------------------


def test_accounts_file_is_parsed_and_validated(tmp_path):
    path = tmp_path / "accounts.toml"
    path.write_text(
        '[[accounts]]\nlabel = "Work"\nprovider = "google"\nemail = "alex@example.com"\n'
        '[[accounts]]\nlabel = "outlook"\nprovider = "microsoft"\nemail = "alex@example.com"\ncalendar = false\n'
    )
    equitx, outlook = load_accounts(path)
    assert (equitx.label, equitx.email, equitx.calendar_ids) == ("work", "alex@example.com", ["primary"])
    assert outlook.provider == "microsoft" and not outlook.calendar


@pytest.mark.parametrize(
    "content, error",
    [
        ('[[accounts]]\nlabel = "a"\nprovider = "yahoo"\nemail = "a@b.c"\n', "provider"),
        ('[[accounts]]\nlabel = "a"\nprovider = "google"\nemail = "a@b.c"\n' * 2, "double"),
        ("", "aucun compte"),
    ],
)
def test_invalid_accounts_are_rejected(tmp_path, content, error):
    path = tmp_path / "accounts.toml"
    path.write_text(content)
    with pytest.raises(AccountConfigError, match=error):
        load_accounts(path)


# -- Gmail ------------------------------------------------------------------------


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class FakeGmailService:
    def __init__(self):
        self.drafts_created = []
        self.queries = []
        self.gets = []
        raw = {
            "id": "m1", "threadId": "t1", "internalDate": "1790312400000", "labelIds": ["INBOX", "UNREAD"],
            "snippet": "Bonjour Alex &amp; co",
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [
                    {"name": "From", "value": "Alex Doe <alex.doe@example.com>"},
                    {"name": "To", "value": "Alex <alex@example.com>"},
                    {"name": "Subject", "value": "Contrat"},
                    {"name": "Message-ID", "value": "<abc@example.com>"},
                ],
                "parts": [
                    {"mimeType": "text/html", "body": {"data": _b64("<p>HTML</p>")}},
                    {"mimeType": "text/plain", "body": {"data": _b64("Corps texte")}},
                ],
            },
        }
        messages = SimpleNamespace(
            list=lambda **kw: self._exec(self.queries.append(kw["q"]) or {"messages": [{"id": "m1"}]}),
            get=lambda **kw: self._exec(self.gets.append(kw) or raw),
        )
        drafts = SimpleNamespace(create=lambda **kw: self._exec(self.drafts_created.append(kw) or {"id": "d1"}))
        self._users = SimpleNamespace(messages=lambda: messages, drafts=lambda: drafts)

    @staticmethod
    def _exec(value):
        return SimpleNamespace(execute=lambda: value)

    def users(self):
        return self._users


def test_gmail_reads_and_parses_messages():
    service = FakeGmailService()
    client = GmailClient(Account("work", "google", "alex@example.com"), timezone=TZ, service=service)
    [msg] = client.list_messages(SINCE, unread_only=True)
    assert "is:unread" in service.queries[0] and f"after:{int(SINCE.timestamp())}" in service.queries[0]
    assert (msg.account, msg.subject, msg.body, msg.snippet) == ("work", "Contrat", "Corps texte", "Bonjour Alex & co")
    assert msg.unread and msg.received.tzinfo is not None
    assert service.gets[0]["format"] == "full"


def _message(msg_id, subject):
    return {
        "id": msg_id, "threadId": "t1", "internalDate": "1790312400000", "labelIds": ["SENT"],
        "snippet": "Extrait",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Alex <alex@example.com>"},
                {"name": "To", "value": "Riley <riley@example.com>"},
                {"name": "Subject", "value": subject},
            ],
            "body": {"data": _b64("Corps")},
        },
    }


class SelectiveGmail:
    def __init__(self, fail_ids):
        self.fail_ids = set(fail_ids)
        self.gets = []

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **_):
        return SimpleNamespace(execute=lambda: {"messages": [{"id": "ok"}, {"id": "stuck"}]})

    def get(self, **kw):
        self.gets.append(kw)

        def execute():
            if kw["id"] in self.fail_ids:
                raise TimeoutError("The read operation timed out")
            return _message(kw["id"], "Confirmé")

        return SimpleNamespace(execute=execute)


def test_one_stuck_message_does_not_drop_the_mailbox(monkeypatch):
    monkeypatch.setattr("core.gmail_client.ATTEMPTS", 1)
    service = SelectiveGmail({"stuck"})
    client = GmailClient(Account("workmail", "google", "alex@example.com"), timezone=TZ, service=service)
    [msg] = client.list_messages(SINCE, sent=True)
    assert msg.subject == "Confirmé" and msg.id == "ok"


def test_a_stuck_read_is_abandoned(monkeypatch):
    monkeypatch.setattr("core.gmail_client.HTTP_TIMEOUT", 0.2)
    monkeypatch.setattr("core.gmail_client.ATTEMPTS", 1)

    class Hung:
        def users(self):
            return self

        def messages(self):
            return self

        def list(self, **_):
            return SimpleNamespace(execute=lambda: {"messages": [{"id": "slow"}]})

        def get(self, **_):
            return SimpleNamespace(execute=lambda: time.sleep(5))

    client = GmailClient(Account("workmail", "google", "alex@example.com"), timezone=TZ, service=Hung())
    started = time.perf_counter()
    with pytest.raises(ProviderError, match="aucun message lisible"):
        client.list_messages(SINCE, sent=True)
    assert time.perf_counter() - started < 2


def test_sent_mailbox_is_read_on_the_second_pass(monkeypatch):
    from core.models import MailMessage
    from workflows import activity

    calls = {"n": 0}

    class Box:
        def list_messages(self, since, **_):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ProviderError("[workmail] Gmail — erreur réseau : timeout")
            return [MailMessage("s", "workmail", "google", "t", "Alex <alex@example.com>", "Re: Finalist",
                                SINCE, to=["riley@example.com"], snippet="all three events")]

    monkeypatch.setattr(activity.providers, "mail_provider", lambda account, dry_run=False: Box())
    warnings = []
    [msg] = activity.collect_sent([Account("workmail", "google", "alex@example.com")], SINCE, warnings)
    assert msg.subject == "Re: Finalist" and warnings == [] and calls["n"] == 2


def test_gmail_sent_listing_reads_headers_only():
    service = FakeGmailService()
    client = GmailClient(Account("work", "google", "alex@example.com"), timezone=TZ, service=service)
    client.list_messages(SINCE, sent=True)
    assert service.gets[0]["format"] == "metadata"
    assert "Subject" in service.gets[0]["metadataHeaders"] and "To" in service.gets[0]["metadataHeaders"]


def test_gmail_reply_draft_is_threaded_and_dry_run_safe():
    service = FakeGmailService()
    account = Account("work", "google", "alex@example.com")
    [msg] = GmailClient(account, timezone=TZ, service=service).list_messages(SINCE)

    GmailClient(account, dry_run=True, timezone=TZ, service=service).create_reply_draft(msg, "Merci")
    assert service.drafts_created == []

    ref = GmailClient(account, timezone=TZ, service=service).create_reply_draft(msg, "Merci Alex")
    body = service.drafts_created[0]["body"]
    sent = email.message_from_bytes(base64.urlsafe_b64decode(body["message"]["raw"]))
    assert body["message"]["threadId"] == "t1" and ref.id == "d1"
    assert sent["To"] == "Alex Doe <alex.doe@example.com>" and sent["Subject"] == "Re: Contrat"
    assert sent["In-Reply-To"] == "<abc@example.com>"


# -- Outlook -----------------------------------------------------------------------


def _outlook(handler, dry_run=False):
    http = httpx.Client(base_url="https://graph.microsoft.com/v1.0", transport=httpx.MockTransport(handler))
    account = Account("outlook", "microsoft", "alex@example.com")
    return OutlookClient(account, dry_run=dry_run, timezone=TZ, http=http, token_provider=lambda: "tok")


def test_outlook_messages_filter_and_parse():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json={"value": [{
            "id": "o1", "conversationId": "c1", "subject": "Deal", "isRead": False,
            "receivedDateTime": "2026-09-25T04:00:00.1234567Z", "bodyPreview": "Aperçu",
            "body": {"content": "Texte"}, "from": {"emailAddress": {"name": "Sam", "address": "sam@example.com"}},
            "toRecipients": [{"emailAddress": {"address": "alex@example.com"}}], "webLink": "https://outlook/o1",
        }]})

    [msg] = _outlook(handler).list_messages(SINCE, unread_only=True)
    assert "isRead eq false" in seen["params"]["$filter"] and "2026-09-24T04:00:00Z" in seen["params"]["$filter"]
    assert seen["auth"] == "Bearer tok"
    assert msg.sender == "Sam <sam@example.com>" and msg.received == datetime(2026, 9, 25, 6, 0, 0, 123456, tzinfo=TZ)


def test_outlook_reply_draft_uses_create_reply_and_respects_dry_run():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content))
        return httpx.Response(201, json={"id": "draft1", "webLink": "https://outlook/draft1"})

    from core.models import MailMessage

    msg = MailMessage("o1", "outlook", "microsoft", "c1", "Sam", "Deal", datetime.now(timezone.utc))
    assert _outlook(handler, dry_run=True).create_reply_draft(msg, "Ok").dry_run
    assert calls == []
    ref = _outlook(handler).create_reply_draft(msg, "Ok")
    assert calls[0][:2] == ("POST", "/v1.0/me/messages/o1/createReply") and ref.id == "draft1"


def test_outlook_calendar_keeps_committed_events_only():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": [
            {"id": "a", "subject": "Férié", "isAllDay": True,
             "start": {"dateTime": "2026-09-25T00:00:00.0000000"}, "end": {"dateTime": "2026-09-26T00:00:00.0000000"}},
            {"id": "b", "subject": "Refusé", "responseStatus": {"response": "declined"},
             "start": {"dateTime": "2026-09-25T08:00:00.0000000"}, "end": {"dateTime": "2026-09-25T09:00:00.0000000"}},
            {"id": "c", "subject": "Call", "responseStatus": {"response": "accepted"},
             "start": {"dateTime": "2026-09-25T08:00:00.0000000"}, "end": {"dateTime": "2026-09-25T09:00:00.0000000"},
             "attendees": [{"emailAddress": {"name": "Moi", "address": "alex@example.com"}},
                           {"emailAddress": {"name": "Riley", "address": "riley@example.com"}}]},
            {"id": "d", "subject": "Invitation sans réponse", "responseStatus": {"response": "notResponded"},
             "start": {"dateTime": "2026-09-25T11:00:00.0000000"}, "end": {"dateTime": "2026-09-25T12:00:00.0000000"},
             "attendees": [{"emailAddress": {"name": "Campus Board", "address": "campus@example.com"}}]},
            {"id": "e", "subject": "Peut-être", "responseStatus": {"response": "tentativelyAccepted"},
             "start": {"dateTime": "2026-09-25T13:00:00.0000000"}, "end": {"dateTime": "2026-09-25T14:00:00.0000000"},
             "attendees": [{"emailAddress": {"name": "Alex", "address": "alex.other@example.com"}}]},
        ]})

    day = datetime(2026, 9, 25, tzinfo=TZ)
    events = _outlook(handler).get_events(day, day.replace(day=26))
    assert [e.summary for e in events] == ["Férié", "Call"]
    assert events[0].all_day and events[0].start == day
    assert events[1].start.hour == 10 and events[1].attendees == ["Riley"]


def test_google_calendar_keeps_committed_events_only():
    from core.calendar_client import GoogleCalendarClient

    account = Account("school", "google", "alex@example.edu", display="School", sphere="school")
    client = GoogleCalendarClient(account, timezone=TZ, service=object())

    def event(eid, summary, status="accepted", self_status="accepted", organizer=False, attendees=True):
        people = []
        if attendees:
            people.append({"email": "alex@example.edu", "self": True, "responseStatus": self_status})
            people.append({"email": "other@example.com", "displayName": "Alex"})
        return {
            "id": eid, "status": status, "summary": summary,
            "start": {"dateTime": "2026-09-25T18:00:00+02:00"},
            "end": {"dateTime": "2026-09-25T19:00:00+02:00"},
            "organizer": {"email": "alex@example.edu", "self": True} if organizer else {"email": "other@example.com"},
            "attendees": people,
        }

    kept = [
        client._parse(event("1", "Cours", organizer=True)),
        client._parse(event("2", "Bloc perso", attendees=False)),
        client._parse(event("3", "Call accepté", self_status="accepted")),
    ]
    dropped = [
        client._parse(event("4", "Annulé", status="cancelled")),
        client._parse(event("5", "Refusé", self_status="declined")),
        client._parse(event("6", "Sans réponse", self_status="needsAction")),
        client._parse(event("7", "Peut-être", self_status="tentative")),
    ]
    assert [e.summary for e in kept if e] == ["Cours", "Bloc perso", "Call accepté"]
    assert dropped == [None, None, None, None]
    assert kept[0].display == "School"


def test_outlook_retries_on_throttling(monkeypatch):
    monkeypatch.setattr("core.outlook_client.time_module.sleep", lambda s: None)
    responses = iter([httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json={"value": []})])
    assert _outlook(lambda request: next(responses)).list_messages(SINCE) == []


# -- Garde-fou : aucun envoi possible -------------------------------------------------


def test_no_code_path_can_send_email():
    assert "Mail.Send" not in microsoft_auth.SCOPES
    forbidden = re.compile(r"\.send\(|sendMail|/send\b|messages\(\)\.send|drafts\(\)\.send")
    offenders = [
        f"{path.relative_to(ROOT)}:{i}"
        for folder in ("core", "workflows")
        for path in (ROOT / folder).rglob("*.py")
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if forbidden.search(line)
    ]
    assert offenders == []
