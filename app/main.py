"""FastAPI entry point.

    POST /twilio/voice   Twilio's "A call comes in" webhook. Answers with TwiML that
                         opens a bidirectional media stream to /media-stream.
    WS   /media-stream   The live call (see app/call_session.py).
    GET  /metrics        Calls, task-completion rate and response-latency percentiles.
    GET  /health
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import Response
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import Connect, VoiceResponse

from app.call_session import CallSession, Deps
from app.config import Settings, get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def build_deps(settings: Settings) -> Deps:
    """Real services. Each needs its own credentials (see .env.example)."""
    import anthropic
    from redis.asyncio import Redis

    from app.calendar_client import GoogleCalendar
    from app.call_control import TwilioCallControl
    from app.config import Clinic
    from app.store import CallStore
    from app.stt import DeepgramSTT
    from app.tts import GoogleTTS

    clinic = Clinic.load(settings.clinic_config)
    control = None
    if settings.twilio_account_sid and settings.twilio_auth_token:
        control = TwilioCallControl(settings.twilio_account_sid, settings.twilio_auth_token, settings.staff_phone_number)
    return Deps(
        settings=settings,
        clinic=clinic,
        anthropic=anthropic.AsyncAnthropic(),
        calendar=GoogleCalendar(settings.google_calendar_id, clinic.timezone),
        tts=GoogleTTS(settings),
        store=CallStore(Redis.from_url(settings.redis_url)),
        stt_factory=lambda: DeepgramSTT(settings).connect(),
        call_control=control,
    )


def create_app(deps_factory: Callable[[Settings], Deps] = build_deps, settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    state: dict[str, Deps] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state["deps"] = deps_factory(settings)
        yield

    app = FastAPI(title="Voice AI Receptionist", lifespan=lifespan)

    @app.post("/twilio/voice")
    async def incoming_call(request: Request) -> Response:
        form = dict(await request.form())
        if settings.validate_twilio_signature and settings.twilio_auth_token:
            url = settings.public_base_url.rstrip("/") + "/twilio/voice"
            signature = request.headers.get("X-Twilio-Signature", "")
            if not RequestValidator(settings.twilio_auth_token).validate(url, form, signature):
                raise HTTPException(status_code=403, detail="Bad Twilio signature")
        ws_url = settings.public_base_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
        resp = VoiceResponse()
        connect = Connect()
        stream = connect.stream(url=f"{ws_url}/media-stream")
        stream.parameter(name="caller", value=str(form.get("From", "")))
        resp.append(connect)
        return Response(content=str(resp), media_type="application/xml")

    @app.websocket("/media-stream")
    async def media_stream(ws: WebSocket) -> None:
        await ws.accept()
        await CallSession(ws, state["deps"]).run()

    @app.get("/metrics")
    async def metrics() -> dict:
        return asdict(await state["deps"].store.report())

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
