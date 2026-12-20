"""Activité récente de Alex : e-mails envoyés, Objectifs de la semaine, tâches déjà faites.

Sert à ne pas lui rappeler ce qu'il a déjà fait et à tenir le Calendrier à jour.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional, Sequence

from core import providers
from core.accounts import Account
from core.ai_engine import AIEngine
from core.models import MailMessage
from core.notion_client import CalendarEntry, EntryStatus, Objective, WillemNotionClient
from core.triage import ClosedEntry, find_done_entries
from workflows import memory
from workflows.common import attempt
from workflows.memory import Summary

logger = logging.getLogger("willem.activity")

LOOKBACK = timedelta(days=7)
SENT_PER_ACCOUNT = 40


@dataclass
class Activity:
    sent: List[MailMessage] = field(default_factory=list)
    objectives: List[Objective] = field(default_factory=list)
    closed: List[ClosedEntry] = field(default_factory=list)
    journal: str = ""
    code_work: List[Summary] = field(default_factory=list)
    memory: str = ""
    notes: str = ""

    @property
    def open_objectives(self) -> List[Objective]:
        return [o for o in self.objectives if not o.is_done]

    @property
    def recently_closed_objectives(self) -> List[Objective]:
        return [o for o in self.objectives if o.is_done]

    def sent_text(self) -> str:
        return "\n".join(_sent_line(m) for m in self.sent)

    def objectives_text(self) -> str:
        return "\n".join(f"- {o.summary()}" for o in self.open_objectives)

    def code_text(self) -> str:
        return "\n\n".join(s.to_text() for s in self.code_work)

    def evidence_text(self) -> str:
        """Tout ce qui peut prouver qu'une action est faite (hors Objectifs)."""
        parts = [self.sent_text()]
        if self.notes:
            parts.append("Précisions données par Alex lui-même :\n" + self.notes)
        if self.journal:
            parts.append("Journal Claude Chat :\n" + self.journal)
        if self.code_work:
            parts.append("Travail dans Claude Code :\n" + self.code_text())
        return "\n\n".join(p for p in parts if p)

    def briefing_text(self) -> str:
        """Version courte pour le briefing : la mémoire porte déjà le contexte long."""
        lines = [f"- Objectif clos : {o.summary()}" for o in self.recently_closed_objectives]
        lines += [f"- Tâche du Calendrier clôturée ce matin : {c.title} ({c.proof})" for c in self.closed]
        lines += [f"- E-mail envoyé : {_sent_line(m)[2:]}" for m in self.sent]
        sections = ["\n".join(line for line in lines if line)]
        if self.notes:
            sections.insert(0, f"## Précisions données par Alex (fiables : elles l'emportent sur le reste)\n{self.notes}")
        return "\n\n".join(s for s in sections if s)

    def done_text(self) -> str:
        lines = [f"- Objectif clos : {o.summary()}" for o in self.recently_closed_objectives]
        lines += [f"- Tâche du Calendrier clôturée ce matin : {c.title} ({c.proof})" for c in self.closed]
        lines += [f"- E-mail envoyé : {_sent_line(m)[2:]}" for m in self.sent]
        sections = ["\n".join(lines)]
        if self.notes:
            sections.insert(0, f"## Précisions données par Alex (fiables : elles l'emportent sur le reste)\n{self.notes}")
        if self.journal:
            sections.append(f"## Journal Claude Chat (conversations récentes)\n{self.journal}")
        if self.code_work:
            sections.append(f"## Travail produit dans Claude Code\n{self.code_text()}")
        return "\n\n".join(s for s in sections if s)


def _sent_line(message: MailMessage) -> str:
    to = ", ".join(message.to) or "?"
    line = f"- {message.received:%d/%m %H:%M} {message.public_name()} → {to} : « {message.subject} »"
    excerpt = " ".join(message.snippet.split())[:200]
    return f"{line} — {excerpt}" if excerpt else line


def _read_sent(account: Account, since: datetime, dry_run: bool) -> List[MailMessage]:
    return providers.mail_provider(account, dry_run=dry_run).list_messages(since, limit=SENT_PER_ACCOUNT, sent=True)


def collect_sent(
    accounts: Sequence[Account], since: datetime, warnings: List[str], *, dry_run: bool = False
) -> List[MailMessage]:
    sent: List[MailMessage] = []
    failed: List[Account] = []
    for account in providers.mail_accounts(accounts):
        found = attempt(
            f"E-mails envoyés [{account.label}]",
            lambda a=account: _read_sent(a, since, dry_run),
            warnings,
        )
        if found is None:
            failed.append(account)
        else:
            sent.extend(found)
    for account in failed:
        found = attempt(
            f"E-mails envoyés [{account.label}], nouvel essai",
            lambda a=account: _read_sent(a, since, dry_run),
            warnings,
        )
        if found is None:
            continue
        warnings[:] = [w for w in warnings if not w.startswith(f"E-mails envoyés [{account.label}]")]
        sent.extend(found)
        logger.info("E-mails envoyés [%s] lus au second passage (%d).", account.label, len(found))
    sent.sort(key=lambda m: m.received, reverse=True)
    return sent


def gather(
    notion: Optional[WillemNotionClient],
    accounts: Sequence[Account],
    now: datetime,
    warnings: List[str],
    engine: Optional[AIEngine] = None,
) -> Activity:
    since = now - LOOKBACK
    activity = Activity(sent=collect_sent(accounts, since, warnings))
    if notion is not None:
        activity.objectives = (
            attempt("Objectifs de la semaine", lambda: notion.get_objectives(closed_since=since), warnings) or []
        )
        activity.journal = attempt("Journal Claude", lambda: memory.read_journal(notion, since.date()), warnings) or ""
    activity.memory = attempt("Mémoire de l'assistant", lambda: memory.read_memory(notion), warnings) or ""
    activity.code_work = (
        attempt("Sessions Claude Code", lambda: memory.recent_code_work(engine, now, days=LOOKBACK.days), warnings) or []
    )
    return activity


def close_done_entries(
    notion: WillemNotionClient,
    engine: Optional[AIEngine],
    entries: Sequence[CalendarEntry],
    activity: Activity,
    now: datetime,
    warnings: List[str],
) -> List[CalendarEntry]:
    """Passe à « Fait » les entrées accomplies (journalisé) ; renvoie les entrées restées ouvertes."""
    if engine is None or not entries:
        return list(entries)
    objectives = "\n".join(f"- {o.summary()}" for o in activity.objectives)
    closed = attempt(
        "Mise à jour des tâches faites",
        lambda: find_done_entries(
            engine, entries, today=now.date(), evidence=activity.evidence_text(), objectives=objectives
        ),
        warnings,
    ) or []
    by_id = {e.id: e for e in entries}
    for item in closed:
        entry = by_id[item.entry_id]
        note = f"Clôturé automatiquement le {now:%d/%m} : {item.proof}"
        updated = attempt(
            f"Clôture « {item.title} »",
            lambda e=entry: notion.update_calendar_entry(
                e.id, status=EntryStatus.FAIT, notes="\n".join(x for x in (e.notes, note) if x)
            ),
            warnings,
        )
        if updated is not None:
            activity.closed.append(item)
            logger.info("Tâche clôturée : %s (%s)", item.title, item.proof)
    closed_ids = {c.entry_id for c in activity.closed}
    return [e for e in entries if e.id not in closed_ids]
