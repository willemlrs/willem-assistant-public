"""Lecture de l'historique Claude : export claude.ai (Claude Chat) et sessions locales Claude Code."""

from __future__ import annotations

import json
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

logger = logging.getLogger("willem.history")

CLAUDE_CODE_PROJECTS = Path.home() / ".claude" / "projects"
MESSAGE_CHARS = 2000


class HistoryError(Exception):
    """Export illisible ou introuvable."""


@dataclass
class Conversation:
    id: str
    title: str
    source: str  # « chat » ou « code »
    updated: datetime
    project: Optional[str] = None
    messages: List[Tuple[str, str]] = field(default_factory=list)  # (rôle, texte)
    links: List[str] = field(default_factory=list)

    @property
    def version(self) -> str:
        """Identifie l'état de la conversation : un résumé en cache reste valable tant qu'elle n'a pas bougé."""
        return f"{self.id}@{self.updated.isoformat()}#{len(self.messages)}"

    def transcript(self, max_chars: int) -> str:
        """Texte de la conversation ; si trop long, garde le début et surtout la fin (là où l'on conclut)."""
        lines = [f"{'Alex' if role == 'human' else 'Claude'} : {text}" for role, text in self.messages]
        full = "\n".join(lines)
        if len(full) <= max_chars:
            return full
        head = full[: max_chars // 4]
        tail = full[-(max_chars - len(head)) :]
        return f"{head}\n[… milieu de la conversation omis …]\n{tail}"


def _parse_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MESSAGE_CHARS else text[:MESSAGE_CHARS] + " […]"


# ---------------------------------------------------------------------------
# Export claude.ai (Paramètres > Confidentialité > Exporter les données)
# ---------------------------------------------------------------------------


EXPORT_CATEGORIES = ("conversations", "memories", "projects")


@dataclass
class ExportFiles:
    """Fichiers d'un export claude.ai, rangés par catégorie."""

    by_category: Dict[str, List[Path]] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)

    def get(self, category: str) -> List[Path]:
        return self.by_category.get(category, [])


def _is_manifest(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("data_files"), list)


def resolve_export(path: Path) -> ExportFiles:
    """Accepte le manifeste (manifest-*.json, archives à côté), une archive, un dossier ou un .json."""
    if not path.exists():
        raise HistoryError(f"Fichier introuvable : {path}")
    files = ExportFiles()
    if path.suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HistoryError(f"JSON illisible ({path.name}) : {exc}") from exc
        if _is_manifest(data):
            for item in data["data_files"]:
                category, name = item.get("category", ""), item.get("filename", "")
                # Safari décompresse les archives : « conversations-000.zip » devient conversations.json
                # ou un dossier « memories/ ».
                candidates = [path.parent / name, path.parent / f"{category}.json", path.parent / category]
                target = next((c for c in candidates if c.exists()), None)
                if target is not None:
                    files.by_category.setdefault(category, []).append(target)
                elif category in EXPORT_CATEGORIES:
                    files.missing.append(name)
            return files
        files.by_category["conversations"] = [path]
        return files
    if path.is_dir():
        for candidate in sorted([*path.glob("*.zip"), *path.glob("*.json")]):
            category = next((c for c in EXPORT_CATEGORIES if candidate.name.startswith(c)), None)
            if category:
                files.by_category.setdefault(category, []).append(candidate)
        return files
    if zipfile.is_zipfile(path):
        category = next((c for c in EXPORT_CATEGORIES if path.name.startswith(c)), "conversations")
        files.by_category[category] = [path]
        return files
    raise HistoryError(f"{path} n'est ni un manifeste, ni un dossier, ni un .zip, ni un .json.")


def _json_documents(path: Path) -> Iterator[Tuple[str, Any]]:
    """(nom, contenu) de chaque document JSON d'un fichier .json ou d'une archive .zip."""
    try:
        if path.is_dir():
            for member in sorted(path.rglob("*.json")):
                yield member.name, json.loads(member.read_text(encoding="utf-8"))
        elif zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for name in archive.namelist():
                    if name.endswith(".json"):
                        yield name, json.loads(archive.read(name).decode("utf-8"))
        else:
            yield path.name, json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
        raise HistoryError(f"Export illisible ({path.name}) : {exc}") from exc


def _text_documents(path: Path) -> Iterator[Tuple[str, str]]:
    if path.is_dir():
        for member in sorted(p for p in path.rglob("*") if p.suffix in {".json", ".md", ".txt"}):
            yield member.name, member.read_text(encoding="utf-8", errors="replace")
    elif zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.endswith((".json", ".md", ".txt")):
                    yield name, archive.read(name).decode("utf-8", errors="replace")
    elif path.suffix in {".json", ".md", ".txt"}:
        yield path.name, path.read_text(encoding="utf-8", errors="replace")


def _conversation_items(data: Any) -> Iterator[Dict[str, Any]]:
    if isinstance(data, list):
        for item in data:
            yield from _conversation_items(item)
    elif isinstance(data, dict):
        if "chat_messages" in data:
            yield data
        elif isinstance(data.get("conversations"), list):
            yield from _conversation_items(data["conversations"])


def load_side_text(paths: Iterable[Path], *, limit: int) -> str:
    """Contenu brut (mémoires Claude, projets) pour servir de contexte, tronqué à `limit` caractères."""
    chunks: List[str] = []
    size = 0
    for path in paths:
        for name, text in _text_documents(path):
            chunk = f"## {name}\n{text.strip()}"
            if size + len(chunk) > limit:
                chunks.append(chunk[: max(0, limit - size)] + " […]")
                return "\n\n".join(chunks)
            chunks.append(chunk)
            size += len(chunk)
    return "\n\n".join(chunks)


def _chat_message_text(message: Dict[str, Any]) -> str:
    parts = [
        block.get("text", "")
        for block in message.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p.strip()) or str(message.get("text") or "")


def load_export(path: Path, *, since: Optional[datetime] = None) -> List[Conversation]:
    """Conversations de l'export claude.ai, modifiées depuis `since`, de la plus récente à la plus ancienne."""
    files = resolve_export(path)
    sources = files.get("conversations")
    if not sources:
        hint = f" Télécharge d'abord : {', '.join(files.missing)}." if files.missing else ""
        raise HistoryError(f"Aucune archive de conversations trouvée pour {path.name}.{hint}")
    items = [item for source in sources for _, data in _json_documents(source) for item in _conversation_items(data)]
    if not items:
        raise HistoryError("Aucune conversation reconnue dans l'export (format inattendu).")
    seen: set = set()
    conversations: List[Conversation] = []
    for item in items:
        if str(item.get("uuid") or item.get("id")) in seen:
            continue
        seen.add(str(item.get("uuid") or item.get("id")))
        updated = _parse_dt(item.get("updated_at")) or _parse_dt(item.get("created_at"))
        if updated is None or (since and updated < since):
            continue
        messages = [
            (m.get("sender", "human"), _clip(_chat_message_text(m)))
            for m in item.get("chat_messages") or []
        ]
        messages = [(role, text) for role, text in messages if text]
        if not messages:
            continue
        conversations.append(
            Conversation(
                id=str(item.get("uuid") or item.get("id")),
                title=(item.get("name") or "").strip() or "(sans titre)",
                source="chat",
                updated=updated,
                project=(item.get("project") or {}).get("name") if isinstance(item.get("project"), dict) else None,
                messages=messages,
            )
        )
    conversations.sort(key=lambda c: c.updated, reverse=True)
    return conversations


# ---------------------------------------------------------------------------
# Sessions Claude Code (~/.claude/projects/<projet>/<session>.jsonl)
# ---------------------------------------------------------------------------


def _project_name(folder: Path) -> str:
    # « -Users-alex-Projects-app » → « Projects/app »
    parts = [p for p in folder.name.split("-") if p]
    if "Desktop" in parts:
        parts = parts[parts.index("Desktop") + 1 :]
    return "/".join(parts[-2:]) if len(parts) >= 2 else folder.name


def _iter_lines(path: Path) -> Iterator[Dict[str, Any]]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _is_real_prompt(entry: Dict[str, Any], text: str) -> bool:
    if entry.get("isMeta") or entry.get("isSidechain"):
        return False
    stripped = text.lstrip()
    # Sorties de commandes / rappels système injectés dans le fil, pas des demandes de Alex.
    return bool(stripped) and not stripped.startswith(("<command-", "<local-command", "<system-reminder", "Caveat:"))


def load_code_session(path: Path, *, project: str) -> Optional[Conversation]:
    title = ""
    messages: List[Tuple[str, str]] = []
    links: List[str] = []
    last: Optional[datetime] = None
    for entry in _iter_lines(path):
        kind = entry.get("type")
        stamp = _parse_dt(entry.get("timestamp"))
        if kind == "ai-title" and entry.get("aiTitle"):
            title = entry["aiTitle"]
        elif kind == "pr-link" and entry.get("prUrl"):
            links.append(entry["prUrl"])
        elif kind in {"user", "assistant"}:
            content = (entry.get("message") or {}).get("content")
            if kind == "user" and isinstance(content, str) and _is_real_prompt(entry, content):
                messages.append(("human", _clip(content)))
            elif kind == "assistant" and isinstance(content, list):
                text = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                if text.strip() and not entry.get("isSidechain"):
                    messages.append(("assistant", _clip(text)))
            else:
                continue
            last = stamp or last
    if not messages:
        return None
    updated = last or datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return Conversation(
        id=path.stem,
        title=title or messages[0][1][:80],
        source="code",
        updated=updated,
        project=project,
        messages=messages,
        links=sorted(set(links)),
    )


def load_code_sessions(since: datetime, root: Optional[Path] = None) -> List[Conversation]:
    """Sessions Claude Code modifiées depuis `since` (tous projets)."""
    root = root or CLAUDE_CODE_PROJECTS
    if not root.is_dir():
        return []
    sessions: List[Conversation] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        for path in folder.glob("*.jsonl"):
            if datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) < since:
                continue
            try:
                session = load_code_session(path, project=_project_name(folder))
            except OSError as exc:
                logger.warning("Session Claude Code illisible %s : %s", path.name, exc)
                continue
            if session is not None:
                sessions.append(session)
    sessions.sort(key=lambda c: c.updated, reverse=True)
    return sessions


def batches(conversations: Iterable[Conversation], *, budget: int, per_conversation: int) -> Iterator[List[Tuple[Conversation, str]]]:
    """Regroupe les conversations en lots d'au plus `budget` caractères de transcription."""
    batch: List[Tuple[Conversation, str]] = []
    size = 0
    for conversation in conversations:
        text = conversation.transcript(per_conversation)
        if batch and size + len(text) > budget:
            yield batch
            batch, size = [], 0
        batch.append((conversation, text))
        size += len(text)
    if batch:
        yield batch
