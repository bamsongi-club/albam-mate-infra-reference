#!/usr/bin/env python3
"""Authenticated operations state transitions for an Albam Mate AWS stack.

The state machine is intentionally independent from boto3. Production calls use the
AWS CLI, while unit tests provide a deterministic in-memory backend.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol


UTC = timezone.utc
MAX_PLANNED_STOP = timedelta(days=7)
STOP_ORDER = ("app2", "app1", "redis", "postgres")
START_ORDER = ("postgres", "redis", "app2", "app1")
STATE_ACTIVE = "ACTIVE"
STATE_PLANNED_STOP = "PLANNED_STOP"
STATE_SCHEMA_VERSION = 1
OBSERVABILITY_PROBE_ROLES = ("app1", "app2")
OBSERVABILITY_LOG_WAIT_SECONDS = 120
TRANSITION_LOCK_TTL_SECONDS = 10 * 60
TRANSITION_LOCK_HEARTBEAT_SECONDS = 30


class OpsError(RuntimeError):
    """A contract or verified AWS operation failed."""


class AwsCommandError(OpsError):
    def __init__(self, command: list[str], stderr: str, returncode: int):
        super().__init__(f"AWS CLI failed ({returncode}): {' '.join(command[:3])}: {stderr.strip()}")
        self.command = command
        self.stderr = stderr
        self.returncode = returncode


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def format_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise OpsError(f"UTC timestamp must be YYYY-MM-DDTHH:MM:SSZ: {value}")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def terminate_process_tree(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            text=True,
            capture_output=True,
            check=False,
        )
    else:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                text=True,
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)


@dataclass(frozen=True)
class Contract:
    account_id: str
    region: str
    environment: str
    stack_id: str
    state_parameter_name: str
    lock_table_name: str
    receipt_bucket_name: str
    receipt_prefix: str
    alerts_topic_arn: str
    overdue_schedule_name: str
    scheduler_role_arn: str
    suppressed_alarm_names: tuple[str, ...]
    alert_cycle_alarm_names: tuple[str, ...]
    instances: Mapping[str, str]
    application_log_groups: tuple[str, ...]
    metric_checks: tuple[Mapping[str, Any], ...]

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Contract":
        if value.get("schemaVersion") != STATE_SCHEMA_VERSION:
            raise OpsError(f"Unsupported operations contract schema: {value.get('schemaVersion')}")
        required = (
            "accountId",
            "region",
            "environment",
            "stackId",
            "stateParameterName",
            "lockTableName",
            "receiptBucketName",
            "receiptPrefix",
            "alertsTopicArn",
            "overdueScheduleName",
            "schedulerRoleArn",
            "suppressedAlarmNames",
            "instances",
            "applicationLogGroups",
            "metricChecks",
        )
        missing = [name for name in required if value.get(name) in (None, "")]
        if missing:
            raise OpsError(f"Operations contract fields are missing: {', '.join(missing)}")
        instances = dict(value["instances"])
        if set(instances) != set(START_ORDER):
            raise OpsError(f"Operations contract instances must be exactly {sorted(START_ORDER)}")
        expected_state_name = f"/albam-mate/ops/{value['stackId']}/state"
        if value["stateParameterName"] != expected_state_name:
            raise OpsError(f"State parameter must be {expected_state_name}")
        alarms = tuple(value["suppressedAlarmNames"])
        if not alarms or len(set(alarms)) != len(alarms):
            raise OpsError("Suppressed alarm names must be non-empty and unique")
        alert_cycle_alarms = tuple(value.get("alertCycleAlarmNames", alarms))
        if not alert_cycle_alarms or len(set(alert_cycle_alarms)) != len(alert_cycle_alarms):
            raise OpsError("Alert-cycle alarm names must be non-empty and unique")
        if not set(alarms).issubset(alert_cycle_alarms):
            raise OpsError("Every suppressed alarm must also be approved for alert-cycle verification")
        return cls(
            account_id=str(value["accountId"]),
            region=str(value["region"]),
            environment=str(value["environment"]),
            stack_id=str(value["stackId"]),
            state_parameter_name=str(value["stateParameterName"]),
            lock_table_name=str(value["lockTableName"]),
            receipt_bucket_name=str(value["receiptBucketName"]),
            receipt_prefix=str(value["receiptPrefix"]),
            alerts_topic_arn=str(value["alertsTopicArn"]),
            overdue_schedule_name=str(value["overdueScheduleName"]),
            scheduler_role_arn=str(value["schedulerRoleArn"]),
            suppressed_alarm_names=alarms,
            alert_cycle_alarm_names=alert_cycle_alarms,
            instances=instances,
            application_log_groups=tuple(value["applicationLogGroups"]),
            metric_checks=tuple(value["metricChecks"]),
        )


@dataclass(frozen=True)
class OperationState:
    environment: str
    stack_id: str
    release: str
    state: str
    declared_at: str
    planned_until: str | None
    actor_arn: str
    receipt_id: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "OperationState":
        if value.get("schemaVersion") != STATE_SCHEMA_VERSION:
            raise OpsError(f"Unsupported state schema: {value.get('schemaVersion')}")
        state = value.get("state")
        if state not in (STATE_ACTIVE, STATE_PLANNED_STOP):
            raise OpsError(f"Unsupported operations state: {state}")
        planned_until = value.get("plannedUntil")
        if state == STATE_ACTIVE and planned_until is not None:
            raise OpsError("ACTIVE state must have plannedUntil=null")
        if state == STATE_PLANNED_STOP and not planned_until:
            raise OpsError("PLANNED_STOP state requires plannedUntil")
        parse_utc(str(value["declaredAt"]))
        if planned_until:
            parse_utc(str(planned_until))
        return cls(
            environment=str(value["environment"]),
            stack_id=str(value["stackId"]),
            release=str(value["release"]),
            state=str(state),
            declared_at=str(value["declaredAt"]),
            planned_until=str(planned_until) if planned_until else None,
            actor_arn=str(value["actorArn"]),
            receipt_id=str(value["receiptId"]),
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schemaVersion": STATE_SCHEMA_VERSION,
            "environment": self.environment,
            "stackId": self.stack_id,
            "release": self.release,
            "state": self.state,
            "declaredAt": self.declared_at,
            "plannedUntil": self.planned_until,
            "actorArn": self.actor_arn,
            "receiptId": self.receipt_id,
        }


class Backend(Protocol):
    def identity(self) -> Mapping[str, str]: ...
    def acquire_transition_lock(self, owner_token: str, expires_at: int) -> None: ...
    def renew_transition_lock(self, owner_token: str, expires_at: int) -> None: ...
    def release_transition_lock(self, owner_token: str) -> None: ...
    def get_state(self) -> Mapping[str, Any] | None: ...
    def put_state(self, value: Mapping[str, Any]) -> None: ...
    def delete_state(self) -> None: ...
    def get_schedule(self) -> Mapping[str, Any] | None: ...
    def upsert_schedule(self, planned_until: str, receipt_id: str) -> None: ...
    def delete_schedule(self) -> None: ...
    def alarm_actions(self) -> Mapping[str, bool]: ...
    def set_alarm_actions(self, enabled: bool) -> None: ...
    def alarm_state(self, alarm_name: str) -> str: ...
    def set_alarm_state(self, alarm_name: str, state: str, reason: str) -> None: ...
    def alarm_history(self, alarm_name: str, start: str) -> list[Mapping[str, Any]]: ...
    def instance_states(self) -> Mapping[str, str]: ...
    def stop_instance(self, role: str) -> None: ...
    def start_instance(self, role: str) -> None: ...
    def verify_node(self, role: str, release: str) -> None: ...
    def verify_observability(self, release: str) -> None: ...
    def put_receipt(self, key: str, body: bytes) -> Mapping[str, str]: ...
    def get_receipt(self, key: str) -> tuple[bytes, Mapping[str, str]]: ...
    def publish_critical(self, subject: str, message: str) -> None: ...


FENCED_BACKEND_METHODS = frozenset(
    {
        "delete_schedule",
        "delete_state",
        "publish_critical",
        "put_receipt",
        "put_state",
        "set_alarm_actions",
        "set_alarm_state",
        "start_instance",
        "stop_instance",
        "upsert_schedule",
        "verify_node",
        "verify_observability",
    }
)


class TransitionLease:
    def __init__(self, backend: Backend, operation: str) -> None:
        self.backend = backend
        self.owner_token = f"{operation}:{uuid.uuid4()}"
        self._stop = threading.Event()
        self._failure: Exception | None = None
        self._heartbeat: threading.Thread | None = None

    @staticmethod
    def _expires_at() -> int:
        return int(time.time()) + TRANSITION_LOCK_TTL_SECONDS

    def acquire(self) -> None:
        self.backend.acquire_transition_lock(self.owner_token, self._expires_at())
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._heartbeat.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(TRANSITION_LOCK_HEARTBEAT_SECONDS):
            try:
                self.backend.renew_transition_lock(self.owner_token, self._expires_at())
            except Exception as exc:
                self._failure = exc
                return

    def ensure_healthy(self) -> None:
        if self._failure is not None:
            raise OpsError(f"Operations transition lock renewal failed: {self._failure}") from self._failure

    def fence(self) -> None:
        self.ensure_healthy()
        self.backend.renew_transition_lock(self.owner_token, self._expires_at())

    def close(self) -> None:
        self._stop.set()
        if self._heartbeat is not None:
            self._heartbeat.join(timeout=5)
        self.backend.release_transition_lock(self.owner_token)


class FencedBackend:
    def __init__(self, backend: Backend, lease: TransitionLease) -> None:
        self._backend = backend
        self._lease = lease

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._backend, name)
        if name not in FENCED_BACKEND_METHODS or not callable(value):
            return value

        def fenced_call(*args: Any, **kwargs: Any) -> Any:
            self._lease.fence()
            return value(*args, **kwargs)

        return fenced_call


class ReceiptChain:
    def __init__(
        self,
        backend: Backend,
        contract: Contract,
        identity: Mapping[str, str],
        release: str,
        operation: str,
        receipt_id: str,
        now: datetime,
    ) -> None:
        self.backend = backend
        self.contract = contract
        self.identity = identity
        self.release = release
        self.operation = operation
        self.receipt_id = receipt_id
        self.now = now
        self.sequence = 0
        self.previous_key: str | None = None
        self.previous_sha256: str | None = None

    def append(self, stage: str, result: str, details: Mapping[str, Any] | None = None, *, final: bool = False) -> str:
        sequence = 999 if final else self.sequence
        if not final:
            self.sequence += 10
        safe_stage = re.sub(r"[^a-z0-9-]+", "-", stage.lower()).strip("-")
        key = (
            f"{self.contract.receipt_prefix}/{self.receipt_id}/"
            f"{sequence:03d}-{safe_stage}.json"
        )
        payload = {
            "schemaVersion": STATE_SCHEMA_VERSION,
            "receiptId": self.receipt_id,
            "sequence": sequence,
            "stage": stage,
            "recordedAt": format_utc(utc_now()),
            "actorArn": self.identity["Arn"],
            "accountId": self.identity["Account"],
            "region": self.contract.region,
            "environment": self.contract.environment,
            "stackId": self.contract.stack_id,
            "release": self.release,
            "operation": self.operation,
            "result": result,
            "previousObjectKey": self.previous_key,
            "previousSha256": self.previous_sha256,
            "details": dict(details or {}),
        }
        body = canonical_json(payload)
        metadata = self.backend.put_receipt(key, body)
        if not metadata.get("ETag") or not metadata.get("VersionId"):
            raise OpsError(f"Receipt write did not return ETag and VersionId: {key}")
        actual, read_metadata = self.backend.get_receipt(key)
        if actual != body:
            raise OpsError(f"Receipt read-back mismatch: {key}")
        if not read_metadata.get("ETag") or not read_metadata.get("VersionId"):
            raise OpsError(f"Receipt read-back did not return ETag and VersionId: {key}")
        if read_metadata["VersionId"] != metadata["VersionId"]:
            raise OpsError(f"Receipt version changed during read-back: {key}")
        self.previous_key = key
        self.previous_sha256 = sha256_hex(body)
        return key


class OperationsManager:
    def __init__(self, backend: Backend, contract: Contract, release: str, now: datetime | None = None) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", release):
            raise OpsError("release must be a full 40-character lowercase Git SHA")
        self.backend = backend
        self.contract = contract
        self.release = release
        self.now = now or utc_now()
        self.identity = dict(backend.identity())
        if self.identity.get("Account") != contract.account_id:
            raise OpsError(
                f"AWS account mismatch: expected {contract.account_id}, got {self.identity.get('Account')}"
            )
        if not self.identity.get("Arn"):
            raise OpsError("STS identity did not include an actor ARN")
        self._active_lease: TransitionLease | None = None

    def _state(self, *, required: bool = True) -> OperationState | None:
        raw = self.backend.get_state()
        if raw is None:
            if required:
                raise OpsError("Operations state is not initialized")
            return None
        state = OperationState.from_mapping(raw)
        if state.environment != self.contract.environment or state.stack_id != self.contract.stack_id:
            raise OpsError("Stored operations state targets another environment or stack")
        return state

    def _put_state_checked(self, state: OperationState) -> None:
        expected = state.to_mapping()
        self.backend.put_state(expected)
        actual = self.backend.get_state()
        if actual is None or canonical_json(actual) != canonical_json(expected):
            raise OpsError("SSM state read-back did not match the requested state")

    def _verify_alarm_actions(self, enabled: bool) -> Mapping[str, bool]:
        actual = dict(self.backend.alarm_actions())
        missing = set(self.contract.suppressed_alarm_names) - set(actual)
        wrong = sorted(name for name, value in actual.items() if name in self.contract.suppressed_alarm_names and value != enabled)
        if missing or wrong:
            raise OpsError(f"Alarm action verification failed: missing={sorted(missing)}, wrong={wrong}")
        return {name: actual[name] for name in self.contract.suppressed_alarm_names}

    def _verify_schedule(self, planned_until: str) -> Mapping[str, Any]:
        schedule = self.backend.get_schedule()
        if not schedule:
            raise OpsError("Overdue schedule was not found after mutation")
        if schedule.get("plannedUntil") != planned_until or schedule.get("state") != "ENABLED":
            raise OpsError(f"Overdue schedule read-back mismatch: {schedule}")
        return schedule

    def _new_state(self, state: str, receipt_id: str, planned_until: str | None) -> OperationState:
        return OperationState(
            environment=self.contract.environment,
            stack_id=self.contract.stack_id,
            release=self.release,
            state=state,
            declared_at=format_utc(self.now),
            planned_until=planned_until,
            actor_arn=self.identity["Arn"],
            receipt_id=receipt_id,
        )

    def _chain(self, operation: str, receipt_id: str) -> ReceiptChain:
        return ReceiptChain(
            self.backend,
            self.contract,
            self.identity,
            self.release,
            operation,
            receipt_id,
            self.now,
        )

    def _failure_with_critical(self, subject: str, message: str, cause: Exception) -> OpsError:
        try:
            self.backend.publish_critical(subject, message)
        except Exception as alert_exc:
            return OpsError(f"{cause}; critical notification also failed: {alert_exc}")
        return OpsError(str(cause))

    def initialize_active(self) -> str:
        return self._run_locked("initialize-active", self._initialize_active)

    def _run_locked(self, operation: str, action: Callable[[], Any]) -> Any:
        raw_backend = self.backend
        lease = TransitionLease(raw_backend, operation)
        lease.acquire()
        self.backend = FencedBackend(raw_backend, lease)  # type: ignore[assignment]
        self._active_lease = lease
        action_failed = True
        try:
            result = action()
            lease.fence()
            action_failed = False
            return result
        finally:
            self.backend = raw_backend
            self._active_lease = None
            try:
                lease.close()
            except Exception:
                if not action_failed:
                    raise

    def run_locked_command(self, guard: str, command: list[str]) -> int:
        if not command:
            raise OpsError("run-locked requires a command after --")

        def execute() -> int:
            if guard == "active":
                self.assert_active_or_uninitialized()
            elif guard == "destroy":
                self.assert_destroy_safe()
            else:
                raise OpsError(f"Unsupported lifecycle guard: {guard}")

            environment = dict(os.environ)
            environment["ALBAM_MATE_OPS_LOCKED"] = "1"
            popen_options: dict[str, Any] = {"env": environment}
            if os.name == "nt":
                popen_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_options["start_new_session"] = True
            process = subprocess.Popen(command, **popen_options)
            try:
                while process.poll() is None:
                    assert self._active_lease is not None
                    self._active_lease.ensure_healthy()
                    time.sleep(1)
            except BaseException:
                terminate_process_tree(process)
                raise
            return_code = int(process.returncode)
            if guard == "destroy" and return_code == 0:
                self.backend.delete_state()
            return return_code

        return int(self._run_locked(f"lifecycle-{guard}", execute))

    def _initialize_active(self) -> str:
        if self._state(required=False) is not None:
            raise OpsError("Operations state is already initialized")
        receipt_id = str(uuid.uuid4())
        chain = self._chain("initialize-active", receipt_id)
        chain.append("requested", "PASS", {"targetState": STATE_ACTIVE})
        try:
            states = dict(self.backend.instance_states())
            if any(states.get(role) != "running" for role in START_ORDER):
                raise OpsError(f"All stack instances must be running before initialization: {states}")
            for role in START_ORDER:
                self.backend.verify_node(role, self.release)
            self.backend.verify_observability(self.release)
            self._verify_alarm_actions(True)
            if self.backend.get_schedule() is not None:
                raise OpsError("Cannot initialize ACTIVE while an overdue schedule exists")
            self._put_state_checked(self._new_state(STATE_ACTIVE, receipt_id, None))
            chain.append("active-verified", "PASS", {"instances": states})
            chain.append("final", "PASS", {"finalState": STATE_ACTIVE}, final=True)
            return receipt_id
        except Exception as exc:
            try:
                chain.append("final", "FAIL", {"error": str(exc), "activeVerified": False}, final=True)
            except Exception:
                pass
            raise self._failure_with_critical(
                "Albam Mate initial ACTIVE declaration failed",
                f"stack={self.contract.stack_id} receipt={receipt_id}",
                exc,
            )

    def plan_stop(self, planned_until: str) -> str:
        return self._run_locked("plan-stop", lambda: self._plan_stop(planned_until))

    def _plan_stop(self, planned_until: str) -> str:
        deadline = parse_utc(planned_until)
        if deadline <= self.now or deadline - self.now > MAX_PLANNED_STOP:
            raise OpsError("plannedUntil must be in the future and no more than 7 days after declaration")
        previous = self._state()
        assert previous is not None
        if previous.state != STATE_ACTIVE:
            raise OpsError(f"plan-stop requires ACTIVE, got {previous.state}")
        if previous.release != self.release:
            raise OpsError(f"release mismatch: state={previous.release}, requested={self.release}")

        receipt_id = str(uuid.uuid4())
        chain = self._chain("plan-stop", receipt_id)
        chain.append("requested", "PASS", {"plannedUntil": planned_until})
        mutation_started = False
        resource_stop_started = False
        try:
            initial_instances = dict(self.backend.instance_states())
            if any(initial_instances.get(role) != "running" for role in START_ORDER):
                raise OpsError(f"plan-stop requires every stack instance running: {initial_instances}")
            for role in START_ORDER:
                self.backend.verify_node(role, self.release)
            self.backend.verify_observability(self.release)
            self._verify_alarm_actions(True)
            if self.backend.get_schedule() is not None:
                raise OpsError("ACTIVE state must not have an overdue schedule")

            target = self._new_state(STATE_PLANNED_STOP, receipt_id, planned_until)
            mutation_started = True
            self._put_state_checked(target)
            chain.append("state-planned-stop", "PASS", target.to_mapping())

            self.backend.upsert_schedule(planned_until, receipt_id)
            schedule = self._verify_schedule(planned_until)
            chain.append("overdue-schedule", "PASS", schedule)

            self.backend.set_alarm_actions(False)
            alarms = self._verify_alarm_actions(False)
            chain.append("alarm-actions-disabled", "PASS", {"alarms": alarms})

            for role in STOP_ORDER:
                resource_stop_started = True
                self.backend.stop_instance(role)
                state = self.backend.instance_states().get(role)
                if state != "stopped":
                    raise OpsError(f"{role} did not reach stopped: {state}")
                chain.append(f"stopped-{role}", "PASS", {"role": role, "instanceState": state})

            chain.append("final", "PASS", {"finalState": STATE_PLANNED_STOP}, final=True)
            return receipt_id
        except Exception as exc:
            rollback: dict[str, Any] = {"attempted": False, "verified": False}
            if mutation_started and not resource_stop_started:
                rollback["attempted"] = True
                try:
                    self.backend.set_alarm_actions(True)
                    self._verify_alarm_actions(True)
                    self.backend.delete_schedule()
                    if self.backend.get_schedule() is not None:
                        raise OpsError("Schedule still exists after rollback")
                    self._put_state_checked(previous)
                    rollback["verified"] = True
                    chain.append("rollback-active", "PASS", rollback)
                except Exception as rollback_exc:
                    rollback["error"] = str(rollback_exc)
            try:
                chain.append(
                    "final",
                    "FAIL",
                    {"error": str(exc), "resourceStopStarted": resource_stop_started, "rollback": rollback},
                    final=True,
                )
            except Exception:
                pass
            raise self._failure_with_critical(
                "Albam Mate operations transition failed",
                f"stack={self.contract.stack_id} operation=plan-stop receipt={receipt_id}",
                exc,
            )

    def extend(self, planned_until: str) -> str:
        return self._run_locked("extend", lambda: self._extend(planned_until))

    def _extend(self, planned_until: str) -> str:
        deadline = parse_utc(planned_until)
        if deadline <= self.now or deadline - self.now > MAX_PLANNED_STOP:
            raise OpsError("plannedUntil must be in the future and no more than 7 days after declaration")
        previous = self._state()
        assert previous is not None
        if previous.state != STATE_PLANNED_STOP:
            raise OpsError(f"extend requires PLANNED_STOP, got {previous.state}")
        if previous.release != self.release:
            raise OpsError(f"release mismatch: state={previous.release}, requested={self.release}")
        receipt_id = str(uuid.uuid4())
        chain = self._chain("extend", receipt_id)
        chain.append("requested", "PASS", {"plannedUntil": planned_until})
        try:
            target = self._new_state(STATE_PLANNED_STOP, receipt_id, planned_until)
            self._put_state_checked(target)
            self.backend.upsert_schedule(planned_until, receipt_id)
            self._verify_schedule(planned_until)
            self._verify_alarm_actions(False)
            chain.append("extension-verified", "PASS", target.to_mapping())
            chain.append("final", "PASS", {"finalState": STATE_PLANNED_STOP}, final=True)
            return receipt_id
        except Exception as exc:
            rollback: dict[str, Any] = {"attempted": True, "verified": False}
            try:
                self._put_state_checked(previous)
                if previous.planned_until:
                    self.backend.upsert_schedule(previous.planned_until, previous.receipt_id)
                    self._verify_schedule(previous.planned_until)
                self._verify_alarm_actions(False)
                rollback["verified"] = True
                chain.append("rollback-planned-stop", "PASS", {"state": previous.to_mapping(), **rollback})
            except Exception as rollback_exc:
                rollback["error"] = str(rollback_exc)
            try:
                chain.append("final", "FAIL", {"error": str(exc), "rollback": rollback}, final=True)
            except Exception:
                pass
            raise self._failure_with_critical(
                "Albam Mate planned stop extension failed",
                f"stack={self.contract.stack_id} receipt={receipt_id}",
                exc,
            )

    def restart(self, operation: str = "restart") -> str:
        return self._run_locked(operation, lambda: self._restart(operation))

    def _restart(self, operation: str) -> str:
        previous = self._state()
        assert previous is not None
        if previous.state != STATE_PLANNED_STOP:
            raise OpsError(f"{operation} requires PLANNED_STOP, got {previous.state}")
        if previous.release != self.release:
            raise OpsError(f"release mismatch: state={previous.release}, requested={self.release}")
        receipt_id = str(uuid.uuid4())
        chain = self._chain(operation, receipt_id)
        chain.append("requested", "PASS", {"previousReceiptId": previous.receipt_id})
        try:
            for role in START_ORDER:
                self.backend.start_instance(role)
                state = self.backend.instance_states().get(role)
                if state != "running":
                    raise OpsError(f"{role} did not reach running: {state}")
                self.backend.verify_node(role, self.release)
                chain.append(f"started-{role}", "PASS", {"role": role, "instanceState": state})

            self.backend.verify_observability(self.release)
            chain.append("observability-arrival", "PASS")

            self.backend.set_alarm_actions(True)
            alarms = self._verify_alarm_actions(True)
            chain.append("alarm-actions-enabled", "PASS", {"alarms": alarms})

            self.backend.delete_schedule()
            if self.backend.get_schedule() is not None:
                raise OpsError("Overdue schedule still exists after deletion")
            chain.append("overdue-schedule-deleted", "PASS")

            target = self._new_state(STATE_ACTIVE, receipt_id, None)
            self._put_state_checked(target)
            chain.append("state-active", "PASS", target.to_mapping())
            chain.append("final", "PASS", {"finalState": STATE_ACTIVE}, final=True)
            return receipt_id
        except Exception as exc:
            rollback: dict[str, Any] = {"attempted": True, "verified": False}
            try:
                self._put_state_checked(previous)
                if not previous.planned_until:
                    raise OpsError("Previous PLANNED_STOP state has no plannedUntil")
                self.backend.upsert_schedule(previous.planned_until, previous.receipt_id)
                self._verify_schedule(previous.planned_until)
                self.backend.set_alarm_actions(False)
                self._verify_alarm_actions(False)
                rollback["verified"] = True
                chain.append("planned-stop-restored", "PASS", rollback)
            except Exception as rollback_exc:
                rollback["error"] = str(rollback_exc)
            try:
                chain.append(
                    "final",
                    "FAIL",
                    {"error": str(exc), "activeVerified": False, "rollback": rollback},
                    final=True,
                )
            except Exception:
                pass
            raise self._failure_with_critical(
                "Albam Mate restart recovery failed",
                f"stack={self.contract.stack_id} operation={operation} receipt={receipt_id}",
                exc,
            )

    def status(self) -> Mapping[str, Any]:
        state = self._state(required=False)
        return {
            "environment": self.contract.environment,
            "stackId": self.contract.stack_id,
            "release": self.release,
            "actorArn": self.identity["Arn"],
            "state": state.to_mapping() if state else None,
            "schedule": self.backend.get_schedule(),
            "alarmActions": self.backend.alarm_actions(),
            "instances": self.backend.instance_states(),
        }

    def assert_active_or_uninitialized(self) -> None:
        state = self._state(required=False)
        if state is not None and state.state != STATE_ACTIVE:
            raise OpsError(
                f"General apply/deploy is blocked while state is {state.state}; use ops restart or recover"
            )

    def assert_destroy_safe(self) -> None:
        state = self._state(required=False)
        if state is not None and state.state == STATE_PLANNED_STOP:
            raise OpsError("Terraform destroy is blocked while state is PLANNED_STOP")
        if self.backend.get_schedule() is not None:
            raise OpsError("Terraform destroy is blocked while an overdue schedule exists")

    def verify_alert_cycle(self, alarm_name: str) -> str:
        return self._run_locked("verify-alert-cycle", lambda: self._verify_alert_cycle(alarm_name))

    def _verify_alert_cycle(self, alarm_name: str) -> str:
        if alarm_name not in self.contract.alert_cycle_alarm_names:
            raise OpsError(f"Alarm is outside the approved operations contract: {alarm_name}")
        state = self._state()
        assert state is not None
        if state.state != STATE_ACTIVE:
            raise OpsError(f"Alert cycle requires ACTIVE, got {state.state}")
        if state.release != self.release:
            raise OpsError(f"release mismatch: state={state.release}, requested={self.release}")
        if self.backend.alarm_state(alarm_name) != "OK":
            raise OpsError("Controlled alert cycle requires the representative alarm to start in OK")

        receipt_id = str(uuid.uuid4())
        chain = self._chain("verify-alert-cycle", receipt_id)
        chain.append("requested", "PASS", {"alarmName": alarm_name})
        alarm_mutated = False
        try:
            reason = f"Controlled OPS-01 alert verification receipt={receipt_id}"
            self.backend.set_alarm_state(alarm_name, "ALARM", reason)
            alarm_mutated = True
            if self.backend.alarm_state(alarm_name) != "ALARM":
                raise OpsError("Representative alarm did not reach ALARM")
            chain.append("alarm", "PASS", {"alarmName": alarm_name, "state": "ALARM"})

            self.backend.set_alarm_state(alarm_name, "OK", reason)
            if self.backend.alarm_state(alarm_name) != "OK":
                raise OpsError("Representative alarm did not recover to OK")
            history = self.backend.alarm_history(alarm_name, format_utc(self.now - timedelta(minutes=5)))
            if len(history) < 2:
                raise OpsError("CloudWatch alarm history did not contain the controlled ALARM and OK updates")
            chain.append("ok-recovery", "PASS", {"alarmName": alarm_name, "state": "OK", "history": history})
            chain.append(
                "final",
                "PASS",
                {"cloudWatchCycle": "OK -> ALARM -> OK", "snsReceiverEvidence": "PENDING_AWS_MEASUREMENT"},
                final=True,
            )
            return receipt_id
        except Exception as exc:
            if alarm_mutated:
                try:
                    self.backend.set_alarm_state(alarm_name, "OK", f"Recovery after failed controlled test {receipt_id}")
                except Exception:
                    pass
            try:
                chain.append("final", "FAIL", {"error": str(exc)}, final=True)
            except Exception:
                pass
            raise self._failure_with_critical(
                "Albam Mate controlled alert verification failed",
                f"stack={self.contract.stack_id} alarm={alarm_name} receipt={receipt_id}",
                exc,
            )


class AwsCliBackend:
    def __init__(self, contract: Contract) -> None:
        self.contract = contract
        has_environment_credentials = bool(
            os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY")
        )
        self.profile = None if has_environment_credentials else os.environ.get("AWS_PROFILE")

    def _base(self, service: str, operation: str) -> list[str]:
        command = ["aws", service, operation, "--region", self.contract.region, "--no-cli-pager"]
        if self.profile:
            command.extend(["--profile", self.profile])
        return command

    def _run(
        self,
        service: str,
        operation: str,
        payload: Mapping[str, Any] | None = None,
        extra: list[str] | None = None,
        *,
        json_output: bool = True,
    ) -> Mapping[str, Any]:
        command = self._base(service, operation)
        request_path: str | None = None
        if payload is not None:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as request:
                json.dump(payload, request, ensure_ascii=False)
                request_path = request.name
            command.extend(["--cli-input-json", f"file://{request_path}"])
        if extra:
            command.extend(extra)
        if json_output:
            command.extend(["--output", "json"])
        try:
            result = subprocess.run(command, text=True, capture_output=True, check=False)
        finally:
            if request_path:
                Path(request_path).unlink(missing_ok=True)
        if result.returncode != 0:
            raise AwsCommandError(command, result.stderr, result.returncode)
        if not json_output or not result.stdout.strip():
            return {}
        return json.loads(result.stdout)

    def _wait(self, service: str, waiter: str, extra: list[str]) -> None:
        command = ["aws", service, "wait", waiter, "--region", self.contract.region, "--no-cli-pager"]
        if self.profile:
            command.extend(["--profile", self.profile])
        command.extend(extra)
        result = subprocess.run(command, text=True, capture_output=True, check=False)
        if result.returncode != 0:
            raise AwsCommandError(command, result.stderr, result.returncode)

    def identity(self) -> Mapping[str, str]:
        return self._run("sts", "get-caller-identity")  # type: ignore[return-value]

    def acquire_transition_lock(self, owner_token: str, expires_at: int) -> None:
        try:
            self._run(
                "dynamodb",
                "put-item",
                {
                    "TableName": self.contract.lock_table_name,
                    "Item": {
                        "LockName": {"S": self.contract.state_parameter_name},
                        "OwnerToken": {"S": owner_token},
                        "ExpiresAt": {"N": str(expires_at)},
                    },
                    "ConditionExpression": "attribute_not_exists(LockName) OR #expires <= :now",
                    "ExpressionAttributeNames": {"#expires": "ExpiresAt"},
                    "ExpressionAttributeValues": {":now": {"N": str(int(time.time()))}},
                },
            )
        except AwsCommandError as exc:
            if "ConditionalCheckFailedException" in exc.stderr:
                raise OpsError(
                    f"Another operations transition already holds the lock for {self.contract.stack_id}"
                ) from exc
            raise

    def renew_transition_lock(self, owner_token: str, expires_at: int) -> None:
        try:
            self._run(
                "dynamodb",
                "update-item",
                {
                    "TableName": self.contract.lock_table_name,
                    "Key": {"LockName": {"S": self.contract.state_parameter_name}},
                    "UpdateExpression": "SET #expires = :expires",
                    "ConditionExpression": "#owner = :owner",
                    "ExpressionAttributeNames": {
                        "#expires": "ExpiresAt",
                        "#owner": "OwnerToken",
                    },
                    "ExpressionAttributeValues": {
                        ":expires": {"N": str(expires_at)},
                        ":owner": {"S": owner_token},
                    },
                },
            )
        except AwsCommandError as exc:
            if "ConditionalCheckFailedException" in exc.stderr:
                raise OpsError(
                    f"Operations transition lock ownership was lost for {self.contract.stack_id}"
                ) from exc
            raise

    def release_transition_lock(self, owner_token: str) -> None:
        try:
            self._run(
                "dynamodb",
                "delete-item",
                {
                    "TableName": self.contract.lock_table_name,
                    "Key": {"LockName": {"S": self.contract.state_parameter_name}},
                    "ConditionExpression": "#owner = :owner",
                    "ExpressionAttributeNames": {"#owner": "OwnerToken"},
                    "ExpressionAttributeValues": {":owner": {"S": owner_token}},
                },
            )
        except AwsCommandError as exc:
            if "ConditionalCheckFailedException" in exc.stderr:
                raise OpsError(
                    f"Operations transition lock ownership was lost for {self.contract.stack_id}"
                ) from exc
            raise

    def get_state(self) -> Mapping[str, Any] | None:
        try:
            result = self._run("ssm", "get-parameter", {"Name": self.contract.state_parameter_name})
        except AwsCommandError as exc:
            if "ParameterNotFound" in exc.stderr:
                return None
            raise
        return json.loads(result["Parameter"]["Value"])

    def put_state(self, value: Mapping[str, Any]) -> None:
        self._run(
            "ssm",
            "put-parameter",
            {
                "Name": self.contract.state_parameter_name,
                "Type": "String",
                "Value": canonical_json(value).decode("utf-8").strip(),
                "Overwrite": True,
            },
        )

    def delete_state(self) -> None:
        try:
            self._run(
                "ssm",
                "delete-parameter",
                {"Name": self.contract.state_parameter_name},
            )
        except AwsCommandError as exc:
            if "ParameterNotFound" in exc.stderr:
                return
            raise

    def get_schedule(self) -> Mapping[str, Any] | None:
        try:
            value = self._run(
                "scheduler",
                "get-schedule",
                {"Name": self.contract.overdue_schedule_name, "GroupName": "default"},
            )
        except AwsCommandError as exc:
            if "ResourceNotFoundException" in exc.stderr:
                return None
            raise
        start = value.get("StartDate")
        if isinstance(start, str):
            parsed = datetime.fromisoformat(start.replace("Z", "+00:00"))
            start = format_utc(parsed)
        return {
            "name": value.get("Name"),
            "plannedUntil": start,
            "state": value.get("State"),
            "scheduleExpression": value.get("ScheduleExpression"),
            "targetArn": value.get("Target", {}).get("Arn"),
            "roleArn": value.get("Target", {}).get("RoleArn"),
        }

    def upsert_schedule(self, planned_until: str, receipt_id: str) -> None:
        target_input = json.dumps(
            {
                "severity": "critical",
                "event": "PLANNED_STOP_OVERDUE",
                "environment": self.contract.environment,
                "stackId": self.contract.stack_id,
                "receiptId": receipt_id,
            },
            separators=(",", ":"),
        )
        payload = {
            "Name": self.contract.overdue_schedule_name,
            "GroupName": "default",
            "Description": f"24-hour PLANNED_STOP overdue alert for {self.contract.stack_id}",
            "ScheduleExpression": "rate(1 day)",
            "ScheduleExpressionTimezone": "UTC",
            "StartDate": planned_until,
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "State": "ENABLED",
            "Target": {
                "Arn": self.contract.alerts_topic_arn,
                "RoleArn": self.contract.scheduler_role_arn,
                "Input": target_input,
                "RetryPolicy": {"MaximumEventAgeInSeconds": 86400, "MaximumRetryAttempts": 3},
            },
        }
        operation = "update-schedule" if self.get_schedule() is not None else "create-schedule"
        self._run("scheduler", operation, payload)

    def delete_schedule(self) -> None:
        if self.get_schedule() is None:
            return
        self._run(
            "scheduler",
            "delete-schedule",
            {"Name": self.contract.overdue_schedule_name, "GroupName": "default"},
        )

    def alarm_actions(self) -> Mapping[str, bool]:
        result = self._run(
            "cloudwatch",
            "describe-alarms",
            {"AlarmNames": list(self.contract.suppressed_alarm_names)},
        )
        return {alarm["AlarmName"]: bool(alarm["ActionsEnabled"]) for alarm in result.get("MetricAlarms", [])}

    def set_alarm_actions(self, enabled: bool) -> None:
        operation = "enable-alarm-actions" if enabled else "disable-alarm-actions"
        self._run(
            "cloudwatch",
            operation,
            {"AlarmNames": list(self.contract.suppressed_alarm_names)},
        )

    def alarm_state(self, alarm_name: str) -> str:
        result = self._run("cloudwatch", "describe-alarms", {"AlarmNames": [alarm_name]})
        alarms = result.get("MetricAlarms", [])
        if len(alarms) != 1:
            raise OpsError(f"Expected exactly one representative alarm: {alarm_name}")
        return str(alarms[0]["StateValue"])

    def set_alarm_state(self, alarm_name: str, state: str, reason: str) -> None:
        self._run(
            "cloudwatch",
            "set-alarm-state",
            {"AlarmName": alarm_name, "StateValue": state, "StateReason": reason},
        )
        for _ in range(10):
            if self.alarm_state(alarm_name) == state:
                return
            time.sleep(2)
        raise OpsError(f"Representative alarm did not converge to {state}: {alarm_name}")

    def alarm_history(self, alarm_name: str, start: str) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        for _ in range(10):
            result = self._run(
                "cloudwatch",
                "describe-alarm-history",
                {
                    "AlarmName": alarm_name,
                    "AlarmTypes": ["MetricAlarm"],
                    "HistoryItemType": "StateUpdate",
                    "StartDate": start,
                    "MaxRecords": 20,
                    "ScanBy": "TimestampAscending",
                },
            )
            items = list(result.get("AlarmHistoryItems", []))
            if len(items) >= 2:
                return items
            time.sleep(2)
        return items

    def instance_states(self) -> Mapping[str, str]:
        result = self._run(
            "ec2",
            "describe-instances",
            {"InstanceIds": list(self.contract.instances.values())},
        )
        by_id = {
            instance["InstanceId"]: instance["State"]["Name"]
            for reservation in result.get("Reservations", [])
            for instance in reservation.get("Instances", [])
        }
        return {role: by_id.get(instance_id, "missing") for role, instance_id in self.contract.instances.items()}

    def stop_instance(self, role: str) -> None:
        state = self.instance_states().get(role)
        if state == "stopped":
            return
        if state != "running":
            raise OpsError(f"Cannot stop {role} from EC2 state {state}")
        instance_id = self.contract.instances[role]
        self._run("ec2", "stop-instances", {"InstanceIds": [instance_id]})
        self._wait("ec2", "instance-stopped", ["--instance-ids", instance_id])

    def start_instance(self, role: str) -> None:
        state = self.instance_states().get(role)
        instance_id = self.contract.instances[role]
        if state == "stopped":
            self._run("ec2", "start-instances", {"InstanceIds": [instance_id]})
        elif state != "running":
            raise OpsError(f"Cannot start {role} from EC2 state {state}")
        self._wait("ec2", "instance-status-ok", ["--instance-ids", instance_id])

    def verify_node(self, role: str, release: str) -> None:
        instance_id = self.contract.instances[role]
        release_dir = f"/opt/albam-mate/releases/{release}/{role}"
        command = "\n".join(
            [
                "set -euo pipefail",
                f"cd {release_dir}",
                f"ids=$(docker compose --env-file /etc/albam-mate/{role}.env -f compose.yml -f compose.override.yml ps -q)",
                'test -n "$ids"',
                "for id in $ids; do",
                "  status=$(docker inspect \"$id\" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')",
                '  test "$status" = healthy -o "$status" = running',
                "  revision=$(docker inspect \"$id\" --format '{{index .Config.Labels \"org.opencontainers.image.revision\"}}')",
                f'  test -z "$revision" -o "$revision" = "{release}"',
                "done",
                f"echo HEALTH_OK {role} {release}",
            ]
        )
        response = self._run(
            "ssm",
            "send-command",
            {
                "DocumentName": "AWS-RunShellScript",
                "InstanceIds": [instance_id],
                "Parameters": {"commands": [command]},
                "TimeoutSeconds": 600,
                "Comment": f"Verify {self.contract.stack_id} {role} {release}",
            },
        )
        command_id = response["Command"]["CommandId"]
        self._wait("ssm", "command-executed", ["--command-id", command_id, "--instance-id", instance_id])
        result = self._run(
            "ssm",
            "get-command-invocation",
            {"CommandId": command_id, "InstanceId": instance_id},
        )
        if result.get("Status") != "Success" or f"HEALTH_OK {role} {release}" not in result.get("StandardOutputContent", ""):
            raise OpsError(f"Node health verification failed for {role}: {result.get('Status')}")

    def _write_observability_probe(self, role: str, release: str, probe_id: str) -> None:
        instance_id = self.contract.instances[role]
        payload = json.dumps(
            {
                "timestamp": format_utc(utc_now()),
                "level": "INFO",
                "service": "albam-mate-ops",
                "event": "ops_observability_probe",
                "environment": self.contract.environment,
                "stackId": self.contract.stack_id,
                "role": "app-a" if role == "app1" else "app-b",
                "instanceId": instance_id,
                "release": release,
                "probeId": probe_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        command = f"printf '%s\\n' {shlex.quote(payload)} >> /var/log/albam-mate/ops-probe.json"
        response = self._run(
            "ssm",
            "send-command",
            {
                "DocumentName": "AWS-RunShellScript",
                "InstanceIds": [instance_id],
                "Parameters": {"commands": [command]},
                "TimeoutSeconds": 120,
                "Comment": f"Emit observability probe {self.contract.stack_id} {role} {probe_id}",
            },
        )
        command_id = response["Command"]["CommandId"]
        self._wait("ssm", "command-executed", ["--command-id", command_id, "--instance-id", instance_id])
        result = self._run(
            "ssm",
            "get-command-invocation",
            {"CommandId": command_id, "InstanceId": instance_id},
        )
        if result.get("Status") != "Success":
            raise OpsError(f"Observability probe emission failed for {role}: {result.get('Status')}")

    def verify_observability(self, release: str) -> None:
        end = utc_now()
        start = end - timedelta(minutes=5)
        for check in self.contract.metric_checks:
            dimensions = [{"Name": name, "Value": value} for name, value in check["dimensions"].items()]
            result = self._run(
                "cloudwatch",
                "get-metric-statistics",
                {
                    "Namespace": check["namespace"],
                    "MetricName": check["metricName"],
                    "Dimensions": dimensions,
                    "StartTime": format_utc(start),
                    "EndTime": format_utc(end),
                    "Period": 60,
                    "Statistics": ["Maximum"],
                },
            )
            if not result.get("Datapoints"):
                raise OpsError(f"No recent metric arrived for {check}")
        if not self.contract.application_log_groups:
            raise OpsError("Application log groups are not configured; #730 observability dependency is incomplete")
        probe_id = str(uuid.uuid4())
        for role in OBSERVABILITY_PROBE_ROLES:
            self._write_observability_probe(role, release, probe_id)
        filter_pattern = f'{{ $.release = "{release}" && $.probeId = "{probe_id}" }}'
        for group in self.contract.application_log_groups:
            deadline = time.monotonic() + OBSERVABILITY_LOG_WAIT_SECONDS
            while True:
                result = self._run(
                    "logs",
                    "filter-log-events",
                    {
                        "logGroupName": group,
                        "startTime": int(start.timestamp() * 1000),
                        "endTime": int(utc_now().timestamp() * 1000),
                        "filterPattern": filter_pattern,
                        "limit": 1,
                    },
                )
                if result.get("events"):
                    break
                if time.monotonic() >= deadline:
                    raise OpsError(f"Observability probe did not arrive in {group}: probeId={probe_id}")
                time.sleep(5)

    def put_receipt(self, key: str, body: bytes) -> Mapping[str, str]:
        with tempfile.NamedTemporaryFile("wb", suffix=".json", delete=False) as output:
            output.write(body)
            path = output.name
        command = self._base("s3api", "put-object") + [
            "--bucket",
            self.contract.receipt_bucket_name,
            "--key",
            key,
            "--body",
            path,
            "--if-none-match",
            "*",
            "--expected-bucket-owner",
            self.contract.account_id,
            "--output",
            "json",
        ]
        try:
            result = subprocess.run(command, text=True, capture_output=True, check=False)
        finally:
            Path(path).unlink(missing_ok=True)
        if result.returncode != 0:
            raise AwsCommandError(command, result.stderr, result.returncode)
        return json.loads(result.stdout)

    def get_receipt(self, key: str) -> tuple[bytes, Mapping[str, str]]:
        with tempfile.NamedTemporaryFile("wb", suffix=".json", delete=False) as output:
            path = output.name
        command = self._base("s3api", "get-object") + [
            "--bucket",
            self.contract.receipt_bucket_name,
            "--key",
            key,
            "--expected-bucket-owner",
            self.contract.account_id,
            "--output",
            "json",
            path,
        ]
        result = subprocess.run(command, text=True, capture_output=True, check=False)
        if result.returncode != 0:
            Path(path).unlink(missing_ok=True)
            raise AwsCommandError(command, result.stderr, result.returncode)
        try:
            return Path(path).read_bytes(), json.loads(result.stdout)
        finally:
            Path(path).unlink(missing_ok=True)

    def publish_critical(self, subject: str, message: str) -> None:
        self._run(
            "sns",
            "publish",
            {"TopicArn": self.contract.alerts_topic_arn, "Subject": subject[:100], "Message": message},
        )


def load_contract(stack_dir: Path, contract_file: Path | None) -> Contract:
    if contract_file:
        value = json.loads(contract_file.read_text(encoding="utf-8"))
    else:
        result = subprocess.run(
            ["terraform", f"-chdir={stack_dir}", "output", "-json", "operations_contract"],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise OpsError(f"terraform output operations_contract failed: {result.stderr.strip()}")
        value = json.loads(result.stdout)
    return Contract.from_mapping(value)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Albam Mate operations state CLI")
    result.add_argument("--stack-dir", type=Path, default=Path("stacks/aws/p1"))
    result.add_argument("--contract-file", type=Path)
    result.add_argument("--release", required=True)
    sub = result.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("guard-active")
    sub.add_parser("guard-destroy")
    for name in ("initialize-active", "restart", "recover"):
        command = sub.add_parser(name)
        command.add_argument("--confirm-stack-id", required=True)
    for name in ("plan-stop", "extend"):
        command = sub.add_parser(name)
        command.add_argument("--planned-until", required=True)
        command.add_argument("--confirm-stack-id", required=True)
    alert = sub.add_parser("verify-alert-cycle")
    alert.add_argument("--alarm-name", required=True)
    alert.add_argument("--confirm-stack-id", required=True)
    locked = sub.add_parser("run-locked")
    locked.add_argument("--guard", choices=("active", "destroy"), required=True)
    locked.add_argument("--confirm-stack-id", required=True)
    locked.add_argument("locked_command", nargs=argparse.REMAINDER)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        contract = load_contract(args.stack_dir.resolve(), args.contract_file)
        if hasattr(args, "confirm_stack_id") and args.confirm_stack_id != contract.stack_id:
            raise OpsError(
                f"--confirm-stack-id must exactly match {contract.stack_id}; got {args.confirm_stack_id}"
            )
        manager = OperationsManager(AwsCliBackend(contract), contract, args.release)
        if args.command == "status":
            print(json.dumps(manager.status(), ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "guard-active":
            manager.assert_active_or_uninitialized()
        elif args.command == "guard-destroy":
            manager.assert_destroy_safe()
        elif args.command == "initialize-active":
            print(manager.initialize_active())
        elif args.command == "plan-stop":
            print(manager.plan_stop(args.planned_until))
        elif args.command == "extend":
            print(manager.extend(args.planned_until))
        elif args.command == "restart":
            print(manager.restart("restart"))
        elif args.command == "recover":
            print(manager.restart("recover"))
        elif args.command == "verify-alert-cycle":
            print(manager.verify_alert_cycle(args.alarm_name))
        elif args.command == "run-locked":
            command = list(args.locked_command)
            if command and command[0] == "--":
                command = command[1:]
            return manager.run_locked_command(args.guard, command)
        return 0
    except (OpsError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
