"""Routine 2 — Triage du soir.

1. Récupère les e-mails reçus depuis le dernier passage, sur tous les comptes.
2. Écarte ceux déjà traités et ceux auxquels Alex a déjà répondu.
3. Claude les classe (À répondre / En attente / Info / À ignorer), rédige les brouillons
   et propose des tâches pour le Calendrier Notion.
4. Crée les brouillons (jamais d'envoi) et les entrées du Calendrier.
5. Range la section « À traiter » de l'Inbox dans le Calendrier.
6. Publie un rapport sous « Briefings » (+ copie locale).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core import providers, settings, state
from core.accounts import Account, load_accounts
from core.ai_engine import AIEngine, french_date
from core.models import DraftRef, MailMessage, MailProvider
from core.notion_client import ActionRecord, NotionConfig, UpsertResult, WillemNotionClient
from core.triage import (
    EmailDecision,
    InboxDecision,
    InboxItem,
    TaskProposal,
    adjust_email_tasks,
    is_security_alert,
    triage_emails,
    triage_inbox,
)
from workflows import commitments, memory
from workflows.activity import LOOKBACK as SENT_LOOKBACK, Activity, collect_sent
from workflows.questions import QuestionsReport, ask_questions, process_answers, sent_mail_context
from workflows.common import attempt

logger = logging.getLogger("willem.evening")

MEMORY_CONTEXT_CHARS = 10_000

ROUTINE = "evening"
INBOX_SECTION = "À traiter"
DEFAULT_LOOKBACK = timedelta(hours=24)
MAX_LOOKBACK = timedelta(days=3)
OVERLAP = timedelta(hours=1)
MESSAGES_PER_ACCOUNT = 40


@dataclass
class CreatedTask:
    proposal: TaskProposal
    result: UpsertResult
    source: str


@dataclass
class EveningResult:
    started: datetime
    dry_run: bool
    since: datetime
    emails_ok: bool = False
    inbox_ok: bool = False
    decisions: List[EmailDecision] = field(default_factory=list)
    already_replied: List[MailMessage] = field(default_factory=list)
    security_alerts: int = 0
    drafts: Dict[str, DraftRef] = field(default_factory=dict)
    existing_drafts: set = field(default_factory=set)
    tasks: List[CreatedTask] = field(default_factory=list)
    inbox: List[InboxDecision] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    headline: str = ""
    markdown: str = ""
    notion_url: Optional[str] = None
    memory_url: Optional[str] = None
    questions: Optional[QuestionsReport] = None
    local_path: Optional[Path] = None
    actions: List[ActionRecord] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.emails_ok and self.inbox_ok and (self.dry_run or self.notion_url is not None)


def drafts_enabled() -> bool:
    return settings.env_bool("EVENING_CREATE_DRAFTS", True)


def _format_open_entries(notion: WillemNotionClient, warnings: List[str]) -> str:
    entries = notion.get_open_entries()
    text = "\n".join(f"- {e.summary()}" for e in entries[:80])
    objectives = attempt("Objectifs de la semaine", lambda: notion.get_objectives(), warnings) or []
    if objectives:
        text += "\n\n# Objectifs de la semaine de Alex (ne pas les dupliquer dans le Calendrier)\n"
        text += "\n".join(f"- {o.summary()}" for o in objectives[:60])
    return text


def _source_note(message: MailMessage) -> str:
    link = f" — {message.web_link}" if message.web_link else ""
    return f"Source : e-mail [{message.account}] de {message.sender}, « {message.subject} »{link}"


def _collect_messages(
    accounts: List[Account], since: datetime, dry_run: bool, warnings: List[str]
) -> Tuple[List[Tuple[MailMessage, MailProvider]], int]:
    """Renvoie (message, fournisseur) pour chaque e-mail récupéré, et le nombre de comptes en échec."""
    collected: List[Tuple[MailMessage, MailProvider]] = []
    failed = 0
    for account in providers.mail_accounts(accounts):
        provider = attempt(f"E-mails [{account.label}]", lambda a=account: providers.mail_provider(a, dry_run=dry_run), warnings)
        messages = None
        if provider is not None:
            messages = attempt(
                f"E-mails [{account.label}]",
                lambda p=provider: p.list_messages(since, limit=MESSAGES_PER_ACCOUNT),
                warnings,
            )
        if messages is None:
            failed += 1
            continue
        collected.extend((m, provider) for m in messages)
    return collected, failed


def _upsert_task(
    notion: WillemNotionClient, proposal: TaskProposal, source: str, result: EveningResult
) -> Optional[UpsertResult]:
    notes = "\n".join(x for x in (proposal.notes, source) if x)
    upsert = attempt(
        f"Calendrier « {proposal.title} »",
        lambda: notion.upsert_calendar_entry(
            proposal.title,
            when=proposal.when,
            entry_type=proposal.entry_type,
            linked_to=proposal.linked_to,
            notes=notes,
        ),
        result.warnings,
    )
    if upsert is not None:
        result.tasks.append(CreatedTask(proposal, upsert, source))
    return upsert


def _process_emails(
    result: EveningResult,
    notion: WillemNotionClient,
    engine: Optional[AIEngine],
    accounts: List[Account],
    rules: str,
    open_entries: str,
    processed: Dict[str, Dict],
    now: datetime,
) -> None:
    collected, failed = _collect_messages(accounts, result.since, result.dry_run, result.warnings)
    pending: List[Tuple[MailMessage, MailProvider]] = []
    for message, provider in sorted(collected, key=lambda x: x[0].received):
        key = f"{message.account}:{message.id}"
        if key in processed:
            continue
        if is_security_alert(message):
            result.security_alerts += 1
            processed[key] = {"at": now.isoformat(), "category": "Alerte de sécurité"}
            continue
        status = attempt(f"Fil « {message.subject} »", lambda: provider.reply_status(message), result.warnings)
        if status == "replied":
            result.already_replied.append(message)
            processed[key] = {"at": now.isoformat(), "category": "Déjà répondu"}
            continue
        if status == "draft":
            result.existing_drafts.add(key)
        pending.append((message, provider))

    if not pending:
        result.emails_ok = failed == 0
        return
    if engine is None:
        return

    by_key = {f"{m.account}:{m.id}": p for m, p in pending}
    decisions = attempt(
        "Tri des e-mails par Claude",
        lambda: triage_emails(
            engine,
            [m for m, _ in pending],
            today=now.date(),
            rules=rules,
            open_entries=open_entries,
            tz=now.tzinfo,
        ),
        result.warnings,
    )
    if decisions is None:
        return
    if len(decisions) < len(pending):
        result.warnings.append(
            f"Budget quotidien de 1 $ atteint : {len(pending) - len(decisions)} e-mail(s) "
            "seront triés au prochain passage."
        )

    create_drafts = drafts_enabled()
    for decision in decisions:
        message = decision.message
        key = f"{message.account}:{message.id}"
        result.decisions.append(decision)
        record: Dict[str, object] = {"at": now.isoformat(), "category": decision.category}
        if decision.draft and create_drafts and key not in result.existing_drafts:
            draft = attempt(
                f"Brouillon [{message.account}] « {message.subject} »",
                lambda: by_key[key].create_reply_draft(message, decision.draft),
                result.warnings,
            )
            if draft is None:
                continue  # réessayé au prochain passage
            result.drafts[key] = draft
            record["draft"] = draft.id
        for proposal in adjust_email_tasks(message, decision.tasks):
            _upsert_task(notion, proposal, _source_note(message), result)
        processed[key] = record
    result.emails_ok = failed == 0 and len(decisions) == len(pending)


def _process_inbox(
    result: EveningResult,
    notion: WillemNotionClient,
    engine: Optional[AIEngine],
    rules: str,
    open_entries: str,
    now: datetime,
) -> None:
    content = attempt("Inbox Notion", notion.read_inbox, result.warnings)
    if content is None:
        return
    items = [InboxItem(block_id, text) for block_id, text in content.section_items(INBOX_SECTION)]
    if not items:
        result.inbox_ok = True
        return
    if engine is None:
        return
    decisions = attempt(
        "Tri de l'Inbox par Claude",
        lambda: triage_inbox(engine, items, today=now.date(), rules=rules, open_entries=open_entries, tz=now.tzinfo),
        result.warnings,
    )
    if decisions is None:
        return
    result.inbox = decisions
    for decision in decisions:
        if decision.action != "calendrier" or decision.task is None:
            continue
        upsert = _upsert_task(notion, decision.task, f"Source : Inbox — « {decision.item.text} »", result)
        if upsert is None:
            decision.action = "garder"
            decision.reason = "Échec de l'ajout au Calendrier, élément conservé."
            continue
        attempt(
            "Nettoyage de l'Inbox",
            lambda d=decision: notion.delete_block(d.item.id, reason=f"rangé dans le Calendrier : {d.task.title}"),
            result.warnings,
        )
    result.inbox_ok = True


def _refresh_memory(
    notion: WillemNotionClient,
    engine: AIEngine,
    now: datetime,
    warnings: List[str],
    notes: str = "",
    sent: str = "",
) -> Optional[str]:
    since = now - memory.RECENT
    journal = attempt("Journal Claude", lambda: memory.read_journal(notion, since.date()), warnings) or ""
    code_work = attempt("Sessions Claude Code", lambda: memory.recent_code_work(engine, now), warnings) or []
    objectives = attempt("Objectifs de la semaine", lambda: notion.get_objectives(), warnings) or []
    return memory.refresh_memory(
        engine, notion, journal=journal, code_work=code_work,
        objectives="\n".join(f"- {o.summary()}" for o in objectives), now=now, notes=notes, sent=sent,
    )


# ---------------------------------------------------------------------------
# Rapport
# ---------------------------------------------------------------------------


def _email_line(result: EveningResult, decision: EmailDecision) -> str:
    message = decision.message
    key = f"{message.account}:{message.id}"
    line = f"- {message.public_name()} — **{message.subject or '(sans objet)'}** — {message.sender} : {decision.reason}"
    draft = result.drafts.get(key)
    if draft is not None:
        link = draft.web_link or message.web_link
        line += f" — brouillon prêt ({link})" if link else " — brouillon prêt"
    elif key in result.existing_drafts:
        line += " — un brouillon existait déjà"
    elif decision.draft and not drafts_enabled():
        line += " — brouillons désactivés"
    return line


def build_report(result: EveningResult, now: datetime) -> Tuple[str, str]:
    by_category: Dict[str, List[EmailDecision]] = {}
    for decision in result.decisions:
        by_category.setdefault(decision.category, []).append(decision)
    to_answer = by_category.get("À répondre", [])
    stored = [d for d in result.inbox if d.action == "calendrier"]
    kept = [d for d in result.inbox if d.action != "calendrier"]

    headline = (
        f"{len(result.decisions)} e-mail(s) trié(s), {len(to_answer)} à répondre "
        f"({len(result.drafts)} brouillon(s)), {len(result.tasks)} entrée(s) Calendrier, "
        f"{len(stored)} élément(s) d'Inbox rangé(s)."
    )
    lines: List[str] = [f"RÉSUMÉ : {headline}", ""]
    if result.dry_run:
        lines += ["**Mode dry-run : rien n'a été écrit (ni brouillon, ni Calendrier, ni Inbox).**", ""]
    lines += [f"E-mails reçus depuis le {result.since:%d/%m à %H:%M}.", ""]

    review = [d for d in result.decisions if d.needs_review]
    if review or kept:
        lines.append("## À arbitrer")
        lines += [_email_line(result, d) for d in review]
        lines += [f"- Inbox : {d.item.text} — {d.reason}" for d in kept]
        lines.append("")

    for category, title in (("À répondre", "À répondre"), ("En attente", "En attente"), ("Info", "Pour info")):
        items = by_category.get(category, [])
        if items:
            lines.append(f"## {title}")
            lines += [_email_line(result, d) for d in items]
            lines.append("")

    unsaved = [
        d for d in to_answer
        if d.draft and f"{d.message.account}:{d.message.id}" not in result.drafts
        and f"{d.message.account}:{d.message.id}" not in result.existing_drafts
    ]
    if unsaved:
        lines.append("## Réponses proposées (non enregistrées en brouillon)")
        for decision in unsaved:
            lines.append(f"### {decision.message.public_name()} — {decision.message.subject or '(sans objet)'}")
            lines += [f"> {line}" for line in decision.draft.splitlines() if line.strip()]
        lines.append("")

    ignored = by_category.get("À ignorer", [])
    if ignored or result.already_replied or result.security_alerts:
        lines.append("## Écartés")
        if result.security_alerts:
            lines.append(f"- {result.security_alerts} alerte(s) de connexion / sécurité.")
        if ignored:
            counts = Counter(d.message.public_name() for d in ignored)
            lines.append(
                f"- {len(ignored)} e-mail(s) ignoré(s) (newsletters, notifications) : "
                + ", ".join(f"{a} {n}" for a, n in sorted(counts.items()))
            )
        if result.already_replied:
            lines.append(f"- {len(result.already_replied)} e-mail(s) auxquels tu as déjà répondu.")
        lines.append("")

    if result.tasks:
        lines.append("## Calendrier Notion")
        for task in result.tasks:
            verb = "Mise à jour" if task.result.action == "updated" else "Ajout"
            when = task.proposal.when
            when_text = f" — {when:%d/%m %H:%M}" if isinstance(when, datetime) else (f" — {when:%d/%m}" if when else "")
            lines.append(f"- {verb} : **{task.proposal.title}** ({task.proposal.entry_type}){when_text}")
        lines.append("")

    if stored:
        lines.append("## Inbox rangée")
        lines += [f"- {d.item.text} → {d.task.title}" for d in stored if d.task]
        lines.append("")

    if result.warnings:
        lines.append("## Points d'attention")
        lines += [f"- {w}" for w in result.warnings]
        lines.append("")

    return headline, "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------


def run(*, dry_run: Optional[bool] = None, now: Optional[datetime] = None) -> EveningResult:
    tz = settings.timezone()
    now = now or datetime.now(tz)
    dry_run = settings.env_bool("DRY_RUN", False) if dry_run is None else dry_run

    last = state.last_run(ROUTINE)
    since = (last - OVERLAP) if last else now - DEFAULT_LOOKBACK
    since = max(since, now - MAX_LOOKBACK)
    result = EveningResult(started=now, dry_run=dry_run, since=since)
    logger.info("Triage du soir (dry-run=%s), e-mails depuis %s", dry_run, since.isoformat())

    notion = attempt("Notion", lambda: WillemNotionClient(NotionConfig.from_env(dry_run=dry_run)), result.warnings)
    engine = attempt("Claude", AIEngine.from_env, result.warnings)
    accounts = attempt("Comptes", load_accounts, result.warnings) or []

    context = open_entries = ""
    if notion is not None:
        rules_page = attempt("Règles de l'assistant", notion.read_rules, result.warnings)
        rules = rules_page.to_text() if rules_page else ""
        context = attempt("Mémoire de l'assistant", lambda: memory.read_memory(notion), result.warnings) or ""
        objectives = attempt("Objectifs de la semaine", lambda: notion.get_objectives(), result.warnings) or []
        result.questions = process_answers(
            notion, engine, entries=None, objectives="\n".join(f"- {o.summary()}" for o in objectives),
            now=now, warnings=result.warnings,
        )
        if context:
            rules += f"\n\n# Contexte de Alex (mémoire de l'assistant)\n{context[:MEMORY_CONTEXT_CHARS]}"
        if result.questions.notes:
            rules += f"\n\n# Précisions données par Alex (fiables)\n{result.questions.notes_text()}"
        commitments.close_skipped_events(notion, now, result.warnings)
        open_entries = attempt("Calendrier Notion", lambda: _format_open_entries(notion, result.warnings), result.warnings) or ""
        processed = state.load_processed(ROUTINE)
        _process_emails(result, notion, engine, accounts, rules, open_entries, processed, now)
        _process_inbox(result, notion, engine, rules, open_entries, now)
        if not dry_run:
            state.save_processed(ROUTINE, processed, now)
            if result.emails_ok:
                state.set_last_run(ROUTINE, now)
        sent_text = Activity(
            sent=collect_sent(accounts, now - SENT_LOOKBACK, result.warnings, dry_run=dry_run)
        ).sent_text()
        if engine is not None:
            result.memory_url = attempt(
                "Mise à jour de la mémoire", lambda: _refresh_memory(
                    notion, engine, now, result.warnings,
                    notes=result.questions.notes_text() if result.questions else "",
                    sent=sent_text,
                ),
                result.warnings,
            )

    result.headline, result.markdown = build_report(result, now)
    if notion is not None and result.questions is not None:
        ask_context = "\n\n".join([
            f"# Mémoire de l'assistant\n{context or '(vide)'}",
            sent_mail_context(sent_text, result.warnings),
            f"# Rapport du triage de ce soir\n{result.markdown}",
            f"# Entrées ouvertes du Calendrier et Objectifs\n{open_entries or '(aucune)'}",
        ])
        ask_questions(notion, engine, result.questions, context=ask_context, now=now, warnings=result.warnings)
        extra = result.questions.markdown(dry_run=dry_run)
        if extra:
            result.markdown = result.markdown.rstrip() + f"\n\n{extra}\n"
    title = f"Triage du soir du {french_date(now.date())} ({now:%Hh%M})"

    local_dir = settings.project_path("briefings")
    local_dir.mkdir(parents=True, exist_ok=True)
    result.local_path = local_dir / f"{now:%Y-%m-%d}-soir-{now:%H%M}.md"
    result.local_path.write_text(f"# {title}\n\n{result.markdown}", encoding="utf-8")

    if notion is not None:
        result.notion_url = attempt(
            "Publication du rapport Notion", lambda: notion.create_briefing_page(title, result.markdown), result.warnings
        )
        result.actions = list(notion.journal)
    logger.info("Triage du soir terminé : %s", result.headline)
    return result


def summary_for_terminal(result: EveningResult) -> str:
    lines = [result.headline]
    if result.notion_url:
        lines.append(f"Rapport Notion : {result.notion_url}")
    if result.local_path:
        lines.append(f"Copie locale : {result.local_path}")
    if result.memory_url:
        lines.append(f"Mémoire mise à jour : {result.memory_url}")
    if result.actions:
        lines.append("Journal :")
        lines += [f"  {a}" for a in result.actions]
    if result.warnings:
        lines.append("Points d'attention :")
        lines += [f"  - {w}" for w in result.warnings]
    return "\n".join(lines)

