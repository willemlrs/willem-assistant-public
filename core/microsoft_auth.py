"""Authentification Microsoft (Outlook / Microsoft 365) via MSAL, un cache par compte.

Connexion d'un compte (ouvre le navigateur, une seule fois) :
    python main.py --auth <label>

L'application Azure doit déclarer `http://localhost` comme URI de redirection
de type « Applications mobiles et de bureau ».
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

import msal
import requests

from core.accounts import Account
from core.models import ProviderError

logger = logging.getLogger("willem.microsoft")

# Mail.Send n'est volontairement pas demandé : l'envoi est impossible avec ce jeton.
SCOPES: List[str] = ["Mail.ReadWrite", "Calendars.Read", "User.Read"]


HTTP_TIMEOUT = 30  # secondes


class _TimeoutSession(requests.Session):
    """Session HTTP qui impose un délai maximal : MSAL passe parfois `timeout=None` au renouvellement du jeton,
    ce qui peut bloquer la routine du matin pendant des heures quand le réseau revient mal d'une mise en veille."""

    def request(self, *args, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = HTTP_TIMEOUT
        return super().request(*args, **kwargs)


class MicrosoftAuthError(ProviderError):
    """Jeton Microsoft absent, expiré, mauvais compte ou application non configurée."""


def _app(account: Account) -> tuple[msal.PublicClientApplication, msal.SerializableTokenCache]:
    client_id = os.getenv("MICROSOFT_CLIENT_ID", "").strip()
    if not client_id:
        raise MicrosoftAuthError("MICROSOFT_CLIENT_ID est absent (voir .env.example).")
    tenant = os.getenv("MICROSOFT_TENANT", "common").strip() or "common"
    cache = msal.SerializableTokenCache()
    if account.token_file.exists():
        cache.deserialize(account.token_file.read_text())
    app = msal.PublicClientApplication(
        client_id,
        authority=f"https://login.microsoftonline.com/{tenant}",
        token_cache=cache,
        http_client=_TimeoutSession(),
    )
    return app, cache


def _save(cache: msal.SerializableTokenCache, account: Account) -> None:
    if cache.has_state_changed:
        account.token_file.parent.mkdir(parents=True, exist_ok=True)
        account.token_file.write_text(cache.serialize())
        account.token_file.chmod(0o600)


def get_access_token(account: Account, *, interactive: bool = False) -> str:
    app, cache = _app(account)
    result: Dict[str, Any] = {}
    known = app.get_accounts(username=account.email)
    if known:
        result = app.acquire_token_silent(SCOPES, account=known[0]) or {}

    if "access_token" not in result:
        if not interactive:
            raise MicrosoftAuthError(
                f"[{account.label}] Compte non connecté ou session expirée : lancez `python main.py --auth {account.label}`."
            )
        print(f"Connexion Microsoft pour {account.email} : choisissez CE compte dans le navigateur.")
        result = app.acquire_token_interactive(
            SCOPES, login_hint=account.email, prompt="select_account", timeout=300
        )
        if "access_token" not in result:
            raise MicrosoftAuthError(f"[{account.label}] Connexion refusée : {result.get('error_description', result)}")
        actual = str(result.get("id_token_claims", {}).get("preferred_username", "")).lower()
        if actual != account.email:
            raise MicrosoftAuthError(
                f"[{account.label}] Mauvais compte : connecté à {actual}, attendu {account.email}. Recommencez."
            )

    _save(cache, account)
    return str(result["access_token"])
