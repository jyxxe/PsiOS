"""Every relative link fragment resolves to a heading or explicit anchor in its target document."""
import pathlib
import re
import tempfile
import unittest
from urllib.parse import unquote

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
README = REPO / "README.md"
LINK = re.compile(r"(?<!!)\[[^\]\n]*\]\(([^)\n]+)\)")
IGNORED = ("http://", "https://", "mailto:", "ftp:")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")
EXPLICIT = re.compile(r"""<a\b[^>]*?\s(?:name|id)\s*=\s*(["'])([^"']+)\1""", re.IGNORECASE)
# Forgejo turns `5.` / `9.11` / the fullwidth colon into hyphens, so these GitHub-style
# fragments miss its generated heading IDs. Cross-file links keep the fragment unprefixed,
# so an explicit anchor named after the GitHub slug restores navigation on both renderers.
FORGEJO_INCOMPATIBLE = {
    ("docs/v1/docs/07-applications-packages-gui.md", "5-psios-shell浏览器桌面工作环境"),
    ("docs/v1/docs/09-agents-models-protocols.md", "911-agent-通用产物接口"),
    ("docs/v1/docs/11-workflows-projects.md", "118-project-与-workitem"),
}


def anchor(heading):
    """Approximate GitHub's heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def anchors(path):
    text = path.read_text(encoding="utf-8", errors="replace")
    found = set()
    unfenced = []
    fence = None
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is not None:
            if marker:
                run, rest = marker.groups()
                if run[0] == fence[0] and len(run) >= len(fence) and not rest.strip(" \t"):
                    fence = None
            continue
        if marker:
            run, rest = marker.groups()
            if run[0] == "~" or "`" not in rest:
                fence = run
                continue
        unfenced.append(line)
        if match := HEADING.match(line):
            found.add(anchor(match.group(1)))
    explicit = {match.group(2) for match in EXPLICIT.finditer("\n".join(unfenced))}
    return found | explicit


def fragments(path):
    """Yield (target document, decoded fragment) for each local or same-page fragment link."""
    text = path.read_text(encoding="utf-8", errors="replace")
    for match in LINK.finditer(text):
        target = match.group(1).strip().split(' "', 1)[0].strip("<>")
        if target.startswith(IGNORED) or "#" not in target:
            continue
        name, fragment = target.split("#", 1)
        if not fragment:
            continue
        filename = name.split("?", 1)[0]
        document = (path.parent / unquote(filename)) if filename else path
        if document.suffix == ".md" and document.exists():
            yield document, unquote(fragment)


def broken_fragments(documents):
    """Return "document -> target#fragment" for every fragment absent from its target headings."""
    problems = []
    for path in documents:
        for document, fragment in fragments(path):
            if fragment not in anchors(document):
                problems.append(f"{path} -> {document}#{fragment}")
    return problems


def scanned_documents():
    return [*sorted(DOCS.rglob("*.md")), README]


class DocumentAnchors(unittest.TestCase):
    def test_every_top_level_fragment_resolves(self):
        problems = broken_fragments(scanned_documents())
        self.assertEqual(problems, [], "broken anchors: " + "; ".join(problems))

    def test_fragments_in_encoded_paths_are_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            target = root / "guide #1.md"
            target.write_text("# Present\n", encoding="utf-8")
            source = root / "doc.md"
            source.write_text(
                "[ok](guide%20%231.md?view=plain#present) [bad](guide%20%231.md?view=plain#missing)\n",
                encoding="utf-8",
            )
            self.assertEqual(broken_fragments([source]), [f"{source} -> {target}#missing"])

    def test_headings_inside_fences_do_not_define_anchors(self):
        with tempfile.TemporaryDirectory() as temp:
            page = pathlib.Path(temp) / "page.md"
            page.write_text(
                "# Before\n\n````bash\n# Comment\n```\n# Still code\n````\n"
                "\n~~~text\n# Also code\n~~~\n\n# After\n"
                "\n[ok](#before) [ok](#after) [bad](#comment) "
                "[bad](#still-code) [bad](#also-code)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                broken_fragments([page]),
                [f"{page} -> {page}#{name}" for name in ("comment", "still-code", "also-code")],
            )

    def test_a_missing_fragment_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "target.md").write_text("# 已有标题\n\n## Second\n", encoding="utf-8")
            (root / "doc.md").write_text(
                "[ok](target.md#已有标题) [ok](target.md#second) [bad](target.md#不存在)\n",
                encoding="utf-8")
            problems = broken_fragments([root / "doc.md"])
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("#不存在", problems[0])

    def test_same_page_fragments_are_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "page.md").write_text(
                "# Top\n\n## Detail\n\n[ok](#detail) [bad](#missing)\n", encoding="utf-8")
            problems = broken_fragments([root / "page.md"])
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("#missing", problems[0])

    def test_fenced_explicit_anchors_are_not_real_anchors(self):
        with tempfile.TemporaryDirectory() as temp:
            page = pathlib.Path(temp) / "page.md"
            page.write_text(
                "# Top\n\n```html\n<a name=\"code-only\"></a>\n<a id=\"code-id\"></a>\n```\n\n"
                "<a name=\"real-name\"></a>\n<a id=\"real-id\"></a>\n<a data-id=\"data-only\"></a>\n\n"
                "[bad](#code-only) [bad](#code-id) [ok](#real-name) [ok](#real-id) [bad](#data-only)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                broken_fragments([page]),
                [f"{page} -> {page}#{name}" for name in ("code-only", "code-id", "data-only")],
            )

    def test_explicit_named_anchors_are_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "target.md").write_text(
                '<a name="old-slug"></a>\n\n## New title\n', encoding="utf-8")
            (root / "doc.md").write_text(
                "[ok](target.md#old-slug) [bad](target.md#older-slug)\n", encoding="utf-8")
            problems = broken_fragments([root / "doc.md"])
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("#older-slug", problems[0])

    def test_forgejo_incompatible_fragments_have_explicit_anchors(self):
        referenced = {fragment for document in scanned_documents()
                      for _, fragment in fragments(document)}
        for relative, fragment in FORGEJO_INCOMPATIBLE:
            self.assertIn(fragment, referenced, f"{fragment} is no longer linked")
            text = (REPO / relative).read_text(encoding="utf-8")
            explicit = {match.group(2) for match in EXPLICIT.finditer(text)}
            self.assertIn(fragment, explicit, f"{relative} lacks <a name={fragment!r}>")


if __name__ == "__main__":
    unittest.main()