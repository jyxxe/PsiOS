"""Exercise the v1 validation CLI with the documentation dependencies installed."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


VALIDATOR = Path(__file__).resolve().parents[1] / "docs/v1/tools/validate_package.py"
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


if __name__ == "__main__":
    unittest.main()
