"""Construit les clients e-mail / agenda à partir des comptes déclarés."""

from __future__ import annotations

from typing import List

from core.accounts import Account
from core.models import CalendarProvider, MailProvider


def calendar_provider(account: Account) -> CalendarProvider:
    if account.provider == "google":
        from core.calendar_client import GoogleCalendarClient

        return GoogleCalendarClient(account)
    from core.outlook_client import OutlookClient

    return OutlookClient(account)


def mail_provider(account: Account, *, dry_run: bool = False) -> MailProvider:
    if account.provider == "google":
        from core.gmail_client import GmailClient

        return GmailClient(account, dry_run=dry_run)
    from core.outlook_client import OutlookClient

    return OutlookClient(account, dry_run=dry_run)


def authenticate(account: Account) -> str:
    """Connexion interactive d'un compte ; renvoie l'adresse vérifiée."""
    if account.provider == "google":
        from core.google_auth import get_credentials

        get_credentials(account, interactive=True)
    else:
        from core.microsoft_auth import get_access_token

        get_access_token(account, interactive=True)
    return account.email


def calendar_accounts(accounts: List[Account]) -> List[Account]:
    return [a for a in accounts if a.calendar]


def mail_accounts(accounts: List[Account]) -> List[Account]:
    return [a for a in accounts if a.mail]
