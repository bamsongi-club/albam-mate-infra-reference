#!/usr/bin/env python3

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).parents[1]
ROLE_FILES = ROOT / "ansible/roles/cloudwatch_agent/files"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


observer = load(ROLE_FILES / "ops02-observer.py", "ops02_observer")
nginx = load(ROLE_FILES / "nginx-timing-observer.py", "nginx_timing_observer")
collector = load(ROOT / "scripts/collect-ops02-evidence.py", "collect_ops02_evidence")
netem_cleanup = load(
    ROOT / "ansible/playbooks/files/ops02-netem-cleanup.py", "ops02_netem_cleanup"
)
manifest_builder = load(ROOT / "scripts/build-ops02-run-manifest.py", "build_ops02_run_manifest")


class Ops02ObservabilityTest(unittest.TestCase):
    def manifest(self):
        return {
            "schemaVersion": 1,
            "environment": "performance",
            "stackId": "reference-demo",
            "release": "a" * 40,
            "startedAt": "2026-08-18T00:00:00Z",
            "finishedAt": "2026-08-18T00:20:00Z",
            "phases": [
                {"name": "baseline", "startedAt": "2026-08-18T00:00:00Z", "finishedAt": "2026-08-18T00:05:00Z"},
                {"name": "slow-request", "startedAt": "2026-08-18T00:05:00Z", "finishedAt": "2026-08-18T00:10:00Z"},
                {"name": "db-pool-wait", "startedAt": "2026-08-18T00:10:00Z", "finishedAt": "2026-08-18T00:15:00Z"},
                {"name": "recovery", "startedAt": "2026-08-18T00:15:00Z", "finishedAt": "2026-08-18T00:20:00Z"},
            ],
        }

    def test_statsd_metric_names_and_dimensions_are_exactly_bounded(self):
        payload = observer.statsd_payload(
            "albam.postgresql.waiting_locks",
            2,
            {
                "environment": "performance",
                "stackId": "reference-demo",
                "service": "postgres",
                "role": "postgres",
                "instanceId": "i-0123456789abcdef0",
                "release": "a" * 40,
            },
        ).decode("ascii")

        self.assertEqual(
            "albam.postgresql.waiting_locks:2.000000|g|#environment:performance,stackId:reference-demo,"
            "service:postgres,role:postgres,instanceId:i-0123456789abcdef0,release:" + "a" * 40,
            payload,
        )
        self.assertEqual(
            {
                "albam.host.memory.used_bytes",
                "albam.host.memory.total_bytes",
                "albam.container.memory.used_bytes",
                "albam.container.memory.limit_bytes",
                "albam.postgresql.waiting_locks",
                "albam.redis.ping_latency_milliseconds",
            },
            set(observer.METRICS),
        )
        for forbidden in ("containerId", "containerName", "uri", "query", "userId"):
            self.assertNotIn(forbidden, payload)

    def test_container_and_host_memory_units_are_bytes(self):
        self.assertEqual(1024 * 1024, observer.parse_bytes("1 MiB"))
        self.assertEqual(1_000_000, observer.parse_bytes("1MB"))
        with mock.patch.object(observer, "container_id", return_value="local-id"), mock.patch.object(
            observer, "command", return_value=json.dumps({"MemUsage": "12MiB / 256MiB"})
        ):
            self.assertEqual((12 * 1024 * 1024, 256 * 1024 * 1024), observer.container_memory("app1", "spring", "a" * 40))

    def test_data_containers_use_compose_identity_without_first_party_revision_label(self):
        with mock.patch.object(observer, "command", return_value="data-id") as command:
            self.assertEqual("data-id", observer.container_id("postgres", "postgres", None))
        self.assertNotIn("org.opencontainers.image.revision", " ".join(command.call_args.args[0]))

        with mock.patch.object(observer, "command", return_value="app-id") as command:
            self.assertEqual("app-id", observer.container_id("app1", "spring", "a" * 40))
        self.assertIn("org.opencontainers.image.revision", " ".join(command.call_args.args[0]))

    def test_nginx_record_replaces_raw_upstream_with_manifest_role(self):
        raw = {
            "timestamp": "2026-08-18T09:01:02+09:00",
            "event": "nginx_request_timing",
            "method": "GET",
            "routeGroup": "api",
            "status": "200",
            "requestTimeSeconds": "0.150",
            "upstreamResponseTimeSeconds": "0.100, 0.040",
            "upstreamAddress": "172.30.1.2:8080, 10.0.2.20:8080",
        }
        record = nginx.sanitize_record(
            raw,
            app1_addresses={"172.30.1.2"},
            app2_addresses={"10.0.2.20"},
            deployment={
                "environment": "performance", "stackId": "reference-demo", "instanceId": "i-app1", "release": "a" * 40
            },
        )

        self.assertEqual("app2", record["upstreamRole"])
        self.assertEqual("2026-08-18T00:01:02Z", record["timestamp"])
        self.assertEqual(0.04, record["upstreamResponseTimeSeconds"])
        self.assertEqual(nginx.OUTPUT_FIELDS, set(record))
        self.assertFalse(set(record) & nginx.FORBIDDEN_FIELDS)
        self.assertNotIn("10.0.2.20", json.dumps(record))

    def test_nginx_record_drops_unmapped_upstream_and_unbounded_method(self):
        raw = {
            "timestamp": "2026-08-18T00:01:02Z", "event": "nginx_request_timing", "method": "TRACE",
            "routeGroup": "api", "status": 200, "requestTimeSeconds": 0.1,
            "upstreamResponseTimeSeconds": 0.1, "upstreamAddress": "203.0.113.4:8080",
        }
        deployment = {"environment": "performance", "stackId": "reference-demo", "instanceId": "i-app1", "release": "a" * 40}
        self.assertIsNone(nginx.sanitize_record(raw, app1_addresses={"172.30.1.2"}, app2_addresses={"10.0.2.20"}, deployment=deployment))
        raw["method"] = "GET"
        raw["upstreamAddress"] = "10.0.2.20:8080"
        deployment["stackId"] = "unbounded,stack"
        self.assertIsNone(nginx.sanitize_record(raw, app1_addresses={"172.30.1.2"}, app2_addresses={"10.0.2.20"}, deployment=deployment))

    def test_manifest_and_queries_pin_one_utc_release_without_capacity_thresholds(self):
        manifest = self.manifest()
        collector.validate_manifest(manifest)
        promql = collector.promql_queries(manifest)
        sql = collector.metric_sql_queries(manifest)

        self.assertEqual(set(collector.REQUIRED_PROMQL_RESULTS), set(promql))
        self.assertEqual(sum(len(scopes) for scopes in collector.CLASSIC_SCOPES.values()), len(sql))
        for query in (*promql.values(), *sql.values()):
            self.assertIn("a" * 40, query)
            self.assertIn("reference-demo", query)
            self.assertNotIn("threshold", query.lower())
            self.assertNotIn("sla", query.lower())
        for query in promql.values():
            self.assertIn('"stackId"', query)
            self.assertIn('"release"', query)
            self.assertNotIn('"@resource.', query)
        for query in sql.values():
            self.assertIn('"stackId"', query)
            self.assertIn('"release"', query)
            self.assertIn('"role"', query)
            self.assertIn('"service"', query)
        self.assertIn('MAX("albam_host_memory_used_bytes")', next(iter(sql.values())))

        role_response = {
            "data": {"result": [{"metric": {"@resource.role": "app1"}, "values": [[manifest["startedAt"], "1"]]}]}
        }
        self.assertTrue(collector.promql_has_phase_role_values(role_response, manifest, "baseline", "app1"))
        self.assertFalse(collector.promql_has_phase_role_values(role_response, manifest, "baseline", "app2"))

        invalid = self.manifest()
        invalid["stackId"] = "perf' OR 1=1"
        with self.assertRaises(ValueError):
            collector.validate_manifest(invalid)

    def test_cloudwatch_metric_data_queries_use_bounded_periods(self):
        source = (ROOT / "scripts/collect-ops02-evidence.py").read_text(encoding="utf-8")
        self.assertIn('"source": "cloudwatch-metric-data"', source)
        self.assertIn('query_http_percentile(cloudwatch, "p95", manifest)', source)
        self.assertIn('"Expression": query, "Period": 60, "ReturnData": True', source)

    def test_pending_recovery_requires_ordered_saturated_then_zero_samples(self):
        recovered = {"data": {"result": [{"values": [[1, "0"], [2, "2"], [3, "1"], [4, "0"]]}]}}
        reversed_only = {"data": {"result": [{"values": [[1, "0"], [2, "0"], [3, "2"]]}]}}
        self.assertTrue(collector.ordered_pending_recovery(recovered))
        self.assertFalse(collector.ordered_pending_recovery(reversed_only))

    def test_phase_validation_pins_pool_wait_and_recovery_windows(self):
        manifest = self.manifest()
        db_wait = collector.parse_utc("2026-08-18T00:12:00Z").timestamp()
        recovery = collector.parse_utc("2026-08-18T00:17:00Z").timestamp()
        response = {"data": {"result": [{"values": [[db_wait, "2"], [recovery, "0"]]}]}}
        wrong_phase = {"data": {"result": [{"values": [[db_wait, "2"], [db_wait + 1, "0"]]}]}}

        self.assertTrue(collector.ordered_pending_recovery(response, manifest))
        self.assertFalse(collector.ordered_pending_recovery(wrong_phase, manifest))
        self.assertTrue(collector.promql_has_phase_values(response, manifest, "recovery"))

    def test_controlled_app2_delay_increases_then_recovers(self):
        manifest = self.manifest()
        rows = [
            {"timestamp": "2026-08-18T00:01:00Z", "upstreamRole": "app2", "upstreamResponseTimeSeconds": "0.05"},
            {"timestamp": "2026-08-18T00:06:00Z", "upstreamRole": "app2", "upstreamResponseTimeSeconds": "0.45"},
            {"timestamp": "2026-08-18T00:16:00Z", "upstreamRole": "app2", "upstreamResponseTimeSeconds": "0.06"},
        ]

        self.assertEqual(0.05, collector.upstream_latency_median(rows, manifest, "baseline", "app2"))
        self.assertEqual(0.45, collector.upstream_latency_median(rows, manifest, "slow-request", "app2"))
        self.assertEqual(0.06, collector.upstream_latency_median(rows, manifest, "recovery", "app2"))
        summary = collector.upstream_latency_summary(rows, manifest)
        self.assertEqual(1, summary["slow-request"]["app2SampleCount"])

    def test_nginx_observer_appends_one_poll_with_one_fsync(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(nginx.os, "fsync") as fsync:
            output = Path(directory) / "nginx-timing.json"
            nginx.append_records(output, [{"event": "one"}, {"event": "two"}], 1024 * 1024)

            self.assertEqual(2, len(output.read_text(encoding="utf-8").splitlines()))
            fsync.assert_called_once()

    def test_alarm_evidence_is_bounded_to_the_same_operations_contract(self):
        manifest = self.manifest()
        client = mock.Mock()
        client.describe_alarms.return_value = {
            "MetricAlarms": [{"AlarmName": "albam-mate-reference-demo-app1-memory", "StateValue": "OK"}]
        }
        client.describe_alarm_history.return_value = {"AlarmHistoryItems": []}
        contract = {
            "stackId": manifest["stackId"],
            "suppressedAlarmNames": ["albam-mate-reference-demo-app1-memory"],
        }

        alarms = collector.query_alarms(client, contract, manifest)

        self.assertEqual(contract["suppressedAlarmNames"], alarms["expectedAlarmNames"])
        client.describe_alarm_history.assert_called_once()
        with self.assertRaises(ValueError):
            collector.query_alarms(client, dict(contract, stackId="another-stack"), manifest)

    def test_ansible_and_cloudwatch_contract_owns_only_sanitized_nginx_log(self):
        template = (ROOT / "ansible/roles/cloudwatch_agent/templates/amazon-cloudwatch-agent.json.j2").read_text(encoding="utf-8")
        tasks = (ROOT / "ansible/roles/cloudwatch_agent/tasks/main.yml").read_text(encoding="utf-8")
        deploy = (ROOT / "ansible/playbooks/deploy.yml").read_text(encoding="utf-8")
        self.assertIn('"file_path": "/var/log/albam-mate/nginx-timing.json*"', template)
        self.assertNotIn('/var/lib/docker/containers/*', template)
        self.assertIn('"InstanceId": "${aws:InstanceId}"', template)
        self.assertIn('"service_address": "127.0.0.1:8125"', template)
        for helper in ("ops02-observer.py", "nginx-timing-observer.py"):
            self.assertIn(f"src: {helper}", tasks)
            self.assertTrue((ROLE_FILES / helper).is_file())
        self.assertGreaterEqual(deploy.count('ALBAM_MATE_RELEASE: "{{ release_sha }}"'), 4)

    def test_terraform_dashboard_uses_actual_metric_names_and_release_groups(self):
        monitoring = (ROOT / "stacks/aws/p1/monitoring.tf").read_text(encoding="utf-8")
        ops02 = monitoring.split('resource "aws_cloudwatch_dashboard" "ops02_latency_saturation"', 1)[1]
        for name in collector.REQUIRED_PROMQL:
            self.assertIn(name, monitoring)
        for name in collector.CLASSIC_METRIC_NAMES.values():
            self.assertIn(name, monitoring)
        self.assertIn("upstreamRole, release", monitoring)
        self.assertIn('GROUP BY \\"role\\", \\"release\\"', monitoring)
        self.assertIn('\\"stackId\\"', monitoring)
        self.assertNotIn('@resource.stackId', monitoring)
        self.assertEqual(6, ops02.count('type   = "metric"'))
        self.assertNotIn('language = "SQL"', ops02)
        for query_name in (
            "host_used",
            "host_total",
            "container_used",
            "container_limit",
            "postgres_wait",
            "redis_latency",
        ):
            self.assertIn(f"expression = local.ops02_metric_sql.{query_name}", ops02)
        self.assertEqual(6, ops02.count("metrics = ["))
        self.assertNotIn("threshold", ops02.lower())

    def test_four_immutable_runs_build_one_fixed_sha_manifest(self):
        phases = ("baseline", "slow-request", "db-pool-wait", "recovery")
        app_sha = "d45ac020cf689bed679a8d7f11ebdf956eb7a800"
        infra_sha = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            results = Path(directory)
            for index, phase in enumerate(phases):
                run_id = f"ops02-contract-{phase}"
                run_dir = results / run_id
                run_dir.mkdir()
                manifest = {
                    "runId": run_id,
                    "stackId": "reference-demo",
                    "scenario": "ops02-latency-saturation.js",
                    "releaseSha": app_sha,
                    "backendImage": "backend@sha256:" + "1" * 64,
                    "webImage": "web@sha256:" + "2" * 64,
                    "postgresImage": "postgres@sha256:" + "3" * 64,
                    "redisImage": "redis@sha256:" + "4" * 64,
                    "fixtureUserCount": 100,
                    "notificationBacklog": {"applied": False, "roomCount": 0},
                    "scenarioEnvironment": {"OPS02_PHASE": phase, "ALBAM_MATE_RELEASE": app_sha},
                    "startedAt": f"2026-08-19T00:0{index * 2}:00Z",
                    "finishedAt": f"2026-08-19T00:0{index * 2 + 1}:00Z",
                }
                (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                (run_dir / "infra-source.json").write_text(
                    json.dumps({"head": infra_sha, "dirty": False}), encoding="utf-8"
                )

            combined = manifest_builder.build_manifest(
                results_dir=results,
                run_prefix="ops02-contract",
                environment="perf",
                app_sha=app_sha,
                infra_sha=infra_sha,
            )

        collector.validate_manifest(combined)
        self.assertEqual(app_sha, combined["appMergeSha"])
        self.assertEqual(infra_sha, combined["infraMergeSha"])
        self.assertEqual(list(phases), [phase["name"] for phase in combined["phases"]])
        self.assertEqual("2026-08-19T00:01:00Z", combined["phases"][0]["finishedAt"])
        self.assertEqual("2026-08-19T00:02:00Z", combined["phases"][1]["startedAt"])
        self.assertEqual("ops02-contract-recovery", combined["phases"][-1]["sourceRunId"])
        self.assertEqual(100, combined["fixture"]["userCount"])

    def test_manifest_builder_rejects_missing_digest_identity(self):
        app_sha = "d45ac020cf689bed679a8d7f11ebdf956eb7a800"
        infra_sha = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            results = Path(directory)
            for phase in ("baseline", "slow-request", "db-pool-wait", "recovery"):
                run_dir = results / f"ops02-invalid-{phase}"
                run_dir.mkdir()
                (run_dir / "manifest.json").write_text(json.dumps({
                    "runId": f"ops02-invalid-{phase}", "stackId": "reference-demo",
                    "scenario": "ops02-latency-saturation.js", "releaseSha": app_sha,
                    "fixtureUserCount": 100, "notificationBacklog": {},
                    "scenarioEnvironment": {"OPS02_PHASE": phase, "ALBAM_MATE_RELEASE": app_sha},
                    "startedAt": "2026-08-19T00:00:00Z", "finishedAt": "2026-08-19T00:01:00Z",
                }), encoding="utf-8")
                (run_dir / "infra-source.json").write_text(
                    json.dumps({"head": infra_sha, "dirty": False}), encoding="utf-8"
                )
            with self.assertRaisesRegex(ValueError, "digest-pinned image"):
                manifest_builder.build_manifest(
                    results_dir=results, run_prefix="ops02-invalid", environment="perf",
                    app_sha=app_sha, infra_sha=infra_sha,
                )

    def test_batch_runner_pins_merge_sha_and_always_cleans_injection(self):
        runner = (ROOT / "run.sh").read_text(encoding="utf-8")
        load_runner = (ROOT / "run-auth-notification.sh").read_text(encoding="utf-8")
        injection = (ROOT / "ansible/playbooks/ops02-injection.yml").read_text(encoding="utf-8")
        common = (ROOT / "ansible/roles/common/tasks/main.yml").read_text(encoding="utf-8")
        document = (ROOT / "docs/OPS02_OBSERVABILITY.md").read_text(encoding="utf-8")

        expected_sha = "d45ac020cf689bed679a8d7f11ebdf956eb7a800"
        self.assertIn(f'OPS02_APP_MERGE_SHA="{expected_sha}"', runner)
        self.assertIn("release-sha <app-sha>", runner)
        self.assertIn("ops02-measure --run-id <id> --infra-sha <sha>", runner)
        self.assertIn("trap 'cleanup_active_injection || true' EXIT", runner)
        self.assertIn("trap 'cleanup_active_injection || true; exit 143' TERM", runner)
        self.assertIn('OPS02_ACTIVE_INJECTION=""', runner)
        self.assertIn('[ -n "${OPS02_ACTIVE_INJECTION:-}" ] || return 0', runner)
        self.assertNotIn('local active_injection=""', runner)
        self.assertIn('OPS02_RATE=4', runner)
        self.assertIn('OPS02_PRE_ALLOCATED_VUS=100 OPS02_MAX_VUS=100', runner)
        self.assertNotIn('OPS02_PRE_ALLOCATED_VUS=40 OPS02_MAX_VUS=100', runner)
        self.assertIn('db_duration_seconds=60', runner)
        self.assertIn('tf destroy -input=false -auto-approve', runner)
        self.assertNotIn('\n  tf destroy\n', runner)
        self.assertIn('require_uint_range() {', runner)
        self.assertIn('""|*[!0-9]*) die "$name 은 $minimum 이상 $maximum 이하의 정수여야 합니다: $value"', runner)
        self.assertIn('[ "$value" -ge "$minimum" ] && [ "$value" -le "$maximum" ]', runner)
        self.assertIn('require_uint_range OPS02_DURATION_SECONDS "$duration_seconds" 60 300', runner)
        self.assertIn('MANAGEMENT_OTLP_METRICS_EXPORT_STEP: "10s"', runner)
        self.assertIn('teardown-block.json', runner)
        self.assertIn('OPS-02 evidence가 완료되지 않아 destroy를 거부합니다', runner)
        self.assertIn('bash "$REPO_ROOT/run.sh" down "$@"', load_runner)
        self.assertIn("OPS02_PHASE: '${OPS02_PHASE:-}'", load_runner)
        self.assertIn("ops02-latency-saturation)", load_runner)
        self.assertIn("name: iproute-tc", common)
        self.assertIn("'netem' not in ops02_qdisc_before.stdout", injection)
        self.assertIn("Refuse to clear another run's network state", injection)
        self.assertIn("Resolve the primary network device before injection", injection)
        self.assertIn("Resolve the deployed PostgreSQL container before injection", injection)
        self.assertIn("Inspect the owned PostgreSQL container network namespace", injection)
        self.assertIn("['nsenter', '--target', ops02_container_pid, '--net', 'tc']", injection)
        self.assertIn("ops02_network_device", injection)
        self.assertIn("targetKind", injection)
        self.assertIn("containerId", injection)
        self.assertIn("networkDevice", injection)
        self.assertNotIn("- eth0", injection)
        self.assertIn("qdiscBefore", injection)
        self.assertNotIn("| sort | join('\\n')", injection)
        self.assertIn("limit 10240p flows 1024 quantum 9015 target 5ms", injection)
        self.assertIn("--on-active=20m", injection)
        self.assertIn("Require an active TTL fallback immediately before injection", injection)
        cleanup_source = (
            ROOT / "ansible/playbooks/files/ops02-netem-cleanup.py"
        ).read_text(encoding="utf-8")
        self.assertIn('owner.get("runId") != run_id', cleanup_source)
        self.assertIn("Clear only the owner-verified network delay", injection)
        self.assertNotIn("name: Clear the controlled network delay", injection)
        self.assertIn("'applied': false", injection)
        self.assertIn("'applied': true", injection)
        self.assertIn("'qdiscApplied':", injection)
        self.assertIn("src: ops02-netem-cleanup.py", injection)
        self.assertIn('"/run/albam-mate/ops02-netem-{{ ops02_target_role }}.owner"', injection)
        self.assertIn("after verified cleanup", injection)
        self.assertIn('--operations-contract "$(host_path "$operations_contract_file")"', runner)
        self.assertIn(expected_sha, document)
        self.assertNotIn("0d0507717a1b9dd5eb4df75745813fcba77a8a06", document)

    def test_ttl_cleanup_distinguishes_armed_applied_and_restored_states(self):
        baseline = sorted([
            "qdisc mq 0: root",
            "qdisc fq_codel 0: parent :2 quantum 9015",
            "qdisc fq_codel 0: parent :1 quantum 9015",
        ])
        restored_output = list(reversed(baseline))

        def write_marker(path, applied):
            payload = {
                "runId": "ops02-test",
                "targetKind": "host",
                "containerId": "",
                "networkDevice": "ens5",
                "delayMs": 400,
                "applied": applied,
                "qdiscBefore": baseline,
            }
            if applied:
                payload["qdiscApplied"] = ["qdisc netem 8001: root limit 1000 delay 400.0ms"]
            path.write_text(json.dumps(payload), encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "owner.json"
            state = {"qdisc": ["qdisc netem 8001: root limit 1000 delay 400.0ms"]}

            def runner(argv, **kwargs):
                if "show" in argv:
                    return type("Result", (), {"stdout": "\n".join(state["qdisc"]) + "\n"})()
                state["qdisc"] = restored_output.copy()
                return type("Result", (), {"stdout": ""})()

            write_marker(marker, False)
            self.assertTrue(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertFalse(marker.exists())

            write_marker(marker, True)
            state["qdisc"] = baseline.copy()
            self.assertTrue(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertFalse(marker.exists())

            write_marker(marker, False)
            state["qdisc"] = baseline.copy()
            self.assertFalse(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertTrue(marker.exists())

            state["qdisc"] = ["qdisc tbf 8002: root rate 1Mbit"]
            self.assertFalse(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertTrue(marker.exists())

            state["qdisc"] = ["qdisc netem 8003: parent :1 limit 1000 delay 400ms"]
            self.assertFalse(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertTrue(marker.exists())

            marker.unlink()
            write_marker(marker, True)
            state["qdisc"] = ["qdisc netem 9000: root limit 1000 delay 400.0ms"]
            self.assertFalse(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertTrue(marker.exists())

            marker.unlink()
            malformed = {
                "runId": "ops02-test",
                "targetKind": "host",
                "containerId": "",
                "networkDevice": "ens5",
                "delayMs": 400,
                "applied": "true",
                "qdiscBefore": baseline,
            }
            marker.write_text(json.dumps(malformed), encoding="utf-8")
            state["qdisc"] = ["qdisc netem 8001: root limit 1000 delay 400ms"]
            self.assertFalse(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertTrue(marker.exists())
            self.assertIn("netem", state["qdisc"][0])

            marker.unlink()
            payload = {
                "runId": "ops02-test",
                "targetKind": "host",
                "containerId": "",
                "networkDevice": "ens5",
                "delayMs": 1500,
                "applied": False,
                "qdiscBefore": baseline,
            }
            marker.write_text(json.dumps(payload), encoding="utf-8")
            state["qdisc"] = ["qdisc netem 8004: root limit 1000 delay 1.5s"]
            self.assertTrue(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertFalse(marker.exists())

    def test_ttl_cleanup_targets_only_the_owned_container_network_namespace(self):
        container_id = "a" * 64
        baseline = ["qdisc noqueue 0: root refcnt 2"]
        applied = ["qdisc netem 8001: root refcnt 2 limit 1000 delay 1.5s"]

        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "owner.json"
            marker.write_text(json.dumps({
                "runId": "ops02-test",
                "targetKind": "container",
                "containerId": container_id,
                "networkDevice": "eth0",
                "delayMs": 1500,
                "applied": True,
                "qdiscBefore": baseline,
                "qdiscApplied": applied,
            }), encoding="utf-8")
            state = {"qdisc": applied.copy(), "commands": []}

            def runner(argv, **kwargs):
                state["commands"].append(argv)
                if argv[:3] == ["docker", "inspect", "--format"]:
                    self.assertEqual("{{.State.Pid}}", argv[3])
                    self.assertEqual(container_id, argv[4])
                    return type("Result", (), {"stdout": "4242\n"})()
                self.assertEqual(
                    ["nsenter", "--target", "4242", "--net", "tc"], argv[:5]
                )
                if "show" in argv:
                    return type("Result", (), {"stdout": "\n".join(state["qdisc"]) + "\n"})()
                state["qdisc"] = baseline.copy()
                return type("Result", (), {"stdout": ""})()

            self.assertTrue(netem_cleanup.cleanup(marker, "ops02-test", runner))
            self.assertFalse(marker.exists())
            self.assertTrue(any("delete" in command for command in state["commands"]))


if __name__ == "__main__":
    unittest.main()
