"""Call records, transcripts and latency samples in Redis.

Keys:
  calls                      sorted set of call SIDs by start time
  call:{sid}                 hash: started_at, ended_at, caller (masked), turns, outcome, tasks, handoff_reason
  call:{sid}:transcript      list of JSON lines {role, text}
  latency                    list of JSON turn timings (see CallSession)

Outcomes:
  completed   a booking, reschedule or cancellation went through
  handoff     the call was passed to staff before a task completed
  no_task     the caller only asked questions (timings, address)
  abandoned   the caller hung up partway through
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from statistics import quantiles

from redis.asyncio import Redis


def mask_phone(phone: str | None) -> str:
    if not phone:
        return "hidden"
    return "*" * max(0, len(phone) - 4) + phone[-4:]


@dataclass
class Report:
    calls: int
    completed: int
    handoff: int
    abandoned: int
    no_task: int
    task_completion_rate: float | None
    turns_measured: int
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    latency_by_mode: dict[str, dict[str, float]]


class CallStore:
    def __init__(self, redis: Redis) -> None:
        self.r = redis

    async def start_call(self, sid: str, caller: str | None) -> None:
        now = time.time()
        await self.r.zadd("calls", {sid: now})
        await self.r.hset(f"call:{sid}", mapping={"started_at": now, "caller": mask_phone(caller), "turns": 0})

    async def log_line(self, sid: str, role: str, text: str) -> None:
        await self.r.rpush(f"call:{sid}:transcript", json.dumps({"role": role, "text": text}, ensure_ascii=False))

    async def record_turn(self, sid: str, timing: dict) -> None:
        await self.r.hincrby(f"call:{sid}", "turns", 1)
        await self.r.rpush("latency", json.dumps({"call": sid, **timing}))

    async def end_call(self, sid: str, outcome: str, tasks: list[str], handoff_reason: str = "") -> None:
        await self.r.hset(f"call:{sid}", mapping={
            "ended_at": time.time(), "outcome": outcome, "tasks": ",".join(tasks), "handoff_reason": handoff_reason,
        })

    async def report(self) -> Report:
        sids = await self.r.zrange("calls", 0, -1)
        counts = {"completed": 0, "handoff": 0, "abandoned": 0, "no_task": 0}
        for sid in sids:
            outcome = await self.r.hget(f"call:{_s(sid)}", "outcome")
            if outcome is not None and _s(outcome) in counts:
                counts[_s(outcome)] += 1
        # Task completion: of the calls where the caller wanted a booking change,
        # the share the agent finished without a human.
        with_task = counts["completed"] + counts["handoff"] + counts["abandoned"]
        samples = [json.loads(x) for x in await self.r.lrange("latency", 0, -1)]
        totals = [s["first_audio_ms"] for s in samples if s.get("first_audio_ms") is not None]
        by_mode: dict[str, list[float]] = {}
        for s in samples:
            if s.get("first_audio_ms") is not None:
                by_mode.setdefault(s.get("mode", "streaming"), []).append(s["first_audio_ms"])
        return Report(
            calls=len(sids),
            task_completion_rate=(counts["completed"] / with_task) if with_task else None,
            turns_measured=len(totals),
            latency_p50_ms=_pct(totals, 50),
            latency_p95_ms=_pct(totals, 95),
            latency_by_mode={m: {"p50_ms": _pct(v, 50), "p95_ms": _pct(v, 95), "turns": len(v)} for m, v in by_mode.items()},
            **counts,
        )


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else v


def _pct(values: list[float], p: int) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    return round(quantiles(values, n=100, method="inclusive")[p - 1], 1)
