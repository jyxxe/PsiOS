"""Check both the immutable original documentation and an amended live specification."""
import hashlib
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch


RELEASES = Path(__file__).resolve().parents[1] / "docs/releases"
spec = importlib.util.spec_from_file_location("psios_docs_release", RELEASES / "restore_v1.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class DocumentationReleaseTests(unittest.TestCase):
    def test_original_archive_amended_tree_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for part in RELEASES.glob("*.part*"):
                shutil.copyfile(part, root / part.name)
            archive = release.rebuild(root, temp_dir=root)
            with zipfile.ZipFile(archive) as original:
                original.extractall(root)
            tree = root / "PsiOS-v1"
            for name in release.RESTORED:
                (tree / name).unlink()
            self.assertEqual(release.restore_from_zip(archive, tree, True, True), 2)
            chapter = tree / "CHANGELOG.md"
            old = release.digest(chapter.read_bytes())
            chapter.write_bytes(chapter.read_bytes() + b"\nRevision in the current checkout\n")
            new = release.digest(chapter.read_bytes())
            manifest = tree / "MANIFEST.sha256"
            manifest.write_text(manifest.read_text().replace(old + "  CHANGELOG.md", new + "  CHANGELOG.md"))
            self.assertEqual(release.restore_from_zip(archive, tree, False, True), 0)
            with self.assertRaisesRegex(RuntimeError, "modified: CHANGELOG.md"):
                release.restore_from_zip(archive, tree, True)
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
            with self.assertRaisesRegex(RuntimeError, "refusing to overwrite"):
                verify("--write-zip")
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
