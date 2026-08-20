"""Static contract checks for the ROOM-specific run.sh controller path."""

from __future__ import annotations

import unittest
from pathlib import Path


INFRA_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = INFRA_ROOT / "run.sh"


class RoomK6RunContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = RUNNER_PATH.read_text(encoding="utf-8")

    def section(self, start_marker: str, end_marker: str) -> str:
        start = self.runner.index(start_marker)
        end = self.runner.index(end_marker, start)
        return self.runner[start:end]

    def assert_in_order(self, section: str, *markers: str) -> None:
        positions = [section.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))

    def test_room_k6_is_the_only_new_public_command(self) -> None:
        self.assertIn("room-k6)  shift; cmd_room_k6", self.runner)
        self.assertNotIn("cmd_room_k6_cleanup", self.runner)
        self.assertNotIn("room-k6-cleanup", self.runner)

    def test_usage_lists_all_public_commands(self) -> None:
        self.assertIn("sed -n '2,15p'", self.runner)

    def test_runnable_python3_resolver_falls_back_to_python(self) -> None:
        resolver = self.section("select_python3() {", "\n# Git Bash 의 /tmp")
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")

        self.assertIn("for candidate in python3 python", resolver)
        self.assertIn('"$candidate" -c', resolver)
        self.assertIn('PYTHON_BIN="$(command -v "$candidate")"', resolver)
        self.assertNotIn("need python3", command)
        self.assertIn('"$PYTHON_BIN" - "$(host_path "$execution_options_file")"', self.runner)
        self.assertIn('"$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/room-k6-bundle.py")" validate', self.runner)
        self.assertIn('"$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/room-k6-bundle.py")" write-execution', self.runner)

    def test_release_can_build_the_exact_bundle_source_revision(self) -> None:
        release = self.section("cmd_release() (", "\ncmd_up() {")

        self.assertIn('rebase|release [--sha <40-SHA>]', self.runner)
        self.assertIn('"$1" = "--sha"', release)
        self.assertIn('release --sha는 40자리 소문자 commit SHA여야 합니다', release)
        self.assertIn('git -C "$app_repo" cat-file -e "${RELEASE_SHA}^{commit}"', release)
        self.assertIn('git -C "$app_repo" fetch origin develop', release)

    def test_static_transport_validation_precedes_app_cli_and_remote_work(self) -> None:
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")

        self.assert_in_order(
            command,
            'room-k6-bundle.py")" validate',
            "validate --for-execution --bundle",
            "execution-options --bundle",
            "tf_init",
            "room-k6-prepare",
        )
        self.assertIn('node "$bundle/tools/fixture.mjs"', command)
        self.assertNotIn("render-bundle", command)

    def test_controller_keeps_app_and_remote_responsibilities_separate(self) -> None:
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")

        self.assert_in_order(
            command,
            "room-k6-prepare",
            "room-k6-resource-query",
            'hydrate --bundle "$bundle"',
            "room-k6-snapshot -e room_k6_snapshot_name=before-snapshot.json",
            'diagnose --bundle "$bundle" --stage before',
            "room-k6-t3-start",
            "room-k6-k6",
            'room_k6_read_manifest_window "$bundle/run-manifest.json" "$run_id" "$fixture_id" "$scenario"',
            "room-k6-t3-stop",
            "room-k6-snapshot -e room_k6_snapshot_name=after-snapshot.json",
            'diagnose --bundle "$bundle" --stage after',
        )
        self.assertIn('aggregate --bundle "$bundle"', command)
        self.assertIn('aggregate-room-k6-resource-signals.py', command)
        self.assertNotIn("psql", command)
        self.assertNotIn("k6 run", command)
        self.assertNotIn("/usr/local/bin/k6", command)

    def test_k6_raw_exit_code_is_returned_only_after_successful_transport_and_after_checks(self) -> None:
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")
        k6_phase = command[command.index('rm -f "$stage_dir/k6.rc"'):]

        self.assert_in_order(
            k6_phase,
            "k6_transport_status=$?",
            'k6_code="$(room_k6_read_exit_code "$stage_dir/k6.rc")"',
            'if [ "$k6_transport_status" -ne 0 ]; then',
            'finish_room_k6 "$k6_transport_status"',
            "after_snapshot_status=$?",
            'finish_room_k6 "$after_snapshot_status"',
            "diagnosis_status=$?",
            'finish_room_k6 "$diagnosis_status"',
            'if [ "$k6_code" -ne 0 ]; then',
            'status="$k6_code"',
        )
        self.assertNotIn("\n    status=$?", k6_phase)
        self.assertIn(
            "ROOM k6 Ansible transport failed after raw k6 exit code=$k6_code was recorded.",
            k6_phase,
        )
        self.assertIn(
            "ROOM k6 사후 snapshot 단계가 실패했습니다.",
            k6_phase,
        )
        self.assertIn("ROOM k6 사후 진단이 실패했습니다.", k6_phase)

    def test_t3_uses_one_remote_manifest_window_and_one_k6_execution(self) -> None:
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")

        self.assertNotIn('fixture.mjs" run', command)
        self.assertNotIn("write-room-k6-manifest.py", command)
        self.assertEqual(command.count("--tags room-k6-k6"), 1)
        self.assertEqual(command.count("--tags room-k6-t3-stop"), 1)
        k6_phase_start = command.index('rm -f "$stage_dir/k6.rc"')
        k6_phase = command[k6_phase_start:]
        self.assert_in_order(
            k6_phase,
            "room-k6-k6",
            'room_k6_read_manifest_window "$bundle/run-manifest.json" "$run_id" "$fixture_id" "$scenario"',
            "room-k6-t3-stop",
        )
        finish_room_k6 = self.section("finish_room_k6() {", "\n  if write_room_k6_ansible_inputs")
        self.assert_in_order(
            finish_room_k6,
            "aggregate-room-k6-t3-signals.py",
            'aggregate --bundle "$bundle"',
        )
        self.assertIn("t3_manifest_window_status=1", command)
        self.assertIn("최종 결과는 PASS가 될 수 없습니다", command)

    def test_manifest_window_reader_checks_completed_identity_and_utc_order(self) -> None:
        reader = self.section("room_k6_read_manifest_window() {", "\nwrite_room_k6_execution() {")

        for marker in (
            'manifest.get("schemaVersion") != 2',
            'manifest.get("runId") != expected_run_id',
            'manifest.get("fixtureId") != expected_fixture_id',
            'manifest.get("scenario") != expected_scenario',
            'manifest.get("runState") != "COMPLETED"',
            'manifest.get("completed") is not True',
            'manifest.get("startedAtUtc")',
            'manifest.get("finishedAtUtc")',
            'if finished < started:',
        ):
            self.assertIn(marker, reader)
        self.assertNotIn("write-room-k6-manifest.py", self.runner)

    def test_controller_staging_is_partitioned_by_run_and_fixture(self) -> None:
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")
        helpers = self.section("room_k6_controller_bundle_path() {", "\n# 앱이 SSM")

        self.assertIn('stage_dir="$WORK_DIR/room-k6/$run_id/$fixture_id"', command)
        self.assertIn("/runner/project/.run/room-k6/%s/%s", helpers)
        self.assertIn("/runner/app/build/k6/room/%s/%s", helpers)

    def test_initial_flow_has_no_fixture_cleanup_or_acknowledgement(self) -> None:
        command = self.section("cmd_room_k6() {", "\ncmd_down() {")

        self.assertNotIn('fixture.mjs" cleanup', command)
        self.assertNotIn('fixture.mjs" acknowledge', command)
        self.assertNotIn('fixture.mjs" run', command)
        self.assertNotIn("PERF_STATE_RESET_ACK", command)
        self.assertNotIn("ROOM_K6_CLEANUP_ACK", command)

    def test_generic_loadtest_path_does_not_reference_room_adapter(self) -> None:
        loadtest = self.section("cmd_loadtest() {", "\n# ROOM bundle은")

        self.assertNotIn("room-k6", loadtest)
        self.assertNotIn("room_k6", loadtest)


if __name__ == "__main__":
    unittest.main()
