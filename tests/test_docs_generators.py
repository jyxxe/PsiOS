"""Regenerating the v1 documentation contracts must reproduce every committed schema and example."""
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = REPO / "docs" / "v1"
GENERATOR = DOCS / "tools" / "build_contracts.py"


def tree(root):
    return {path.relative_to(root): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file() and path.name != "README.md"}


class ContractGenerator(unittest.TestCase):
    def test_rebuild_reproduces_committed_contracts(self):
        with tempfile.TemporaryDirectory(prefix="psios-contracts-") as directory:
            root = pathlib.Path(directory)
            tools = root / "tools"
            tools.mkdir()
            shutil.copy2(GENERATOR, tools / GENERATOR.name)
            result = subprocess.run([sys.executable, str(tools / GENERATOR.name)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in ("schemas", "examples"):
                generated = tree(root / name)
                committed = tree(DOCS / name)
                self.assertEqual(sorted(generated), sorted(committed), name)
                for path, content in committed.items():
                    self.assertEqual(generated[path], content,
                                     f"regenerated {name}/{path} differs from the committed file")


if __name__ == "__main__":
    unittest.main()