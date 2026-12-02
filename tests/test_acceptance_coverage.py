"""Every v1 requirement needs an acceptance case, and every case must cite real ones."""
import json
import pathlib
import re
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
CHAPTERS = REPO / "docs" / "v1" / "docs"
REGISTRY = REPO / "docs" / "v1" / "registries" / "test-cases.json"
# A requirement is *defined* only where a chapter declares it: a line-start
# heading or a line-start bold marker followed by the identifier. This mirrors
# REQ_DEF in docs/v1/tools/validate_package.py; mentions elsewhere in a
# paragraph (backtick references, mid-line bold, indented headings) are not
# definitions and must not satisfy the registry cross-checks below.
DECLARATION = re.compile(r"^(?:#{1,6}\s+|\*\*)(V1-[A-Z]+-\d{3})", re.MULTILINE)


def requirements_in(text):
    """Requirement identifiers declared by one document."""
    return set(DECLARATION.findall(text))


def documented_requirements(root):
    """Requirement identifiers defined by the chapter documents."""
    found = set()
    for path in sorted(root.glob("*.md")):
        found |= requirements_in(path.read_text(encoding="utf-8", errors="replace"))
    return found


def cited_requirements(cases):
    """Requirement identifiers cited by the acceptance registry."""
    cited = set()
    for case in cases:
        cited |= set(case.get("requirement_ids") or [])
    return cited


class AcceptanceCoverage(unittest.TestCase):
    def setUp(self):
        self.requirements = documented_requirements(CHAPTERS)
        self.cases = json.loads(REGISTRY.read_text(encoding="utf-8"))
        self.cited = cited_requirements(self.cases)

    def test_the_scan_finds_requirements_and_cases(self):
        self.assertGreater(len(self.requirements), 200, "the requirement scan stopped finding ids")
        self.assertGreater(len(self.cases), 100, "the registry scan stopped finding cases")

    def test_every_requirement_has_a_case(self):
        missing = sorted(self.requirements - self.cited)
        self.assertEqual(missing, [], "requirements with no acceptance case: " + ", ".join(missing))

    def test_every_case_cites_a_documented_requirement(self):
        unknown = sorted(self.cited - self.requirements)
        self.assertEqual(unknown, [], "cases cite requirements absent from docs/v1/docs: " + ", ".join(unknown))

    def test_an_orphan_requirement_is_reported(self):
        requirements = {"V1-AAA-001", "V1-AAA-002"}
        cited = {"V1-AAA-001"}
        self.assertEqual(sorted(requirements - cited), ["V1-AAA-002"])

    def test_an_unknown_citation_is_reported(self):
        requirements = {"V1-AAA-001"}
        cited = {"V1-AAA-001", "V1-AAA-999"}
        self.assertEqual(sorted(cited - requirements), ["V1-AAA-999"])


class DeclarationScan(unittest.TestCase):
    def scan(self, *texts):
        """Run the chapter scanner over small documents in the real Markdown forms."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for i, text in enumerate(texts):
                (root / f"chapter-{i:02d}.md").write_text(text, encoding="utf-8")
            return documented_requirements(root)

    def test_bold_and_heading_declarations_define_requirements(self):
        found = self.scan(
            "**V1-AAA-001｜身份、位置和权限分离。** 正文段落。\n",
            "### V1-AAA-002 标题声明\n\n正文段落引用 `V1-AAA-001`。\n",
            "#### V1-AAA-003 更深标题声明\n",
        )
        self.assertEqual(found, {"V1-AAA-001", "V1-AAA-002", "V1-AAA-003"})

    def test_paragraph_mentions_are_not_definitions(self):
        found = self.scan(
            "参见 `V1-AAA-001`，并对照 **V1-AAA-002** 的要求。\n",
            "- 列表项中的 **V1-AAA-003** 是行中粗体，不是声明。\n",
            "identifiers like V1-AAA-004 inside plain prose stay mentions.\n",
        )
        self.assertEqual(found, set())

    def test_indented_headings_are_not_declarations(self):
        found = self.scan("text\n\n  ### V1-AAA-001 indented heading\n")
        self.assertEqual(found, set())


if __name__ == "__main__":
    unittest.main()
