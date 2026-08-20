#!/usr/bin/env python3
"""Contract tests for the OPS-05 local evidence normalizer."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("refresh-room-k6-summary-digest.py")
OPS05_TERRAFORM = Path(__file__).parents[1] / "stacks" / "aws" / "p1" / "ops05.tf"
RUN_ID = "ops05-room-contract"
FIXTURE_ID = "room-k6-t1-0123456789ab"


class RefreshRoomSummaryDigestTest(unittest.TestCase):
    def test_dashboard_queries_quote_the_reserved_release_dimension(self) -> None:
        source = OPS05_TERRAFORM.read_text(encoding="utf-8")

        self.assertEqual(5, source.count('AND \\"release\\" ='))
        self.assertNotIn("AND release =", source)

    def test_refreshes_only_a_completed_matching_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            summary = bundle / "k6-summary.json"
            summary.write_text('{"metrics":{"checks":{"value":1}}}\n', encoding="utf-8")
            self.write_manifest(bundle, summary_sha="0" * 64)

            result = self.run_script(bundle)

            self.assertEqual(0, result.returncode, result.stderr)
            manifest = json.loads((bundle / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256(summary.read_bytes()).hexdigest(), manifest["summarySha256"])
            self.assertEqual(RUN_ID, manifest["runId"])
            self.assertEqual(FIXTURE_ID, manifest["fixtureId"])

    def test_rejects_a_non_completed_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "k6-summary.json").write_text('{"metrics":{}}\n', encoding="utf-8")
            self.write_manifest(bundle, run_state="RUNNING")

            result = self.run_script(bundle)

            self.assertNotEqual(0, result.returncode)
            self.assertIn("not a completed matching run", result.stderr)

    def test_rejects_a_symlinked_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            actual = bundle / "actual-summary.json"
            actual.write_text('{"metrics":{}}\n', encoding="utf-8")
            try:
                (bundle / "k6-summary.json").symlink_to(actual)
            except OSError:
                self.skipTest("symlinks are unavailable")
            self.write_manifest(bundle)

            result = self.run_script(bundle)

            self.assertNotEqual(0, result.returncode)
            self.assertIn("manifest or summary is missing", result.stderr)

    def write_manifest(
            self,
            bundle: Path,
            *,
            run_state: str = "COMPLETED",
            summary_sha: str = "f" * 64) -> None:
        manifest = {
            "schemaVersion": 2,
            "runId": RUN_ID,
            "fixtureId": FIXTURE_ID,
            "runState": run_state,
            "completed": run_state == "COMPLETED",
            "summaryFile": "k6-summary.json",
            "summarySha256": summary_sha,
            "fixtureSha256": "a" * 64,
        }
        (bundle / "run-manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    def run_script(self, bundle: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--bundle",
                str(bundle),
                "--run-id",
                RUN_ID,
                "--fixture-id",
                FIXTURE_ID,
            ],
            check=False,
            capture_output=True,
            text=True,
        )


if __name__ == "__main__":
    unittest.main()
