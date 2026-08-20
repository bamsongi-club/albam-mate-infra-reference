#!/usr/bin/env python3

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROLE_FILES = Path(__file__).parents[1] / "ansible/roles/cloudwatch_agent/files"
SCRIPT = ROLE_FILES / "container-observer.py"
SPEC = importlib.util.spec_from_file_location("container_observer", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class ContainerObserverTest(unittest.TestCase):
    def test_statsd_payload_uses_only_bounded_deployment_dimensions(self):
        payload = MODULE.statsd_payload(
            "albam.container.running",
            1,
            {
                "environment": "performance",
                "stackId": "reference-demo",
                "service": "spring",
                "role": "app1",
                "instanceId": "i-0123456789abcdef0",
                "release": "a" * 40,
            },
        ).decode("ascii")

        self.assertEqual(
            "albam.container.running:1|g|#environment:performance,stackId:reference-demo,"
            "service:spring,role:app1,instanceId:i-0123456789abcdef0,release:" + "a" * 40,
            payload,
        )
        self.assertNotIn("containerId", payload)
        self.assertNotIn("containerName", payload)

    def test_oom_count_is_persisted_only_for_expected_service_and_release(self):
        with tempfile.TemporaryDirectory() as directory:
            args = mock.Mock(
                expected_services="spring,web",
                state_file=str(Path(directory) / "state.json"),
            )
            observer = MODULE.Observer(args)

            observer.record_oom("spring", "b" * 40)
            observer.record_oom("unknown", "b" * 40)
            observer.record_oom("spring", "not-a-release")

            self.assertEqual({"b" * 40 + "/spring": 1}, observer.state["oomCounts"])
            observer.sock.close()

    @mock.patch.object(MODULE.subprocess, "check_output")
    def test_missing_expected_container_emits_a_stable_down_sample(self, check_output):
        check_output.return_value = ""

        value = MODULE.inspect_project("app2", ("spring",), "c" * 40)

        self.assertEqual(
            {
                "spring": {
                    "release": "c" * 40,
                    "running": 0,
                    "restartCount": 0,
                    "health": "none",
                }
            },
            value,
        )

    def test_cloudwatch_agent_binds_otlp_to_docker_gateway_and_statsd_to_loopback(self):
        template = (
            Path(__file__).parents[1]
            / "ansible/roles/cloudwatch_agent/templates/amazon-cloudwatch-agent.json.j2"
        ).read_text(encoding="utf-8")

        self.assertIn('"http_endpoint": "{{ albam_mate_docker_host_gateway }}:4318"', template)
        self.assertNotIn('"http_endpoint": "0.0.0.0:4318"', template)
        self.assertIn('"service_address": "127.0.0.1:8125"', template)

    def test_event_poll_recovers_a_gap_and_deduplicates_replayed_oom_events(self):
        with tempfile.TemporaryDirectory() as directory:
            args = mock.Mock(
                expected_services="spring",
                state_file=str(Path(directory) / "state.json"),
                project="app2",
            )
            observer = MODULE.Observer(args)
            observer.state["lastEventNano"] = 1_000_000_000
            event = {
                "Action": "oom",
                "id": "local-only-container-id",
                "timeNano": 2_000_000_000,
                "Actor": {
                    "Attributes": {
                        "com.docker.compose.service": "spring",
                        "org.opencontainers.image.revision": "d" * 40,
                    }
                },
            }
            replayed = "\n".join((json.dumps(event), json.dumps({**event, "timeNano": 2_500_000_000})))

            with mock.patch.object(MODULE.subprocess, "check_output", return_value=replayed) as check_output:
                with mock.patch.object(MODULE.time, "time_ns", return_value=3_000_000_000):
                    observer.collect_events_once()
                    observer.collect_events_once()

            self.assertEqual(2, observer.state["oomCounts"]["d" * 40 + "/spring"])
            self.assertEqual(2, len(observer.state["processedEventHashes"]))
            first_command = check_output.call_args_list[0].args[0]
            self.assertEqual("1", first_command[first_command.index("--since") + 1])
            persisted = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
            self.assertNotIn("local-only-container-id", json.dumps(persisted))
            observer.sock.close()

    def test_oom_count_and_event_identity_are_committed_atomically_before_a_malformed_event(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            args = mock.Mock(
                expected_services="spring",
                state_file=str(state_path),
                project="app2",
            )
            event = {
                "Action": "oom",
                "id": "local-only-container-id",
                "timeNano": 2_000_000_000,
                "Actor": {
                    "Attributes": {
                        "com.docker.compose.service": "spring",
                        "org.opencontainers.image.revision": "e" * 40,
                    }
                },
            }
            output = json.dumps(event) + "\n{malformed\n"

            first = MODULE.Observer(args)
            first.state["lastEventNano"] = 1_000_000_000
            with mock.patch.object(MODULE.subprocess, "check_output", return_value=output):
                with mock.patch.object(MODULE.time, "time_ns", return_value=3_000_000_000):
                    first.collect_events_once()
            first.sock.close()

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(1, persisted["oomCounts"]["e" * 40 + "/spring"])
            self.assertEqual(1, len(persisted["processedEventHashes"]))

            restarted = MODULE.Observer(args)
            with mock.patch.object(MODULE.subprocess, "check_output", return_value=output):
                with mock.patch.object(MODULE.time, "time_ns", return_value=4_000_000_000):
                    restarted.collect_events_once()

            self.assertEqual(1, restarted.state["oomCounts"]["e" * 40 + "/spring"])
            restarted.sock.close()

    def test_otlp_firewall_allows_only_the_role_scoped_bridge(self):
        helper = (ROLE_FILES / "otlp-firewall.sh").read_text(encoding="utf-8")

        self.assertIn('-i "$docker_bridge_interface"', helper)
        self.assertIn('-s "$docker_source_cidr"', helper)
        self.assertIn('^172\\.30\\.[12]\\.0/24$', helper)
        self.assertIn('readonly -a reject_rule=', helper)
        self.assertIn('--dport "$otlp_port"', helper)

    def test_release_bundle_pins_the_role_scoped_compose_networks(self):
        runner = (Path(__file__).parents[1] / "run.sh").read_text(encoding="utf-8")

        self.assertIn("name: albam-mate-app1-observability", runner)
        self.assertIn("name: albam-mate-app2-observability", runner)
        self.assertIn("printf '    networks:\\n      - application\\n'", runner)
        self.assertIn("render_spring_override '172.30.1.1'", runner)
        self.assertIn("render_spring_override '172.30.2.1'", runner)
        self.assertIn("ALBAM_MATE_OTLP_METRICS_URL", runner)

    def test_cloudwatch_role_owns_every_copied_helper(self):
        tasks = (
            Path(__file__).parents[1] / "ansible/roles/cloudwatch_agent/tasks/main.yml"
        ).read_text(encoding="utf-8")

        for helper in ("container-observer.py", "otlp-firewall.sh", "ops02-observer.py", "nginx-timing-observer.py"):
            self.assertIn(f"src: {helper}", tasks)
            self.assertTrue((ROLE_FILES / helper).is_file())


if __name__ == "__main__":
    unittest.main()
