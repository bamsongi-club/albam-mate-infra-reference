#!/usr/bin/env python3
"""Sanitize Nginx timing stdout and map upstream addresses to deployment roles."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


RELEASE = re.compile(r"^[0-9a-f]{40}$")
TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
ROUTE_GROUPS = frozenset({"api", "uploads", "chat_websocket", "other"})
UPSTREAM_ROLES = frozenset({"app1", "app2"})
OUTPUT_FIELDS = frozenset({
    "timestamp", "event", "method", "routeGroup", "statusCode",
    "requestTimeSeconds", "upstreamResponseTimeSeconds", "upstreamRole",
    "environment", "stackId", "service", "role", "instanceId", "release",
})
FORBIDDEN_FIELDS = frozenset({
    "uri", "request", "requestUri", "query", "queryString", "args", "remoteAddress",
    "clientIp", "userAgent", "forwardedFor", "upstreamAddress",
})


def bounded_token(value: Any) -> Optional[str]:
    candidate = str(value or "")
    return candidate if TOKEN.fullmatch(candidate) else None


def read_manifest(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, raw = line.partition("=")
            if separator and name in {"ALBAM_MATE_RELEASE", "ALBAM_MATE_APP2_HOST"}:
                values[name] = raw.strip().strip('"').strip("'")
    except FileNotFoundError:
        return {}
    if not RELEASE.fullmatch(values.get("ALBAM_MATE_RELEASE", "")):
        return {}
    if bounded_token(values.get("ALBAM_MATE_APP2_HOST")) is None:
        return {}
    return values


def command(args: list[str], timeout: float = 8.0) -> str:
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout)


def container_id(project: str, service: str, release: str) -> str:
    ids = command([
        "docker", "ps", "-q",
        "--filter", f"label=com.docker.compose.project={project}",
        "--filter", f"label=com.docker.compose.service={service}",
        "--filter", f"label=org.opencontainers.image.revision={release}",
    ]).splitlines()
    return ids[0] if len(ids) == 1 else ""


def container_ipv4_addresses(project: str, service: str, release: str) -> set[str]:
    identity = container_id(project, service, release)
    if not identity:
        return set()
    inspected = json.loads(command(["docker", "inspect", identity]))
    networks = inspected[0].get("NetworkSettings", {}).get("Networks", {}) if inspected else {}
    return {
        value.get("IPAddress", "")
        for value in networks.values()
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", value.get("IPAddress", ""))
    }


def resolve_ipv4(host: str) -> set[str]:
    return {
        item[4][0]
        for item in socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    }


def final_upstream_value(value: Any) -> str:
    candidates = re.split(r"\s*,\s*|\s+:\s+", str(value or ""))
    return candidates[-1].strip() if candidates else ""


def upstream_host(value: Any) -> str:
    candidate = final_upstream_value(value)
    host, separator, port = candidate.rpartition(":")
    if not separator or not port.isdigit():
        return ""
    return host


def finite_float(value: Any) -> float:
    result = float(final_upstream_value(value))
    if not 0.0 <= result <= 86_400.0:
        raise ValueError("timing value outside one day")
    return result


def sanitize_record(
    raw: dict[str, Any], *, app1_addresses: set[str], app2_addresses: set[str], deployment: dict[str, str]
) -> Optional[dict[str, Any]]:
    if raw.get("event") != "nginx_request_timing":
        return None
    address = upstream_host(raw.get("upstreamAddress"))
    role = "app1" if address in app1_addresses else "app2" if address in app2_addresses else None
    if role not in UPSTREAM_ROLES:
        return None
    method = str(raw.get("method", "")).upper()
    route_group = str(raw.get("routeGroup", ""))
    status = int(raw.get("status", 0))
    parsed_timestamp = datetime.fromisoformat(str(raw.get("timestamp", "")).replace("Z", "+00:00"))
    if parsed_timestamp.utcoffset() is None:
        return None
    timestamp = parsed_timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    bounded_deployment = {
        name: bounded_token(deployment.get(name))
        for name in ("environment", "stackId", "instanceId")
    }
    release = str(deployment.get("release", ""))
    if any(value is None for value in bounded_deployment.values()) or not RELEASE.fullmatch(release):
        return None
    if method not in METHODS or route_group not in ROUTE_GROUPS or not 100 <= status <= 599:
        return None
    record = {
        "timestamp": timestamp,
        "event": "nginx_request_timing",
        "method": method,
        "routeGroup": route_group,
        "statusCode": status,
        "requestTimeSeconds": finite_float(raw.get("requestTimeSeconds")),
        "upstreamResponseTimeSeconds": finite_float(raw.get("upstreamResponseTimeSeconds")),
        "upstreamRole": role,
        "environment": bounded_deployment["environment"],
        "stackId": bounded_deployment["stackId"],
        "service": "web",
        "role": "app1",
        "instanceId": bounded_deployment["instanceId"],
        "release": release,
    }
    if set(record) != OUTPUT_FIELDS or set(record) & FORBIDDEN_FIELDS:
        raise ValueError("sanitized output fields drifted")
    return record


def load_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value.setdefault("lastPollUtc", "1970-01-01T00:00:00Z")
            value.setdefault("processedHashes", [])
            return value
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {"lastPollUtc": "1970-01-01T00:00:00Z", "processedHashes": []}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    temporary.replace(path)


def append_records(path: Path, records: list[dict[str, Any]], max_bytes: int) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = "".join(
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        for record in records
    ).encode("utf-8")
    if path.exists() and path.stat().st_size + len(encoded) > max_bytes:
        rotated = path.with_suffix(path.suffix + ".1")
        rotated.unlink(missing_ok=True)
        path.replace(rotated)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
    try:
        os.write(descriptor, encoded)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Observer:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.state_path = Path(args.state_file)
        self.output_path = Path(args.output)
        self.state = load_state(self.state_path)

    def collect_once(self) -> bool:
        manifest = read_manifest(Path(self.args.release_env))
        if not manifest or manifest["ALBAM_MATE_APP2_HOST"] != self.args.app2_host:
            return False
        release = manifest["ALBAM_MATE_RELEASE"]
        web = container_id("app1", "web", release)
        if not web:
            return False
        app1_addresses = container_ipv4_addresses("app1", "spring", release)
        app2_addresses = resolve_ipv4(self.args.app2_host)
        if not app1_addresses or not app2_addresses:
            return False
        until = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        output = command([
            "docker", "logs", "--timestamps", "--since", self.state["lastPollUtc"], "--until", until, web
        ], timeout=max(8.0, float(self.args.interval)))
        processed = list(self.state.get("processedHashes", []))[-1024:]
        processed_set = set(processed)
        deployment = {
            "environment": self.args.environment,
            "stackId": self.args.stack_id,
            "instanceId": self.args.instance_id,
            "release": release,
        }
        records = []
        for line in output.splitlines():
            _docker_timestamp, separator, message = line.partition(" ")
            if not separator:
                continue
            identity = hashlib.sha256(line.encode("utf-8")).hexdigest()
            if identity in processed_set:
                continue
            try:
                raw = json.loads(message)
                record = sanitize_record(
                    raw, app1_addresses=app1_addresses, app2_addresses=app2_addresses, deployment=deployment
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            if record is None:
                continue
            records.append(record)
            processed.append(identity)
            processed_set.add(identity)
        append_records(self.output_path, records, self.args.max_bytes)
        self.state["lastPollUtc"] = until
        self.state["processedHashes"] = processed[-1024:]
        save_state(self.state_path, self.state)
        return True

    def run(self) -> None:
        while True:
            try:
                self.collect_once()
            except (OSError, KeyError, ValueError, json.JSONDecodeError, socket.gaierror, subprocess.SubprocessError):
                pass
            time.sleep(self.args.interval)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--app2-host", required=True)
    result.add_argument("--environment", required=True)
    result.add_argument("--stack-id", required=True)
    result.add_argument("--instance-id", required=True)
    result.add_argument("--release-env", required=True)
    result.add_argument("--output", default="/var/log/albam-mate/nginx-timing.json")
    result.add_argument("--state-file", default="/var/lib/albam-mate/nginx-timing-observer.json")
    result.add_argument("--max-bytes", type=int, default=32 * 1024 * 1024)
    result.add_argument("--interval", type=int, default=15)
    return result


if __name__ == "__main__":
    Observer(parser().parse_args()).run()
