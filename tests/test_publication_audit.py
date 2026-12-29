"""Contract tests for the exact audit_pattern program embedded in the skill.

Only synthetic repositories are read; no network, hooks or global Git config.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
SKILL = ROOT.parent / "skills/repo-publication/SKILL.md"


def extract_program():
    text = SKILL.read_text()
    matches = re.findall(r'audit_pattern\(\) \{\npython3 - "\$@" <<\'PY\'\n(.*?)\nPY\n\}', text, re.S)
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one embedded audit program")
    source = matches[0]
    return compile(source, str(SKILL) + "::audit_pattern", "exec")


PROGRAM = extract_program()
NUMBER = b"1111111111\n"  # Deliberately fabricated, never copied from real material.
PATTERN = r"\b[0-9]{10,12}\b"


class PublicationAudit(unittest.TestCase):
    def setUp(self):
        # A fresh exec namespace runs the extracted program in this process.
        # At most this Python process and one Git child run simultaneously.
        self.tmp = tempfile.TemporaryDirectory(prefix="publication-test-", dir=ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("GIT_") and k != "AUDIT_PATHS"}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid",
                        PYTHONDONTWRITEBYTECODE="1")
        self.git("-c", "init.templateDir=", "init", "--initial-branch=main")
        self.git("config", "core.hooksPath", str(self.repo / "no-hooks"))
        self.git("config", "commit.gpgSign", "false")
        self.git("config", "tag.gpgSign", "false")

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args],
                                env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode().strip()

    def put(self, path, data=NUMBER):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "--allow-empty", "-m", "Synthetic fixture")
        return self.git("rev-parse", "HEAD")

    def audit(self, pattern=PATTERN, *, paths=None, names=False):
        arguments = ["audit_pattern", "--names", pattern] if names else ["audit_pattern", pattern]
        env = self.env.copy()
        if paths is not None:
            env["AUDIT_PATHS"] = paths
        output, error = io.StringIO(), io.StringIO()
        old_cwd, old_argv, old_env = Path.cwd(), sys.argv, os.environ.copy()
        code = 0
        try:
            os.chdir(self.repo)
            sys.argv = arguments
            os.environ.clear()
            os.environ.update(env)
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                try:
                    exec(PROGRAM, {"__name__": "__main__"})
                except SystemExit as exc:
                    code = exc.code
        finally:
            os.chdir(old_cwd)
            sys.argv = old_argv
            os.environ.clear()
            os.environ.update(old_env)
        self.assertEqual(error.getvalue(), "")
        self.assertNotIn(NUMBER.decode().strip(), output.getvalue())
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        allowed = {"file", "line", "count", "binary_count", "tree_count", "history_count", "error_count"}
        self.assertTrue(all(set(row) <= allowed for row in rows))
        return code, rows

    def counts(self, expected, **kwargs):
        code, rows = self.audit(**kwargs)
        self.assertEqual(code, 0)
        self.assertEqual(rows[-1], dict(zip(("tree_count", "history_count"), expected)))
        return rows[:-1]

    def test_filtered_blob_first_seen_outside_tests(self):
        # Same commit fixes ls-tree ordering, independent of rev-list dates.
        self.put("a.txt")
        self.put("tests/fixture.txt")
        self.commit()
        self.git("rm", "--", "a.txt", "tests/fixture.txt")
        self.commit()
        rows = self.counts((0, 1), paths=r"test|fixture")
        self.assertEqual(rows, [{"file": "tests/fixture.txt", "line": 1, "count": 1}])

    def test_replace_refs_do_not_hide_history(self):
        self.put("tests/fixture.txt")
        leaked = self.commit()
        self.git("rm", "--", "tests/fixture.txt")
        clean = self.commit()
        self.git("replace", f"{leaked}^{{tree}}", f"{clean}^{{tree}}")
        self.counts((0, 1))

    def test_plain_search_deduplicates_content(self):
        self.put("a.txt")
        self.put("tests/fixture.txt")
        self.commit()
        self.counts((2, 1))

    def test_rename_checks_both_names(self):
        self.put("old.fixture")
        self.commit()
        self.git("mv", "old.fixture", "new.fixture")
        self.commit()
        self.counts((1, 1))
        rows = self.counts((1, 2), names=True, pattern=r"\.fixture$")
        self.assertEqual({r["file"] for r in rows}, {"new.fixture", "old.fixture"})

    def test_deleted_file_only_in_history(self):
        self.put("gone.txt")
        self.commit()
        self.git("rm", "--", "gone.txt")
        self.commit()
        self.counts((0, 1))

    def test_other_branch_is_scanned(self):
        self.commit()
        self.git("checkout", "-b", "side")
        self.put("branch.txt")
        self.commit()
        self.git("checkout", "main")
        self.counts((0, 1))

    def test_tag_only_commit_is_scanned(self):
        self.commit()
        self.git("checkout", "-b", "temporary")
        self.put("tagged.txt")
        self.commit()
        self.git("tag", "fixture-tag")
        self.git("checkout", "main")
        self.git("branch", "-D", "temporary")
        self.assertEqual(self.git("branch", "--list", "temporary"), "")
        self.counts((0, 1))

    def test_binary_is_reported_without_contents(self):
        self.put("image.bin", b"\x00" + NUMBER)
        self.commit()
        rows = self.counts((0, 0))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r.get("binary_count") == 1 for r in rows))

    def test_filter_and_plain_search_are_independent(self):
        self.put("a.txt", b"1111111111\n2222222222\n")
        self.put("tests/fixture.txt")
        self.commit()
        self.counts((1, 1), paths=r"^\.?/?tests/")
        self.counts((3, 3))

    def test_matching_duplicates_are_still_deduplicated(self):
        self.put("tests/a.txt")
        self.put("tests/b.txt")
        self.commit()
        self.counts((2, 1), paths=r"test")

    def test_filename_filter_retains_eligible_rename(self):
        self.put("old.fixture")
        self.commit()
        # git mv requires the target directory to exist.
        (self.repo / "tests").mkdir(exist_ok=True)
        self.git("mv", "old.fixture", "tests/new.fixture")
        self.commit()
        self.counts((1, 1), names=True, pattern=r"\.fixture$", paths=r"test")

    def test_bad_pattern_stops_audit(self):
        self.commit()
        code, rows = self.audit(pattern="[")
        self.assertEqual(code, 1)
        self.assertEqual(rows, [{"error_count": 1}])

    def test_git_error_stops_audit(self):
        self.commit()
        self.env["GIT_DIR"] = str(self.repo / "absent-git")
        code, rows = self.audit()
        self.assertEqual(code, 1)
        self.assertEqual(rows, [{"error_count": 1}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
