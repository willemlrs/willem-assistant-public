"""État persistant local (dossier `state/`) : succès du jour, dernière exécution, éléments traités."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from core import settings

PROCESSED_RETENTION = timedelta(days=21)


def _path(name: str) -> Path:
    return settings.project_path(f"state/{name}")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def success_marker(routine: str, day: date) -> Path:
    return _path(f"{routine}-{day.isoformat()}.done")


def is_done(routine: str, day: date) -> bool:
    return success_marker(routine, day).exists()


def mark_done(routine: str, day: date) -> None:
    _write(success_marker(routine, day), datetime.now(settings.timezone()).isoformat())


def last_run(routine: str) -> Optional[datetime]:
    path = _path(f"{routine}-last-run.txt")
    if not path.exists():
        return None
    try:
        return datetime.fromisoformat(path.read_text(encoding="utf-8").strip())
    except ValueError:
        return None


def set_last_run(routine: str, when: datetime) -> None:
    _write(_path(f"{routine}-last-run.txt"), when.isoformat())


def load_json(name: str) -> Dict[str, Any]:
    path = _path(name)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def save_json(name: str, data: Dict[str, Any]) -> None:
    _write(_path(name), json.dumps(data, ensure_ascii=False, indent=1))


def load_processed(routine: str) -> Dict[str, Dict[str, Any]]:
    return load_json(f"{routine}-processed.json")


def save_processed(routine: str, processed: Dict[str, Dict[str, Any]], now: datetime) -> None:
    cutoff = now - PROCESSED_RETENTION
    kept = {
        key: value for key, value in processed.items()
        if datetime.fromisoformat(value.get("at", now.isoformat())) >= cutoff
    }
    save_json(f"{routine}-processed.json", kept)
