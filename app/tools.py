"""The tools Claude can call during a phone call, and their implementations.

Every input is validated with pydantic before anything touches the calendar,
appointments can only be changed by the phone number that booked them, and
each successful booking, reschedule or cancellation is recorded so the call
can be scored for task completion.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.calendar_client import Appointment, CalendarBackend
from app.config import Clinic
from app.scheduling import SchedulingError, check_bookable, free_slots, parse_date, parse_time, to_local


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required if required is not None else list(properties),
            "additionalProperties": False,
        },
    }


DATE = {"type": "string", "description": "Date in YYYY-MM-DD format."}
TIME = {"type": "string", "description": "Start time in 24-hour HH:MM format, e.g. 17:30."}

TOOL_DEFINITIONS = [
    _tool(
        "check_availability",
        "List free appointment start times on a date. Call this before offering or booking any time.",
        {"date": DATE, "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "evening", "any"]}},
    ),
    _tool(
        "book_appointment",
        "Book an appointment for the caller. Only call after the caller has confirmed the date, time and their name.",
        {
            "patient_name": {"type": "string", "description": "Patient's name as the caller said it."},
            "date": DATE,
            "time": TIME,
            "reason": {"type": "string", "description": "Short reason for the visit, in English."},
        },
    ),
    _tool(
        "find_my_appointments",
        "Find the caller's upcoming appointments, using the phone number they are calling from.",
        {},
    ),
    _tool(
        "reschedule_appointment",
        "Move one of the caller's appointments to a new free slot. Get the id from find_my_appointments.",
        {"appointment_id": {"type": "string"}, "new_date": DATE, "new_time": TIME},
    ),
    _tool(
        "cancel_appointment",
        "Cancel one of the caller's appointments after they confirm. Get the id from find_my_appointments.",
        {"appointment_id": {"type": "string"}},
    ),
    _tool(
        "transfer_to_staff",
        "Hand the call to a human: medical questions, emergencies, complaints, or anything you can't do.",
        {"reason": {"type": "string"}},
    ),
    _tool(
        "end_call",
        "Hang up after saying goodbye, once the caller has nothing else.",
        {},
    ),
]


class CheckAvailability(BaseModel):
    date: str
    part_of_day: Literal["morning", "afternoon", "evening", "any"] = "any"


class BookAppointment(BaseModel):
    patient_name: str = Field(min_length=1, max_length=80)
    date: str
    time: str
    reason: str = Field(min_length=1, max_length=120)


class Reschedule(BaseModel):
    appointment_id: str = Field(min_length=1)
    new_date: str
    new_time: str


class Cancel(BaseModel):
    appointment_id: str = Field(min_length=1)


class Transfer(BaseModel):
    reason: str = ""


class NoArgs(BaseModel):
    pass


INPUT_MODELS: dict[str, type[BaseModel]] = {
    "check_availability": CheckAvailability,
    "book_appointment": BookAppointment,
    "find_my_appointments": NoArgs,
    "reschedule_appointment": Reschedule,
    "cancel_appointment": Cancel,
    "transfer_to_staff": Transfer,
    "end_call": NoArgs,
}

PART_OF_DAY = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24), "any": (0, 24)}


@dataclass
class CallOutcome:
    completed_tasks: list[str] = field(default_factory=list)  # "booked", "rescheduled", "cancelled"
    handoff: bool = False
    handoff_reason: str = ""
    end_requested: bool = False


@dataclass
class ToolResult:
    content: str
    is_error: bool = False


class ClinicTools:
    def __init__(self, calendar: CalendarBackend, clinic: Clinic, caller_phone: str | None, now=None) -> None:
        self.calendar = calendar
        self.clinic = clinic
        self.caller_phone = caller_phone
        self.outcome = CallOutcome()
        self._now = now or (lambda: datetime.now(clinic.tz))

    async def execute(self, name: str, raw_input: Any) -> ToolResult:
        model = INPUT_MODELS.get(name)
        if model is None:
            return ToolResult(f"Unknown tool {name}.", is_error=True)
        try:
            args = model.model_validate(raw_input if isinstance(raw_input, dict) else {})
        except ValidationError:
            # Inputs stream eagerly, so the server does not validate them: treat a
            # schema failure like unparseable JSON and let Claude retry.
            return ToolResult(json.dumps({"INVALID_JSON": json.dumps(raw_input, ensure_ascii=False)}), is_error=True)
        try:
            result = await getattr(self, name)(args)
        except SchedulingError as e:
            return ToolResult(str(e), is_error=True)
        return ToolResult(json.dumps(result, ensure_ascii=False))

    # ------------------------------------------------------------------ tools
    async def check_availability(self, a: CheckAvailability) -> dict:
        day = parse_date(a.date)
        now = self._now()
        if day > (now + timedelta(days=self.clinic.booking_window_days)).date():
            raise SchedulingError(f"We only book up to {self.clinic.booking_window_days} days ahead.")
        start = to_local(self.clinic, day, datetime.min.time())
        busy = await self.calendar.busy(start, start + timedelta(days=1))
        lo, hi = PART_OF_DAY[a.part_of_day]
        slots = [s for s in free_slots(self.clinic, day, busy, now) if lo <= s.hour < hi]
        return {
            "date": day.isoformat(),
            "weekday": day.strftime("%A"),
            "free_times": [s.strftime("%H:%M") for s in slots[:8]],
            "more_available": len(slots) > 8,
        }

    async def book_appointment(self, a: BookAppointment) -> dict:
        if not self.caller_phone:
            raise SchedulingError("Caller ID is hidden, so I can't book. Offer to transfer to staff.")
        start = to_local(self.clinic, parse_date(a.date), parse_time(a.time))
        end = start + timedelta(minutes=self.clinic.appointment_minutes)
        busy = await self.calendar.busy(start - timedelta(hours=1), end + timedelta(hours=1))
        check_bookable(self.clinic, start, busy, self._now())
        appt = await self.calendar.create(Appointment("", a.patient_name, self.caller_phone, a.reason, start, end))
        self.outcome.completed_tasks.append("booked")
        return {"booked": True, "appointment_id": appt.id, **self._when(appt.start), "doctor": self.clinic.doctor}

    async def find_my_appointments(self, _: NoArgs) -> dict:
        if not self.caller_phone:
            raise SchedulingError("Caller ID is hidden, so I can't look up appointments. Offer to transfer to staff.")
        appts = await self.calendar.upcoming_for_phone(self.caller_phone, self._now())
        return {"appointments": [{"appointment_id": x.id, "patient_name": x.patient_name, **self._when(x.start)} for x in appts]}

    async def reschedule_appointment(self, a: Reschedule) -> dict:
        appt = await self._owned(a.appointment_id)
        start = to_local(self.clinic, parse_date(a.new_date), parse_time(a.new_time))
        end = start + timedelta(minutes=self.clinic.appointment_minutes)
        busy = [b for b in await self.calendar.busy(start - timedelta(hours=1), end + timedelta(hours=1))
                if (b[0], b[1]) != (appt.start, appt.end)]
        check_bookable(self.clinic, start, busy, self._now())
        moved = await self.calendar.move(appt.id, start, end)
        self.outcome.completed_tasks.append("rescheduled")
        return {"rescheduled": True, "appointment_id": moved.id, **self._when(moved.start)}

    async def cancel_appointment(self, a: Cancel) -> dict:
        appt = await self._owned(a.appointment_id)
        await self.calendar.cancel(appt.id)
        self.outcome.completed_tasks.append("cancelled")
        return {"cancelled": True, **self._when(appt.start)}

    async def transfer_to_staff(self, a: Transfer) -> dict:
        self.outcome.handoff = True
        self.outcome.handoff_reason = a.reason
        return {"transferring": True}

    async def end_call(self, _: NoArgs) -> dict:
        self.outcome.end_requested = True
        return {"ending": True}

    # ------------------------------------------------------------------ helpers
    async def _owned(self, appt_id: str) -> Appointment:
        appt = await self.calendar.get(appt_id)
        if appt is None or not self.caller_phone or appt.phone != self.caller_phone:
            raise SchedulingError("No appointment with that id for this phone number. Call find_my_appointments first.")
        return appt

    @staticmethod
    def _when(start: datetime) -> dict:
        return {"date": start.date().isoformat(), "weekday": start.strftime("%A"), "time": start.strftime("%H:%M")}
