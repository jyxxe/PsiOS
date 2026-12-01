"""Exercise the seal and ZIP commands independently of the document content checks."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


BUILDER = Path(__file__).resolve().parents[1] / "docs/v1/tools/build_package.py"


class DocumentArchiveMembers(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.package = Path(temp.name) / "docs"
        tools = self.package / "tools"
        tools.mkdir(parents=True)
        self.builder = tools / BUILDER.name
        shutil.copyfile(BUILDER, self.builder)
        # The tiny fixture has no schemas or historical delivery to validate.
        (tools / "validate_package.py").write_text("requirements = strict_load = None\n")
        self.manifest = self.package / "MANIFEST.sha256"
        self.archive = Path(temp.name) / "delivery.zip"

    def run_tool(self, *arguments):
        return subprocess.run([sys.executable, "-B", self.builder, *arguments],
                              capture_output=True, text=True, timeout=15)

    def test_seal_and_zip_cannot_be_requested_together(self):
        self.manifest.write_bytes(b"existing seal")
        self.archive.write_bytes(b"previous delivery")
        result = self.run_tool("--seal", "--zip", self.archive)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--seal", result.stderr)
        self.assertIn("--zip", result.stderr)
        self.assertEqual(self.manifest.read_bytes(), b"existing seal")
        self.assertEqual(self.archive.read_bytes(), b"previous delivery")

    def test_zip_requires_a_seal_and_preserves_existing_output(self):
        self.archive.write_bytes(b"previous delivery")
        result = self.run_tool("--zip", self.archive)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--seal", result.stderr)
        self.assertEqual(self.archive.read_bytes(), b"previous delivery")

    def test_added_member_requires_resealing_before_publication(self):
        self.run_tool("--seal").check_returncode()
        name = "release notes.txt"
        (self.package / name).write_text("Maintenance update\n")
        self.archive.write_bytes(b"previous delivery")
        result = self.run_tool("--zip", self.archive)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(name, result.stderr)
        self.assertIn("--seal", result.stderr)
        self.assertEqual(self.archive.read_bytes(), b"previous delivery")

        nested = self.package / "appendix/MANIFEST.sha256"
        nested.parent.mkdir()
        nested.write_text("Appendix checksums\n")
        cache = self.package / "__pycache__"
        cache.mkdir()
        (cache / "cached.pyc").write_bytes(b"cache")
        self.run_tool("--seal").check_returncode()
        self.run_tool("--zip", self.archive).check_returncode()
        with zipfile.ZipFile(self.archive) as archive:
            records = archive.read("PsiOS-v1/MANIFEST.sha256").decode().splitlines()
            sealed = {path: digest for digest, path in (row.split("  ", 1) for row in records)}
            self.assertIn(name, sealed)
            self.assertIn("appendix/MANIFEST.sha256", sealed)
            self.assertNotIn("__pycache__/cached.pyc", sealed)
            self.assertCountEqual(archive.namelist(),
                                  ["PsiOS-v1/" + path for path in [*sealed, "MANIFEST.sha256"]])
            for path, expected in sealed.items():
                self.assertEqual(hashlib.sha256(archive.read("PsiOS-v1/" + path)).hexdigest(), expected)

    def test_duplicate_manifest_entry_is_reported_before_creating_output(self):
        self.run_tool("--seal").check_returncode()
        rows = self.manifest.read_text().splitlines()
        self.manifest.write_text("\n".join([*rows, rows[0]]) + "\n")
        result = self.run_tool("--zip", self.archive)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(rows[0].split("  ", 1)[1], result.stderr)
        self.assertFalse(self.archive.exists())
