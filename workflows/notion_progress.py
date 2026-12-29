"""Relevé de l'espace Notion, comparé au relevé du jour précédent.

L'espace privé de l'assistant (page « Assistant perso » et ses sous-pages :
briefings, inbox, règles) est exclu. Une page ou une base créée ailleurs
dans l'espace apparaît au relevé suivant.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence

from core import settings
from core.dates import french_date
from core.notion_client import NotionAssistantError, WillemNotionClient, _object_title

logger = logging.getLogger("willem.notion_progress")

SNAPSHOT_DIR = "state/notion-snapshots"
SCOPE = "workspace"
_LIST_LIMIT = 30
# Ces bases défilent toutes seules. On n'y montre ni les pages créées, ni les « contenu modifié ».
_QUIET_PARENTS = {
    "prospect list",
    "calendrier",
    "snapshots quotidiens - site analytics",
    "scraper runs",
}
# Une page nouvelle reste visible. Un « contenu modifié » ou un renommage, non.
_QUIET_EDITS = _QUIET_PARENTS | {"summary meetings", "archive leads"}


@dataclass
class Progress:
    prompt: str
    section: str


def record(notion: WillemNotionClient, day: date) -> Progress:
    """Enregistre les pages et bases de l'espace et les compare au relevé précédent."""
    current = _capture(notion, day)
    previous_day, previous = _load_previous(day)
    _save(day, current)
    return _progress(previous_day, previous, current, day)


def insert_section(markdown: str, section: str) -> str:
    """Place le mouvement Notion juste avant l'agenda."""
    if not section.strip():
        return markdown
    match = re.search(r"^## .*(?:Agenda|📅)", markdown, re.MULTILINE)
    block = section.strip()
    if not match:
        return markdown.rstrip() + "\n\n" + block + "\n"
    return markdown[: match.start()].rstrip() + "\n\n" + block + "\n\n" + markdown[match.start() :]


def _capture(notion: WillemNotionClient, day: date) -> Dict[str, Any]:
    items = _workspace_items(_index(notion.list_workspace()), _private_roots(notion))
    return {"day": day.isoformat(), "scope": SCOPE, "items": items}


def _index(objects: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    for obj in objects:
        if not obj.get("id"):
            continue
        parent = obj.get("parent") or {}
        kind = parent.get("type") or ""
        items.append({
            "id": obj["id"],
            "object": obj.get("object") or "page",
            "title": _object_title(obj),
            "parent_type": kind,
            "parent_id": "" if kind == "workspace" else str(parent.get(kind) or ""),
            "url": obj.get("url") or "",
            "edited": obj.get("last_edited_time") or "",
        })
    return items


def _private_roots(notion: WillemNotionClient) -> set[str]:
    """Page « Assistant perso » et les pages de l'assistant, pas le reste de l'espace."""
    roots: set[str] = set()
    for label, getter in (
        ("racine Assistant perso", lambda: notion.assistant_root_page_id),
        ("Règles", lambda: notion.rules_page_id),
        ("Inbox", lambda: notion.inbox_page_id),
        ("Briefings", lambda: notion.briefing_parent_page_id),
    ):
        try:
            roots.add(getter())
        except NotionAssistantError as exc:
            logger.info("Espace privé « %s » non exclu : %s", label, exc)
    return roots


def _workspace_items(items: Sequence[Dict[str, str]], roots: set[str]) -> List[Dict[str, str]]:
    private = set(roots)
    changed = True
    while changed:
        changed = False
        for item in items:
            parent = item.get("parent_id") or ""
            if item["id"] not in private and parent and parent in private:
                private.add(item["id"])
                changed = True
    return [item for item in items if item["id"] not in private]


def _save(day: date, payload: Dict[str, Any]) -> None:
    folder = settings.project_path(SNAPSHOT_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{day.isoformat()}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _load_previous(day: date) -> tuple[Optional[date], List[Dict[str, str]]]:
    folder = settings.project_path(SNAPSHOT_DIR)
    if not folder.is_dir():
        return None, []
    candidates: List[date] = []
    for path in folder.glob("*.json"):
        try:
            found = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if found < day:
            candidates.append(found)
    for previous in sorted(candidates, reverse=True):
        try:
            payload = json.loads((folder / f"{previous.isoformat()}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Relevé du %s illisible : %s", previous, exc)
            continue
        if payload.get("scope") != SCOPE or not isinstance(payload.get("items"), list):
            continue
        return previous, payload["items"]
    return None, []


def _progress(
    previous_day: Optional[date],
    previous: List[Dict[str, str]],
    current: Dict[str, Any],
    day: date,
) -> Progress:
    if previous_day is None:
        return Progress(
            "Premier relevé Notion de l'espace : pas encore de comparaison avec la veille.",
            "",
        )
    lines = _changes(previous, current["items"])
    when = "hier" if previous_day == day - timedelta(days=1) else f"le {french_date(previous_day)}"
    if not lines:
        return Progress(f"Aucun changement dans l'espace Notion depuis {when}.", "")
    heading = "Depuis hier — Notion" if when == "hier" else f"Depuis le {previous_day:%d/%m} — Notion"
    section = f"## 📈 {heading}\n" + "\n".join(lines)
    return Progress(section, section)


def _changes(previous: Sequence[Dict[str, str]], current: Sequence[Dict[str, str]]) -> List[str]:
    old = {item["id"]: item for item in previous if item.get("id")}
    new = {item["id"]: item for item in current if item.get("id")}
    by_id = {**old, **new}
    created: List[str] = []
    updated: List[str] = []
    removed: List[str] = []
    for item_id, item in new.items():
        before = old.get(item_id)
        if before is None:
            if not _quiet(item, by_id, _QUIET_PARENTS):
                created.append(f"- {_kind(item, new=True)} : **{_title(item)}**{_where(item, by_id)}")
            continue
        if _quiet(item, by_id, _QUIET_EDITS):
            continue
        bits: List[str] = []
        if before.get("title", "") != item.get("title", ""):
            bits.append(f"**{_title(before)}** → **{_title(item)}**")
        elif before.get("edited", "") != item.get("edited", "") and item.get("edited"):
            bits.append("contenu modifié")
        if bits:
            updated.append(f"- {_kind(item, new=False)} : {', '.join(bits)}{_where(item, by_id)}")
    for item_id, item in old.items():
        if item_id not in new:
            removed.append(f"- {_kind(item, new=False)} retirée : **{_title(item)}**")
    return _cap(created, "créations") + _cap(updated, "modifications") + _cap(removed, "retraits")


def _cap(lines: List[str], label: str) -> List[str]:
    if len(lines) <= _LIST_LIMIT:
        return lines
    extra = len(lines) - _LIST_LIMIT
    return lines[:_LIST_LIMIT] + [f"- … et {extra} autres {label}"]


def _kind(item: Dict[str, str], *, new: bool) -> str:
    if item.get("object") == "data_source":
        return "Nouvelle base" if new else "Base"
    return "Nouvelle page" if new else "Page"


def _title(item: Dict[str, str]) -> str:
    return item.get("title") or "(sans titre)"


def _norm_title(title: str) -> str:
    return " ".join(title.casefold().replace("—", "-").replace("–", "-").split())


def _quiet(item: Dict[str, str], by_id: Dict[str, Dict[str, str]], names: set[str]) -> bool:
    """Vrai si la page, ou son parent, est une base que Alex ne veut pas voir défiler.

    La base elle-même (sans parent dans le relevé) est aussi écartée : sinon elle sort
    comme « contenu modifié » sans « sous … ».
    """
    found = {_norm_title(item.get("title") or "")}
    parent = by_id.get(item.get("parent_id") or "")
    if parent:
        found.add(_norm_title(parent.get("title") or ""))
    return bool(found & names)


def _where(item: Dict[str, str], by_id: Dict[str, Dict[str, str]]) -> str:
    parent = by_id.get(item.get("parent_id") or "")
    if parent and parent.get("title"):
        return f" — sous **{_title(parent)}**"
    return ""
