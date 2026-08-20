import importlib.util
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path


def load_module():
    path = (Path(__file__).parent / "write-room-k6-manifest.py").resolve()
    spec = importlib.util.spec_from_file_location("write_room_k6_manifest", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


manifest_tool = load_module()


class RoomK6ManifestTest(unittest.TestCase):
    def args(self, directory: Path, summary_name: str = "k6-summary.json") -> Namespace:
        return Namespace(
            fixture=str(directory / "fixture.json"),
            summary=str(directory / summary_name),
            console=str(directory / "k6-console.log"),
            manifest=str(directory / "run-manifest.json"),
            execution_options=str(directory / "execution-options.json"),
            source_sha="a" * 40,
            target_environment="aws-room-k6",
            k6_version="k6 v1.3.0",
            started_at="2026-08-18T00:00:00Z",
            finished_at="2026-08-18T00:01:00Z",
            exit_code=0,
        )

    def write_fixture(self, directory: Path) -> None:
        (directory / "fixture.json").write_text(json.dumps({
            "fixtureId": "room-k6-t3-aaaaaaaaaaaa",
            "options": {"scenario": "t3", "runId": "run-01", "profile": "stress", "rounds": 5,
                        "t3Mode": "race"},
        }), encoding="utf-8")
        (directory / "execution-options.json").write_text(
            json.dumps({"schemaVersion": 1, "t5ReadOptions": None}),
            encoding="utf-8",
        )

    def test_manifest_hashes_the_actual_remote_files_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            self.write_fixture(directory)
            (directory / "k6-summary.json").write_text('{"metrics": {}}\n', encoding="utf-8")
            (directory / "k6-console.log").write_text("actual k6 output\n", encoding="utf-8")
            args = self.args(directory)

            manifest_tool.write_manifest(args)

            manifest = json.loads((directory / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("COMPLETED", manifest["runState"])
            self.assertTrue(manifest["completed"])
            self.assertEqual("t3", manifest["condition"]["scenario"])
            self.assertIsNone(manifest["t5ReadOptions"])
            self.assertEqual(manifest_tool.sha256(directory / "k6-summary.json"), manifest["summarySha256"])
            self.assertEqual(manifest_tool.sha256(directory / "k6-console.log"), manifest["consoleSha256"])
            with self.assertRaises(manifest_tool.ManifestError):
                manifest_tool.write_manifest(args)

    def test_missing_summary_is_incomplete_and_is_not_replaced_with_synthetic_json(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            self.write_fixture(directory)
            (directory / "k6-console.log").write_text("k6 stopped\n", encoding="utf-8")
            args = self.args(directory)

            manifest_tool.write_manifest(args)

            manifest = json.loads((directory / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("INCOMPLETE", manifest["runState"])
            self.assertFalse(manifest["completed"])
            self.assertIsNone(manifest["summarySha256"])
            self.assertFalse((directory / "k6-summary.json").exists())


if __name__ == "__main__":
    unittest.main()
