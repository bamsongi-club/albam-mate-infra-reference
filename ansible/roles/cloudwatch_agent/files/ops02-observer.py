#!/usr/bin/env python3
"""Publish bounded OPS-02 host, container, PostgreSQL, and Redis gauges."""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Optional


TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
RELEASE = re.compile(r"^[0-9a-f]{40}$")
ROLES = {
    "app1": ("spring", "web"),
    "app2": ("spring",),
    "postgres": ("postgres",),
    "redis": ("redis",),
}
METRICS = (
    "albam.host.memory.used_bytes",
    "albam.host.memory.total_bytes",
    "albam.container.memory.used_bytes",
    "albam.container.memory.limit_bytes",
    "albam.postgresql.waiting_locks",
    "albam.redis.ping_latency_milliseconds",
)


def bounded_token(value: Any) -> Optional[str]:
    candidate = str(value or "")
    return candidate if TOKEN.fullmatch(candidate) else None


def read_release(path: Path) -> Optional[str]:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("ALBAM_MATE_RELEASE="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                return value if RELEASE.fullmatch(value) else None
    except FileNotFoundError:
        return None
    return None


def statsd_payload(metric: str, value: float, tags: dict[str, str]) -> bytes:
    if metric not in METRICS:
        raise ValueError("unapproved metric")
    bounded_tags = []
    for key in ("environment", "stackId", "service", "role", "instanceId", "release"):
        token = bounded_token(tags.get(key))
        if token is None:
            raise ValueError(f"invalid {key}")
        bounded_tags.append(f"{key}:{token}")
    return f"{metric}:{float(value):.6f}|g|#{','.join(bounded_tags)}".encode("ascii")


def command(args: list[str], timeout: float = 8.0) -> str:
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()


def container_id(project: str, service: str, release: Optional[str]) -> str:
    filters = [
        "docker", "ps", "-q",
        "--filter", f"label=com.docker.compose.project={project}",
        "--filter", f"label=com.docker.compose.service={service}",
    ]
    # First-party application images carry the deployed commit label. The
    # upstream PostgreSQL and Redis images do not, so data hosts are bounded by
    # their single Compose project/service container and the local release
    # manifest still supplies the metric release dimension.
    if release is not None:
        filters.extend(["--filter", f"label=org.opencontainers.image.revision={release}"])
    ids = command(filters).splitlines()
    return ids[0] if len(ids) == 1 else ""


def parse_bytes(value: str) -> int:
    match = re.fullmatch(r"([0-9.]+)\s*([KMGTP]?i?B)", value.strip())
    if not match:
        raise ValueError(f"unsupported size: {value}")
    number = float(match.group(1))
    unit = match.group(2)
    powers = {"B": 0, "KB": 1, "MB": 2, "GB": 3, "TB": 4, "KiB": 1, "MiB": 2, "GiB": 3, "TiB": 4}
    base = 1024 if "i" in unit else 1000
    return int(number * (base ** powers[unit]))


def host_memory() -> tuple[int, int]:
    values: dict[str, int] = {}
    with Path("/proc/meminfo").open(encoding="utf-8") as source:
        for line in source:
            name, separator, raw = line.partition(":")
            if separator and name in {"MemTotal", "MemAvailable"}:
                values[name] = int(raw.split()[0]) * 1024
    total = values["MemTotal"]
    return total - values["MemAvailable"], total


def container_memory(project: str, service: str, release: str) -> tuple[int, int]:
    identity = container_id(project, service, release)
    if not identity:
        raise RuntimeError(f"missing exactly one {project}/{service} container")
    payload = json.loads(command(["docker", "stats", "--no-stream", "--format", "{{json .}}", identity]))
    usage, separator, limit = str(payload.get("MemUsage", "")).partition("/")
    if not separator:
        raise ValueError("docker stats omitted memory usage or limit")
    return parse_bytes(usage), parse_bytes(limit)


def postgres_waiting_locks(project: str) -> int:
    identity = container_id(project, "postgres", None)
    if not identity:
        raise RuntimeError("missing exactly one postgres container")
    query = "SELECT count(*) FROM pg_locks WHERE NOT granted;"
    raw = command([
        "docker", "exec", identity, "sh", "-c",
        f'exec psql -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "{query}"',
    ])
    return max(0, int(raw))


def redis_ping_latency_milliseconds(project: str) -> float:
    identity = container_id(project, "redis", None)
    if not identity:
        raise RuntimeError("missing exactly one redis container")
    started = time.perf_counter_ns()
    response = command(["docker", "exec", identity, "redis-cli", "--raw", "PING"])
    elapsed = (time.perf_counter_ns() - started) / 1_000_000
    if response != "PONG":
        raise RuntimeError("redis PING did not return PONG")
    return elapsed


def samples(role: str, release: str) -> Iterable[tuple[str, float, str]]:
    used, total = host_memory()
    yield "albam.host.memory.used_bytes", used, "host"
    yield "albam.host.memory.total_bytes", total, "host"
    if role in {"app1", "app2"}:
        for service in ROLES[role]:
            used, limit = container_memory(role, service, release)
            yield "albam.container.memory.used_bytes", used, service
            yield "albam.container.memory.limit_bytes", limit, service
    elif role == "postgres":
        yield "albam.postgresql.waiting_locks", postgres_waiting_locks(role), "postgres"
    elif role == "redis":
        yield "albam.redis.ping_latency_milliseconds", redis_ping_latency_milliseconds(role), "redis"


class Observer:
    def __init__(self, args: argparse.Namespace) -> None:
        if args.role not in ROLES:
            raise ValueError("unsupported role")
        self.args = args
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def publish_once(self) -> bool:
        release = read_release(Path(self.args.release_env))
        if release is None:
            return False
        for metric, value, service in samples(self.args.role, release):
            tags = {
                "environment": self.args.environment,
                "stackId": self.args.stack_id,
                "service": service,
                "role": self.args.role,
                "instanceId": self.args.instance_id,
                "release": release,
            }
            self.sock.sendto(statsd_payload(metric, value, tags), ("127.0.0.1", 8125))
        return True

    def run(self) -> None:
        while True:
            try:
                self.publish_once()
            except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError, subprocess.SubprocessError):
                pass
            time.sleep(self.args.interval)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--role", required=True, choices=sorted(ROLES))
    result.add_argument("--environment", required=True)
    result.add_argument("--stack-id", required=True)
    result.add_argument("--instance-id", required=True)
    result.add_argument("--release-env", required=True)
    result.add_argument("--interval", type=int, default=30)
    return result


if __name__ == "__main__":
    Observer(parser().parse_args()).run()
