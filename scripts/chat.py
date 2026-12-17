"""Talk to the receptionist by typing instead of calling.

Uses the real Claude agent and tools with an in-memory calendar, so you can try
prompts and tool calling without Twilio, Deepgram or Google credentials.

    python -m scripts.chat
    python -m scripts.chat --phone +919800000001
"""

from __future__ import annotations

import argparse
import asyncio

import anthropic

from app.agent import ReceptionistAgent, TextDelta, ToolRan
from app.calendar_client import InMemoryCalendar
from app.config import Clinic, get_settings
from app.prompts import greeting
from app.tools import ClinicTools


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phone", default="+919800000001", help="caller ID to simulate (empty = hidden number)")
    parser.add_argument("--show-tools", action="store_true", help="print tool calls and results")
    args = parser.parse_args()

    settings = get_settings()
    clinic = Clinic.load(settings.clinic_config)
    tools = ClinicTools(InMemoryCalendar(), clinic, args.phone or None)
    agent = ReceptionistAgent(anthropic.AsyncAnthropic(), settings, clinic, tools)

    print(f"agent> {greeting(clinic)}")
    while True:
        try:
            text = input("you>   ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not text:
            continue
        agent.add_user_turn(text)
        print("agent> ", end="", flush=True)
        async for event in agent.respond():
            if isinstance(event, TextDelta):
                print(event.text, end="", flush=True)
            elif isinstance(event, ToolRan) and args.show_tools:
                flag = " (error)" if event.is_error else ""
                print(f"\n  [{event.name}{flag}] {event.result}\n       ", end="", flush=True)
        print()
        if tools.outcome.handoff:
            print(f"[transferred to staff: {tools.outcome.handoff_reason}]")
            return
        if tools.outcome.end_requested:
            print("[call ended]")
            return


if __name__ == "__main__":
    asyncio.run(main())
