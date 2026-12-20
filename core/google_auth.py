"""Authentification OAuth Google, un jeton par compte.

Un seul fichier OAuth (`GOOGLE_CLIENT_SECRETS_FILE`) sert à tous les comptes Google.
Connexion d'un compte (ouvre le navigateur, une seule fois) :
    python main.py --auth <label>

Les routines automatiques n'ouvrent jamais de navigateur : si le jeton est
absent ou révoqué, elles échouent avec un message explicite.
"""

from __future__ import annotations

import logging
import os
from typing import List

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from core import settings
from core.accounts import Account
from core.models import ProviderError

logger = logging.getLogger("willem.google")

SCOPES: List[str] = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.readonly",
]


class GoogleAuthError(ProviderError):
    """Jeton Google absent, expiré, mauvais compte, ou fichier OAuth introuvable."""


def get_credentials(account: Account, *, interactive: bool = False) -> Credentials:
    token_file = account.token_file
    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES) if token_file.exists() else None

    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save(creds, account)
            return creds
        except RefreshError as exc:
            if not interactive:
                raise GoogleAuthError(
                    f"[{account.label}] Jeton Google révoqué ou expiré : relancez `python main.py --auth {account.label}`."
                ) from exc
            logger.warning("[%s] Jeton Google révoqué, nouvelle connexion.", account.label)

    if not interactive:
        raise GoogleAuthError(f"[{account.label}] Compte non connecté : lancez `python main.py --auth {account.label}`.")
    return _interactive_login(account)


def _interactive_login(account: Account) -> Credentials:
    secrets_file = settings.project_path(os.getenv("GOOGLE_CLIENT_SECRETS_FILE", "credentials/client_secret.json"))
    if not secrets_file.exists():
        raise GoogleAuthError(
            f"Fichier OAuth introuvable : {secrets_file}. Téléchargez-le depuis Google Cloud Console "
            "(Identifiants > ID client OAuth > Application de bureau)."
        )
    print(f"Connexion Google pour {account.email} : choisissez CE compte dans le navigateur.")
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline", login_hint=account.email)

    profile = build("gmail", "v1", credentials=creds, cache_discovery=False).users().getProfile(userId="me").execute()
    actual = str(profile.get("emailAddress", "")).lower()
    if actual != account.email:
        raise GoogleAuthError(
            f"[{account.label}] Mauvais compte : connecté à {actual}, attendu {account.email}. Recommencez."
        )
    _save(creds, account)
    return creds


def _save(creds: Credentials, account: Account) -> None:
    token_file = account.token_file
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json())
    token_file.chmod(0o600)
