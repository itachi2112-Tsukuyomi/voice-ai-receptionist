"""Deepgram live speech-to-text over a WebSocket.

Twilio sends 8 kHz mu-law audio; Deepgram accepts it as-is, so audio is
forwarded without transcoding. Endpointing settings decide when the caller has
finished a sentence:
  * `speech_final` arrives after `endpointing_ms` of silence;
  * `UtteranceEnd` is a backstop after `utterance_end_ms` without new words.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

import websockets

from app.config import Settings


@dataclass
class Transcript:
    text: str
    is_final: bool
    speech_final: bool


@dataclass
class UtteranceEnd:
    pass


STTEvent = Transcript | UtteranceEnd


class SpeechToText(Protocol):
    async def send(self, audio: bytes) -> None: ...
    def events(self) -> AsyncIterator[STTEvent]: ...
    async def close(self) -> None: ...


class DeepgramSTT:
    URL = "wss://api.deepgram.com/v1/listen"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ws = None
        self._keepalive: asyncio.Task | None = None

    async def connect(self) -> "DeepgramSTT":
        params = {
            "model": self.settings.deepgram_model,
            "language": self.settings.deepgram_language,
            "encoding": "mulaw",
            "sample_rate": 8000,
            "channels": 1,
            "interim_results": "true",
            "smart_format": "true",
            "endpointing": self.settings.endpointing_ms,
            "utterance_end_ms": self.settings.utterance_end_ms,
            "vad_events": "true",
        }
        self._ws = await websockets.connect(
            f"{self.URL}?{urlencode(params)}",
            additional_headers={"Authorization": f"Token {self.settings.deepgram_api_key}"},
            max_size=None,
        )
        self._keepalive = asyncio.create_task(self._keep_alive())
        return self

    async def _keep_alive(self) -> None:
        # Deepgram closes the socket after ~10 s without audio or a KeepAlive.
        while True:
            await asyncio.sleep(5)
            await self._ws.send(json.dumps({"type": "KeepAlive"}))

    async def send(self, audio: bytes) -> None:
        await self._ws.send(audio)

    async def events(self) -> AsyncIterator[STTEvent]:
        async for raw in self._ws:
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "Results":
                alts = msg.get("channel", {}).get("alternatives") or [{}]
                yield Transcript(
                    text=alts[0].get("transcript", ""),
                    is_final=bool(msg.get("is_final")),
                    speech_final=bool(msg.get("speech_final")),
                )
            elif kind == "UtteranceEnd":
                yield UtteranceEnd()

    async def close(self) -> None:
        if self._keepalive:
            self._keepalive.cancel()
        if self._ws is not None:
            try:
                await self._ws.send(json.dumps({"type": "CloseStream"}))
            finally:
                await self._ws.close()
