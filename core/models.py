"""Modèles communs à tous les fournisseurs (Google, Microsoft)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Protocol

from core.dates import day_stamp


class ProviderError(Exception):
    """Échec d'un appel à une API e-mail / agenda (réseau, droits, quota...)."""


@dataclass
class CalendarEvent:
    id: str
    account: str
    summary: str
    start: datetime
    end: datetime
    all_day: bool = False
    location: Optional[str] = None
    description: Optional[str] = None
    meeting_link: Optional[str] = None
    organizer: Optional[str] = None
    attendees: List[str] = field(default_factory=list)
    html_link: Optional[str] = None
    display: str = ""

    def summary_line(self) -> str:
        who = self.display or self.account
        label = day_stamp(self.start.date())
        when = (
            f"{label} toute la journée"
            if self.all_day
            else f"{label} {self.start:%H:%M}–{self.end:%H:%M}"
        )
        parts = [who, when, self.summary]
        if self.location:
            parts.append(f"@ {self.location}")
        if self.attendees:
            parts.append(f"avec {', '.join(self.attendees[:5])}")
        return " — ".join(parts)


@dataclass
class MailMessage:
    id: str
    account: str
    provider: str
    thread_id: str
    sender: str
    subject: str
    received: datetime
    snippet: str = ""
    body: str = ""
    to: List[str] = field(default_factory=list)
    reply_to: Optional[str] = None
    unread: bool = True
    internet_message_id: Optional[str] = None
    references: Optional[str] = None
    web_link: Optional[str] = None
    display: str = ""

    def public_name(self) -> str:
        return self.display or self.account

    def summary_line(self, snippet_chars: int = 160) -> str:
        preview = " ".join(self.snippet.split())[:snippet_chars]
        return (
            f"{self.public_name()} — {self.received:%d/%m %H:%M} — "
            f"De : {self.sender} — Objet : {self.subject} — {preview}"
        )


@dataclass
class DraftRef:
    account: str
    id: str
    web_link: Optional[str] = None
    dry_run: bool = False


class CalendarProvider(Protocol):
    account: str

    def get_events(self, start: datetime, end: datetime) -> List[CalendarEvent]: ...


class MailProvider(Protocol):
    """Lecture et brouillons uniquement : aucun fournisseur n'expose d'envoi."""

    account: str

    def list_messages(
        self,
        since: datetime,
        *,
        until: Optional[datetime] = None,
        unread_only: bool = False,
        limit: int = 50,
        sent: bool = False,
    ) -> List[MailMessage]:
        """Boîte de réception (hors promotions/réseaux sociaux), ou messages envoyés si `sent`."""
        ...

    def create_reply_draft(self, message: MailMessage, body: str) -> DraftRef: ...

    def reply_status(self, message: MailMessage) -> Optional[str]:
        """« replied » si Alex a répondu après ce message, « draft » si un brouillon existe, sinon None."""
        ...
