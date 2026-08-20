#!/usr/bin/env python3

import contextlib
import csv
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def load_module(filename, name):
    path = (Path(__file__).parent / filename).resolve()
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


evaluator = load_module("evaluate-performance-run.py", "evaluate_performance_run")
collector = load_module("../ansible/files/collect-performance-sample.py", "collect_performance_sample")
cloudwatch = load_module("collect-cloudwatch.py", "collect_cloudwatch")
classifier = load_module("classify-redis-failures.py", "classify_redis_failures")


class PerformanceToolTest(unittest.TestCase):
    def write_json(self, directory, filename, value):
        (directory / filename).write_text(json.dumps(value), encoding="utf-8")

    def write_metric_csv(self, directory, role, fields):
        if role in {"app1", "app2"}:
            fields = [*fields, *collector.AUTH_TIMER_FIELDS]
        fieldnames = ["collectionErrors", *fields]
        with (directory / f"metrics-{role}.csv").open("w", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=fieldnames)
            writer.writeheader()
            for _ in range(2):
                writer.writerow({"collectionErrors": "", **{field: "10" for field in fields}})

    def test_ops02_ignores_only_optional_auth_timer_collection_errors(self):
        self.assertEqual(15, len(evaluator.OPS02_OPTIONAL_COLLECTION_ERROR_PREFIXES))
        required = ["jvmHeapUsedBytes", "jvmThreadsLive", "tomcatThreadsBusy", "hikariActive"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metrics-app1.csv"
            def write_rows(errors):
                with path.open("w", encoding="utf-8", newline="") as output:
                    writer = csv.DictWriter(output, fieldnames=["collectionErrors", *required])
                    writer.writeheader()
                    for error in errors:
                        writer.writerow({
                            "collectionErrors": error,
                            **{field: "10" for field in required},
                        })

            optional = "authrequestLimitCount:CalledProcessError:missing metric"
            write_rows([optional] * 5)

            invalid = []
            evaluator.read_metric_csv(
                path, "app1", invalid, evaluator.OPS02_OPTIONAL_COLLECTION_ERROR_PREFIXES,
                strict_collection_errors=True)
            self.assertEqual([], invalid)

            write_rows(["hikariActive:CalledProcessError:unexpected", *([optional] * 4)])
            invalid = []
            evaluator.read_metric_csv(
                path, "app1", invalid, evaluator.OPS02_OPTIONAL_COLLECTION_ERROR_PREFIXES,
                strict_collection_errors=True)
            self.assertTrue(any("예상 밖 수집 오류" in reason for reason in invalid))

            write_rows(["authrequestLimitTransport:CalledProcessError:unexpected", *([optional] * 4)])
            invalid = []
            evaluator.read_metric_csv(
                path, "app1", invalid, evaluator.OPS02_OPTIONAL_COLLECTION_ERROR_PREFIXES,
                strict_collection_errors=True)
            self.assertTrue(any("예상 밖 수집 오류" in reason for reason in invalid))

    def test_runner_uses_the_current_jiho_auth_notification_path(self):
        runner = (Path(__file__).parents[1] / "run-auth-notification.sh").read_text(encoding="utf-8")
        self.assertIn('APP_LOAD_TEST_DIR="load-tests/k6/jiho"', runner)
        self.assertIn("${RELEASE_SHA}:${APP_LOAD_TEST_DIR}/${scenario}.js", runner)
        self.assertIn("loadtest/${APP_LOAD_TEST_DIR}", runner)
        self.assertNotIn("${RELEASE_SHA}:loadtests/", runner)

    def test_data_nodes_scope_root_tags_without_overwriting_attached_data_volume(self):
        module = (Path(__file__).parents[1] / "modules/aws/data-ec2/main.tf").read_text(encoding="utf-8")
        root_block = module.split("root_block_device {", 1)[1].split("\n  }", 1)[0]
        data_volume = module.split('resource "aws_ebs_volume" "data" {', 1)[1].split("\n}", 1)[0]

        self.assertIn('Name = "${var.name_prefix}-${var.role}-root"', root_block)
        self.assertIn('Name = "${var.name_prefix}-${var.role}-data"', data_volume)
        self.assertNotIn("volume_tags =", module)
        self.assertIn("ignore_changes = [volume_tags]", module)

    def test_windows_python_entrypoints_receive_native_paths(self):
        runner = (Path(__file__).parents[1] / "run.sh").read_text(encoding="utf-8")

        for script in (
            "build-ops02-run-manifest.py",
            "collect-ops02-evidence.py",
            "ops_state.py",
        ):
            native_entrypoint = f'python3 "$(host_path "$REPO_ROOT/scripts/{script}")"'
            self.assertIn(native_entrypoint, runner)
            self.assertNotIn(f'python3 "$REPO_ROOT/scripts/{script}"', runner)

    def test_ops_cli_reads_the_contract_from_ssm_without_terraform_state_access(self):
        repository = Path(__file__).parents[1]
        runner = (repository / "run.sh").read_text(encoding="utf-8")
        command = runner.split("cmd_ops() {", 1)[1].split("\n}\n\n# 상태 판정", 1)[0]
        self.assertIn("load_operations_contract", command)
        self.assertIn('--contract-file "$(host_path "$contract_file")"', command)
        self.assertNotIn("tf_init", command)
        self.assertNotIn("need terraform", command)
        self.assertIn("aws ssm get-parameter", runner)

    def test_cloudwatch_agent_collects_a_dedicated_ops_probe_with_plugin_dimensions(self):
        template = (
            Path(__file__).parents[1]
            / "ansible/roles/cloudwatch_agent/templates/amazon-cloudwatch-agent.json.j2"
        ).read_text(encoding="utf-8")
        self.assertIn('"file_path": "/var/log/albam-mate/ops-probe.json"', template)
        self.assertIn('"log_stream_name": "{instance_id}-ops"', template)
        global_dimensions = template.split('"metrics_collected"', 1)[0]
        self.assertNotIn('"StackId"', global_dimensions)
        self.assertNotIn('"Role"', global_dimensions)
        self.assertIn('"StackId": "{{ albam_mate_stack_id }}"', template)
        self.assertIn('"Role": "{{ albam_mate_node }}"', template)

    def test_operations_policy_scopes_log_reads_and_manages_transition_lock(self):
        policy = (Path(__file__).parents[1] / "stacks/aws/p1/operations.tf").read_text(encoding="utf-8")

        def statement(sid):
            match = re.search(rf'sid\s*=\s*"{sid}"(?P<body>.*?)\n  }}', policy, re.DOTALL)
            self.assertIsNotNone(match, f"{sid} statement is missing")
            return match.group("body")

        metrics_statement = statement("ReadObservabilityMetrics")
        logs_statement = statement("ReadObservabilityLogs")
        lock_statement = statement("ManageOperationsTransitionLock")

        self.assertIn('resources = ["*"]', metrics_statement)
        self.assertNotIn('resources = ["*"]', logs_statement)
        self.assertIn("local.operations_observability_log_group_arns", logs_statement)
        self.assertIn('"logs:StartQuery"', logs_statement)
        self.assertIn('"cloudwatch:ListMetrics"', metrics_statement)
        self.assertIn('"cloudwatch:GetMetricData"', metrics_statement)
        self.assertIn('"dynamodb:PutItem"', lock_statement)
        self.assertIn('"dynamodb:DeleteItem"', lock_statement)
        self.assertIn('"dynamodb:UpdateItem"', lock_statement)
        self.assertIn("var.operations_lock_table_name", lock_statement)
        self.assertNotIn('dynamic "statement"', logs_statement)

    def test_lifecycle_commands_execute_inside_the_operations_lock(self):
        runner = (Path(__file__).parents[1] / "run.sh").read_text(encoding="utf-8")
        self.assertIn("ops_run_lifecycle guard-active cmd_up_locked __up-locked", runner)
        self.assertIn("ops_run_lifecycle guard-active cmd_deploy_locked __deploy-locked", runner)
        self.assertIn("ops_run_lifecycle guard-destroy cmd_down_locked __down-locked", runner)
        self.assertIn('ALBAM_MATE_OPS_LOCKED:-', runner)
        self.assertIn('if [ "$internal_command" != "__up-locked" ]', runner)

    def test_release_image_build_pins_the_revision_label(self):
        runner = (Path(__file__).parents[1] / "run.sh").read_text(encoding="utf-8")
        publish = runner.split("publish_release_image() {", 1)[1].split("\n}\n", 1)[0]
        build = publish.split('if [ -n "$dockerfile" ]; then', 1)[1]
        with_dockerfile, default_dockerfile = build.split("\n    else\n", 1)
        default_dockerfile = default_dockerfile.split("\n    fi", 1)[0]

        revision_arg = '--build-arg "ALBAM_MATE_REVISION=$RELEASE_SHA"'
        self.assertEqual(1, with_dockerfile.count(revision_arg))
        self.assertEqual(1, default_dockerfile.count(revision_arg))

    def test_runner_wires_the_redis_session_diagnostic_contract(self):
        runner = (Path(__file__).parents[1] / "run-auth-notification.sh").read_text(encoding="utf-8")
        self.assertIn("REDIS_DIAGNOSTIC_MODE: '${REDIS_DIAGNOSTIC_MODE:-authenticated-session}'", runner)
        self.assertIn("redis-session-diagnostic)", runner)
        self.assertIn("LOAD_TEST_NOTIFICATION_BACKLOG_ENABLED=true", runner)

    def test_runner_pins_the_spring_memory_limit_and_records_it(self):
        repository = Path(__file__).parents[1]
        runner = (repository / "run-auth-notification.sh").read_text(encoding="utf-8")
        loadtest = (repository / "ansible/playbooks/auth-notification-loadtest.yml").read_text(encoding="utf-8")
        self.assertIn('SPRING_MEMORY_LIMIT="${SPRING_MEMORY_LIMIT:-512m}"', runner)
        self.assertIn("512m | 1g", runner)
        self.assertIn("mem_limit: %s", runner)
        self.assertIn('"memoryLimitBytes": spring["HostConfig"].get("Memory")', loadtest)

    def test_performance_deployment_and_evidence_pin_current_app_environment(self):
        repository = Path(__file__).parents[1]
        deployment = (repository / "ansible/playbooks/deploy.yml").read_text(encoding="utf-8")
        loadtest = (repository / "ansible/playbooks/auth-notification-loadtest.yml").read_text(encoding="utf-8")
        runner = (repository / "run-auth-notification.sh").read_text(encoding="utf-8")
        expected_login_limit = 'ALBAM_MATE_LOGIN_LIMIT: "{{ \'20000\' if deployment_profile == \'performance\' else \'30\' }}"'
        self.assertEqual(2, deployment.count(expected_login_limit))
        self.assertIn("SERVER_TOMCAT_THREADS_MAX: ${SERVER_TOMCAT_THREADS_MAX:-200}", runner)
        self.assertIn('"ALBAM_MATE_LOGIN_LIMIT": "20000"', loadtest)

    def test_notification_campaign_uses_the_fixed_triplicate_sequence(self):
        runner = (Path(__file__).parents[1] / "run-auth-notification.sh").read_text(encoding="utf-8")
        self.assertIn("local scales=(0.5 1 2)", runner)
        self.assertIn("for repeat in 1 2 3", runner)
        self.assertIn("0.5) scale_label=05; users=340; half_scale_ack=fixed-sequence", runner)
        self.assertIn("1) scale_label=1; users=640", runner)
        self.assertIn("2) scale_label=2; users=1240", runner)
        self.assertNotIn("local scales=(1 2 5 10)", runner)

    def test_auth_stage_timer_fields_cover_every_required_stage(self):
        self.assertEqual("auth.login.stage.duration", collector.AUTH_TIMER_NAME)
        self.assertEqual(15, len(collector.AUTH_TIMER_FIELDS))
        self.assertTrue(set(collector.AUTH_TIMER_FIELDS).issubset(collector.FIELDS))

    def test_auth_stage_timer_summary_uses_per_run_deltas(self):
        metric_rows = {
            "app1": [
                {"authBcryptPermitCount": "10", "authBcryptPermitTotalSeconds": "1", "authBcryptPermitMaxSeconds": "0.2"},
                {"authBcryptPermitCount": "30", "authBcryptPermitTotalSeconds": "5", "authBcryptPermitMaxSeconds": "0.4"},
            ],
            "app2": [
                {"authBcryptPermitCount": "5", "authBcryptPermitTotalSeconds": "0.5", "authBcryptPermitMaxSeconds": "0.1"},
                {"authBcryptPermitCount": "15", "authBcryptPermitTotalSeconds": "2.5", "authBcryptPermitMaxSeconds": "0.3"},
            ],
        }
        for role in ("app1", "app2"):
            for prefix in evaluator.AUTH_TIMER_PREFIXES:
                if prefix == "BcryptPermit":
                    continue
                for suffix in ("Count", "TotalSeconds", "MaxSeconds"):
                    for row in metric_rows[role]:
                        row[f"auth{prefix}{suffix}"] = "0"
        summary = evaluator.auth_stage_timer_summary(metric_rows, [], required=False)
        self.assertEqual(30, summary["bcryptPermit"]["countDelta"])
        self.assertEqual(6.0, summary["bcryptPermit"]["totalSecondsDelta"])
        self.assertEqual(0.2, summary["bcryptPermit"]["meanSeconds"])
        self.assertEqual(0.4, summary["bcryptPermit"]["maxSeconds"])

    def test_percentile_uses_nearest_rank(self):
        self.assertEqual(95, evaluator.percentile(list(range(1, 101)), 0.95))

    def test_threshold_failures_preserve_metric_and_expression(self):
        summary = {
            "metrics": {
                "request_duration": {
                    "thresholds": {
                        "p(95)<=1000": {"ok": False},
                        "p(99)<=2000": {"ok": True},
                    }
                }
            }
        }
        self.assertEqual(
            [{"metric": "request_duration", "expression": "p(95)<=1000"}],
            evaluator.threshold_failures(summary),
        )

    def test_threshold_failures_accept_k6_boolean_results(self):
        summary = {
            "metrics": {
                "contract_failures": {
                    "thresholds": {"count==0": True},
                }
            }
        }
        self.assertEqual(
            [{"metric": "contract_failures", "expression": "count==0"}],
            evaluator.threshold_failures(summary),
        )

    def test_threshold_boolean_false_means_k6_passed(self):
        summary = {
            "metrics": {
                "contract_failures": {
                    "thresholds": {"count==0": False},
                }
            }
        }
        self.assertEqual([], evaluator.threshold_failures(summary))

    def test_operator_invalid_reasons_are_added_to_invalid_reasons(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            run_dir = Path(temporary_directory)
            self.write_json(run_dir, "operator-invalid.json", {
                "reasons": ["동일 Run ID의 k6 명령이 재시도됨"],
            })
            invalid = []

            evaluator.operator_invalid_reasons(run_dir, invalid)

            self.assertEqual(
                ["운영자 무효 판정: 동일 Run ID의 k6 명령이 재시도됨"],
                invalid,
            )

    def test_load_generator_without_k6_records_zero_usage(self):
        row = {}
        completed = mock.Mock(returncode=1, stdout="", stderr="")
        with mock.patch.object(collector.subprocess, "run", return_value=completed):
            collector.load_generator_metrics(row)
        self.assertEqual(0.0, row["k6CpuPercent"])
        self.assertEqual(0, row["k6RssBytes"])

    def test_generator_requires_four_consecutive_saturated_samples(self):
        self.assertFalse(evaluator.sustained_generator_saturation([
            {"hostCpuPercent": "95"}, {"hostCpuPercent": "95"},
            {"hostCpuPercent": "10"}, {"hostCpuPercent": "95"},
        ]))
        self.assertTrue(evaluator.sustained_generator_saturation([
            {"hostCpuPercent": "95"} for _ in range(4)
        ]))

    def test_redis_diagnostic_connection_delta_uses_first_and_last_samples(self):
        rows = [
            {"redisTotalConnectionsReceived": "100"},
            {"redisTotalConnectionsReceived": "250"},
            {"redisTotalConnectionsReceived": "410"},
        ]
        self.assertEqual(310, evaluator.cumulative_delta(rows, "redisTotalConnectionsReceived"))

    def test_measurement_p95_supports_flat_k6_1_3_and_nested_summaries(self):
        summary = {"metrics": {
            "flat{phase:measurement}": {"p(95)": 8.5},
            "nested{phase:measurement}": {"values": {"p(95)": 9.5}},
        }}
        self.assertEqual({
            "flat{phase:measurement}": 8.5,
            "nested{phase:measurement}": 9.5,
        }, evaluator.measurement_p95(summary))

    def test_binary_and_decimal_container_sizes(self):
        self.assertEqual(1024 * 1024, collector.parse_size("1MiB"))
        self.assertEqual(1_000_000, collector.parse_size("1MB"))

    def test_redis_substats_preserve_error_and_failed_command_counts(self):
        values = {
            "errorstat_ERR": "count=42",
            "cmdstat_get": "calls=10,usec=50,usec_per_call=5.00,rejected_calls=1,failed_calls=2",
        }
        self.assertEqual({"ERR": {"count": 42}}, collector.parse_redis_substats(values, "errorstat_"))
        self.assertEqual(2, collector.parse_redis_substats(values, "cmdstat_")["get"]["failed_calls"])

    def test_tcp_state_counts_separate_redis_connections(self):
        sample = "\n".join([
            "ESTAB 0 0 10.0.0.1:50000 10.0.0.2:6379",
            "TIME-WAIT 0 0 10.0.0.1:50001 10.0.0.2:6379",
            "ESTAB 0 0 10.0.0.1:50002 10.0.0.3:5432",
        ])
        with mock.patch.object(collector, "command", return_value=sample):
            general, redis = collector.tcp_state_counts()
        self.assertEqual(2, general["established"])
        self.assertEqual(1, redis["established"])
        self.assertEqual(1, redis["timeWait"])

    def test_proc_tcp_state_counts_reads_container_network_namespace(self):
        tcp = "  sl  local_address rem_address   st\n" + "\n".join([
            "0: 0100007F:C350 0200000A:18EB 01 0 0 0",
            "1: 0100007F:C351 0200000A:18EB 06 0 0 0",
            "2: 0100007F:C352 0300000A:1538 02 0 0 0",
        ])
        empty = "  sl  local_address rem_address   st\n"
        with mock.patch("builtins.open", side_effect=[io.StringIO(tcp), io.StringIO(empty)]):
            general, redis = collector.proc_tcp_state_counts(123)
        self.assertEqual(1, general["established"])
        self.assertEqual(1, general["synSent"])
        self.assertEqual(1, redis["timeWait"])

    def test_redis_failure_classifier_labels_session_save_stack(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            log = Path(temporary_directory) / "app1.log"
            log.write_text("\n".join([
                "spring | 2026-08-12T01:24:09.432Z org.springframework.data.redis.RedisConnectionFailureException: Unable to connect",
                "spring | 2026-08-12T01:24:09.433Z at org.springframework.session.data.redis.RedisSessionRepository$RedisSession.saveDelta",
                "spring | 2026-08-12T01:24:09.434Z io.netty.channel.ConnectTimeoutException: connection timed out",
            ]), encoding="utf-8")
            result = classifier.classify_log(log)
        self.assertEqual(1, result["operationStackTraceOccurrences"]["session-save"])
        self.assertEqual(1, result["connectTimeoutStackTraceOccurrences"])

    def test_cloudwatch_query_includes_stack_dimensions_for_agent_metrics(self):
        query = cloudwatch.metric_query(
            "mem_0", "CWAgent", "mem_used_percent", "i-123", 10, "Average", "perf-a", "app-a")
        dimensions = query["MetricStat"]["Metric"]["Dimensions"]
        self.assertIn({"Name": "StackId", "Value": "perf-a"}, dimensions)
        self.assertIn({"Name": "Role", "Value": "app-a"}, dimensions)

    def test_evaluator_writes_pass_bundle_when_required_evidence_exists(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            run_dir = Path(temporary_directory)
            self.write_json(run_dir, "manifest.json", {
                "runId": "contract-pass", "scenario": "auth-login-contract.js",
                "releaseSha": "a" * 40, "k6ExitCode": 0,
            })
            self.write_json(run_dir, "k6-summary.json", {
                "metrics": {"contract_failures": {"thresholds": {"count==0": {"ok": True}}}},
            })
            for role in ("app1", "app2"):
                self.write_json(run_dir, f"effective-settings-{role}.json", {"verified": True})
                self.write_metric_csv(run_dir, role, [
                    "jvmHeapUsedBytes", "jvmThreadsLive", "tomcatThreadsBusy", "hikariActive",
                ])
            self.write_metric_csv(run_dir, "postgres", [
                "postgresConnections", "postgresActive", "postgresWaitingLocks",
            ])
            self.write_metric_csv(run_dir, "redis", [
                "redisUsedMemoryBytes", "redisConnectedClients", "redisOpsPerSecond",
            ])
            self.write_metric_csv(run_dir, "load-generator", ["hostCpuPercent", "hostMemAvailableBytes"])
            self.write_json(run_dir, "cloudwatch-summary.json", {"roles": {}})
            self.write_json(run_dir, "postgres-diagnostics.json", {
                "processableOutboxCount": 0, "oldestProcessableAgeMs": 0,
            })
            for filename in (
                "postgres-top-queries.json", "cloudwatch-raw.json", "infra-source.json",
            ):
                self.write_json(run_dir, filename, {})
            for filename in ("redis-info.txt", "infra-dirty.patch"):
                (run_dir / filename).write_text("smoke\n", encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
                    sys, "argv", ["evaluate-performance-run.py", "--run-dir", str(run_dir)]):
                self.assertEqual(0, evaluator.main())

            judgment = json.loads((run_dir / "judgment.json").read_text(encoding="utf-8"))
            self.assertEqual("PASS", judgment["status"])
            self.assertTrue((run_dir / "relay-summary.json").exists())
            self.assertTrue((run_dir / "run-summary.md").exists())

    def test_evaluator_preserves_invalid_bundle_when_evidence_is_missing(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            run_dir = Path(temporary_directory)
            self.write_json(run_dir, "manifest.json", {
                "runId": "invalid-smoke", "scenario": "auth-login-contract.js",
                "releaseSha": "a" * 40, "k6ExitCode": 1,
            })
            self.write_json(run_dir, "k6-summary.json", {"metrics": {}})

            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
                    sys, "argv", ["evaluate-performance-run.py", "--run-dir", str(run_dir)]):
                self.assertEqual(3, evaluator.main())

            judgment = json.loads((run_dir / "judgment.json").read_text(encoding="utf-8"))
            self.assertEqual("INVALID", judgment["status"])
            self.assertTrue(judgment["invalidReasons"])
            self.assertTrue((run_dir / "run-summary.md").exists())


if __name__ == "__main__":
    unittest.main()
