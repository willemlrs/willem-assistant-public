"""Outils partagés par les routines."""

from __future__ import annotations

import logging
from typing import Callable, List, Optional, TypeVar

from core import alerts
from core.accounts import AccountConfigError
from core.ai_engine import AIEngineError
from core.models import ProviderError
from core.notion_client import NotionAssistantError

logger = logging.getLogger("willem.workflows")

T = TypeVar("T")


def attempt(label: str, fn: Callable[[], T], warnings: List[str]) -> Optional[T]:
    """Exécute `fn` ; en cas d'échec, consigne l'erreur dans `warnings` et renvoie None."""
    try:
        return fn()
    except (NotionAssistantError, ProviderError, AccountConfigError, AIEngineError) as exc:
        logger.error("%s : %s", label, exc)
        message = str(exc)
        alerts.report(exc, step=label)
    except Exception as exc:
        logger.exception("%s : erreur inattendue", label)
        message = f"{type(exc).__name__} : {exc}"
        alerts.report(exc, step=label)
    first_line = message.splitlines()[0] if message else "erreur inconnue"
    warnings.append(f"{label} indisponible — {first_line}")
    return None
