#!/usr/bin/env python3
"""TTL fallback that restarts only the container recorded by one OPS-03 run."""

import json
import re
import subprocess
import sys
from pathlib import Path


RUN_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
CONTAINER = re.compile(r"^[0-9a-f]{64}$")


def recover(marker_path: Path, expected_run_id: str) -> bool:
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    if marker.get("runId") != expected_run_id or not RUN_ID.fullmatch(expected_run_id):
        return False
    if marker.get("target") not in {"postgres", "redis"}:
        return False
    if not SHA.fullmatch(str(marker.get("release", ""))):
        return False
    container_id = str(marker.get("containerId", ""))
    if not CONTAINER.fullmatch(container_id):
        return False
    inspected = json.loads(subprocess.check_output(["docker", "inspect", container_id], text=True))
    if len(inspected) != 1:
        return False
    labels = inspected[0].get("Config", {}).get("Labels", {})
    if labels.get("com.docker.compose.project") != marker["target"]:
        return False
    if labels.get("com.docker.compose.service") != marker["target"]:
        return False
    release_directory = f"/opt/albam-mate/releases/{marker['release']}/{marker['target']}"
    expected_config_files = f"{release_directory}/compose.yml,{release_directory}/compose.override.yml"
    if labels.get("com.docker.compose.project.config_files") != expected_config_files:
        return False
    subprocess.run(["docker", "start", container_id], check=True)
    marker_path.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    if len(sys.argv) != 3 or not recover(Path(sys.argv[1]), sys.argv[2]):
        raise SystemExit(1)
