"""Exercise the v1 validation CLI with the documentation dependencies installed."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


VALIDATOR = Path(__file__).resolve().parents[1] / "docs/v1/tools/validate_package.py"
BUILDER = VALIDATOR.with_name("build_package.py")
RESTORE = Path(__file__).resolve().parents[1] / "docs/releases/restore_v1.py"
PACKAGE = VALIDATOR.parents[1]
RELEASES = PACKAGE.parent / "releases"
CONTRACT_SCOPE = "DocumentationContractsStaticValidationOnly"
FULL_SCOPE = "DocumentationPackageStaticValidationOnly"


def copy_contract_validator(root):
    for name in ("schemas", "examples"):
        shutil.copytree(VALIDATOR.parents[1] / name, root / name)
    validator = root / "tools" / VALIDATOR.name
    validator.parent.mkdir()
    shutil.copyfile(VALIDATOR, validator)
    return validator


class DocumentationValidationModes(unittest.TestCase):
    def copy_package(self, directory):
        root = Path(directory) / "v1"
        shutil.copytree(PACKAGE, root, ignore=shutil.ignore_patterns(
            "MANIFEST.sha256", "__pycache__", "*.pyc"))
        shutil.copytree(RELEASES, Path(directory) / "releases")
        return root

    def check_cli(self, validator, options, scope, expected_status, cwd=None):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            result = subprocess.run(
                [sys.executable, "-B", validator, *options, "--report", report],
                stdout=subprocess.PIPE, text=True, cwd=cwd,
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
        self.assertEqual("normative_requirements" in summary["counts"],
                         "--contracts-only" not in options)
        return summary

    def test_report_names_the_selected_scope(self):
        self.check_cli(VALIDATOR, [], "DocumentationPackageStaticValidationOnly", 0)
        self.check_cli(VALIDATOR, ["--contracts-only"], CONTRACT_SCOPE, 0)

    def test_report_destination_errors_name_the_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blocking = root / "blocked"
            blocking.write_text("not a directory", encoding="utf-8")
            for report in (root, blocking / "report.json"):
                with self.subTest(report=report):
                    result = subprocess.run(
                        [sys.executable, "-B", VALIDATOR, "--contracts-only", "--report", str(report)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("--report", result.stderr)
                    self.assertIn(str(report), result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.stdout, "")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFOs")
    def test_fifo_report_is_rejected_before_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            fifo = Path(directory) / "report.fifo"
            os.mkfifo(fifo)
            result = subprocess.run(
                [sys.executable, "-B", VALIDATOR, "--contracts-only", "--report", str(fifo)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--report must name a regular file", result.stderr)
        self.assertIn(str(fifo), result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    @unittest.skipIf(getattr(os, "geteuid", lambda: 1)() == 0,
                     "root can write files regardless of mode")
    def test_unwritable_report_keeps_the_validation_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            report.write_text("{}\n", encoding="utf-8")
            report.chmod(0o400)
            result = subprocess.run(
                [sys.executable, "-B", VALIDATOR, "--contracts-only", "--report", str(report)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["result"], "Failed")
        self.assertIn("report", [failure["scope"] for failure in summary["failures"]])
        self.assertTrue(any(str(report) in failure["message"]
                            for failure in summary["failures"] if failure["scope"] == "report"))

    def manifest_package(self, root):
        package = root / "docs/v1"
        tools = package / "tools"
        tools.mkdir(parents=True)
        shutil.copyfile(VALIDATOR, tools / VALIDATOR.name)
        for name in ("schemas", "examples"):
            shutil.copytree(VALIDATOR.parents[1] / name, package / name)
        registries = package / "registries"
        registries.mkdir()
        for name, content in (("requirements.json", '{"requirements":[]}'), ("test-cases.json", "[]"),
                              ("adrs.json", "[]"), ("work-items.json", '{"work_items":[]}'),
                              ("findings.json", '{"findings":[]}'),
                              ("legacy-requirements.json", '{"requirements":[],"tests":[]}')):
            (registries / name).write_text(content, encoding="utf-8")
        (package / "html").mkdir()
        (package / "html/index.html").write_text("", encoding="utf-8")
        (package / "sources").mkdir()
        (package / "sources/source-inventory.json").write_text("[]", encoding="utf-8")
        (root / "docs/README.md").write_text("Outside the package\n", encoding="utf-8")
        return package

    def test_manifest_entries_fail_closed(self):
        outside = hashlib.sha256(b"Outside the package\n").hexdigest()
        empty = hashlib.sha256(b"").hexdigest()
        cases = {
            "blank line": (empty + "  html/index.html\n\n", "Malformed"),
            "outside path": (outside + "  ../README.md\n", "Unsafe"),
            "absolute path": ("0" * 64 + "  /etc/passwd\n", "Unsafe"),
            "backslash path": ("0" * 64 + "  a\\b\n", "Unsafe"),
            "duplicate entry": (("0" * 64 + "  html/index.html\n") * 2, "Unsafe"),
        }
        for name, (manifest, message) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                package = self.manifest_package(Path(directory))
                (package / "MANIFEST.sha256").write_text(manifest, encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, "-B", package / "tools/validate_package.py"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                summary = json.loads(result.stdout)
                self.assertEqual(summary["result"], "Failed")
                self.assertTrue(any(failure["scope"] == "MANIFEST.sha256" and message in failure["message"]
                                    for failure in summary["failures"]), summary["failures"])

    def test_failed_digest_keeps_contract_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            validator = copy_contract_validator(root)
            path = root / "examples/digest-vectors.json"
            vectors = json.loads(path.read_text(encoding="utf-8"))
            items = vectors["vectors"]
            index = next(i for i, item in enumerate(items) if item["contract"] == "task-submit")
            original = items[index]
            other_prefix = "psios/chat-send/1\n"
            other_digest = hashlib.sha256((other_prefix + original["canonical_utf8"]).encode()).hexdigest()
            cases = [
                ({"expected_digest": "sha256:" + "0" * 64}, "Canonical bytes/digest mismatch"),
                ({"canonical_utf8": "{}"}, "Canonical bytes/digest mismatch"),
                ({"digest_field": "content_digest"}, "digest_field"),
                ({"domain_prefix": other_prefix, "expected_digest": "sha256:" + other_digest}, "domain_prefix"),
                ({"contract": "unknown-contract"}, "Unknown digest contract"),
            ]
            for changes, diagnostic in cases:
                with self.subTest(changes=changes):
                    item = {**original, **changes}
                    items[index] = item
                    path.write_text(json.dumps(vectors), encoding="utf-8")
                    summary = self.check_cli(validator, ["--contracts-only"], CONTRACT_SCOPE, 1)
                    failures = summary["failures"]
                    self.assertEqual([error["scope"] for error in failures], ["digest-vector:" + item["contract"]])
                    self.assertIn(diagnostic, failures[0]["message"])

    def test_unreadable_original_delivery_reports_one_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "v1"
            shutil.copytree(VALIDATOR.parents[1], root, ignore=shutil.ignore_patterns(
                "MANIFEST.sha256", "__pycache__", "*.pyc"))
            validator = root / "tools" / VALIDATOR.name
            broken = Path(directory) / "broken.zip"
            broken.write_bytes(b"not a zip")
            cases = {
                "missing": (Path(directory) / "absent.zip", "No such file or directory"),
                "directory": (Path(directory), "must be a regular file"),
                "broken": (broken, "SHA-256 mismatch"),
            }
            for label, (delivery, reason) in cases.items():
                with self.subTest(delivery=label):
                    summary = self.check_cli(
                        validator, ["--original-delivery", str(delivery)],
                        "DocumentationPackageStaticValidationOnly", 1)
                    self.assertEqual(len(summary["failures"]), 1, summary["failures"])
                    failure = summary["failures"][0]
                    self.assertEqual(failure["scope"], "original delivery")
                    self.assertIn(str(delivery), failure["message"])
                    self.assertIn(reason, failure["message"])
                    self.assertNotIn("Original excerpt", failure["message"])
                    self.assertNotIn("legacy_definition_slices", summary["counts"])
                    self.assertGreater(summary["counts"]["legacy_mapping_targets"], 0)
            relative = Path(directory) / "delivery"
            relative.write_bytes(b"not a zip")
            summary = self.check_cli(
                validator, ["--original-delivery", "delivery"],
                "DocumentationPackageStaticValidationOnly", 1, cwd=directory)
            self.assertEqual(len(summary["failures"]), 1, summary["failures"])
            failure = summary["failures"][0]
            self.assertEqual(failure["scope"], "original delivery")
            self.assertTrue(failure["message"].startswith("--original-delivery delivery:"), failure["message"])
            self.assertIn("SHA-256 mismatch", failure["message"])
            self.assertNotIn("Original excerpt", failure["message"])
            self.assertNotIn("legacy_definition_slices", summary["counts"])

    def test_duplicate_manifest_record_fails_in_every_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.copy_package(directory)
            manifest_path = root / "examples/manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["examples"].append(dict(manifest["examples"][0]))
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            for options, scope in (([], FULL_SCOPE), (["--contracts-only"], CONTRACT_SCOPE)):
                with self.subTest(options=options):
                    summary = self.check_cli(root / "tools" / VALIDATOR.name, options, scope, 1)
                    self.assertEqual(summary["counts"]["positive_examples"], 35)
                    self.assertEqual(summary["counts"]["negative_examples"], 35)
                    duplicates = [failure for failure in summary["failures"]
                                  if "Duplicate example record" in failure["message"]]
                    self.assertEqual(len(duplicates), 1, summary["failures"])
                    self.assertIn("EX-P-operation-plan", duplicates[0]["message"])
                    self.assertIn("positive/operation-plan.json", duplicates[0]["message"])

    def test_unregistered_fixture_fails_in_every_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.copy_package(directory)
            shutil.copyfile(root / "examples/positive/task-submit.json",
                            root / "examples/positive/task-submit-followup.json")
            modes = (([], FULL_SCOPE), (["--contracts-only"], CONTRACT_SCOPE))
            for options, scope in modes:
                with self.subTest(options=options):
                    summary = self.check_cli(root / "tools" / VALIDATOR.name, options, scope, 1)
                    missed = [failure for failure in summary["failures"]
                              if "Unregistered example fixture" in failure["message"]]
                    self.assertEqual(len(missed), 1, summary["failures"])
                    self.assertIn("examples/positive/task-submit-followup.json", missed[0]["message"])
                    self.assertEqual(summary["counts"]["positive_examples"], 35)
            manifest_path = root / "examples/manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            template = next(item for item in manifest["examples"]
                            if item["path"] == "positive/task-submit.json")
            entry = dict(template, id="EX-P-task-submit-followup",
                         path="positive/task-submit-followup.json")
            manifest["examples"].append(entry)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            for options, scope in modes:
                with self.subTest(registered=options):
                    summary = self.check_cli(root / "tools" / VALIDATOR.name, options, scope, 0)
                    self.assertEqual(summary["counts"]["positive_examples"], 36)
                    self.assertEqual(summary["counts"]["negative_examples"], 35)

    def test_missing_and_outside_example_paths_report_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.copy_package(directory)
            manifest_path = root / "examples/manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            template = manifest["examples"][0]
            missing_path = "positive/missing-example.json"
            outside = Path(directory) / "outside-example.json"
            manifest["examples"].extend([
                dict(template, id="EX-P-missing-example", path=missing_path),
                dict(template, id="EX-P-outside-example", path="../../outside-example.json"),
            ])
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            for options, scope in (([], FULL_SCOPE), (["--contracts-only"], CONTRACT_SCOPE)):
                with self.subTest(options=options):
                    summary = self.check_cli(root / "tools" / VALIDATOR.name, options, scope, 1)
                    messages = "\n".join(failure["message"] for failure in summary["failures"])
                    self.assertIn("Manifest references missing example fixture: examples/" + missing_path, messages)
                    self.assertIn("Manifest references missing example fixture: " + outside.resolve().as_posix(), messages)

    def test_contract_catalog_matches_schema_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            validator = copy_contract_validator(root)
            path = root / "schemas/catalog.json"
            catalog = json.loads(path.read_text(encoding="utf-8"))
            entries = catalog["contracts"]
            target = next(item for item in entries if item["name"] == "task-submit")
            other = next(item for item in entries if item["name"] == "common")
            without_target = [item for item in entries if item is not target]
            unrelated = [item for item in without_target if item is not other]
            cases = [
                ("missing", without_target, target["path"]),
                ("duplicate", [*entries, target], target["path"]),
                ("swapped paths", [*unrelated, {**target, "path": other["path"]},
                                   {**other, "path": target["path"]}], target["path"]),
                ("unknown file", [*entries, {"name": "unlisted", "path": "unlisted.schema.json"}],
                 "unlisted.schema.json"),
                ("malformed entry", [*entries, None], f"contracts[{len(entries)}]"),
                ("malformed list", {}, "contracts"),
            ]
            for case, contracts, diagnostic in cases:
                with self.subTest(case=case):
                    catalog["contracts"] = contracts
                    path.write_text(json.dumps(catalog), encoding="utf-8")
                    summary = self.check_cli(validator, ["--contracts-only"], CONTRACT_SCOPE, 1)
                    failures = summary["failures"]
                    self.assertEqual([f["scope"] for f in failures], ["schemas/catalog.json"])
                    self.assertIn(diagnostic, failures[0]["message"])


class RequirementLocations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("validate_package_locations", VALIDATOR)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.location_errors = staticmethod(module.requirement_location_errors)

    def test_matching_document_and_line_pass(self):
        entry = {"id": "V1-X-001", "document": "docs/a.md", "line": 11}
        self.assertEqual(self.location_errors([entry], [dict(entry)]), [])

    def test_stale_line_and_document_name_both_positions(self):
        expected = [
            {"id": "V1-X-001", "document": "docs/a.md", "line": 11},
            {"id": "V1-X-002", "document": "docs/b.md", "line": 5},
        ]
        actual = [
            {"id": "V1-X-001", "document": "docs/a.md", "line": 13},
            {"id": "V1-X-002", "document": "docs/a.md", "line": 5},
        ]
        errors = self.location_errors(expected, actual)
        self.assertEqual([requirement for requirement, _ in errors],
                         ["V1-X-001", "V1-X-002"])
        self.assertEqual(
            errors[0][1],
            "V1-X-001: registry location docs/a.md:11 differs from definition at docs/a.md:13")
        self.assertEqual(
            errors[1][1],
            "V1-X-002: registry location docs/b.md:5 differs from definition at docs/a.md:5")


class RequirementLocationValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        restored = VALIDATOR.parents[1] / "registries/legacy-requirements.json"
        if not restored.is_file():
            raise unittest.SkipTest("restore the fixed v1 delivery files with restore_v1.py first")

    def copy_package(self, directory):
        root = Path(directory)
        package = root / "docs/v1"
        shutil.copytree(VALIDATOR.parents[1], package)
        shutil.copytree(VALIDATOR.parents[2] / "releases", root / "docs/releases")
        return package

    def stale_registry(self, package):
        path = package / "registries/requirements.json"
        registry = json.loads(path.read_text(encoding="utf-8"))
        entry = registry["requirements"][0]
        original_line = entry["line"]
        entry["line"] = original_line + 2
        path.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        return entry, original_line

    def run_tool(self, tool, *arguments, timeout=120):
        return subprocess.run([sys.executable, "-B", str(tool), *arguments],
                              capture_output=True, text=True, timeout=timeout)

    def test_stale_registry_line_blocks_zip_after_reseal(self):
        with tempfile.TemporaryDirectory() as directory:
            package = self.copy_package(directory)
            entry, original_line = self.stale_registry(package)
            builder = package / "tools/build_package.py"
            self.assertEqual(self.run_tool(builder, "--seal").returncode, 0)
            output = Path(directory) / "delivery.zip"
            result = self.run_tool(builder, "--zip", str(output))
            self.assertNotEqual(result.returncode, 0)
            combined = result.stdout + result.stderr
            self.assertIn(entry["id"], combined)
            self.assertIn(f"registry location {entry['document']}:{original_line + 2}", combined)
            self.assertIn(f"definition at {entry['document']}:{original_line}", combined)
            self.assertFalse(output.exists())

    def test_regenerated_index_restores_validation_and_zip(self):
        with tempfile.TemporaryDirectory() as directory:
            package = self.copy_package(directory)
            entry, original_line = self.stale_registry(package)
            tools = package / "tools"
            regenerate = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import build_package; build_package.regenerate_indexes()"
            )
            rebuilt = subprocess.run(
                [sys.executable, "-B", "-c", regenerate, str(tools)],
                cwd=package, capture_output=True, text=True, timeout=120)
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
            builder = tools / "build_package.py"
            self.assertEqual(self.run_tool(builder, "--seal").returncode, 0)
            validation = self.run_tool(tools / "validate_package.py")
            self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
            output = Path(directory) / "delivery.zip"
            zipped = self.run_tool(builder, "--zip", str(output))
            self.assertEqual(zipped.returncode, 0, zipped.stderr)
            with zipfile.ZipFile(output) as archive:
                registry = json.loads(
                    archive.read("PsiOS-v1/registries/requirements.json"))
            restored = next(item for item in registry["requirements"]
                            if item["id"] == entry["id"])
            self.assertEqual(restored["document"], entry["document"])
            self.assertEqual(restored["line"], original_line)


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

    def test_missing_pandoc_fails_before_touching_the_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "v1"
            tools = root / "tools"
            tools.mkdir(parents=True)
            builder = tools / "build_package.py"
            shutil.copyfile(BUILDER, builder)
            shutil.copyfile(VALIDATOR, tools / VALIDATOR.name)
            manifest = root / "MANIFEST.sha256"
            sentinel = "0" * 64 + "  README.md\n"
            manifest.write_text(sentinel, encoding="utf-8")
            registry = root / "registries" / "legacy-requirements.json"
            registry.parent.mkdir()
            registry.write_text("{}\n", encoding="utf-8")
            empty_path = Path(directory) / "empty-bin"
            empty_path.mkdir()

            result = subprocess.run(
                [sys.executable, "-B", builder],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env={**os.environ, "PATH": str(empty_path)},
            )

            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertIn("Pandoc", result.stderr)
            self.assertEqual(manifest.read_text(encoding="utf-8"), sentinel)
            self.assertEqual(sorted(path.relative_to(root).as_posix() for path in root.rglob("*")
                                    if path.is_file()),
                             ["MANIFEST.sha256", "registries/legacy-requirements.json",
                              "tools/build_package.py", "tools/validate_package.py"])


HISTORICAL_READER = """
import importlib.util
import json
from pathlib import Path
import sys
spec = importlib.util.spec_from_file_location('psios_document_validator', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
if sys.argv[3] != '--default-root':
    module.ROOT = Path(sys.argv[3])
delivery = None if sys.argv[2] == '--auto' else Path(sys.argv[2])
try:
    records = module.historical_sources({'sources/archive/space-unified-v0.6.md'}, delivery)
except (OSError, ValueError) as error:
    print(type(error).__name__ + ': ' + str(error))
    raise SystemExit(1)
print(json.dumps({'files': len(records), 'lines': sum(len(lines) for lines in records.values())}))
"""


class HistoricalSourceInputs(unittest.TestCase):
    def read_original(self, delivery, root=None):
        arguments = [sys.executable, '-B', '-c', HISTORICAL_READER, str(VALIDATOR),
                     str(delivery) if delivery is not None else '--auto',
                     str(root) if root is not None else '--default-root']
        try:
            return subprocess.run(arguments, capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired:
            raise self.failureException(f'historical_sources blocked on {delivery or root}') from None

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'requires POSIX FIFOs')
    def test_fifo_originals_are_rejected_without_waiting_for_a_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            fifo = work / 'original.fifo'
            os.mkfifo(fifo)
            alias = work / 'original-link.zip'
            alias.symlink_to(fifo.name)
            root = work / 'default' / 'v1'
            root.mkdir(parents=True)
            volumes = root.parent / 'releases'
            volumes.mkdir()
            first = volumes / 'PsiOS-v1.0.0-docs-2026-11-22.zip.part01'
            os.mkfifo(first)
            cases = [('explicit', fifo, None), ('symlink', alias, None), ('discovered', None, root)]
            for name, delivery, package in cases:
                with self.subTest(source=name):
                    result = self.read_original(delivery, package)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('regular file', result.stdout)
                    self.assertIn(str(delivery or first), result.stdout)

    def test_directory_and_device_are_rejected_as_non_regular_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory)]
            if os.name == 'posix':
                paths.append(Path(os.devnull))
            for path in paths:
                with self.subTest(path=path):
                    result = self.read_original(path)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('regular file', result.stdout)
                    self.assertIn(str(path), result.stdout)

    def test_regular_files_and_their_aliases_reach_the_digest_check(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            original = work / 'original delivery.zip'
            original.write_bytes(b'not the trusted archive')
            paths = [original]
            if os.name == 'posix':
                alias = work / 'delivery-link.zip'
                alias.symlink_to(original.name)
                paths.append(alias)
            for path in paths:
                with self.subTest(path=path):
                    result = self.read_original(path)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('Original delivery SHA-256 mismatch', result.stdout)

    def test_oversized_regular_original_keeps_the_published_length_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            oversized = Path(directory) / 'oversized.zip'
            with oversized.open('wb') as source:
                source.truncate(5566789)
            result = self.read_original(oversized)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('Original delivery exceeds its published length', result.stdout)

    def test_missing_original_keeps_the_path_error(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / 'missing.zip'
            result = self.read_original(missing)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('FileNotFoundError', result.stdout)
            self.assertIn(str(missing), result.stdout)


class OriginalDeliveryCli(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'requires POSIX FIFOs')
    def test_cli_reports_a_fifo_original_as_a_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            fifo = work / 'original.fifo'
            os.mkfifo(fifo)
            report = work / 'report.json'
            result = subprocess.run([sys.executable, '-B', str(VALIDATOR), '--original-delivery', str(fifo),
                                     '--report', str(report)], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 1, result.stderr)
            summary = json.loads(result.stdout)
            details = json.loads(report.read_text())
            self.assertEqual(summary['result'], 'Failed')
            self.assertEqual(details['scope'], 'DocumentationPackageStaticValidationOnly')
            failures = [item for item in summary['failures'] if item['scope'] == 'original delivery']
            self.assertTrue(any('regular file' in item['message'] and str(fifo) in item['message']
                                for item in failures), failures)


if __name__ == "__main__":
    unittest.main()
