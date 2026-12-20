"""Gmail : lecture et création de brouillons. Ce module n'expose aucun envoi."""

from __future__ import annotations

import base64
import logging
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime, timezone, tzinfo
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from html import unescape
from typing import Any, Callable, Dict, List, Optional

import httplib2
from google.auth.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from core import settings
from core.accounts import Account
from core.google_auth import get_credentials
from core.models import DraftRef, MailMessage, ProviderError

logger = logging.getLogger("willem.gmail")

JSON = Dict[str, Any]

MAX_BODY_CHARS = 4000
HTTP_TIMEOUT = 20
ATTEMPTS = 3
DEFAULT_QUERY = "in:inbox -category:promotions -category:social"
SENT_HEADERS = ["From", "To", "Subject", "Date", "Reply-To", "Message-ID", "References"]


def _authorized_http(creds: Credentials) -> AuthorizedHttp:
    return AuthorizedHttp(creds, http=httplib2.Http(timeout=HTTP_TIMEOUT))


def _get_kwargs(sent: bool) -> Dict[str, Any]:
    if sent:
        return {"format": "metadata", "metadataHeaders": SENT_HEADERS}
    return {"format": "full"}


def _run_bounded(fn: Callable[[], Any], seconds: float) -> Any:
    """Coupe une lecture Gmail bloquée. Le timeout httplib2 ne s'applique pas au DNS du réveil macOS."""
    previous = socket.getdefaulttimeout()
    socket.setdefaulttimeout(seconds)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn).result(timeout=seconds)
    except FuturesTimeout as exc:
        raise TimeoutError(f"délai dépassé ({seconds:.0f}s)") from exc
    finally:
        socket.setdefaulttimeout(previous)
        pool.shutdown(wait=False, cancel_futures=True)


class GmailClient:
    def __init__(
        self, account: Account, *, dry_run: bool = False, timezone: Optional[tzinfo] = None, service: Any = None
    ) -> None:
        self.account = account.label
        self._account = account
        self.dry_run = dry_run
        self.tz = timezone or settings.timezone()
        self._service = service

    @property
    def service(self) -> Any:
        if self._service is None:
            creds = get_credentials(self._account)
            self._service = build("gmail", "v1", http=_authorized_http(creds), cache_discovery=False)
        return self._service

    def list_messages(
        self,
        since: datetime,
        *,
        until: Optional[datetime] = None,
        unread_only: bool = False,
        limit: int = 50,
        sent: bool = False,
    ) -> List[MailMessage]:
        query = f"{'in:sent' if sent else DEFAULT_QUERY} after:{int(since.timestamp())}"
        if until is not None:
            query += f" before:{int(until.timestamp())}"
        if unread_only:
            query += " is:unread"
        ids: List[str] = []
        page_token: Optional[str] = None
        users = self.service.users()
        while len(ids) < limit:
            response = self._call(
                lambda token=page_token: users.messages().list(
                    userId="me", q=query, maxResults=min(100, limit - len(ids)), pageToken=token
                )
            )
            ids.extend(m["id"] for m in response.get("messages", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        raw_messages: List[JSON] = []
        skipped = 0
        for message_id in ids:
            try:
                raw_messages.append(
                    self._call(lambda i=message_id: users.messages().get(userId="me", id=i, **_get_kwargs(sent)))
                )
            except ProviderError as exc:
                skipped += 1
                logger.warning("[%s] Gmail — message %s ignoré : %s", self.account, message_id, exc)
        if ids and not raw_messages:
            raise ProviderError(f"[{self.account}] Gmail — aucun message lisible ({skipped} échec(s))")
        if skipped:
            logger.warning("[%s] Gmail — %d message(s) ignoré(s) sur %d", self.account, skipped, len(ids))
        return [self._parse(m) for m in raw_messages]

    def _call(self, request: Callable[[], Any]) -> JSON:
        """Plusieurs essais, chacun borné : une lecture coincée ne bloque plus le briefing une heure."""
        last: Optional[BaseException] = None
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return _run_bounded(lambda: request().execute(), HTTP_TIMEOUT)
            except HttpError as exc:
                raise ProviderError(
                    f"[{self.account}] Gmail — lecture impossible ({exc.resp.status}) : {exc}"
                ) from exc
            except OSError as exc:
                last = exc
                logger.warning("[%s] Gmail — essai %d/%d interrompu : %s", self.account, attempt, ATTEMPTS, exc)
        raise ProviderError(f"[{self.account}] Gmail — erreur réseau : {last}") from last

    def create_reply_draft(self, message: MailMessage, body: str) -> DraftRef:
        """Crée un brouillon de réponse dans le fil d'origine. N'envoie jamais."""
        draft = EmailMessage()
        draft["To"] = message.reply_to or message.sender
        draft["Subject"] = message.subject if message.subject.lower().startswith("re:") else f"Re: {message.subject}"
        if message.internet_message_id:
            draft["In-Reply-To"] = message.internet_message_id
            draft["References"] = " ".join(filter(None, [message.references, message.internet_message_id]))
        draft.set_content(body)
        if self.dry_run:
            logger.info("[DRY-RUN] [%s] Brouillon Gmail : %s → %s", self.account, draft["Subject"], draft["To"])
            return DraftRef(self.account, "dry-run", dry_run=True)
        raw = base64.urlsafe_b64encode(draft.as_bytes()).decode()
        try:
            created = self.service.users().drafts().create(
                userId="me", body={"message": {"raw": raw, "threadId": message.thread_id}}
            ).execute()
        except HttpError as exc:
            raise ProviderError(f"[{self.account}] Gmail — brouillon impossible ({exc.resp.status}) : {exc}") from exc
        logger.info("[%s] Brouillon Gmail créé : %s → %s", self.account, draft["Subject"], draft["To"])
        return DraftRef(self.account, created["id"], self._link(message.thread_id))

    def reply_status(self, message: MailMessage) -> Optional[str]:
        try:
            thread = self.service.users().threads().get(
                userId="me", id=message.thread_id, format="minimal"
            ).execute()
        except HttpError as exc:
            raise ProviderError(f"[{self.account}] Gmail — lecture du fil impossible ({exc.resp.status}) : {exc}") from exc
        received_ms = int(message.received.timestamp() * 1000)
        later = [m for m in thread.get("messages", []) if int(m.get("internalDate", "0")) > received_ms]
        if any("SENT" in m.get("labelIds", []) for m in later):
            return "replied"
        if any("DRAFT" in m.get("labelIds", []) for m in thread.get("messages", [])):
            return "draft"
        return None

    def _link(self, thread_id: str) -> str:
        return f"https://mail.google.com/mail/?authuser={self._account.email}#all/{thread_id}"

    def _parse(self, raw: JSON) -> MailMessage:
        payload: JSON = raw.get("payload", {})
        headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
        received = datetime.fromtimestamp(int(raw.get("internalDate", "0")) / 1000, tz=timezone.utc).astimezone(self.tz)
        if not raw.get("internalDate") and headers.get("date"):
            received = parsedate_to_datetime(headers["date"]).astimezone(self.tz)
        return MailMessage(
            id=raw["id"],
            account=self.account,
            provider="google",
            thread_id=raw.get("threadId", raw["id"]),
            sender=headers.get("from", ""),
            subject=headers.get("subject", "(sans objet)"),
            received=received,
            snippet=unescape(raw.get("snippet", "")),
            body=_extract_body(payload)[:MAX_BODY_CHARS],
            to=[addr for _, addr in getaddresses([headers.get("to", "")]) if addr],
            reply_to=headers.get("reply-to"),
            unread="UNREAD" in raw.get("labelIds", []),
            internet_message_id=headers.get("message-id"),
            references=headers.get("references"),
            web_link=self._link(raw.get("threadId", raw["id"])),
            display=self._account.public_name(),
        )


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _extract_body(payload: JSON) -> str:
    plain, html = _find_parts(payload)
    if plain:
        return plain.strip()
    return html_to_text(html) if html else ""


def _find_parts(part: JSON) -> tuple[str, str]:
    mime = part.get("mimeType", "")
    data = part.get("body", {}).get("data")
    if mime == "text/plain" and data:
        return _decode(data), ""
    if mime == "text/html" and data:
        return "", _decode(data)
    plain = html = ""
    for child in part.get("parts", []) or []:
        p, h = _find_parts(child)
        plain = plain or p
        html = html or h
    return plain, html


def html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()
