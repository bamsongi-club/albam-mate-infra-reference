"""Aggregate real T3 resource observations for one ROOM k6 run.

The input files are fetched from the deployed App/PostgreSQL nodes and are
filtered by the UTC window recorded by the remote k6 manifest.  Missing
samples, collector errors, malformed timestamps, or missing required fields
make this command fail; no PASS artifact is written in those cases.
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
SHA256_PATTERN = re.compile(r"^[a-f0-9]{64}$")


class SignalError(ValueError):
    """The T3 resource evidence is incomplete or inconsistent."""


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


def parse_timestamp(value: str, label: str) -> datetime:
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


def summary_values(summary: dict[str, Any], category: str) -> dict[str, Any]:
    metric_name = f"room_request_duration{{outcome:{category}}}"
    metric = summary.get("metrics", {}).get(metric_name)
    if not isinstance(metric, dict):
        fail(f"summary에 {metric_name}이 없습니다.")
    values = metric.get("values", metric)
    if not isinstance(values, dict):
        fail(f"summary의 {metric_name} values가 없습니다.")
    count = integer(values.get("count"), f"{metric_name}.count")
    result = {"p50": values.get("p50", values.get("med")),
              "p95": values.get("p95", values.get("p(95)")),
              "p99": values.get("p99", values.get("p(99)")),
              "max": values.get("max"),
              "count": count}
    if count == 0:
        if any(result[name] is not None for name in ("p50", "p95", "p99", "max")):
            fail(f"{metric_name} 무표본 통계는 null이어야 합니다.")
    else:
        for name in ("p50", "p95", "p99", "max"):
            result[name] = number(result[name], f"{metric_name}.{name}")
    return result


def read_manifest(bundle: Path) -> tuple[dict[str, Any], dict[str, Any], datetime, datetime]:
    manifest = read_json(bundle / "run-manifest.json", "run manifest")
    fixture = read_json(bundle / "fixture.json", "fixture")
    summary = read_json(bundle / "k6-summary.json", "k6 summary")
    if manifest.get("schemaVersion") != 2 or manifest.get("runState") != "COMPLETED" \
            or manifest.get("completed") is not True or manifest.get("scenario") != "t3":
        fail("완료된 T3 run-manifest.json이 필요합니다.")
    if manifest.get("fixtureId") != fixture.get("fixtureId") \
            or manifest.get("runId") != fixture.get("options", {}).get("runId") \
            or manifest.get("condition") != fixture.get("options"):
        fail("run-manifest.json과 fixture identity·condition이 다릅니다.")
    summary_path = bundle / "k6-summary.json"
    if manifest.get("summaryFile") != "k6-summary.json" \
            or manifest.get("summarySha256") != sha256(summary_path):
        fail("k6-summary.json digest가 run-manifest.json과 다릅니다.")
    fixture_path = bundle / "fixture.json"
    if manifest.get("fixtureSha256") != sha256(fixture_path):
        fail("fixture.json digest가 run-manifest.json과 다릅니다.")
    started = parse_timestamp(manifest.get("startedAtUtc"), "startedAtUtc")
    finished = parse_timestamp(manifest.get("finishedAtUtc"), "finishedAtUtc")
    if finished < started:
        fail("run-manifest.json의 finishedAtUtc가 startedAtUtc보다 빠릅니다.")
    return manifest, summary, started, finished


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


def read_retry_signals(paths: list[Path], started: datetime, finished: datetime) -> tuple[dict[str, Any], dict[str, Any], int]:
    common = retry_bucket()
    coordinator = retry_bucket()
    observed_lines = 0
    coordinator_events = {
        "room_waitlist_registration_retry",
        "room_waitlist_registration_retry_exhausted",
    }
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
            reason_code = event.get("reasonCode")
            attempt_value = event.get("attempt")
            if event_name not in coordinator_events \
                    and not (isinstance(event_name, str) and event_name.endswith("_retry")):
                continue
            if not isinstance(reason_code, str) or attempt_value is None:
                fail(f"retry structured log에 reasonCode·attempt가 없습니다: {path.name}")
            bucket = coordinator if event_name in coordinator_events else common
            attempt = integer(attempt_value, f"{path.name}.attempt")
            key = str(attempt)
            bucket["attempts"][key] = bucket["attempts"].get(key, 0) + 1
            if reason_code.endswith("_EXHAUSTED"):
                bucket["exhausted"] += 1
            else:
                bucket["retries"] += 1
            observed_lines += 1
    return common, coordinator, observed_lines


def metric_source(path: Path, rows: list[dict[str, str]]) -> dict[str, Any]:
    return {"path": path.name, "sha256": sha256(path), "sampleCount": len(rows)}


def aggregate_database(rows: list[dict[str, str]]) -> dict[str, float]:
    query_calls = [number(row.get("postgresQueryCalls"), "postgresQueryCalls") for row in rows]
    query_time = [number(row.get("postgresQueryTimeMs"), "postgresQueryTimeMs") for row in rows]
    transaction_count = [number(row.get("postgresTransactionCount"), "postgresTransactionCount") for row in rows]
    transaction_duration = [
        number(row.get("postgresTransactionDurationMs"), "postgresTransactionDurationMs") for row in rows
    ]
    lock_wait = [number(row.get("postgresWaitingLocks"), "postgresWaitingLocks") for row in rows]
    return {
        "queryCalls": max(query_calls[-1] - query_calls[0], 0),
        "queryTimeMs": max(query_time[-1] - query_time[0], 0),
        "transactionCount": max(transaction_count),
        "transactionDurationMs": max(transaction_duration),
        "lockWaitCount": max(lock_wait),
    }


def aggregate_connection(rows: list[dict[str, str]]) -> dict[str, float | int]:
    pending = [number(row.get("hikariPending"), "hikariPending") for row in rows]
    active = [number(row.get("hikariActive"), "hikariActive") for row in rows]
    return {
        "hikariPendingMax": max(pending),
        "hikariPendingSamples": len(pending),
        "hikariActiveMax": max(active),
        "hikariActiveSamples": len(active),
    }


def build_signals(bundle: Path) -> dict[str, Any]:
    manifest, summary, started, finished = read_manifest(bundle)
    coverage = {category: summary_values(summary, category) for category in CATEGORIES}
    app_log_paths = [bundle / "t3-app-log-app1.log", bundle / "t3-app-log-app2.log"]
    app_metric_paths = [bundle / "t3-metrics-app1.csv", bundle / "t3-metrics-app2.csv"]
    postgres_metric_path = bundle / "t3-metrics-postgres.csv"
    app_rows = [rows_in_window(path, started, finished) for path in app_metric_paths]
    postgres_rows = rows_in_window(postgres_metric_path, started, finished)
    common, coordinator, observed_lines = read_retry_signals(app_log_paths, started, finished)
    all_app_rows = [row for rows in app_rows for row in rows]
    sources = {
        "appLogApp1": {"path": app_log_paths[0].name, "sha256": sha256(app_log_paths[0]), "sampleCount": len(app_log_paths[0].read_text(encoding="utf-8").splitlines())},
        "appLogApp2": {"path": app_log_paths[1].name, "sha256": sha256(app_log_paths[1]), "sampleCount": len(app_log_paths[1].read_text(encoding="utf-8").splitlines())},
        "metricsApp1": metric_source(app_metric_paths[0], app_rows[0]),
        "metricsApp2": metric_source(app_metric_paths[1], app_rows[1]),
        "metricsPostgres": metric_source(postgres_metric_path, postgres_rows),
    }
    return {
        "schemaVersion": 1,
        "status": "PASS",
        "runId": manifest["runId"],
        "fixtureId": manifest["fixtureId"],
        "scenario": "t3",
        "condition": manifest["condition"],
        "window": {
            "startedAtUtc": manifest["startedAtUtc"],
            "finishedAtUtc": manifest["finishedAtUtc"],
        },
        "outcomeCoverage": coverage,
        "retry": {"commonRetrier": common, "coordinator": coordinator},
        "database": aggregate_database(postgres_rows),
        "connection": aggregate_connection(all_app_rows),
        "sources": sources,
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
            fail(f"T3 signals artifact가 이미 있습니다: {output}")
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, SignalError) as error:
        print(f"오류: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
