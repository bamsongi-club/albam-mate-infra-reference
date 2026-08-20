#!/usr/bin/env python3
"""Refresh only the completed ROOM run manifest's normalized summary digest."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path


SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def fail(message: str) -> None:
    raise SystemExit(message)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--fixture-id", required=True)
    args = parser.parse_args()

    if not SAFE_ID.fullmatch(args.run_id) or not SAFE_ID.fullmatch(args.fixture_id):
        fail("ROOM run/fixture ID is invalid.")

    bundle = Path(args.bundle).resolve(strict=True)
    manifest_path = bundle / "run-manifest.json"
    summary_path = bundle / "k6-summary.json"
    if (not bundle.is_dir()
            or manifest_path.is_symlink()
            or summary_path.is_symlink()
            or not manifest_path.is_file()
            or not summary_path.is_file()):
        fail("ROOM run manifest or summary is missing.")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (manifest.get("schemaVersion") != 2
            or manifest.get("runId") != args.run_id
            or manifest.get("fixtureId") != args.fixture_id
            or manifest.get("runState") != "COMPLETED"
            or manifest.get("completed") is not True
            or manifest.get("summaryFile") != "k6-summary.json"
            or not SHA256.fullmatch(str(manifest.get("fixtureSha256", "")))):
        fail("ROOM run manifest is not a completed matching run.")

    # Parsing before hashing prevents a transport/truncation artifact from being blessed.
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if not isinstance(summary, dict) or not isinstance(summary.get("metrics"), dict):
        fail("ROOM k6 summary is invalid.")
    manifest["summarySha256"] = sha256(summary_path)

    descriptor, temporary = tempfile.mkstemp(prefix="run-manifest-", suffix=".json", dir=bundle)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            json.dump(manifest, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary, manifest_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


if __name__ == "__main__":
    main()
