"""Relative Markdown links must work in the installed layout of each project type."""
import importlib.util
from pathlib import Path
import posixpath
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bootstrap", ROOT / "scripts/ai-bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


def file_links(text):
    """Ordinary inline relative links, excluding literal examples and fragment-only URLs."""
    fence = None
    for line in text.splitlines():
        if fence:
            if re.fullmatch(r"\s*" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*", line):
                fence = None
            continue
        opening = re.match(r"\s*(`{3,}|~{3,})", line)
        if opening:
            fence = opening[1]
            continue
        line = re.sub(r"(`+).*?\1", "literal", line)
        for url in re.findall(r"\[[^\]]*\]\(([^)\s]+)\)", line):
            target = url.partition("#")[0]
            if target and not re.match(r"^(?:[a-zA-Z][\w+.-]*:|/)", target):
                yield target


class InstalledNavigation(unittest.TestCase):
    def test_examples_are_not_dependencies(self):
        sample = ("[real](../rules/task.md#heading) and `[inline](example)`\n"
                  "~~~md\n[example](skip)\n~~~\n[`name`](next.md)\n"
                  "[same](#heading)\n[external](https://example.invalid/)\n")
        self.assertEqual(list(file_links(sample)), ["../rules/task.md", "next.md"])

    def test_each_type_can_open_its_own_guidance(self):
        sections = bootstrap.manifest((ROOT / "manifest.yaml").read_text())
        for project_type in sorted(sections):
            installed = {bootstrap.destination(name): name for name in
                         sections["universal"] + sections[project_type]}
            installed[".AI/START.md"] = "templates/ai/START.md"
            for dest, name in installed.items():
                if not name.endswith(".md"):
                    continue
                for target in file_links((ROOT / name).read_text()):
                    path = posixpath.normpath(posixpath.join(posixpath.dirname(dest), target))
                    with self.subTest(kind=project_type, source=name, target=target):
                        self.assertTrue(path in installed, path)


if __name__ == "__main__":
    unittest.main()
