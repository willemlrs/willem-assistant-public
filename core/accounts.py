"""Comptes e-mail / agenda déclarés dans `config/accounts.toml`."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Literal, Optional

from core import settings

Provider = Literal["google", "microsoft"]
PROVIDERS = ("google", "microsoft")
SPHERES = ("work", "events", "perso", "school")
_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class AccountConfigError(Exception):
    """Fichier de comptes absent ou invalide."""


@dataclass(frozen=True)
class Account:
    label: str
    provider: Provider
    email: str
    mail: bool = True
    calendar: bool = True
    calendar_ids: List[str] = field(default_factory=lambda: ["primary"])
    display: str = ""
    sphere: str = "perso"

    @property
    def token_file(self) -> Path:
        return settings.project_path(f"credentials/{self.provider}-{self.label}.json")

    def public_name(self) -> str:
        """Nom lisible dans le briefing. Le `label` technique reste celui des jetons."""
        return self.display.strip() or self.label


def accounts_file() -> Path:
    return settings.project_path(os.getenv("ACCOUNTS_FILE", "config/accounts.toml"))


def load_accounts(path: Optional[Path] = None) -> List[Account]:
    path = path or accounts_file()
    if not path.exists():
        raise AccountConfigError(f"{path} introuvable : copiez config/accounts.example.toml.")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise AccountConfigError(f"{path} invalide : {exc}") from exc

    accounts: List[Account] = []
    for i, raw in enumerate(data.get("accounts", []), start=1):
        where = f"{path.name}, compte n°{i}"
        label = str(raw.get("label", "")).strip().lower()
        provider = str(raw.get("provider", "")).strip().lower()
        email = str(raw.get("email", "")).strip().lower()
        if not _LABEL.match(label):
            raise AccountConfigError(f"{where} : `label` requis (minuscules, chiffres, - ou _).")
        if provider not in PROVIDERS:
            raise AccountConfigError(f"{where} : `provider` doit valoir google ou microsoft.")
        if "@" not in email:
            raise AccountConfigError(f"{where} : `email` invalide.")
        if any(a.label == label for a in accounts):
            raise AccountConfigError(f"{where} : label « {label} » en double.")
        calendar_ids = raw.get("calendar_ids", ["primary"])
        if not isinstance(calendar_ids, list) or not all(isinstance(c, str) for c in calendar_ids):
            raise AccountConfigError(f"{where} : `calendar_ids` doit être une liste de textes.")
        sphere = str(raw.get("sphere", "perso")).strip().lower() or "perso"
        if sphere not in SPHERES:
            raise AccountConfigError(f"{where} : `sphere` doit valoir {', '.join(SPHERES)}.")
        accounts.append(
            Account(
                label=label,
                provider=provider,  # type: ignore[arg-type]
                email=email,
                mail=bool(raw.get("mail", True)),
                calendar=bool(raw.get("calendar", True)),
                calendar_ids=calendar_ids,
                display=str(raw.get("display", "")).strip(),
                sphere=sphere,
            )
        )
    if not accounts:
        raise AccountConfigError(f"{path} ne déclare aucun compte ([[accounts]]).")
    return accounts


def find_account(label: str, accounts: Optional[List[Account]] = None) -> Account:
    accounts = accounts if accounts is not None else load_accounts()
    for account in accounts:
        if account.label == label.lower():
            return account
    raise AccountConfigError(f"Compte « {label} » inconnu. Comptes : {', '.join(a.label for a in accounts)}.")
