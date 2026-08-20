#!/usr/bin/env python3

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).parents[1]
ROLE_FILES = ROOT / "ansible/roles/cloudwatch_agent/files"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


observer = load(ROLE_FILES / "ops03-log-observer.py", "ops03_log_observer")
collector = load(ROOT / "scripts/collect-ops03-evidence.py", "collect_ops03_evidence")
recovery = load(ROOT / "ansible/playbooks/files/ops03-container-recovery.py", "ops03_container_recovery")


class Ops03ObservabilityTest(unittest.TestCase):
    def deployment(self):
        return {
            "environment": "perf",
            "stackId": "perf-ops03",
            "service": "albam-mate",
            "role": "app1",
            "instanceId": "i-0123456789abcdef0",
            "release": "a" * 40,
        }

    def manifest(self):
        return {
            "schemaVersion": 1,
            "environment": "perf",
            "stackId": "perf-ops03",
            "appMergeSha": "a" * 40,
            "infraMergeSha": "b" * 40,
            "startedAt": "2026-08-19T00:00:00Z",
            "finishedAt": "2026-08-19T00:12:00Z",
            "phases": [
                {"name": "baseline-4xx", "startedAt": "2026-08-19T00:00:00Z", "finishedAt": "2026-08-19T00:01:00Z"},
                {"name": "redis-down-5xx", "startedAt": "2026-08-19T00:01:00Z", "finishedAt": "2026-08-19T00:04:00Z"},
                {"name": "redis-recovery", "startedAt": "2026-08-19T00:04:00Z", "finishedAt": "2026-08-19T00:06:00Z"},
                {"name": "scheduler-failure", "startedAt": "2026-08-19T00:06:00Z", "finishedAt": "2026-08-19T00:09:00Z"},
                {"name": "scheduler-recovery", "startedAt": "2026-08-19T00:09:00Z", "finishedAt": "2026-08-19T00:12:00Z"},
            ],
        }

    def test_sanitizer_keeps_only_bounded_ops03_fields(self):
        raw = {
            "@timestamp": "2026-08-19T00:01:15Z",
            "level": "ERROR",
            "event": "http_request_failed",
            "environment": "perf",
            "stackId": "perf-ops03",
            "service": "albam-mate",
            "role": "app1",
            "instanceId": "i-0123456789abcdef0",
            "release": "a" * 40,
            "requestId": "b4f7a4d2-c91e-40f3-9f1f-71bd176dcc0d",
            "failureCode": "HTTP_SERVER_ERROR",
        }

        sanitized, rejection = observer.sanitize_record(raw, self.deployment())

        self.assertIsNone(rejection)
        self.assertEqual(raw, sanitized)
        for forbidden in observer.FORBIDDEN_FIELDS:
            self.assertNotIn(forbidden, sanitized)

    def test_sanitizer_rejects_unknown_event_and_forbidden_field_without_copying_raw_value(self):
        raw = {
            "@timestamp": "2026-08-19T00:01:15Z",
            "level": "ERROR",
            "event": "new_unapproved_failure",
            **self.deployment(),
            "email": "private@example.com",
        }

        sanitized, rejection = observer.sanitize_record(raw, self.deployment())

        self.assertIsNone(sanitized)
        self.assertEqual("ops03_log_rejected", rejection["event"])
        self.assertIn(rejection["reasonCode"], {"UNKNOWN_EVENT", "FORBIDDEN_FIELD"})
        self.assertNotIn("private@example.com", json.dumps(rejection))

    def test_sanitizer_requires_release_and_role_match(self):
        raw = {
            "@timestamp": "2026-08-19T00:01:15Z",
            "level": "WARN",
            "event": "dependency_health_changed",
            **self.deployment(),
            "dependency": "redis",
            "outcome": "down",
            "failureCode": "REDIS_UNAVAILABLE",
        }
        raw["release"] = "c" * 40

        sanitized, rejection = observer.sanitize_record(raw, self.deployment())

        self.assertIsNone(sanitized)
        self.assertEqual("IDENTITY_MISMATCH", rejection["reasonCode"])

    def test_sanitizer_rejects_free_form_values_and_non_objects(self):
        raw = {
            "@timestamp": "2026-08-19T00:01:15Z",
            "level": "ERROR",
            "event": "http_request_failed",
            **self.deployment(),
            "failureCode": "private value with spaces@example.com",
        }

        sanitized, rejected = observer.sanitize_record(raw, self.deployment())
        list_sanitized, list_rejected = observer.sanitize_record([raw], self.deployment())

        self.assertIsNone(sanitized)
        self.assertEqual("INVALID_TOKEN_FIELD", rejected["reasonCode"])
        self.assertNotIn(raw["failureCode"], json.dumps(rejected))
        self.assertIsNone(list_sanitized)
        self.assertEqual("JSON_OBJECT_REQUIRED", list_rejected["reasonCode"])

    def test_sanitizer_requires_bounded_numeric_boolean_and_timestamp_values(self):
        base = {
            "@timestamp": "2026-08-19T00:01:15Z",
            "level": "WARN",
            "event": "notification_outbox_relay_retry_scheduled",
            **self.deployment(),
        }
        cases = (
            ({**base, "attempt": -1}, "INVALID_INTEGER_FIELD"),
            ({**base, "deterministicFailure": "true"}, "INVALID_BOOLEAN_FIELD"),
            ({**base, "nextAvailableAt": "tomorrow"}, "INVALID_TIMESTAMP_FIELD"),
        )

        for raw, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                sanitized, rejected = observer.sanitize_record(raw, self.deployment())
                self.assertIsNone(sanitized)
                self.assertEqual(expected_reason, rejected["reasonCode"])

    def test_sanitizer_accepts_nanosecond_timestamp_on_python_39(self):
        raw = {
            "@timestamp": "2026-08-19T00:01:15.123456789Z",
            "level": "ERROR",
            "event": "http_request_failed",
            **self.deployment(),
            "requestId": "request-1",
            "failureCode": "HTTP_SERVER_ERROR",
        }

        sanitized, rejected = observer.sanitize_record(raw, self.deployment())

        self.assertIsNone(rejected)
        self.assertEqual("2026-08-19T00:01:15.123456Z", sanitized["@timestamp"])

    def test_ttl_recovery_accepts_release_scoped_official_image_container(self):
        run_id = "ops03-20260819-01"
        release = "a" * 40
        container_id = "b" * 64
        labels = {
            "com.docker.compose.project": "redis",
            "com.docker.compose.service": "redis",
            "com.docker.compose.project.config_files": (
                f"/opt/albam-mate/releases/{release}/redis/compose.yml,"
                f"/opt/albam-mate/releases/{release}/redis/compose.override.yml"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "redis.owner"
            marker.write_text(json.dumps({"runId": run_id, "target": "redis", "release": release, "containerId": container_id}), encoding="utf-8")
            with patch.object(recovery.subprocess, "check_output", return_value=json.dumps([{"Config": {"Labels": labels}}])), patch.object(recovery.subprocess, "run") as start:
                self.assertTrue(recovery.recover(marker, run_id))

        start.assert_called_once_with(["docker", "start", container_id], check=True)
        self.assertFalse(marker.exists())

    def test_ttl_recovery_rejects_container_from_another_release_directory(self):
        run_id = "ops03-20260819-01"
        release = "a" * 40
        container_id = "b" * 64
        labels = {
            "com.docker.compose.project": "redis",
            "com.docker.compose.service": "redis",
            "com.docker.compose.project.config_files": (
                f"/opt/albam-mate/releases/{'c' * 40}/redis/compose.yml,"
                f"/opt/albam-mate/releases/{'c' * 40}/redis/compose.override.yml"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "redis.owner"
            marker.write_text(json.dumps({"runId": run_id, "target": "redis", "release": release, "containerId": container_id}), encoding="utf-8")
            with patch.object(recovery.subprocess, "check_output", return_value=json.dumps([{"Config": {"Labels": labels}}])), patch.object(recovery.subprocess, "run") as start:
                self.assertFalse(recovery.recover(marker, run_id))

            start.assert_not_called()
            self.assertTrue(marker.exists())

    def test_append_records_rotates_bounded_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ops03-events.json"
            observer.append_records(path, [{"event": "one", "value": "x" * 20}], 32)
            observer.append_records(path, [{"event": "two", "value": "y" * 20}], 32)

            self.assertTrue(path.exists())
            self.assertTrue(path.with_suffix(".json.1").exists())

    def test_manifest_and_logs_require_ordered_same_release_evidence(self):
        manifest = self.manifest()
        collector.validate_manifest(manifest)
        rows = [
            {"@timestamp": "2026-08-19 00:01:20.123", "event": "dependency_health_changed", "role": "app1", "release": "a" * 40, "dependency": "redis", "outcome": "down", "failureCode": "REDIS_UNAVAILABLE"},
            {"@timestamp": "2026-08-19 00:01:30.456", "event": "http_request_failed", "role": "app1", "release": "a" * 40, "requestId": "request-1", "failureCode": "HTTP_SERVER_ERROR"},
            {"@timestamp": "2026-08-19T00:04:20Z", "event": "dependency_health_changed", "role": "app1", "release": "a" * 40, "dependency": "redis", "outcome": "recovered"},
            {"@timestamp": "2026-08-19T00:06:20Z", "event": "notification_outbox_relay_scheduler_failed", "role": "app1", "release": "a" * 40, "failureCode": "RELAY_SCHEDULER_FAILURE"},
        ]

        summary, invalid = collector.evaluate_logs(rows, manifest)

        self.assertEqual([], invalid)
        self.assertEqual(1, summary["http5xxCount"])
        self.assertEqual(1, summary["redisDownCount"])
        self.assertEqual(1, summary["redisRecoveredCount"])
        self.assertEqual(1, summary["schedulerFailureCount"])

    def test_4xx_phase_must_not_emit_failure_and_forbidden_keys_invalidate(self):
        manifest = self.manifest()
        rows = [
            {"@timestamp": "2026-08-19T00:00:20Z", "event": "http_request_failed", "role": "app1", "release": "a" * 40, "requestId": "request-1", "failureCode": "HTTP_SERVER_ERROR", "email": "private@example.com"},
        ]

        _summary, invalid = collector.evaluate_logs(rows, manifest)

        self.assertTrue(any("baseline-4xx" in reason for reason in invalid))
        self.assertTrue(any("forbidden" in reason.lower() for reason in invalid))

    def test_required_events_must_appear_in_their_fixed_phases(self):
        manifest = self.manifest()
        rows = [
            {"@timestamp": "2026-08-19T00:04:20Z", "event": "http_request_failed", "role": "app1", "release": "a" * 40, "requestId": "request-1", "failureCode": "HTTP_SERVER_ERROR"},
            {"@timestamp": "2026-08-19T00:04:25Z", "event": "dependency_health_changed", "role": "app1", "release": "a" * 40, "dependency": "redis", "outcome": "down"},
            {"@timestamp": "2026-08-19T00:06:20Z", "event": "dependency_health_changed", "role": "app1", "release": "a" * 40, "dependency": "redis", "outcome": "recovered"},
            {"@timestamp": "2026-08-19T00:09:20Z", "event": "notification_outbox_relay_scheduler_failed", "role": "app1", "release": "a" * 40},
        ]

        summary, invalid = collector.evaluate_logs(rows, manifest)

        self.assertEqual(0, summary["http5xxCount"])
        self.assertEqual(0, summary["redisDownCount"])
        self.assertEqual(0, summary["redisRecoveredCount"])
        self.assertEqual(0, summary["schedulerFailureCount"])
        self.assertTrue(any("redis-down-5xx" in reason for reason in invalid))
        self.assertTrue(any("Redis down" in reason for reason in invalid))
        self.assertTrue(any("Redis recovered" in reason for reason in invalid))
        self.assertTrue(any("scheduler failure" in reason for reason in invalid))

    def test_alarm_history_requires_ok_alarm_ok_in_order(self):
        history = [
            {"Timestamp": "2026-08-19T00:00:00Z", "HistorySummary": "State updated from INSUFFICIENT_DATA to OK"},
            {"Timestamp": "2026-08-19T00:02:00Z", "HistorySummary": "State updated from OK to ALARM"},
            {"Timestamp": "2026-08-19T00:05:00Z", "HistorySummary": "State updated from ALARM to OK"},
        ]
        self.assertTrue(collector.has_ok_alarm_ok(history))
        self.assertFalse(collector.has_ok_alarm_ok(list(reversed(history))))
        self.assertTrue(collector.has_alarm_ok(history[1:]))

    def test_alarm_history_allows_bounded_cloudwatch_recovery_delay(self):
        client = Mock()
        client.describe_alarm_history.return_value = {"AlarmHistoryItems": []}
        client.describe_alarms.return_value = {
            "MetricAlarms": [{"AlarmName": "alarm", "StateValue": "OK"}]
        }
        manifest = self.manifest()

        collector.query_alarm_history(client, ["alarm"], manifest, {"alarm": "OK"})

        call = client.describe_alarm_history.call_args.kwargs
        self.assertEqual(
            collector.ALARM_HISTORY_GRACE,
            call["EndDate"] - collector.parse_utc(manifest["finishedAt"]),
        )
        self.assertEqual(15 * 60, collector.ALARM_HISTORY_GRACE.total_seconds())

    def test_terraform_owns_filters_alarms_dashboard_and_14_day_retention(self):
        ops03 = (ROOT / "stacks/aws/p1/ops03.tf").read_text(encoding="utf-8")
        application_logs = (ROOT / "stacks/aws/p1/application-logs.tf").read_text(encoding="utf-8")
        operations = (ROOT / "stacks/aws/p1/operations.tf").read_text(encoding="utf-8")
        for event in (
            "http_request_failed",
            "dependency_health_changed",
            "notification_outbox_relay_scheduler_failed",
            "nginx_request_timing",
        ):
            self.assertIn(event, ops03)
        for resource in (
            'aws_cloudwatch_log_metric_filter',
            'aws_cloudwatch_metric_alarm',
            'aws_cloudwatch_dashboard',
        ):
            self.assertIn(resource, ops03)
        self.assertIn("retention_in_days = 14", application_logs)
        self.assertIn("ops03EventsLogGroup", operations)
        self.assertIn("local.ops03_alarm_names", operations)
        self.assertIn("alarm:${local.name_prefix}-*", operations)
        self.assertNotIn("resources = local.planned_stop_suppressed_alarm_arns", operations)

    def test_agent_collects_only_sanitized_ops03_application_events(self):
        template = (ROOT / "ansible/roles/cloudwatch_agent/templates/amazon-cloudwatch-agent.json.j2").read_text(encoding="utf-8")
        tasks = (ROOT / "ansible/roles/cloudwatch_agent/tasks/main.yml").read_text(encoding="utf-8")
        service = (ROOT / "ansible/roles/cloudwatch_agent/templates/albam-mate-ops03-log-observer.service.j2").read_text(encoding="utf-8")

        self.assertIn('/var/log/albam-mate/ops03-events.json*', template)
        self.assertNotIn('"file_path": "/var/log/albam-mate/events.json*"', template)
        self.assertIn("ops03-log-observer.py", tasks)
        self.assertIn("org.opencontainers.image.revision", (ROLE_FILES / "ops03-log-observer.py").read_text(encoding="utf-8"))
        self.assertIn("ReadWritePaths=/var/lib/albam-mate /var/log/albam-mate", service)

    def test_runner_pins_merge_sha_and_blocks_teardown_until_valid_evidence(self):
        runner = (ROOT / "run.sh").read_text(encoding="utf-8")
        injection = (ROOT / "ansible/playbooks/ops03-injection.yml").read_text(encoding="utf-8")
        probe = (ROOT / "ansible/playbooks/ops03-probe.yml").read_text(encoding="utf-8")

        self.assertIn('OPS03_APP_MERGE_SHA="d317b5e60956e2f9a5fdc3e996bdcae9c551f32f"', runner)
        self.assertIn("cmd_ops03_measure", runner)
        self.assertIn("python3 -c 'import boto3'", runner)
        self.assertIn("ops03/teardown-block.json", runner)
        self.assertIn("cleanup_active_ops03_injection", runner)
        self.assertIn("--on-active=15m", injection)
        self.assertIn("Refuse to stop a container owned by another release", injection)
        self.assertIn("Start only the owner-verified container", injection)
        self.assertIn("com.docker.compose.project.config_files", injection)
        self.assertIn("/api/auth/csrf", probe)
        self.assertIn("X-XSRF-TOKEN", probe)
        self.assertIn("always:", probe)


if __name__ == "__main__":
    unittest.main()
