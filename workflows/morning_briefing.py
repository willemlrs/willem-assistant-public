"""Routine 1 : Morning Briefing (06h00).

Chaque source (Notion, chaque agenda, chaque boîte mail, Claude) est lue
indépendamment : si l'une échoue, le briefing est quand même produit avec les
autres, et l'échec est signalé dans « Points d'attention ».
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import List, Optional

from core import providers, settings, usage
from core.accounts import Account, load_accounts
from core.ai_engine import AIEngine, Briefing, build_fallback_briefing, french_date
from core.dates import correct_date_labels
from core.attendance import is_not_attending
from core.models import CalendarEvent, MailMessage
from core.notion_client import ActionRecord, CalendarEntry, EntryStatus, NotionConfig, WillemNotionClient, markdown_to_text
from core.triage import is_security_alert
from workflows import briefing_edits, commitments, questions
from workflows.activity import close_done_entries, gather
from workflows.common import attempt as _attempt
from workflows.project_coffre import read_project
from workflows.notion_progress import Progress, insert_section, record as record_notion

logger = logging.getLogger("willem.morning")

MAILS_PER_ACCOUNT = 30
MAIL_LOOKBACK = timedelta(hours=24)
AGENDA_DAYS = 14


@dataclass
class MorningResult:
    day: date
    briefing: Briefing
    local_path: Path
    notion_url: Optional[str]
    dry_run: bool
    warnings: List[str] = field(default_factory=list)
    journal: List[ActionRecord] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Synthèse Claude obtenue et page Notion écrite (en dry-run : synthèse seulement)."""
        return self.briefing.generated_by_ai and (self.dry_run or self.notion_url is not None)


def _format_task(entry: CalendarEntry, day: date) -> str:
    start_day = entry.start.date() if isinstance(entry.start, datetime) else entry.start
    late = " **(en retard)**" if start_day and start_day < day else ""
    when = (
        entry.start.strftime("%d/%m %H:%M") if isinstance(entry.start, datetime)
        else entry.start.strftime("%d/%m") if entry.start else "sans date"
    )
    line = f"- {when} [{entry.type or '?'}] {entry.title} ({entry.status or '?'}){late}"
    if entry.linked_to:
        line += f" — lié à {entry.linked_to}"
    if entry.notes:
        line += f" — {entry.notes[:300]}"
    return line


def _collect_events(accounts: List[Account], day: date, warnings: List[str]) -> List[CalendarEvent]:
    """Réunions confirmées du jour et des 14 jours suivants."""
    start = datetime.combine(day, time.min, tzinfo=settings.timezone())
    end = start + timedelta(days=AGENDA_DAYS)
    events: List[CalendarEvent] = []
    for account in providers.calendar_accounts(accounts):
        found = _attempt(
            f"Agenda [{account.label}]",
            lambda a=account: providers.calendar_provider(a).get_events(start, end),
            warnings,
        )
        events.extend(e for e in found or [] if not is_not_attending(e.summary))
    events.sort(key=lambda e: (not e.all_day, e.start))
    return events


def _collect_unread(accounts: List[Account], now: datetime, warnings: List[str]) -> List[MailMessage]:
    messages: List[MailMessage] = []
    for account in providers.mail_accounts(accounts):
        found = _attempt(
            f"E-mails [{account.label}]",
            lambda a=account: providers.mail_provider(a).list_messages(
                now - MAIL_LOOKBACK, unread_only=True, limit=MAILS_PER_ACCOUNT
            ),
            warnings,
        )
        messages.extend(m for m in found or [] if not is_security_alert(m))
    messages.sort(key=lambda m: m.received, reverse=True)
    return messages


def run(day: Optional[date] = None, *, dry_run: bool = False) -> MorningResult:
    tz = settings.timezone()
    now = datetime.now(tz)
    day = day or now.date()
    warnings: List[str] = []
    logger.info("Morning briefing du %s (%s)", day, "dry-run" if dry_run else "réel")

    ai_warnings: List[str] = []
    engine = _attempt("Synthèse Claude", AIEngine.from_env, ai_warnings)
    notion = _attempt("Notion", lambda: WillemNotionClient(NotionConfig.from_env(dry_run=dry_run)), warnings)
    accounts = _attempt("Comptes e-mail / agenda", load_accounts, warnings) or []
    activity = gather(notion, accounts, now, warnings, engine)

    rules = inbox = tasks = ""
    report: Optional[questions.QuestionsReport] = None
    corrections = ""
    keep_page: Optional[str] = None
    if notion is not None:
        commitments.close_skipped_events(notion, now, warnings)
        rules = _attempt("Règles Notion", lambda: notion.read_rules().to_text(), warnings) or ""
        inbox = _attempt("Inbox Notion", lambda: notion.read_inbox().to_text(), warnings) or ""
        corrections, keep_page = briefing_edits.collect(notion, day, now, dry_run, warnings)
        report = questions.process_answers(
            notion, engine, entries=None, objectives="\n".join(f"- {o.summary()}" for o in activity.objectives),
            now=now, warnings=warnings,
        )
        activity.notes = "\n".join(part for part in (report.notes_text(), corrections) if part)
        entries = _attempt(
            "Calendrier Notion",
            lambda: notion.query_calendar(end=day + timedelta(days=1), exclude_statuses=[EntryStatus.FAIT]),
            warnings,
        ) or []
        entries = close_done_entries(notion, engine, entries, activity, now, warnings)
        tasks = "\n".join(_format_task(e, day) for e in entries)
        progress = _attempt(
            "Comparaison Notion",
            lambda: record_notion(notion, day),
            warnings,
        ) or Progress("Comparaison Notion indisponible.", "")
    else:
        progress = Progress("Comparaison Notion indisponible.", "")

    events = "\n".join(f"- {e.summary_line()}" for e in _collect_events(accounts, day, warnings))
    emails = "\n".join(f"- {m.summary_line()}" for m in _collect_unread(accounts, now, warnings))
    project = _attempt("Coffre Project", lambda: read_project(day, notion), warnings) or ""

    briefing = None
    if engine is not None:
        briefing = _attempt(
            "Synthèse Claude",
            lambda: engine.morning_briefing(
                today=day, rules=rules, events=events, tasks=tasks, inbox=inbox, emails=emails,
                objectives=activity.objectives_text(), activity=activity.briefing_text(),
                memory=activity.memory, corrections=corrections, progress=progress.prompt,
                project=project, warnings=warnings,
            ),
            ai_warnings,
        )
    if briefing is None:
        briefing = build_fallback_briefing(
            today=day, events=events, tasks=tasks, inbox=inbox, emails=emails, warnings=warnings,
            project=project,
            error=ai_warnings[0] if ai_warnings else None,
        )
    warnings.extend(ai_warnings)
    briefing.headline = correct_date_labels(briefing.headline, day)
    briefing.markdown = insert_section(correct_date_labels(briefing.markdown, day), progress.section)

    title = f"Briefing du {french_date(day)}"
    body = f"**{briefing.headline}**\n\n{briefing.markdown}" if briefing.headline else briefing.markdown
    body += f"\n\n_Coût API {usage.summary_line()}._"
    if activity.closed:
        heading = "Tâches du Calendrier à clôturer (simulation)" if dry_run else "Tâches du Calendrier clôturées automatiquement"
        body += f"\n\n## {heading}\n" + "\n".join(
            f"- **{c.title}** — {c.proof}" for c in activity.closed
        )
    if report is not None:
        context = "\n\n".join([
            f"# Mémoire de l'assistant\n{activity.memory or '(vide)'}",
            questions.sent_mail_context(activity.sent_text(), warnings),
            f"# Briefing de ce matin\n{body}",
            f"# Tâches ouvertes du Calendrier\n{tasks or '(aucune)'}",
        ])
        questions.ask_questions(notion, engine, report, context=context, now=now, warnings=warnings)
        extra = report.markdown(dry_run=dry_run)
        if extra:
            body += f"\n\n{extra}"
    local_path = _save_locally(day, f"# {title}\n\n{body}\n")

    notion_url: Optional[str] = None
    if notion is not None:
        if keep_page:
            notion_url = _attempt(
                "Écriture Notion", lambda: notion.replace_page_body(keep_page, body), warnings
            )
        else:
            notion_url = _attempt("Écriture Notion", lambda: notion.create_briefing_page(title, body), warnings)
        if notion_url:
            _save_snapshot(day, markdown_to_text(body))

    journal = list(notion.journal) if notion is not None else []
    logger.info("Briefing écrit : %s%s", local_path, f" | Notion : {notion_url}" if notion_url else "")
    return MorningResult(day, briefing, local_path, notion_url, dry_run, warnings, journal)


def _save_locally(day: date, document: str) -> Path:
    folder = settings.project_path("briefings")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day.isoformat()}.md"
    path.write_text(document, encoding="utf-8")
    return path


def _save_snapshot(day: date, plain: str) -> None:
    """Texte tel que Notion le restitue, pour détecter les corrections de Alex."""
    folder = settings.project_path("briefings")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{day.isoformat()}.generated.txt").write_text(plain, encoding="utf-8")
