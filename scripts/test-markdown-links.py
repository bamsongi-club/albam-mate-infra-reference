import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
SPEC = importlib.util.spec_from_file_location(
    "check_markdown_links", ROOT / "check-markdown-links.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class SlugTest(unittest.TestCase):
    def test_korean_heading_keeps_its_characters(self) -> None:
        self.assertEqual("증거-상태", MODULE.slug("증거 상태"))

    def test_markup_is_stripped_before_slugging(self) -> None:
        self.assertEqual("runsh-진입점", MODULE.slug("`run.sh` 진입점"))
        self.assertEqual("설계-판단", MODULE.slug("**설계 판단**"))

    def test_link_text_replaces_the_link(self) -> None:
        self.assertEqual("문서-지도", MODULE.slug("[문서 지도](docs/INDEX.md)"))


class ExtractionTest(unittest.TestCase):
    def test_fenced_blocks_are_ignored(self) -> None:
        text = "[real](a.md)\n\n```\n[fake](nope.md)\n```\n\n## 제목\n"
        self.assertEqual(["a.md"], MODULE.links(text))
        self.assertEqual({"제목"}, MODULE.headings(text))

    def test_external_links_are_left_alone(self) -> None:
        self.assertTrue(MODULE.EXTERNAL.match("https://example.com"))
        self.assertTrue(MODULE.EXTERNAL.match("mailto:private@example.com"))
        self.assertFalse(MODULE.EXTERNAL.match("docs/ARCHITECTURE.md"))


class BrokenLinkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)

    def write(self, name: str, text: str) -> str:
        (self.root / name).write_text(text, encoding="utf-8")
        return name

    def test_missing_file_is_reported(self) -> None:
        source = self.write("a.md", "[없는 문서](missing.md)\n")
        broken = MODULE.check_file(self.root, source)
        self.assertEqual(["file not found"], [link.reason for link in broken])

    def test_missing_anchor_in_the_same_file_is_reported(self) -> None:
        source = self.write("b.md", "## 있는 제목\n\n[없는 앵커](#없는-제목)\n")
        broken = MODULE.check_file(self.root, source)
        self.assertEqual(["anchor not found"], [link.reason for link in broken])

    def test_missing_anchor_in_another_file_is_reported(self) -> None:
        self.write("target.md", "## 대상 제목\n")
        source = self.write("d.md", "[다른 앵커](target.md#없는-제목)\n")
        broken = MODULE.check_file(self.root, source)
        self.assertEqual(["anchor not found"], [link.reason for link in broken])

    def test_existing_file_and_anchor_pass(self) -> None:
        self.write("target.md", "## 대상 제목\n")
        source = self.write(
            "c.md",
            "[대상](target.md#대상-제목)\n\n## 자기 제목\n\n[자기](#자기-제목)\n",
        )
        self.assertEqual([], MODULE.check_file(self.root, source))


class TrackedMarkdownTest(unittest.TestCase):
    def test_every_tracked_document_resolves(self) -> None:
        try:
            sources = MODULE.tracked_markdown(REPO)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("git is unavailable or this is not a repository")
        self.assertEqual([], MODULE.scan(REPO, sources))


if __name__ == "__main__":
    unittest.main()
