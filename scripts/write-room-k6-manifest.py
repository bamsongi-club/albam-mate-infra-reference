"""Record provenance for one completed remote ROOM k6 command.

The manifest is written on the load generator after the only k6 command has
finished.  It hashes the files that actually exist on that host and refuses
to overwrite an earlier manifest.  It does not run k6, fixture.mjs, or create
placeholder measurement data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any


SHA256_PATTERN = re.compile(r"^[a-f0-9]{64}$")
SOURCE_SHA_PATTERN = re.compile(r"^[a-f0-9]{40}$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ManifestError(ValueError):
    """The remote execution inputs cannot produce a trustworthy manifest."""


def fail(message: str) -> None:
    raise ManifestError(message)


def sha256(path: Path) -> str:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError as error:
        fail(f"artifact를 읽지 못했습니다: {path}: {error}")


def read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        fail(f"{label} JSON을 읽지 못했습니다: {path}: {error}")
    if not isinstance(value, dict):
        fail(f"{label}은 JSON object여야 합니다: {path}")
    return value


def require_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER_PATTERN.fullmatch(value):
        fail(f"{label} 형식이 안전하지 않습니다.")
    return value


def build_manifest(args: argparse.Namespace) -> dict[str, Any]:
    fixture_path = Path(args.fixture)
    summary_path = Path(args.summary)
    console_path = Path(args.console)
    manifest_path = Path(args.manifest)
    execution_options_path = getattr(args, "execution_options", None)
    execution_options = (
        read_json(Path(execution_options_path), "execution-options")
        if execution_options_path
        else {}
    )
    fixture = read_json(fixture_path, "fixture")
    options = fixture.get("options")
    if not isinstance(options, dict):
        fail("fixture.options가 없습니다.")
    fixture_id = fixture.get("fixtureId")
    run_id = options.get("runId")
    scenario = options.get("scenario")
    require_identifier(fixture_id, "fixtureId")
    require_identifier(run_id, "runId")
    require_identifier(scenario, "scenario")

    if not SOURCE_SHA_PATTERN.fullmatch(args.source_sha):
        fail("source SHA는 40자리 소문자 SHA여야 합니다.")
    target_environment = require_identifier(args.target_environment, "targetEnvironment")
    if not args.k6_version.strip():
        fail("k6 version이 비어 있습니다.")
    if args.exit_code < 0 or args.exit_code > 255:
        fail("k6 exit code 범위가 잘못되었습니다.")
    if not args.started_at.endswith("Z") or not args.finished_at.endswith("Z"):
        fail("run window는 UTC Z timestamp여야 합니다.")

    summary_exists = summary_path.is_file()
    console_exists = console_path.is_file()
    summary_sha256 = sha256(summary_path) if summary_exists else None
    console_sha256 = sha256(console_path) if console_exists else None
    completed = summary_exists and console_exists
    return {
        "schemaVersion": 2,
        "fixtureId": fixture_id,
        "runId": run_id,
        "scenario": scenario,
        "condition": options,
        "sourceSha": args.source_sha,
        "targetEnvironment": target_environment,
        "k6Version": args.k6_version.strip(),
        "startedAtUtc": args.started_at,
        "finishedAtUtc": args.finished_at,
        "runState": "COMPLETED" if completed else "INCOMPLETE",
        "completed": completed,
        "k6ExitCode": args.exit_code,
        "fixtureSha256": sha256(fixture_path),
        "summaryFile": "k6-summary.json",
        "summarySha256": summary_sha256,
        "consoleFile": "k6-console.log",
        "consoleSha256": console_sha256,
        "t5ReadOptions": execution_options.get("t5ReadOptions"),
    }


def write_manifest(args: argparse.Namespace) -> None:
    manifest_path = Path(args.manifest)
    if manifest_path.exists():
        fail(f"run-manifest.json이 이미 있습니다: {manifest_path}")
    manifest = build_manifest(args)
    try:
        with manifest_path.open("x", encoding="utf-8") as output:
            json.dump(manifest, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except FileExistsError:
        fail(f"run-manifest.json이 이미 있습니다: {manifest_path}")
    except OSError as error:
        fail(f"run-manifest.json을 쓰지 못했습니다: {manifest_path}: {error}")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    root.add_argument("--fixture", required=True)
    root.add_argument("--summary", required=True)
    root.add_argument("--console", required=True)
    root.add_argument("--manifest", required=True)
    root.add_argument("--execution-options")
    root.add_argument("--source-sha", required=True)
    root.add_argument("--target-environment", required=True)
    root.add_argument("--k6-version", required=True)
    root.add_argument("--started-at", required=True)
    root.add_argument("--finished-at", required=True)
    root.add_argument("--exit-code", required=True, type=int)
    return root


def main() -> int:
    try:
        write_manifest(parser().parse_args())
    except ManifestError as error:
        print(f"오류: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
