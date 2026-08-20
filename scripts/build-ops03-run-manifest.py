#!/usr/bin/env python3

import argparse
import json
import re
from datetime import datetime
from pathlib import Path


SHA = re.compile(r"^[0-9a-f]{40}$")
TOKEN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PHASES = (
    "baseline-4xx",
    "redis-down-5xx",
    "redis-recovery",
    "scheduler-failure",
    "scheduler-recovery",
)


def timestamp(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("phase timestamp must include UTC offset")
    return parsed.isoformat().replace("+00:00", "Z")


def build(args: argparse.Namespace) -> dict:
    if not TOKEN.fullmatch(args.environment) or not TOKEN.fullmatch(args.stack_id):
        raise ValueError("environment and stack ID must be bounded tokens")
    if not SHA.fullmatch(args.app_sha) or not SHA.fullmatch(args.infra_sha):
        raise ValueError("app and infra SHA must be full lowercase commit IDs")
    values = {}
    for phase in PHASES:
        start = timestamp(getattr(args, phase.replace("-", "_") + "_start"))
        end = timestamp(getattr(args, phase.replace("-", "_") + "_end"))
        if datetime.fromisoformat(end.replace("Z", "+00:00")) <= datetime.fromisoformat(start.replace("Z", "+00:00")):
            raise ValueError(f"{phase} must have positive duration")
        values[phase] = {"name": phase, "startedAt": start, "finishedAt": end}
    phases = [values[name] for name in PHASES]
    for previous, current in zip(phases, phases[1:]):
        if datetime.fromisoformat(current["startedAt"].replace("Z", "+00:00")) < datetime.fromisoformat(previous["finishedAt"].replace("Z", "+00:00")):
            raise ValueError("phases must not overlap")
    return {
        "schemaVersion": 1,
        "environment": args.environment,
        "stackId": args.stack_id,
        "appMergeSha": args.app_sha,
        "infraMergeSha": args.infra_sha,
        "startedAt": phases[0]["startedAt"],
        "finishedAt": phases[-1]["finishedAt"],
        "phases": phases,
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--environment", required=True)
    result.add_argument("--stack-id", required=True)
    result.add_argument("--app-sha", required=True)
    result.add_argument("--infra-sha", required=True)
    result.add_argument("--output", required=True)
    for phase in PHASES:
        name = phase.replace("-", "_")
        result.add_argument(f"--{phase}-start", dest=f"{name}_start", required=True)
        result.add_argument(f"--{phase}-end", dest=f"{name}_end", required=True)
    return result


if __name__ == "__main__":
    args = parser().parse_args()
    manifest = build(args)
    Path(args.output).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
