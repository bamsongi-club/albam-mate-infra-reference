#!/usr/bin/env python3
"""Collect one release-scoped OPS-02 CloudWatch evidence bundle without applying infrastructure."""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PHASES = ("baseline", "slow-request", "db-pool-wait", "recovery")
DEPLOYMENT_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
AWS_REGION = re.compile(r"^[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+$")
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
ROUTE_GROUPS = frozenset({"api", "uploads", "chat_websocket", "other"})
REQUIRED_PROMQL = (
    "http.server.requests",
    "tomcat.threads.busy",
    "tomcat.threads.config.max",
    "hikaricp.connections.pending",
    "hikaricp.connections.max",
    "jvm.memory.used",
    "jvm.memory.max",
)
REQUIRED_PROMQL_RESULTS = REQUIRED_PROMQL + ("http.p50", "http.p95", "http.p99")
REQUIRED_CLASSIC = (
    "albam.host.memory.used_bytes",
    "albam.host.memory.total_bytes",
    "albam.container.memory.used_bytes",
    "albam.container.memory.limit_bytes",
    "albam.postgresql.waiting_locks",
    "albam.redis.ping_latency_milliseconds",
)
CLASSIC_SCOPES = {
    "albam.host.memory.used_bytes": (("app1", "host"), ("app2", "host"), ("postgres", "host"), ("redis", "host")),
    "albam.host.memory.total_bytes": (("app1", "host"), ("app2", "host"), ("postgres", "host"), ("redis", "host")),
    "albam.container.memory.used_bytes": (("app1", "spring"), ("app1", "web"), ("app2", "spring")),
    "albam.container.memory.limit_bytes": (("app1", "spring"), ("app1", "web"), ("app2", "spring")),
    "albam.postgresql.waiting_locks": (("postgres", "postgres"),),
    "albam.redis.ping_latency_milliseconds": (("redis", "redis"),),
}
CLASSIC_METRIC_NAMES = {name: name.replace(".", "_") for name in REQUIRED_CLASSIC}


def parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise ValueError("OPS-02 evidence timestamps must be UTC")
    return parsed


def validate_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schemaVersion") != 1:
        raise ValueError("unsupported manifest schema")
    release = str(manifest.get("release", ""))
    if len(release) != 40 or any(character not in "0123456789abcdef" for character in release):
        raise ValueError("release must be one full lowercase commit SHA")
    for name in ("environment", "stackId"):
        if not DEPLOYMENT_TOKEN.fullmatch(str(manifest.get(name, ""))):
            raise ValueError(f"{name} must be one bounded deployment token")
    started = parse_utc(str(manifest["startedAt"]))
    finished = parse_utc(str(manifest["finishedAt"]))
    if started >= finished:
        raise ValueError("evidence window is empty")
    phases = manifest.get("phases", [])
    if [phase.get("name") for phase in phases] != list(PHASES):
        raise ValueError("phases must preserve baseline -> slow-request -> db-pool-wait -> recovery order")
    previous_finished: datetime | None = None
    for index, phase in enumerate(phases):
        phase_start = parse_utc(str(phase["startedAt"]))
        phase_finish = parse_utc(str(phase["finishedAt"]))
        if index == 0 and phase_start != started:
            raise ValueError("baseline must start the complete evidence window")
        if phase_start >= phase_finish or phase_finish > finished:
            raise ValueError("phase windows must be non-empty inside the evidence window")
        if previous_finished is not None and phase_start < previous_finished:
            raise ValueError("phase windows must be ordered and non-overlapping")
        previous_finished = phase_finish
    if previous_finished != finished:
        raise ValueError("recovery must finish the complete evidence window")


def promql_queries(manifest: dict[str, Any]) -> dict[str, str]:
    stack_id = manifest["stackId"]
    release = manifest["release"]
    selector = f'"stackId"="{stack_id}", "release"="{release}"'
    queries = {name: f'{{"{name}", {selector}}}' for name in REQUIRED_PROMQL}
    queries["http.p50"] = f'histogram_quantile(0.50, {{"http.server.requests", {selector}}})'
    queries["http.p95"] = f'histogram_quantile(0.95, {{"http.server.requests", {selector}}})'
    queries["http.p99"] = f'histogram_quantile(0.99, {{"http.server.requests", {selector}}})'
    return queries


def metric_sql_queries(manifest: dict[str, Any]) -> dict[str, str]:
    stack_id = manifest["stackId"]
    release = manifest["release"]
    result = {}
    for name, scopes in CLASSIC_SCOPES.items():
        cloudwatch_name = CLASSIC_METRIC_NAMES[name]
        for role, service in scopes:
            key = f"{name}:{role}:{service}"
            result[key] = (
                f'SELECT MAX("{cloudwatch_name}") FROM CWAgent '
                f"WHERE \"stackId\" = '{stack_id}' AND \"release\" = '{release}' "
                f"AND \"role\" = '{role}' AND \"service\" = '{service}'"
            )
    return result


def logs_query(manifest: dict[str, Any]) -> str:
    return "\n| ".join((
        "filter event = 'nginx_request_timing'",
        f"filter stackId = '{manifest['stackId']}' and release = '{manifest['release']}'",
        "fields @timestamp, timestamp, method, routeGroup, statusCode, requestTimeSeconds, "
        "upstreamResponseTimeSeconds, upstreamRole, release",
        "sort @timestamp asc",
        "limit 10000",
    ))


def metric_data_as_matrix(response: dict[str, Any], roles: dict[str, str] | None = None) -> dict[str, Any]:
    series = []
    roles = roles or {}
    for result in response.get("MetricDataResults", []):
        role = roles.get(result.get("Id", ""), result.get("Label", ""))
        values = sorted(
            (
                sample_time(timestamp).timestamp(),
                str(value),
            )
            for timestamp, value in zip(result.get("Timestamps", []), result.get("Values", []))
        )
        if role in {"app1", "app2"} and values:
            series.append({"metric": {"@resource.role": role}, "values": values})
    return {
        "status": "success",
        "source": "cloudwatch-metric-data",
        "data": {"resultType": "matrix", "result": series},
    }


def query_app_metric(client: Any, metric_name: str, manifest: dict[str, Any]) -> dict[str, Any]:
    expression = (
        f'SELECT MAX("{metric_name}") FROM CWAgent '
        f"WHERE \"stackId\" = '{manifest['stackId']}' AND \"release\" = '{manifest['release']}' "
        'GROUP BY "role"'
    )
    response = client.get_metric_data(
        MetricDataQueries=[{"Id": "q1", "Expression": expression, "Period": 10, "ReturnData": True}],
        StartTime=parse_utc(manifest["startedAt"]),
        EndTime=parse_utc(manifest["finishedAt"]),
        ScanBy="TimestampAscending",
    )
    return metric_data_as_matrix(response)


def query_http_percentile(client: Any, statistic: str, manifest: dict[str, Any]) -> dict[str, Any]:
    metrics = []
    paginator = client.get_paginator("list_metrics")
    for page in paginator.paginate(
        Namespace="CWAgent",
        MetricName="http.server.requests",
        Dimensions=[
            {"Name": "stackId", "Value": manifest["stackId"]},
            {"Name": "release", "Value": manifest["release"]},
        ],
    ):
        metrics.extend(page.get("Metrics", []))
    queries = []
    roles = {}
    for metric in metrics:
        dimensions = {item["Name"]: item["Value"] for item in metric.get("Dimensions", [])}
        role = dimensions.get("role")
        if role not in {"app1", "app2"}:
            continue
        query_id = f"q{len(queries)}"
        roles[query_id] = role
        queries.append({
            "Id": query_id,
            "MetricStat": {"Metric": metric, "Period": 10, "Stat": statistic},
            "ReturnData": True,
        })
    if not queries or set(roles.values()) != {"app1", "app2"}:
        return {"status": "success", "source": "cloudwatch-metric-data", "data": {"resultType": "matrix", "result": []}}
    response = client.get_metric_data(
        MetricDataQueries=queries,
        StartTime=parse_utc(manifest["startedAt"]),
        EndTime=parse_utc(manifest["finishedAt"]),
        ScanBy="TimestampAscending",
    )
    return metric_data_as_matrix(response, roles)


def query_classic(client: Any, query: str, manifest: dict[str, Any]) -> dict[str, Any]:
    return client.get_metric_data(
        MetricDataQueries=[{"Id": "q1", "Expression": query, "Period": 60, "ReturnData": True}],
        StartTime=parse_utc(manifest["startedAt"]),
        EndTime=parse_utc(manifest["finishedAt"]),
        ScanBy="TimestampAscending",
    )


def query_logs(client: Any, log_group: str, query: str, manifest: dict[str, Any]) -> dict[str, Any]:
    response = client.start_query(
        logGroupName=log_group,
        startTime=int(parse_utc(manifest["startedAt"]).timestamp()),
        endTime=int(parse_utc(manifest["finishedAt"]).timestamp()),
        queryString=query,
        limit=10000,
    )
    query_id = response["queryId"]
    for _attempt in range(60):
        result = client.get_query_results(queryId=query_id)
        if result.get("status") in {"Complete", "Failed", "Cancelled", "Timeout", "Unknown"}:
            return result
        time.sleep(1)
    client.stop_query(queryId=query_id)
    raise TimeoutError("CloudWatch Logs Insights query did not finish in 60 seconds")


def query_alarms(client: Any, contract: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    if contract.get("stackId") != manifest["stackId"]:
        raise ValueError("operations contract stack does not match the OPS-02 manifest")
    names = contract.get("suppressedAlarmNames", [])
    if not isinstance(names, list) or not names or any(not DEPLOYMENT_TOKEN.fullmatch(str(name)) for name in names):
        raise ValueError("operations contract must contain bounded alarm names")
    described = client.describe_alarms(AlarmNames=names)
    history = {
        name: client.describe_alarm_history(
            AlarmName=name,
            HistoryItemType="StateUpdate",
            StartDate=parse_utc(manifest["startedAt"]),
            EndDate=parse_utc(manifest["finishedAt"]),
            MaxRecords=100,
        ).get("AlarmHistoryItems", [])
        for name in names
    }
    return {"expectedAlarmNames": names, "described": described, "history": history}


def has_values(response: dict[str, Any]) -> bool:
    return any(result.get("Values") for result in response.get("MetricDataResults", []))


def promql_has_values(response: dict[str, Any]) -> bool:
    return response.get("status") == "success" and bool(response.get("data", {}).get("result"))


def sample_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("sample timestamp must include a UTC offset")
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("sample timestamp must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def phase_window(manifest: dict[str, Any], name: str) -> tuple[datetime, datetime]:
    phase = next(item for item in manifest["phases"] if item["name"] == name)
    return parse_utc(phase["startedAt"]), parse_utc(phase["finishedAt"])


def in_phase(value: Any, manifest: dict[str, Any], name: str) -> bool:
    started, finished = phase_window(manifest, name)
    timestamp = sample_time(value)
    return started <= timestamp < finished


def promql_has_phase_values(response: dict[str, Any], manifest: dict[str, Any], name: str) -> bool:
    return any(
        in_phase(timestamp, manifest, name)
        for series in response.get("data", {}).get("result", [])
        for timestamp, _value in series.get("values", [])
    )


def promql_has_phase_role_values(
    response: dict[str, Any], manifest: dict[str, Any], phase: str, role: str
) -> bool:
    return any(
        (series.get("metric", {}).get("@resource.role") == role)
        and any(in_phase(timestamp, manifest, phase) for timestamp, _value in series.get("values", []))
        for series in response.get("data", {}).get("result", [])
    )


def classic_has_phase_values(response: dict[str, Any], manifest: dict[str, Any], name: str) -> bool:
    return any(
        in_phase(timestamp, manifest, name)
        for result in response.get("MetricDataResults", [])
        for timestamp in result.get("Timestamps", [])
    )


def ordered_pending_recovery(response: dict[str, Any], manifest: dict[str, Any] | None = None) -> bool:
    for series in response.get("data", {}).get("result", []):
        values = [(float(timestamp), float(value)) for timestamp, value in series.get("values", [])]
        if manifest is None:
            saturated = [(timestamp, value) for timestamp, value in values if value >= 1.0]
            recovered = [(timestamp, value) for timestamp, value in values if value == 0.0]
        else:
            saturated = [
                (timestamp, value)
                for timestamp, value in values
                if value >= 1.0 and in_phase(timestamp, manifest, "db-pool-wait")
            ]
            recovered = [
                (timestamp, value)
                for timestamp, value in values
                if value == 0.0 and in_phase(timestamp, manifest, "recovery")
            ]
        saturation_at = saturated[0][0] if saturated else None
        if saturation_at is not None and any(timestamp > saturation_at for timestamp, _value in recovered):
            return True
    return False


def log_rows(response: dict[str, Any]) -> list[dict[str, str]]:
    return [{field["field"]: field.get("value", "") for field in row} for row in response.get("results", [])]


def rows_in_phase(rows: list[dict[str, str]], manifest: dict[str, Any], name: str) -> list[dict[str, str]]:
    result = []
    for row in rows:
        try:
            if in_phase(row.get("timestamp") or row.get("@timestamp"), manifest, name):
                result.append(row)
        except (TypeError, ValueError):
            continue
    return result


def is_successful_request(row: dict[str, str]) -> bool:
    try:
        return 200 <= int(row.get("statusCode", 0)) < 400
    except (TypeError, ValueError):
        return False


def upstream_latency_median(
    rows: list[dict[str, str]], manifest: dict[str, Any], phase: str, upstream_role: str
) -> float | None:
    values = []
    for row in rows_in_phase(rows, manifest, phase):
        if row.get("upstreamRole") != upstream_role:
            continue
        try:
            values.append(float(row["upstreamResponseTimeSeconds"]))
        except (KeyError, TypeError, ValueError):
            continue
    return statistics.median(values) if values else None


def upstream_latency_summary(rows: list[dict[str, str]], manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    summary = {}
    for phase in ("baseline", "slow-request", "recovery"):
        values = []
        for row in rows_in_phase(rows, manifest, phase):
            if row.get("upstreamRole") != "app2":
                continue
            try:
                values.append(float(row["upstreamResponseTimeSeconds"]))
            except (KeyError, TypeError, ValueError):
                continue
        summary[phase] = {
            "app2SampleCount": len(values),
            "app2MedianUpstreamResponseTimeSeconds": statistics.median(values) if values else None,
        }
    return summary


def validate_results(
    manifest: dict[str, Any], promql: dict[str, dict[str, Any]], classic: dict[str, dict[str, Any]],
    logs: dict[str, Any], alarms: dict[str, Any]
) -> list[str]:
    invalid = [
        f"missing PromQL data: {name}"
        for name in REQUIRED_PROMQL_RESULTS
        if not promql_has_values(promql[name])
    ]
    invalid.extend(f"missing classic metric data: {name}" for name, response in classic.items() if not has_values(response))
    for phase in PHASES:
        invalid.extend(
            f"missing {phase} PromQL samples: {name}"
            for name in REQUIRED_PROMQL_RESULTS
            if not promql_has_phase_values(promql[name], manifest, phase)
        )
        invalid.extend(
            f"missing {phase} {role} PromQL samples: {name}"
            for name in REQUIRED_PROMQL_RESULTS
            for role in ("app1", "app2")
            if not promql_has_phase_role_values(promql[name], manifest, phase, role)
        )
        invalid.extend(
            f"missing {phase} classic metric samples: {name}"
            for name, response in classic.items()
            if not classic_has_phase_values(response, manifest, phase)
        )
    if not ordered_pending_recovery(promql["hikaricp.connections.pending"], manifest):
        invalid.append("Hikari pending did not preserve db-pool-wait >=1 then recovery 0 on one series")
    rows = log_rows(logs)
    if not rows:
        invalid.append("sanitized Nginx timing query returned no rows")
    for row in rows:
        try:
            status_code = int(row.get("statusCode", 0))
        except (TypeError, ValueError):
            status_code = 0
        if (
            row.get("release") != manifest["release"]
            or row.get("upstreamRole") not in {"app1", "app2"}
            or row.get("method") not in HTTP_METHODS
            or row.get("routeGroup") not in ROUTE_GROUPS
            or not 100 <= status_code <= 599
        ):
            invalid.append("Nginx timing row escaped the fixed release/method/route/App1/App2 contract")
            break
    if not rows_in_phase(rows, manifest, "slow-request"):
        invalid.append("slow-request phase has no sanitized Nginx request sample")
    recovery_rows = rows_in_phase(rows, manifest, "recovery")
    if not any(is_successful_request(row) for row in recovery_rows):
        invalid.append("recovery phase has no successful follow-up request")
    baseline_app2 = upstream_latency_median(rows, manifest, "baseline", "app2")
    slow_app2 = upstream_latency_median(rows, manifest, "slow-request", "app2")
    recovery_app2 = upstream_latency_median(rows, manifest, "recovery", "app2")
    if None in {baseline_app2, slow_app2, recovery_app2}:
        invalid.append("baseline, slow-request, and recovery require App2 upstream latency samples")
    else:
        assert baseline_app2 is not None and slow_app2 is not None and recovery_app2 is not None
        if slow_app2 < baseline_app2 + 0.25:
            invalid.append("controlled App2 delay did not increase median upstream latency by at least 250ms")
        if recovery_app2 > baseline_app2 + 0.15:
            invalid.append("App2 median upstream latency did not recover within 150ms of baseline")
    latency_summary = upstream_latency_summary(rows, manifest)
    minimum_samples = {"baseline": 15, "slow-request": 30, "recovery": 15}
    for phase, minimum in minimum_samples.items():
        count = latency_summary[phase]["app2SampleCount"]
        if count < minimum:
            invalid.append(f"{phase} App2 latency samples are {count}; at least {minimum} are required")
    expected_alarms = set(alarms.get("expectedAlarmNames", []))
    described_alarms = {
        alarm.get("AlarmName")
        for alarm in alarms.get("described", {}).get("MetricAlarms", [])
        if alarm.get("AlarmName")
    }
    missing_alarms = sorted(expected_alarms - described_alarms)
    if not expected_alarms:
        invalid.append("operations contract did not provide alarm evidence scope")
    if missing_alarms:
        invalid.append("missing CloudWatch alarm state: " + ", ".join(missing_alarms))
    return invalid


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--log-group", required=True)
    parser.add_argument("--operations-contract", required=True)
    args = parser.parse_args()

    if not AWS_REGION.fullmatch(args.region):
        raise ValueError("region must be one AWS region identifier")

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    operations_contract = json.loads(Path(args.operations_contract).read_text(encoding="utf-8"))
    validate_manifest(manifest)
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    query_contract = {
        "promql": promql_queries(manifest),
        "metricSql": metric_sql_queries(manifest),
        "logsInsights": logs_query(manifest),
        "alarmNames": operations_contract.get("suppressedAlarmNames", []),
    }
    (output / "queries.json").write_text(json.dumps(query_contract, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    import boto3

    cloudwatch = boto3.client("cloudwatch", region_name=args.region)
    promql = {name: query_app_metric(cloudwatch, name, manifest) for name in REQUIRED_PROMQL}
    promql.update({
        "http.p50": query_http_percentile(cloudwatch, "p50", manifest),
        "http.p95": query_http_percentile(cloudwatch, "p95", manifest),
        "http.p99": query_http_percentile(cloudwatch, "p99", manifest),
    })
    classic = {
        name: query_classic(cloudwatch, query, manifest)
        for name, query in query_contract["metricSql"].items()
    }
    logs = query_logs(
        boto3.client("logs", region_name=args.region), args.log_group, query_contract["logsInsights"], manifest
    )
    alarms = query_alarms(cloudwatch, operations_contract, manifest)
    invalid = validate_results(manifest, promql, classic, logs, alarms)
    validation_summary = {"app2Latency": upstream_latency_summary(log_rows(logs), manifest)}
    bundle = {
        "status": "VALID" if not invalid else "INVALID",
        "invalidReasons": invalid,
        "manifest": manifest,
        "promql": promql,
        "classic": classic,
        "logs": logs,
        "alarms": alarms,
        "validationSummary": validation_summary,
    }
    (output / "ops02-evidence.json").write_text(json.dumps(bundle, default=str, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0 if not invalid else 3


if __name__ == "__main__":
    raise SystemExit(main())
