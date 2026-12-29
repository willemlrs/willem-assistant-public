"""Coffre Project : third brain du projet, lu chaque matin.

Le dépôt GitHub `example/project-coffre` est la copie partagée (la synchro Notion
y écrit toutes les 30 minutes). On le met à jour, puis on en tire un extrait court :
tâches de Alex, réunions proches, décisions récentes, contacts à suivre.
Si le dépôt est illisible, on lit la page Notion « Project ».
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from core import alerts, settings
from core.profile import load_profile
from core.notion_client import NotionAssistantError, WillemNotionClient

logger = logging.getLogger("willem.project")

CACHE = "state/project-coffre"


def coffre_repo() -> str:
    return os.getenv("PROJECT_COFFRE_REPO", "").strip()
HORIZON_DAYS = 14
REUNION_PAST_DAYS = 3
REUNION_FUTURE_DAYS = 7
DECISION_DAYS = 10
_SKIP_DIRS = {".git", ".obsidian", ".notion-sync", ".github", "99-Templates"}
def _people() -> tuple[str, ...]:
    return load_profile().coffre_people
_TASK_CAP = 24
_REUNION_CAP = 6
_DECISION_CAP = 5
_CONTACT_CAP = 12
_EXCERPT = 320

_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_TASK = re.compile(r"^- \[([ xX])\] (.+)$", re.MULTILINE)
_TAG = re.compile(r"(?<![\w/])#([A-Za-z][\w-]*)")
_DUE = re.compile(r"📅\s*(\d{4}-\d{2}-\d{2})")
_DONE = re.compile(r"✅\s*\d{4}-\d{2}-\d{2}")
_WIKI = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]")
_ISO = re.compile(r"(\d{4}-\d{2}-\d{2})")
_DECISION = re.compile(r"\*\*Décision\*\*\s*:?\s*(.+)")


class ProjectCoffreError(Exception):
    """Dépôt et page Notion « Project » illisibles."""


@dataclass
class Task:
    text: str
    owners: List[str]
    due: Optional[date]
    done: bool
    source: str


@dataclass
class Note:
    path: Path
    meta: Dict[str, str] = field(default_factory=dict)
    body: str = ""

    @property
    def day(self) -> Optional[date]:
        found = _ISO.search(self.meta.get("date", "")) or _ISO.search(self.path.name)
        if not found:
            return None
        try:
            return date.fromisoformat(found.group(1))
        except ValueError:
            return None


def read_project(
    today: date,
    notion: Optional[WillemNotionClient] = None,
    *,
    root: Optional[Path] = None,
) -> str:
    """Extrait du coffre, ou de la page Notion « Project » si le dépôt ne s'ouvre pas."""
    reasons: List[str] = []
    try:
        if root is not None:
            path, note = root, ""
        else:
            path, note = ensure_coffre(settings.project_path(CACHE))
        text = render(path, today, note=note)
        if text.strip():
            logger.info("Coffre Project lu (%d caractères).", len(text))
            return text
        reasons.append("coffre sans tâche ni note récente")
    except ProjectCoffreError as exc:
        reasons.append(str(exc))
    if notion is not None:
        try:
            text = render_notion(notion)
        except NotionAssistantError as exc:
            reasons.append(str(exc))
        else:
            if text.strip():
                logger.info("Page Notion Project lue (%d caractères).", len(text))
                return text
            reasons.append("page Notion « Project » vide")
    raise ProjectCoffreError(" ; ".join(reasons) or "coffre illisible")


def ensure_coffre(dest: Path) -> tuple[Path, str]:
    """Dossier du coffre, et une note si la mise à jour a échoué.

    `PROJECT_COFFRE_DIR` force un dossier déjà en place. Sinon on clone dans `dest` (`--depth 1`),
    puis on aligne la copie sur `origin/main` : `fetch` puis `reset --hard`, sur tout le dépôt,
    `.notion-sync/` compris. La copie est en lecture seule, rien n'y est à préserver ; un `pull --ff-only`
    sur un clone superficiel finit par ne plus pouvoir avancer. Une copie déjà là est lue même si
    la mise à jour échoue.
    """
    override = os.getenv("PROJECT_COFFRE_DIR", "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_dir():
            raise ProjectCoffreError(f"{path} introuvable")
        return path, ""
    if not (dest / ".git").is_dir():
        if dest.exists() and any(dest.iterdir()):
            raise ProjectCoffreError(f"{dest} existe sans dépôt git")
        dest.parent.mkdir(parents=True, exist_ok=True)
        repo = coffre_repo()
        if not repo:
            raise ProjectCoffreError("PROJECT_COFFRE_REPO absent : coffre non configuré")
        _run(["gh", "repo", "clone", repo, str(dest), "--", "--depth", "1"])
        return dest, ""
    try:
        _run(["git", "-C", str(dest), "fetch", "--depth", "1", "origin", "main"])
        _run(["git", "-C", str(dest), "reset", "--hard", "origin/main"])
    except ProjectCoffreError as exc:
        logger.warning("Coffre Project non mis à jour : %s", exc)
        alerts.post(alerts.Alert(
            "project-coffre-update", f"mise à jour du clone du coffre en échec : {str(exc)[:300]}",
            "vérifier `gh auth status` et le réseau ; en attendant, le briefing lit la copie locale",
        ))
        return dest, f"Copie locale non rafraîchie ({exc})."
    return dest, ""


def render(root: Path, today: date, *, note: str = "") -> str:
    """Extrait lisible par le briefing. Chaîne vide si le dossier n'a rien d'utile."""
    if not root.is_dir():
        raise ProjectCoffreError(f"{root} introuvable")
    notes = list(_notes(root))
    tasks = _dedupe(task for note in notes for task in _tasks(note))
    horizon = today + timedelta(days=HORIZON_DAYS)
    owner = (_people() or ("alex",))[0]
    mine = [
        task for task in tasks
        if not task.done and owner in task.owners and (task.due is None or task.due <= horizon)
    ]
    mine.sort(key=lambda task: (task.due is None, task.due or date.max, task.text))
    repo = coffre_repo() or "local"
    source = f"Source : coffre GitHub {repo}, au {today:%d/%m/%Y}."
    sections = [f"{source} {note}".rstrip()]
    if mine:
        sections.append(f"## Tâches de {owner.capitalize()}\n" + "\n".join(_task_line(task, today) for task in mine[:_TASK_CAP]))
    board = [task for task in tasks if task.source.endswith("Tâches.md")]
    team = _team_line(board, today)
    if team:
        sections.append("## Équipe\n" + team)
    reunions = _reunions(notes, today)
    if reunions:
        sections.append("## Réunions\n" + "\n".join(reunions[:_REUNION_CAP]))
    decisions = _decisions(notes, today)
    if decisions:
        sections.append("## Décisions récentes\n" + "\n".join(decisions[:_DECISION_CAP]))
    contacts = _contacts(notes, today)
    if contacts:
        sections.append("## Contacts à suivre\n" + "\n".join(contacts[:_CONTACT_CAP]))
    inbox = _inbox(notes)
    if inbox:
        sections.append("## Inbox du coffre\n" + "\n".join(inbox))
    if len(sections) == 1:
        return ""
    return "\n\n".join(sections)


def render_notion(notion: WillemNotionClient) -> str:
    """Secours : le texte de la page Notion « Project », pas ses bases."""
    pages = notion.search_by_title("Project")
    if not pages:
        raise ProjectCoffreError("page Notion « Project » introuvable")
    page = next((item for item in pages if (item.get("parent") or {}).get("type") == "workspace"), pages[0])
    text = notion.read_page(page["id"]).to_text().strip()
    if not text:
        return ""
    return "Source : page Notion « Project » (le dépôt était illisible).\n\n" + text[:4000]


def _run(args: Sequence[str]) -> None:
    try:
        result = subprocess.run(args, check=False, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProjectCoffreError(str(exc).splitlines()[0]) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "échec").strip().splitlines()
        raise ProjectCoffreError(detail[-1][:300] if detail else "échec")


def _notes(root: Path) -> Iterable[Note]:
    for path in sorted(root.rglob("*.md")):
        if _SKIP_DIRS.intersection(path.relative_to(root).parts):
            continue
        meta, body = _split(path.read_text(encoding="utf-8", errors="replace"))
        yield Note(path.relative_to(root), meta, body)


def _split(text: str) -> tuple[Dict[str, str], str]:
    match = _FRONT.match(text)
    if not match:
        return {}, text
    meta: Dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line or line[:1].isspace():
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip("\"'")
    return meta, text[match.end() :]


def _tasks(note: Note) -> List[Task]:
    found: List[Task] = []
    for mark, raw in _TASK.findall(note.body):
        owners = [tag.casefold() for tag in _TAG.findall(raw)]
        due_match = _DUE.search(raw)
        due = date.fromisoformat(due_match.group(1)) if due_match else None
        found.append(Task(_clean(raw), owners, due, mark.lower() == "x", note.path.as_posix()))
    return found


def _clean(text: str) -> str:
    text = _WIKI.sub(lambda match: (match.group(2) or match.group(1)).strip(), text)
    text = _TAG.sub("", text)
    text = _DUE.sub("", text)
    text = _DONE.sub("", text)
    return re.sub(r"\s+", " ", text).strip(" -")


def _task_line(task: Task, today: date) -> str:
    if task.due is None:
        when = "sans date"
    elif task.due < today:
        when = f"en retard {task.due:%d/%m}"
    else:
        when = f"{task.due:%d/%m}"
    return f"- {when} — {task.text}"


def _team_line(tasks: Sequence[Task], today: date) -> str:
    parts: List[str] = []
    for person in _people():
        owned = [task for task in tasks if not task.done and person in task.owners]
        if not owned:
            continue
        late = sum(1 for task in owned if task.due is not None and task.due < today)
        label = person.capitalize()
        parts.append(f"{label} {len(owned)}" + (f" ({late} en retard)" if late else ""))
    return "- Tâches ouvertes : " + ", ".join(parts) if parts else ""


def _dedupe(tasks: Iterable[Task]) -> List[Task]:
    """Une même tâche recopiée dans plusieurs notes ne compte qu'une fois."""
    seen: set[tuple] = set()
    unique: List[Task] = []
    for task in tasks:
        key = (task.text.casefold(), task.due, tuple(task.owners), task.done)
        if key in seen:
            continue
        seen.add(key)
        unique.append(task)
    return unique


def _is_mail_log(note: Note) -> bool:
    name = note.path.stem.casefold()
    if note.day and name.startswith(note.day.isoformat()):
        name = name[len(note.day.isoformat()) :].strip(" -")
    return name.startswith("mails")


def _reunions(notes: Sequence[Note], today: date) -> List[str]:
    start, end = today - timedelta(days=REUNION_PAST_DAYS), today + timedelta(days=REUNION_FUTURE_DAYS)
    chosen = [note for note in notes if note.path.parts[:1] == ("04-Reunions",) and note.day and start <= note.day <= end]

    def order(note: Note) -> tuple:
        return (_is_mail_log(note), note.day or date.min)

    upcoming = sorted((note for note in chosen if note.day and note.day >= today), key=order)
    recent = sorted(
        (note for note in chosen if note.day and note.day < today),
        key=lambda note: (_is_mail_log(note), -(note.day or date.min).toordinal()),
    )
    ordered = [*upcoming, *recent]
    lines: List[str] = []
    for note in [item for item in ordered if not _is_mail_log(item)] + [item for item in ordered if _is_mail_log(item)]:
        who = _clean(note.meta.get("avec", ""))
        status = note.meta.get("statut", "").strip()
        title = note.path.stem
        if note.day and title.startswith(note.day.isoformat()):
            title = title[len(note.day.isoformat()) :].strip(" -")
        bits = [f"**{title}**"]
        if who:
            bits.append(f"avec {who}")
        if status:
            bits.append(status)
        excerpt = _excerpt(note.body)
        line = f"- {note.day:%d/%m} — " + " — ".join(bits)
        if excerpt:
            line += f"\n  {excerpt}"
        lines.append(line)
    return lines


def _decisions(notes: Sequence[Note], today: date) -> List[str]:
    start = today - timedelta(days=DECISION_DAYS)
    chosen = [note for note in notes if note.path.parts[:1] == ("05-Decisions",) and note.day and start <= note.day <= today]
    chosen.sort(key=lambda note: note.day or date.min, reverse=True)
    lines: List[str] = []
    for note in chosen:
        match = _DECISION.search(note.body)
        raw = match.group(1) if match else ""
        raw = re.split(r"\*\*(?:Pourquoi|Why|À revoir)\*\*", raw)[0]
        sentence = _clean(raw) if raw else _excerpt(note.body, 240)
        if sentence:
            lines.append(f"- {note.day:%d/%m} — {sentence[:300]}")
    return lines


def _contacts(notes: Sequence[Note], today: date) -> List[str]:
    horizon = today + timedelta(days=HORIZON_DAYS)
    lines: List[tuple[date, str]] = []
    for note in notes:
        if note.path.parts[:1] != ("02-Contacts",):
            continue
        action = note.meta.get("prochaine_action", "").strip()
        status = note.meta.get("statut", "").casefold()
        owner = (_people() or ("alex",))[0]
        if not action or (owner not in action.casefold() and status != "en discussion"):
            continue
        found = _ISO.search(action)
        if not found:
            continue
        try:
            when = date.fromisoformat(found.group(1))
        except ValueError:
            continue
        if when > horizon:
            continue
        status = note.meta.get("statut", "").strip()
        who = note.path.stem
        label = f"{who} ({status})" if status else who
        lines.append((when, f"- {when:%d/%m} — **{label}** — {_clean(action)}"))
    lines.sort(key=lambda item: item[0])
    return [line for _, line in lines]


def _inbox(notes: Sequence[Note]) -> List[str]:
    lines: List[str] = []
    for note in notes:
        if note.path.parts[:1] != ("00-Inbox",):
            continue
        if len(note.body.strip()) < 40:
            continue
        lines.append(f"- {note.path.stem}")
    return lines[:6]


def _excerpt(body: str, limit: int = _EXCERPT) -> str:
    kept: List[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "```", ">")):
            continue
        kept.append(stripped)
        if sum(len(item) for item in kept) > limit:
            break
    text = _clean(" ".join(kept))
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"
