"""Pure slot arithmetic: opening hours minus busy periods, in the clinic's timezone."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from app.config import Clinic

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

Interval = tuple[datetime, datetime]


class SchedulingError(ValueError):
    """A requested date or time can't be booked. The message is safe to read to the caller."""


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise SchedulingError(f"'{value}' is not a date in YYYY-MM-DD format.") from e


def parse_time(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError as e:
        raise SchedulingError(f"'{value}' is not a time in 24-hour HH:MM format.") from e


def opening_spans(clinic: Clinic, day: date) -> list[Interval]:
    spans = []
    for start, end in clinic.hours.get(WEEKDAYS[day.weekday()], []):
        spans.append((
            datetime.combine(day, time.fromisoformat(start), clinic.tz),
            datetime.combine(day, time.fromisoformat(end), clinic.tz),
        ))
    return spans


def free_slots(clinic: Clinic, day: date, busy: list[Interval], now: datetime) -> list[datetime]:
    """Start times of every free appointment slot on `day`, later than `now`."""
    length = timedelta(minutes=clinic.appointment_minutes)
    slots = []
    for open_at, close_at in opening_spans(clinic, day):
        t = open_at
        while t + length <= close_at:
            if t > now and not any(t < b_end and t + length > b_start for b_start, b_end in busy):
                slots.append(t)
            t += length
    return slots


def check_bookable(clinic: Clinic, start: datetime, busy: list[Interval], now: datetime) -> None:
    """Raise SchedulingError unless an appointment can start at `start`."""
    if start <= now:
        raise SchedulingError("That time has already passed.")
    if start.date() > (now + timedelta(days=clinic.booking_window_days)).date():
        raise SchedulingError(f"We only book up to {clinic.booking_window_days} days ahead.")
    if start not in free_slots(clinic, start.date(), busy, now):
        if not opening_spans(clinic, start.date()):
            raise SchedulingError("The clinic is closed that day.")
        raise SchedulingError("That slot is not available.")


def to_local(clinic: Clinic, day: date, at: time) -> datetime:
    return datetime.combine(day, at, clinic.tz)
