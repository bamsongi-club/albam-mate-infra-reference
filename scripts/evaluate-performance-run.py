#!/usr/bin/env python3
"""Classify a collected Run as PASS, FAIL, or INVALID and write human-readable evidence."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path


INVALID_METRIC_PARTS = ("setup_failures", "profile_violations", "resolved_browsing_vus", "resolved_vus")
AUTH_TIMER_PREFIXES = ("RequestLimit", "UserLookup", "BcryptPermit", "BcryptVerify", "SessionSave")


def percentile(values, quantile):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(quantile * len(ordered)) - 1))
    return ordered[index]


def load_json(path, invalid, label):
    if not path.exists():
        invalid.append(f"필수 {label} 누락: {path.name}")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        invalid.append(f"{label} 파싱 실패: {error}")
        return None


def operator_invalid_reasons(run_dir, invalid):
    path = run_dir / "operator-invalid.json"
    if not path.exists():
        return
    document = load_json(path, invalid, "operator invalid") or {}
    reasons = document.get("reasons")
    if not isinstance(reasons, list) or not reasons or any(
            not isinstance(reason, str) or not reason.strip() for reason in reasons):
        invalid.append("operator-invalid.json reasons는 비어 있지 않은 문자열 배열이어야 함")
        return
    invalid.extend(f"운영자 무효 판정: {reason.strip()}" for reason in reasons)


def threshold_failures(summary):
    failures = []
    for metric_name, metric in (summary or {}).get("metrics", {}).items():
        for expression, result in metric.get("thresholds", {}).items():
            failed = result.get("ok") is False if isinstance(result, dict) else result is True
            if failed:
                failures.append({"metric": metric_name, "expression": expression})
    return failures


OPS02_OPTIONAL_COLLECTION_ERROR_PREFIXES = tuple(
    f"auth{stage}{statistic}:"
    for stage in ("requestLimit", "userLookup", "bcryptPermit", "bcryptVerify", "sessionSave")
    for statistic in ("Count", "TotalSeconds", "MaxSeconds")
)


def read_metric_csv(path, role, invalid, ignored_error_prefixes=(), strict_collection_errors=False):
    if not path.exists():
        invalid.append(f"15초 {role} CSV 누락")
        return []
    with path.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    if len(rows) < 2:
        invalid.append(f"15초 {role} 표본 부족: {len(rows)}")
    errors = []
    for row in rows:
        recorded = row.get("collectionErrors", "")
        if not recorded:
            continue
        unexpected = [
            error for error in recorded.split(";")
            if error and not error.startswith(tuple(ignored_error_prefixes))
        ]
        if unexpected:
            errors.append(";".join(unexpected))
    if errors and strict_collection_errors:
        invalid.append(f"{role} 예상 밖 수집 오류: {len(errors)}/{len(rows)}")
    elif rows and len(errors) / len(rows) > 0.2:
        invalid.append(f"{role} 수집 오류 비율 20% 초과: {len(errors)}/{len(rows)}")
    required = {
        "app1": ["jvmHeapUsedBytes", "jvmThreadsLive", "tomcatThreadsBusy", "hikariActive"],
        "app2": ["jvmHeapUsedBytes", "jvmThreadsLive", "tomcatThreadsBusy", "hikariActive"],
        "postgres": ["postgresConnections", "postgresActive", "postgresWaitingLocks"],
        "redis": ["redisUsedMemoryBytes", "redisConnectedClients", "redisOpsPerSecond"],
        "load-generator": ["hostCpuPercent", "hostMemAvailableBytes"],
    }[role]
    for field in required:
        if rows and not any(row.get(field) not in (None, "") for row in rows):
            invalid.append(f"{role} 필수 지표 누락: {field}")
    return rows


def sustained_generator_saturation(rows):
    consecutive = 0
    for row in rows:
        try:
            saturated = float(row.get("hostCpuPercent") or 0) >= 90.0
        except ValueError:
            saturated = False
        consecutive = consecutive + 1 if saturated else 0
        if consecutive >= 4:
            return True
    return False


def parse_relay_logs(paths):
    delivery_delays = []
    batches = []
    event_pattern = re.compile(r"deliveryDelayMs=(\d+)")
    batch_pattern = re.compile(
        r"claimedCount=(\d+) processedCount=(\d+) retryScheduledCount=(\d+) "
        r"failedCount=(\d+) durationMs=(\d+) oldestProcessableAgeMs=(null|\d+)")
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            event = event_pattern.search(line)
            if event:
                delivery_delays.append(int(event.group(1)))
            batch = batch_pattern.search(line)
            if batch:
                batches.append({
                    "claimedCount": int(batch.group(1)),
                    "processedCount": int(batch.group(2)),
                    "retryScheduledCount": int(batch.group(3)),
                    "failedCount": int(batch.group(4)),
                    "durationMs": int(batch.group(5)),
                    "oldestProcessableAgeMs": None if batch.group(6) == "null" else int(batch.group(6)),
                })
    return delivery_delays, batches


def measurement_p95(summary):
    result = {}
    for metric_name, metric in (summary or {}).get("metrics", {}).items():
        value = metric.get("p(95)")
        if value is None:
            value = metric.get("values", {}).get("p(95)")
        if value is not None and ("phase:measurement" in metric_name or "auth_capacity_completed_duration" in metric_name):
            result[metric_name] = value
    return result


def compare_baseline(current, baseline, failures):
    for metric_name, value in current.items():
        baseline_value = baseline.get(metric_name)
        if baseline_value is not None and baseline_value > 0 and value >= baseline_value * 2:
            failures.append(
                f"측정 p95가 1× 대비 2배 이상: {metric_name} current={value} baseline={baseline_value}")


def numeric_values(rows, field):
    result = []
    for row in rows:
        value = row.get(field)
        if value in (None, ""):
            continue
        try:
            result.append(float(value))
        except (TypeError, ValueError):
            continue
    return result


def auth_stage_timer_summary(metric_rows, invalid, required):
    summary = {}
    for prefix in AUTH_TIMER_PREFIXES:
        count_field = f"auth{prefix}Count"
        total_field = f"auth{prefix}TotalSeconds"
        max_field = f"auth{prefix}MaxSeconds"
        if required:
            for role in ("app1", "app2"):
                rows = metric_rows[role]
                for field in (count_field, total_field, max_field):
                    if rows and not any(row.get(field) not in (None, "") for row in rows):
                        invalid.append(f"{role} 인증 단계 Timer 누락: {field}")
        count = sum(
            cumulative_delta(metric_rows[role], count_field) or 0 for role in ("app1", "app2"))
        total_seconds = sum(
            cumulative_delta(metric_rows[role], total_field) or 0 for role in ("app1", "app2"))
        maximums = [
            value
            for role in ("app1", "app2")
            for value in numeric_values(metric_rows[role], max_field)
        ]
        summary[prefix[0].lower() + prefix[1:]] = {
            "countDelta": count,
            "totalSecondsDelta": round(total_seconds, 6),
            "meanSeconds": round(total_seconds / count, 6) if count > 0 else None,
            "maxSeconds": max(maximums, default=None),
        }
    return summary


def cumulative_delta(rows, field):
    values = numeric_values(rows, field)
    return max(0, values[-1] - values[0]) if len(values) >= 2 else None


def redis_diagnostic_summary(run_dir, metric_rows, invalid):
    required_files = [run_dir / f"diagnostics-{role}.jsonl" for role in (
        "app1", "app2", "postgres", "redis", "load-generator")]
    for path in required_files:
        if not path.exists():
            invalid.append(f"Redis 진단 시계열 누락: {path.name}")
    classification = load_json(
        run_dir / "redis-failure-classification.json", invalid, "Redis failure classification") or {}
    redis_rows = metric_rows["redis"]
    app_rows = metric_rows["app1"] + metric_rows["app2"]
    return {
        "acceptedConnectionDelta": cumulative_delta(redis_rows, "redisTotalConnectionsReceived"),
        "commandDelta": cumulative_delta(redis_rows, "redisTotalCommandsProcessed"),
        "errorReplyDelta": cumulative_delta(redis_rows, "redisTotalErrorReplies"),
        "rejectedConnectionDelta": cumulative_delta(redis_rows, "redisRejectedConnections"),
        "maxRedisConnectedClients": max(numeric_values(redis_rows, "redisConnectedClients"), default=None),
        "maxAppRedisTimeWait": max(numeric_values(app_rows, "hostRedisTcpTimeWait"), default=None),
        "maxAppWorkloadRedisTimeWait": max(
            numeric_values(app_rows, "workloadRedisTcpTimeWait"), default=None),
        "maxAppConntrackCount": max(numeric_values(app_rows, "hostConntrackCount"), default=None),
        "minAppConntrackMax": min(numeric_values(app_rows, "hostConntrackMax"), default=None),
        "maxRedisConntrackCount": max(numeric_values(redis_rows, "hostConntrackCount"), default=None),
        "minRedisConntrackMax": min(numeric_values(redis_rows, "hostConntrackMax"), default=None),
        "maxRedisListenOverflows": max(numeric_values(redis_rows, "hostListenOverflows"), default=None),
        "maxRedisListenDrops": max(numeric_values(redis_rows, "hostListenDrops"), default=None),
        "failureClassification": classification,
    }


def compare_redis_diagnostic_baseline(current, baseline_dir, invalid, failures):
    baseline_judgment = load_json(
        baseline_dir / "judgment.json", invalid, "Redis diagnostic baseline judgment") or {}
    baseline = baseline_judgment.get("redisDiagnostic", {})
    baseline_delta = baseline.get("acceptedConnectionDelta")
    current_delta = current.get("acceptedConnectionDelta")
    if not isinstance(baseline_delta, (int, float)) or baseline_delta <= 0:
        invalid.append("Redis 진단 기준 Run의 accepted connection delta가 양수가 아님")
        return None
    if not isinstance(current_delta, (int, float)):
        invalid.append("Redis 진단 후보 Run의 accepted connection delta가 숫자가 아님")
        return None
    reduction = 1 - current_delta / baseline_delta
    if reduction < 0.9:
        failures.append(f"Redis 수락 연결 증가량 감소가 90% 미만: {reduction * 100:.2f}%")
    connect_timeouts = current.get("failureClassification", {}).get("total", {}).get(
        "connectTimeoutStackTraceOccurrences")
    if connect_timeouts not in (0, None):
        failures.append(f"Redis connect timeout stack trace가 남음: {connect_timeouts}")
    return {
        "baselineRunId": baseline_judgment.get("runId"),
        "baselineAcceptedConnectionDelta": baseline_delta,
        "currentAcceptedConnectionDelta": current_delta,
        "acceptedConnectionReductionPercent": round(reduction * 100, 3),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--baseline-dir")
    args = parser.parse_args()
    run_dir = Path(args.run_dir)
    invalid = []
    failures = []
    operator_invalid_reasons(run_dir, invalid)

    manifest = load_json(run_dir / "manifest.json", invalid, "manifest") or {}
    summary = load_json(run_dir / "k6-summary.json", invalid, "k6 summary") or {}
    scenario = manifest.get("scenario", "unknown")
    is_capacity = scenario in {
        "mixed-load-capacity.js", "auth-capacity.js", "notification-polling-capacity.js",
        "notification-fanout-capacity.js", "redis-session-diagnostic.js",
    }
    if manifest.get("startedAt") and manifest.get("finishedAt"):
        started_at = datetime.fromisoformat(manifest["startedAt"].replace("Z", "+00:00"))
        phases = {
            "runStartedAt": manifest["startedAt"],
            "runFinishedAt": manifest["finishedAt"],
        }
        if scenario == "mixed-load-capacity.js":
            phases.update({
                "warmupStartedAt": manifest["startedAt"],
                "measurementStartedAt": (started_at + timedelta(seconds=120)).isoformat(),
                "measurementFinishedAt": (started_at + timedelta(seconds=720)).isoformat(),
                "observationFinishedAt": (started_at + timedelta(seconds=900)).isoformat(),
            })
        elif scenario == "redis-session-diagnostic.js":
            phases.update({
                "warmupStartedAt": manifest["startedAt"],
                "measurementStartedAt": (started_at + timedelta(seconds=60)).isoformat(),
                "measurementFinishedAt": (started_at + timedelta(seconds=360)).isoformat(),
                "observationFinishedAt": (started_at + timedelta(seconds=420)).isoformat(),
            })
        else:
            phases.update({
                "measurementStartedAt": manifest["startedAt"],
                "measurementFinishedAt": manifest["finishedAt"],
            })
        (run_dir / "phase-timestamps.json").write_text(
            json.dumps(phases, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    for role in ("app1", "app2"):
        settings = load_json(run_dir / f"effective-settings-{role}.json", invalid, f"{role} effective settings")
        if settings and not settings.get("verified"):
            invalid.append(f"{role} 실효 설정 또는 image revision 불일치")

    metric_rows = {}
    for role in ("app1", "app2", "postgres", "redis", "load-generator"):
        ignored_error_prefixes = (
            OPS02_OPTIONAL_COLLECTION_ERROR_PREFIXES
            if scenario == "ops02-latency-saturation.js" and role in {"app1", "app2"}
            else ()
        )
        metric_rows[role] = read_metric_csv(
            run_dir / f"metrics-{role}.csv", role, invalid, ignored_error_prefixes,
            strict_collection_errors=scenario == "ops02-latency-saturation.js")
    auth_stage_timers = auth_stage_timer_summary(metric_rows, invalid, is_capacity)
    if sustained_generator_saturation(metric_rows["load-generator"]):
        invalid.append("부하 발생기 CPU가 4개 연속 15초 표본에서 90% 이상")

    cloudwatch = load_json(run_dir / "cloudwatch-summary.json", invalid, "CloudWatch summary") or {}
    if is_capacity:
        for role in ("app1", "app2", "postgres", "redis"):
            credit = cloudwatch.get("roles", {}).get(role, {}).get("cpuCreditBalance", {})
            if credit.get("start") is None or credit.get("end") is None:
                invalid.append(f"{role} CPU credit 시작·종료 값 누락")

    postgres = load_json(run_dir / "postgres-diagnostics.json", invalid, "PostgreSQL diagnostics") or {}
    if postgres:
        try:
            if int(postgres.get("processableOutboxCount", 0)) > 0 and float(postgres.get("oldestProcessableAgeMs", 0)) > 60000:
                failures.append("oldestProcessableAgeMs가 60초를 넘고 관찰 종료에도 backlog가 수렴하지 않음")
        except (TypeError, ValueError):
            invalid.append("PostgreSQL relay 최종 상태 값이 숫자가 아님")
    for required in ("postgres-top-queries.json", "redis-info.txt", "cloudwatch-raw.json", "infra-source.json", "infra-dirty.patch"):
        if not (run_dir / required).exists():
            invalid.append(f"결과 bundle 필수 파일 누락: {required}")

    threshold_failures_found = threshold_failures(summary)
    for failure in threshold_failures_found:
        if any(part in failure["metric"] for part in INVALID_METRIC_PARTS):
            invalid.append(f"측정 준비/프로파일 임계 실패: {failure['metric']} {failure['expression']}")
        else:
            failures.append(f"성능 임계 실패: {failure['metric']} {failure['expression']}")
    if manifest.get("k6ExitCode") not in (None, 0) and not threshold_failures_found:
        failures.append(f"k6 종료 코드 {manifest.get('k6ExitCode')}")

    delivery_delays, batches = parse_relay_logs([run_dir / "app1.log", run_dir / "app2.log"])
    delivery_p95 = percentile(delivery_delays, 0.95)
    if len(delivery_delays) >= 100 and delivery_p95 is not None and delivery_p95 > 30000:
        failures.append(f"알림 전달 p95 30초 초과: {delivery_p95}ms ({len(delivery_delays)} samples)")
    if scenario in {"mixed-load-capacity.js", "notification-fanout-capacity.js"} and len(delivery_delays) < 100:
        invalid.append(f"서버 알림 전달 표본 100개 미만: {len(delivery_delays)}")

    p95_values = measurement_p95(summary)
    redis_diagnostic = None
    redis_comparison = None
    if scenario == "redis-session-diagnostic.js":
        redis_diagnostic = redis_diagnostic_summary(run_dir, metric_rows, invalid)
    if args.baseline_dir:
        baseline_summary = load_json(Path(args.baseline_dir) / "k6-summary.json", invalid, "1× baseline summary") or {}
        compare_baseline(p95_values, measurement_p95(baseline_summary), failures)
        if scenario == "redis-session-diagnostic.js":
            redis_comparison = compare_redis_diagnostic_baseline(
                redis_diagnostic, Path(args.baseline_dir), invalid, failures)

    relay_summary = {
        "deliveryDelaySampleCount": len(delivery_delays),
        "deliveryDelayP50Ms": percentile(delivery_delays, 0.50),
        "deliveryDelayP95Ms": delivery_p95,
        "deliveryDelayP99Ms": percentile(delivery_delays, 0.99),
        "batchCount": len(batches),
        "claimedCount": sum(batch["claimedCount"] for batch in batches),
        "processedCount": sum(batch["processedCount"] for batch in batches),
        "retryScheduledCount": sum(batch["retryScheduledCount"] for batch in batches),
        "failedCount": sum(batch["failedCount"] for batch in batches),
        "maxOldestProcessableAgeMs": max(
            (batch["oldestProcessableAgeMs"] for batch in batches if batch["oldestProcessableAgeMs"] is not None),
            default=None,
        ),
        "finalPostgresState": postgres,
    }
    (run_dir / "relay-summary.json").write_text(
        json.dumps(relay_summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    status = "INVALID" if invalid else "FAIL" if failures else "PASS"
    judgment = {
        "runId": manifest.get("runId"),
        "scenario": scenario,
        "status": status,
        "invalidReasons": invalid,
        "failureReasons": failures,
        "measurementP95": p95_values,
        "authStageTimers": auth_stage_timers,
        "redisDiagnostic": redis_diagnostic,
        "redisDiagnosticComparison": redis_comparison,
        "relay": relay_summary,
    }
    (run_dir / "judgment.json").write_text(
        json.dumps(judgment, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = [
        f"# Run {manifest.get('runId', 'unknown')}", "",
        f"- 판정: **{status}**",
        f"- 시나리오: `{scenario}`",
        f"- release SHA: `{manifest.get('releaseSha', 'unknown')}`",
        f"- 서버 알림 전달 표본: {len(delivery_delays)}, p95: {delivery_p95}",
        f"- 인증 단계 Timer: {json.dumps(auth_stage_timers, ensure_ascii=False, sort_keys=True)}",
    ]
    if redis_diagnostic:
        lines.extend([
            f"- Redis 수락 연결 증가량: {redis_diagnostic['acceptedConnectionDelta']}",
            f"- Redis 오류 응답 증가량: {redis_diagnostic['errorReplyDelta']}",
            "- Redis 오류 로그 수는 HTTP 요청 수가 아니라 stack trace 발생 횟수다.",
        ])
    if redis_comparison:
        lines.append(
            f"- 기준 대비 Redis 수락 연결 감소: {redis_comparison['acceptedConnectionReductionPercent']}%")
    if invalid:
        lines.extend(["", "## 무효 사유", ""] + [f"- {reason}" for reason in invalid])
    if failures:
        lines.extend(["", "## 실패 사유", ""] + [f"- {reason}" for reason in failures])
    (run_dir / "run-summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(status)
    return {"PASS": 0, "FAIL": 2, "INVALID": 3}[status]


if __name__ == "__main__":
    sys.exit(main())
