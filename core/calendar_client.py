"""Lecture Google Calendar (lecture seule), un client par compte Google."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, tzinfo
from typing import Any, Dict, List, Optional

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from core import settings
from core.accounts import Account
from core.attendance import is_committed
from core.google_auth import get_credentials
from core.models import CalendarEvent, ProviderError

logger = logging.getLogger("willem.calendar")

JSON = Dict[str, Any]


class GoogleCalendarClient:
    def __init__(self, account: Account, timezone: Optional[tzinfo] = None, service: Any = None) -> None:
        self.account = account.label
        self._account = account
        self.tz = timezone or settings.timezone()
        self._service = service

    @property
    def service(self) -> Any:
        if self._service is None:
            creds = get_credentials(self._account)
            self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def get_events(self, start: datetime, end: datetime) -> List[CalendarEvent]:
        """Événements confirmés entre `start` (inclus) et `end` (exclu), sur tous les agendas du compte."""
        events: List[CalendarEvent] = []
        for calendar_id in self._account.calendar_ids:
            events.extend(self._list(calendar_id, start, end))
        events.sort(key=lambda e: (not e.all_day, e.start))
        return events

    def _list(self, calendar_id: str, start: datetime, end: datetime) -> List[CalendarEvent]:
        items: List[JSON] = []
        page_token: Optional[str] = None
        try:
            while True:
                response = (
                    self.service.events()
                    .list(
                        calendarId=calendar_id,
                        timeMin=start.isoformat(),
                        timeMax=end.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        pageToken=page_token,
                        maxResults=250,
                    )
                    .execute()
                )
                items.extend(response.get("items", []))
                page_token = response.get("nextPageToken")
                if not page_token:
                    break
        except HttpError as exc:
            status = getattr(exc.resp, "status", "?")
            raise ProviderError(f"[{self.account}] Google Calendar « {calendar_id} » ({status}) : {exc}") from exc
        except OSError as exc:
            raise ProviderError(f"[{self.account}] Google Calendar — erreur réseau : {exc}") from exc
        return [e for e in (self._parse(item) for item in items) if e is not None]

    def _parse(self, item: JSON) -> Optional[CalendarEvent]:
        if item.get("status") == "cancelled":
            return None
        attendees: List[JSON] = [a for a in item.get("attendees", []) if not a.get("resource")]
        me = next((a for a in attendees if a.get("self")), None)
        organizer = item.get("organizer") or {}
        is_organizer = bool(organizer.get("self")) or organizer.get("email", "").lower() == self._account.email
        others = [a for a in attendees if not a.get("self")]
        if not is_committed(
            response=(me or {}).get("responseStatus"),
            is_organizer=is_organizer,
            other_attendees=len(others),
        ):
            return None
        start_raw, end_raw = item.get("start", {}), item.get("end", {})
        all_day = "date" in start_raw
        if all_day:
            start = datetime.combine(date.fromisoformat(start_raw["date"]), time.min, tzinfo=self.tz)
            end = datetime.combine(date.fromisoformat(end_raw["date"]), time.min, tzinfo=self.tz)
        else:
            start = datetime.fromisoformat(start_raw["dateTime"]).astimezone(self.tz)
            end = datetime.fromisoformat(end_raw["dateTime"]).astimezone(self.tz)
        meeting_link = item.get("hangoutLink")
        for entry in item.get("conferenceData", {}).get("entryPoints", []):
            if entry.get("entryPointType") == "video":
                meeting_link = entry.get("uri")
                break
        return CalendarEvent(
            id=item["id"],
            account=self.account,
            summary=item.get("summary", "(sans titre)"),
            start=start,
            end=end,
            all_day=all_day,
            location=item.get("location"),
            description=item.get("description"),
            meeting_link=meeting_link,
            organizer=item.get("organizer", {}).get("email"),
            attendees=[
                a.get("displayName") or a.get("email", "")
                for a in attendees
                if not a.get("self") and not a.get("resource")
            ],
            html_link=item.get("htmlLink"),
            display=self._account.public_name(),
        )
