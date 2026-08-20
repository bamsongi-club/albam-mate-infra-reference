#!/usr/bin/env python3
"""Public boundary checker for the published infrastructure reference snapshot.

Run from the repository root without arguments. The checker reads the tracked
file list from ``git ls-files`` rather than walking the working tree, so local
scratch directories such as ``.terraform/`` or ``.run/`` never affect the
result. Exit code 0 means the snapshot is publishable; any violation exits 1
and prints every finding.

Two rule families are kept apart on purpose. Path rules reject files that must
never exist in the published tree. Content rules reject text patterns inside
files that are allowed to exist. Mixing them fails the current clean snapshot,
because example files legitimately carry placeholder accounts and ARNs.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, NamedTuple


class Violation(NamedTuple):
    path: str
    rule: str
    detail: str


# Files whose own source text is the rule definition. Path rules still apply to
# them; content rules would match their own patterns. Gitleaks (a separate CI
# gate) still scans these files.
CONTENT_RULE_SELF_EXEMPT = frozenset(
    {
        "scripts/check-public-boundary.py",
        "scripts/test-public-boundary.py",
    }
)

# --- Rule family A: forbidden paths -----------------------------------------

FORBIDDEN_PATHS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("terraform-state", re.compile(r"(?:^|/)[^/]*\.tfstate(?:\.[^/]*)?$")),
    ("terraform-plan", re.compile(r"(?:^|/)[^/]*\.tfplan$")),
    ("terraform-vars", re.compile(r"(?:^|/)[^/]*\.tfvars(?:\.json)?$")),
    ("terraform-workdir", re.compile(r"(?:^|/)\.terraform/")),
    ("backend-config", re.compile(r"(?:^|/)backend\.hcl$")),
    ("runner-env", re.compile(r"(?:^|/)perf\.env$")),
    ("dotenv", re.compile(r"(?:^|/)\.env(?:\.[^/]*)?$")),
    ("run-workdir", re.compile(r"(?:^|/)\.run/")),
    ("key-material", re.compile(r"(?:^|/)[^/]*\.(?:pem|key|p12|pfx|jks|crt|cer|ppk)$")),
    ("log-output", re.compile(r"(?:^|/)[^/]*\.log$")),
    ("ansible-inventory", re.compile(r"(?:^|/)ansible/inventories/generated/[^/]+\.(?:ini|yml|yaml)$")),
    ("raw-evidence", re.compile(r"(?:^|/)(?:evidence|receipts|artifacts)/")),
)

# The four template files the repository ships. Only these exact paths are
# exempt from the path rules. A blanket ``*.example`` exemption would let
# ``evidence/raw.json.example`` or ``dump.tfstate.example`` through, so every
# other path ending in ``.example`` is checked twice: once as written, and once
# with the suffix stripped, so ``secrets/key.pem.example`` still fails.
ALLOWED_EXAMPLE_PATHS = frozenset(
    {
        "perf.env.example",
        "bootstrap/aws/terraform.tfvars.example",
        "stacks/aws/p1/terraform.tfvars.example",
        "stacks/aws/p1/backend.hcl.example",
    }
)
EXAMPLE_SUFFIX = ".example"

# --- Rule family B: forbidden content ---------------------------------------

ALLOWED_ACCOUNT_IDS = frozenset({"123456789012", "000000000000"})
ALLOWED_EMAIL_DOMAINS = frozenset({"example.com", "example.invalid", "example.org", "example.net"})

ACCOUNT_ID = re.compile(r"(?<![0-9A-Za-z])[0-9]{12}(?![0-9A-Za-z])")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
ACCESS_KEY = re.compile(r"(?<![0-9A-Za-z])(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ABIA|ACCA)[0-9A-Z]{16}(?![0-9A-Za-z])")
PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----")
JWT = re.compile(r"(?<![0-9A-Za-z])eyJ[0-9A-Za-z_-]{8,}\.[0-9A-Za-z_-]{8,}\.[0-9A-Za-z_-]{8,}")
USER_ABSOLUTE_PATH = re.compile(
    r"/home/[a-z][a-z0-9._-]*/"
    r"|/Users/[A-Za-z][A-Za-z0-9._-]*/"
    r"|[A-Za-z]:[\\/]Users[\\/]"
)
PRIVATE_REPO_URL = re.compile(r"github\.com[:/]bamsongi-club/albam-mate-infra(?!-reference)(?![0-9A-Za-z-])")


def tracked_files(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


def check_path(path: str) -> list[Violation]:
    if path in ALLOWED_EXAMPLE_PATHS:
        return []

    # A trailing ``.example`` must not hide what the file actually is.
    candidates = [path]
    if path.endswith(EXAMPLE_SUFFIX):
        candidates.append(path[: -len(EXAMPLE_SUFFIX)])

    return [
        Violation(path, rule, "forbidden path")
        for rule, pattern in FORBIDDEN_PATHS
        if any(pattern.search(candidate) for candidate in candidates)
    ]


def check_content(path: str, text: str) -> list[Violation]:
    if path in CONTENT_RULE_SELF_EXEMPT:
        return []

    found: list[Violation] = []
    for match in ACCESS_KEY.finditer(text):
        found.append(Violation(path, "aws-access-key", match.group(0)))
    if PRIVATE_KEY.search(text):
        found.append(Violation(path, "private-key", "PEM private key block"))
    for match in JWT.finditer(text):
        found.append(Violation(path, "token-signature", match.group(0)[:24] + "..."))
    for match in ACCOUNT_ID.finditer(text):
        if match.group(0) not in ALLOWED_ACCOUNT_IDS:
            found.append(Violation(path, "aws-account-id", match.group(0)))
    for match in EMAIL.finditer(text):
        if match.group(1).lower() not in ALLOWED_EMAIL_DOMAINS:
            found.append(Violation(path, "email-address", match.group(0)))
    for match in USER_ABSOLUTE_PATH.finditer(text):
        found.append(Violation(path, "user-absolute-path", match.group(0)))
    for match in PRIVATE_REPO_URL.finditer(text):
        found.append(Violation(path, "private-repository-url", match.group(0)))
    return found


def read_text(root: Path, path: str) -> str | None:
    try:
        return (root / path).read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def scan(root: Path, paths: Iterable[str]) -> list[Violation]:
    found: list[Violation] = []
    for path in paths:
        found.extend(check_path(path))
        text = read_text(root, path)
        if text is None:
            # Fail closed. A file the content rules cannot read is a file whose
            # contents were never checked, so it must not pass as publishable.
            # Every tracked file in this snapshot is UTF-8 text; if a binary is
            # ever needed, add its exact path to an explicit allowlist here.
            found.append(Violation(path, "unreadable-file", "UTF-8 텍스트로 읽을 수 없음"))
            continue
        found.extend(check_content(path, text))
    return found


def main() -> int:
    root = Path.cwd()
    violations = scan(root, tracked_files(root))
    if not violations:
        return 0
    for violation in violations:
        print(f"{violation.path}: {violation.rule}: {violation.detail}", file=sys.stderr)
    print(f"{len(violations)} public boundary violation(s).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
