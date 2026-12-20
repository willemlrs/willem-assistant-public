"""Profil local de l'utilisateur : nom, contexte et sections du briefing.

Le fichier réel (`config/profile.toml`) n'est pas versionné. En son absence,
l'exemple générique `config/profile.example.toml` est utilisé.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Tuple

from core.settings import PROJECT_ROOT

PROFILE_FILE = PROJECT_ROOT / "config" / "profile.toml"
EXAMPLE_FILE = PROJECT_ROOT / "config" / "profile.example.toml"


@dataclass(frozen=True)
class Profile:
    name: str
    context: str
    sections: Tuple[str, ...]
    coffre_people: Tuple[str, ...]


def _read(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


@lru_cache(maxsize=1)
def load_profile() -> Profile:
    path = PROFILE_FILE if PROFILE_FILE.exists() else EXAMPLE_FILE
    data = _read(path) if path.exists() else {}
    owner = data.get("owner") or {}
    briefing = data.get("briefing") or {}
    coffre = data.get("coffre") or {}
    sections = tuple(str(item).strip() for item in briefing.get("sections") or () if str(item).strip())
    people = tuple(str(item).strip().casefold() for item in coffre.get("people") or () if str(item).strip())
    return Profile(
        name=str(owner.get("name") or "Alex Doe").strip() or "Alex Doe",
        context=str(owner.get("context") or "").strip(),
        sections=sections or ("Work", "Personal"),
        coffre_people=people or ("alex",),
    )


def owner_name() -> str:
    return load_profile().name
