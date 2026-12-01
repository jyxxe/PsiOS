"""Every v1 requirement needs an acceptance case, and every case must cite real ones."""
import json
import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
CHAPTERS = REPO / "docs" / "v1" / "docs"
REGISTRY = REPO / "docs" / "v1" / "registries" / "test-cases.json"
REQUIREMENT = re.compile(r"\bV1-[A-Z]{2,}-\d{3}\b")


def requirements_in(text):
    """Requirement identifiers mentioned by one document."""
    return set(REQUIREMENT.findall(text))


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


if __name__ == "__main__":
    unittest.main()
