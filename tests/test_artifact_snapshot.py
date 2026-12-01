"""Exercise the private artifact copy used by both attestation verifiers."""
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "tools" / "lib" / "artifact_snapshot.py"
CHUNK = 1024 * 1024


def load_snapshot():
    spec = spec_from_file_location("artifact_snapshot", SCRIPT)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ArtifactSnapshotTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="psios-artifact-snapshot-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)

    def run_snapshot(self, source, destination):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(source), str(destination)],
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_empty_and_multichunk_files_are_copied_exactly(self):
        for name, content in (("empty", b""), ("binary", bytes(range(256)) * (CHUNK // 128 + 1))):
            with self.subTest(name=name):
                source = self.work / name
                destination = self.work / (name + ".copy")
                source.write_bytes(content)
                result = self.run_snapshot(source, destination)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(destination.read_bytes(), content)

    def test_existing_destination_is_not_overwritten(self):
        source, destination = self.work / "source", self.work / "copy"
        source.write_bytes(b"new content")
        destination.write_bytes(b"existing content")
        result = self.run_snapshot(source, destination)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(destination.read_bytes(), b"existing content")

    def test_directory_and_fifo_are_rejected_without_blocking(self):
        fifo = self.work / "fifo"
        os.mkfifo(fifo)
        for source in (self.work, fifo):
            with self.subTest(source=source):
                destination = self.work / (source.name + ".copy")
                result = self.run_snapshot(source, destination)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("expected a regular file", result.stderr)
                self.assertFalse(destination.exists())

    def changing_reader(self, module, change):
        """Change a real source immediately after its first successful read."""
        regular_file = module.regular_file

        @contextmanager
        def open_reader(path):
            with regular_file(path) as source:
                class Reader:
                    changed = False

                    def fileno(self):
                        return source.fileno()

                    def read(self, size):
                        data = source.read(size)
                        if data and not self.changed:
                            self.changed = True
                            change(path)
                        return data

                yield Reader()

        return patch.object(module, "regular_file", side_effect=open_reader)

    def test_same_size_source_change_during_copy_is_rejected(self):
        module = load_snapshot()
        source, destination = self.work / "source", self.work / "copy"
        source.write_bytes(b"a" * (CHUNK + 10))
        original_mtime = source.stat().st_mtime_ns

        def change(path):
            with path.open("r+b") as changed:
                changed.write(b"b")
            os.utime(path, ns=(original_mtime, original_mtime - 1_000_000_000))

        with self.changing_reader(module, change):
            with self.assertRaisesRegex(ValueError, "artifact changed during snapshot"):
                module.snapshot(source, destination)
        self.assertEqual(source.stat().st_size, CHUNK + 10)
        with source.open("rb") as changed:
            self.assertEqual(changed.read(1), b"b")

    def test_source_truncated_during_copy_is_rejected(self):
        module = load_snapshot()
        source, destination = self.work / "source", self.work / "copy"
        source.write_bytes(b"a" * (CHUNK + 10))

        def truncate(path):
            with path.open("r+b") as changed:
                changed.truncate(0)

        with self.changing_reader(module, truncate):
            with self.assertRaisesRegex(ValueError, r"artifact (was truncated|changed) during snapshot"):
                module.snapshot(source, destination)


if __name__ == "__main__":
    unittest.main()
