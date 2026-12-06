"""Exercise the v1 validation CLI with the documentation dependencies installed."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


VALIDATOR = Path(__file__).resolve().parents[1] / "docs/v1/tools/validate_package.py"
BUILDER = VALIDATOR.with_name("build_package.py")
RESTORE = Path(__file__).resolve().parents[1] / "docs/releases/restore_v1.py"
CONTRACT_SCOPE = "DocumentationContractsStaticValidationOnly"


class DocumentationValidationModes(unittest.TestCase):
    def check_cli(self, validator, options, scope, expected_status):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            result = subprocess.run(
                [sys.executable, "-B", validator, *options, "--report", report],
                stdout=subprocess.PIPE, text=True,
            )
            self.assertEqual(result.returncode, expected_status, result.stdout)
            summary = json.loads(result.stdout)
            details = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(summary, {key: details[key] for key in summary})
        self.assertEqual(details["scope"], scope)
        self.assertEqual(summary["scope"], scope)
        self.assertEqual(summary["result"], "Passed" if expected_status == 0 else "Failed")
        self.assertEqual(summary["product_test_status"], "NotRun")
        self.assertEqual(details["product_implementation_status"], "NotVerified")
        self.assertIn("positive_examples", summary["counts"])
        self.assertEqual("normative_requirements" in summary["counts"], not options)
        return summary

    def test_report_names_the_selected_scope(self):
        self.check_cli(VALIDATOR, [], "DocumentationPackageStaticValidationOnly", 0)
        self.check_cli(VALIDATOR, ["--contracts-only"], CONTRACT_SCOPE, 0)

    def test_failed_digest_keeps_contract_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("schemas", "examples"):
                shutil.copytree(VALIDATOR.parents[1] / name, root / name)
            validator = root / "tools" / VALIDATOR.name
            validator.parent.mkdir()
            shutil.copyfile(VALIDATOR, validator)
            path = root / "examples/digest-vectors.json"
            vectors = json.loads(path.read_text(encoding="utf-8"))
            first = vectors["vectors"][0]
            first["expected_digest"] = "sha256:" + "0" * 64
            path.write_text(json.dumps(vectors), encoding="utf-8")

            summary = self.check_cli(validator, ["--contracts-only"], CONTRACT_SCOPE, 1)
            self.assertEqual([failure["scope"] for failure in summary["failures"]],
                             ["digest-vector:" + first["contract"]])


class StdoutFailureAssertions(unittest.TestCase):
    def assert_stdout_failure(self, result):
        self.assertEqual(result.returncode, 1, result.stderr)
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertRegex(lines[0], r"^cannot write result to stdout: .+ \(os error \d+\)$")
        self.assertNotIn("Exception ignored", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class DocumentationToolStdout(StdoutFailureAssertions):
    TOOLS = (BUILDER, VALIDATOR, RESTORE)

    def run_tool(self, tool, options, stdout=subprocess.PIPE):
        return subprocess.run(
            [sys.executable, "-B", str(tool), *options],
            stdout=stdout, stderr=subprocess.PIPE, text=True,
        )

    def test_help_succeeds_on_writable_stdout(self):
        for tool in self.TOOLS:
            with self.subTest(tool=tool.name):
                result = self.run_tool(tool, ["--help"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertTrue(result.stdout.startswith("usage: "), result.stdout[:80])

    @unittest.skipUnless(os.name == "posix" and Path("/dev/full").exists(), "requires /dev/full")
    def test_full_device_reports_one_stdout_failure(self):
        for tool in self.TOOLS:
            with self.subTest(tool=tool.name), open("/dev/full", "w") as full:
                self.assert_stdout_failure(self.run_tool(tool, ["--help"], stdout=full))

    @unittest.skipUnless(os.name == "posix", "requires POSIX pipes")
    def test_closed_pipe_reports_one_stdout_failure(self):
        for tool in self.TOOLS:
            with self.subTest(tool=tool.name):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                try:
                    result = self.run_tool(tool, ["--help"], stdout=write_fd)
                finally:
                    os.close(write_fd)
                self.assert_stdout_failure(result)

    @unittest.skipUnless(os.name == "posix" and Path("/dev/full").exists(), "requires /dev/full")
    def test_result_output_failure_is_reported(self):
        with open("/dev/full", "w") as full:
            result = self.run_tool(VALIDATOR, ["--contracts-only"], stdout=full)
        self.assert_stdout_failure(result)


class DocumentationGeneratorStdout(StdoutFailureAssertions):
    """build_contracts rewrites fixtures, so run each case in a private copy."""

    def run_generator(self, root, stdout=subprocess.PIPE):
        return subprocess.run(
            [sys.executable, "-B", str(root / "docs/v1/tools/build_contracts.py")],
            stdout=stdout, stderr=subprocess.PIPE, text=True,
        )

    def copy_docs(self, directory):
        root = Path(directory)
        shutil.copytree(VALIDATOR.parents[1], root / "docs/v1")
        return root

    def test_generator_prints_summary_on_writable_stdout(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_generator(self.copy_docs(directory))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        summary = json.loads(result.stdout)
        self.assertEqual(sorted(summary), ["digest_vectors", "negative_examples",
                                           "positive_examples", "schemas"])

    @unittest.skipUnless(os.name == "posix" and Path("/dev/full").exists(), "requires /dev/full")
    def test_generator_reports_full_device(self):
        with tempfile.TemporaryDirectory() as directory, open("/dev/full", "w") as full:
            self.assert_stdout_failure(self.run_generator(self.copy_docs(directory), stdout=full))


if __name__ == "__main__":
    unittest.main()
