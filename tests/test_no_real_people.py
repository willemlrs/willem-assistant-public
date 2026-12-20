"""Aucune vraie personne dans le dépôt : le test compare des données locales, jamais versionnées.

Les noms de référence viennent uniquement de `state/` s'il existe sur la machine
(coffre local, exports). Sur une machine sans ces données, le test est ignoré.
Les fichiers suivis par git ne doivent contenir aucun de ces noms.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Iterable, Set, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
NAME_KEYS = {"name", "sender", "full_name", "fullName"}


def _walk(node, names: Set[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("first_name"), str) and isinstance(node.get("last_name"), str):
            names.add(f"{node['first_name']} {node['last_name']}")
        for key, value in node.items():
            if isinstance(value, str):
                if key in NAME_KEYS:
                    names.add(value)
            else:
                _walk(value, names)
    elif isinstance(node, list):
        for value in node:
            _walk(value, names)


def real_people() -> Tuple[Set[str], Set[str]]:
    """Noms lus dans les données locales non versionnées."""
    names: Set[str] = set()
    if STATE.is_dir():
        for path in STATE.rglob("*.json"):
            try:
                _walk(json.loads(path.read_text(encoding="utf-8")), names)
            except (OSError, ValueError):
                continue
        for folder in ("02-Contacts", "10-Envois"):
            for clone in STATE.glob("*"):
                names |= {p.stem for p in (clone / folder).glob("*.md")}
    names = {n.strip().casefold() for n in names if n and len(n.split()) >= 2 and len(n.strip()) >= 5}
    return names, set()


def committed_files() -> Iterable[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    for name in filter(None, listed.split("\0")):
        path = ROOT / name
        if path.is_file():
            yield path


def test_no_real_person_in_the_repository():
    names, _ = real_people()
    if len(names) < 50:
        pytest.skip("données locales absentes (state/) : rien à comparer")
    try:
        files = list(committed_files())
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git indisponible")

    hits = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lower = text.casefold()
        found = {n for n in names if n in lower and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", lower)}
        hits += [f"{path.relative_to(ROOT)} : {item}" for item in sorted(found)]
    assert not hits, "Vraies personnes trouvées (remplacer par des données inventées) :\n" + "\n".join(hits)
