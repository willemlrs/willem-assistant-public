"""Interfaçage avec l'API Notion pour willem-assistant.

Couvre les trois espaces Notion décrits dans PROJECT_SPEC.md :
- la page « Règles de l'assistant » (lecture),
- la page « Inbox » (lecture),
- la base « Calendrier » (lecture filtrée, création, mise à jour, upsert).

Toutes les écritures respectent le mode dry-run et sont consignées dans un
journal d'actions (`WillemNotionClient.journal`) ainsi que dans le logger.

Test manuel depuis la racine du projet :
    python -m core.notion_client
    python -m core.notion_client --day 2026-09-26 --status "À faire"
    python -m core.notion_client --demo-upsert --dry-run
"""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__" and not __package__:
    # Lancé en `python core/notion_client.py` : core/ est en tête de sys.path et
    # ce fichier masquerait le paquet `notion_client` installé (import circulaire).
    _core_dir = Path(__file__).resolve().parent
    sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != _core_dir]

import argparse
import logging
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, tzinfo
from enum import Enum
from time import sleep as _sleep
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional, Sequence, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from dotenv import load_dotenv
from notion_client import APIErrorCode, APIResponseError, Client, RequestTimeoutError
from notion_client.helpers import collect_paginated_api, extract_notion_id

logger = logging.getLogger("willem.notion")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DateLike = Union[date, datetime]
JSON = Dict[str, Any]

RICH_TEXT_CHUNK = 2000
_LIST_TYPES = {"bulleted_list_item", "numbered_list_item", "to_do", "toggle"}
DEFAULT_MAX_BLOCK_DEPTH = 5
RETRY_DELAYS = (3, 10, 30)


# ---------------------------------------------------------------------------
# Erreurs
# ---------------------------------------------------------------------------


class NotionAssistantError(Exception):
    """Erreur de base du module."""


class NotionConfigError(NotionAssistantError):
    """Configuration manquante ou schéma Notion incompatible."""


class NotionAPIError(NotionAssistantError):
    """Échec d'un appel à l'API Notion (réseau, droits, validation...)."""

    def __init__(self, message: str, *, code: Optional[str] = None, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


_ERROR_HINTS: Dict[str, str] = {
    APIErrorCode.Unauthorized.value: "NOTION_TOKEN invalide ou révoqué.",
    APIErrorCode.RestrictedResource.value: "L'intégration n'a pas les droits requis sur cette ressource.",
    APIErrorCode.ObjectNotFound.value: (
        "Ressource introuvable : vérifiez l'ID et partagez la page/base avec "
        "l'intégration (menu ••• > Connexions)."
    ),
    APIErrorCode.ValidationError.value: "Requête refusée : propriété ou valeur incompatible avec le schéma.",
    APIErrorCode.RateLimited.value: "Limite de débit Notion atteinte malgré les tentatives automatiques.",
}


# ---------------------------------------------------------------------------
# Modèle de la base « Calendrier »
# ---------------------------------------------------------------------------


class EntryType(str, Enum):
    RDV = "RDV"
    RAPPEL = "Rappel"
    TACHE = "Tâche"
    EMAIL = "Email à envoyer"


class EntryStatus(str, Enum):
    A_FAIRE = "À faire"
    FAIT = "Fait"
    REPORTE = "Reporté"


@dataclass(frozen=True)
class CalendarProperties:
    """Noms des propriétés de la base, tels qu'affichés dans Notion."""

    title: str = "Titre"
    date: str = "Date"
    type: str = "Type"
    status: str = "Statut"
    linked_to: str = "Lié à"
    notes: str = "Notes"


@dataclass
class CalendarEntry:
    id: str
    title: str
    start: Optional[DateLike] = None
    end: Optional[DateLike] = None
    type: Optional[str] = None
    status: Optional[str] = None
    linked_to: Optional[str] = None
    notes: Optional[str] = None
    url: Optional[str] = None
    last_edited: Optional[datetime] = None

    @property
    def is_all_day(self) -> bool:
        return self.start is not None and not isinstance(self.start, datetime)

    def summary(self) -> str:
        if self.start is None:
            when = "sans date"
        elif isinstance(self.start, datetime):
            when = self.start.strftime("%Y-%m-%d %H:%M")
        else:
            when = self.start.isoformat()
        parts = [when, f"[{self.type or '?'}]", self.title, f"({self.status or '?'})"]
        if self.linked_to:
            parts.append(f"— {self.linked_to}")
        return " ".join(parts)


@dataclass
class Objective:
    """Ligne de la base « Objectifs de la semaine » (tenue à la main par Alex, lue seulement)."""

    id: str
    title: str
    status: Optional[str] = None
    type: Optional[str] = None
    due: Optional[DateLike] = None
    result: Optional[str] = None
    url: Optional[str] = None
    last_edited: Optional[datetime] = None

    @property
    def is_done(self) -> bool:
        return (self.status or "").casefold() in OBJECTIVE_CLOSED

    def summary(self) -> str:
        parts = [f"[{self.status or '?'}]", self.title]
        if self.type:
            parts.append(f"({self.type})")
        if self.due:
            parts.append(f"— échéance {self.due:%d/%m}")
        if self.result:
            parts.append(f"— résultat : {self.result}")
        if self.last_edited:
            parts.append(f"— modifié le {self.last_edited:%d/%m}")
        return " ".join(parts)


OBJECTIVE_CLOSED = {"fait", "pas fait", "abandonné", "annulé"}


@dataclass
class UpsertResult:
    action: Literal["created", "updated"]
    entry: CalendarEntry
    dry_run: bool


# ---------------------------------------------------------------------------
# Modèle des pages (Règles, Inbox)
# ---------------------------------------------------------------------------


@dataclass
class PageBlock:
    id: str
    type: str
    text: str
    depth: int = 0
    checked: Optional[bool] = None


@dataclass
class PageContent:
    page_id: str
    title: str
    url: Optional[str]
    blocks: List[PageBlock] = field(default_factory=list)

    @property
    def items(self) -> List[PageBlock]:
        """Blocs de premier niveau non vides (une entrée d'Inbox = un bloc)."""
        return [b for b in self.blocks if b.depth == 0 and b.text.strip()]

    def section_items(self, heading: Optional[str]) -> List[tuple[str, str]]:
        """(id, texte) des blocs de premier niveau sous le titre `heading`, jusqu'au titre suivant.

        Le texte inclut les sous-blocs. Sans ce titre dans la page, seuls les éléments de liste
        de premier niveau sont retenus (jamais les paragraphes, qui servent d'instructions).
        """
        wanted = normalize_title(heading) if heading else None
        has_heading = wanted is not None and any(
            b.depth == 0 and b.type.startswith("heading_") and normalize_title(b.text) == wanted for b in self.blocks
        )
        in_section = not has_heading
        items: List[tuple[str, List[str]]] = []
        current: Optional[List[str]] = None
        for block in self.blocks:
            if block.depth == 0:
                current = None
                if block.type.startswith("heading_"):
                    if has_heading:
                        in_section = normalize_title(block.text) == wanted
                    continue
                if not in_section or (not has_heading and block.type not in _LIST_TYPES):
                    continue
                current = [block.text]
                items.append((block.id, current))
            elif current is not None:
                current.append(block.text)
        return [
            (block_id, " — ".join(t.strip() for t in texts if t.strip()))
            for block_id, texts in items
            if any(t.strip() for t in texts)
        ]

    def to_text(self) -> str:
        lines: List[str] = []
        for block in self.blocks:
            line = _format_block_line(block)
            if line is not None:
                lines.append(line)
        return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Journal d'actions
# ---------------------------------------------------------------------------


@dataclass
class ActionRecord:
    timestamp: datetime
    action: str
    target: str
    details: JSON
    dry_run: bool

    def __str__(self) -> str:
        prefix = "[DRY-RUN] " if self.dry_run else ""
        return f"{self.timestamp:%Y-%m-%d %H:%M:%S} {prefix}{self.action} {self.target} {self.details}"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "oui"}


def _normalize_id(value: Optional[str]) -> Optional[str]:
    if not value or not value.strip():
        return None
    return extract_notion_id(value.strip()) or value.strip()


def _resolve_timezone(name: Optional[str]) -> tzinfo:
    if name and name.strip():
        try:
            return ZoneInfo(name.strip())
        except ZoneInfoNotFoundError as exc:
            raise NotionConfigError(f"Fuseau horaire inconnu : {name!r}") from exc
    local = datetime.now().astimezone().tzinfo
    assert local is not None
    return local


@dataclass(frozen=True)
class NotionTitles:
    """Titres utilisés pour retrouver les pages quand leur ID n'est pas fourni."""

    calendar: Sequence[str] = ("Calendrier",)
    inbox: Sequence[str] = ("Inbox",)
    rules: Sequence[str] = ("Règles de l'assistant",)
    briefing_parent: Sequence[str] = ("Briefings",)
    objectives: Sequence[str] = ("Objectifs de la semaine",)


@dataclass(frozen=True)
class NotionConfig:
    token: str
    calendar_database_id: Optional[str] = None
    calendar_data_source_id: Optional[str] = None
    inbox_page_id: Optional[str] = None
    rules_page_id: Optional[str] = None
    briefing_parent_page_id: Optional[str] = None
    objectives_data_source_id: Optional[str] = None
    timezone: tzinfo = field(default_factory=lambda: _resolve_timezone(None))
    dry_run: bool = False
    properties: CalendarProperties = field(default_factory=CalendarProperties)
    titles: NotionTitles = field(default_factory=NotionTitles)

    @classmethod
    def from_env(cls, env_file: Optional[Path] = None, *, dry_run: Optional[bool] = None) -> "NotionConfig":
        load_dotenv(env_file or PROJECT_ROOT / ".env")
        token = os.getenv("NOTION_TOKEN", "").strip()
        if not token or token.endswith("..."):
            raise NotionConfigError("NOTION_TOKEN est absent (voir .env.example).")
        return cls(
            token=token,
            calendar_database_id=_normalize_id(os.getenv("NOTION_CALENDAR_DATABASE_ID")),
            calendar_data_source_id=_normalize_id(os.getenv("NOTION_CALENDAR_DATA_SOURCE_ID")),
            inbox_page_id=_normalize_id(os.getenv("NOTION_INBOX_PAGE_ID")),
            rules_page_id=_normalize_id(os.getenv("NOTION_RULES_PAGE_ID")),
            briefing_parent_page_id=_normalize_id(os.getenv("NOTION_BRIEFING_PARENT_PAGE_ID")),
            objectives_data_source_id=_normalize_id(os.getenv("NOTION_OBJECTIVES_DATA_SOURCE_ID")),
            timezone=_resolve_timezone(os.getenv("ASSISTANT_TIMEZONE")),
            dry_run=_env_bool("DRY_RUN") if dry_run is None else dry_run,
        )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class WillemNotionClient:
    """Façade typée au-dessus de `notion_client.Client`."""

    def __init__(self, config: NotionConfig, client: Optional[Client] = None) -> None:
        self.config = config
        self.props = config.properties
        self.tz = config.timezone
        # Les erreurs sont déjà remontées par _call : le logger du SDK ferait doublon.
        self._client = client or Client(auth=config.token, log_level=logging.CRITICAL)
        self._data_source_id: Optional[str] = config.calendar_data_source_id
        self._schema: Optional[Dict[str, JSON]] = None
        self._title_prop: Optional[str] = None
        self._resolved_pages: Dict[str, str] = {}
        self.journal: List[ActionRecord] = []

    @property
    def dry_run(self) -> bool:
        return self.config.dry_run

    # -- Appels API -----------------------------------------------------------

    def _call(self, description: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
        # Une création relancée après un délai dépassé pourrait être faite deux fois.
        attempts = 1 if getattr(fn, "__name__", "") in {"create", "append"} else len(RETRY_DELAYS) + 1
        for attempt in range(attempts):
            try:
                return self._call_once(description, fn, **kwargs)
            except NotionAPIError as exc:
                transient = exc.status is None or exc.status == 429 or exc.status >= 500
                if not transient or attempt == attempts - 1:
                    raise
                logger.warning("%s — nouvelle tentative dans %ds.", str(exc).splitlines()[0], RETRY_DELAYS[attempt])
                _sleep(RETRY_DELAYS[attempt])
        raise AssertionError("unreachable")

    def _call_once(self, description: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except APIResponseError as exc:
            code = exc.code.value if isinstance(exc.code, Enum) else str(exc.code)
            hint = _ERROR_HINTS.get(code, "")
            message = f"Notion — échec « {description} » ({exc.status} {code}) : {exc}"
            if hint:
                message += f"\n  → {hint}"
            raise NotionAPIError(message, code=code, status=exc.status) from exc
        except RequestTimeoutError as exc:
            raise NotionAPIError(f"Notion — délai dépassé pour « {description} ».") from exc
        except httpx.HTTPError as exc:
            raise NotionAPIError(f"Notion — erreur réseau pour « {description} » : {exc}") from exc

    def _record(self, action: str, target: str, details: JSON) -> None:
        record = ActionRecord(datetime.now(self.tz), action, target, details, self.dry_run)
        self.journal.append(record)
        logger.info("%s", record)

    # -- Pages (Règles, Inbox) ------------------------------------------------

    def read_page(self, page_id: str, *, max_depth: int = DEFAULT_MAX_BLOCK_DEPTH) -> PageContent:
        page_id = _normalize_id(page_id) or page_id
        page = self._call("lecture de page", self._client.pages.retrieve, page_id=page_id)
        blocks: List[PageBlock] = []
        self._collect_blocks(page_id, depth=0, max_depth=max_depth, out=blocks)
        return PageContent(
            page_id=page_id,
            title=_page_title(page),
            url=page.get("url"),
            blocks=blocks,
        )

    def read_rules(self) -> PageContent:
        """Lit la page « Règles de l'assistant »."""
        return self.read_page(self.rules_page_id)

    def read_inbox(self) -> PageContent:
        """Lit la page « Inbox »."""
        return self.read_page(self.inbox_page_id)

    def delete_block(self, block_id: str, *, reason: str) -> None:
        """Supprime un bloc (et ses sous-blocs) ; récupérable via l'historique de la page Notion."""
        if not self.dry_run:
            self._call("suppression de bloc", self._client.blocks.delete, block_id=block_id)
        self._record("delete", f"Bloc/{block_id}", {"raison": reason})

    # -- Découverte des pages par titre --------------------------------------------

    @property
    def rules_page_id(self) -> str:
        return self._resolve_page("rules", self.config.rules_page_id, self.config.titles.rules, "NOTION_RULES_PAGE_ID")

    @property
    def inbox_page_id(self) -> str:
        return self._resolve_page("inbox", self.config.inbox_page_id, self.config.titles.inbox, "NOTION_INBOX_PAGE_ID")

    @property
    def briefing_parent_page_id(self) -> str:
        return self._resolve_page(
            "briefing_parent",
            self.config.briefing_parent_page_id,
            self.config.titles.briefing_parent,
            "NOTION_BRIEFING_PARENT_PAGE_ID",
        )

    def list_workspace(self) -> List[JSON]:
        """Pages et bases partagées avec l'intégration (espace Notion)."""
        found: List[JSON] = []
        for kind in ("page", "data_source"):
            found.extend(
                self._call(
                    f"relevé de l'espace ({kind})",
                    collect_paginated_api,
                    function=self._client.search,
                    query="",
                    filter={"property": "object", "value": kind},
                    sort={"direction": "descending", "timestamp": "last_edited_time"},
                )
            )
        return [obj for obj in found if not obj.get("in_trash") and not obj.get("archived")]

    def search_by_title(self, title: str, kind: Literal["page", "data_source"] = "page") -> List[JSON]:
        """Objets partagés avec l'intégration dont le titre correspond exactement (casse ignorée)."""
        results: List[JSON] = self._call(
            f"recherche « {title} »",
            collect_paginated_api,
            function=self._client.search,
            query=title,
            filter={"property": "object", "value": kind},
        )
        wanted = normalize_title(title)
        return [
            r for r in results
            if not r.get("in_trash") and not r.get("archived") and normalize_title(_object_title(r)) == wanted
        ]

    def _find_unique(self, titles: Sequence[str], kind: Literal["page", "data_source"], env_name: str) -> str:
        for title in titles:
            matches = self.search_by_title(title, kind)
            if len(matches) == 1:
                logger.info("« %s » trouvé automatiquement (%s).", title, matches[0]["id"])
                return matches[0]["id"]
            if len(matches) > 1:
                urls = ", ".join(m.get("url", m["id"]) for m in matches)
                raise NotionConfigError(
                    f"Plusieurs objets s'appellent « {title} » ({urls}). Renseignez {env_name} dans .env."
                )
        raise NotionConfigError(
            f"Aucune page intitulée {' ou '.join(repr(t) for t in titles)} n'est accessible à "
            f"l'intégration. Vérifiez son accès dans Notion ou renseignez {env_name} dans .env."
        )

    def _resolve_page(self, key: str, configured: Optional[str], titles: Sequence[str], env_name: str) -> str:
        if configured:
            return configured
        if key not in self._resolved_pages:
            self._resolved_pages[key] = self._find_unique(titles, "page", env_name)
        return self._resolved_pages[key]

    # -- Écriture du briefing ----------------------------------------------------

    def create_briefing_page(self, title: str, markdown: str) -> Optional[str]:
        """Crée une sous-page de « Briefings » ; renvoie son URL (None en dry-run).

        Une page existante de même titre (relance le même jour) est mise à la corbeille.
        """
        return self.replace_child_page(self.briefing_parent_page_id, title, markdown, label="Briefings")

    @property
    def assistant_root_page_id(self) -> str:
        """Page qui contient Règles, Inbox, Briefings… (« Assistant perso »)."""
        if "root" not in self._resolved_pages:
            page = self._call("lecture de la page Règles", self._client.pages.retrieve, page_id=self.rules_page_id)
            parent = page.get("parent", {})
            if parent.get("type") != "page_id":
                raise NotionConfigError("La page « Règles de l'assistant » doit être rangée dans une page parente.")
            self._resolved_pages["root"] = parent["page_id"]
        return self._resolved_pages["root"]

    def find_child_pages(self, parent_id: str, title: str) -> List[str]:
        children: List[JSON] = self._call(
            "lecture des sous-pages",
            collect_paginated_api,
            function=self._client.blocks.children.list,
            block_id=parent_id,
        )
        return [
            c["id"] for c in children
            if c.get("type") == "child_page"
            and normalize_title(c.get("child_page", {}).get("title", "")) == normalize_title(title)
        ]

    def ensure_child_page(self, parent_id: str, title: str, markdown: str) -> Optional[str]:
        """Crée la sous-page `title` si elle n'existe pas encore ; renvoie son ID (None si simulée)."""
        existing = self.find_child_pages(parent_id, title)
        if existing:
            return existing[0]
        if self.dry_run:
            self._record("create", f"Page/{parent_id}", {"title": title})
            return None
        page = self._create_page(parent_id, title, markdown_to_blocks(markdown))
        self._record("create", f"Page/{page['id']}", {"title": title})
        return page["id"]

    def replace_child_page(self, parent_id: str, title: str, markdown: str, *, label: str = "Page") -> Optional[str]:
        """Remplace (corbeille + création) la sous-page `title` ; renvoie son URL (None en dry-run)."""
        blocks = markdown_to_blocks(markdown)
        details = {"title": title, "blocks": len(blocks)}
        previous = self.find_child_pages(parent_id, title)
        if self.dry_run:
            for page_id in previous:
                self._record("trash", f"{label}/{page_id}", {"title": title})
            self._record("create", f"{label}/{parent_id}", details)
            return None
        for page_id in previous:
            self._call("remplacement de page", self._client.pages.update, page_id=page_id, in_trash=True)
            self._record("trash", f"{label}/{page_id}", {"title": title})
        page = self._create_page(parent_id, title, blocks)
        self._record("create", f"{label}/{page['id']}", details)
        return page.get("url")

    def replace_page_body(self, page_id: str, markdown: str) -> Optional[str]:
        """Réécrit le contenu d'une page existante, sans la mettre à la corbeille."""
        blocks = markdown_to_blocks(markdown)
        self._record("update", f"Briefings/{page_id}", {"blocks": len(blocks), "in_place": True})
        if self.dry_run:
            return None
        children: List[JSON] = self._call(
            "lecture du briefing",
            collect_paginated_api,
            function=self._client.blocks.children.list,
            block_id=page_id,
        )
        for child in children:
            if child.get("type") in {"child_page", "child_database"}:
                continue
            self.delete_block(child["id"], reason="mise à jour du briefing corrigé")
        for start in range(0, len(blocks), 100):
            self._call(
                "ajout de blocs",
                self._client.blocks.children.append,
                block_id=page_id,
                children=blocks[start : start + 100],
            )
        page = self._call("lecture de page", self._client.pages.retrieve, page_id=page_id)
        return page.get("url") or f"https://notion.example/{page_id}"

    def append_blocks(self, parent_id: str, markdown: str, *, after: Optional[str] = None, label: str = "Page") -> List[str]:
        """Ajoute des blocs (à la fin, ou juste après le bloc `after`) ; renvoie leurs ID ([] en dry-run)."""
        blocks = markdown_to_blocks(markdown)
        if not blocks:
            return []
        self._record("append", f"{label}/{parent_id}", {"blocks": len(blocks)})
        if self.dry_run:
            return []
        kwargs: JSON = {"block_id": parent_id, "children": blocks}
        if after:
            kwargs["after"] = after
        response = self._call("ajout de blocs", self._client.blocks.children.append, **kwargs)
        return [b["id"] for b in (response or {}).get("results", [])]

    def prepend_raw_blocks(
        self, page_id: str, blocks: List[JSON], *, label: str = "Page", below_intro: Optional[str] = None
    ) -> List[str]:
        """Insère des blocs Notion tout en haut de la page (ou juste sous le premier paragraphe s'il commence
        par `below_intro`) ; renvoie leurs ID ([] en dry-run)."""
        if not blocks:
            return []
        self._record("prepend", f"{label}/{page_id}", {"blocks": len(blocks)})
        if self.dry_run:
            return []
        after: Optional[str] = None
        if below_intro:
            first = (self._call(
                "lecture du haut de page", self._client.blocks.children.list, block_id=page_id, page_size=1
            ) or {}).get("results") or []
            if first and first[0].get("type") == "paragraph":
                text = "".join(
                    part.get("plain_text") or (part.get("text") or {}).get("content", "")
                    for part in first[0]["paragraph"].get("rich_text") or []
                )
                if text.startswith(below_intro):
                    after = first[0]["id"]
        return self._insert_after(page_id, blocks, after)

    def add_to_section(
        self, page_id: str, heading: str, blocks: List[JSON], *, label: str = "Page", below_intro: Optional[str] = None
    ) -> List[str]:
        """Complète la section `heading` (titre de niveau 2) de la page : les blocs s'ajoutent à sa fin, juste avant
        le séparateur ou le titre de niveau 2 suivant. Sans cette section, la crée en haut de la page (sous l'intro
        si elle commence par `below_intro`) : titre, blocs, séparateur. Renvoie les ID ajoutés ([] en dry-run)."""
        if not blocks:
            return []
        if self.dry_run:
            self._record("section", f"{label}/{page_id}", {"section": heading, "blocks": len(blocks)})
            return []
        top: List[JSON] = []
        start: Optional[int] = None
        cursor: Optional[str] = None
        while True:
            kwargs: JSON = {"block_id": page_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            response = self._call("lecture de la page", self._client.blocks.children.list, **kwargs) or {}
            top += response.get("results") or []
            if start is None:
                start = next((i for i, b in enumerate(top) if b.get("type") == "heading_2"
                              and _block_plain_text(b) == heading), None)
            end = None if start is None else next(
                (j for j in range(start + 1, len(top)) if top[j].get("type") in ("divider", "heading_2")), None)
            cursor = response.get("next_cursor") if response.get("has_more") else None
            if end is not None or not cursor or len(top) >= 1000:
                break
        if start is None:
            section = [
                {"object": "block", "type": "heading_2", "heading_2": {"rich_text": _rich_text(heading)}},
                *blocks,
                {"object": "block", "type": "divider", "divider": {}},
            ]
            return self.prepend_raw_blocks(page_id, section, label=label, below_intro=below_intro)
        self._record("append", f"{label}/{page_id}", {"section": heading, "blocks": len(blocks)})
        return self._insert_after(page_id, blocks, top[(end if end is not None else len(top)) - 1]["id"])

    def _insert_after(self, page_id: str, blocks: List[JSON], after: Optional[str]) -> List[str]:
        """Insère les blocs après le bloc `after` (en haut de la page si None), par paquets de 100."""
        ids: List[str] = []
        for start in range(0, len(blocks), 100):
            position: JSON = {"type": "after_block", "after_block": {"id": after}} if after else {"type": "start"}
            response = self._call(
                "ajout de blocs dans la page",
                self._client.blocks.children.append,
                block_id=page_id,
                children=blocks[start : start + 100],
                position=position,
            )
            new_ids = [b["id"] for b in (response or {}).get("results", [])][-len(blocks[start : start + 100]):]
            ids += new_ids
            after = new_ids[-1] if new_ids else after
        return ids

    def create_data_source_page(self, data_source_id: str, properties: JSON, *, label: str = "Base") -> Optional[str]:
        """Crée une page (une ligne) dans une source de données ; renvoie son URL (None en dry-run)."""
        self._record("create", f"{label}/{data_source_id}", {"properties": sorted(properties)})
        if self.dry_run:
            return None
        page = self._call(
            "création de page dans une base", self._client.pages.create,
            parent={"type": "data_source_id", "data_source_id": data_source_id}, properties=properties,
        )
        return (page or {}).get("url")

    def page_url(self, page_id: str) -> str:
        page = self._call("lecture de page", self._client.pages.retrieve, page_id=page_id)
        return page.get("url") or f"https://notion.example/{page_id.replace('-', '')}"

    def _create_page(self, parent_id: str, title: str, blocks: List[JSON]) -> JSON:
        page = self._call(
            "création de page",
            self._client.pages.create,
            parent={"type": "page_id", "page_id": parent_id},
            properties={"title": {"title": _rich_text(title)}},
            children=blocks[:100],
        )
        for i in range(100, len(blocks), 100):
            self._call(
                "ajout de blocs",
                self._client.blocks.children.append,
                block_id=page["id"],
                children=blocks[i : i + 100],
            )
        return page

    def _collect_blocks(self, block_id: str, *, depth: int, max_depth: int, out: List[PageBlock]) -> None:
        children: List[JSON] = self._call(
            "lecture des blocs",
            collect_paginated_api,
            function=self._client.blocks.children.list,
            block_id=block_id,
        )
        for raw in children:
            block_type = raw.get("type", "unsupported")
            payload = raw.get(block_type, {}) or {}
            out.append(
                PageBlock(
                    id=raw["id"],
                    type=block_type,
                    text=_block_text(block_type, payload),
                    depth=depth,
                    checked=payload.get("checked") if block_type == "to_do" else None,
                )
            )
            # Les sous-pages et sous-bases sont des objets distincts : on ne les déroule pas.
            if raw.get("has_children") and block_type not in {"child_page", "child_database"}:
                if depth + 1 <= max_depth:
                    self._collect_blocks(raw["id"], depth=depth + 1, max_depth=max_depth, out=out)
                else:
                    logger.warning("Profondeur max atteinte, bloc %s non déroulé.", raw["id"])

    # -- Schéma de la base Calendrier ------------------------------------------

    def _calendar_data_source(self) -> str:
        if self._data_source_id:
            return self._data_source_id
        database_id = self.config.calendar_database_id
        if not database_id:
            self._data_source_id = self._find_unique(
                self.config.titles.calendar, "data_source", "NOTION_CALENDAR_DATABASE_ID"
            )
            return self._data_source_id
        try:
            database = self._call("lecture de la base Calendrier", self._client.databases.retrieve, database_id=database_id)
        except NotionAPIError as exc:
            if exc.code != APIErrorCode.ObjectNotFound.value:
                raise
            # L'ID fourni est peut-être déjà celui d'une data source.
            self._call("lecture de la data source Calendrier", self._client.data_sources.retrieve, data_source_id=database_id)
            self._data_source_id = database_id
            return database_id
        sources: List[JSON] = database.get("data_sources") or []
        if not sources:
            raise NotionConfigError("La base Calendrier ne contient aucune data source.")
        if len(sources) > 1:
            logger.warning(
                "La base Calendrier contient %d data sources, utilisation de « %s ». "
                "Définissez NOTION_CALENDAR_DATA_SOURCE_ID pour en choisir une autre.",
                len(sources),
                sources[0].get("name"),
            )
        self._data_source_id = sources[0]["id"]
        return self._data_source_id

    # -- Objectifs de la semaine (lecture seule) -------------------------------------

    def get_objectives(self, *, closed_since: Optional[datetime] = None, limit: int = 100) -> List[Objective]:
        """Objectifs ouverts, plus ceux clos (Fait / Pas fait) modifiés depuis `closed_since`."""
        source_id = self.config.objectives_data_source_id
        if not source_id:
            source_id = self._resolved_pages.get("objectives") or self._find_unique(
                self.config.titles.objectives, "data_source", "NOTION_OBJECTIVES_DATA_SOURCE_ID"
            )
            self._resolved_pages["objectives"] = source_id
        response: JSON = self._call(
            "lecture des Objectifs de la semaine",
            self._client.data_sources.query,
            data_source_id=source_id,
            sorts=[{"timestamp": "last_edited_time", "direction": "descending"}],
            page_size=min(100, limit),
        )
        objectives: List[Objective] = []
        for page in response.get("results", []):
            if page.get("in_trash") or page.get("archived"):
                continue
            objective = self._parse_objective(page)
            if not objective.title.strip():
                continue
            if objective.is_done and (
                closed_since is None or objective.last_edited is None or objective.last_edited < closed_since
            ):
                continue
            objectives.append(objective)
        return objectives

    def _parse_objective(self, page: JSON) -> Objective:
        props: Dict[str, JSON] = page.get("properties", {})

        def first(kinds: Sequence[str], names: Sequence[str]) -> Optional[JSON]:
            return next((props[n] for n in names if n in props and props[n].get("type") in kinds), None)

        due = (first(("date",), ("Échéance", "Echéance", "Date")) or {}).get("date") or {}
        edited = page.get("last_edited_time")
        return Objective(
            id=page["id"],
            title=_page_title(page),
            status=_property_text(first(("select", "status"), ("Statut", "Status"))),
            type=_property_text(first(("select", "multi_select"), ("Type",))),
            due=self._parse_notion_date(due.get("start")),
            result=_property_text(first(("rich_text",), ("Résultat", "Resultat"))),
            url=page.get("url"),
            last_edited=datetime.fromisoformat(edited.replace("Z", "+00:00")).astimezone(self.tz) if edited else None,
        )

    def _calendar_schema(self) -> Dict[str, JSON]:
        if self._schema is not None:
            return self._schema
        source = self._call(
            "lecture du schéma Calendrier",
            self._client.data_sources.retrieve,
            data_source_id=self._calendar_data_source(),
        )
        schema: Dict[str, JSON] = source.get("properties", {})
        title_prop = self.props.title
        if schema.get(title_prop, {}).get("type") != "title":
            fallback = next((name for name, p in schema.items() if p.get("type") == "title"), None)
            if fallback is None:
                raise NotionConfigError("Aucune propriété de type titre dans la base Calendrier.")
            logger.warning("Propriété titre « %s » absente, utilisation de « %s ».", title_prop, fallback)
            title_prop = fallback
        missing = [
            name
            for name in (self.props.date, self.props.type, self.props.status, self.props.linked_to, self.props.notes)
            if name not in schema
        ]
        if missing:
            logger.warning(
                "Propriétés absentes de la base Calendrier : %s (disponibles : %s).",
                ", ".join(missing),
                ", ".join(schema),
            )
        self._schema = schema
        self._title_prop = title_prop
        return schema

    def _prop_type(self, name: str) -> Optional[str]:
        prop = self._calendar_schema().get(name)
        return prop.get("type") if prop else None

    @property
    def _title_name(self) -> str:
        self._calendar_schema()
        assert self._title_prop is not None
        return self._title_prop

    # -- Lecture du Calendrier -------------------------------------------------

    def query_calendar(
        self,
        start: Optional[DateLike] = None,
        end: Optional[DateLike] = None,
        *,
        statuses: Optional[Sequence[Union[EntryStatus, str]]] = None,
        types: Optional[Sequence[Union[EntryType, str]]] = None,
        linked_to: Optional[str] = None,
        title: Optional[str] = None,
        exclude_statuses: Optional[Sequence[Union[EntryStatus, str]]] = None,
        limit: Optional[int] = None,
    ) -> List[CalendarEntry]:
        """Interroge la base Calendrier, triée par date croissante.

        `start` est inclusif et `end` exclusif ; une `date` vaut minuit local.
        Le filtre de dates est élargi d'un jour côté Notion puis appliqué
        précisément ici, pour éviter les décalages de fuseau horaire.
        """
        start_dt = self._to_local_datetime(start) if start is not None else None
        end_dt = self._to_local_datetime(end) if end is not None else None
        if start_dt and end_dt and end_dt <= start_dt:
            raise ValueError("`end` doit être postérieur à `start`.")

        conditions: List[JSON] = []
        if start_dt is not None:
            conditions.append(
                {"property": self.props.date, "date": {"on_or_after": (start_dt.date() - timedelta(days=1)).isoformat()}}
            )
        if end_dt is not None:
            conditions.append(
                {"property": self.props.date, "date": {"before": (end_dt.date() + timedelta(days=1)).isoformat()}}
            )
        if statuses:
            conditions.append(self._any_of(self.props.status, statuses))
        if exclude_statuses:
            kind = self._choice_kind(self.props.status)
            conditions.extend(
                {"property": self.props.status, kind: {"does_not_equal": _value(s)}} for s in exclude_statuses
            )
        if types:
            conditions.append(self._any_of(self.props.type, types))
        if linked_to:
            conditions.append(self._text_filter(self.props.linked_to, linked_to, "contains"))
        if title:
            conditions.append({"property": self._title_name, "title": {"equals": title}})

        body: JSON = {"sorts": [{"property": self.props.date, "direction": "ascending"}]}
        if len(conditions) == 1:
            body["filter"] = conditions[0]
        elif conditions:
            body["filter"] = {"and": conditions}

        pages: List[JSON] = self._call(
            "requête Calendrier",
            collect_paginated_api,
            function=self._client.data_sources.query,
            data_source_id=self._calendar_data_source(),
            **body,
        )
        entries = [self._parse_entry(p) for p in pages if p.get("object") == "page"]
        if start_dt is not None or end_dt is not None:
            entries = [e for e in entries if self._within(e, start_dt, end_dt)]
        return entries[:limit] if limit is not None else entries

    def get_entries_for_day(
        self,
        day: Optional[date] = None,
        *,
        statuses: Optional[Sequence[Union[EntryStatus, str]]] = None,
        types: Optional[Sequence[Union[EntryType, str]]] = None,
    ) -> List[CalendarEntry]:
        """Entrées d'une journée (aujourd'hui par défaut)."""
        day = day or datetime.now(self.tz).date()
        return self.query_calendar(day, day + timedelta(days=1), statuses=statuses, types=types)

    def get_open_entries(self, *, until: Optional[DateLike] = None) -> List[CalendarEntry]:
        """Entrées non terminées (« À faire » ou « Reporté »), éventuellement jusqu'à `until`."""
        return self.query_calendar(end=until, exclude_statuses=[EntryStatus.FAIT])

    def get_entry(self, page_id: str) -> CalendarEntry:
        page = self._call("lecture d'entrée Calendrier", self._client.pages.retrieve, page_id=page_id)
        return self._parse_entry(page)

    def find_open_entry(self, title: str, *, linked_to: Optional[str] = None) -> Optional[CalendarEntry]:
        """Entrée non terminée portant exactement ce titre (et liée à `linked_to` si fourni)."""
        matches = self.query_calendar(title=title, linked_to=linked_to, exclude_statuses=[EntryStatus.FAIT])
        if len(matches) > 1:
            logger.warning("%d entrées ouvertes « %s », utilisation de la plus récente.", len(matches), title)
            matches.sort(key=lambda e: e.last_edited or datetime.min.replace(tzinfo=self.tz), reverse=True)
        return matches[0] if matches else None

    # -- Écriture dans le Calendrier ----------------------------------------------

    def create_calendar_entry(
        self,
        title: str,
        *,
        when: Optional[DateLike] = None,
        end: Optional[DateLike] = None,
        entry_type: Optional[Union[EntryType, str]] = None,
        status: Union[EntryStatus, str] = EntryStatus.A_FAIRE,
        linked_to: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> CalendarEntry:
        if not title.strip():
            raise ValueError("Le titre est obligatoire.")
        properties = self._build_properties(
            title=title, when=when, end=end, entry_type=entry_type, status=status, linked_to=linked_to, notes=notes
        )
        details = {"title": title, "date": self._iso(when), "type": _value(entry_type), "status": _value(status)}
        if self.dry_run:
            self._record("create", "Calendrier", details)
            return CalendarEntry(
                id=f"dry-run-{uuid.uuid4()}",
                title=title,
                start=when,
                end=end,
                type=_value(entry_type),
                status=_value(status),
                linked_to=linked_to,
                notes=notes,
            )
        page = self._call(
            "création d'entrée Calendrier",
            self._client.pages.create,
            parent={"type": "data_source_id", "data_source_id": self._calendar_data_source()},
            properties=properties,
        )
        entry = self._parse_entry(page)
        self._record("create", f"Calendrier/{entry.id}", details)
        return entry

    def update_calendar_entry(
        self,
        page_id: str,
        *,
        title: Optional[str] = None,
        when: Optional[DateLike] = None,
        end: Optional[DateLike] = None,
        entry_type: Optional[Union[EntryType, str]] = None,
        status: Optional[Union[EntryStatus, str]] = None,
        linked_to: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> CalendarEntry:
        """Met à jour uniquement les champs fournis (les `None` sont ignorés)."""
        properties = self._build_properties(
            title=title, when=when, end=end, entry_type=entry_type, status=status, linked_to=linked_to, notes=notes
        )
        if not properties:
            raise ValueError("Aucun champ à mettre à jour.")
        details = {k: v for k, v in {
            "title": title, "date": self._iso(when), "type": _value(entry_type),
            "status": _value(status), "linked_to": linked_to, "notes": notes,
        }.items() if v is not None}
        if self.dry_run:
            current = self.get_entry(page_id)
            self._record("update", f"Calendrier/{page_id}", details)
            return replace(
                current,
                title=title or current.title,
                start=when if when is not None else current.start,
                end=end if end is not None else current.end,
                type=_value(entry_type) or current.type,
                status=_value(status) or current.status,
                linked_to=linked_to if linked_to is not None else current.linked_to,
                notes=notes if notes is not None else current.notes,
            )
        page = self._call(
            "mise à jour d'entrée Calendrier",
            self._client.pages.update,
            page_id=page_id,
            properties=properties,
        )
        self._record("update", f"Calendrier/{page_id}", details)
        return self._parse_entry(page)

    def upsert_calendar_entry(
        self,
        title: str,
        *,
        when: Optional[DateLike] = None,
        end: Optional[DateLike] = None,
        entry_type: Optional[Union[EntryType, str]] = None,
        status: Optional[Union[EntryStatus, str]] = None,
        linked_to: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> UpsertResult:
        """Met à jour l'entrée ouverte de même titre (et même « Lié à »), sinon la crée.

        À la création, `status` vaut « À faire » par défaut ; à la mise à jour,
        un `status` à None conserve le statut existant.
        """
        fields: Dict[str, Any] = dict(when=when, end=end, entry_type=entry_type, linked_to=linked_to, notes=notes)
        existing = self.find_open_entry(title, linked_to=linked_to)
        if existing is None:
            entry = self.create_calendar_entry(title, status=status or EntryStatus.A_FAIRE, **fields)
            return UpsertResult("created", entry, self.dry_run)
        entry = self.update_calendar_entry(existing.id, status=status, **fields)
        return UpsertResult("updated", entry, self.dry_run)

    # -- Construction / lecture des propriétés -----------------------------------

    def _build_properties(
        self,
        *,
        title: Optional[str],
        when: Optional[DateLike],
        end: Optional[DateLike],
        entry_type: Optional[Union[EntryType, str]],
        status: Optional[Union[EntryStatus, str]],
        linked_to: Optional[str],
        notes: Optional[str],
    ) -> JSON:
        props: JSON = {}
        if title is not None:
            props[self._title_name] = {"title": _rich_text(title)}
        if when is not None:
            date_value: JSON = {"start": self._to_notion_date(when)}
            if end is not None:
                date_value["end"] = self._to_notion_date(end)
            props[self.props.date] = {"date": date_value}
        if entry_type is not None:
            props[self.props.type] = self._choice_value(self.props.type, entry_type)
        if status is not None:
            props[self.props.status] = self._choice_value(self.props.status, status)
        if linked_to is not None:
            linked = self._linked_to_value(linked_to)
            if linked is not None:
                props[self.props.linked_to] = linked
        if notes is not None:
            props[self.props.notes] = {"rich_text": _rich_text(notes)}
        return props

    def _choice_kind(self, name: str) -> str:
        kind = self._prop_type(name) or "select"
        if kind not in {"select", "status", "multi_select"}:
            raise NotionConfigError(f"La propriété « {name} » est de type {kind}, attendu select ou status.")
        return kind

    def _choice_value(self, name: str, value: Union[Enum, str]) -> JSON:
        kind = self._choice_kind(name)
        if kind == "multi_select":
            return {"multi_select": [{"name": _value(value)}]}
        return {kind: {"name": _value(value)}}

    def _any_of(self, name: str, values: Iterable[Union[Enum, str]]) -> JSON:
        kind = self._choice_kind(name)
        op = "contains" if kind == "multi_select" else "equals"
        conditions = [{"property": name, kind: {op: _value(v)}} for v in values]
        return conditions[0] if len(conditions) == 1 else {"or": conditions}

    def _text_filter(self, name: str, value: str, op: str) -> JSON:
        kind = self._prop_type(name) or "rich_text"
        if kind == "relation":
            related_id = _normalize_id(value)
            return {"property": name, "relation": {"contains": related_id}}
        return {"property": name, kind: {op: value}}

    def _linked_to_value(self, value: str) -> Optional[JSON]:
        kind = self._prop_type(self.props.linked_to) or "rich_text"
        if kind == "relation":
            ids = [extract_notion_id(v.strip()) for v in value.split(",")]
            if not all(ids):
                logger.warning(
                    "« %s » est une relation : fournir des IDs de pages, valeur « %s » ignorée.",
                    self.props.linked_to,
                    value,
                )
                return None
            return {"relation": [{"id": i} for i in ids]}
        return {"rich_text": _rich_text(value)}

    def _parse_entry(self, page: JSON) -> CalendarEntry:
        props: JSON = page.get("properties", {})
        title_prop = next((p for p in props.values() if p.get("type") == "title"), {})
        date_prop = (props.get(self.props.date) or {}).get("date") or {}
        last_edited = page.get("last_edited_time")
        return CalendarEntry(
            id=page["id"],
            title=_plain_text(title_prop.get("title", [])),
            start=self._parse_notion_date(date_prop.get("start")),
            end=self._parse_notion_date(date_prop.get("end")),
            type=_property_text(props.get(self.props.type)),
            status=_property_text(props.get(self.props.status)),
            linked_to=_property_text(props.get(self.props.linked_to)),
            notes=_property_text(props.get(self.props.notes)),
            url=page.get("url"),
            last_edited=datetime.fromisoformat(last_edited) if last_edited else None,
        )

    # -- Dates ------------------------------------------------------------------

    def _to_local_datetime(self, value: DateLike) -> datetime:
        if isinstance(value, datetime):
            return value.replace(tzinfo=self.tz) if value.tzinfo is None else value.astimezone(self.tz)
        return datetime.combine(value, time.min, tzinfo=self.tz)

    def _to_notion_date(self, value: DateLike) -> str:
        if isinstance(value, datetime):
            return self._to_local_datetime(value).isoformat()
        return value.isoformat()

    def _iso(self, value: Optional[DateLike]) -> Optional[str]:
        return self._to_notion_date(value) if value is not None else None

    def _parse_notion_date(self, raw: Optional[str]) -> Optional[DateLike]:
        if not raw:
            return None
        if "T" not in raw:
            return date.fromisoformat(raw)
        return self._to_local_datetime(datetime.fromisoformat(raw))

    def _within(self, entry: CalendarEntry, start: Optional[datetime], end: Optional[datetime]) -> bool:
        if entry.start is None:
            return False
        if isinstance(entry.start, datetime):
            moment = entry.start
            return (start is None or moment >= start) and (end is None or moment < end)
        day = entry.start
        if start is not None and day < start.date():
            return False
        if end is not None:
            last_day = end.date() - timedelta(days=1) if end.time() == time.min else end.date()
            return day <= last_day
        return True

    # -- Divers -------------------------------------------------------------------

    @staticmethod
    def _require(value: Optional[str], env_name: str) -> str:
        if not value:
            raise NotionConfigError(f"{env_name} est absent (voir .env.example).")
        return value


# ---------------------------------------------------------------------------
# Helpers de conversion
# ---------------------------------------------------------------------------


def _value(value: Optional[Union[Enum, str]]) -> Optional[str]:
    if value is None:
        return None
    return value.value if isinstance(value, Enum) else str(value)


def _rich_text(text: str) -> List[JSON]:
    chunks = [text[i : i + RICH_TEXT_CHUNK] for i in range(0, len(text), RICH_TEXT_CHUNK)] or [""]
    return [{"type": "text", "text": {"content": chunk}} for chunk in chunks]


def _block_plain_text(block: JSON) -> str:
    """Texte d'un bloc (titre, paragraphe…), qu'il vienne de l'API (plain_text) ou d'un bloc à envoyer (text)."""
    payload = block.get(block.get("type") or "") or {}
    return "".join(
        part.get("plain_text") or (part.get("text") or {}).get("content", "") for part in payload.get("rich_text") or []
    ).strip()


def _plain_text(rich_text: Sequence[JSON]) -> str:
    return "".join(part.get("plain_text", "") for part in rich_text or [])


def _property_text(prop: Optional[JSON]) -> Optional[str]:
    if not prop:
        return None
    kind = prop.get("type")
    value = prop.get(kind) if kind else None
    if value is None:
        return None
    if kind in {"title", "rich_text"}:
        return _plain_text(value) or None
    if kind in {"select", "status"}:
        return value.get("name")
    if kind == "multi_select":
        return ", ".join(v.get("name", "") for v in value) or None
    if kind == "relation":
        return ", ".join(v.get("id", "") for v in value) or None
    if kind in {"number", "checkbox", "url", "email", "phone_number"}:
        return str(value)
    return None


def _page_title(page: JSON) -> str:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return _plain_text(prop.get("title", []))
    return ""


def _object_title(obj: JSON) -> str:
    if obj.get("object") == "page":
        return _page_title(obj)
    return _plain_text(obj.get("title", []))


def normalize_title(title: str) -> str:
    text = unicodedata.normalize("NFC", title).replace("\u2019", "'")
    return " ".join(text.split()).casefold()


_INLINE = re.compile(r"\*\*(?P<bold>.+?)\*\*|\[(?P<label>[^\]]+)\]\((?P<url>https?://[^)\s]+)\)")


def _inline_rich_text(text: str) -> List[JSON]:
    parts: List[JSON] = []
    pos = 0
    for match in _INLINE.finditer(text):
        if match.start() > pos:
            parts.extend(_rich_text(text[pos : match.start()]))
        for chunk in _rich_text(match["bold"] or match["label"]):
            if match["bold"]:
                chunk["annotations"] = {"bold": True}
            else:
                chunk["text"]["link"] = {"url": match["url"]}
            parts.append(chunk)
        pos = match.end()
    if pos < len(text) or not parts:
        parts.extend(_rich_text(text[pos:]))
    return parts


_MD_PREFIXES: Sequence[tuple[str, str]] = (
    ("### ", "heading_3"),
    ("## ", "heading_2"),
    ("# ", "heading_1"),
    ("- [ ] ", "to_do"),
    ("- [x] ", "to_do_checked"),
    ("- ", "bulleted_list_item"),
    ("* ", "bulleted_list_item"),
    ("> ", "quote"),
)
_NUMBERED = re.compile(r"^\d+[.)] ")


def markdown_to_text(markdown: str) -> str:
    """Texte que `PageContent.to_text` rendrait après écriture de ce Markdown."""
    lines: List[str] = []
    for block in markdown_to_blocks(markdown):
        kind = block["type"]
        payload = block.get(kind, {})
        text = _block_text(kind, payload)
        checked = payload.get("checked") if kind == "to_do" else None
        line = _format_block_line(PageBlock("local", kind, text, checked=checked))
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def markdown_to_blocks(markdown: str) -> List[JSON]:
    """Convertit un Markdown simple (titres, listes, cases, citations, gras) en blocs Notion."""
    blocks: List[JSON] = []
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line in {"---", "***"}:
            blocks.append({"object": "block", "type": "divider", "divider": {}})
            continue
        block_type, text = "paragraph", line
        for prefix, kind in _MD_PREFIXES:
            if line.startswith(prefix):
                block_type, text = kind, line[len(prefix) :]
                break
        else:
            if _NUMBERED.match(line):
                block_type, text = "numbered_list_item", _NUMBERED.sub("", line, count=1)
        payload: JSON = {"rich_text": _inline_rich_text(text)}
        if block_type.startswith("to_do"):
            payload["checked"] = block_type == "to_do_checked"
            block_type = "to_do"
        blocks.append({"object": "block", "type": block_type, block_type: payload})
    return blocks


def _block_text(block_type: str, payload: JSON) -> str:
    if "rich_text" in payload:
        return _plain_text(payload["rich_text"])
    if block_type == "child_page":
        return payload.get("title", "")
    if block_type == "child_database":
        return payload.get("title", "")
    if block_type in {"bookmark", "embed", "link_preview"}:
        return payload.get("url", "")
    if block_type == "equation":
        return payload.get("expression", "")
    return ""


def _format_block_line(block: PageBlock) -> Optional[str]:
    indent = "  " * block.depth
    text = block.text
    kind = block.type
    if kind.startswith("heading_"):
        return f"{indent}{'#' * int(kind[-1])} {text}"
    if kind == "bulleted_list_item":
        return f"{indent}- {text}"
    if kind == "numbered_list_item":
        return f"{indent}1. {text}"
    if kind == "to_do":
        return f"{indent}- [{'x' if block.checked else ' '}] {text}"
    if kind == "quote":
        return f"{indent}> {text}"
    if kind == "code":
        return f"{indent}```\n{text}\n{indent}```"
    if kind == "divider":
        return f"{indent}---"
    if kind == "child_page":
        return f"{indent}[Sous-page] {text}"
    if kind == "child_database":
        return f"{indent}[Base] {text}"
    if not text:
        return "" if kind == "paragraph" else None
    return f"{indent}{text}"


# ---------------------------------------------------------------------------
# Test manuel
# ---------------------------------------------------------------------------


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Test du client Notion de willem-assistant.")
    parser.add_argument("--day", type=date.fromisoformat, help="Jour à lister (YYYY-MM-DD), défaut : aujourd'hui.")
    parser.add_argument("--status", action="append", help="Filtre de statut (répétable), ex. « À faire ».")
    parser.add_argument("--skip-pages", action="store_true", help="Ne pas lire les pages Règles et Inbox.")
    parser.add_argument(
        "--demo-upsert",
        action="store_true",
        help="Crée ou met à jour la relance d’Alex Doe (Example Co) pour demain 10h.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Simule les écritures (force DRY_RUN=true).")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def _print_page(label: str, content: PageContent) -> None:
    print(f"\n=== {label} : {content.title or content.page_id} ===")
    print(f"{len(content.blocks)} blocs, {len(content.items)} éléments de premier niveau")
    print(content.to_text() or "(page vide)")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    )
    try:
        config = NotionConfig.from_env(dry_run=True if args.dry_run else None)
        notion = WillemNotionClient(config)
        print(f"Mode : {'DRY-RUN' if notion.dry_run else 'ÉCRITURE RÉELLE'} — fuseau {config.timezone}")

        if not args.skip_pages:
            _print_page("Règles de l'assistant", notion.read_rules())
            _print_page("Inbox", notion.read_inbox())

        day = args.day or datetime.now(config.timezone).date()
        entries = notion.get_entries_for_day(day, statuses=args.status)
        print(f"\n=== Calendrier du {day.isoformat()} ({len(entries)} entrées) ===")
        for entry in entries:
            print(f"- {entry.summary()}")

        if args.demo_upsert:
            tomorrow = datetime.now(config.timezone).date() + timedelta(days=1)
            result = notion.upsert_calendar_entry(
                "Relance Alex Doe",
                when=datetime.combine(tomorrow, time(10, 0)),
                entry_type=EntryType.EMAIL,
                linked_to="Alex Doe / Example Co",
                notes="Relancer Alex Doe (Example Co) — préparer un brouillon Gmail, ne pas envoyer.",
            )
            print(f"\n=== Upsert ({result.action}{', simulé' if result.dry_run else ''}) ===")
            print(f"- {result.entry.summary()}")

        if notion.journal:
            print("\n=== Journal d'actions ===")
            for record in notion.journal:
                print(f"- {record}")
        return 0
    except NotionConfigError as exc:
        logger.error("Configuration : %s", exc)
        return 1
    except NotionAPIError as exc:
        logger.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
