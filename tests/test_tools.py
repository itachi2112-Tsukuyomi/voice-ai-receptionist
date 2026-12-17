import json

import pytest

from app.calendar_client import InMemoryCalendar
from app.tools import TOOL_DEFINITIONS, ClinicTools
from tests.conftest import NOW

PHONE = "+919812345678"


@pytest.fixture
def cal():
    return InMemoryCalendar()


def tools_for(cal, clinic, phone=PHONE):
    return ClinicTools(cal, clinic, phone, now=lambda: NOW)


async def test_book_find_reschedule_cancel(cal, clinic):
    t = tools_for(cal, clinic)
    avail = json.loads((await t.execute("check_availability", {"date": "2026-12-17", "part_of_day": "evening"})).content)
    assert avail["weekday"] == "Thursday" and avail["free_times"][0] == "17:00"

    booked = await t.execute("book_appointment", {"patient_name": "Asha", "date": "2026-12-17", "time": "17:00", "reason": "Fever"})
    appt_id = json.loads(booked.content)["appointment_id"]
    again = json.loads((await t.execute("check_availability", {"date": "2026-12-17", "part_of_day": "evening"})).content)
    assert "17:00" not in again["free_times"]

    found = json.loads((await t.execute("find_my_appointments", {})).content)["appointments"]
    assert [a["appointment_id"] for a in found] == [appt_id]

    moved = await t.execute("reschedule_appointment", {"appointment_id": appt_id, "new_date": "2026-12-18", "new_time": "10:30"})
    assert not moved.is_error and json.loads(moved.content)["weekday"] == "Friday"

    assert not (await t.execute("cancel_appointment", {"appointment_id": appt_id})).is_error
    assert t.outcome.completed_tasks == ["booked", "rescheduled", "cancelled"]
    assert cal.appointments == {}


@pytest.mark.parametrize(
    ("date", "time", "message"),
    [
        ("2026-12-20", "10:00", "closed"),            # Sunday
        ("2026-12-16", "09:00", "passed"),            # before now
        ("2026-12-17", "14:00", "not available"),     # lunch break
        ("2026-12-17", "10:05", "not available"),     # not on a slot boundary
        ("2027-03-01", "10:00", "30 days"),
        ("17-12-2026", "10:00", "YYYY-MM-DD"),
        ("2026-12-17", "5pm", "HH:MM"),
    ],
)
async def test_unbookable_times_are_explained(cal, clinic, date, time, message):
    res = await tools_for(cal, clinic).execute("book_appointment", {"patient_name": "A", "date": date, "time": time, "reason": "x"})
    assert res.is_error and message in res.content


async def test_double_booking_is_refused(cal, clinic):
    args = {"patient_name": "A", "date": "2026-12-17", "time": "10:00", "reason": "x"}
    assert not (await tools_for(cal, clinic).execute("book_appointment", args)).is_error
    res = await tools_for(cal, clinic, "+910000000000").execute("book_appointment", args)
    assert res.is_error and "not available" in res.content


async def test_other_callers_cannot_touch_an_appointment(cal, clinic):
    booked = await tools_for(cal, clinic).execute("book_appointment", {"patient_name": "A", "date": "2026-12-17", "time": "10:00", "reason": "x"})
    appt_id = json.loads(booked.content)["appointment_id"]
    res = await tools_for(cal, clinic, "+910000000000").execute("cancel_appointment", {"appointment_id": appt_id})
    assert res.is_error and len(cal.appointments) == 1


async def test_hidden_caller_id_cannot_book(cal, clinic):
    res = await tools_for(cal, clinic, phone=None).execute("book_appointment", {"patient_name": "A", "date": "2026-12-17", "time": "10:00", "reason": "x"})
    assert res.is_error and "transfer" in res.content


async def test_invalid_input_comes_back_as_invalid_json(cal, clinic):
    res = await tools_for(cal, clinic).execute("book_appointment", {"patient_name": "A", "date": "2026-12-17"})
    assert res.is_error and "INVALID_JSON" in json.loads(res.content)


def test_tool_schemas_are_strict_and_stream_eagerly():
    for t in TOOL_DEFINITIONS:
        assert t["strict"] and t["eager_input_streaming"]
        assert t["input_schema"]["additionalProperties"] is False
        assert set(t["input_schema"]["required"]) == set(t["input_schema"]["properties"])
