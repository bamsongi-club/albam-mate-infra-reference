#!/usr/bin/env python3

import json
import os
import re
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path


DEVICE_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,15}")
CONTAINER_ID_PATTERN = re.compile(r"[0-9a-f]{64}")
ROOT_NETEM_PATTERN = re.compile(r"^qdisc netem \S+: root(?:\s|$)")
DELAY_PATTERN = re.compile(r"\bdelay\s+(\d+(?:\.\d+)?)(us|ms|s)(?:\s|$)")


def tc_prefix(owner, runner=subprocess.run):
    if owner["targetKind"] == "host":
        return ["tc"]
    result = runner(
        ["docker", "inspect", "--format", "{{.State.Pid}}", owner["containerId"]],
        check=True,
        capture_output=True,
        text=True,
    )
    pid = result.stdout.strip()
    if not pid.isascii() or not pid.isdigit() or int(pid) <= 1:
        raise ValueError("the owned container does not have a valid network namespace")
    return ["nsenter", "--target", pid, "--net", "tc"]


def current_qdisc(prefix, device, runner=subprocess.run):
    result = runner(
        [*prefix, "qdisc", "show", "dev", device],
        check=True,
        capture_output=True,
        text=True,
        env=dict(os.environ, LC_ALL="C"),
    )
    return sorted(result.stdout.splitlines())


def owns_netem(qdisc, delay_ms):
    units = {"us": Decimal("0.001"), "ms": Decimal(1), "s": Decimal(1000)}
    for line in qdisc:
        if ROOT_NETEM_PATTERN.match(line) is None:
            continue
        match = DELAY_PATTERN.search(line)
        if match is None:
            return False
        try:
            rendered_ms = Decimal(match.group(1)) * units[match.group(2)]
        except InvalidOperation:
            return False
        return rendered_ms == Decimal(delay_ms)
    return False


def read_owner(marker_path, run_id):
    marker = Path(marker_path)
    with marker.open(encoding="utf-8") as source:
        owner = json.load(source)
    if owner.get("runId") != run_id:
        return None
    device = owner.get("networkDevice", "")
    delay_ms = owner.get("delayMs")
    if DEVICE_PATTERN.fullmatch(device) is None or device == "lo":
        return None
    if not isinstance(delay_ms, int) or not 100 <= delay_ms <= 5000:
        return None
    target_kind = owner.get("targetKind")
    container_id = owner.get("containerId")
    if target_kind == "host":
        if container_id != "":
            return None
    elif target_kind == "container":
        if not isinstance(container_id, str) or CONTAINER_ID_PATTERN.fullmatch(container_id) is None:
            return None
    else:
        return None
    if not isinstance(owner.get("qdiscBefore"), list) or not all(
        isinstance(line, str) for line in owner["qdiscBefore"]
    ):
        return None
    applied = owner.get("applied")
    if not isinstance(applied, bool):
        return None
    if applied:
        if not isinstance(owner.get("qdiscApplied"), list) or not all(
            isinstance(line, str) for line in owner["qdiscApplied"]
        ):
            return None
    return marker, owner


def owner_matches_current(owner, actual):
    if any("netem" in line for line in actual):
        if owner.get("applied") is True:
            return actual == owner["qdiscApplied"]
        return owns_netem(actual, owner["delayMs"])
    return owner.get("applied") is True


def cleanup(marker_path, run_id, runner=subprocess.run):
    record = read_owner(marker_path, run_id)
    if record is None:
        return False
    marker, owner = record
    device = owner["networkDevice"]
    applied = owner.get("applied") is True
    expected = owner["qdiscBefore"]
    prefix = tc_prefix(owner, runner)
    actual = current_qdisc(prefix, device, runner)
    if any("netem" in line for line in actual) and not owner_matches_current(owner, actual):
        return False
    had_owned_netem = any("netem" in line for line in actual)
    if had_owned_netem:
        runner([*prefix, "qdisc", "delete", "dev", device, "root"], check=False)
        actual = current_qdisc(prefix, device, runner)

    if actual == expected and (applied or had_owned_netem):
        marker.unlink()
        return True
    return False


def main():
    if len(sys.argv) != 3:
        return 2
    try:
        return 0 if cleanup(sys.argv[1], sys.argv[2]) else 1
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
