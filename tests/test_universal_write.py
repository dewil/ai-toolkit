import subprocess
import sys
import unittest
from pathlib import Path
import test_sdd_write_gate as gate
import test_codex_sandbox as sandbox

ROOT = Path(__file__).resolve().parents[1]
MODELS = ["gpt-6.2-sol", "claude-sonnet-5-5", "kimi", "deepseek-flash"]


class UniversalWriteTests(sandbox.SandboxFixture):
    def snap(self, wt):
        return {p: p.read_bytes() for p in Path(wt).rglob("*")
                if p.is_file() and ".git" not in p.parts}

    def run_cli(self, wt, model, task="task-1", dry=False):
        cmd = [sys.executable, "-B", str(ROOT / "scripts" / "action-check.py"),
               "write", "--worktree", str(wt), "--task", task, "--model", model]
        if dry:
            cmd.append("--dry-run")
        before = self.snap(wt)
        res = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
        self.assertEqual(before, self.snap(wt), "исходники изменены")
        return res

    def prepared(self, model):
        wt, common = self.worktree()
        rec = gate.SddPrelaunchTests.setup_att(
            self, wt, common, author_model=model, tester_model="other")
        return wt, rec

    def test_vendors_independent(self):
        wt, common = self.worktree()
        for model in MODELS:
            with self.subTest(model=model):
                rec = gate.SddPrelaunchTests.setup_att(
                    self, wt, common, author_model=model, tester_model="other")
                self.assertEqual(0, self.run_cli(wt, model, dry=True).returncode)
                self.assertTrue(rec.exists())
                self.assertEqual(0, self.run_cli(wt, model).returncode)
                self.assertFalse(rec.exists())
                self.assertEqual(2, self.run_cli(wt, model).returncode)

    def test_empty_permit_refused(self):
        wt, _ = self.worktree()
        self.assertEqual(2, self.run_cli(wt, "gpt-6.2-sol").returncode)

    def test_foreign_task_refused(self):
        wt, _ = self.prepared("gpt-6.2-sol")
        self.assertEqual(2, self.run_cli(wt, "gpt-6.2-sol", task="task-2").returncode)

    def test_other_model_refused(self):
        wt, _ = self.prepared("gpt-6.2-sol")
        self.assertEqual(2, self.run_cli(wt, "claude-sonnet-5-5").returncode)

    def test_dry_run_does_not_consume(self):
        wt, rec = self.prepared("gpt-6.2-sol")
        before = rec.read_bytes()
        self.assertEqual(0, self.run_cli(wt, "gpt-6.2-sol", dry=True).returncode)
        self.assertEqual(before, rec.read_bytes())
        self.assertEqual(0, self.run_cli(wt, "gpt-6.2-sol").returncode)

    def test_success_then_replay_refused(self):
        wt, _ = self.prepared("gpt-6.2-sol")
        self.assertEqual(0, self.run_cli(wt, "gpt-6.2-sol").returncode)
        self.assertEqual(2, self.run_cli(wt, "gpt-6.2-sol").returncode)


if __name__ == "__main__":
    unittest.main()
