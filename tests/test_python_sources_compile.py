"""Every Python source must parse; unittest discover only imports ``test_*.py``."""
import os
import pathlib
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git"}


def python_sources(root):
    """Yield every ``*.py`` below ``root``, skipping version-control metadata."""
    for base, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        for name in files:
            if name.endswith(".py"):
                yield pathlib.Path(base, name)


def syntax_problems(sources):
    """Return ``path:line: message`` for each source that fails to parse."""
    problems = []
    for path in sources:
        try:
            compile(path.read_bytes(), str(path), "exec")
        except SyntaxError as error:
            problems.append(f"{path}:{error.lineno}:{error.offset}: {error.msg}")
    return problems


class PythonSources(unittest.TestCase):
    def test_every_python_source_parses(self):
        sources = list(python_sources(REPO))
        self.assertGreater(len(sources), 200, "the source scan stopped finding files")
        self.assertEqual(syntax_problems(sources), [])

    def test_a_broken_source_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp, "broken.py")
            path.write_text("def broken(:\n", encoding="utf-8")
            problems = syntax_problems(list(python_sources(temp)))
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("broken.py", problems[0])


if __name__ == "__main__":
    unittest.main()
