#!/usr/bin/env python3
"""Publish only approved OPS-03 application events to the Agent-owned file."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


RELEASE = re.compile(r"^[0-9a-f]{40}$")
TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
ROLES = frozenset({"app1", "app2"})
LEVELS = frozenset({"INFO", "WARN", "ERROR"})

COMMON_FIELDS = frozenset({
    "@timestamp", "level", "event", "environment", "stackId", "service", "role",
    "instanceId", "release", "requestId",
})
EVENT_FIELDS = frozenset({
    "failureCode", "reasonCode", "exceptionClass", "exceptionType", "eventType",
    "targetType", "action", "outcome", "dependency", "roomStatus", "useCase",
    "section", "lockName", "measurementTime", "occurredAt", "outboxRecordedAt",
    "notificationRecordedAt", "nextAvailableAt", "roomId", "messageId", "sourceEventId",
    "gameId", "deterministicFailure", "attempt", "batchNumber", "claimedCount",
    "processedCount", "retryScheduledCount", "failedCount", "recipientCount",
    "failureCount", "totalFailureCount", "reprocessCount", "deletedCount", "changedCount",
    "purgedRoomCount", "deletedMessageCount", "durationMs", "oldestProcessableAgeMs",
    "deliveryDelayMs", "processingDurationMs", "maxRunDurationMs", "lockAtMostForMs",
    "maximumDelayMs", "warningThresholdMs", "retryDelayMillis", "maxLockSectionsPerRun",
    "candidateLimit", "maxBatchesPerRun", "thresholdMs",
})
TIMESTAMP_FIELDS = frozenset({
    "measurementTime", "occurredAt", "outboxRecordedAt", "notificationRecordedAt",
    "nextAvailableAt",
})
BOOLEAN_FIELDS = frozenset({"deterministicFailure"})
INTEGER_FIELDS = frozenset({
    "attempt", "batchNumber", "claimedCount", "processedCount", "retryScheduledCount",
    "failedCount", "recipientCount", "failureCount", "totalFailureCount",
    "reprocessCount", "deletedCount", "changedCount", "purgedRoomCount",
    "deletedMessageCount", "durationMs", "oldestProcessableAgeMs", "deliveryDelayMs",
    "processingDurationMs", "maxRunDurationMs", "lockAtMostForMs", "maximumDelayMs",
    "warningThresholdMs", "retryDelayMillis", "maxLockSectionsPerRun", "candidateLimit",
    "maxBatchesPerRun", "thresholdMs",
})
TOKEN_FIELDS = EVENT_FIELDS - TIMESTAMP_FIELDS - BOOLEAN_FIELDS - INTEGER_FIELDS
ALLOWED_FIELDS = COMMON_FIELDS | EVENT_FIELDS
FORBIDDEN_FIELDS = frozenset({
    "email", "ip", "userId", "actorUserId", "session", "cookie", "token", "authorization",
    "requestBody", "responseBody", "query", "queryString", "prompt", "response", "toolArgs",
    "toolResult", "chatContent", "notificationPayload", "rawSql", "message", "stackTrace",
    "sourceEventIds", "requestedBy", "reasonReference",
})

ALLOWED_EVENTS = frozenset({
    "notification_outbox_relay_batch_completed",
    "notification_outbox_relay_event_processed",
    "notification_outbox_relay_retry_scheduled",
    "notification_outbox_relay_event_failed",
    "notification_outbox_relay_scheduler_failed",
    "notification_outbox_operation_failed",
    "notification_cleanup_completed",
    "notification_cleanup_failed",
    "http_request_failed",
    "dependency_health_changed",
    "chat_message_retention_completed",
    "chat_message_retention_lease_guard_aborted",
    "chat_message_retention_backlog_remaining",
    "chat_message_retention_failed",
    "chat_message_retention_room_failed",
    "chat_message_retention_lock_skipped",
    "chat_realtime_publish_failed",
    "chat_realtime_subscription_start_failed",
    "chat_realtime_subscription_retry_schedule_failed",
    "chat_message_sender_nickname_missing",
    "room_state_reconciliation_completed",
    "room_status_correction_batch_limit_reached",
    "room_state_reconciliation_failed",
    "room_status_correction_execution_slow",
    "room_status_correction_skipped",
    "room_status_reconciliation_room_failed",
    "room_state_reconciliation_lock_skipped",
    "room_update_retry",
    "room_cancel_retry",
    "room_finish_retry",
    "room_participation_retry",
    "room_participation_cancel_retry",
    "room_waitlist_cancel_retry",
    "room_state_reconciliation_retry",
    "game_search_completed",
    "game_detail_completed",
    "game_played_state_changed",
    "game_search_failed",
    "game_detail_failed",
    "game_played_state_change_failed",
})


def bounded_token(value: Any) -> Optional[str]:
    candidate = str(value or "")
    return candidate if TOKEN.fullmatch(candidate) else None


def utc_timestamp(value: Any) -> Optional[str]:
    candidate = str(value)
    fractional = re.search(r"(\.\d{6})\d+(Z|[+-]\d{2}:?\d{2})$", candidate)
    if fractional:
        candidate = candidate[: fractional.start()] + fractional.group(1) + fractional.group(2)
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def rejection(deployment: dict[str, str], reason: str) -> dict[str, str]:
    safe_deployment = {
        "environment": bounded_token(deployment.get("environment")) or "invalid",
        "stackId": bounded_token(deployment.get("stackId")) or "invalid",
        "service": "albam-mate" if deployment.get("service") == "albam-mate" else "invalid",
        "role": deployment.get("role") if deployment.get("role") in ROLES else "invalid",
        "instanceId": bounded_token(deployment.get("instanceId")) or "invalid",
        "release": deployment.get("release")
        if RELEASE.fullmatch(str(deployment.get("release", "")))
        else "invalid",
    }
    return {
        "@timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "level": "ERROR",
        "event": "ops03_log_rejected",
        **safe_deployment,
        "reasonCode": reason,
    }


def sanitize_record(
    raw: Any, deployment: dict[str, str]
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, str]]]:
    if not isinstance(raw, dict):
        return None, rejection(deployment, "JSON_OBJECT_REQUIRED")
    event = str(raw.get("event", ""))
    if not event:
        return None, None
    if set(raw) & FORBIDDEN_FIELDS:
        return None, rejection(deployment, "FORBIDDEN_FIELD")
    if event not in ALLOWED_EVENTS:
        return None, rejection(deployment, "UNKNOWN_EVENT")
    if set(raw) - ALLOWED_FIELDS:
        return None, rejection(deployment, "UNKNOWN_FIELD")
    if str(raw.get("level", "")) not in LEVELS:
        return None, rejection(deployment, "INVALID_LEVEL")
    timestamp = utc_timestamp(raw.get("@timestamp"))
    if timestamp is None:
        return None, rejection(deployment, "INVALID_TIMESTAMP")
    for name in ("environment", "stackId", "service", "role", "instanceId", "release"):
        if str(raw.get(name, "")) != deployment[name]:
            return None, rejection(deployment, "IDENTITY_MISMATCH")
    if (
        deployment["role"] not in ROLES
        or deployment["service"] != "albam-mate"
        or not RELEASE.fullmatch(deployment["release"])
        or any(
            bounded_token(deployment[name]) is None
            for name in ("environment", "stackId", "instanceId")
        )
    ):
        return None, rejection(deployment, "INVALID_DEPLOYMENT")
    request_id = raw.get("requestId")
    if request_id is not None and not REQUEST_ID.fullmatch(str(request_id)):
        return None, rejection(deployment, "INVALID_REQUEST_ID")
    if any(name in raw and bounded_token(raw[name]) is None for name in TOKEN_FIELDS):
        return None, rejection(deployment, "INVALID_TOKEN_FIELD")
    if any(name in raw and utc_timestamp(raw[name]) is None for name in TIMESTAMP_FIELDS):
        return None, rejection(deployment, "INVALID_TIMESTAMP_FIELD")
    if any(name in raw and not isinstance(raw[name], bool) for name in BOOLEAN_FIELDS):
        return None, rejection(deployment, "INVALID_BOOLEAN_FIELD")
    if any(
        name in raw
        and (isinstance(raw[name], bool) or not isinstance(raw[name], int) or raw[name] < 0)
        for name in INTEGER_FIELDS
    ):
        return None, rejection(deployment, "INVALID_INTEGER_FIELD")
    sanitized = dict(raw)
    sanitized["@timestamp"] = timestamp
    return sanitized, None


def read_manifest(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, raw = line.partition("=")
            if separator and name == "ALBAM_MATE_RELEASE":
                values[name] = raw.strip().strip('"').strip("'")
    except FileNotFoundError:
        return {}
    return values if RELEASE.fullmatch(values.get("ALBAM_MATE_RELEASE", "")) else {}


def command(args: list[str], timeout: float = 8.0) -> str:
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout)


def container_id(project: str, release: str) -> str:
    ids = command([
        "docker", "ps", "-q",
        "--filter", f"label=com.docker.compose.project={project}",
        "--filter", "label=com.docker.compose.service=spring",
        "--filter", f"label=org.opencontainers.image.revision={release}",
    ]).splitlines()
    return ids[0] if len(ids) == 1 else ""


def load_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return {
                "lastPollUtc": value.get("lastPollUtc", "1970-01-01T00:00:00Z"),
                "processedHashes": list(value.get("processedHashes", []))[-2048:],
            }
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
        if not manifest:
            return False
        release = manifest["ALBAM_MATE_RELEASE"]
        identity = container_id(self.args.project, release)
        if not identity:
            return False
        until = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        output = command([
            "docker", "logs", "--timestamps", "--since", self.state["lastPollUtc"],
            "--until", until, identity,
        ], timeout=max(8.0, float(self.args.interval)))
        deployment = {
            "environment": self.args.environment,
            "stackId": self.args.stack_id,
            "service": "albam-mate",
            "role": self.args.role,
            "instanceId": self.args.instance_id,
            "release": release,
        }
        processed = list(self.state.get("processedHashes", []))[-2048:]
        processed_set = set(processed)
        records: list[dict[str, Any]] = []
        for line in output.splitlines():
            _docker_timestamp, separator, message = line.partition(" ")
            if not separator or not message.lstrip().startswith("{"):
                continue
            identity_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
            if identity_hash in processed_set:
                continue
            try:
                raw = json.loads(message)
            except json.JSONDecodeError:
                records.append(rejection(deployment, "JSON_PARSE_FAILED"))
            else:
                sanitized, rejected = sanitize_record(raw, deployment)
                if sanitized is not None:
                    records.append(sanitized)
                if rejected is not None:
                    records.append(rejected)
            processed.append(identity_hash)
            processed_set.add(identity_hash)
        append_records(self.output_path, records, self.args.max_bytes)
        self.state["lastPollUtc"] = until
        self.state["processedHashes"] = processed[-2048:]
        save_state(self.state_path, self.state)
        return True

    def run(self) -> None:
        while True:
            try:
                self.collect_once()
            except (OSError, KeyError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
                pass
            time.sleep(self.args.interval)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--project", required=True)
    result.add_argument("--role", choices=sorted(ROLES), required=True)
    result.add_argument("--environment", required=True)
    result.add_argument("--stack-id", required=True)
    result.add_argument("--instance-id", required=True)
    result.add_argument("--release-env", required=True)
    result.add_argument("--output", default="/var/log/albam-mate/ops03-events.json")
    result.add_argument("--state-file", default="/var/lib/albam-mate/ops03-log-observer.json")
    result.add_argument("--max-bytes", type=int, default=10 * 1024 * 1024)
    result.add_argument("--interval", type=int, default=5)
    return result


if __name__ == "__main__":
    Observer(parser().parse_args()).run()
