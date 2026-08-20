#!/usr/bin/env python3
"""Internal Markdown link checker for the published reference snapshot.

Run from the repository root without arguments. Only links that point inside the
repository are checked: relative paths and same-document anchors. External URLs
and mail links are left alone because resolving them would need network access
that the validation gates deliberately do not have.

Exit code 0 means every internal link resolves. Any broken link exits 1.
"""

from __future__ import annotations

import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Iterable, NamedTuple


class BrokenLink(NamedTuple):
    source: str
    target: str
    reason: str


INLINE_LINK = re.compile(r"\[[^\]]*\]\(([^()\s]+)(?:\s+\"[^\"]*\")?\)")
ATX_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(?:```|~~~)")
EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)")


def tracked_markdown(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "*.md"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


def slug(heading: str) -> str:
    """Approximate the GitHub heading anchor rule."""
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^\]]*)\]\([^()]*\)", r"\1", text)
    text = re.sub(r"[*_~]", "", text)
    text = unicodedata.normalize("NFC", text).strip().lower()
    kept = [
        character
        for character in text
        if character.isalnum() or character in {" ", "-", "_"}
    ]
    return "".join(kept).replace(" ", "-")


def headings(text: str) -> set[str]:
    found: set[str] = set()
    in_fence = False
    for line in text.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = ATX_HEADING.match(line)
        if match:
            found.add(slug(match.group(2)))
    return found


def links(text: str) -> list[str]:
    found: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        found.extend(INLINE_LINK.findall(line))
    return found


def check_file(root: Path, source: str) -> list[BrokenLink]:
    text = (root / source).read_text(encoding="utf-8")
    own_anchors = headings(text)
    broken: list[BrokenLink] = []

    for target in links(text):
        if EXTERNAL.match(target):
            continue

        path_part, _, anchor = target.partition("#")

        if not path_part:
            if anchor and anchor not in own_anchors:
                broken.append(BrokenLink(source, target, "anchor not found"))
            continue

        resolved = (root / source).parent / path_part
        if not resolved.exists():
            broken.append(BrokenLink(source, target, "file not found"))
            continue

        if anchor and resolved.suffix == ".md":
            other = resolved.read_text(encoding="utf-8")
            if anchor not in headings(other):
                broken.append(BrokenLink(source, target, "anchor not found"))

    return broken


def scan(root: Path, sources: Iterable[str]) -> list[BrokenLink]:
    broken: list[BrokenLink] = []
    for source in sources:
        broken.extend(check_file(root, source))
    return broken


def main() -> int:
    root = Path.cwd()
    broken = scan(root, tracked_markdown(root))
    if not broken:
        return 0
    for link in broken:
        print(f"{link.source}: {link.target}: {link.reason}", file=sys.stderr)
    print(f"{len(broken)} broken internal link(s).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
