"""Check that rebuilding legacy tables never overwrites the sealed machine register."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


DOCS = Path(__file__).resolve().parents[1] / "docs/v1"
RELEASES = Path(__file__).resolve().parents[1] / "docs/releases"
TOOL = "migration/rebuild_legacy_registry.py"
REQUIREMENTS = "migration/legacy-requirements.md"
TESTS = "migration/legacy-tests.md"
REGISTER = "registries/legacy-requirements.json"

spec = importlib.util.spec_from_file_location("psios_docs_release", RELEASES / "restore_v1.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class LegacyRegistryRebuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.package = Path(temp.name) / "PsiOS-v1"
        (self.package / "migration").mkdir(parents=True)
        (self.package / "registries").mkdir()
        shutil.copytree(DOCS / "sources", self.package / "sources")
        shutil.copytree(DOCS / "docs", self.package / "docs")
        for chapter in DOCS.glob("*.md"):
            shutil.copyfile(chapter, self.package / chapter.name)
        shutil.copyfile(DOCS / TOOL, self.package / TOOL)

    def run_tool(self, *arguments):
        return subprocess.run([sys.executable, "-B", self.package / TOOL, *arguments],
                              cwd=self.package, capture_output=True, text=True, timeout=120)

    def snapshot(self, *names):
        return {name: (self.package / name).read_bytes() for name in names}

    def test_default_run_is_a_read_only_dry_run(self):
        before = sorted(path.relative_to(self.package) for path in self.package.rglob("*"))
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dry run", result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["requirements_mapped"], summary["unique_requirement_ids"])
        after = sorted(path.relative_to(self.package) for path in self.package.rglob("*"))
        self.assertEqual(before, after)
        self.assertFalse((self.package / REQUIREMENTS).exists())
        self.assertFalse((self.package / REGISTER).exists())

    def test_write_updates_only_the_tables_and_keeps_the_sealed_register(self):
        sealed = b"sealed release register\n"
        (self.package / REGISTER).write_bytes(sealed)
        result = self.run_tool("--write")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.package / REQUIREMENTS).read_text(encoding="utf-8").startswith("# 旧规范逐项迁移表"))
        self.assertTrue((self.package / TESTS).read_text(encoding="utf-8").startswith("# 旧验收逐项保留与迁移"))
        self.assertEqual((self.package / REGISTER).read_bytes(), sealed)

    def test_json_output_is_explicit_and_deterministic(self):
        sealed = b"sealed release register\n"
        (self.package / REGISTER).write_bytes(sealed)
        first = self.run_tool("--write", "--json", "first.json")
        self.assertEqual(first.returncode, 0, first.stderr)
        first_files = self.snapshot(REQUIREMENTS, TESTS, "first.json")
        second = self.run_tool("--write", "--json", "second.json")
        self.assertEqual(second.returncode, 0, second.stderr)
        second_files = self.snapshot(REQUIREMENTS, TESTS, "second.json")
        self.assertEqual(first_files[REQUIREMENTS], second_files[REQUIREMENTS])
        self.assertEqual(first_files[TESTS], second_files[TESTS])
        self.assertEqual(first_files["first.json"], second_files["second.json"])
        register = json.loads(first_files["first.json"])
        self.assertEqual(register["schema_version"], "1.0.0")
        self.assertEqual(register["summary"]["unique_requirement_ids"],
                         json.loads(second.stdout)["unique_requirement_ids"])
        self.assertEqual((self.package / REGISTER).read_bytes(), sealed)

    def test_check_reports_one_byte_drift(self):
        self.assertEqual(self.run_tool("--write").returncode, 0)
        clean = self.run_tool("--check")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("match", clean.stdout)
        table = self.package / REQUIREMENTS
        table.write_bytes(table.read_bytes() + b"\n")
        drifted = self.run_tool("--check")
        self.assertNotEqual(drifted.returncode, 0)
        self.assertIn(REQUIREMENTS, drifted.stderr)

    def test_check_detects_machine_register_quote_drift(self):
        self.assertEqual(self.run_tool("--write", "--json", "imported.json").returncode, 0)
        shutil.copyfile(self.package / "imported.json", self.package / REGISTER)
        clean = self.run_tool("--check")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        register = json.loads((self.package / REGISTER).read_text(encoding="utf-8"))
        changed = register["requirements"][0]
        changed["canonical_source"]["original_text"] += "（工作树手改）"
        (self.package / REGISTER).write_text(json.dumps(register, ensure_ascii=False), encoding="utf-8")
        drifted = self.run_tool("--check")
        self.assertNotEqual(drifted.returncode, 0)
        self.assertIn(changed["legacy_id"], drifted.stderr)

    def test_json_refuses_the_sealed_register_path(self):
        sealed = b"sealed release register\n"
        (self.package / REGISTER).write_bytes(sealed)
        alias = self.package / "alias.json"
        alias.symlink_to(self.package / REGISTER)
        for target in (REGISTER, str(self.package / REGISTER), "alias.json"):
            with self.subTest(target=target):
                result = self.run_tool("--write", "--json", target)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn("sealed legacy registry", result.stderr)
                self.assertEqual((self.package / REGISTER).read_bytes(), sealed)
                self.assertFalse((self.package / REQUIREMENTS).exists())
                self.assertFalse((self.package / TESTS).exists())

    def test_check_accepts_the_sealed_release_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for part in RELEASES.glob("*.part*"):
                shutil.copyfile(part, root / part.name)
            archive = release.rebuild(root)
            with zipfile.ZipFile(archive) as sealed:
                sealed.extractall(root)
            package = root / "PsiOS-v1"
            shutil.copyfile(DOCS / TOOL, package / TOOL)
            result = subprocess.run([sys.executable, "-B", package / TOOL, "--check"],
                                    cwd=package, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("match", result.stdout)


if __name__ == "__main__":
    unittest.main()