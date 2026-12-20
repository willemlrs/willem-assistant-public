"""Retire du Calendrier Notion les invitations auxquelles Alex n'assiste pas."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import List

from core.attendance import is_not_attending
from core.notion_client import EntryStatus, WillemNotionClient
from workflows import questions
from workflows.common import attempt

logger = logging.getLogger("willem.commitments")

NOTE = "Retiré : invitation reçue par mail, Alex n'y va pas."


def close_skipped_events(notion: WillemNotionClient, now: datetime, warnings: List[str]) -> List[str]:
    """Passe à « Fait » les entrées ouvertes que Alex a écartées (ex. Sample Career Workshop)."""
    entries = attempt("Calendrier Notion", notion.get_open_entries, warnings) or []
    closed: List[str] = []
    for entry in entries:
        if not is_not_attending(entry.title):
            continue
        updated = attempt(
            f"Retrait « {entry.title} »",
            lambda e=entry: notion.update_calendar_entry(
                e.id,
                status=EntryStatus.FAIT,
                notes="\n".join(part for part in (e.notes, f"{now:%d/%m} : {NOTE}") if part),
            ),
            warnings,
        )
        if updated is None:
            continue
        closed.append(entry.title)
        questions.remember(
            f"Alex n'assiste pas à « {entry.title} » : simple invitation par mail, pas un rendez-vous.",
            now,
            dry_run=notion.dry_run,
        )
        logger.info("Invitation écartée : %s", entry.title)
    return closed
