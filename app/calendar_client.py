"""Appointment storage. Google Calendar in production; in-memory for tests and the text simulator.

Each appointment is a calendar event. The caller's phone number is stored in a
private extended property, so "find my appointment" works by caller ID without
asking for anything else.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class Appointment:
    id: str
    patient_name: str
    phone: str
    reason: str
    start: datetime
    end: datetime


class CalendarBackend(Protocol):
    async def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]: ...
    async def create(self, appt: Appointment) -> Appointment: ...
    async def upcoming_for_phone(self, phone: str, after: datetime) -> list[Appointment]: ...
    async def get(self, appt_id: str) -> Appointment | None: ...
    async def move(self, appt_id: str, start: datetime, end: datetime) -> Appointment: ...
    async def cancel(self, appt_id: str) -> None: ...


class InMemoryCalendar:
    def __init__(self) -> None:
        self.appointments: dict[str, Appointment] = {}
        self._ids = itertools.count(1)

    async def busy(self, start, end):
        return [(a.start, a.end) for a in self.appointments.values() if a.start < end and a.end > start]

    async def create(self, appt):
        appt = replace(appt, id=f"apt{next(self._ids)}")
        self.appointments[appt.id] = appt
        return appt

    async def upcoming_for_phone(self, phone, after):
        found = [a for a in self.appointments.values() if a.phone == phone and a.start >= after]
        return sorted(found, key=lambda a: a.start)

    async def get(self, appt_id):
        return self.appointments.get(appt_id)

    async def move(self, appt_id, start, end):
        appt = replace(self.appointments[appt_id], start=start, end=end)
        self.appointments[appt_id] = appt
        return appt

    async def cancel(self, appt_id):
        self.appointments.pop(appt_id, None)


class GoogleCalendar:
    """Google Calendar API v3 via a service account the clinic calendar is shared with.

    The google-api-python-client is synchronous, so each call runs in a thread.
    """

    def __init__(self, calendar_id: str, timezone: str) -> None:
        import google.auth
        from googleapiclient.discovery import build

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/calendar"])
        self._svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self.calendar_id = calendar_id
        self.timezone = timezone

    async def _run(self, request):
        return await asyncio.to_thread(request.execute)

    async def busy(self, start, end):
        body = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": self.calendar_id}]}
        res = await self._run(self._svc.freebusy().query(body=body))
        periods = res["calendars"][self.calendar_id]["busy"]
        return [(datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"])) for p in periods]

    async def create(self, appt):
        body = {
            "summary": f"{appt.patient_name} – {appt.reason}",
            "description": f"Booked by the phone assistant. Patient phone: {appt.phone}",
            "start": {"dateTime": appt.start.isoformat(), "timeZone": self.timezone},
            "end": {"dateTime": appt.end.isoformat(), "timeZone": self.timezone},
            "extendedProperties": {"private": {
                "patient_phone": appt.phone, "patient_name": appt.patient_name, "reason": appt.reason,
            }},
        }
        ev = await self._run(self._svc.events().insert(calendarId=self.calendar_id, body=body))
        return self._to_appt(ev)

    async def upcoming_for_phone(self, phone, after):
        res = await self._run(self._svc.events().list(
            calendarId=self.calendar_id, privateExtendedProperty=f"patient_phone={phone}",
            timeMin=after.isoformat(), singleEvents=True, orderBy="startTime", maxResults=10,
        ))
        return [self._to_appt(ev) for ev in res.get("items", [])]

    async def get(self, appt_id):
        from googleapiclient.errors import HttpError

        try:
            ev = await self._run(self._svc.events().get(calendarId=self.calendar_id, eventId=appt_id))
        except HttpError as e:
            if e.resp.status in (404, 410):
                return None
            raise
        return None if ev.get("status") == "cancelled" else self._to_appt(ev)

    async def move(self, appt_id, start, end):
        body = {
            "start": {"dateTime": start.isoformat(), "timeZone": self.timezone},
            "end": {"dateTime": end.isoformat(), "timeZone": self.timezone},
        }
        ev = await self._run(self._svc.events().patch(calendarId=self.calendar_id, eventId=appt_id, body=body))
        return self._to_appt(ev)

    async def cancel(self, appt_id):
        await self._run(self._svc.events().delete(calendarId=self.calendar_id, eventId=appt_id))

    @staticmethod
    def _to_appt(ev: dict) -> Appointment:
        props = ev.get("extendedProperties", {}).get("private", {})
        return Appointment(
            id=ev["id"],
            patient_name=props.get("patient_name", ev.get("summary", "")),
            phone=props.get("patient_phone", ""),
            reason=props.get("reason", ""),
            start=datetime.fromisoformat(ev["start"]["dateTime"]),
            end=datetime.fromisoformat(ev["end"]["dateTime"]),
        )
