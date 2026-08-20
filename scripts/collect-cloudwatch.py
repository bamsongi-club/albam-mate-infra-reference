#!/usr/bin/env python3
"""Download raw CloudWatch metrics for one fixed performance Run."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def output_value(outputs, name):
    value = outputs[name]
    return value.get("value") if isinstance(value, dict) and "value" in value else value


def metric_query(query_id, namespace, metric_name, instance_id, period, stat, stack_id=None, metric_role=None):
    dimensions = [{"Name": "InstanceId", "Value": instance_id}]
    if stack_id is not None:
        dimensions.extend([
            {"Name": "StackId", "Value": stack_id},
            {"Name": "Role", "Value": metric_role},
        ])
    return {
        "Id": query_id,
        "Label": query_id,
        "ReturnData": True,
        "MetricStat": {
            "Metric": {
                "Namespace": namespace,
                "MetricName": metric_name,
                "Dimensions": dimensions,
            },
            "Period": period,
            "Stat": stat,
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--terraform-output", required=True)
    parser.add_argument("--region", required=True)
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    outputs = json.loads(Path(args.terraform_output).read_text(encoding="utf-8"))
    stack_id = manifest["stackId"]
    app_ids = output_value(outputs, "app_instance_ids")
    roles = {
        "app1": (app_ids["app-a"], "app-a"),
        "app2": (app_ids["app-b"], "app-b"),
        "postgres": (output_value(outputs, "postgres_instance_id"), "postgres"),
        "redis": (output_value(outputs, "redis_instance_id"), "redis"),
        "load_generator": (output_value(outputs, "load_generator_instance_id"), "load-generator"),
    }
    queries = []
    for index, (role, (instance_id, metric_role)) in enumerate(roles.items()):
        queries.append(metric_query(f"cpu_{index}", "AWS/EC2", "CPUUtilization", instance_id, 60, "Average"))
        queries.append(metric_query(
            f"mem_{index}", "CWAgent", "mem_used_percent", instance_id, 10, "Average", stack_id, metric_role))
        if role != "load_generator":
            queries.append(metric_query(
                f"credit_{index}", "AWS/EC2", "CPUCreditBalance", instance_id, 300, "Minimum"))

    start = parse_time(manifest["startedAt"]) - timedelta(minutes=5)
    end = parse_time(manifest["finishedAt"]) + timedelta(minutes=5)
    request = {
        "MetricDataQueries": queries,
        "StartTime": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "EndTime": end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ScanBy": "TimestampAscending",
    }
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as request_file:
        json.dump(request, request_file)
        request_path = request_file.name
    try:
        raw = ""
        for attempt in range(4):
            raw = subprocess.check_output([
                "aws", "cloudwatch", "get-metric-data",
                "--region", args.region,
                "--cli-input-json", f"file://{request_path}",
                "--output", "json",
            ], text=True)
            response = json.loads(raw)
            values_by_id = {
                item["Id"]: item.get("Values", [])
                for item in response.get("MetricDataResults", [])
            }
            required_ids = [f"cpu_{index}" for index in range(len(roles))]
            required_ids.extend(f"credit_{index}" for index in range(len(roles) - 1))
            if all(values_by_id.get(query_id) for query_id in required_ids):
                break
            if attempt < 3:
                time.sleep(15)
    finally:
        Path(request_path).unlink(missing_ok=True)
    raw_path = run_dir / "cloudwatch-raw.json"
    raw_path.write_text(raw, encoding="utf-8")
    response = json.loads(raw)
    by_id = {item["Id"]: item for item in response.get("MetricDataResults", [])}
    summary = {"roles": {}, "window": {"start": request["StartTime"], "end": request["EndTime"]}}
    for index, (role, (instance_id, _metric_role)) in enumerate(roles.items()):
        role_summary = {"instanceId": instance_id}
        for label, query_id in (("cpuUtilization", f"cpu_{index}"), ("memoryUsedPercent", f"mem_{index}")):
            result = by_id.get(query_id, {})
            role_summary[label] = {
                "timestamps": result.get("Timestamps", []),
                "values": result.get("Values", []),
                "statusCode": result.get("StatusCode"),
            }
        if role != "load_generator":
            result = by_id.get(f"credit_{index}", {})
            values = result.get("Values", [])
            role_summary["cpuCreditBalance"] = {
                "timestamps": result.get("Timestamps", []),
                "values": values,
                "start": values[0] if values else None,
                "end": values[-1] if values else None,
                "statusCode": result.get("StatusCode"),
            }
        summary["roles"][role] = role_summary
    (run_dir / "cloudwatch-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
