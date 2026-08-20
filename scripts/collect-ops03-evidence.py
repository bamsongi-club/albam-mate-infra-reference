#!/usr/bin/env python3
"""Collect same-release OPS-03 log and alarm recovery evidence from CloudWatch."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import boto3
except ImportError:  # Unit tests exercise the pure validation functions.
    boto3 = None


SHA = re.compile(r"^[0-9a-f]{40}$")
TOKEN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
CLOUDWATCH_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$")
PHASES = (
    "baseline-4xx",
    "redis-down-5xx",
    "redis-recovery",
    "scheduler-failure",
    "scheduler-recovery",
)
ALARM_HISTORY_GRACE = timedelta(minutes=15)
FORBIDDEN_FIELDS = frozenset({
    "email", "ip", "userId", "actorUserId", "session", "cookie", "token", "authorization",
    "requestBody", "responseBody", "query", "queryString", "prompt", "response", "toolArgs",
    "toolResult", "chatContent", "notificationPayload", "rawSql", "message", "stackTrace",
    "sourceEventIds", "requestedBy", "reasonReference",
})


def parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("timestamp must include UTC offset")
    return parsed.astimezone(timezone.utc)


def parse_cloudwatch_utc(value: str) -> datetime:
    if CLOUDWATCH_TIMESTAMP.fullmatch(value):
        value = value.replace(" ", "T") + "Z"
    return parse_utc(value)


def validate_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schemaVersion") != 1:
        raise ValueError("manifest schemaVersion must be 1")
    if not TOKEN.fullmatch(str(manifest.get("environment", ""))):
        raise ValueError("environment must be one bounded token")
    if not TOKEN.fullmatch(str(manifest.get("stackId", ""))):
        raise ValueError("stackId must be one bounded token")
    for name in ("appMergeSha", "infraMergeSha"):
        if not SHA.fullmatch(str(manifest.get(name, ""))):
            raise ValueError(f"{name} must be one full lowercase commit SHA")
    phases = manifest.get("phases")
    if not isinstance(phases, list) or tuple(phase.get("name") for phase in phases) != PHASES:
        raise ValueError("manifest phases must use the fixed OPS-03 order")
    previous = parse_utc(manifest["startedAt"])
    for phase in phases:
        started = parse_utc(phase["startedAt"])
        finished = parse_utc(phase["finishedAt"])
        if started < previous or finished <= started:
            raise ValueError("manifest phases must be ordered and non-empty")
        previous = finished
    if previous > parse_utc(manifest["finishedAt"]):
        raise ValueError("manifest finishedAt must include every phase")


def phase_for(timestamp: str, manifest: dict[str, Any]) -> str | None:
    value = parse_cloudwatch_utc(timestamp)
    for phase in manifest["phases"]:
        if parse_utc(phase["startedAt"]) <= value <= parse_utc(phase["finishedAt"]):
            return phase["name"]
    return None


def evaluate_logs(
    rows: list[dict[str, Any]], manifest: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    validate_manifest(manifest)
    release = manifest["appMergeSha"]
    invalid: list[str] = []
    counts = {
        "http5xxCount": 0,
        "redisDownCount": 0,
        "redisRecoveredCount": 0,
        "schedulerFailureCount": 0,
        "logRejectionCount": 0,
    }
    down_timestamps: list[datetime] = []
    recovered_timestamps: list[datetime] = []
    for row in rows:
        if set(row) & FORBIDDEN_FIELDS:
            invalid.append("forbidden field appeared in central OPS-03 log row")
        if row.get("release") != release:
            invalid.append("central OPS-03 row did not match the fixed app release")
        if row.get("role") not in {"app1", "app2"}:
            invalid.append("central OPS-03 row used an unbounded role")
        try:
            phase = phase_for(str(row.get("@timestamp", "")), manifest)
        except (TypeError, ValueError):
            invalid.append("central OPS-03 row used an invalid timestamp")
            continue
        event = row.get("event")
        if event == "http_request_failed":
            if phase == "baseline-4xx":
                invalid.append("baseline-4xx emitted http_request_failed")
            if phase == "redis-down-5xx":
                counts["http5xxCount"] += 1
            if phase == "redis-down-5xx" and (
                not row.get("requestId") or row.get("failureCode") != "HTTP_SERVER_ERROR"
            ):
                invalid.append("http_request_failed lacked requestId or HTTP_SERVER_ERROR")
        if event == "dependency_health_changed" and row.get("dependency") == "redis":
            if row.get("outcome") == "down" and phase == "redis-down-5xx":
                counts["redisDownCount"] += 1
                down_timestamps.append(parse_cloudwatch_utc(row["@timestamp"]))
            elif row.get("outcome") == "recovered" and phase == "redis-recovery":
                counts["redisRecoveredCount"] += 1
                recovered_timestamps.append(parse_cloudwatch_utc(row["@timestamp"]))
        if event == "notification_outbox_relay_scheduler_failed" and phase == "scheduler-failure":
            counts["schedulerFailureCount"] += 1
        if event == "ops03_log_rejected":
            counts["logRejectionCount"] += 1

    if counts["http5xxCount"] < 1:
        invalid.append("redis-down-5xx did not produce a bounded HTTP 5xx event")
    if counts["redisDownCount"] < 1:
        invalid.append("Redis down transition was not observed")
    if counts["redisRecoveredCount"] < 1:
        invalid.append("Redis recovered transition was not observed")
    if down_timestamps and recovered_timestamps and min(recovered_timestamps) <= min(down_timestamps):
        invalid.append("Redis recovered transition did not occur after down")
    if counts["schedulerFailureCount"] < 1:
        invalid.append("notification relay scheduler failure was not observed")
    if counts["logRejectionCount"]:
        invalid.append("the host sanitizer rejected one or more central events")
    return counts, sorted(set(invalid))


def has_ok_alarm_ok(history: list[dict[str, Any]]) -> bool:
    timestamps = [parse_utc(str(item.get("Timestamp", ""))) for item in history]
    if timestamps != sorted(timestamps):
        return False
    states: list[str] = []
    for item in history:
        summary = str(item.get("HistorySummary", ""))
        if " to OK" in summary:
            states.append("OK")
        elif " to ALARM" in summary:
            states.append("ALARM")
    try:
        first_ok = states.index("OK")
        alarm = states.index("ALARM", first_ok + 1)
        states.index("OK", alarm + 1)
        return True
    except ValueError:
        return False


def has_alarm_ok(history: list[dict[str, Any]]) -> bool:
    timestamps = [parse_utc(str(item.get("Timestamp", ""))) for item in history]
    if timestamps != sorted(timestamps):
        return False
    states = [
        "OK" if " to OK" in str(item.get("HistorySummary", ""))
        else "ALARM" if " to ALARM" in str(item.get("HistorySummary", ""))
        else "OTHER"
        for item in history
    ]
    try:
        alarm = states.index("ALARM")
        states.index("OK", alarm + 1)
        return True
    except ValueError:
        return False


def query_logs(logs: Any, log_group: str, manifest: dict[str, Any]) -> dict[str, Any]:
    query = "\n".join([
        "fields @timestamp, level, event, environment, stackId, service, role, instanceId, release, requestId, failureCode, reasonCode, exceptionClass, dependency, outcome, durationMs",
        f"| filter stackId = '{manifest['stackId']}' and release = '{manifest['appMergeSha']}'",
        "| sort @timestamp asc",
        "| limit 10000",
    ])
    started = logs.start_query(
        logGroupName=log_group,
        startTime=int(parse_utc(manifest["startedAt"]).timestamp()),
        endTime=int(parse_utc(manifest["finishedAt"]).timestamp()) + 1,
        queryString=query,
    )
    query_id = started["queryId"]
    for _ in range(120):
        result = logs.get_query_results(queryId=query_id)
        if result["status"] in {"Complete", "Failed", "Cancelled", "Timeout", "Unknown"}:
            return {"query": query, "queryId": query_id, "result": result}
        time.sleep(1)
    logs.stop_query(queryId=query_id)
    raise TimeoutError("CloudWatch Logs Insights query did not complete")


def log_rows(response: dict[str, Any]) -> list[dict[str, str]]:
    if response["result"].get("status") != "Complete":
        return []
    return [
        {field["field"]: field.get("value", "") for field in row if not field["field"].startswith("@ptr")}
        for row in response["result"].get("results", [])
    ]


def query_alarm_history(
    cloudwatch: Any,
    alarm_names: list[str],
    manifest: dict[str, Any],
    initial_states: dict[str, str],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in alarm_names:
        history = cloudwatch.describe_alarm_history(
            AlarmName=name,
            HistoryItemType="StateUpdate",
            StartDate=parse_utc(manifest["startedAt"]),
            EndDate=parse_utc(manifest["finishedAt"]) + ALARM_HISTORY_GRACE,
            ScanBy="TimestampAscending",
            MaxRecords=100,
        ).get("AlarmHistoryItems", [])
        state = cloudwatch.describe_alarms(AlarmNames=[name]).get("MetricAlarms", [])
        result[name] = {
            "initialState": initial_states.get(name),
            "history": history,
            "alarm": state[0] if state else None,
        }
    return result


def evaluate_alarms(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    invalid: list[str] = []
    cycle_names = [
        name for name, value in raw.items()
        if value.get("initialState") == "OK" and has_alarm_ok(value["history"])
    ]
    required_suffixes = ("-http-5xx", "-redis-down", "-scheduler-failure")
    for suffix in required_suffixes:
        if not any(name.endswith(suffix) for name in cycle_names):
            invalid.append(f"no {suffix} alarm completed OK -> ALARM -> OK")
    for name, value in raw.items():
        if value.get("initialState") != "OK":
            invalid.append(f"alarm did not start in OK: {name}")
        if value["alarm"] is None:
            invalid.append(f"alarm missing from current stack contract: {name}")
        elif value["alarm"].get("StateValue") != "OK":
            invalid.append(f"alarm did not finish in OK: {name}")
    return {
        "alarmCount": len(raw),
        "okAlarmOkCount": len(cycle_names),
        "cycleAlarmNames": sorted(cycle_names),
    }, invalid


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    raise TypeError(f"cannot encode {type(value).__name__}")


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=json_default) + "\n",
        encoding="utf-8",
    )


def run(args: argparse.Namespace) -> int:
    if boto3 is None:
        raise RuntimeError("boto3 is required for CloudWatch evidence collection")
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    contract = json.loads(Path(args.operations_contract).read_text(encoding="utf-8"))
    initial_response = json.loads(Path(args.initial_alarms).read_text(encoding="utf-8"))
    validate_manifest(manifest)
    if contract.get("stackId") != manifest["stackId"]:
        raise ValueError("operations contract stackId did not match the manifest")
    if contract.get("ops03EventsLogGroup") != args.log_group:
        raise ValueError("operations contract OPS-03 log group did not match the CLI")
    alarm_names = list(contract.get("ops03AlarmNames", []))
    if not alarm_names:
        raise ValueError("operations contract did not include bounded OPS-03 alarms")
    initial_states = {
        item["AlarmName"]: item["StateValue"]
        for item in initial_response.get("MetricAlarms", [])
        if item.get("AlarmName") in alarm_names
    }
    if set(initial_states) != set(alarm_names):
        raise ValueError("initial alarm snapshot did not contain every bounded OPS-03 alarm")

    session = boto3.Session(region_name=args.region)
    logs_raw = query_logs(session.client("logs"), args.log_group, manifest)
    alarms_raw = query_alarm_history(
        session.client("cloudwatch"), alarm_names, manifest, initial_states
    )
    output = Path(args.output_dir)
    write_json(output / "logs-insights-raw.json", logs_raw)
    write_json(output / "alarm-history-raw.json", alarms_raw)

    logs_summary, log_invalid = evaluate_logs(log_rows(logs_raw), manifest)
    alarm_summary, alarm_invalid = evaluate_alarms(alarms_raw)
    invalid = sorted(set(log_invalid + alarm_invalid))
    evidence = {
        "schemaVersion": 1,
        "status": "VALID_AUTOMATED" if not invalid else "INVALID",
        "appMergeSha": manifest["appMergeSha"],
        "infraMergeSha": manifest["infraMergeSha"],
        "environment": manifest["environment"],
        "stackId": manifest["stackId"],
        "startedAt": manifest["startedAt"],
        "finishedAt": manifest["finishedAt"],
        "logs": logs_summary,
        "alarms": alarm_summary,
        "snsEmailDelivery": "PENDING_HUMAN_CONFIRMATION",
        "invalidReasons": invalid,
    }
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    evidence["sha256"] = hashlib.sha256(encoded).hexdigest()
    write_json(output / "ops03-evidence.json", evidence)
    print(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if not invalid else 3


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--manifest", required=True)
    result.add_argument("--operations-contract", required=True)
    result.add_argument("--initial-alarms", required=True)
    result.add_argument("--output-dir", required=True)
    result.add_argument("--region", required=True)
    result.add_argument("--log-group", required=True)
    return result


if __name__ == "__main__":
    raise SystemExit(run(parser().parse_args()))
