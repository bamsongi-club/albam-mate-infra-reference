#!/usr/bin/env python3
"""Build one release-scoped OPS-02 manifest from four immutable k6 runs."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any


PHASES = ("baseline", "slow-request", "db-pool-wait", "recovery")
SHA = re.compile(r"^[0-9a-f]{40}$")
TOKEN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
IMAGE = re.compile(r"^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$")


def parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise ValueError(f"timestamp must be UTC: {value}")
    return parsed


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"expected one JSON object: {path}")
    return value


def validate_sha(name: str, value: str) -> None:
    if not SHA.fullmatch(value):
        raise ValueError(f"{name} must be one full lowercase commit SHA")


def build_manifest(
    *, results_dir: Path, run_prefix: str, environment: str, app_sha: str, infra_sha: str
) -> dict[str, Any]:
    validate_sha("app SHA", app_sha)
    validate_sha("infra SHA", infra_sha)
    if not TOKEN.fullmatch(run_prefix):
        raise ValueError("run prefix must be one bounded lowercase token")

    manifests: dict[str, dict[str, Any]] = {}
    source_runs: list[dict[str, Any]] = []
    identity: dict[str, Any] | None = None
    previous_finished: datetime | None = None

    for phase in PHASES:
        run_id = f"{run_prefix}-{phase}"
        run_dir = results_dir / run_id
        manifest = load_json(run_dir / "manifest.json")
        infra_source = load_json(run_dir / "infra-source.json")
        scenario_environment = manifest.get("scenarioEnvironment", {})
        current_identity = {
            "stackId": manifest.get("stackId"),
            "releaseSha": manifest.get("releaseSha"),
            "backendImage": manifest.get("backendImage"),
            "webImage": manifest.get("webImage"),
            "postgresImage": manifest.get("postgresImage"),
            "redisImage": manifest.get("redisImage"),
            "fixtureUserCount": manifest.get("fixtureUserCount"),
            "notificationBacklog": manifest.get("notificationBacklog"),
        }
        if not TOKEN.fullmatch(str(current_identity["stackId"] or "")):
            raise ValueError(f"{phase} stack ID is not one bounded token")
        for image_name in ("backendImage", "webImage", "postgresImage", "redisImage"):
            if not IMAGE.fullmatch(str(current_identity[image_name] or "")):
                raise ValueError(f"{phase} {image_name} is not one digest-pinned image")
        if not isinstance(current_identity["fixtureUserCount"], int) or current_identity["fixtureUserCount"] < 2:
            raise ValueError(f"{phase} fixture user count is missing or invalid")
        if not isinstance(current_identity["notificationBacklog"], dict):
            raise ValueError(f"{phase} notification backlog fixture is missing")
        if manifest.get("runId") != run_id:
            raise ValueError(f"{phase} run ID drifted: {manifest.get('runId')}")
        if manifest.get("scenario") != "ops02-latency-saturation.js":
            raise ValueError(f"{phase} used a different scenario")
        if current_identity["releaseSha"] != app_sha:
            raise ValueError(f"{phase} release does not match the fixed app merge SHA")
        if scenario_environment.get("OPS02_PHASE") != phase:
            raise ValueError(f"{phase} scenario environment is missing its phase")
        if scenario_environment.get("ALBAM_MATE_RELEASE") != app_sha:
            raise ValueError(f"{phase} scenario environment release drifted")
        if infra_source.get("head") != infra_sha or infra_source.get("dirty") is not False:
            raise ValueError(f"{phase} did not run from the clean fixed infra merge SHA")
        if identity is None:
            identity = current_identity
        elif current_identity != identity:
            raise ValueError(f"{phase} deployment/image identity differs from the baseline")

        started = parse_utc(str(manifest.get("startedAt", "")))
        finished = parse_utc(str(manifest.get("finishedAt", "")))
        if started >= finished:
            raise ValueError(f"{phase} has an empty run window")
        if previous_finished is not None and started < previous_finished:
            raise ValueError(f"{phase} overlaps the previous run")
        previous_finished = finished
        manifests[phase] = manifest
        source_runs.append({
            "phase": phase,
            "runId": run_id,
            "startedAt": manifest["startedAt"],
            "finishedAt": manifest["finishedAt"],
        })

    assert identity is not None
    phases = [
        {
            "name": phase,
            "startedAt": manifests[phase]["startedAt"],
            "finishedAt": manifests[phase]["finishedAt"],
            "sourceRunId": f"{run_prefix}-{phase}",
        }
        for phase in PHASES
    ]
    return {
        "schemaVersion": 1,
        "environment": environment,
        "stackId": identity["stackId"],
        "release": app_sha,
        "appMergeSha": app_sha,
        "infraMergeSha": infra_sha,
        "startedAt": manifests["baseline"]["startedAt"],
        "finishedAt": manifests["recovery"]["finishedAt"],
        "phases": phases,
        "sourceRuns": source_runs,
        "images": {
            "backend": identity["backendImage"],
            "web": identity["webImage"],
            "postgres": identity["postgresImage"],
            "redis": identity["redisImage"],
        },
        "fixture": {
            "userCount": identity["fixtureUserCount"],
            "notificationBacklog": identity["notificationBacklog"],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results-dir", required=True)
    parser.add_argument("--run-prefix", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--app-sha", required=True)
    parser.add_argument("--infra-sha", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    manifest = build_manifest(
        results_dir=Path(args.results_dir),
        run_prefix=args.run_prefix,
        environment=args.environment,
        app_sha=args.app_sha,
        infra_sha=args.infra_sha,
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
