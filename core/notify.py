"""Notification macOS (Centre de notifications), sans dépendance : `osascript`."""

from __future__ import annotations

import logging
import subprocess
import sys

logger = logging.getLogger("willem.notify")

SCRIPT = [
    "-e", "on run argv",
    "-e", 'display notification (item 1 of argv) with title (item 2 of argv) sound name "Funk"',
    "-e", "end run",
]


def mac_notification(title: str, message: str) -> bool:
    """Affiche une notification ; faux si elle n'a pas pu l'être (jamais d'exception)."""
    if sys.platform != "darwin":
        return False
    try:
        # Texte passé en argument, pas dans le script : aucun problème de guillemets.
        done = subprocess.run(["/usr/bin/osascript", *SCRIPT, message, title], capture_output=True, text=True, timeout=15)
    except Exception as exc:
        logger.warning("Notification impossible : %s", exc)
        return False
    if done.returncode != 0:
        logger.warning("Notification impossible : %s", done.stderr.strip())
    return done.returncode == 0
