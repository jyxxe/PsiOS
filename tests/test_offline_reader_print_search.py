"""Check that the offline reader applies its search before a print snapshot."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1] / "docs/v1"


class OfflineReaderPrintSearch(unittest.TestCase):
    def assert_print_search(self, html):
        self.assertIn("function applySearch(){", html)
        self.assertIn("clearTimeout(timer);", html)
        self.assertIn("input.addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(applySearch,120);});", html)
        self.assertIn("window.addEventListener('beforeprint',applySearch);", html)
        self.assertIn("document.getElementById('print').addEventListener('click',()=>window.print());", html)

    def test_published_reader_applies_search_before_print(self):
        self.assert_print_search((PACKAGE / "html/index.html").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("pandoc"), "regenerating the offline reader requires Pandoc")
    def test_generated_reader_applies_search_before_print(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "tools"
            tools.mkdir()
            shutil.copyfile(PACKAGE / "tools/build_package.py", tools / "build_package.py")
            (tools / "validate_package.py").write_text(
                "def load_legacy_registry(root): return {}\n"
                "requirements = strict_load = None\n",
                encoding="utf-8",
            )
            docs = root / "docs"
            docs.mkdir()
            (docs / "one.md").write_text("# 甲章\n\n## 小节\n\n正文\n", encoding="utf-8")
            (root / "README.md").write_text("# 首页\n", encoding="utf-8")
            subprocess.run(
                [sys.executable, "-B", "-c",
                 "import shutil; from build_package import compile_readers; "
                 "compile_readers(shutil.which('pandoc'))"],
                cwd=tools, check=True,
            )
            self.assert_print_search((root / "html/index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
