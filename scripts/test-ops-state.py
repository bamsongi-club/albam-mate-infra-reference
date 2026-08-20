#!/usr/bin/env python3

import json
import os
import signal
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from unittest.mock import Mock, patch

from ops_state import (
    Contract,
    AwsCliBackend,
    OperationState,
    OperationsManager,
    OpsError,
    STATE_ACTIVE,
    STATE_PLANNED_STOP,
    START_ORDER,
    STOP_ORDER,
    canonical_json,
    format_utc,
    sha256_hex,
    parser,
    terminate_process_tree,
)


class AwsCliBackendCredentialTest(unittest.TestCase):
    def test_run_locked_parser_keeps_subcommand_and_child_command_separate(self) -> None:
        args = parser().parse_args(
            [
                "--release",
                RELEASE,
                "run-locked",
                "--guard",
                "active",
                "--confirm-stack-id",
                "reference-demo",
                "--",
                "bash",
                "run.sh",
                "__up-locked",
            ]
        )

        self.assertEqual("run-locked", args.command)
        self.assertEqual(["--", "bash", "run.sh", "__up-locked"], args.locked_command)

    def test_posix_process_tree_termination_targets_the_child_session(self) -> None:
        process = Mock()
        process.pid = 4242
        process.poll.return_value = None
        process.wait.return_value = 0
        original_name = os.name
        had_killpg = hasattr(os, "killpg")
        original_killpg = getattr(os, "killpg", None)
        calls: list[tuple[int, int]] = []
        try:
            os.name = "posix"  # type: ignore[misc]
            setattr(os, "killpg", lambda process_group, requested_signal: calls.append((process_group, requested_signal)))
            terminate_process_tree(process)
        finally:
            os.name = original_name  # type: ignore[misc]
            if had_killpg:
                setattr(os, "killpg", original_killpg)
            else:
                delattr(os, "killpg")

        self.assertEqual([(4242, signal.SIGTERM)], calls)
        process.wait.assert_called_once_with(timeout=10)

    def test_environment_credentials_take_precedence_over_named_profile(self) -> None:
        original = dict(os.environ)
        try:
            os.environ.update(
                {
                    "AWS_PROFILE": "default",
                    "AWS_ACCESS_KEY_ID": "AKIA" + "A" * 16,
                    "AWS_SECRET_ACCESS_KEY": "s" * 40,
                }
            )
            backend = AwsCliBackend(Contract.from_mapping(contract_mapping()))
            self.assertIsNone(backend.profile)
        finally:
            os.environ.clear()
            os.environ.update(original)

    def test_delete_state_targets_the_contract_parameter(self) -> None:
        backend = AwsCliBackend(Contract.from_mapping(contract_mapping()))
        backend._run = Mock(return_value={})  # type: ignore[method-assign]

        backend.delete_state()

        backend._run.assert_called_once_with(
            "ssm",
            "delete-parameter",
            {"Name": "/albam-mate/ops/reference-demo/state"},
        )

    def test_observability_verification_emits_fresh_probe_on_both_app_nodes(self) -> None:
        value = contract_mapping()
        value["applicationLogGroups"] = ["/albam-mate/perf/reference-demo/app1", "/albam-mate/perf/reference-demo/app2"]
        value["metricChecks"] = []
        backend = AwsCliBackend(Contract.from_mapping(value))
        calls: list[tuple[str, str, Mapping[str, Any]]] = []

        def fake_run(service: str, operation: str, parameters: Mapping[str, Any]) -> Mapping[str, Any]:
            calls.append((service, operation, parameters))
            if service == "ssm" and operation == "send-command":
                return {"Command": {"CommandId": f"command-{len(calls)}"}}
            if service == "ssm" and operation == "get-command-invocation":
                return {"Status": "Success"}
            if service == "logs" and operation == "filter-log-events":
                return {"events": [{"eventId": "probe"}]}
            raise AssertionError(f"unexpected call: {service} {operation}")

        backend._run = fake_run  # type: ignore[method-assign]
        backend._wait = Mock()  # type: ignore[method-assign]

        backend.verify_observability(RELEASE)

        send_calls = [parameters for service, operation, parameters in calls if service == "ssm" and operation == "send-command"]
        self.assertEqual([["i-app1"], ["i-app2"]], [call["InstanceIds"] for call in send_calls])
        self.assertTrue(all("ops-probe.json" in call["Parameters"]["commands"][0] for call in send_calls))
        log_calls = [parameters for service, operation, parameters in calls if service == "logs" and operation == "filter-log-events"]
        self.assertEqual(2, len(log_calls))
        self.assertTrue(all(RELEASE in call["filterPattern"] and "probeId" in call["filterPattern"] for call in log_calls))


RELEASE = "a" * 40
NOW = datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)


def contract_mapping() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "accountId": "123456789012",
        "region": "ap-northeast-2",
        "environment": "perf",
        "stackId": "reference-demo",
        "stateParameterName": "/albam-mate/ops/reference-demo/state",
        "lockTableName": "albam-mate-reference-demo-operations-lock",
        "receiptBucketName": "albam-mate-test-operations-receipts",
        "receiptPrefix": "receipts/v1/perf/reference-demo",
        "alertsTopicArn": "arn:aws:sns:ap-northeast-2:123456789012:ops",
        "overdueScheduleName": "albam-mate-reference-demo-planned-stop-overdue",
        "schedulerRoleArn": "arn:aws:iam::123456789012:role/scheduler",
        "suppressedAlarmNames": ["status", "memory"],
        "alertCycleAlarmNames": ["status", "memory", "ops04-cost-warning"],
        "instances": {
            "app1": "i-app1",
            "app2": "i-app2",
            "postgres": "i-postgres",
            "redis": "i-redis",
        },
        "applicationLogGroups": ["/albam-mate/app"],
        "metricChecks": [
            {
                "namespace": "CWAgent",
                "metricName": "mem_used_percent",
                "dimensions": {"InstanceId": "i-app1", "StackId": "reference-demo", "Role": "app-a"},
            }
        ],
    }


def state_mapping(state: str, *, receipt_id: str = "previous") -> dict[str, Any]:
    return OperationState(
        environment="perf",
        stack_id="reference-demo",
        release=RELEASE,
        state=state,
        declared_at="2026-08-16T10:00:00Z",
        planned_until="2026-08-17T10:00:00Z" if state == STATE_PLANNED_STOP else None,
        actor_arn="arn:aws:sts::123456789012:assumed-role/operator/reference-operator",
        receipt_id=receipt_id,
    ).to_mapping()


class FakeBackend:
    def __init__(self, state: Mapping[str, Any] | None) -> None:
        self.state = dict(state) if state else None
        self.schedule: dict[str, Any] | None = None
        self.alarms = {"status": True, "memory": True}
        self.instances = {role: "running" for role in START_ORDER}
        self.receipts: dict[str, bytes] = {}
        self.events: list[str] = []
        self.failures: dict[str, int] = {}
        self.criticals: list[str] = []
        self.alarm_states = {"status": "OK", "memory": "OK"}
        self.alarm_states["ops04-cost-warning"] = "OK"
        self.history: list[dict[str, Any]] = []
        self.lock_owner: str | None = None
        self.lock_expires_at = 0
        self._lock_guard = threading.Lock()

    def fail_once(self, name: str) -> None:
        self.failures[name] = self.failures.get(name, 0) + 1

    def _event(self, name: str) -> None:
        self.events.append(name)
        remaining = self.failures.get(name, 0)
        if remaining:
            self.failures[name] = remaining - 1
            raise OpsError(f"injected failure: {name}")

    def identity(self) -> Mapping[str, str]:
        return {
            "Account": "123456789012",
            "Arn": "arn:aws:sts::123456789012:assumed-role/operator/reference-operator",
            "UserId": "operator:reference-operator",
        }

    def acquire_transition_lock(self, owner_token: str, expires_at: int) -> None:
        self._event("acquire-lock")
        with self._lock_guard:
            if self.lock_owner is not None and self.lock_expires_at > int(time.time()):
                raise OpsError("Another operations transition already holds the lock")
            self.lock_owner = owner_token
            self.lock_expires_at = expires_at

    def release_transition_lock(self, owner_token: str) -> None:
        self._event("release-lock")
        with self._lock_guard:
            if self.lock_owner != owner_token:
                raise OpsError("Operations transition lock ownership was lost")
            self.lock_owner = None
            self.lock_expires_at = 0

    def renew_transition_lock(self, owner_token: str, expires_at: int) -> None:
        self._event("renew-lock")
        with self._lock_guard:
            if self.lock_owner != owner_token:
                raise OpsError("Operations transition lock ownership was lost")
            self.lock_expires_at = expires_at

    def get_state(self) -> Mapping[str, Any] | None:
        self._event("get-state")
        return dict(self.state) if self.state else None

    def put_state(self, value: Mapping[str, Any]) -> None:
        self._event("put-state")
        self.state = dict(value)

    def delete_state(self) -> None:
        self._event("delete-state")
        self.state = None

    def get_schedule(self) -> Mapping[str, Any] | None:
        self._event("get-schedule")
        return dict(self.schedule) if self.schedule else None

    def upsert_schedule(self, planned_until: str, receipt_id: str) -> None:
        self._event("upsert-schedule")
        self.schedule = {
            "name": "albam-mate-reference-demo-planned-stop-overdue",
            "plannedUntil": planned_until,
            "state": "ENABLED",
            "receiptId": receipt_id,
        }

    def delete_schedule(self) -> None:
        self._event("delete-schedule")
        self.schedule = None

    def alarm_actions(self) -> Mapping[str, bool]:
        self._event("get-alarms")
        return dict(self.alarms)

    def set_alarm_actions(self, enabled: bool) -> None:
        self._event(f"set-alarms-{str(enabled).lower()}")
        self.alarms = {name: enabled for name in self.alarms}

    def alarm_state(self, alarm_name: str) -> str:
        self._event(f"alarm-state-{alarm_name}")
        return self.alarm_states[alarm_name]

    def set_alarm_state(self, alarm_name: str, state: str, reason: str) -> None:
        self._event(f"set-alarm-state-{state.lower()}")
        self.alarm_states[alarm_name] = state
        self.history.append({"AlarmName": alarm_name, "State": state, "Reason": reason})

    def alarm_history(self, alarm_name: str, start: str) -> list[Mapping[str, Any]]:
        self._event("alarm-history")
        return [item for item in self.history if item["AlarmName"] == alarm_name]

    def instance_states(self) -> Mapping[str, str]:
        self._event("get-instances")
        return dict(self.instances)

    def stop_instance(self, role: str) -> None:
        self._event(f"stop-{role}")
        self.instances[role] = "stopped"

    def start_instance(self, role: str) -> None:
        self._event(f"start-{role}")
        self.instances[role] = "running"

    def verify_node(self, role: str, release: str) -> None:
        self._event(f"verify-node-{role}")
        if release != RELEASE:
            raise OpsError("release mismatch")

    def verify_observability(self, release: str) -> None:
        self._event("verify-observability")
        if release != RELEASE:
            raise OpsError("release mismatch")

    def put_receipt(self, key: str, body: bytes) -> Mapping[str, str]:
        self._event("put-receipt")
        if key in self.receipts:
            raise OpsError(f"receipt overwrite: {key}")
        self.receipts[key] = body
        return {"ETag": sha256_hex(body), "VersionId": f"v-{len(self.receipts)}"}

    def get_receipt(self, key: str) -> tuple[bytes, Mapping[str, str]]:
        self._event("get-receipt")
        index = list(self.receipts).index(key) + 1
        return self.receipts[key], {"ETag": sha256_hex(self.receipts[key]), "VersionId": f"v-{index}"}

    def publish_critical(self, subject: str, message: str) -> None:
        self.events.append("publish-critical")
        self.criticals.append(f"{subject}: {message}")


class ContractTest(unittest.TestCase):
    def test_contract_without_alert_cycle_allowlist_uses_suppressed_alarms(self) -> None:
        value = contract_mapping()
        del value["alertCycleAlarmNames"]
        contract = Contract.from_mapping(value)
        self.assertEqual(contract.suppressed_alarm_names, contract.alert_cycle_alarm_names)

    def test_contract_rejects_wrong_state_namespace(self) -> None:
        value = contract_mapping()
        value["stateParameterName"] = "/albam-mate/perf/reference-demo/state"
        with self.assertRaisesRegex(OpsError, "State parameter must be"):
            Contract.from_mapping(value)

    def test_active_state_rejects_planned_until(self) -> None:
        value = state_mapping(STATE_ACTIVE)
        value["plannedUntil"] = "2026-08-17T10:00:00Z"
        with self.assertRaisesRegex(OpsError, "ACTIVE state"):
            OperationState.from_mapping(value)

    def test_contract_rejects_suppressed_alarm_outside_alert_cycle_allowlist(self) -> None:
        value = contract_mapping()
        value["alertCycleAlarmNames"] = ["status", "ops04-cost-warning"]
        with self.assertRaisesRegex(OpsError, "suppressed alarm"):
            Contract.from_mapping(value)


class PlanStopTest(unittest.TestCase):
    def manager(self, backend: FakeBackend) -> OperationsManager:
        return OperationsManager(backend, Contract.from_mapping(contract_mapping()), RELEASE, NOW)

    def test_t1_t2_plan_stop_happy_path(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        planned_until = format_utc(NOW + timedelta(days=2))

        receipt_id = self.manager(backend).plan_stop(planned_until)

        self.assertTrue(receipt_id)
        self.assertEqual(STATE_PLANNED_STOP, backend.state["state"])
        self.assertEqual(planned_until, backend.state["plannedUntil"])
        self.assertEqual(planned_until, backend.schedule["plannedUntil"])
        self.assertEqual({"status": False, "memory": False}, backend.alarms)
        self.assertEqual({role: "stopped" for role in START_ORDER}, backend.instances)
        stop_events = [event for event in backend.events if event.startswith("stop-")]
        self.assertEqual([f"stop-{role}" for role in STOP_ORDER], stop_events)
        self.assertTrue(any(key.endswith("999-final.json") for key in backend.receipts))
        self.assertFalse(backend.criticals)

    def test_t1_rejects_more_than_seven_days_without_mutation(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        with self.assertRaisesRegex(OpsError, "no more than 7 days"):
            self.manager(backend).plan_stop(format_utc(NOW + timedelta(days=8)))
        self.assertEqual(STATE_ACTIVE, backend.state["state"])
        self.assertFalse(backend.receipts)

    def test_t2_pre_stop_failure_rolls_back_active_without_stopping(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        backend.fail_once("upsert-schedule")

        with self.assertRaisesRegex(OpsError, "injected failure"):
            self.manager(backend).plan_stop(format_utc(NOW + timedelta(days=1)))

        self.assertEqual(STATE_ACTIVE, backend.state["state"])
        self.assertIsNone(backend.schedule)
        self.assertEqual({"status": True, "memory": True}, backend.alarms)
        self.assertFalse(any(event.startswith("stop-") for event in backend.events))
        self.assertEqual(1, len(backend.criticals))

    def test_t2_preflight_failure_records_final_receipt_without_mutation(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        backend.fail_once("verify-observability")

        with self.assertRaisesRegex(OpsError, "injected failure"):
            self.manager(backend).plan_stop(format_utc(NOW + timedelta(days=1)))

        self.assertEqual(STATE_ACTIVE, backend.state["state"])
        self.assertIsNone(backend.schedule)
        self.assertEqual({"status": True, "memory": True}, backend.alarms)
        self.assertFalse(any(event.startswith("stop-") for event in backend.events))
        final = json.loads(next(body for key, body in backend.receipts.items() if key.endswith("999-final.json")))
        self.assertEqual("FAIL", final["result"])
        self.assertFalse(final["details"]["resourceStopStarted"])

    def test_t2_stop_partial_failure_keeps_planned_stop_and_actual_resources(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        backend.fail_once("stop-app1")

        with self.assertRaisesRegex(OpsError, "injected failure"):
            self.manager(backend).plan_stop(format_utc(NOW + timedelta(days=1)))

        self.assertEqual(STATE_PLANNED_STOP, backend.state["state"])
        self.assertEqual("stopped", backend.instances["app2"])
        self.assertEqual("running", backend.instances["app1"])
        self.assertEqual({"status": False, "memory": False}, backend.alarms)
        self.assertEqual(1, len(backend.criticals))

    def test_competing_restart_is_rejected_while_plan_stop_holds_transition_lock(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        entered_observability = threading.Event()
        continue_plan_stop = threading.Event()
        original_verify_observability = backend.verify_observability

        def blocking_verify_observability(release: str) -> None:
            entered_observability.set()
            if not continue_plan_stop.wait(timeout=5):
                raise OpsError("timed out waiting for concurrent transition assertion")
            original_verify_observability(release)

        backend.verify_observability = blocking_verify_observability  # type: ignore[method-assign]
        failure: list[Exception] = []

        def run_plan_stop() -> None:
            try:
                self.manager(backend).plan_stop(format_utc(NOW + timedelta(days=1)))
            except Exception as exc:  # pragma: no cover - assertion below reports the original error
                failure.append(exc)

        worker = threading.Thread(target=run_plan_stop)
        worker.start()
        self.assertTrue(entered_observability.wait(timeout=5))
        with self.assertRaisesRegex(OpsError, "already holds the lock"):
            self.manager(backend).restart()
        continue_plan_stop.set()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertFalse(failure)
        self.assertEqual(STATE_PLANNED_STOP, backend.state["state"])
        self.assertIsNone(backend.lock_owner)

    def test_expired_owner_stops_before_mutation_after_new_owner_takes_lock(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        entered_observability = threading.Event()
        continue_plan_stop = threading.Event()
        original_verify_observability = backend.verify_observability

        def blocking_verify_observability(release: str) -> None:
            entered_observability.set()
            if not continue_plan_stop.wait(timeout=5):
                raise OpsError("timed out waiting for replacement owner")
            original_verify_observability(release)

        backend.verify_observability = blocking_verify_observability  # type: ignore[method-assign]
        failure: list[Exception] = []

        def run_plan_stop() -> None:
            try:
                self.manager(backend).plan_stop(format_utc(NOW + timedelta(days=1)))
            except Exception as exc:
                failure.append(exc)

        worker = threading.Thread(target=run_plan_stop)
        worker.start()
        self.assertTrue(entered_observability.wait(timeout=5))
        with backend._lock_guard:
            backend.lock_owner = "replacement-owner"
            backend.lock_expires_at = int(time.time()) + 600
        continue_plan_stop.set()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(1, len(failure))
        self.assertRegex(str(failure[0]), "ownership was lost")
        self.assertEqual(STATE_ACTIVE, backend.state["state"])
        self.assertFalse(any(event.startswith("stop-") for event in backend.events))
        self.assertEqual("replacement-owner", backend.lock_owner)


class RestartTest(unittest.TestCase):
    def manager(self, backend: FakeBackend) -> OperationsManager:
        return OperationsManager(backend, Contract.from_mapping(contract_mapping()), RELEASE, NOW)

    def planned_backend(self) -> FakeBackend:
        backend = FakeBackend(state_mapping(STATE_PLANNED_STOP))
        backend.instances = {role: "stopped" for role in START_ORDER}
        backend.alarms = {"status": False, "memory": False}
        backend.schedule = {
            "name": "albam-mate-reference-demo-planned-stop-overdue",
            "plannedUntil": "2026-08-17T10:00:00Z",
            "state": "ENABLED",
        }
        return backend

    def test_t3_restart_verifies_before_active(self) -> None:
        backend = self.planned_backend()

        self.manager(backend).restart()

        start_events = [event for event in backend.events if event.startswith("start-")]
        self.assertEqual([f"start-{role}" for role in START_ORDER], start_events)
        self.assertEqual(STATE_ACTIVE, backend.state["state"])
        self.assertIsNone(backend.state["plannedUntil"])
        self.assertIsNone(backend.schedule)
        self.assertEqual({"status": True, "memory": True}, backend.alarms)
        self.assertFalse(backend.criticals)

    def test_t3_observability_failure_does_not_stop_or_declare_active(self) -> None:
        backend = self.planned_backend()
        backend.fail_once("verify-observability")

        with self.assertRaisesRegex(OpsError, "injected failure"):
            self.manager(backend).restart()

        self.assertEqual(STATE_PLANNED_STOP, backend.state["state"])
        self.assertEqual({role: "running" for role in START_ORDER}, backend.instances)
        self.assertFalse(any(event.startswith("stop-") for event in backend.events))
        self.assertIsNotNone(backend.schedule)
        self.assertEqual({"status": False, "memory": False}, backend.alarms)
        self.assertEqual(1, len(backend.criticals))

    def test_t3_failure_after_alarm_enable_restores_planned_stop_contract(self) -> None:
        backend = self.planned_backend()
        backend.fail_once("delete-schedule")

        with self.assertRaisesRegex(OpsError, "injected failure"):
            self.manager(backend).restart()

        self.assertEqual(STATE_PLANNED_STOP, backend.state["state"])
        self.assertEqual("2026-08-17T10:00:00Z", backend.schedule["plannedUntil"])
        self.assertEqual({"status": False, "memory": False}, backend.alarms)
        self.assertEqual({role: "running" for role in START_ORDER}, backend.instances)
        self.assertFalse(any(event.startswith("stop-") for event in backend.events))
        final = json.loads(next(body for key, body in backend.receipts.items() if key.endswith("999-final.json")))
        self.assertTrue(final["details"]["rollback"]["verified"])

    def test_receipts_form_a_hash_chain(self) -> None:
        backend = self.planned_backend()
        self.manager(backend).restart()
        ordered = sorted(backend.receipts.items())
        previous_key = None
        previous_sha = None
        for key, body in ordered:
            payload = json.loads(body)
            self.assertEqual(previous_key, payload["previousObjectKey"])
            self.assertEqual(previous_sha, payload["previousSha256"])
            previous_key = key
            previous_sha = sha256_hex(canonical_json(payload))


class GuardTest(unittest.TestCase):
    def manager(self, backend: FakeBackend) -> OperationsManager:
        return OperationsManager(backend, Contract.from_mapping(contract_mapping()), RELEASE, NOW)

    def test_general_deploy_is_blocked_during_planned_stop(self) -> None:
        backend = FakeBackend(state_mapping(STATE_PLANNED_STOP))
        with self.assertRaisesRegex(OpsError, "General apply/deploy is blocked"):
            self.manager(backend).assert_active_or_uninitialized()

    def test_destroy_is_blocked_when_schedule_exists(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        backend.schedule = {"state": "ENABLED", "plannedUntil": "2026-08-17T10:00:00Z"}
        with self.assertRaisesRegex(OpsError, "overdue schedule"):
            self.manager(backend).assert_destroy_safe()

    def test_successful_destroy_command_deletes_state_before_releasing_lock(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        process = Mock(returncode=0)
        process.poll.return_value = 0

        with patch("ops_state.subprocess.Popen", return_value=process):
            result = self.manager(backend).run_locked_command("destroy", ["terraform", "destroy"])

        self.assertEqual(0, result)
        self.assertIsNone(backend.state)
        self.assertLess(backend.events.index("delete-state"), backend.events.index("release-lock"))

    def test_failed_destroy_command_preserves_state(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        process = Mock(returncode=1)
        process.poll.return_value = 1

        with patch("ops_state.subprocess.Popen", return_value=process):
            result = self.manager(backend).run_locked_command("destroy", ["terraform", "destroy"])

        self.assertEqual(1, result)
        self.assertEqual(STATE_ACTIVE, backend.state["state"])
        self.assertNotIn("delete-state", backend.events)

    def test_t3_controlled_alarm_cycle_records_cloudwatch_and_pending_receiver_proof(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        receipt_id = self.manager(backend).verify_alert_cycle("status")
        self.assertTrue(receipt_id)
        self.assertEqual("OK", backend.alarm_states["status"])
        self.assertEqual(["ALARM", "OK"], [item["State"] for item in backend.history])
        final = json.loads(next(body for key, body in backend.receipts.items() if key.endswith("999-final.json")))
        self.assertEqual("PENDING_AWS_MEASUREMENT", final["details"]["snsReceiverEvidence"])

    def test_t6_ops04_alarm_is_verifiable_but_not_suppressed_during_planned_stop(self) -> None:
        backend = FakeBackend(state_mapping(STATE_ACTIVE))
        manager = self.manager(backend)
        self.assertNotIn("ops04-cost-warning", manager.contract.suppressed_alarm_names)
        receipt_id = manager.verify_alert_cycle("ops04-cost-warning")
        self.assertTrue(receipt_id)
        self.assertEqual("OK", backend.alarm_states["ops04-cost-warning"])


if __name__ == "__main__":
    unittest.main()
