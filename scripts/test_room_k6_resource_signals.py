#!/usr/bin/env python3

from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


SCRIPT_PATH = Path(__file__).with_name("aggregate-room-k6-resource-signals.py")
SPEC = importlib.util.spec_from_file_location("aggregate_room_k6_resource_signals", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class RoomK6ResourceSignalsTest(unittest.TestCase):
    def write_json(self, directory: Path, name: str, value: dict) -> Path:
        path = directory / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def write_metrics(self, directory: Path, name: str, rows: list[dict[str, str]]) -> Path:
        path = directory / name
        fields = sorted({field for row in rows for field in row})
        with path.open("w", encoding="utf-8", newline="") as output:
            output.write(",".join(fields) + "\n")
            for row in rows:
                output.write(",".join(row.get(field, "") for field in fields) + "\n")
        return path

    def setUp_bundle(self) -> Path:
        directory = Path(tempfile.mkdtemp())
        options = {
            "scenario": "t1",
            "runId": "run-1",
            "profile": "stress",
            "mode": "hot",
            "concurrency": 4,
        }
        fixture = {"fixtureId": "room-k6-t1-abcdef123456", "options": options}
        summary = {
            "metrics": {
                "room_requests": {"values": {"count": 4}},
                "room_unexpected_4xx": {"values": {"count": 0}},
                "room_server_failures": {"values": {"count": 0}},
                "http_reqs": {"values": {"rate": 4.5}},
                "room_request_duration{outcome:success}": {
                    "values": {"count": 4, "p50": 10, "p95": 20, "p99": 30, "max": 40},
                },
                "room_request_duration{outcome:business}": {
                    "values": {"count": 0, "p50": None, "p95": None, "p99": None, "max": None},
                },
                "room_request_duration{outcome:concurrency}": {
                    "values": {"count": 0, "p50": None, "p95": None, "p99": None, "max": None},
                },
                "room_request_duration{outcome:unexpected}": {
                    "values": {"count": 0, "p50": None, "p95": None, "p99": None, "max": None},
                },
            },
        }
        fixture_path = self.write_json(directory, "fixture.json", fixture)
        summary_path = self.write_json(directory, "k6-summary.json", summary)
        started = "2026-08-18T00:00:00Z"
        finished = "2026-08-18T00:00:02Z"
        self.write_json(directory, "run-manifest.json", {
            "schemaVersion": 2,
            "fixtureId": fixture["fixtureId"],
            "runId": options["runId"],
            "scenario": options["scenario"],
            "condition": options,
            "sourceSha": "a" * 40,
            "targetEnvironment": "aws-room-k6",
            "k6Version": "k6 v1.3.0",
            "startedAtUtc": started,
            "finishedAtUtc": finished,
            "runState": "COMPLETED",
            "completed": True,
            "k6ExitCode": 0,
            "fixtureSha256": hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
            "summaryFile": "k6-summary.json",
            "summarySha256": hashlib.sha256(summary_path.read_bytes()).hexdigest(),
        })
        app_rows = [
            {
                "timestampUtc": "2026-08-18T00:00:01Z",
                "collectionErrors": "",
                "tomcatThreadsBusy": "2", "tomcatThreadsMax": "200",
                "hikariActive": "1", "hikariIdle": "4", "hikariPending": "0", "hikariMax": "10",
                "jvmHeapUsedBytes": "100", "containerCpuPercent": "3.5",
            },
            {
                "timestampUtc": "2026-08-18T00:00:02Z",
                "collectionErrors": "",
                "tomcatThreadsBusy": "5", "tomcatThreadsMax": "200",
                "hikariActive": "3", "hikariIdle": "2", "hikariPending": "1", "hikariMax": "10",
                "jvmHeapUsedBytes": "200", "containerCpuPercent": "8.5",
            },
        ]
        app2_rows = [dict(row) for row in app_rows]
        app2_rows[-1].update({
            "tomcatThreadsBusy": "7",
            "hikariActive": "4",
            "jvmHeapUsedBytes": "250",
            "containerCpuPercent": "9.5",
        })
        postgres_rows = [
            {
                "timestampUtc": "2026-08-18T00:00:01Z", "collectionErrors": "",
                "postgresQueryCalls": "10", "postgresQueryTimeMs": "100",
                "postgresSharedBuffersHit": "20", "postgresSharedBuffersRead": "2",
                "postgresTransactionCount": "1", "postgresTransactionDurationMs": "4",
                "postgresWaitingLocks": "0", "postgresConnections": "4", "containerCpuPercent": "2.0",
            },
            {
                "timestampUtc": "2026-08-18T00:00:02Z", "collectionErrors": "",
                "postgresQueryCalls": "18", "postgresQueryTimeMs": "160",
                "postgresSharedBuffersHit": "31", "postgresSharedBuffersRead": "5",
                "postgresTransactionCount": "3", "postgresTransactionDurationMs": "9",
                "postgresWaitingLocks": "1", "postgresConnections": "6", "containerCpuPercent": "4.0",
            },
        ]
        self.write_metrics(directory, "t3-metrics-app1.csv", app_rows)
        self.write_metrics(directory, "t3-metrics-app2.csv", app2_rows)
        self.write_metrics(directory, "t3-metrics-postgres.csv", postgres_rows)
        events = [
            {"@timestamp": "2026-08-18T00:00:01Z", "event": "room_cancel_retry", "attempt": 2, "reasonCode": "OPTIMISTIC_LOCK_CONFLICT"},
            {"@timestamp": "2026-08-18T00:00:02Z", "event": "room_cancel_retry", "attempt": 3, "reasonCode": "OPTIMISTIC_LOCK_EXHAUSTED"},
            {"@timestamp": "2026-08-18T00:00:01Z", "event": "room_waitlist_registration_retry", "attempt": 2, "reasonCode": "OPTIMISTIC_LOCK_CONFLICT"},
            {"@timestamp": "2026-08-18T00:00:02Z", "event": "room_waitlist_registration_retry_exhausted", "attempt": 3, "reasonCode": "OPTIMISTIC_LOCK_EXHAUSTED"},
        ]
        log = "\n".join(f"spring | {json.dumps(event)}" for event in events) + "\n"
        (directory / "t3-app-log-app1.log").write_text(log, encoding="utf-8")
        (directory / "t3-app-log-app2.log").write_text("", encoding="utf-8")
        return directory

    def test_aggregates_only_windowed_raw_signals(self) -> None:
        directory = self.setUp_bundle()

        result = MODULE.build_signals(directory)

        self.assertEqual("PASS", result["status"])
        self.assertEqual(4, result["http"]["requestCount"])
        self.assertEqual(8, result["query"]["callCount"])
        self.assertEqual(60, result["query"]["totalTimeMilliseconds"])
        self.assertEqual(11, result["query"]["sharedBuffersHit"])
        self.assertEqual(3, result["query"]["sharedBuffersRead"])
        self.assertEqual({"2": 1, "3": 1}, result["retry"]["commonRetrier"]["attempts"])
        self.assertEqual(1, result["retry"]["commonRetrier"]["exhausted"])
        self.assertEqual(1, result["retry"]["coordinator"]["exhausted"])
        self.assertEqual(7, result["tomcat"]["activeThreads"])
        self.assertEqual(4, result["hikari"]["activeConnections"])

    def test_missing_or_malformed_collection_is_rejected(self) -> None:
        directory = self.setUp_bundle()
        metrics_path = directory / "t3-metrics-postgres.csv"
        metrics_path.write_text(metrics_path.read_text(encoding="utf-8").replace(",1,", ",bad,", 1), encoding="utf-8")

        with self.assertRaises(MODULE.SignalError):
            MODULE.build_signals(directory)


if __name__ == "__main__":
    unittest.main()
