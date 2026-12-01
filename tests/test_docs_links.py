"""Top-level docs and the repository README keep every relative link resolvable; docs/v1 has its own checker."""
import pathlib
import tempfile
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
README = REPO / "README.md"
EXCLUDED = ("v1",)
LINK = re.compile(r"(?<!!)\[[^\]\n]*\]\(([^)\n]+)\)")
IGNORED = ("http://", "https://", "mailto:", "ftp:", "#")


def relative_targets(text):
    """Yield each relative link target of one markdown document."""
    for match in LINK.finditer(text):
        target = match.group(1).strip().split(' "', 1)[0].strip("<>")
        if target.startswith(IGNORED):
            continue
        path = target.split("#", 1)[0]
        if path:
            yield path


def broken_links(root, excluded=EXCLUDED):
    """Return "document -> target" for every relative link that does not resolve."""
    problems = []
    for path in sorted(root.rglob("*.md")):
        parts = path.relative_to(root).parts
        if parts and parts[0] in excluded:
            continue
        for target in relative_targets(path.read_text(encoding="utf-8", errors="replace")):
            if not (path.parent / target).exists():
                problems.append(f"{path} -> {target}")
    return problems


class DocumentLinks(unittest.TestCase):
    def test_every_top_level_relative_link_resolves(self):
        problems = broken_links(DOCS)
        self.assertEqual(problems, [], "broken relative links: " + "; ".join(problems))

    def test_repository_readme_relative_links_resolve(self):
        problems = [f"README.md -> {target}"
                    for target in relative_targets(README.read_text(encoding="utf-8", errors="replace"))
                    if not (README.parent / target).exists()]
        self.assertEqual(problems, [], "broken relative links: " + "; ".join(problems))

    def test_relative_targets_ignores_anchors_and_absolute_urls(self):
        text = "[a](../tests/x.py) [b](#section) [c](https://example.invalid) [d](README.md#frag)"
        self.assertEqual(list(relative_targets(text)), ["../tests/x.py", "README.md"])

    def test_a_missing_target_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "doc.md").write_text("[missing](gone.md)\n", encoding="utf-8")
            problems = broken_links(root, excluded=())
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("gone.md", problems[0])


if __name__ == "__main__":
    unittest.main()
