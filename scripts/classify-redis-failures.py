#!/usr/bin/env python3
"""Classify Redis stack-trace occurrences in collected App logs without treating them as request counts."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)")
ROOT_EXCEPTION = "org.springframework.data.redis.RedisConnectionFailureException"
CONNECT_TIMEOUT = "io.netty.channel.ConnectTimeoutException"
OPERATION_MARKERS = {
    "session-save": (
        "RedisSessionRepository$RedisSession.saveDelta",
        "RedisSessionRepository.save",
    ),
    "session-read": (
        "RedisSessionRepository.findById",
        "RedisSessionRepository$RedisSessionRepository",
    ),
    "auth-lua": ("RedisAuthenticationRequestLimiter",),
    "chat-lua": ("RedisChatMessageRateLimiter",),
    "pubsub": ("RedisChatRealtimePublisher", "RedisMessageListenerContainer"),
}


def timestamp(line):
    match = TIMESTAMP.search(line)
    return match.group(1) if match else None


def classify_log(path):
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    root_indexes = [index for index, line in enumerate(lines) if ROOT_EXCEPTION in line]
    operation_counts = {name: 0 for name in OPERATION_MARKERS}
    unclassified = 0
    root_timestamps = []

    for position, start in enumerate(root_indexes):
        end = root_indexes[position + 1] if position + 1 < len(root_indexes) else min(len(lines), start + 260)
        block = "\n".join(lines[start:end])
        matches = [
            name for name, markers in OPERATION_MARKERS.items()
            if any(marker in block for marker in markers)
        ]
        if matches:
            for name in matches:
                operation_counts[name] += 1
        else:
            unclassified += 1
        captured = timestamp(lines[start])
        if captured:
            root_timestamps.append(captured)

    timeout_timestamps = [
        captured for line in lines if CONNECT_TIMEOUT in line
        for captured in [timestamp(line)] if captured
    ]
    return {
        "logFile": path.name,
        "redisConnectionFailureStackTraceOccurrences": len(root_indexes),
        "connectTimeoutStackTraceOccurrences": sum(CONNECT_TIMEOUT in line for line in lines),
        "operationStackTraceOccurrences": operation_counts,
        "unclassifiedStackTraceOccurrences": unclassified,
        "firstRedisFailureAt": min(root_timestamps, default=None),
        "lastRedisFailureAt": max(root_timestamps, default=None),
        "firstConnectTimeoutAt": min(timeout_timestamps, default=None),
        "lastConnectTimeoutAt": max(timeout_timestamps, default=None),
    }


def aggregate(roles):
    operations = {name: 0 for name in OPERATION_MARKERS}
    for result in roles.values():
        for name, count in result["operationStackTraceOccurrences"].items():
            operations[name] += count
    return {
        "redisConnectionFailureStackTraceOccurrences": sum(
            result["redisConnectionFailureStackTraceOccurrences"] for result in roles.values()),
        "connectTimeoutStackTraceOccurrences": sum(
            result["connectTimeoutStackTraceOccurrences"] for result in roles.values()),
        "operationStackTraceOccurrences": operations,
        "note": "Counts are stack-trace occurrences, not distinct HTTP requests.",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    roles = {
        role: classify_log(run_dir / f"{role}.log")
        for role in ("app1", "app2") if (run_dir / f"{role}.log").exists()
    }
    result = {"roles": roles, "total": aggregate(roles)}
    (run_dir / "redis-failure-classification.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
