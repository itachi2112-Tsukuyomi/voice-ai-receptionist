import pytest

from app.agent import ReceptionistAgent, TextDelta, ToolRan
from app.calendar_client import InMemoryCalendar
from app.tools import ClinicTools
from tests.conftest import NOW, FakeAnthropic, text, tool



def make(settings, clinic, steps, stop_reasons=None):
    claude = FakeAnthropic(steps, stop_reasons)
    tools = ClinicTools(InMemoryCalendar(), clinic, "+919812345678", now=lambda: NOW)
    agent = ReceptionistAgent(claude, settings, clinic, tools, now=lambda: NOW)
    return agent, claude


async def run(agent, user_text):
    agent.add_user_turn(user_text)
    return [ev async for ev in agent.respond()]


async def test_text_then_tool_then_answer(settings, clinic):
    agent, claude = make(settings, clinic, [
        [text("One moment."), tool("check_availability", "t1", date="2026-12-17", part_of_day="any")],
        [text("Tomorrow at 10 is free.")],
    ])
    events = await run(agent, "Any slot tomorrow?")
    spoken = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert spoken.split() == "One moment. Tomorrow at 10 is free.".split()
    assert [e.name for e in events if isinstance(e, ToolRan)] == ["check_availability"]
    # user, assistant(tool_use), user(tool_result), assistant(text)
    assert [m["role"] for m in agent.history] == ["user", "assistant", "user", "assistant"]
    assert agent.history[2]["content"][0]["tool_use_id"] == "t1"


async def test_request_shape(settings, clinic):
    agent, claude = make(settings, clinic, [[text("Hi.")]])
    await run(agent, "hello")
    req = claude.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["output_config"] == {"effort": "low"}
    assert "Wednesday 16 December 2026" in req["system"][0]["text"]
    assert "fallbacks" not in req


async def test_fallbacks_on_by_default(settings, clinic):
    agent, claude = make(settings.model_copy(update={"llm_fallbacks": "default"}), clinic, [[text("Hi.")]])
    await run(agent, "hello")
    assert claude.requests[0]["fallbacks"] == "default"


async def test_truncated_tool_input_is_never_run(settings, clinic):
    agent, _ = make(settings, clinic, [[text("Booking."), tool("book_appointment", "t1", patient_name="A")]], {0: "max_tokens"})
    events = await run(agent, "book it")
    assert not any(isinstance(e, ToolRan) for e in events)
    assert agent.tools.outcome.completed_tasks == []
    assert all(getattr(b, "type", None) != "tool_use" for b in agent.history[-1]["content"])


async def test_refusal_stops_without_running_tools(settings, clinic):
    agent, _ = make(settings, clinic, [[tool("cancel_appointment", "t1", appointment_id="x")]], {0: "refusal"})
    events = await run(agent, "cancel")
    assert not any(isinstance(e, ToolRan) for e in events)
