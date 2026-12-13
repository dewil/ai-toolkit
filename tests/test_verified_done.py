import hashlib, json, os, subprocess, sys, tempfile, unittest, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REC = {"id": "r", "role": "coordinator", "vendor": "unknown", "model": "unknown", "platform": "test",
       "access": "unknown", "status": "unknown", "source": "test", "tokens": None, "reason": "not measured"}
OLD, NEW = "OLDSECRET", "NEWSECRET"


def card(tid):
    meta = {"id": tid, "status": "done", "priority": "medium",
            "ai_task": {"schema_version": 1, "phase": "done", "owner": "team", "assignments": [],
                        "updated_at": "2026-10-15T09:00:00Z", "updated_by": "team", "next_step": None,
                        "blocker": None, "handoff": None, "excluded_phases": [], "evidence": []}}
    return "---\n" + json.dumps(meta) + "\n---\n# Title\n"


class VerifiedDoneTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(os.path.realpath(self._td.name))
        self.home, self.proj = self.tmp / "home", self.tmp / "proj"
        (self.proj / ".AI").mkdir(parents=True)
        (self.proj / "docs" / "done").mkdir(parents=True)
        (self.proj / "docs" / "backlog").mkdir()
        self.home.mkdir()
        (self.proj / ".AI" / "project.json").write_text(json.dumps({"project_id": str(uuid.uuid4())}))
        self.doc = self.proj / "docs" / "spec.txt"
        self.doc.write_text(f"alpha {OLD} omega\n")
        self.base = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self.env = dict(self.base, AI_TOOLKIT_PROJECT_ROOT=str(self.proj))
        (self.tmp / "L.json").write_text(json.dumps({"schema_version": 1, "task_id": "T", "records": [REC]}))
        (self.tmp / "R.json").write_text(json.dumps(
            {"task": "T", "acceptance": "pass", "cleanup": "clean", "evidence": "ok"}))

    def run_cli(self, script, *args, stdin=None, env=True, cwd=ROOT):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / script), *map(str, args)],
                              cwd=cwd, input=stdin, capture_output=True, text=True,
                              env=self.env if env else self.base)

    def plan(self):
        sha = hashlib.sha256(self.doc.read_bytes()).hexdigest()
        r = self.run_cli("action-check.py", "plan-text", "--task", "T", "--file", self.doc,
                         "--source-sha256", sha, stdin=json.dumps({"old": OLD, "new": NEW}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^[0-9a-f]{64}$")

    def fix_doc(self):
        self.doc.write_text(f"alpha {NEW} omega\n")

    def put_cards(self, *ids):
        for i in ids:
            (self.proj / "docs" / "done" / f"{i}.md").write_text(card(i))

    def finish(self, cwd=ROOT):
        return self.run_cli("action-check.py", "finish", "--task", "T", "--ledger", self.tmp / "L.json",
                            "--receipt", self.tmp / "R.json", cwd=cwd)

    def overview(self, env=True):
        r = self.run_cli("task-overview.py", "--root", self.proj, "--json", env=env)
        return r, (json.loads(r.stdout) if r.stdout.strip() else {})

    def ids(self, data):
        return {t.get("task_id") for t in data.get("tasks", [])}

    def test_manual_done_without_finish_is_unverified(self):
        self.plan(); self.fix_doc(); self.put_cards("T", "N")
        r, data = self.overview()
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("partial", json.dumps(data.get("coverage")))
        self.assertNotIn("T", self.ids(data))
        self.assertIn("N", self.ids(data))
        self.assertIn(("unverified_text_completion", "T"),
                      {(d.get("code"), d.get("task_id")) for d in data.get("diagnostics", [])})

    def test_failed_finish_gives_no_confirmation(self):
        self.plan(); self.put_cards("T")  # документ не исправлен
        f = self.finish()
        self.assertEqual(f.returncode, 2)
        self.assertEqual(f.stdout, "")
        self.assertNotIn(OLD, f.stderr)
        r, data = self.overview()
        self.assertEqual(r.returncode, 3)
        self.assertNotIn("T", self.ids(data))

    def test_successful_finish_confirms_and_survives_later_edits(self):
        self.plan(); self.fix_doc(); self.put_cards("T", "N")
        f = self.finish(cwd=self.tmp)  # другой cwd, проект задан переменной
        self.assertEqual(f.returncode, 0, f.stderr)
        self.assertEqual(json.loads(f.stdout).get("text"), "exact")
        r, data = self.overview()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("complete", json.dumps(data.get("coverage")))
        self.assertEqual(self.ids(data), {"T", "N"})
        for leak in (NEW, OLD, str(self.doc)):
            self.assertNotIn(leak, r.stdout + r.stderr)
        self.doc.write_text("unrelated later edit\n")
        self.assertEqual(self.overview()[0].returncode, 0)
        again = self.finish()
        self.assertEqual(again.returncode, 2)
        self.assertEqual(again.stdout, "")

    def test_controls_without_plan_or_without_variable(self):
        self.put_cards("N")  # карточка без плана, переменная задана
        r, data = self.overview()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.ids(data), {"N"})
        self.plan(); self.fix_doc(); self.put_cards("T")
        r, data = self.overview(env=False)  # без переменной обзор только файловый
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.ids(data), {"T", "N"})


    def test_cancelled_and_backlog_unchanged(self):
        self.plan()
        self.put_cards("T")
        path = self.proj / "docs/done/T.md"
        meta = json.loads(card("T").splitlines()[1])
        meta["status"] = "cancelled"
        meta["ai_task"]["blocker"] = {"reason": "withdrawn"}
        path.write_text("---\n" + json.dumps(meta) + "\n---\n# Title\n")
        r, data = self.overview()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(data["tasks"][0]["status"], "cancelled")
        meta["status"] = "in_progress"
        meta["ai_task"].update(phase="acceptance", blocker=None,
                               next_step=dict(actor="team", action="review"))
        path = path.rename(self.proj / "docs/backlog/T.md")
        path.write_text("---\n" + json.dumps(meta) + "\n---\n# Title\n")
        r, data = self.overview()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.ids(data), {"T"})

    def test_broken_state_and_history(self):
        self.plan()
        self.fix_doc()
        self.assertEqual(self.finish().returncode, 0)
        self.put_cards("T", "N")
        self.doc.unlink()
        self.assertEqual(self.overview()[0].returncode, 0)
        plan, = self.home.rglob("exact-text/*.json")
        proof = plan.with_suffix(".verified")
        self.assertEqual(proof.read_bytes(), hashlib.sha256(plan.read_bytes()).hexdigest().encode())
        for path in (proof, plan):
            original = path.read_bytes()
            path.write_bytes(b"corrupt")
            r, data = self.overview()
            self.assertEqual(r.returncode, 3)
            self.assertEqual(self.ids(data), {"N"})
            self.assertNotIn(str(path), r.stdout + r.stderr)
            self.assertEqual(path.read_bytes(), b"corrupt")
            path.write_bytes(original)
            path.chmod(0o644)
            self.assertEqual(self.overview()[0].returncode, 3)
            path.chmod(0o600)
            other = path.rename(self.tmp / path.name)
            path.symlink_to(other)
            self.assertEqual(self.overview()[0].returncode, 3)
            path.unlink()
            other.rename(path)
        self.assertEqual(self.overview()[0].returncode, 0)


if __name__ == "__main__":
    unittest.main()
