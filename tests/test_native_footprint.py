"""Check the factory builder profile selected by each native acceptance command."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import native_footprint
import native_install_virtio as installer


class FactoryBuildRequested(Exception):
    """Stop at the builder subprocess, before creating a disk or booting QEMU."""


class NativeFactoryProfileTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.archive = root / "core.tar.gz"
        self.iso = root / "kernel.iso"
        self.package = root / "core.deb"
        self.base = root / "base.img"
        for path in (self.archive, self.iso, self.package, self.base,
                     root / "OVMF_CODE_4M.fd", root / "OVMF_VARS_4M.fd"):
            path.write_bytes(b"fixture")
        self.common = ["--archive", str(self.archive), "--archive-sha256", installer.sha(self.archive),
                       "--kernel-iso", str(self.iso), "--ovmf-dir", str(root)]

    def run_until_factory_build(self, program, options):
        def run(command, **kwargs):
            if command[0] == "ssh-keygen":
                return
            if command[2] == installer.REPO / "images/qemu/create.py":
                # The install test prepares its Ubuntu management image first.
                instance = command[command.index("--output") + 1]
                instance.mkdir()
                variables = instance / "uefi-vars.fd"
                variables.write_bytes(b"firmware variables")
                (instance / "manifest.json").write_text(json.dumps({
                    "package_sha256": installer.sha(self.package),
                    "ovmf": {"initial_vars_sha256": installer.sha(variables)},
                }))
                return
            self.assertEqual(command[2].parts[-2:], ("native", "create.py"))
            raise FactoryBuildRequested(command)

        with (patch.object(sys, "argv", [program.__name__, *self.common, *options]),
              patch.object(installer, "extract_tools"),
              patch.object(installer, "password", return_value=("fixture", Path("fixture.hash"))),
              patch.object(installer.subprocess, "run", side_effect=run),
              self.assertRaises(FactoryBuildRequested) as stopped):
            program.main()
        return stopped.exception.args[0]

    def test_footprint_uses_default_factory_profile(self):
        command = self.run_until_factory_build(native_footprint, [])
        self.assertNotIn("--separate-core-owner", command)
        self.assertEqual(command[command.index("--core-archive") + 1], self.archive)
        self.assertEqual(command[command.index("--kernel-iso") + 1], self.iso)

    def test_installer_uses_selected_factory_profile(self):
        options = ["--base", str(self.base), "--package", str(self.package)]
        for flags in ([], ["--separate-core-owner"]):
            with self.subTest(flags=flags):
                command = self.run_until_factory_build(installer, options + flags)
                self.assertEqual(command.count("--separate-core-owner"), len(flags))


if __name__ == "__main__":
    unittest.main()
