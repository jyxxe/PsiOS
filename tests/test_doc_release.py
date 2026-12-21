"""Check both the immutable original documentation and an amended live specification."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from unittest.mock import patch


RELEASES = Path(__file__).resolve().parents[1] / "docs/releases"
TOOLS = Path(__file__).resolve().parents[1] / "docs/v1/tools"
spec = importlib.util.spec_from_file_location("psios_docs_release", RELEASES / "restore_v1.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class DocumentationReleaseTests(unittest.TestCase):
    def test_cli_reports_missing_or_corrupt_volume_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "restore_v1.py"
            shutil.copyfile(RELEASES / script.name, script)
            part = root / f"{release.ARCHIVE}.part01"
            for corrupt, reason in ((False, "cannot read volume"), (True, "SHA-256 mismatch")):
                with self.subTest(corrupt=corrupt):
                    if corrupt:
                        part.write_bytes(b"corrupt volume")
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(script), "--verify-current"],
                        capture_output=True, text=True, timeout=10, env={**os.environ, "TMPDIR": tmp},
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(str(part), result.stderr)
                    self.assertIn(reason, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertFalse(list(root.glob("psios-v1-*.zip")))

    def test_cli_reports_immediate_stdout_failure_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "restore_v1.py"
            shutil.copyfile(RELEASES / script.name, script)
            for part in RELEASES.glob("*.part*"):
                shutil.copyfile(part, root / part.name)
            temp_dir = root / "tmp"
            temp_dir.mkdir()
            read, write = os.pipe()
            os.close(read)
            try:
                result = subprocess.run(
                    [sys.executable, "-u", "-B", str(script), "--verify-current"],
                    stdout=write, stderr=subprocess.PIPE, timeout=30,
                    env={**os.environ, "TMPDIR": str(temp_dir)},
                )
            finally:
                os.close(write)
            lines = result.stderr.decode().splitlines()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"^cannot write result to stdout: .+ \(os error \d+\)$")
            self.assertFalse(list(temp_dir.iterdir()))

    def test_current_manifest_must_cover_each_restored_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tree = root / "docs"
            tree.mkdir()
            archive = root / "delivery.zip"
            name = "oversized.json"
            payload = b"{}\n"
            chapter = b"# Chapter\n"
            chapter_row = f"{release.digest(chapter)}  chapter.md\n"
            restored_row = f"{release.digest(payload)}  {name}\n"
            (tree / "chapter.md").write_bytes(chapter)
            manifest = tree / "MANIFEST.sha256"
            manifest.write_text(chapter_row, encoding="utf-8")
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr(f"PsiOS-v1/{name}", payload)
                output.writestr("PsiOS-v1/MANIFEST.sha256", restored_row)
            with mock.patch.object(release, "RESTORED", {name: release.digest(payload)}):
                with self.assertRaisesRegex(RuntimeError, "Current manifest is missing restored files: oversized"):
                    release.restore_from_zip(archive, tree, False, True)
                self.assertEqual((tree / name).read_bytes(), payload)
                manifest.write_text(chapter_row + restored_row, encoding="utf-8")
                self.assertEqual(release.restore_from_zip(archive, tree, False, True), 0)

    def test_original_archive_amended_tree_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            temp_dir = root / "tmp"
            temp_dir.mkdir()
            releases = root / "releases"
            releases.mkdir()
            script = releases / "restore_v1.py"
            shutil.copyfile(RELEASES / script.name, script)
            for part in RELEASES.glob("*.part*"):
                shutil.copyfile(part, releases / part.name)
            archive = release.rebuild(releases, temp_dir=releases).rename(root / release.ARCHIVE)
            with zipfile.ZipFile(archive) as original:
                original.extractall(root)
            tree = (root / "PsiOS-v1").rename(root / "v1")
            for name in release.RESTORED:
                (tree / name).unlink()
            self.assertEqual(release.restore_from_zip(archive, tree, True, True), 2)
            chapter = tree / "CHANGELOG.md"
            old = release.digest(chapter.read_bytes())
            amended = chapter.read_bytes() + b"\nRevision in the current checkout\n"
            chapter.write_bytes(amended)
            new = release.digest(chapter.read_bytes())
            manifest = tree / "MANIFEST.sha256"
            manifest.write_text(manifest.read_text().replace(old + "  CHANGELOG.md", new + "  CHANGELOG.md"))
            self.assertEqual(release.restore_from_zip(archive, tree, False, True), 0)
            with self.assertRaisesRegex(RuntimeError, "modified: CHANGELOG.md"):
                release.restore_from_zip(archive, tree, True)
            command = [sys.executable, "-I", "-B", str(script)]
            original_check = subprocess.run(
                command + ["--verify-all"], capture_output=True, text=True, timeout=30,
                env={**os.environ, "TMPDIR": str(temp_dir)})
            self.assertEqual(original_check.returncode, 1, original_check.stderr)
            self.assertEqual(len(original_check.stderr.splitlines()), 1, original_check.stderr)
            self.assertTrue(original_check.stderr.startswith("restore_v1.py:"), original_check.stderr)
            self.assertIn("modified: CHANGELOG.md", original_check.stderr)
            self.assertEqual(chapter.read_bytes(), amended)
            self.assertFalse(list(releases.glob("psios-v1-*.zip")))
            current_check = subprocess.run(
                command + ["--verify-current"], capture_output=True, text=True, timeout=30,
                env={**os.environ, "TMPDIR": str(temp_dir)})
            self.assertEqual(current_check.returncode, 0, current_check.stderr)
            self.assertIn("current working-tree entries", current_check.stdout)
            self.assertFalse(list(temp_dir.iterdir()))
            chapter.write_bytes(b"damaged")
            with self.assertRaisesRegex(RuntimeError, "modified: CHANGELOG.md"):
                release.restore_from_zip(archive, tree, False, True)
            oversized = tree / next(iter(release.RESTORED))
            oversized.write_bytes(b"operator changes")
            with self.assertRaisesRegex(RuntimeError, "Refusing to overwrite"):
                release.restore_from_zip(archive, tree, False, True)
            self.assertEqual(oversized.read_bytes(), b"operator changes")
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), release.SHA256)

    def test_verify_current_with_read_only_parts_then_publish_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = root / "releases"
            parts.mkdir()
            for part in RELEASES.glob("*.part*"):
                shutil.copyfile(part, parts / part.name)
            shutil.copytree(RELEASES.parent / "v1", root / "v1")

            def verify(*extra):
                argv = ["restore_v1.py", "--verify-current", *extra]
                with patch.object(release, "__file__", parts / argv[0]), patch.object(sys, "argv", argv):
                    with patch.object(release, "restore_from_zip", wraps=release.restore_from_zip) as restore:
                        release.main()
                staged = restore.call_args.args[0]
                self.assertFalse(staged.exists())
                return staged.parent

            verify()
            before = set(parts.iterdir())
            parts.chmod(0o555)
            try:
                # Also check placement when the test runner can write through mode 0555.
                self.assertNotEqual(verify(), parts)
            finally:
                parts.chmod(0o755)
            self.assertEqual(set(parts.iterdir()), before)

            output = parts / release.ARCHIVE
            self.assertEqual(verify("--write-zip"), parts)
            self.assertEqual(release.file_digest(output), release.SHA256)
            output.write_bytes(b"existing output")
            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                with self.assertRaises(SystemExit) as refused:
                    verify("--write-zip")
            self.assertEqual(refused.exception.code, 1)
            lines = stderr.getvalue().splitlines()
            self.assertEqual(len(lines), 1, lines)
            self.assertTrue(lines[0].startswith("restore_v1.py:"), lines)
            self.assertIn("refusing to overwrite", lines[0])
            self.assertEqual(output.read_bytes(), b"existing output")
            self.assertEqual(set(parts.iterdir()), before | {output})

    def test_reject_malformed_and_indirect_manifest_entries(self):
        digest = "a" * 64
        for manifest in ["", "invalid", digest + "  ../other", digest + "  C:/outside", digest + "  /root", digest + "  a/../b",
                         digest + "  a\\b", (digest + "  entry\n") * 2]:
            with self.subTest(manifest=manifest), self.assertRaises(RuntimeError):
                release.manifest_entries(manifest)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            docs = base / "docs"
            docs.mkdir()
            other = base / "other"
            other.write_bytes(b"outside the tree")
            (docs / "chapter").symlink_to(other)
            with self.assertRaisesRegex(RuntimeError, "indirect"):
                release.verify_tree(docs, {"chapter": release.digest(other.read_bytes())})

    def test_contract_builder_handles_help_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = root / "tools" / "build_contracts.py"
            tool.parent.mkdir()
            shutil.copyfile(TOOLS / "build_contracts.py", tool)
            for options, code in ((["-h"], 0), (["--help"], 0), (["--unknown"], 2)):
                with self.subTest(options=options):
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(tool), *options],
                        cwd=root, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertIn("usage: build_contracts.py",
                                  result.stdout if code == 0 else result.stderr)
                    self.assertFalse((root / "schemas").exists())
                    self.assertFalse((root / "examples").exists())

    def test_contract_builder_without_options_still_generates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = root / "tools" / "build_contracts.py"
            tool.parent.mkdir()
            shutil.copyfile(TOOLS / "build_contracts.py", tool)
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(tool)],
                cwd=root, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "schemas": 33, "positive_examples": 35,
                "negative_examples": 35, "digest_vectors": 5,
            })
            self.assertTrue((root / "schemas" / "catalog.json").is_file())
            self.assertTrue((root / "examples" / "manifest.json").is_file())

    def test_contract_builder_options_preserve_existing_fixture_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = root / "tools" / "build_contracts.py"
            tool.parent.mkdir()
            shutil.copyfile(TOOLS / "build_contracts.py", tool)
            schema = root / "schemas" / "catalog.json"
            schema.parent.mkdir()
            schema.write_text('{"existing": "schema"}\n', encoding="utf-8")
            example = root / "examples" / "manifest.json"
            example.parent.mkdir()
            example.write_text('{"existing": "example"}\n', encoding="utf-8")
            expected = {"schemas/catalog.json": schema.read_bytes(),
                        "examples/manifest.json": example.read_bytes()}
            for options in (["-h"], ["--help"], ["--unknown"]):
                with self.subTest(options=options):
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(tool), *options],
                        cwd=root, capture_output=True, text=True, timeout=30,
                    )
                    self.assertIn(result.returncode, (0, 2), result.stderr)
                    files = {
                        path.relative_to(root).as_posix(): path.read_bytes()
                        for path in root.rglob("*") if path.is_file()
                        and path != tool
                    }
                    self.assertEqual(files, expected)

    def test_contract_builder_help_stdout_failure_keeps_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = root / "tools" / "build_contracts.py"
            tool.parent.mkdir()
            shutil.copyfile(TOOLS / "build_contracts.py", tool)
            for options in (["-h"], ["--help"]):
                with self.subTest(options=options):
                    read, write = os.pipe()
                    os.close(read)
                    try:
                        result = subprocess.run(
                            [sys.executable, "-I", "-B", str(tool), *options],
                            cwd=root, stdout=write, stderr=subprocess.PIPE, timeout=30,
                        )
                    finally:
                        os.close(write)
                    lines = result.stderr.decode().splitlines()
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(len(lines), 1, lines)
                    self.assertRegex(lines[0], r"^cannot write result to stdout: .+ \(os error \d+\)$")
                    self.assertNotIn("Traceback", result.stderr.decode())
                    self.assertFalse((root / "schemas").exists())
                    self.assertFalse((root / "examples").exists())

    def test_contract_builder_file_error_is_not_reported_as_stdout_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = root / "tools" / "build_contracts.py"
            tool.parent.mkdir()
            shutil.copyfile(TOOLS / "build_contracts.py", tool)
            (root / "schemas").write_text("not a directory", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(tool)],
                cwd=root, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("cannot write result to stdout", result.stderr)
            self.assertIn("schemas", result.stderr)
            self.assertEqual((root / "schemas").read_text(encoding="utf-8"), "not a directory")
