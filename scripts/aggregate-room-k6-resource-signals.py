#!/usr/bin/env python3
"""Aggregate resource and retry observations for one completed ROOM k6 run.

The input files are collected from the deployed App and PostgreSQL nodes and
are filtered by the exact UTC window written by the remote k6 manifest.  A
missing sample, collector error, malformed value, or missing required signal
fails the command; this script never creates placeholder measurements.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


CATEGORIES = ("success", "business", "concurrency", "unexpected")
RETRY_EVENT_PATTERN = re.compile(r"^room_[A-Za-z0-9_]+_retry$")
SHA256_PATTERN = re.compile(r"^[a-f0-9]{64}$")
COORDINATOR_RETRY_EVENTS = {
    "room_waitlist_registration_retry",
    "room_waitlist_registration_retry_exhausted",
}


class SignalError(ValueError):
    """The resource evidence is incomplete or inconsistent."""


def fail(message: str) -> None:
    raise SignalError(message)


def read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        fail(f"{label} JSON을 읽지 못했습니다: {path}: {error}")
    if not isinstance(value, dict):
        fail(f"{label}은 JSON object여야 합니다: {path}")
    return value


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as error:
        fail(f"source artifact를 읽지 못했습니다: {path}: {error}")
    return digest.hexdigest()


def parse_timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        fail(f"{label}은 UTC Z timestamp여야 합니다: {value}")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        fail(f"{label} timestamp가 올바르지 않습니다: {value}: {error}")
    if parsed.tzinfo != timezone.utc:
        fail(f"{label} timestamp는 UTC여야 합니다: {value}")
    return parsed


def number(value: Any, label: str) -> float:
    if isinstance(value, bool) or value is None or value == "":
        fail(f"{label} 값이 없습니다.")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        fail(f"{label} 값이 숫자가 아닙니다: {value}")
    if not math.isfinite(parsed) or parsed < 0:
        fail(f"{label} 값이 음수 또는 유한하지 않습니다: {value}")
    return parsed


def integer(value: Any, label: str) -> int:
    parsed = number(value, label)
    if not parsed.is_integer():
        fail(f"{label} 값이 정수가 아닙니다: {value}")
    return int(parsed)


def metric_values(summary: dict[str, Any], metric_name: str) -> dict[str, Any]:
    metric = summary.get("metrics", {}).get(metric_name)
    if not isinstance(metric, dict):
        fail(f"summary에 {metric_name}이 없습니다.")
    values = metric.get("values", metric)
    if not isinstance(values, dict):
        fail(f"summary의 {metric_name} values가 없습니다.")
    return values


def metric_count(summary: dict[str, Any], metric_name: str) -> int:
    return integer(metric_values(summary, metric_name).get("count"), f"{metric_name}.count")


def outcome_values(summary: dict[str, Any], category: str) -> dict[str, Any]:
    values = metric_values(summary, f"room_request_duration{{outcome:{category}}}")
    count = integer(values.get("count"), f"{category}.count")
    result = {
        "count": count,
        "p50": values.get("p50", values.get("med")),
        "p95": values.get("p95", values.get("p(95)")),
        "p99": values.get("p99", values.get("p(99)")),
        "max": values.get("max"),
    }
    for name in ("p50", "p95", "p99", "max"):
        if count == 0:
            if result[name] is not None:
                fail(f"{category} 무표본 통계는 null이어야 합니다.")
        else:
            result[name] = number(result[name], f"{category}.{name}")
    return result


def read_manifest(bundle: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], datetime, datetime]:
    manifest = read_json(bundle / "run-manifest.json", "run manifest")
    fixture = read_json(bundle / "fixture.json", "fixture")
    summary = read_json(bundle / "k6-summary.json", "k6 summary")
    options = fixture.get("options")
    if not isinstance(options, dict):
        fail("fixture.options가 없습니다.")
    if manifest.get("schemaVersion") != 2 \
            or manifest.get("runState") != "COMPLETED" \
            or manifest.get("completed") is not True \
            or manifest.get("k6ExitCode") != 0 \
            or manifest.get("fixtureId") != fixture.get("fixtureId") \
            or manifest.get("runId") != options.get("runId") \
            or manifest.get("scenario") != options.get("scenario") \
            or manifest.get("condition") != options:
        fail("run-manifest.json과 fixture identity·condition이 다릅니다.")
    if not re.fullmatch(r"[a-f0-9]{40}", str(manifest.get("sourceSha", ""))):
        fail("run-manifest.json의 sourceSha가 올바르지 않습니다.")
    summary_path = bundle / "k6-summary.json"
    fixture_path = bundle / "fixture.json"
    if manifest.get("summaryFile") != "k6-summary.json" \
            or manifest.get("summarySha256") != sha256(summary_path) \
            or manifest.get("fixtureSha256") != sha256(fixture_path):
        fail("run-manifest.json과 summary·fixture digest가 다릅니다.")
    started = parse_timestamp(manifest.get("startedAtUtc"), "startedAtUtc")
    finished = parse_timestamp(manifest.get("finishedAtUtc"), "finishedAtUtc")
    if finished < started:
        fail("run-manifest.json의 finishedAtUtc가 startedAtUtc보다 빠릅니다.")
    return manifest, fixture, summary, started, finished


def rows_in_window(path: Path, started: datetime, finished: datetime) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8", newline="") as source:
            rows = list(csv.DictReader(source))
    except (OSError, csv.Error) as error:
        fail(f"metric CSV를 읽지 못했습니다: {path}: {error}")
    selected = []
    for row in rows:
        timestamp = parse_timestamp(row.get("timestampUtc", ""), f"{path.name}.timestampUtc")
        if started <= timestamp <= finished:
            if row.get("collectionErrors", "").strip():
                fail(f"{path.name}에 수집 오류가 있습니다: {row['collectionErrors']}")
            selected.append(row)
    if not selected:
        fail(f"run window 안의 metric sample이 없습니다: {path.name}")
    return selected


def parse_log_event(line: str) -> dict[str, Any] | None:
    start = line.find("{")
    if start < 0:
        return None
    try:
        value = json.loads(line[start:])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def retry_bucket() -> dict[str, Any]:
    return {"attempts": {}, "retries": 0, "exhausted": 0}


def read_retry_signals(
    paths: list[Path], started: datetime, finished: datetime,
) -> tuple[dict[str, Any], dict[str, Any], int]:
    common = retry_bucket()
    coordinator = retry_bucket()
    observed_lines = 0
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as error:
            fail(f"App structured log를 읽지 못했습니다: {path}: {error}")
        for line in lines:
            event = parse_log_event(line)
            if event is None:
                continue
            timestamp_value = event.get("@timestamp", event.get("timestamp"))
            if timestamp_value is None:
                continue
            timestamp = parse_timestamp(timestamp_value, f"{path.name}.@timestamp")
            if not started <= timestamp <= finished:
                continue
            event_name = event.get("event")
            if event_name not in COORDINATOR_RETRY_EVENTS \
                    and not (isinstance(event_name, str) and RETRY_EVENT_PATTERN.fullmatch(event_name)):
                continue
            reason_code = event.get("reasonCode")
            attempt_value = event.get("attempt")
            if not isinstance(reason_code, str) or attempt_value is None:
                fail(f"retry structured log에 reasonCode·attempt가 없습니다: {path.name}")
            bucket = coordinator if event_name in COORDINATOR_RETRY_EVENTS else common
            attempt = integer(attempt_value, f"{path.name}.attempt")
            key = str(attempt)
            bucket["attempts"][key] = bucket["attempts"].get(key, 0) + 1
            if reason_code.endswith("_EXHAUSTED"):
                bucket["exhausted"] += 1
            else:
                bucket["retries"] += 1
            observed_lines += 1
    return common, coordinator, observed_lines


def values(rows: list[dict[str, str]], field: str, label: str) -> list[float]:
    return [number(row.get(field), f"{label}.{field}") for row in rows]


def maximum(rows: list[dict[str, str]], field: str, label: str) -> float:
    return max(values(rows, field, label))


def delta(rows: list[dict[str, str]], field: str, label: str) -> float:
    samples = values(rows, field, label)
    return max(samples[-1] - samples[0], 0)


def metric_source(path: Path, sample_count: int) -> dict[str, Any]:
    return {"path": path.name, "sha256": sha256(path), "sampleCount": sample_count}


def build_signals(bundle: Path) -> dict[str, Any]:
    manifest, fixture, summary, started, finished = read_manifest(bundle)
    app_log_paths = [bundle / "t3-app-log-app1.log", bundle / "t3-app-log-app2.log"]
    app_metric_paths = [bundle / "t3-metrics-app1.csv", bundle / "t3-metrics-app2.csv"]
    postgres_metric_path = bundle / "t3-metrics-postgres.csv"
    app_rows = [rows_in_window(path, started, finished) for path in app_metric_paths]
    postgres_rows = rows_in_window(postgres_metric_path, started, finished)
    all_app_rows = [row for rows in app_rows for row in rows]
    common, coordinator, observed_lines = read_retry_signals(app_log_paths, started, finished)

    request_count = metric_count(summary, "room_requests")
    failed_request_count = metric_count(summary, "room_unexpected_4xx") \
        + metric_count(summary, "room_server_failures")
    rps = number(metric_values(summary, "http_reqs").get("rate"), "http_reqs.rate")
    outcome_coverage = {category: outcome_values(summary, category) for category in CATEGORIES}

    postgres_query_calls = delta(postgres_rows, "postgresQueryCalls", "postgres")
    postgres_query_time = delta(postgres_rows, "postgresQueryTimeMs", "postgres")
    postgres_shared_hit = delta(postgres_rows, "postgresSharedBuffersHit", "postgres")
    postgres_shared_read = delta(postgres_rows, "postgresSharedBuffersRead", "postgres")
    database = {
        "queryCalls": postgres_query_calls,
        "queryTimeMs": postgres_query_time,
        "transactionCount": maximum(postgres_rows, "postgresTransactionCount", "postgres"),
        "transactionDurationMs": maximum(postgres_rows, "postgresTransactionDurationMs", "postgres"),
        "lockWaitCount": maximum(postgres_rows, "postgresWaitingLocks", "postgres"),
        "activeConnections": maximum(postgres_rows, "postgresConnections", "postgres"),
        "cpuPercent": maximum(postgres_rows, "containerCpuPercent", "postgres"),
    }

    return {
        "schemaVersion": 1,
        "status": "PASS",
        "runId": manifest["runId"],
        "fixtureId": manifest["fixtureId"],
        "scenario": manifest["scenario"],
        "sourceSha": manifest["sourceSha"],
        "targetEnvironment": manifest["targetEnvironment"],
        "condition": manifest["condition"],
        "window": {
            "startedAtUtc": manifest["startedAtUtc"],
            "finishedAtUtc": manifest["finishedAtUtc"],
        },
        "http": {
            "requestCount": request_count,
            "failedRequestCount": failed_request_count,
            "rps": rps,
        },
        "outcomeCoverage": outcome_coverage,
        "tomcat": {
            "activeThreads": maximum(all_app_rows, "tomcatThreadsBusy", "apps"),
            "busyThreads": maximum(all_app_rows, "tomcatThreadsBusy", "apps"),
            "maxThreads": maximum(all_app_rows, "tomcatThreadsMax", "apps"),
        },
        "hikari": {
            "activeConnections": maximum(all_app_rows, "hikariActive", "apps"),
            "idleConnections": maximum(all_app_rows, "hikariIdle", "apps"),
            "pendingThreads": maximum(all_app_rows, "hikariPending", "apps"),
            "maxPoolSize": maximum(all_app_rows, "hikariMax", "apps"),
        },
        "jvm": {
            "heapUsedBytes": maximum(all_app_rows, "jvmHeapUsedBytes", "apps"),
            "cpuPercent": maximum(all_app_rows, "containerCpuPercent", "apps"),
        },
        "postgresql": {
            "cpuPercent": database["cpuPercent"],
            "activeConnections": database["activeConnections"],
            "lockWaitCount": database["lockWaitCount"],
        },
        "query": {
            "callCount": postgres_query_calls,
            "totalTimeMilliseconds": postgres_query_time,
            "sharedBuffersHit": postgres_shared_hit,
            "sharedBuffersRead": postgres_shared_read,
        },
        "database": database,
        "retry": {
            "commonRetrier": common,
            "coordinator": coordinator,
        },
        "sources": {
            "appLogApp1": metric_source(app_log_paths[0], len(app_log_paths[0].read_text(encoding="utf-8").splitlines())),
            "appLogApp2": metric_source(app_log_paths[1], len(app_log_paths[1].read_text(encoding="utf-8").splitlines())),
            "metricsApp1": metric_source(app_metric_paths[0], len(app_rows[0])),
            "metricsApp2": metric_source(app_metric_paths[1], len(app_rows[1])),
            "metricsPostgres": metric_source(postgres_metric_path, len(postgres_rows)),
        },
        "observedStructuredRetryEvents": observed_lines,
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    root.add_argument("--bundle", required=True)
    root.add_argument("--output", required=True)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        result = build_signals(Path(args.bundle))
        output = Path(args.output)
        if output.exists():
            fail(f"resource signals artifact가 이미 있습니다: {output}")
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, SignalError) as error:
        print(f"오류: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
