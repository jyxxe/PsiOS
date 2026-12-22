"""Check that the offline reader exposes its search count as a polite status."""
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1] / "docs/v1"


class CountAttributes(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.attributes = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "span" and attrs.get("id") == "count":
            self.attributes = attrs


def count_attributes(html):
    parser = CountAttributes(html)
    return parser.attributes


class OfflineReaderSearchStatus(unittest.TestCase):
    def assert_status(self, html):
        attrs = count_attributes(html)
        self.assertIsNotNone(attrs, "reader has no span#count")
        self.assertEqual(attrs.get("role"), "status")
        self.assertEqual(attrs.get("aria-live"), "polite")
        self.assertEqual(attrs.get("aria-atomic"), "true")

    def test_published_reader_search_count_is_a_live_status(self):
        self.assert_status((PACKAGE / "html/index.html").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("pandoc"), "regenerating the offline reader requires Pandoc")
    def test_generated_reader_search_count_is_a_live_status(self):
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
            self.assert_status((root / "html/index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
