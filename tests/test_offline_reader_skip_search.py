"""Check that keyboard users can jump directly to the offline reader search."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1] / "docs/v1"


class OfflineReaderSkipSearch(unittest.TestCase):
    def assert_skip_search(self, html):
        skip = '<a class="skip-search" href="#query">跳至全文搜索</a>'
        self.assertIn(skip, html)
        self.assertLess(html.index(skip), html.index('<aside aria-label="文档目录">'))
        self.assertIn(".skip-search:not(:focus){clip-path:inset(50%)}", html)
        self.assertIn("@media print{.skip-search,aside,.topbar{display:none}", html)

    def test_published_reader_has_a_visible_skip_to_search_link(self):
        self.assert_skip_search((PACKAGE / "html/index.html").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("pandoc"), "regenerating the offline reader requires Pandoc")
    def test_generated_reader_has_a_visible_skip_to_search_link(self):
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
            self.assert_skip_search((root / "html/index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
