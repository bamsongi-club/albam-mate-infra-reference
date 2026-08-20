import csv
import importlib.util
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path


def load_module(filename, name):
    path = (Path(__file__).parent / filename).resolve()
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


manifest_tool = load_module("write-room-k6-manifest.py", "write_room_k6_manifest_for_signals")
signals_tool = load_module("aggregate-room-k6-t3-signals.py", "aggregate_room_k6_t3_signals")


class RoomK6T3SignalsTest(unittest.TestCase):
    def setUp(self):
        self.summary = {"metrics": {
            f"room_request_duration{{outcome:{category}}}": {
                "values": {
                    "p50": 10 if category == "success" else None,
                    "p95": 20 if category == "success" else None,
                    "p99": 30 if category == "success" else None,
                    "max": 40 if category == "success" else None,
                    "count": 1 if category == "success" else 0,
                },
            }
            for category in signals_tool.CATEGORIES
        }}

    def write_csv(self, path: Path, rows):
        fieldnames = [
            "timestampUtc", "collectionErrors", "hikariPending", "hikariActive",
            "postgresQueryCalls", "postgresQueryTimeMs", "postgresTransactionCount",
            "postgresTransactionDurationMs", "postgresWaitingLocks",
        ]
        with path.open("w", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def write_bundle(self, directory: Path):
        fixture = {
            "fixtureId": "room-k6-t3-aaaaaaaaaaaa",
            "options": {"scenario": "t3", "runId": "run-01", "profile": "stress", "rounds": 5,
                        "t3Mode": "race"},
        }
        (directory / "fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
        (directory / "k6-summary.json").write_text(json.dumps(self.summary), encoding="utf-8")
        (directory / "k6-console.log").write_text("actual k6\n", encoding="utf-8")
        manifest_tool.write_manifest(Namespace(
            fixture=str(directory / "fixture.json"),
            summary=str(directory / "k6-summary.json"),
            console=str(directory / "k6-console.log"),
            manifest=str(directory / "run-manifest.json"),
            source_sha="a" * 40,
            target_environment="aws-room-k6",
            k6_version="k6 v1.3.0",
            started_at="2026-08-18T00:00:00Z",
            finished_at="2026-08-18T00:01:00Z",
            exit_code=0,
        ))
        app_rows = [
            {"timestampUtc": "2026-08-18T00:00:10Z", "collectionErrors": "", "hikariPending": "2", "hikariActive": "4"},
            {"timestampUtc": "2026-08-18T00:00:50Z", "collectionErrors": "", "hikariPending": "3", "hikariActive": "5"},
        ]
        postgres_rows = [
            {"timestampUtc": "2026-08-18T00:00:10Z", "collectionErrors": "", "postgresQueryCalls": "100", "postgresQueryTimeMs": "200", "postgresTransactionCount": "1", "postgresTransactionDurationMs": "5", "postgresWaitingLocks": "0"},
            {"timestampUtc": "2026-08-18T00:00:50Z", "collectionErrors": "", "postgresQueryCalls": "140", "postgresQueryTimeMs": "280", "postgresTransactionCount": "2", "postgresTransactionDurationMs": "8", "postgresWaitingLocks": "1"},
        ]
        self.write_csv(directory / "t3-metrics-app1.csv", app_rows)
        self.write_csv(directory / "t3-metrics-app2.csv", app_rows)
        self.write_csv(directory / "t3-metrics-postgres.csv", postgres_rows)
        retry = json.dumps({"@timestamp": "2026-08-18T00:00:20Z", "event": "room_waitlist_registration_retry", "reasonCode": "OPTIMISTIC_LOCK_CONFLICT", "attempt": 2})
        (directory / "t3-app-log-app1.log").write_text(f"spring | {retry}\n", encoding="utf-8")
        (directory / "t3-app-log-app2.log").write_text("no retry event\n", encoding="utf-8")

    def test_signals_are_filtered_to_manifest_window_and_keep_provenance(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            self.write_bundle(directory)

            result = signals_tool.build_signals(directory)

            self.assertEqual("PASS", result["status"])
            self.assertEqual(30, result["outcomeCoverage"]["success"]["p99"])
            self.assertEqual(40, result["database"]["queryCalls"])
            self.assertEqual(80, result["database"]["queryTimeMs"])
            self.assertEqual(3, result["connection"]["hikariPendingMax"])
            self.assertEqual(1, result["retry"]["coordinator"]["retries"])
            self.assertEqual("t3-metrics-postgres.csv", result["sources"]["metricsPostgres"]["path"])

    def test_missing_window_sample_fails_instead_of_creating_pass_artifact(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            self.write_bundle(directory)
            self.write_csv(directory / "t3-metrics-app2.csv", [{
                "timestampUtc": "2026-08-18T00:02:00Z", "collectionErrors": "", "hikariPending": "0", "hikariActive": "0",
            }])

            with self.assertRaises(signals_tool.SignalError):
                signals_tool.build_signals(directory)
            self.assertFalse((directory / "t3-signals.json").exists())

    def test_collector_error_fails_instead_of_being_aggregated_as_pass(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            self.write_bundle(directory)
            self.write_csv(directory / "t3-metrics-postgres.csv", [{
                "timestampUtc": "2026-08-18T00:00:10Z", "collectionErrors": "postgresQueryCalls:missing", "postgresQueryCalls": "", "postgresQueryTimeMs": "", "postgresTransactionCount": "", "postgresTransactionDurationMs": "", "postgresWaitingLocks": "",
            }])

            with self.assertRaises(signals_tool.SignalError):
                signals_tool.build_signals(directory)


if __name__ == "__main__":
    unittest.main()
