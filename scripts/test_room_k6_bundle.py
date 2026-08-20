#!/usr/bin/env python3

import argparse
import importlib.util
import json
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def load_module():
    path = (Path(__file__).parent / "room-k6-bundle.py").resolve()
    spec = importlib.util.spec_from_file_location("room_k6_bundle", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


bundle_tool = load_module()
RELEASE_SHA = "a" * 40


class RoomK6BundleTest(unittest.TestCase):
    def create_minimal_bundle(self, temporary_directory, source_revision=RELEASE_SHA):
        app_root = Path(temporary_directory) / "app"
        bundle = app_root / "build" / "k6" / "room" / "room-t1-01" / "fixture-01"
        bundle.mkdir(parents=True)
        (bundle / "manifest.json").write_text(
            json.dumps({"sourceRevision": source_revision}), encoding="utf-8")
        return app_root, bundle

    def write_execution_args(self, app_root, bundle):
        execution_options = bundle / "execution-options.json"
        execution_options.write_text(json.dumps({"t5ReadOptions": None}), encoding="utf-8")
        return argparse.Namespace(
            bundle=str(bundle),
            app_root=str(app_root),
            release_sha=RELEASE_SHA,
            stack_id="stack-01",
            target_https_url="https://example.test",
            started_at="2026-08-14T00:00:00Z",
            finished_at="2026-08-14T00:01:00Z",
            k6_version="1.0.0",
            prepare_exit_code="0",
            resource_query_exit_code="0",
            before_snapshot_exit_code="0",
            k6_exit_code="0",
            after_snapshot_exit_code="0",
            execution_options_file=str(execution_options),
        )

    def test_validate_accepts_minimal_transport_bundle(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)

            validated = bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

            self.assertEqual(str(bundle), validated["bundlePath"])
            self.assertEqual("room-t1-01", validated["runId"])
            self.assertEqual("fixture-01", validated["fixtureId"])

    def test_validate_rejects_bundle_outside_app_build_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, _ = self.create_minimal_bundle(temporary_directory)
            outside_bundle = Path(temporary_directory) / "outside" / "room-t1-01" / "fixture-01"
            outside_bundle.mkdir(parents=True)
            (outside_bundle / "manifest.json").write_text(
                json.dumps({"sourceRevision": RELEASE_SHA}), encoding="utf-8")

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(outside_bundle, app_root, RELEASE_SHA)

    def test_validate_rejects_bad_or_mismatched_source_revision(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory, source_revision="A" * 40)

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

            (bundle / "manifest.json").write_text(
                json.dumps({"sourceRevision": "b" * 40}), encoding="utf-8")
            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

    def test_validate_rejects_non_lowercase_release_sha(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(bundle, app_root, "A" * 40)

    def test_validate_rejects_manifest_that_is_not_a_regular_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            manifest = bundle / "manifest.json"
            manifest.unlink()
            manifest.mkdir()

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

    def test_write_execution_never_overwrites_an_existing_bundle_artifact(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            output = bundle / "infra-execution.json"
            output.write_text("app-owned-existing-output", encoding="utf-8")

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.write_execution(self.write_execution_args(app_root, bundle))

            self.assertEqual("app-owned-existing-output", output.read_text(encoding="utf-8"))

    def test_write_execution_adds_only_raw_transport_metadata(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)

            bundle_tool.write_execution(self.write_execution_args(app_root, bundle))

            execution = json.loads((bundle / "infra-execution.json").read_text(encoding="utf-8"))
            self.assertEqual("room-t1-01", execution["runId"])
            self.assertEqual(RELEASE_SHA, execution["applicationRevision"])
            self.assertEqual(0, execution["phases"]["k6"]["exitCode"])
            self.assertNotIn("status", execution)
            self.assertNotIn("diagnosis", execution)
            self.assertNotIn("t5ReadOptions", execution)

    def test_write_execution_copies_t5_options_without_revalidating_them(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            args = self.write_execution_args(app_root, bundle)
            options = {"vus": 7, "durationSeconds": 75, "thinkTimeMilliseconds": 25}
            Path(args.execution_options_file).write_text(
                json.dumps({"t5ReadOptions": options}), encoding="utf-8")

            bundle_tool.write_execution(args)

            execution = json.loads((bundle / "infra-execution.json").read_text(encoding="utf-8"))
            self.assertEqual(options, execution["t5ReadOptions"])

    def test_write_execution_requires_the_bundle_execution_options_artifact(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            args = self.write_execution_args(app_root, bundle)
            outside_options = Path(temporary_directory) / "execution-options.json"
            outside_options.write_text(json.dumps({"t5ReadOptions": None}), encoding="utf-8")
            args.execution_options_file = str(outside_options)

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.write_execution(args)

    def test_validate_rejects_symlinked_bundle_path(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, _ = self.create_minimal_bundle(temporary_directory)
            target = Path(temporary_directory) / "target"
            target.mkdir()
            (target / "manifest.json").write_text(
                json.dumps({"sourceRevision": RELEASE_SHA}), encoding="utf-8")
            link = app_root / "build" / "k6" / "room" / "room-t2-01" / "fixture-02"
            link.parent.mkdir(parents=True)
            try:
                link.symlink_to(target, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"symbolic link를 만들 수 없는 환경입니다: {error}")

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(link, app_root, RELEASE_SHA)

    def test_validate_rejects_symlinked_manifest(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            target_manifest = Path(temporary_directory) / "manifest.json"
            target_manifest.write_text(json.dumps({"sourceRevision": RELEASE_SHA}), encoding="utf-8")
            manifest = bundle / "manifest.json"
            manifest.unlink()
            try:
                manifest.symlink_to(target_manifest)
            except OSError as error:
                self.skipTest(f"symbolic link를 만들 수 없는 환경입니다: {error}")

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

    def test_validate_rejects_symlinked_node_input_inside_bundle(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            tools = bundle / "tools"
            tools.mkdir()
            target = Path(temporary_directory) / "fixture.mjs"
            target.write_text("console.log('outside bundle');\n", encoding="utf-8")
            link = tools / "fixture.mjs"
            try:
                link.symlink_to(target)
            except OSError as error:
                self.skipTest(f"symbolic link를 만들 수 없는 환경입니다: {error}")

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

    def test_reparse_point_detection_uses_windows_file_attributes_cross_platform(self):
        reparse_point = SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400),
        )
        ordinary_directory = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0)

        self.assertTrue(bundle_tool.is_link_or_reparse(reparse_point))
        self.assertFalse(bundle_tool.is_link_or_reparse(ordinary_directory))

    def test_validate_rejects_reparse_point_in_a_path_component(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            original_lstat = Path.lstat

            def reparse_lstat(path):
                if path == bundle.parent:
                    return SimpleNamespace(
                        st_mode=stat.S_IFDIR,
                        st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400),
                    )
                return original_lstat(path)

            with patch.object(Path, "lstat", new=reparse_lstat):
                with self.assertRaisesRegex(bundle_tool.BundleError, "reparse point"):
                    bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

    def test_validate_rejects_reparse_point_inside_bundle_tree(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            tools = bundle / "tools"
            tools.mkdir()
            original_lstat = Path.lstat

            def reparse_lstat(path):
                if path == tools:
                    return SimpleNamespace(
                        st_mode=stat.S_IFDIR,
                        st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400),
                    )
                return original_lstat(path)

            with patch.object(Path, "lstat", new=reparse_lstat):
                with self.assertRaisesRegex(bundle_tool.BundleError, "reparse point"):
                    bundle_tool.validate_bundle(bundle, app_root, RELEASE_SHA)

    def test_resolved_containment_rejects_a_path_outside_the_bundle_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "root"
            outside = Path(temporary_directory) / "outside"
            root.mkdir()
            outside.mkdir()

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.assert_resolved_containment(outside, root, "테스트 경로")

    def test_write_execution_rejects_symlinked_execution_options(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            app_root, bundle = self.create_minimal_bundle(temporary_directory)
            args = self.write_execution_args(app_root, bundle)
            options = Path(args.execution_options_file)
            target = bundle / "options-target.json"
            target.write_text(json.dumps({"t5ReadOptions": None}), encoding="utf-8")
            options.unlink()
            try:
                options.symlink_to(target)
            except OSError as error:
                self.skipTest(f"symbolic link를 만들 수 없는 환경입니다: {error}")

            with self.assertRaises(bundle_tool.BundleError):
                bundle_tool.write_execution(args)


if __name__ == "__main__":
    unittest.main()
