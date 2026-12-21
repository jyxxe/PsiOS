"""Check that links in the combined offline reader reach the intended document or heading."""
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote, unquote


PACKAGE = Path(__file__).resolve().parents[1] / "docs/v1"


class ReaderLinks(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.section = None
        self.open_text = {}
        self.targets = defaultdict(list)
        self.home = defaultdict(list)
        self.feed(path.read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "section" and attrs.get("class") == "document":
            self.section = attrs["id"]
            self.targets[self.section].append(("section", self.section, ""))
        if tag == "h2" and "id" in attrs:
            self.open_text[tag] = (attrs["id"], [])
        if tag == "a" and self.section == "doc-README" and "href" in attrs:
            self.open_text[tag] = (attrs["href"], [])

    def handle_data(self, data):
        for _, parts in self.open_text.values():
            parts.append(data)

    def handle_endtag(self, tag):
        if tag == "section":
            self.section = None
        if tag in self.open_text:
            value, parts = self.open_text.pop(tag)
            text = "".join(parts)
            if tag == "a":
                self.home[text].append(value)
            else:
                self.targets[value].append((tag, self.section, text))


class OfflineReaderSections(unittest.TestCase):
    def assert_destination(self, reader, label, tag, section, text=""):
        hrefs = reader.home[label]
        self.assertEqual(len(hrefs), 1, (label, hrefs))
        self.assertTrue(hrefs[0].startswith("#"), (label, hrefs[0]))
        fragment = unquote(hrefs[0][1:])
        self.assertEqual(reader.targets[fragment], [(tag, section, text)], (label, fragment))
        return fragment

    def test_published_home_links_reach_the_named_sections(self):
        reader = ReaderLinks(PACKAGE / "html/index.html")
        apps = "doc-docs-07-applications-packages-gui"
        self.assert_destination(reader, "第 07 章第 5 节", "h2", apps, "5. PsiOS Shell：浏览器桌面工作环境")
        self.assert_destination(reader, "应用第 6 节", "h2", apps, "6. Agent Artifacts 作为应用安装")
        self.assert_destination(reader, "Agent 第 9.11 节", "h2", "doc-docs-09-agents-models-protocols",
                                "9.11 Agent 通用产物接口")

    @unittest.skipUnless(shutil.which("pandoc"), "regenerating the offline reader requires Pandoc")
    def test_pandoc_scopes_cross_file_and_local_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "tools"
            tools.mkdir()
            shutil.copyfile(PACKAGE / "tools/build_package.py", tools / "build_package.py")
            # compile_readers doesn't use the schema or historic-delivery validator.
            (tools / "validate_package.py").write_text(
                "def load_legacy_registry(root): return {}\n"
                "requirements = strict_load = None\n")
            docs = root / "docs"
            docs.mkdir()
            (docs / "one.md").write_text("# 甲章\n\n## 共同标题\n\n## 共同标题\n", encoding="utf-8")
            (docs / "two.md").write_text("# 乙章\n\n## 共同标题\n", encoding="utf-8")
            (root / "README.md").write_text(
                "# 首页\n\n[甲一](docs/one.md#共同标题) · [甲二](docs/one.md#共同标题-1) · "
                f"[乙](docs/two.md#{quote('共同标题')}) · [整章](docs/two.md) · "
                "[本页](#本页小节) · [参数](?view=all#intro) · [外站](https://example.org/guide#intro)\n\n## 本页小节\n",
                encoding="utf-8",
            )
            subprocess.run([sys.executable, "-B", "-c",
                            "import shutil; from build_package import compile_readers; "
                            "compile_readers(shutil.which('pandoc'))"],
                           cwd=tools, check=True)
            reader = ReaderLinks(root / "html/index.html")
        first = self.assert_destination(reader, "甲一", "h2", "doc-docs-one", "共同标题")
        second = self.assert_destination(reader, "甲二", "h2", "doc-docs-one", "共同标题")
        self.assertEqual(second, first + "-1")
        self.assert_destination(reader, "乙", "h2", "doc-docs-two", "共同标题")
        self.assert_destination(reader, "整章", "section", "doc-docs-two")
        self.assert_destination(reader, "本页", "h2", "doc-README", "本页小节")
        self.assertEqual(reader.home["参数"], ["?view=all#intro"])
        self.assertEqual(reader.home["外站"], ["https://example.org/guide#intro"])


if __name__ == "__main__":
    unittest.main()
