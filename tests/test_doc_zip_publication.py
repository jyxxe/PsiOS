"""Exercise the v1 document ZIP writer and its final publication checks."""
from contextlib import redirect_stdout
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile


TOOL = Path(__file__).resolve().parents[1] / "docs/v1/tools/build_package.py"
spec = importlib.util.spec_from_file_location("psios_doc_packager", TOOL)
packager = importlib.util.module_from_spec(spec)
# These imports support other document-generation commands, which use jsonschema.
with patch.dict(sys.modules, validate_package=Mock()):
    spec.loader.exec_module(packager)


class DocZipPublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        source = self.root / "v1"
        (source / "tools").mkdir(parents=True)
        (source / "chapter.md").write_bytes(b"current chapter\n")
        # The full documentation contract validation has separate integration tests.
        (source / "tools/validate_package.py").write_text("pass\n", encoding="utf-8")
        (source / "validation-report.json").write_text(
            json.dumps({"scope": "DocumentationPackageStaticValidationOnly", "result": "Passed"}) + "\n",
            encoding="utf-8")
        redirect_root = patch.object(packager, "ROOT", source)
        redirect_root.start()
        self.addCleanup(redirect_root.stop)
        with redirect_stdout(io.StringIO()):
            packager.seal()

    def publish(self, target):
        output = io.StringIO()
        with redirect_stdout(output):
            packager.make_zip(target)
        return json.loads(output.getvalue())

    def old_zip(self, target):
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("old.md", b"old edition")
        return target.read_bytes()

    def check_failure(self, write, error, message):
        for existing in (False, True):
            with self.subTest(existing=existing):
                directory = self.root / ("update" if existing else "first")
                directory.mkdir()
                target = directory / "release.zip"
                if existing:
                    old = self.old_zip(target)
                with patch.object(zipfile.ZipFile, "writestr", write):
                    with self.assertRaisesRegex(error, message):
                        self.publish(target)
                self.assertEqual(list(directory.iterdir()), [target] if existing else [])
                if existing:
                    self.assertEqual(target.read_bytes(), old)
                    with zipfile.ZipFile(target) as archive:
                        self.assertEqual(archive.read("old.md"), b"old edition")

    def test_write_failure_leaves_only_the_previous_release(self):
        writestr = zipfile.ZipFile.writestr

        def write(archive, *args, **kwargs):
            writestr(archive, *args, **kwargs)
            raise OSError(errno.ENOSPC, "injected write failure")

        self.check_failure(write, OSError, "injected write failure")

    def test_failed_crc_check_leaves_only_the_previous_release(self):
        writestr = zipfile.ZipFile.writestr

        def write(archive, *args, **kwargs):
            writestr(archive, *args, **kwargs)
            # Store an incorrect CRC in the central directory, then let testzip read it.
            archive.infolist()[-1].CRC ^= 1

        self.check_failure(write, SystemExit, "ZIP CRC failure")

    def test_readers_see_previous_release_until_new_zip_is_checked(self):
        target = self.root / "release.zip"
        self.old_zip(target)
        writestr = zipfile.ZipFile.writestr
        testzip = zipfile.ZipFile.testzip
        observations = []

        def observe(phase):
            with zipfile.ZipFile(target) as reader:
                self.assertEqual(reader.read("old.md"), b"old edition")
            observations.append(phase)

        def write(archive, *args, **kwargs):
            writestr(archive, *args, **kwargs)
            if not observations:
                observe("writing")

        def check_crc(archive):
            result = testzip(archive)
            observe("checked")
            return result

        with zipfile.ZipFile(target) as earlier_reader:
            with patch.object(zipfile.ZipFile, "writestr", write), patch.object(zipfile.ZipFile, "testzip", check_crc):
                self.publish(target)
            self.assertEqual(observations, ["writing", "checked"])
            self.assertEqual(earlier_reader.read("old.md"), b"old edition")
        with zipfile.ZipFile(target) as new_reader:
            self.assertNotIn("old.md", new_reader.namelist())
            self.assertEqual(new_reader.read("PsiOS-v1/chapter.md"), b"current chapter\n")

    def test_rebuild_replaces_contents_and_preserves_archive_format(self):
        directory = self.root / "output"
        target = directory / "release.zip"
        mask = os.umask(0o027)
        try:
            report = self.publish(target)
        finally:
            os.umask(mask)
        first = target.read_bytes()
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual(report, {
            "zip": str(target), "bytes": len(first), "entries": 4,
            "sha256": hashlib.sha256(first).hexdigest(), "crc": "Passed",
        })
        with zipfile.ZipFile(target) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist(), [
                "PsiOS-v1/MANIFEST.sha256", "PsiOS-v1/chapter.md",
                "PsiOS-v1/tools/validate_package.py", "PsiOS-v1/validation-report.json",
            ])
            self.assertEqual(archive.read("PsiOS-v1/chapter.md"), b"current chapter\n")
            for info in archive.infolist():
                self.assertEqual(info.date_time, (2026, 11, 22, 0, 0, 0))
                self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)
                self.assertEqual(info.external_attr >> 16, 0o100644)
        self.old_zip(target)
        target.chmod(0o660)
        self.assertEqual(self.publish(target), report)
        self.assertEqual(target.read_bytes(), first)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o660)
        self.assertEqual(list(directory.iterdir()), [target])

    @unittest.skipIf(os.geteuid() == 0, "read-only output refusal requires an unprivileged caller")
    def test_read_only_previous_release_remains_untouched(self):
        directory = self.root / "output"
        directory.mkdir()
        target = directory / "release.zip"
        old = self.old_zip(target)
        target.chmod(0o444)
        with self.assertRaises(PermissionError):
            self.publish(target)
        self.assertEqual(target.read_bytes(), old)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o444)
        self.assertEqual(list(directory.iterdir()), [target])


if __name__ == "__main__":
    unittest.main()
