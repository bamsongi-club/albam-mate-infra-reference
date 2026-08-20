#!/usr/bin/env python3
"""Validate ROOM bundle provenance at the infrastructure transport boundary.

The application owns the bundle contract and its semantic validation.  This
module intentionally performs only static checks that must happen before the
application's Node CLI is invoked: safe local placement, no symbolic links,
and binding to the deployed release revision.  It neither starts Node nor
interacts with Terraform.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any


SAFE_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REVISION_PATTERN = re.compile(r"^[a-f0-9]{40}$")
INFRA_EXECUTION_FILENAME = "infra-execution.json"
WINDOWS_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class BundleError(ValueError):
    """A bundle cannot safely cross the infrastructure transport boundary."""


def fail(message: str) -> None:
    raise BundleError(message)


def absolute_path(value: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(value))


def is_link_or_reparse(file_status: os.stat_result) -> bool:
    """Recognize links on Unix and every Windows reparse-point variant."""
    return stat.S_ISLNK(file_status.st_mode) or bool(
        getattr(file_status, "st_file_attributes", 0) & WINDOWS_REPARSE_POINT_ATTRIBUTE
    )


def assert_no_link_or_reparse_path(path: Path, label: str) -> None:
    """Reject a link or reparse point in any existing absolute-path component."""
    current = Path(path.anchor)
    for segment in path.parts[1:]:
        current = current / segment
        try:
            file_status = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            fail(f"{label} 경로를 확인할 수 없습니다: {error}")
        if is_link_or_reparse(file_status):
            fail(f"{label}에 symbolic link 또는 reparse point를 사용할 수 없습니다: {current}")


def assert_resolved_containment(path: Path, root: Path, label: str) -> None:
    """Require a resolved path to remain within the intended transport root."""
    try:
        resolved_path = path.resolve(strict=True)
        resolved_root = root.resolve(strict=True)
    except OSError as error:
        fail(f"{label}의 resolved 경로를 확인할 수 없습니다: {error}")

    try:
        resolved_path.relative_to(resolved_root)
    except ValueError:
        fail(f"{label}의 resolved 경로가 허용된 ROOT 밖입니다: {path}")


def regular_file(path: Path, label: str) -> None:
    """Require one non-link, non-reparse regular file without interpreting it."""
    try:
        file_status = path.lstat()
    except OSError:
        fail(f"{label}을 찾지 못했습니다: {path}")
    if is_link_or_reparse(file_status):
        fail(f"{label}에 symbolic link 또는 reparse point를 사용할 수 없습니다: {path}")
    if not stat.S_ISREG(file_status.st_mode):
        fail(f"{label}은 일반 파일이어야 합니다: {path}")


def assert_regular_bundle_tree(directory: Path, bundle_root: Path) -> None:
    """Reject link, reparse-point, special-file, or escaped bundle-tree input."""
    try:
        children = list(directory.iterdir())
    except OSError as error:
        fail(f"ROOM bundle 디렉터리를 읽을 수 없습니다: {error}")

    for child in children:
        try:
            file_status = child.lstat()
        except OSError as error:
            fail(f"ROOM bundle 항목을 확인할 수 없습니다: {error}")
        if is_link_or_reparse(file_status):
            fail(f"ROOM bundle에 symbolic link 또는 reparse point를 사용할 수 없습니다: {child}")
        assert_resolved_containment(child, bundle_root, "ROOM bundle 항목")
        if stat.S_ISDIR(file_status.st_mode):
            assert_regular_bundle_tree(child, bundle_root)
        elif not stat.S_ISREG(file_status.st_mode):
            fail(f"ROOM bundle 항목은 일반 파일이어야 합니다: {child}")


def read_json(path: Path, label: str) -> Any:
    regular_file(path, label)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        fail(f"{label} JSON을 읽을 수 없습니다: {path}")


def validate_bundle(
    bundle_value: str | os.PathLike[str],
    app_root_value: str | os.PathLike[str],
    release_sha: str,
) -> dict[str, str]:
    """Return only raw transport identifiers for a statically valid bundle."""
    bundle = absolute_path(bundle_value)
    app_root = absolute_path(app_root_value)
    build_root = app_root / "build" / "k6" / "room"

    assert_no_link_or_reparse_path(app_root, "앱 저장소 경로")
    assert_no_link_or_reparse_path(build_root, "ROOM build root")
    assert_no_link_or_reparse_path(bundle, "ROOM bundle 경로")
    if not bundle.is_dir():
        fail(f"ROOM bundle 디렉터리를 찾지 못했습니다: {bundle}")
    if bundle.parent.parent != build_root:
        fail(f"ROOM bundle은 {build_root}/<run-id>/<fixture-id> 아래여야 합니다.")
    assert_resolved_containment(bundle, app_root, "ROOM bundle 경로")
    assert_resolved_containment(bundle, build_root, "ROOM bundle 경로")
    assert_regular_bundle_tree(bundle, bundle)

    run_id = bundle.parent.name
    fixture_id = bundle.name
    if not SAFE_IDENTIFIER_PATTERN.fullmatch(run_id):
        fail("ROOM bundle 경로의 run-id 형식이 안전하지 않습니다.")
    if not SAFE_IDENTIFIER_PATTERN.fullmatch(fixture_id):
        fail("ROOM bundle 경로의 fixture-id 형식이 안전하지 않습니다.")
    if not isinstance(release_sha, str) or not REVISION_PATTERN.fullmatch(release_sha):
        fail("RELEASE_SHA가 검증 가능한 40자리 소문자 SHA가 아닙니다.")

    manifest = read_json(bundle / "manifest.json", "bundle manifest")
    if not isinstance(manifest, dict):
        fail("bundle manifest는 JSON object여야 합니다.")
    source_revision = manifest.get("sourceRevision")
    if not isinstance(source_revision, str) or not REVISION_PATTERN.fullmatch(source_revision):
        fail("ROOM bundle sourceRevision이 검증 가능한 40자리 SHA가 아닙니다.")
    if source_revision != release_sha:
        fail("ROOM bundle sourceRevision과 perf.env RELEASE_SHA가 일치하지 않습니다.")

    return {"bundlePath": str(bundle), "runId": run_id, "fixtureId": fixture_id}


def parse_exit_code(value: str) -> int | None:
    if value == "null":
        return None
    try:
        code = int(value)
    except ValueError:
        fail(f"phase exit code가 정수가 아닙니다: {value}")
    if code < 0 or code > 255:
        fail(f"phase exit code 범위가 잘못되었습니다: {value}")
    return code


def read_execution_options(
    bundle_path: Path,
    path_value: str | os.PathLike[str],
) -> Any:
    """Copy the app-produced T5 field without validation or interpretation."""
    path = absolute_path(path_value)
    expected_path = bundle_path / "execution-options.json"
    if path != expected_path:
        fail("app execution options는 ROOM bundle의 execution-options.json이어야 합니다.")
    value = read_json(path, "app execution options")
    if not isinstance(value, dict):
        fail("app execution options는 JSON object여야 합니다.")
    return value.get("t5ReadOptions")


def write_execution(args: argparse.Namespace) -> None:
    """Write only raw infrastructure execution metadata into the bundle."""
    bundle = validate_bundle(args.bundle, args.app_root, args.release_sha)
    output_path = Path(bundle["bundlePath"]) / INFRA_EXECUTION_FILENAME
    try:
        output_path.lstat()
    except FileNotFoundError:
        pass
    except OSError as error:
        fail(f"infra execution metadata 경로를 확인할 수 없습니다: {error}")
    else:
        fail(f"infra execution metadata가 이미 있습니다: {output_path}")

    phases = {
        "prepare": {"exitCode": parse_exit_code(args.prepare_exit_code)},
        "resourceQuery": {"exitCode": parse_exit_code(args.resource_query_exit_code)},
        "beforeSnapshot": {"exitCode": parse_exit_code(args.before_snapshot_exit_code)},
        "k6": {"exitCode": parse_exit_code(args.k6_exit_code)},
        "afterSnapshot": {"exitCode": parse_exit_code(args.after_snapshot_exit_code)},
    }
    execution: dict[str, Any] = {
        "schemaVersion": 1,
        "runId": bundle["runId"],
        "fixtureId": bundle["fixtureId"],
        "stackId": args.stack_id,
        "targetHttpsUrl": args.target_https_url,
        "applicationRevision": args.release_sha,
        "startedAt": args.started_at,
        "finishedAt": args.finished_at,
        "phases": phases,
    }
    if args.k6_version:
        execution["k6Version"] = args.k6_version
    t5_read_options = read_execution_options(
        Path(bundle["bundlePath"]),
        args.execution_options_file,
    )
    if t5_read_options is not None:
        execution["t5ReadOptions"] = t5_read_options

    try:
        with output_path.open("x", encoding="utf-8") as output:
            json.dump(execution, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except FileExistsError:
        fail(f"infra execution metadata가 이미 있습니다: {output_path}")
    except OSError as error:
        fail(f"infra execution metadata를 쓰지 못했습니다: {error}")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    commands = root.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate")
    validate.add_argument("--bundle", required=True)
    validate.add_argument("--app-root", required=True)
    validate.add_argument("--release-sha", required=True)

    execution = commands.add_parser("write-execution")
    execution.add_argument("--bundle", required=True)
    execution.add_argument("--app-root", required=True)
    execution.add_argument("--release-sha", required=True)
    execution.add_argument("--stack-id", required=True)
    execution.add_argument("--target-https-url", required=True)
    execution.add_argument("--started-at", required=True)
    execution.add_argument("--finished-at", required=True)
    execution.add_argument("--k6-version")
    execution.add_argument("--prepare-exit-code", required=True)
    execution.add_argument("--resource-query-exit-code", required=True)
    execution.add_argument("--before-snapshot-exit-code", required=True)
    execution.add_argument("--k6-exit-code", required=True)
    execution.add_argument("--after-snapshot-exit-code", required=True)
    execution.add_argument("--execution-options-file", required=True)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == "validate":
            validated = validate_bundle(args.bundle, args.app_root, args.release_sha)
            print("\t".join((validated["bundlePath"], validated["runId"], validated["fixtureId"])))
        else:
            write_execution(args)
    except BundleError as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
