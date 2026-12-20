"""Jours en français, calculés ici pour ne pas les laisser inventer au modèle."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Optional

WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MONTHS = [
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]
_MONTH_INDEX = {name: index + 1 for index, name in enumerate(MONTHS)}
_MONTH_INDEX["fevrier"] = 2
_MONTH_INDEX["aout"] = 8
_MONTH_INDEX["decembre"] = 12

_WEEKDAY_WORD = r"lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche"
_RELATIVE_WORD = r"aujourd['’]hui|après-demain|apres-demain|demain|hier"
_NUMERIC_DATE = re.compile(
    rf"\b({_WEEKDAY_WORD})\s+(\d{{1,2}})/(\d{{1,2}})(?:/(\d{{2,4}}))?\b",
    re.IGNORECASE,
)
_MONTH_DATE = re.compile(
    rf"\b({_WEEKDAY_WORD})\s+(\d{{1,2}})(?:er)?\s+({'|'.join([*MONTHS, 'fevrier', 'aout', 'decembre'])})(?:\s+(\d{{4}}))?\b",
    re.IGNORECASE,
)
_RELATIVE_DATE = re.compile(
    rf"\b({_RELATIVE_WORD})\b(\s*\(?\s*)(\d{{1,2}})/(\d{{1,2}})(?:/(\d{{2,4}}))?",
    re.IGNORECASE,
)


def french_weekday(day: date) -> str:
    return WEEKDAYS[day.weekday()]


def french_date(day: date) -> str:
    return f"{french_weekday(day)} {day.day} {MONTHS[day.month - 1]} {day.year}"


def day_stamp(day: date) -> str:
    """Libellé d'en-tête d'agenda : « Mardi 06/10 »."""
    name = french_weekday(day)
    return f"{name[:1].upper()}{name[1:]} {day:%d/%m}"


def upcoming_calendar(today: date, days: int = 14) -> str:
    """Jours déjà calculés, à recopier tels quels dans le briefing."""
    hints = {0: "aujourd'hui", 1: "demain", 2: "après-demain"}
    lines = []
    for offset in range(days):
        day = today + timedelta(days=offset)
        hint = f" — {hints[offset]}" if offset in hints else ""
        lines.append(f"- {day_stamp(day)}/{day.year}{hint}")
    return "\n".join(lines)


def correct_date_labels(text: str, today: date) -> str:
    """Remplace un jour de la semaine ou un « demain » qui contredit la date écrite."""
    if not text:
        return text
    text = _NUMERIC_DATE.sub(lambda match: _fix_weekday(match, today, numeric=True), text)
    text = _MONTH_DATE.sub(lambda match: _fix_weekday(match, today, numeric=False), text)
    return _RELATIVE_DATE.sub(lambda match: _fix_relative(match, today), text)


def _resolve(today: date, day_num: int, month: int, year: Optional[int]) -> Optional[date]:
    if year is not None:
        if year < 100:
            year += 2000
        try:
            return date(year, month, day_num)
        except ValueError:
            return None
    best: Optional[date] = None
    best_gap: Optional[int] = None
    for delta in (-1, 0, 1):
        try:
            candidate = date(today.year + delta, month, day_num)
        except ValueError:
            continue
        gap = abs((candidate - today).days)
        if best_gap is None or gap < best_gap:
            best, best_gap = candidate, gap
    if best is None or best_gap is None or best_gap > 200:
        return None
    return best


def _with_case(original: str, corrected: str) -> str:
    if original[:1].isupper():
        return corrected[:1].upper() + corrected[1:]
    return corrected


def _fix_weekday(match: re.Match[str], today: date, *, numeric: bool) -> str:
    word = match.group(1)
    if numeric:
        target = _resolve(today, int(match.group(2)), int(match.group(3)), _year(match.group(4)))
    else:
        month = _MONTH_INDEX.get(match.group(3).casefold())
        target = _resolve(today, int(match.group(2)), month, _year(match.group(4))) if month else None
    if target is None:
        return match.group(0)
    correct = french_weekday(target)
    if word.casefold() == correct:
        return match.group(0)
    return match.group(0).replace(word, _with_case(word, correct), 1)


def _fix_relative(match: re.Match[str], today: date) -> str:
    word = match.group(1)
    target = _resolve(today, int(match.group(3)), int(match.group(4)), _year(match.group(5)))
    if target is None:
        return match.group(0)
    delta = (target - today).days
    correct = {0: "aujourd'hui", 1: "demain", -1: "hier", 2: "après-demain"}.get(delta, french_weekday(target))
    if "’" in word and correct.startswith("aujourd"):
        correct = correct.replace("'", "’")
    if word.casefold().replace("’", "'") == correct.casefold():
        return match.group(0)
    return _with_case(word, correct) + match.group(0)[len(word):]


def _year(raw: Optional[str]) -> Optional[int]:
    return int(raw) if raw else None
