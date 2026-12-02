"""The local inference builder names missing, mistyped and mis-sized source archives."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


BUILDER = Path(__file__).resolve().parents[1] / "tools" / "build-local-inference"
SOURCE_BYTES = 39335051


class LocalInferenceBuildTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="psios-local-inference-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.output = self.work / "engine.tar.gz"

    def build(self, source):
        return subprocess.run(["sh", str(BUILDER), str(source), str(self.output)],
                              capture_output=True, text=True, timeout=120)

    def assert_rejected(self, result, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.output.exists(), "builder published output for an invalid source")

    def test_missing_source_names_the_path_and_reason(self):
        source = self.work / "missing.tar.gz"
        result = self.build(source)
        self.assert_rejected(result, f"cannot read llama.cpp source archive {source}")
        self.assertIn("No such file or directory", result.stderr)

    def test_directory_and_fifo_sources_require_a_regular_file(self):
        for source in (self.work, self.work / "source.fifo"):
            with self.subTest(source=source):
                if source.name.endswith(".fifo"):
                    os.mkfifo(source)
                self.assert_rejected(self.build(source),
                                     f"llama.cpp source archive must be a regular file: {source}")

    def test_mis_sized_source_names_the_path_actual_and_expected_bytes(self):
        source = self.work / "partial.tar.gz"
        source.write_bytes(b"broken")
        self.assert_rejected(self.build(source),
                             f"llama.cpp source archive {source} is 6 bytes, expected {SOURCE_BYTES}")

    def test_matching_size_continues_to_the_pinned_checksum(self):
        source = self.work / "placeholder.tar.gz"
        with source.open("wb") as handle:
            handle.truncate(SOURCE_BYTES)
        result = self.build(source)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout + result.stderr)
        self.assertNotIn("expected 39335051", result.stderr)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()