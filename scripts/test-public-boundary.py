import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
SPEC = importlib.util.spec_from_file_location(
    "check_public_boundary", ROOT / "check-public-boundary.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def rules(violations) -> set:
    return {violation.rule for violation in violations}


class ForbiddenPathTest(unittest.TestCase):
    def test_terraform_state_and_plan_are_rejected(self) -> None:
        self.assertIn("terraform-state", rules(MODULE.check_path("stacks/aws/p1/terraform.tfstate")))
        self.assertIn("terraform-state", rules(MODULE.check_path("terraform.tfstate.backup")))
        self.assertIn("terraform-plan", rules(MODULE.check_path("stacks/aws/p1/p1.tfplan")))

    def test_real_configuration_files_are_rejected(self) -> None:
        self.assertIn("terraform-vars", rules(MODULE.check_path("stacks/aws/p1/terraform.tfvars")))
        self.assertIn("backend-config", rules(MODULE.check_path("stacks/aws/p1/backend.hcl")))
        self.assertIn("runner-env", rules(MODULE.check_path("perf.env")))

    def test_working_directories_and_key_material_are_rejected(self) -> None:
        self.assertIn("terraform-workdir", rules(MODULE.check_path("stacks/aws/p1/.terraform/modules.json")))
        self.assertIn("run-workdir", rules(MODULE.check_path(".run/p1/inventory.ini")))
        self.assertIn("key-material", rules(MODULE.check_path("secrets/operator.pem")))
        self.assertIn("log-output", rules(MODULE.check_path("run.log")))
        self.assertIn("raw-evidence", rules(MODULE.check_path("evidence/ops02/run.json")))
        self.assertIn(
            "ansible-inventory",
            rules(MODULE.check_path("ansible/inventories/generated/p1.ini")),
        )


class AllowlistedPathTest(unittest.TestCase):
    """Every entry here exists in the published snapshot and must stay."""

    def test_terraform_lock_files_are_not_a_terraform_workdir(self) -> None:
        self.assertEqual([], MODULE.check_path("bootstrap/aws/.terraform.lock.hcl"))
        self.assertEqual([], MODULE.check_path("stacks/aws/p1/.terraform.lock.hcl"))

    def test_example_templates_are_allowed(self) -> None:
        self.assertEqual([], MODULE.check_path("stacks/aws/p1/backend.hcl.example"))
        self.assertEqual([], MODULE.check_path("stacks/aws/p1/terraform.tfvars.example"))
        self.assertEqual([], MODULE.check_path("bootstrap/aws/terraform.tfvars.example"))
        self.assertEqual([], MODULE.check_path("perf.env.example"))

    def test_evidence_collectors_are_not_raw_evidence(self) -> None:
        self.assertEqual([], MODULE.check_path("scripts/collect-ops02-evidence.py"))
        self.assertEqual([], MODULE.check_path("scripts/collect-ops03-evidence.py"))

    def test_the_allowlist_holds_exactly_the_shipped_templates(self) -> None:
        self.assertEqual(
            {
                "perf.env.example",
                "bootstrap/aws/terraform.tfvars.example",
                "stacks/aws/p1/terraform.tfvars.example",
                "stacks/aws/p1/backend.hcl.example",
            },
            set(MODULE.ALLOWED_EXAMPLE_PATHS),
        )


class ExampleSuffixTest(unittest.TestCase):
    """A trailing ``.example`` must not turn a forbidden path into a passing one."""

    def test_state_and_evidence_cannot_hide_behind_the_suffix(self) -> None:
        self.assertIn("terraform-state", rules(MODULE.check_path("dump.tfstate.example")))
        self.assertIn("raw-evidence", rules(MODULE.check_path("evidence/raw.json.example")))
        self.assertIn("run-workdir", rules(MODULE.check_path(".run/results.json.example")))

    def test_key_material_cannot_hide_behind_the_suffix(self) -> None:
        self.assertIn("key-material", rules(MODULE.check_path("secrets/id_rsa.pem.example")))
        self.assertIn("key-material", rules(MODULE.check_path("tls/ca.crt.example")))

    def test_real_configuration_cannot_hide_behind_the_suffix(self) -> None:
        self.assertIn("terraform-vars", rules(MODULE.check_path("stacks/other/prod.tfvars.example")))
        self.assertIn("backend-config", rules(MODULE.check_path("stacks/other/backend.hcl.example")))
        self.assertIn("runner-env", rules(MODULE.check_path("other/perf.env.example")))


class UnreadableFileTest(unittest.TestCase):
    """A file the content rules cannot read must fail, never pass."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)

    def test_non_utf8_text_is_rejected_instead_of_skipped(self) -> None:
        (self.root / "leak.md").write_bytes(
            "aws_account_id = 481516234299\n".encode("utf-16")
        )
        self.assertEqual(["unreadable-file"], [v.rule for v in MODULE.scan(self.root, ["leak.md"])])

    def test_missing_file_is_rejected(self) -> None:
        self.assertEqual(["unreadable-file"], [v.rule for v in MODULE.scan(self.root, ["gone.md"])])

    def test_utf8_text_is_still_scanned_normally(self) -> None:
        (self.root / "fine.md").write_text("aws_account_id = 123456789012\n", encoding="utf-8")
        self.assertEqual([], MODULE.scan(self.root, ["fine.md"]))


class ForbiddenContentTest(unittest.TestCase):
    def test_non_placeholder_account_id_is_rejected(self) -> None:
        found = MODULE.check_content("docs/NOTE.md", "aws_account_id = \"481516234299\"")
        self.assertIn("aws-account-id", rules(found))

    def test_credentials_are_rejected(self) -> None:
        # 각 fixture는 조각을 이어 붙여 만든다. 파일 본문에 완성된 패턴을 남기면
        # Gitleaks 게이트가 이 테스트 파일 자체를 유출로 판정한다.
        self.assertIn(
            "aws-access-key",
            rules(MODULE.check_content("docs/NOTE.md", "AKIA" + "IOSFODNN7EXAMPLE")),
        )
        self.assertIn(
            "private-key",
            rules(MODULE.check_content("keys.txt", "-----BEGIN RSA PRIVATE " + "KEY-----")),
        )
        self.assertIn(
            "token-signature",
            rules(
                MODULE.check_content(
                    "docs/NOTE.md",
                    "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NSJ9"
                    + "." + "dBjftJeZ4CVPmB92K27uhbUJU1p1r",
                )
            ),
        )

    def test_user_absolute_paths_are_rejected(self) -> None:
        self.assertIn("user-absolute-path", rules(MODULE.check_content("run.sh", "cd /home/ubuntu/work")))
        self.assertIn("user-absolute-path", rules(MODULE.check_content("run.sh", "cd /Users/someone/work")))
        self.assertIn(
            "user-absolute-path",
            rules(MODULE.check_content("docs/NOTE.md", "C:" + chr(92) + "Users" + chr(92) + "someone")),
        )

    def test_private_repository_url_is_rejected(self) -> None:
        found = MODULE.check_content(
            "README.md", "https://github.com/bamsongi-club/albam-mate-infra.git"
        )
        self.assertIn("private-repository-url", rules(found))

    def test_email_outside_the_allowlist_is_rejected(self) -> None:
        found = MODULE.check_content("docs/NOTE.md", "ops@albam.example.co.kr")
        self.assertIn("email-address", rules(found))


class AllowlistedContentTest(unittest.TestCase):
    """Every string here exists in the published snapshot and must stay."""

    def test_placeholder_account_ids_are_allowed(self) -> None:
        text = "aws_account_id = \"123456789012\"\nfallback = \"000000000000\"\n"
        self.assertEqual([], MODULE.check_content("stacks/aws/p1/terraform.tfvars.example", text))

    def test_placeholder_account_arns_are_allowed(self) -> None:
        text = (
            "arn:aws:iam::123456789012:role/scheduler\n"
            "arn:aws:sns:ap-northeast-2:123456789012:ops\n"
            "arn:aws:sts::123456789012:assumed-role/operator/reference-operator\n"
        )
        self.assertEqual([], MODULE.check_content("scripts/test-ops-state.py", text))

    def test_reserved_example_domains_are_allowed(self) -> None:
        text = "private@example.com ops03-probe@example.invalid\n"
        self.assertEqual([], MODULE.check_content("scripts/test-ops-state.py", text))

    def test_run_directory_mentioned_in_a_body_is_allowed(self) -> None:
        text = "RUN_DIR=\".run/${STACK_ID}\"\n산출물은 `.run/` 아래에 남는다.\n"
        self.assertEqual([], MODULE.check_content("run.sh", text))

    def test_public_app_repository_url_is_allowed(self) -> None:
        text = "https://github.com/bamsongi-club/albam-mate.git\n"
        self.assertEqual([], MODULE.check_content("perf.env.example", text))

    def test_this_reference_repository_url_is_allowed(self) -> None:
        text = "https://github.com/bamsongi-club/albam-mate-infra-reference\n"
        self.assertEqual([], MODULE.check_content("README.md", text))


class TrackedSnapshotTest(unittest.TestCase):
    def test_the_tracked_snapshot_has_no_violation(self) -> None:
        try:
            paths = MODULE.tracked_files(REPO)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("git is unavailable or this is not a repository")
        self.assertEqual([], MODULE.scan(REPO, paths))


if __name__ == "__main__":
    unittest.main()
