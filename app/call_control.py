"""Hang up or transfer a live call through the Twilio REST API."""

from __future__ import annotations

import asyncio
from typing import Protocol
from xml.sax.saxutils import escape


class CallControl(Protocol):
    can_transfer: bool

    async def hangup(self, call_sid: str) -> None: ...
    async def transfer(self, call_sid: str) -> None: ...


class TwilioCallControl:
    def __init__(self, account_sid: str, auth_token: str, staff_number: str) -> None:
        from twilio.rest import Client

        self._client = Client(account_sid, auth_token)
        self._staff = staff_number
        self.can_transfer = bool(staff_number)

    async def hangup(self, call_sid: str) -> None:
        await asyncio.to_thread(self._client.calls(call_sid).update, status="completed")

    async def transfer(self, call_sid: str) -> None:
        # Replacing the call's TwiML ends the media stream and dials the clinic desk.
        twiml = f"<Response><Dial>{escape(self._staff)}</Dial></Response>"
        await asyncio.to_thread(self._client.calls(call_sid).update, twiml=twiml)
