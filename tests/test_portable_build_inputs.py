"""Check the portable build-input and toolchain record without Docker or the network."""
from importlib.util import module_from_spec, spec_from_file_location
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "tools" / "lib" / "portable_build_inputs.py"
DIGEST = "a" * 64
COMMIT_HASH = "b" * 40
TOOLCHAIN_FILES = {
    "platform": "linux/amd64\n",
    "target": "x86_64-unknown-linux-musl\n",
    "alpine-release": "3.20.3\n",
    "rustc": f"rustc 1.100.0 (0123abcd 2026-11-05)\nhost: x86_64-unknown-linux-musl\ncommit-hash: {COMMIT_HASH}\n",
    "cargo": f"cargo 1.100.0 (0123abcd 2026-11-05)\nhost: x86_64-unknown-linux-musl\ncommit-hash: {COMMIT_HASH}\n",
}


def load_module():
    spec = spec_from_file_location("portable_build_inputs", MODULE)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PortableBuildInputsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="psios-portable-inputs-")
        self.addCleanup(self.directory.cleanup)
        self.work = Path(self.directory.name)
        self.checkout = self.work / "checkout"
        (self.checkout / "contrib" / "portable").mkdir(parents=True)
        (self.checkout / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        (self.checkout / "Cargo.lock").write_text("# lock\n")
        self.write_dockerfile()
        subprocess.run(["git", "-C", str(self.checkout), "init", "-q"], check=True)
        self.commit()
        self.sha = subprocess.check_output(
            ["git", "-C", str(self.checkout), "rev-parse", "HEAD"], text=True).strip()

    def write_dockerfile(self, body=None):
        (self.checkout / "contrib" / "portable" / "Dockerfile").write_text(
            body if body is not None else f"FROM alpine@sha256:{DIGEST} AS build\nRUN true\n")

    def commit(self):
        subprocess.run(["git", "-C", str(self.checkout), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.checkout), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "tree"],
                       check=True)
        self.sha = subprocess.check_output(
            ["git", "-C", str(self.checkout), "rev-parse", "HEAD"], text=True).strip()

    def toolchain(self):
        target = self.work / "toolchain"
        target.mkdir(exist_ok=True)
        for name, text in TOOLCHAIN_FILES.items():
            (target / name).write_text(text)
        return target

    def run_module(self, *arguments):
        return subprocess.run([sys.executable, str(MODULE), *map(str, arguments)],
                              capture_output=True, text=True, timeout=60)

    def test_source_inputs_records_the_three_inputs_and_the_builder(self):
        module = load_module()
        record = module.source_inputs(str(self.checkout), self.sha)
        self.assertEqual(record["commit"], self.sha)
        self.assertEqual(record["builder_image"], f"alpine@sha256:{DIGEST}")
        for name in ("Cargo.toml", "Cargo.lock", "contrib/portable/Dockerfile"):
            self.assertEqual(record["sha256"][name],
                             hashlib.sha256((self.checkout / name).read_bytes()).hexdigest())

    def test_a_single_digest_pinned_builder_stage_is_required(self):
        module = load_module()
        for body in (f"FROM alpine@sha256:{DIGEST} AS build\nFROM busybox@sha256:{DIGEST} AS build\n",
                     "FROM alpine:3.20 AS build\n"):
            self.write_dockerfile(body)
            self.commit()
            with self.assertRaises(ValueError):
                module.source_inputs(str(self.checkout), self.sha)

    def test_the_revision_must_be_a_full_lowercase_commit(self):
        module = load_module()
        for revision in (self.sha[:12], self.sha.upper()):
            with self.assertRaises(ValueError):
                module.source_inputs(str(self.checkout), revision)

    def test_a_complete_toolchain_record_is_accepted(self):
        module = load_module()
        record = module.observed_toolchain(self.toolchain())
        self.assertEqual(record["target"], "x86_64-unknown-linux-musl")
        module.verify_toolchain(record)

    def test_toolchain_drift_is_rejected(self):
        module = load_module()
        mutations = {
            "platform": "linux/arm64",
            "target": "x86_64-unknown-linux-gnu",
            "alpine-release": "3.20",
            "rustc": f"rustc 1.100.0 (0123abcd 2026-11-05)\nhost: x86_64-unknown-linux-gnu\ncommit-hash: {COMMIT_HASH}\n",
            "cargo": "cargo 1.100.0 (0123abcd 2026-11-05)\nhost: x86_64-unknown-linux-musl\n",
        }
        for name, value in mutations.items():
            record = module.observed_toolchain(self.toolchain())
            record[name] = value.strip()
            with self.assertRaises(ValueError, msg=name):
                module.verify_toolchain(record)

    def record_manifest(self):
        archive = self.work / "archive"
        archive.mkdir()
        (archive / "Cargo.lock").write_bytes((self.checkout / "Cargo.lock").read_bytes())
        manifest = archive / "build-inputs.json"
        result = self.run_module(self.checkout, self.sha, manifest, "--toolchain", self.toolchain())
        self.assertEqual(result.returncode, 0, result.stderr)
        return archive, manifest

    def test_record_mode_writes_once_and_verify_mode_accepts_it(self):
        archive, manifest = self.record_manifest()
        record = json.loads(manifest.read_text())
        self.assertEqual((record["format"], record["commit"] if "commit" in record else record["source"]["commit"]),
                         (1, self.sha))
        again = self.run_module(self.checkout, self.sha, manifest, "--toolchain", self.toolchain())
        self.assertNotEqual(again.returncode, 0, "an existing manifest must not be overwritten")
        verify = self.run_module(self.checkout, self.sha, manifest)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertEqual(manifest.read_text(), json.dumps(record, indent=2, sort_keys=True) + "\n")

    def test_verify_mode_rejects_a_tampered_packaged_lock(self):
        archive, manifest = self.record_manifest()
        (archive / "Cargo.lock").write_text("# tampered\n")
        result = self.run_module(self.checkout, self.sha, manifest)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cargo.lock", result.stderr)

    def test_verify_mode_rejects_a_different_source_record(self):
        archive, manifest = self.record_manifest()
        record = json.loads(manifest.read_text())
        record["source"]["commit"] = "c" * 40
        manifest.write_text(json.dumps(record))
        result = self.run_module(self.checkout, self.sha, manifest)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("build inputs do not match", result.stderr)

    def test_verify_mode_rejects_an_unknown_manifest_format(self):
        archive, manifest = self.record_manifest()
        record = json.loads(manifest.read_text())
        record["format"] = 2
        manifest.write_text(json.dumps(record))
        result = self.run_module(self.checkout, self.sha, manifest)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
