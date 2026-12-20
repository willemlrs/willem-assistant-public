"""Un événement n'est un rendez-vous que si Alex y est vraiment.

Accepté, organisé par lui, ou bloc sans autres invités. Une invitation sans
réponse (`needsAction`, `tentative`) n'entre pas dans l'agenda.
"""

from __future__ import annotations

_DECLINED = {"declined"}
_ACCEPTED = {"accepted", "organizer"}

# Invitations reçues par mail auxquelles Alex n'assiste pas.
NOT_ATTENDING = ("sample career workshop",)


def is_committed(*, response: str | None, is_organizer: bool, other_attendees: int) -> bool:
    """True si l'événement est un engagement, pas une invitation en suspens."""
    status = (response or "").strip().lower()
    if status in _DECLINED:
        return False
    if other_attendees <= 0 or is_organizer:
        return True
    return status in _ACCEPTED


def is_not_attending(title: str) -> bool:
    folded = (title or "").casefold()
    return any(marker in folded for marker in NOT_ATTENDING)
