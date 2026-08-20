#!/usr/bin/env python3
"""Publish bounded Docker state and OOM counters to the local CloudWatch Agent."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Optional


TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
RELEASE = re.compile(r"^[0-9a-f]{40}$")
METRICS = (
    "albam.container.running",
    "albam.container.restart_count",
    "albam.container.oom_event_count",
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


def docker_json(*args: str) -> Any:
    output = subprocess.check_output(["docker", *args], text=True, stderr=subprocess.DEVNULL)
    return json.loads(output)


def inspect_project(project: str, expected_services: Iterable[str], expected_release: str) -> dict[str, dict[str, Any]]:
    expected = tuple(expected_services)
    ids = subprocess.check_output(
        ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
        text=True,
        stderr=subprocess.DEVNULL,
    ).split()
    observed: dict[str, dict[str, Any]] = {}
    if ids:
        for container in docker_json("inspect", *ids):
            labels = container.get("Config", {}).get("Labels", {}) or {}
            service = bounded_token(labels.get("com.docker.compose.service"))
            release = labels.get("org.opencontainers.image.revision")
            if service not in expected or release != expected_release:
                continue
            state = container.get("State", {}) or {}
            health = bounded_token((state.get("Health") or {}).get("Status")) or "none"
            observed[service] = {
                "release": release,
                "running": 1 if state.get("Running") is True else 0,
                "restartCount": max(0, int(container.get("RestartCount", 0))),
                "health": health,
            }
    for service in expected:
        observed.setdefault(
            service,
            {
                "release": expected_release,
                "running": 0,
                "restartCount": 0,
                "health": "none",
            },
        )
    return observed


def load_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value.setdefault("oomCounts", {})
            value.setdefault("lastEventNano", time.time_ns())
            value.setdefault("processedEventHashes", [])
            return value
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {
        "oomCounts": {},
        "lastEventNano": time.time_ns(),
        "processedEventHashes": [],
    }


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    temporary.replace(path)


def statsd_payload(metric: str, value: int, tags: dict[str, str]) -> bytes:
    if metric not in METRICS:
        raise ValueError("unapproved metric")
    bounded_tags = []
    for key in ("environment", "stackId", "service", "role", "instanceId", "release"):
        token = bounded_token(tags.get(key))
        if token is None:
            raise ValueError(f"invalid {key}")
        bounded_tags.append(f"{key}:{token}")
    return f"{metric}:{int(value)}|g|#{','.join(bounded_tags)}".encode("ascii")


class Observer:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.expected_services = tuple(args.expected_services.split(","))
        self.state_path = Path(args.state_file)
        self.state = load_state(self.state_path)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def record_oom(self, service: str, release: str) -> bool:
        if service not in self.expected_services or not RELEASE.fullmatch(release):
            return False
        key = f"{release}/{service}"
        counts = self.state.setdefault("oomCounts", {})
        counts[key] = max(0, int(counts.get(key, 0))) + 1
        return True

    def collect_events_once(self) -> None:
        since_nano = max(0, int(self.state.get("lastEventNano", time.time_ns())))
        until_nano = time.time_ns()
        output = subprocess.check_output(
            [
                "docker",
                "events",
                "--since",
                str(since_nano // 1_000_000_000),
                "--until",
                str(until_nano // 1_000_000_000),
                "--filter",
                "type=container",
                "--filter",
                f"label=com.docker.compose.project={self.args.project}",
                "--format",
                "{{json .}}",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        processed = list(self.state.get("processedEventHashes", []))[-256:]
        processed_set = set(processed)
        for line in output.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            action = str(event.get("Action", event.get("status", "")))
            identity_source = ":".join(
                (
                    str(event.get("timeNano", event.get("TimeNano", ""))),
                    action,
                    str(event.get("id", event.get("ID", ""))),
                )
            )
            identity = hashlib.sha256(identity_source.encode("utf-8")).hexdigest()
            if identity in processed_set:
                continue
            processed.append(identity)
            processed_set.add(identity)
            if action == "oom":
                attributes = (event.get("Actor") or {}).get("Attributes", {}) or {}
                service = str(attributes.get("com.docker.compose.service", ""))
                release = str(attributes.get("org.opencontainers.image.revision", ""))
                self.record_oom(service, release)
            event_nano = int(event.get("timeNano", event.get("TimeNano", since_nano)))
            self.state["lastEventNano"] = max(since_nano, event_nano)
            self.state["processedEventHashes"] = processed[-256:]
            save_state(self.state_path, self.state)
        self.state["lastEventNano"] = until_nano
        self.state["processedEventHashes"] = processed[-256:]
        save_state(self.state_path, self.state)

    def publish_once(self) -> bool:
        expected_release = read_release(Path(self.args.release_env))
        if expected_release is None:
            return False
        counts = self.state.setdefault("oomCounts", {})
        current_counts = {
            key: value for key, value in counts.items() if key.startswith(f"{expected_release}/")
        }
        if current_counts != counts:
            self.state["oomCounts"] = current_counts
            save_state(self.state_path, self.state)
        observed = inspect_project(self.args.project, self.expected_services, expected_release)
        for service, container in observed.items():
            release = str(container["release"])
            key = f"{release}/{service}"
            counts = self.state.setdefault("oomCounts", {})
            oom_count = max(0, int(counts.get(key, 0)))
            tags = {
                "environment": self.args.environment,
                "stackId": self.args.stack_id,
                "service": service,
                "role": self.args.role,
                "instanceId": self.args.instance_id,
                "release": release,
            }
            values = (container["running"], container["restartCount"], oom_count)
            for metric, value in zip(METRICS, values):
                self.sock.sendto(statsd_payload(metric, value, tags), ("127.0.0.1", 8125))
        return True

    def run(self) -> None:
        while True:
            try:
                self.collect_events_once()
            except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
                pass
            try:
                self.publish_once()
            except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
                pass
            time.sleep(self.args.interval)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--project", required=True)
    result.add_argument("--role", required=True)
    result.add_argument("--expected-services", required=True)
    result.add_argument("--environment", required=True)
    result.add_argument("--stack-id", required=True)
    result.add_argument("--instance-id", required=True)
    result.add_argument("--release-env", required=True)
    result.add_argument("--state-file", default="/var/lib/albam-mate/container-observer.json")
    result.add_argument("--interval", type=int, default=30)
    return result


if __name__ == "__main__":
    Observer(parser().parse_args()).run()
