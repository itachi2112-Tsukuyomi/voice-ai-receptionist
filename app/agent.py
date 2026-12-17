"""Streaming Claude agent for one phone call.

`respond()` is an async generator. It yields text as Claude writes it (so the
call loop can start speaking the first sentence before the reply is finished)
and runs calendar tools between model steps.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import anthropic

from app.config import Clinic, Settings
from app.prompts import system_prompt
from app.tools import TOOL_DEFINITIONS, ClinicTools

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_STEPS = 6
MAX_JSON_RETRIES = 2


@dataclass
class TextDelta:
    text: str


@dataclass
class ToolRan:
    name: str
    is_error: bool
    result: str


AgentEvent = TextDelta | ToolRan


class ReceptionistAgent:
    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        settings: Settings,
        clinic: Clinic,
        tools: ClinicTools,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.clinic = clinic
        self.tools = tools
        self.history: list[dict[str, Any]] = []
        self._system = system_prompt(clinic, (now or (lambda: datetime.now(clinic.tz)))())

    def add_user_turn(self, text: str) -> None:
        self.history.append({"role": "user", "content": text})

    async def respond(self) -> AsyncIterator[AgentEvent]:
        """Run model steps until Claude answers without calling a tool.

        History is only extended with whole steps (an assistant turn together
        with its tool results), so a reply cancelled by barge-in never leaves a
        tool_use without its tool_result.
        """
        for _ in range(MAX_STEPS):
            final = None
            for attempt in range(MAX_JSON_RETRIES + 1):
                try:
                    async with self.client.beta.messages.stream(**self._request()) as stream:
                        async for event in stream:
                            if event.type == "text" and event.text:
                                yield TextDelta(event.text)
                        final = await stream.get_final_message()
                    break
                except ValueError:
                    # Eagerly streamed tool input that was not valid JSON at all.
                    # There is no tool_use id to answer, so re-issue the step.
                    if attempt == MAX_JSON_RETRIES:
                        raise
            assert final is not None

            content = _echoable(final.content)
            tool_uses = [b for b in content if b.type == "tool_use"]
            if final.stop_reason == "refusal":
                return  # the call loop plays a generic line if nothing was said
            if not tool_uses:
                self.history.append({"role": "assistant", "content": content})
                return
            if final.stop_reason == "max_tokens":
                # A truncated tool input can parse as a valid partial object: never run it.
                self.history.append({"role": "assistant", "content": [b for b in content if b.type != "tool_use"]})
                return

            results = []
            for block in tool_uses:
                res = await self.tools.execute(block.name, block.input)
                yield ToolRan(block.name, res.is_error, res.content)
                item = {"type": "tool_result", "tool_use_id": block.id, "content": res.content}
                if res.is_error:
                    item["is_error"] = True
                results.append(item)
            self.history.append({"role": "assistant", "content": content})
            self.history.append({"role": "user", "content": results})
            if self.tools.outcome.end_requested or self.tools.outcome.handoff:
                return

    def _request(self) -> dict[str, Any]:
        req: dict[str, Any] = {
            "model": self.settings.llm_model,
            "max_tokens": 16000,
            "system": [{"type": "text", "text": self._system, "cache_control": {"type": "ephemeral"}}],
            "tools": TOOL_DEFINITIONS,
            "messages": self.history,
            "output_config": {"effort": self.settings.llm_effort},
        }
        if self.settings.llm_fallbacks == "default":
            req["betas"] = [FALLBACK_BETA]
            req["fallbacks"] = "default"
        return req

    def transcript(self) -> list[dict[str, str]]:
        """Plain-text view of the conversation, for logging."""
        lines = []
        for msg in self.history:
            if isinstance(msg["content"], str):
                lines.append({"role": msg["role"], "text": msg["content"]})
                continue
            for b in msg["content"]:
                btype = b["type"] if isinstance(b, dict) else b.type
                if btype == "text":
                    lines.append({"role": msg["role"], "text": b.text if not isinstance(b, dict) else b["text"]})
                elif btype == "tool_use":
                    lines.append({"role": "tool_call", "text": f"{b.name}({json.dumps(b.input, ensure_ascii=False)})"})
                elif btype == "tool_result":
                    lines.append({"role": "tool_result", "text": b["content"]})
        return lines


def _echoable(content: list) -> list:
    """After a mid-output refusal fallback, drop the declined attempt's thinking and
    tool_use blocks that precede the last `fallback` block; keep everything else."""
    boundary = max((i for i, b in enumerate(content) if b.type == "fallback"), default=-1)
    drop = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(content) if i >= boundary or b.type not in drop]
