"""One live phone call: Twilio media stream ⇄ Deepgram ⇄ Claude ⇄ TTS.

Timeline of a turn in streaming mode:

    caller stops talking
      └─ Deepgram speech_final / UtteranceEnd   t=0  (end of utterance)
           └─ Claude streams text               llm_first_token_ms
                └─ first full sentence           first_sentence_ms
                     └─ TTS for that sentence
                          └─ first audio frame sent to Twilio   first_audio_ms  ← "response latency"
           (Claude keeps writing; later sentences are synthesised while earlier ones play)

In batch mode the whole reply is generated first and synthesised in one call,
which is the slow baseline that streaming improves on.

Barge-in: if the caller starts talking while the agent is generating or
speaking, the reply is cancelled and Twilio is told to drop queued audio.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import anthropic

from app.agent import ReceptionistAgent, TextDelta, ToolRan
from app.calendar_client import CalendarBackend
from app.call_control import CallControl
from app.config import Clinic, Settings
from app.prompts import ERROR_LINE, TRANSFER_FALLBACK, greeting
from app.sentences import SentenceChunker
from app.store import CallStore
from app.stt import SpeechToText, Transcript, UtteranceEnd
from app.tools import ClinicTools
from app.tts import TextToSpeech

log = logging.getLogger("receptionist.call")

AUDIO_CHUNK = 8000  # bytes of mu-law per Twilio media message (1 s of audio)
BARGE_IN_MIN_WORDS = 2
# Calling any of these means the caller wanted to book, move or cancel something.
INTENT_TOOLS = {"check_availability", "book_appointment", "find_my_appointments", "reschedule_appointment", "cancel_appointment"}


class TwilioSocket(Protocol):
    async def receive_text(self) -> str: ...
    async def send_text(self, data: str) -> None: ...


@dataclass
class Deps:
    settings: Settings
    clinic: Clinic
    anthropic: anthropic.AsyncAnthropic
    calendar: CalendarBackend
    tts: TextToSpeech
    store: CallStore
    stt_factory: Callable[[], Awaitable[SpeechToText]]
    call_control: CallControl | None = None
    greeting_audio: bytes | None = None
    clock: Callable[[], datetime] | None = None  # injectable "now" for tests


class CallSession:
    def __init__(self, ws: TwilioSocket, deps: Deps) -> None:
        self.ws = ws
        self.deps = deps
        self.stream_sid = ""
        self.call_sid = ""
        self.caller: str | None = None
        self.agent: ReceptionistAgent | None = None
        self.tools: ClinicTools | None = None
        self.stt: SpeechToText | None = None
        self._pending_text: list[str] = []
        self._response: asyncio.Task | None = None
        self._marks: set[str] = set()
        self._after_playback: str | None = None  # "hangup" | "transfer"
        self._turn = 0
        self._tasks: list[asyncio.Task] = []
        self._intent_seen = False

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        start = await self._wait_for_start()
        if start is None:
            return
        self.stream_sid = start["streamSid"]
        self.call_sid = start["callSid"]
        self.caller = (start.get("customParameters") or {}).get("caller") or None
        self.tools = ClinicTools(self.deps.calendar, self.deps.clinic, self.caller, now=self.deps.clock)
        self.agent = ReceptionistAgent(
            self.deps.anthropic, self.deps.settings, self.deps.clinic, self.tools, now=self.deps.clock
        )
        await self.deps.store.start_call(self.call_sid, self.caller)

        self.stt = await self.deps.stt_factory()
        self._tasks.append(asyncio.create_task(self._stt_loop()))
        await self._play_greeting()
        try:
            while True:
                msg = json.loads(await self.ws.receive_text())
                event = msg.get("event")
                if event == "media":
                    await self.stt.send(base64.b64decode(msg["media"]["payload"]))
                elif event == "mark":
                    await self._on_mark(msg["mark"]["name"])
                elif event == "stop":
                    break
        except Exception as e:  # the socket closing is the normal way a call ends
            if type(e).__name__ not in ("WebSocketDisconnect", "ConnectionClosed"):
                log.exception("call %s failed", self.call_sid)
        finally:
            await self._shutdown()

    async def _wait_for_start(self) -> dict[str, Any] | None:
        while True:
            msg = json.loads(await self.ws.receive_text())
            if msg.get("event") == "start":
                return msg["start"]
            if msg.get("event") == "stop":
                return None

    async def _shutdown(self) -> None:
        for t in [*self._tasks, self._response]:
            if t and not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        if self.stt:
            with contextlib.suppress(Exception):
                await self.stt.close()
        outcome = self.tools.outcome
        if outcome.completed_tasks:
            label = "completed"
        elif outcome.handoff:
            label = "handoff"
        elif self._intent_seen:
            label = "abandoned"
        else:
            label = "no_task"
        await self.deps.store.end_call(self.call_sid, label, outcome.completed_tasks, outcome.handoff_reason)

    # ------------------------------------------------------------------ speech in
    async def _stt_loop(self) -> None:
        async for ev in self.stt.events():
            if isinstance(ev, Transcript):
                if not ev.text.strip():
                    if ev.speech_final and self._pending_text:
                        await self._end_of_utterance()
                    continue
                if self._busy() and len(ev.text.split()) >= BARGE_IN_MIN_WORDS:
                    await self._barge_in()
                if ev.is_final:
                    self._pending_text.append(ev.text.strip())
                    if ev.speech_final:
                        await self._end_of_utterance()
            elif isinstance(ev, UtteranceEnd) and self._pending_text:
                await self._end_of_utterance()

    async def _end_of_utterance(self) -> None:
        text = " ".join(self._pending_text)
        self._pending_text.clear()
        t_end = time.perf_counter()
        if self._busy():
            await self._barge_in()
        self._turn += 1
        self.agent.add_user_turn(text)
        await self.deps.store.log_line(self.call_sid, "caller", text)
        self._response = asyncio.create_task(self._respond(t_end, self._turn))

    def _busy(self) -> bool:
        return bool(self._marks) or (self._response is not None and not self._response.done())

    async def _barge_in(self) -> None:
        if self._response and not self._response.done():
            self._response.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._response
        if self._marks:
            await self._send({"event": "clear", "streamSid": self.stream_sid})
            self._marks.clear()
        self._after_playback = None

    # ------------------------------------------------------------------ reply
    async def _respond(self, t_end: float, turn: int) -> None:
        mode = self.deps.settings.pipeline_mode
        timing: dict[str, Any] = {"turn": turn, "mode": mode}
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        speaker = asyncio.create_task(self._speaker(queue, timing, t_end, turn))
        chunker = SentenceChunker()
        said: list[str] = []

        def ms() -> int:
            return int((time.perf_counter() - t_end) * 1000)

        def emit(sentence: str) -> None:
            said.append(sentence)
            if mode == "streaming":
                if "first_sentence_ms" not in timing:
                    timing["first_sentence_ms"] = ms()
                queue.put_nowait(sentence)

        try:
            try:
                async for ev in self.agent.respond():
                    if isinstance(ev, TextDelta):
                        timing.setdefault("llm_first_token_ms", ms())
                        for s in chunker.feed(ev.text):
                            emit(s)
                    elif isinstance(ev, ToolRan):
                        if ev.name in INTENT_TOOLS:
                            self._intent_seen = True
                        await self.deps.store.log_line(self.call_sid, "tool", f"{ev.name} -> {ev.result}")
                for s in chunker.flush():
                    emit(s)
            except (anthropic.APIError, ValueError):
                log.exception("Claude call failed on %s", self.call_sid)
            if not said:
                emit(ERROR_LINE)

            outcome = self.tools.outcome
            if outcome.handoff:
                if self.deps.call_control and self.deps.call_control.can_transfer:
                    self._after_playback = "transfer"
                else:
                    emit(TRANSFER_FALLBACK)
            elif outcome.end_requested:
                self._after_playback = "hangup"

            if mode == "batch":
                timing["first_sentence_ms"] = ms()
                queue.put_nowait(" ".join(said))
            queue.put_nowait(None)
            await speaker
        finally:
            if not speaker.done():
                speaker.cancel()
        timing["total_reply_ms"] = ms()
        await self.deps.store.record_turn(self.call_sid, timing)
        await self.deps.store.log_line(self.call_sid, "agent", " ".join(said))

    async def _speaker(self, queue: asyncio.Queue, timing: dict, t_end: float, turn: int) -> None:
        while (sentence := await queue.get()) is not None:
            audio = await self.deps.tts.synthesize(sentence)
            timing.setdefault("first_audio_ms", int((time.perf_counter() - t_end) * 1000))
            await self._send_audio(audio)
        await self._send_mark(f"turn-{turn}")

    async def _play_greeting(self) -> None:
        if self.deps.greeting_audio is None:
            self.deps.greeting_audio = await self.deps.tts.synthesize(greeting(self.deps.clinic))
        self.agent.history.append({"role": "user", "content": "(call connected)"})
        self.agent.history.append({"role": "assistant", "content": greeting(self.deps.clinic)})
        await self._send_audio(self.deps.greeting_audio)
        await self._send_mark("greeting")

    # ------------------------------------------------------------------ audio out
    async def _send_audio(self, audio: bytes) -> None:
        for i in range(0, len(audio), AUDIO_CHUNK):
            payload = base64.b64encode(audio[i:i + AUDIO_CHUNK]).decode()
            await self._send({"event": "media", "streamSid": self.stream_sid, "media": {"payload": payload}})

    async def _send_mark(self, name: str) -> None:
        self._marks.add(name)
        await self._send({"event": "mark", "streamSid": self.stream_sid, "mark": {"name": name}})

    async def _on_mark(self, name: str) -> None:
        """Twilio echoes a mark once the audio before it has finished playing."""
        self._marks.discard(name)
        if self._marks or not self._after_playback or (self._response and not self._response.done()):
            return
        action, self._after_playback = self._after_playback, None
        control = self.deps.call_control
        if control is None:
            return
        try:
            if action == "transfer":
                await control.transfer(self.call_sid)
            elif action == "hangup":
                await control.hangup(self.call_sid)
        except Exception:
            log.exception("could not %s call %s", action, self.call_sid)

    async def _send(self, msg: dict) -> None:
        await self.ws.send_text(json.dumps(msg))
