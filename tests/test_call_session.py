"""Whole calls, end to end, with every external service faked."""

import asyncio

import pytest

from app.call_session import CallSession
from app.prompts import TRANSFER_FALLBACK
from tests.conftest import FakeAnthropic, FakeCallControl, FakeSTT, FakeTwilio, text, tool



async def start_call(deps, twilio: FakeTwilio):
    session = CallSession(twilio, deps)
    task = asyncio.create_task(session.run())
    twilio.start()
    await twilio.wait_for_mark("greeting")
    twilio.push("mark", mark={"name": "greeting"})
    return session, task


async def test_booking_call_end_to_end(make_deps, store):
    claude = FakeAnthropic([
        [text("एक मिनट, मैं देखती हूँ।"), tool("check_availability", "t1", date="2026-12-17", part_of_day="morning")],
        [text("कल सुबह दस बजे और सवा दस बजे खाली है। कौन सा समय ठीक रहेगा?")],
        [text("ठीक है, मैं book कर रही हूँ।"),
         tool("book_appointment", "t2", patient_name="Rahul Sharma", date="2026-12-17", time="10:00", reason="General consultation")],
        [text("Rahul जी, आपका appointment कल सुबह दस बजे book हो गया है। धन्यवाद!"), tool("end_call", "t3")],
    ])
    stt, twilio, control = FakeSTT(), FakeTwilio(), FakeCallControl()
    deps = make_deps(claude, stt, control)
    session, task = await start_call(deps, twilio)

    # Caller audio is forwarded to speech-to-text untouched.
    twilio.push("media", media={"payload": "f39/fw=="})
    stt.say("कल सुबह doctor का appointment चाहिए")
    await twilio.wait_for_mark("turn-1")
    # The holding phrase was spoken before the tool ran, then the answer.
    assert deps.tts.calls[1].startswith("एक मिनट")
    assert any("सवा दस" in c for c in deps.tts.calls)
    twilio.push("mark", mark={"name": "turn-1"})

    stt.say("दस बजे, नाम Rahul Sharma")
    await twilio.wait_for_mark("turn-2")
    assert control.actions == []  # wait until the goodbye has played
    twilio.push("mark", mark={"name": "turn-2"})
    await asyncio.sleep(0.05)
    assert control.actions == [("hangup", "CA123")]

    twilio.push("stop")
    await asyncio.wait_for(task, 2)

    appts = list(deps.calendar.appointments.values())
    assert len(appts) == 1 and appts[0].patient_name == "Rahul Sharma" and appts[0].phone == "+919812345678"
    assert stt.audio_bytes == 4 and stt.closed

    report = await store.report()
    assert report.calls == 1 and report.completed == 1 and report.task_completion_rate == 1.0
    assert report.turns_measured == 2 and report.latency_p50_ms is not None
    call = await store.r.hgetall("call:CA123")
    assert call[b"outcome"] == b"completed" and call[b"tasks"] == b"booked"
    assert call[b"caller"].endswith(b"5678") and b"9812" not in call[b"caller"]  # masked


async def test_caller_barge_in_clears_queued_audio(make_deps):
    claude = FakeAnthropic([
        [text("हमारे clinic का समय सोमवार से शुक्रवार सुबह दस से एक और शाम पाँच से आठ बजे तक है। शनिवार को सुबह दस से दो बजे तक।")],
        [text("जी, बताइए।")],
    ])
    stt, twilio = FakeSTT(), FakeTwilio()
    deps = make_deps(claude, stt)
    _, task = await start_call(deps, twilio)

    stt.say("clinic kab khulta hai")
    await twilio.wait_for_mark("turn-1")
    # Twilio hasn't finished playing turn-1 when the caller talks over it.
    stt.say("ek minute ruko", final=False, speech_final=False)
    await twilio.wait_for(lambda m: m["event"] == "clear")
    stt.say("ek minute ruko")
    await twilio.wait_for_mark("turn-2")
    twilio.push("stop")
    await asyncio.wait_for(task, 2)


async def test_handoff_without_transfer_number_offers_callback(make_deps, store):
    claude = FakeAnthropic([
        [text("इसके लिए मैं आपको staff से जोड़ती हूँ।"), tool("transfer_to_staff", "t1", reason="asks about lab report")],
    ])
    stt, twilio = FakeSTT(), FakeTwilio()
    deps = make_deps(claude, stt, FakeCallControl(can_transfer=False))
    _, task = await start_call(deps, twilio)
    stt.say("meri report aa gayi kya")
    await twilio.wait_for_mark("turn-1")
    assert deps.tts.calls[-1] == TRANSFER_FALLBACK
    twilio.push("stop")
    await asyncio.wait_for(task, 2)
    assert (await store.report()).handoff == 1


async def test_transfer_happens_after_the_handoff_line_plays(make_deps):
    claude = FakeAnthropic([[text("मैं आपको staff से जोड़ती हूँ।"), tool("transfer_to_staff", "t1", reason="medical question")]])
    stt, twilio, control = FakeSTT(), FakeTwilio(), FakeCallControl()
    _, task = await start_call(make_deps(claude, stt, control), twilio)
    stt.say("bukhar ki dawai kya lun")
    await twilio.wait_for_mark("turn-1")
    assert control.actions == []
    twilio.push("mark", mark={"name": "turn-1"})
    await asyncio.sleep(0.05)
    assert control.actions == [("transfer", "CA123")]
    twilio.push("stop")
    await asyncio.wait_for(task, 2)


async def test_batch_mode_synthesises_the_reply_once(make_deps, store):
    claude = FakeAnthropic([[text("पहला वाक्य यहाँ है। दूसरा वाक्य भी यहाँ है। और तीसरा वाक्य।")]])
    stt, twilio = FakeSTT(), FakeTwilio()
    deps = make_deps(claude, stt, pipeline_mode="batch")
    _, task = await start_call(deps, twilio)
    stt.say("hello")
    await twilio.wait_for_mark("turn-1")
    assert len(deps.tts.calls) == 2  # greeting + one call for the whole reply
    twilio.push("stop")
    await asyncio.wait_for(task, 2)
    assert "batch" in (await store.report()).latency_by_mode


async def test_utterance_end_closes_a_turn_without_speech_final(make_deps):
    claude = FakeAnthropic([[text("जी, बताइए।")]])
    stt, twilio = FakeSTT(), FakeTwilio()
    _, task = await start_call(make_deps(claude, stt), twilio)
    stt.say("haan", speech_final=False)
    stt.utterance_end()
    await twilio.wait_for_mark("turn-1")
    twilio.push("stop")
    await asyncio.wait_for(task, 2)
