"""Outlook / Microsoft 365 via Microsoft Graph : e-mails (lecture, brouillons) et agenda.

Ce module n'expose aucun envoi, et le jeton n'a pas la permission Mail.Send.
"""

from __future__ import annotations

import logging
import time as time_module
from datetime import datetime, timezone, tzinfo
from typing import Any, Callable, Dict, List, Optional

import httpx

from core import settings
from core.accounts import Account
from core.attendance import is_committed
from core.gmail_client import MAX_BODY_CHARS
from core.microsoft_auth import get_access_token
from core.models import CalendarEvent, DraftRef, MailMessage, ProviderError

logger = logging.getLogger("willem.outlook")

JSON = Dict[str, Any]

GRAPH_URL = "https://graph.microsoft.com/v1.0"
MAX_RETRIES = 3
MESSAGE_FIELDS = (
    "id,conversationId,subject,from,replyTo,toRecipients,receivedDateTime,"
    "bodyPreview,body,isRead,webLink,internetMessageId"
)
EVENT_FIELDS = "id,subject,start,end,isAllDay,location,attendees,organizer,onlineMeeting,webLink,isCancelled,responseStatus"


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_graph_datetime(raw: str, tz: tzinfo) -> datetime:
    # Graph renvoie jusqu'à 7 décimales, que fromisoformat n'accepte pas toujours.
    head, _, frac = raw.rstrip("Z").partition(".")
    value = datetime.fromisoformat(f"{head}.{frac[:6]}" if frac else head)
    return value.replace(tzinfo=timezone.utc).astimezone(tz)


class OutlookClient:
    def __init__(
        self,
        account: Account,
        *,
        dry_run: bool = False,
        timezone: Optional[tzinfo] = None,
        http: Optional[httpx.Client] = None,
        token_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        self.account = account.label
        self._account = account
        self.dry_run = dry_run
        self.tz = timezone or settings.timezone()
        self._http = http or httpx.Client(base_url=GRAPH_URL, timeout=30)
        self._token = token_provider or (lambda: get_access_token(account))

    def _request(self, method: str, url: str, **kwargs: Any) -> JSON:
        headers = {"Authorization": f"Bearer {self._token()}", 'Prefer': 'outlook.timezone="UTC", outlook.body-content-type="text"'}
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = self._http.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                raise ProviderError(f"[{self.account}] Outlook — erreur réseau : {exc}") from exc
            if response.status_code in (429, 503, 504) and attempt < MAX_RETRIES:
                delay = float(response.headers.get("Retry-After", 2 ** attempt))
                time_module.sleep(min(delay, 30))
                continue
            if response.is_error:
                try:
                    detail = response.json().get("error", {}).get("message", response.text)
                except ValueError:
                    detail = response.text
                raise ProviderError(f"[{self.account}] Outlook — {method} {url} ({response.status_code}) : {detail}")
            return response.json() if response.content else {}
        raise ProviderError(f"[{self.account}] Outlook — trop de tentatives.")

    def _paged(self, url: str, params: Dict[str, Any], limit: int) -> List[JSON]:
        items: List[JSON] = []
        next_url: Optional[str] = url
        next_params: Optional[Dict[str, Any]] = params
        while next_url and len(items) < limit:
            data = self._request("GET", next_url, params=next_params)
            items.extend(data.get("value", []))
            next_url, next_params = data.get("@odata.nextLink"), None
        return items[:limit]

    # -- E-mails ------------------------------------------------------------------

    def list_messages(
        self,
        since: datetime,
        *,
        until: Optional[datetime] = None,
        unread_only: bool = False,
        limit: int = 50,
        sent: bool = False,
    ) -> List[MailMessage]:
        filters = [f"receivedDateTime ge {_utc(since)}"]
        if until is not None:
            filters.append(f"receivedDateTime lt {_utc(until)}")
        if unread_only:
            filters.append("isRead eq false")
        params = {
            "$filter": " and ".join(filters),
            "$orderby": "receivedDateTime desc",
            "$select": MESSAGE_FIELDS,
            "$top": min(50, limit),
        }
        folder = "sentitems" if sent else "inbox"
        items = self._paged(f"/me/mailFolders/{folder}/messages", params, limit)
        return [self._parse_message(m) for m in items]

    def create_reply_draft(self, message: MailMessage, body: str) -> DraftRef:
        """Crée un brouillon de réponse (dossier Brouillons). N'envoie jamais."""
        if self.dry_run:
            logger.info("[DRY-RUN] [%s] Brouillon Outlook : Re: %s → %s", self.account, message.subject, message.sender)
            return DraftRef(self.account, "dry-run", dry_run=True)
        draft = self._request("POST", f"/me/messages/{message.id}/createReply", json={"comment": body})
        logger.info("[%s] Brouillon Outlook créé : Re: %s → %s", self.account, message.subject, message.sender)
        return DraftRef(self.account, draft.get("id", ""), draft.get("webLink"))

    def reply_status(self, message: MailMessage) -> Optional[str]:
        conversation = message.thread_id.replace("'", "''")
        params = {"$filter": f"conversationId eq '{conversation}'", "$select": "id,sentDateTime", "$top": 25}
        sent = self._request("GET", "/me/mailFolders/sentitems/messages", params=params).get("value", [])
        if any(s.get("sentDateTime") and _parse_graph_datetime(s["sentDateTime"], self.tz) > message.received for s in sent):
            return "replied"
        drafts = self._request("GET", "/me/mailFolders/drafts/messages", params=params).get("value", [])
        return "draft" if drafts else None

    def _parse_message(self, raw: JSON) -> MailMessage:
        sender = raw.get("from", {}).get("emailAddress", {})
        reply_to = [r.get("emailAddress", {}).get("address") for r in raw.get("replyTo", [])]
        return MailMessage(
            id=raw["id"],
            account=self.account,
            provider="microsoft",
            thread_id=raw.get("conversationId", raw["id"]),
            sender=f"{sender.get('name', '')} <{sender.get('address', '')}>".strip(),
            subject=raw.get("subject") or "(sans objet)",
            received=_parse_graph_datetime(raw["receivedDateTime"], self.tz),
            snippet=raw.get("bodyPreview", ""),
            body=(raw.get("body", {}).get("content") or "")[:MAX_BODY_CHARS],
            to=[r.get("emailAddress", {}).get("address", "") for r in raw.get("toRecipients", [])],
            reply_to=reply_to[0] if reply_to and reply_to[0] else None,
            unread=not raw.get("isRead", False),
            internet_message_id=raw.get("internetMessageId"),
            web_link=raw.get("webLink"),
            display=self._account.public_name(),
        )

    # -- Agenda ---------------------------------------------------------------------

    def get_events(self, start: datetime, end: datetime) -> List[CalendarEvent]:
        params = {
            "startDateTime": _utc(start),
            "endDateTime": _utc(end),
            "$select": EVENT_FIELDS,
            "$orderby": "start/dateTime",
            "$top": 100,
        }
        items = self._paged("/me/calendarView", params, 500)
        events = [e for e in (self._parse_event(i) for i in items) if e is not None]
        events.sort(key=lambda e: (not e.all_day, e.start))
        return events

    def _parse_event(self, raw: JSON) -> Optional[CalendarEvent]:
        if raw.get("isCancelled"):
            return None
        me = self._account.email
        attendees = raw.get("attendees") or []
        others = [
            a for a in attendees
            if a.get("emailAddress", {}).get("address", "").lower() != me and a.get("type") != "resource"
        ]
        response = (raw.get("responseStatus") or {}).get("response") or ""
        organizer = (raw.get("organizer") or {}).get("emailAddress", {}).get("address", "")
        is_organizer = bool(raw.get("isOrganizer")) or organizer.lower() == me or response.lower() == "organizer"
        if not is_committed(response=response, is_organizer=is_organizer, other_attendees=len(others)):
            return None
        all_day = bool(raw.get("isAllDay"))
        start = _parse_graph_datetime(raw["start"]["dateTime"], self.tz)
        end = _parse_graph_datetime(raw["end"]["dateTime"], self.tz)
        if all_day:
            # Les journées entières sont des dates « flottantes » : on garde le jour, pas l'heure UTC.
            start = datetime.combine(start.astimezone(timezone.utc).date(), datetime.min.time(), tzinfo=self.tz)
            end = datetime.combine(end.astimezone(timezone.utc).date(), datetime.min.time(), tzinfo=self.tz)
        return CalendarEvent(
            id=raw["id"],
            account=self.account,
            summary=raw.get("subject") or "(sans titre)",
            start=start,
            end=end,
            all_day=all_day,
            location=(raw.get("location") or {}).get("displayName") or None,
            meeting_link=(raw.get("onlineMeeting") or {}).get("joinUrl"),
            organizer=raw.get("organizer", {}).get("emailAddress", {}).get("address"),
            attendees=[
                a["emailAddress"].get("name") or a["emailAddress"].get("address", "")
                for a in raw.get("attendees", [])
                if a.get("emailAddress", {}).get("address", "").lower() != me and a.get("type") != "resource"
            ],
            html_link=raw.get("webLink"),
            display=self._account.public_name(),
        )
