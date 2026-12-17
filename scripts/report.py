"""Print call metrics from Redis: task-completion rate and response latency.

    python -m scripts.report            # human-readable
    python -m scripts.report --json     # machine-readable
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict

from redis.asyncio import Redis

from app.config import get_settings
from app.store import CallStore


def _fmt_ms(v: float | None) -> str:
    return "-" if v is None else f"{v:,.0f} ms"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    redis = Redis.from_url(get_settings().redis_url)
    report = await CallStore(redis).report()
    await redis.aclose()

    if args.json:
        print(json.dumps(asdict(report), indent=2))
        return

    rate = "-" if report.task_completion_rate is None else f"{report.task_completion_rate:.1%}"
    print(f"Calls:                {report.calls}")
    print(f"  completed           {report.completed}")
    print(f"  handed to staff     {report.handoff}")
    print(f"  abandoned           {report.abandoned}")
    print(f"  questions only      {report.no_task}")
    print(f"Task completion rate: {rate}   (completed / (completed + handoff + abandoned))")
    print(f"Turns measured:       {report.turns_measured}")
    print(f"Response latency p50: {_fmt_ms(report.latency_p50_ms)}   (end of caller speech -> first audio)")
    print(f"Response latency p95: {_fmt_ms(report.latency_p95_ms)}")
    for mode, stats in sorted(report.latency_by_mode.items()):
        print(f"  {mode:<10} p50 {_fmt_ms(stats['p50_ms'])}, p95 {_fmt_ms(stats['p95_ms'])} over {stats['turns']} turns")


if __name__ == "__main__":
    asyncio.run(main())
