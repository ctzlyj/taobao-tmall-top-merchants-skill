import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from package_skill import collect_files, find_personal_paths, validate_package


class Phase0HardeningTests(unittest.TestCase):
    def test_crosscheck_trademarks_requires_explicit_allow_paid_api_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "crosscheck_trademarks.py"), "--job-dir", directory],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("--allow-paid-api", completed.stdout + completed.stderr)

    def test_agents_md_exists_and_repo_package_remains_clean(self):
        agents_md = ROOT / "AGENTS.md"
        self.assertTrue(agents_md.is_file(), "Root AGENTS.md must exist for session handoff")
        content = agents_md.read_text(encoding="utf-8")
        self.assertIn("webcli_runtime.py", content)
        self.assertIn("cache_db.py", content)
        files = collect_files(ROOT)
        self.assertEqual(find_personal_paths(files, ROOT), [])
        self.assertEqual(validate_package(files, ROOT), [])

    def test_local_belt_discovery_has_no_hardcoded_machine_paths(self):
        source = (ROOT / "scripts" / "local_belt_discovery.py").read_text(encoding="utf-8")
        self.assertNotIn("D:/CodexTools", source)
        self.assertNotIn("C:/Program Files/nodejs", source)

    def test_reference_doc_drifts_are_reconciled(self):
        hunt = (ROOT / "references" / "public-phone-hunt.md").read_text(encoding="utf-8")
        self.assertNotIn('标注"邮箱还原+前缀一致"', hunt)

        workflow = (ROOT / "references" / "workflow.md").read_text(encoding="utf-8")
        self.assertIn("仅付费API模式", workflow)

        maintenance = (ROOT / "references" / "maintenance.md").read_text(encoding="utf-8")
        self.assertIn("10749", maintenance)
        self.assertIn("package_skill.py", maintenance)


if __name__ == "__main__":
    unittest.main()
