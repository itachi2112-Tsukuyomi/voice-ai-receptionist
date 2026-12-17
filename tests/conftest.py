"""Fakes for every external service, so a whole call can run offline."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import fakeredis
import pytest

from app.calendar_client import InMemoryCalendar
from app.call_session import Deps
from app.config import ROOT, Clinic, Settings
from app.store import CallStore
from app.stt import Transcript, UtteranceEnd

IST = ZoneInfo("Asia/Kolkata")
# A Wednesday morning, so "tomorrow" (Thursday) is an open day.
NOW = datetime(2026, 12, 16, 9, 30, tzinfo=IST)


@pytest.fixture
def clinic() -> Clinic:
    return Clinic.load(ROOT / "clinic.json")


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, llm_fallbacks="off", twilio_auth_token="", deepgram_api_key="x")


# ---------------------------------------------------------------- Claude
def text(t: str):
    return ("text", t)


def tool(name: str, tool_id: str, **inp):
    return ("tool", name, tool_id, inp)


class FakeStream:
    def __init__(self, step: list, stop_reason: str | None):
        self.step = step
        blocks = []
        for item in step:
            if item[0] == "text":
                blocks.append(SimpleNamespace(type="text", text=item[1]))
            else:
                _, name, tool_id, inp = item
                blocks.append(SimpleNamespace(type="tool_use", name=name, id=tool_id, input=inp))
        if stop_reason is None:
            stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        self.final = SimpleNamespace(content=blocks, stop_reason=stop_reason)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _events(self):
        for b in self.final.content:
            if b.type == "text":
                for word in b.text.split(" "):  # stream word by word, like real deltas
                    await asyncio.sleep(0)
                    yield SimpleNamespace(type="text", text=word + " ")

    def __aiter__(self):
        return self._events()

    async def get_final_message(self):
        return self.final


class FakeAnthropic:
    """Scripted Claude: each call to stream() plays the next step."""

    def __init__(self, steps: list[list], stop_reasons: dict[int, str] | None = None):
        self.steps = list(steps)
        self.stop_reasons = stop_reasons or {}
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        i = len(self.requests) - 1
        return FakeStream(self.steps.pop(0), self.stop_reasons.get(i))


# ---------------------------------------------------------------- audio + telephony
class FakeTTS:
    def __init__(self):
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        return b"\x7f" * 1600  # 0.2 s of mu-law silence


class FakeSTT:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.audio_bytes = 0
        self.closed = False

    async def send(self, audio: bytes) -> None:
        self.audio_bytes += len(audio)

    async def events(self):
        while True:
            yield await self.queue.get()

    async def close(self) -> None:
        self.closed = True

    def say(self, words: str, final: bool = True, speech_final: bool = True):
        self.queue.put_nowait(Transcript(words, is_final=final, speech_final=speech_final))

    def utterance_end(self):
        self.queue.put_nowait(UtteranceEnd())


class FakeTwilio:
    """Stands in for the Twilio media-stream WebSocket."""

    def __init__(self):
        self.inbound: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self._new = asyncio.Event()

    async def receive_text(self) -> str:
        return await self.inbound.get()

    async def send_text(self, data: str) -> None:
        self.sent.append(json.loads(data))
        self._new.set()

    def push(self, event: str, **body):
        self.inbound.put_nowait(json.dumps({"event": event, **body}))

    def start(self, caller: str = "+919812345678", call_sid: str = "CA123"):
        self.push("start", start={"streamSid": "MZ1", "callSid": call_sid, "customParameters": {"caller": caller}})

    def events(self, kind: str) -> list[dict]:
        return [m for m in self.sent if m["event"] == kind]

    async def wait_for(self, pred, timeout: float = 2.0):
        async def _loop():
            while not any(pred(m) for m in self.sent):
                self._new.clear()
                await self._new.wait()
        await asyncio.wait_for(_loop(), timeout)

    async def wait_for_mark(self, name: str):
        await self.wait_for(lambda m: m["event"] == "mark" and m["mark"]["name"] == name)


class FakeCallControl:
    def __init__(self, can_transfer: bool = True):
        self.can_transfer = can_transfer
        self.actions: list[tuple[str, str]] = []

    async def hangup(self, call_sid):
        self.actions.append(("hangup", call_sid))

    async def transfer(self, call_sid):
        self.actions.append(("transfer", call_sid))


@pytest.fixture
def store() -> CallStore:
    return CallStore(fakeredis.aioredis.FakeRedis())


@pytest.fixture
def make_deps(settings, clinic, store):
    def _make(claude: FakeAnthropic, stt: FakeSTT, control=None, **overrides) -> Deps:
        async def stt_factory():
            return stt

        s = settings.model_copy(update=overrides)
        return Deps(
            settings=s, clinic=clinic, anthropic=claude, calendar=InMemoryCalendar(), tts=FakeTTS(),
            store=store, stt_factory=stt_factory, call_control=control, clock=lambda: NOW,
        )
    return _make
