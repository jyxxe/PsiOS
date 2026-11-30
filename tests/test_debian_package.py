"""Check the Debian packaging metadata against the tree it describes."""
import json
from pathlib import Path
import re
import unittest

REPO = Path(__file__).resolve().parents[1]


def read(*parts):
    return REPO.joinpath(*parts).read_text(encoding="utf-8")


def install_entries():
    entries = []
    for line in read("debian", "psios-core.install").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        source, _, destination = line.partition(" ")
        entries.append((source, destination.strip()))
    return entries


def installed_binaries():
    return {Path(source).name for source, destination in install_entries()
            if destination.startswith("usr/bin")}


class PackagingContractTest(unittest.TestCase):
    def test_the_changelog_release_matches_the_workspace_version(self):
        version = read("debian", "changelog").splitlines()[0].split("(")[1].split(")")[0]
        release = re.split(r"[~+]", version)[0]
        workspace = re.search(r'(?m)^version\s*=\s*"([^"]+)"', read("Cargo.toml")).group(1)
        self.assertEqual(release, workspace,
                         "debian/changelog and the workspace version disagree; the package version would stop naming its source")

    def test_the_install_list_only_names_paths_this_tree_builds(self):
        rules = read("debian", "rules")
        target = re.search(r"CARGO_TARGET_DIR\s*:?=\s*\$\(CURDIR\)/([^\s]+)", rules).group(1)
        self.assertIn(target, read("debian", "clean"), "debian/clean must remove the cargo target directory")
        for source, destination in install_entries():
            if source.startswith("target/"):
                self.assertTrue(source.startswith(f"{target}/"),
                                f"{source} is outside the target directory {target} used by debian/rules")
            else:
                self.assertTrue((REPO / source).exists(), f"{source} is installed but missing from the tree")
        self.assertTrue(any(source.startswith(f"{target}/") and destination.startswith("usr/bin")
                            for source, destination in install_entries()))

    def test_every_installed_binary_has_a_source_file(self):
        binaries = installed_binaries()
        self.assertEqual(binaries, {"psiosd", "psiosctl", "psios-mcp"})
        for name in binaries:
            self.assertTrue((REPO / "crates" / "psios-core" / "src" / "bin" / f"{name}.rs").exists(),
                            f"usr/bin/{name} has no crates/psios-core/src/bin/{name}.rs")

    def test_service_units_start_an_installed_binary_and_are_packaged(self):
        units = [source for source, destination in install_entries() if source.endswith(".service")]
        self.assertEqual(len(units), 2, "both systemd units must be installed")
        binaries = installed_binaries()
        for unit in units:
            exec_line = next(line for line in read(unit).splitlines() if line.startswith("ExecStart="))
            binary = exec_line.split("=", 1)[1].split()[0]
            self.assertTrue(binary.startswith("/usr/bin/"), f"{unit} starts {binary} outside /usr/bin")
            self.assertIn(binary.rsplit("/", 1)[1], binaries, f"{unit} starts a binary the package does not install")

    def test_the_unit_covers_the_directories_the_configuration_names(self):
        config = json.loads(read("contrib", "systemd", "core.json"))
        unit = read("contrib", "systemd", "psiosd.service")

        def directories(name):
            return re.search(rf"(?m)^{name}=(.*)$", unit).group(1).split()

        state = directories("StateDirectory")
        runtime = directories("RuntimeDirectory")
        self.assertIn(Path(config["state_dir"]).name, state)
        self.assertIn(Path(config["witness_dir"]).name, state)
        self.assertIn(Path(config["socket"]).parent.name, runtime)
        self.assertIn("StateDirectoryMode=0700", unit)
        self.assertIn("RuntimeDirectoryMode=0750", unit)

    def test_maintainer_scripts_dependencies_are_declared(self):
        control = read("debian", "control")
        depends = re.search(r"(?m)^Depends:((?:[^\n]|\n[ ][^\n]*)*)", control).group(1)
        postinst = read("debian", "psios-core.postinst")
        self.assertIn("adduser", postinst)
        self.assertIn("adduser", depends, "postinst calls adduser without declaring a dependency")
        self.assertIn("systemd", depends, "the package ships units without depending on systemd")
        self.assertIn("--no-create-home", postinst)
        self.assertIn("nologin", postinst, "the service account must not be a login account")


if __name__ == "__main__":
    unittest.main()
