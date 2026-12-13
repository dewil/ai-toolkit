import json
import os
import unittest
from pathlib import Path
from test_codex_sandbox import SandboxFixture


class SddPrelaunchTests(SandboxFixture):
    def setup_att(self, wt, common, mode=0o600, dirmode=0o700, **over):
        d = common / "ai-toolkit-sdd"
        d.mkdir(exist_ok=True)
        os.chmod(d, dirmode)
        name = Path(self.git("rev-parse", "--absolute-git-dir", root=wt)).name
        data = {"schema_version": 1, "root": str(wt.resolve()),
                "head": self.git("rev-parse", "HEAD", root=wt),
                "task": "task-1", "author_model": "model-a",
                "tester_model": "model-b", "red": "confirmed",
                "evidence_sha256": "a" * 64}
        data.update(over)
        for k in [k for k, v in over.items() if v is ...]:
            del data[k]
        f = d / (name + ".json")
        if f.is_symlink() or f.exists():
            f.unlink()
        f.write_text(json.dumps(data))
        os.chmod(f, mode)
        return f

    def run_impl(self, wt):
        return self.invoke(mode="implement", target=wt, dry=True)

    def assert_blocked(self, r):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("SDD", r.stdout + r.stderr)
        self.no_codex()

    def test_absent_dir_keeps_behavior(self):
        wt, common = self.worktree()
        self.assertFalse((common / "ai-toolkit-sdd").exists())
        r = self.run_impl(wt)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.no_codex()

    def test_existing_dir_without_attestation_blocks(self):
        wt, common = self.worktree()
        (common / "ai-toolkit-sdd").mkdir(mode=0o700)
        self.assert_blocked(self.run_impl(wt))

    def test_valid_attestation_allows_plan(self):
        wt, common = self.worktree()
        self.setup_att(wt, common)
        r = self.run_impl(wt)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("SDD", r.stderr)
        self.no_codex()

    def test_audit_passes_with_and_without_attestation(self):
        wt, common = self.worktree()
        (common / "ai-toolkit-sdd").mkdir(mode=0o700)
        r = self.invoke(mode="audit", target=wt, dry=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.setup_att(wt, common)
        r = self.invoke(mode="audit", target=wt, dry=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_invalid_fields_block(self):
        wt, common = self.worktree()
        bad = {"schema_version": 2, "root": str(wt.resolve()) + "/x",
               "head": "0" * 40, "task": "", "red": "pending",
               "author_model": "unknown", "tester_model": "unknown",
               "evidence_sha256": "A" * 64}
        bad_more = [{"head": self.git("rev-parse", "HEAD", root=wt)[:7]},
                    {"tester_model": "model-a"}, {"author_model": ""},
                    {"evidence_sha256": "a" * 63}, {"extra": 1},
                    {"task": 5}, {"schema_version": True}]
        cases = [{k: v} for k, v in bad.items()] + bad_more
        cases += [{k: ...} for k in bad]
        for over in cases:
            with self.subTest(over=over):
                self.setup_att(wt, common, **over)
                self.assert_blocked(self.run_impl(wt))

    def test_stale_commit_blocks(self):
        wt, common = self.worktree()
        self.setup_att(wt, common)
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit",
                 "--allow-empty", "-m", "new", root=wt)
        self.assert_blocked(self.run_impl(wt))

    def test_dirty_or_new_files_block(self):
        wt, common = self.worktree()
        self.setup_att(wt, common)
        (wt / "visible.txt").write_text("changed\n")
        self.assert_blocked(self.run_impl(wt))
        self.git("checkout", "--", "visible.txt", root=wt)
        self.assertEqual(self.run_impl(wt).returncode, 0)
        (wt / "new.txt").write_text("x")
        self.assert_blocked(self.run_impl(wt))

    def test_wrong_permissions_block(self):
        wt, common = self.worktree()
        self.setup_att(wt, common, mode=0o644)
        self.assert_blocked(self.run_impl(wt))
        self.setup_att(wt, common, dirmode=0o755)
        self.assert_blocked(self.run_impl(wt))

    def test_other_name_or_symlink_blocks(self):
        wt, common = self.worktree()
        f = self.setup_att(wt, common)
        other = f.with_name("other.json")
        f.rename(other)
        self.assert_blocked(self.run_impl(wt))
        f.symlink_to(other)
        self.assert_blocked(self.run_impl(wt))


if __name__ == "__main__":
    unittest.main()
