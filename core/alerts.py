"""Alertes d'échec : une page dans la base Notion « Alertes », attribuée à Alex (propriété « Pour »).

Propriétés : « Alerte » = « <routine> ÉCHEC : <raison courte> », « Routine » = willem-assistant,
« Raison », « Quoi faire », « Pour » = Alex. (Les mentions en commentaire ne notifient pas : d'où la base.)
Au plus une alerte par cause et par jour (état : `state/alerts-sent.json`). Si Notion ne répond pas,
une notification macOS prend le relais, et l'alerte sera retentée au prochain échec de même cause.
En dry-run, rien n'est envoyé : l'alerte est seulement écrite dans les logs.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from core import notify, settings, state

logger = logging.getLogger("willem.alerts")

SOURCE = "willem-assistant"  # option du select « Routine »
SHORT_REASON = 90  # caractères de la raison repris dans le titre
SENT_FILE = "alerts-sent.json"


def alerts_database_id() -> str:
    return os.getenv("ALERTS_DATABASE_ID", "").strip()


def alerts_data_source_id() -> str:
    return os.getenv("ALERTS_DATA_SOURCE_ID", "").strip()


def alerts_user_id() -> str:
    return os.getenv("ALERTS_USER_ID", "").strip()


KEEP_DAYS = 14
REASON_LIMIT = 400
LOGS = "logs/assistant.log"

ROUTINE_NAMES = {
    "morning": "Briefing du matin",
    "evening": "Triage du soir",
}


@dataclass(frozen=True)
class Alert:
    cause: str  # clé de déduplication (une par cause et par jour)
    reason: str
    action: str


_context: Dict[str, Any] = {"routine": "willem-assistant", "dry_run": False}


def start(routine: str, *, dry_run: bool) -> None:
    """À appeler au lancement d'une routine : son nom figure dans les alertes."""
    _context.update(routine=ROUTINE_NAMES.get(routine, routine), dry_run=dry_run)


def routine() -> str:
    return _context["routine"]


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return (text.splitlines()[0] if text else type(exc).__name__)[:REASON_LIMIT]


def classify(exc: BaseException, step: str = "") -> Alert:
    """Cause, raison lisible et action à mener pour une exception."""
    from core.ai_engine import AIEngineError, DailyBudgetReached
    from core.google_auth import GoogleAuthError
    from core.microsoft_auth import MicrosoftAuthError
    from core.notion_client import NotionAssistantError

    message = _first_line(exc)
    if isinstance(exc, DailyBudgetReached):
        return Alert("anthropic-budget", message, "attendre demain, ou relever DAILY_BUDGET_USD dans core/usage.py")
    if isinstance(exc, AIEngineError) and re.search(r"credit balance|crédit", message, re.I):
        return Alert("anthropic-credits", "crédits Anthropic épuisés",
                     "recharger les crédits sur console.anthropic.com (Plans & Billing)")
    if isinstance(exc, AIEngineError):
        return Alert("anthropic-error", message, f"vérifier ANTHROPIC_API_KEY et l'état de l'API ; détails dans {LOGS}")
    if isinstance(exc, (GoogleAuthError, MicrosoftAuthError)):
        found = re.match(r"\[([^\]]+)\]", message)
        label = found.group(1) if found else "<compte>"
        kind = "Google" if isinstance(exc, GoogleAuthError) else "Microsoft"
        return Alert(f"auth:{label}", f"jeton {kind} expiré ou révoqué ({label})", f"lancer python main.py --auth {label}")
    if type(exc).__name__ == "ProjectCoffreError":
        return Alert("project-coffre", f"coffre Project illisible : {message}",
                     "vérifier `gh auth status` et le réseau, puis relancer la routine")
    if isinstance(exc, NotionAssistantError):
        return Alert("notion", message, f"vérifier NOTION_TOKEN et les droits de l'intégration ; détails dans {LOGS}")
    where = f"{step} : " if step else ""
    return Alert(f"crash:{routine()}:{type(exc).__name__}", f"{where}{type(exc).__name__} : {message}",
                 f"voir {LOGS}")


# ---------------------------------------------------------------------------
# Envoi
# ---------------------------------------------------------------------------


def short_reason(reason: str) -> str:
    reason = " ".join(reason.split())
    return reason if len(reason) <= SHORT_REASON else reason[: SHORT_REASON - 1].rstrip() + "…"


def title(alert: Alert, routine_name: Optional[str] = None) -> str:
    return f"{routine_name or routine()} ÉCHEC : {short_reason(alert.reason)}"


def _text(content: str) -> List[Dict[str, Any]]:
    return [{"type": "text", "text": {"content": content[:1900]}}]


def properties(alert: Alert, routine_name: Optional[str] = None) -> Dict[str, Any]:
    """Les propriétés de la page créée dans la base « Alertes »."""
    return {
        "Alerte": {"title": _text(title(alert, routine_name))},
        "Routine": {"select": {"name": SOURCE}},
        "Raison": {"rich_text": _text(alert.reason)},
        "Quoi faire": {"rich_text": _text(alert.action)},
        "Pour": {"people": [{"object": "user", "id": alerts_user_id()}]},
    }


def _post_with_notion(props: Dict[str, Any]) -> None:
    from core.notion_client import NotionConfig, WillemNotionClient

    data_source = alerts_data_source_id()
    if not data_source:
        raise RuntimeError("ALERTS_DATA_SOURCE_ID absent (voir .env.example)")
    client = WillemNotionClient(NotionConfig.from_env(dry_run=False))
    client.create_data_source_page(data_source, props, label="Alertes")


# Remplaçables dans les tests.
poster: Callable[[Dict[str, Any]], None] = _post_with_notion
notifier: Callable[[str, str], Any] = notify.mac_notification


def _today() -> date:
    return datetime.now(settings.timezone()).date()


def already_sent(cause: str, day: Optional[date] = None) -> bool:
    return cause in state.load_json(SENT_FILE).get((day or _today()).isoformat(), {})


def _mark_sent(cause: str, day: date) -> None:
    sent = state.load_json(SENT_FILE)
    cutoff = (day - timedelta(days=KEEP_DAYS)).isoformat()
    sent = {d: causes for d, causes in sent.items() if d >= cutoff}
    sent.setdefault(day.isoformat(), {})[cause] = datetime.now(settings.timezone()).isoformat()
    state.save_json(SENT_FILE, sent)


def post(alert: Alert, *, routine_name: Optional[str] = None, notify_if_notion_fails: bool = True,
         dedupe: bool = True) -> str:
    """Poste l'alerte (une fois par cause et par jour). Renvoie « envoyée », « déjà envoyée »,
    « dry-run » ou « notification » (Notion injoignable). Ne lève jamais d'exception."""
    name = routine_name or routine()
    logger.error("ALERTE %s ÉCHEC : %s — %s", name, alert.reason, alert.action)
    if _context["dry_run"]:
        return "dry-run"
    day = _today()
    try:
        if dedupe and already_sent(alert.cause, day):
            return "déjà envoyée"
        poster(properties(alert, name))
        if dedupe:
            _mark_sent(alert.cause, day)
        return "envoyée"
    except Exception as exc:  # Notion injoignable, jeton absent, état illisible…
        logger.warning("Alerte non postée sur Notion (%s) : notification macOS.", _first_line(exc))
        if notify_if_notion_fails:
            notifier(f"willem-assistant – {name}", f"ÉCHEC : {alert.reason} — {alert.action}")
        return "notification"


def report(exc: BaseException, *, step: str = "", notify_if_notion_fails: bool = True) -> str:
    """Classe l'exception et envoie l'alerte correspondante."""
    try:
        alert = classify(exc, step)
    except Exception:  # la classification ne doit jamais masquer l'échec d'origine
        alert = Alert(f"crash:{routine()}:{type(exc).__name__}", _first_line(exc), f"voir {LOGS}")
    return post(alert, notify_if_notion_fails=notify_if_notion_fails)
