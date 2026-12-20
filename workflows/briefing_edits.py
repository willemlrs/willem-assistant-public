"""Corrections que Alex tape dans un briefing : elles priment sur le passage suivant."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

from core import settings
from core.ai_engine import french_date
from core.notion_client import WillemNotionClient
from workflows import questions
from workflows.common import attempt

CORRECTION_CHARS = 1500


def describe_edit(before: str, after: str) -> str:
    """Écart lisible entre le texte généré et la page telle que Alex l'a laissée."""
    previous = [line.strip() for line in before.splitlines() if line.strip()]
    current = [line.strip() for line in after.splitlines() if line.strip()]
    if previous == current:
        return ""
    removed = [line for line in previous if line not in current]
    added = [line for line in current if line not in previous]
    lines: List[str] = []
    if removed:
        lines.append("Retiré ou corrigé :")
        lines += [f"- {line}" for line in removed[:12]]
    if added:
        lines.append("Ajouté ou réécrit :")
        lines += [f"- {line}" for line in added[:12]]
    return "\n".join(lines)[:CORRECTION_CHARS]


def _snapshot(day: date) -> str:
    path = settings.project_path(f"briefings/{day.isoformat()}.generated.txt")
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _diff_page(
    notion: WillemNotionClient, day: date, warnings: List[str]
) -> Tuple[Optional[str], str]:
    expected = _snapshot(day)
    if not expected:
        return None, ""
    title = f"Briefing du {french_date(day)}"
    pages = attempt(
        "Briefing précédent",
        lambda: notion.find_child_pages(notion.briefing_parent_page_id, title),
        warnings,
    )
    if not pages:
        return None, ""
    content = attempt("Briefing précédent", lambda: notion.read_page(pages[0]), warnings)
    if content is None:
        return None, ""
    return pages[0], describe_edit(expected, content.to_text())


def collect(
    notion: WillemNotionClient,
    day: date,
    now: datetime,
    dry_run: bool,
    warnings: List[str],
) -> Tuple[str, Optional[str]]:
    """Renvoie (corrections à injecter, id de la page du jour à garder si Alex l'a modifiée)."""
    notes: List[str] = []
    keep: Optional[str] = None
    for offset in (1, 0):
        page_id, diff = _diff_page(notion, day - timedelta(days=offset), warnings)
        if not diff:
            continue
        label = french_date(day - timedelta(days=offset))
        text = f"Correction du briefing du {label} : {diff}"
        notes.append(text)
        questions.remember(text, now, dry_run=dry_run)
        if offset == 0:
            keep = page_id
    return "\n".join(notes), keep
