"""Static contract checks for the ROOM-specific Ansible transport adapter."""

from __future__ import annotations

import unittest
from pathlib import Path


INFRA_ROOT = Path(__file__).resolve().parents[1]
PLAYBOOK_PATH = INFRA_ROOT / "ansible" / "playbooks" / "room-k6.yml"


class RoomK6AnsibleContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.playbook = PLAYBOOK_PATH.read_text(encoding="utf-8")

    def section(self, tag: str) -> str:
        tag_position = self.playbook.index(f"tags: [{tag}]")
        start = self.playbook.rfind("\n- name:", 0, tag_position)
        if start == -1:
            start = 0
        end = self.playbook.find("\n- name:", tag_position)
        if end == -1:
            end = len(self.playbook)
        return self.playbook[start:end]

    def test_stage_tags_are_present_and_follow_controller_order(self) -> None:
        expected_tags = [
            "room-k6-prepare",
            "room-k6-resource-query",
            "room-k6-snapshot",
            "room-k6-k6",
        ]
        positions = []
        for tag in expected_tags:
            marker = f"tags: [{tag}]"
            self.assertIn(marker, self.playbook)
            positions.append(self.playbook.index(marker))

        self.assertEqual(positions, sorted(positions))

    def test_database_stages_transport_only_their_named_bundle_sql(self) -> None:
        prepare = self.section("room-k6-prepare")
        resource_query = self.section("room-k6-resource-query")
        snapshot = self.section("room-k6-snapshot")

        self.assertIn('src: "{{ room_k6_bundle_dir }}/prepare.sql"', prepare)
        self.assertNotIn("resource-query.sql", prepare)
        self.assertNotIn("snapshot.sql", prepare)

        self.assertIn('src: "{{ room_k6_bundle_dir }}/resource-query.sql"', resource_query)
        self.assertNotIn("prepare.sql", resource_query)
        self.assertNotIn("snapshot.sql", resource_query)

        self.assertIn('src: "{{ room_k6_bundle_dir }}/snapshot.sql"', snapshot)
        self.assertNotIn("prepare.sql", snapshot)
        self.assertNotIn("resource-query.sql", snapshot)

        for section in (prepare, resource_query, snapshot):
            self.assertIn("no_log: true", section)
            self.assertIn('mode: "0700"', section)
            self.assertIn("docker compose", section)

        self.assertIn("ansible.builtin.fetch", prepare)
        self.assertIn("ansible.builtin.fetch", resource_query)
        self.assertIn("ansible.builtin.fetch", snapshot)
        self.assertIn("resource-output.json", resource_query)
        self.assertIn("when: room_k6_resource_query.rc == 0", resource_query)
        self.assertIn("when: room_k6_snapshot.rc == 0", snapshot)

    def test_database_failure_artifacts_are_fetched_before_workspace_removal(self) -> None:
        stages = [
            (
                "room-k6-prepare",
                "prepare",
                "room_k6_prepare",
                "room_k6_remote_prepare_output",
                "room_k6_remote_prepare_stderr",
                "prepare.stdout",
                "prepare.stderr",
            ),
            (
                "room-k6-resource-query",
                "resource-query",
                "room_k6_resource_query",
                "room_k6_remote_resource_output",
                "room_k6_remote_resource_stderr",
                "resource-output.json",
                "resource-query.stderr",
            ),
            (
                "room-k6-snapshot",
                "snapshot",
                "room_k6_snapshot",
                "room_k6_remote_snapshot_output",
                "room_k6_remote_snapshot_stderr",
                "{{ room_k6_snapshot_name }}",
                "{{ room_k6_snapshot_name }}.stderr",
            ),
        ]

        for (
            tag,
            stage_name,
            result_name,
            stdout_name,
            stderr_name,
            stdout_destination,
            stderr_destination,
        ) in stages:
            with self.subTest(stage=stage_name):
                section = self.section(tag)
                inspect_position = section.index(f"Inspect available raw ROOM {stage_name} failure artifacts")
                fetch_position = section.index(
                    f"Fetch available raw ROOM {stage_name} failure artifacts before workspace removal"
                )
                cleanup_position = section.index(f"Remove only the remote ROOM {stage_name} transport workspace")
                fetch_failure_position = section.index(
                    f"Fail when ROOM {stage_name} failure artifact fetch did not complete"
                )
                sql_failure_position = section.index(
                    f"Fail after retaining" if stage_name == "prepare" else f"Fail after retaining ROOM {stage_name}"
                )

                self.assertLess(inspect_position, fetch_position)
                self.assertLess(fetch_position, cleanup_position)
                self.assertLess(cleanup_position, fetch_failure_position)
                self.assertLess(fetch_failure_position, sql_failure_position)
                self.assertIn(f"when: {result_name} is defined and {result_name}.rc != 0", section)
                self.assertIn(stdout_name, section)
                self.assertIn(stderr_name, section)
                self.assertIn(stdout_destination, section)
                self.assertIn(stderr_destination, section)
                self.assertIn("item.stat.exists | default(false)", section[fetch_position:cleanup_position])
                self.assertIn("ignore_errors: true", section[fetch_position:cleanup_position])
                self.assertIn("no_log: true", section[inspect_position:cleanup_position])
                self.assertIn("raw artifact fetch failed after the SQL result was recorded", section[fetch_failure_position:])
                self.assertIn("remains separate", section[fetch_failure_position:])
                self.assertIn("any available raw stdout/stderr", section[sql_failure_position:])

        prepare = self.section("room-k6-prepare")
        self.assertIn("room_k6_remote_prepare_output", prepare)
        self.assertIn("> {{ room_k6_remote_prepare_output | quote }}", prepare)

    def test_snapshot_name_and_raw_exit_code_contract_are_preserved(self) -> None:
        snapshot = self.section("room-k6-snapshot")

        self.assertIn("room_k6_snapshot_name in ['before-snapshot.json', 'after-snapshot.json']", snapshot)
        self.assertIn("room_k6_snapshot_exit_code_file", snapshot)
        self.assertIn("room_k6_snapshot.rc", snapshot)
        self.assertIn('dest: "{{ room_k6_bundle_dir }}/{{ item.local }}"', snapshot)
        self.assertIn('local: "{{ room_k6_snapshot_name }}"', snapshot)

    def test_k6_runtime_closure_includes_all_imported_files(self) -> None:
        k6 = self.section("room-k6-k6")
        required_bundle_artifacts = [
            "scenario.js",
            "fixture.json",
            "execution-options.json",
            "lib/room-k6.js",
            "lib/read-execution-options.mjs",
            "lib/write-options.mjs",
            "lib/t3-execution-plan.mjs",
            "lib/start-skew.mjs",
            "lib/write-response-contract.mjs",
        ]

        for artifact in required_bundle_artifacts:
            self.assertIn(f'{{{{ room_k6_bundle_dir }}}}/{artifact}', k6)

        self.assertIn("/usr/local/bin/k6", k6)
        self.assertIn("room_k6_remote_execution_options", k6)
        self.assertIn("--execution-options", k6)
        self.assertNotIn("fixture.mjs", k6)
        self.assertNotIn("room-k6-bundle.py", k6)
        self.assertNotIn("lookup('ansible.builtin.file'", k6)

    def test_k6_uses_the_exact_caller_resolved_environment(self) -> None:
        k6 = self.section("room-k6-k6")

        self.assertIn("room_k6_environment is mapping", k6)
        self.assertIn("environment:", k6)
        self.assertIn("room_k6_environment | combine({", k6)
        self.assertIn("'ALBAM_MATE_TARGET_URL': target_https_url", k6)
        self.assertNotIn("room_k6_execution_options_path", k6)

    def test_k6_fetches_raw_artifacts_before_reporting_threshold_failure(self) -> None:
        k6 = self.section("room-k6-k6")

        exit_code_position = k6.index("Persist the raw ROOM k6 exit code for the controller")
        fetch_position = k6.index("Fetch the raw ROOM k6 results before reporting threshold failure")
        report_position = k6.index("Report raw ROOM k6 threshold failure after results are fetched")

        self.assertLess(exit_code_position, fetch_position)
        self.assertLess(fetch_position, report_position)
        self.assertIn("failed_when: false", k6)
        self.assertIn("k6-summary.json", k6[fetch_position:report_position])
        self.assertIn("k6-console.log", k6[fetch_position:report_position])
        self.assertIn("ansible.builtin.debug", k6[report_position:])
        self.assertNotIn("ansible.builtin.fail", k6[report_position:])
        self.assertIn("room_k6_run.rc != 0", k6[report_position:])
        self.assertIn("room_k6_run is defined and room_k6_run.rc != 0", k6[report_position:])

    def test_k6_fetch_failure_preserves_remote_workspace_and_records_controller_metadata(self) -> None:
        k6 = self.section("room-k6-k6")

        fetch_position = k6.index("Fetch the raw ROOM k6 results before reporting threshold failure")
        metadata_position = k6.index("Record ROOM k6 artifact fetch failures in the controller bundle")
        cleanup_position = k6.index(
            "Remove the remote ROOM k6 transport workspace after every required artifact fetch succeeds"
        )
        fetch_failure_position = k6.index("Fail when raw ROOM k6 artifact fetch did not complete")
        threshold_report_position = k6.index("Report raw ROOM k6 threshold failure after results are fetched")

        self.assertLess(fetch_position, metadata_position)
        self.assertLess(metadata_position, cleanup_position)
        self.assertLess(cleanup_position, fetch_failure_position)
        self.assertLess(fetch_failure_position, threshold_report_position)
        self.assertIn("register: room_k6_artifact_fetches", k6[fetch_position:metadata_position])
        self.assertIn("ignore_errors: true", k6[fetch_position:metadata_position])
        self.assertIn("k6-fetch-failure.json", k6[metadata_position:cleanup_position])
        self.assertIn("failedArtifacts", k6[metadata_position:cleanup_position])
        self.assertIn("remoteWorkspace", k6[metadata_position:cleanup_position])
        self.assertIn("delegate_to: localhost", k6[metadata_position:cleanup_position])
        self.assertIn("no_log: true", k6[fetch_position:cleanup_position])
        self.assertIn("room_k6_artifact_fetches is defined", k6[metadata_position:fetch_failure_position])
        self.assertIn("| length) == 0", k6[cleanup_position:fetch_failure_position])
        self.assertIn("remote ROOM k6 workspace was retained", k6[fetch_failure_position:threshold_report_position])

    def test_successful_sql_output_fetch_failure_retains_the_remote_workspace(self) -> None:
        stages = [
            (
                "room-k6-resource-query",
                "resource-query",
                "room_k6_resource_query",
                "room_k6_resource_query_output_fetches",
                "resource-query-fetch-failure.json",
                "resourceQueryArtifactFetch",
            ),
            (
                "room-k6-snapshot",
                "snapshot",
                "room_k6_snapshot",
                "room_k6_snapshot_output_fetches",
                "snapshot-fetch-failure.json",
                "snapshotArtifactFetch",
            ),
        ]

        for tag, stage_name, result_name, fetches_name, metadata_name, phase in stages:
            with self.subTest(stage=stage_name):
                section = self.section(tag)
                fetch_position = section.index(
                    f"Fetch the raw ROOM {stage_name} output before transport cleanup"
                )
                metadata_position = section.index(
                    f"Record ROOM {stage_name} output fetch failures in the controller bundle"
                )
                cleanup_position = section.index(
                    "Remove only the remote ROOM "
                    f"{stage_name} transport workspace after raw SQL failure artifact processing "
                    "or output fetch success"
                )
                fetch_failure_position = section.index(
                    f"Fail when raw ROOM {stage_name} output fetch did not complete"
                )
                sql_failure_position = section.index(
                    f"Fail after retaining ROOM {stage_name} failure artifacts"
                )

                self.assertLess(fetch_position, metadata_position)
                self.assertLess(metadata_position, cleanup_position)
                self.assertLess(cleanup_position, fetch_failure_position)
                self.assertLess(fetch_failure_position, sql_failure_position)
                self.assertIn(f"register: {fetches_name}", section[fetch_position:metadata_position])
                self.assertIn("ignore_errors: true", section[fetch_position:metadata_position])
                self.assertIn(metadata_name, section[metadata_position:cleanup_position])
                self.assertIn(f"'phase': '{phase}'", section[metadata_position:cleanup_position])
                self.assertIn("failedArtifacts", section[metadata_position:cleanup_position])
                self.assertIn("remoteWorkspace", section[metadata_position:cleanup_position])
                self.assertIn("delegate_to: localhost", section[metadata_position:cleanup_position])
                self.assertIn(f"{fetches_name} is defined", section[metadata_position:fetch_failure_position])
                self.assertIn("| length) == 0", section[cleanup_position:fetch_failure_position])
                self.assertIn(f"{result_name}.rc != 0", section[cleanup_position:fetch_failure_position])
                self.assertIn(f"{result_name}.rc == 0", section[fetch_failure_position:sql_failure_position])
                self.assertIn("ansible.builtin.fail", section[fetch_failure_position:sql_failure_position])
                self.assertIn("remote ROOM", section[fetch_failure_position:sql_failure_position])
                self.assertIn("workspace was retained for recovery", section[fetch_failure_position:sql_failure_position])

    def test_initial_transport_has_no_fixture_cleanup_stage(self) -> None:
        self.assertNotIn("room-k6-cleanup", self.playbook)
        self.assertNotIn("cleanup.sql", self.playbook)
        self.assertNotIn("performance_state_reset_ack", self.playbook)
        self.assertNotIn("room_k6_cleanup_ack", self.playbook)

    def test_transport_adapter_does_not_call_an_application_cli(self) -> None:
        self.assertNotIn("fixture.mjs", self.playbook)
        self.assertNotIn("room-k6-bundle.py", self.playbook)
        self.assertNotIn("/usr/bin/node", self.playbook)
        self.assertNotIn(" node ", self.playbook)


if __name__ == "__main__":
    unittest.main()
