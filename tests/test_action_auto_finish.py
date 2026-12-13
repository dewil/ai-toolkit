import hashlib, json, os, stat, subprocess, sys, tempfile, unittest, uuid
from pathlib import Path

SCRIPT = Path(os.path.abspath(__file__)).parents[1] / "scripts" / "action-check.py"
OLD, NEW = "OLD-FRAGMENT-X", "NEW-FRAGMENT-Y"
REC = {"id": "r", "role": "coordinator", "vendor": "unknown", "model": "unknown",
       "platform": "test", "access": "unknown", "status": "unknown", "source": "test",
       "tokens": None, "reason": "not measured"}


class AutoFinishTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.home, self.proj, self.other = (self.base / n for n in ("home", "proj", "other"))
        for d in (self.home, self.proj / ".AI", self.other):
            d.mkdir(parents=True)
        self.pid = str(uuid.uuid4())
        (self.proj / ".AI" / "project.json").write_text(json.dumps({"project_id": self.pid}))
        self.doc = self.base / "doc.txt"
        self.doc.write_text(f"head {OLD} tail\n", encoding="utf-8")

    def cli(self, *args, stdin="", project=True):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home)}
        if project:
            env["AI_TOOLKIT_PROJECT_ROOT"] = str(self.proj)
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=stdin,
                              env=env, cwd=self.other, capture_output=True,
                              text=True, timeout=60)

    def plan(self, new=NEW, project=True):
        sha = hashlib.sha256(self.doc.read_bytes()).hexdigest()
        return self.cli("plan-text", "--task", "T", "--file", str(self.doc),
                        "--source-sha256", sha, project=project,
                        stdin=json.dumps({"old": OLD, "new": new}))

    def finish(self, task="T", project=True):
        led, rec = self.base / f"l-{task}.json", self.base / f"r-{task}.json"
        led.write_text(json.dumps({"schema_version": 1, "task_id": task, "records": [REC]}))
        rec.write_text(json.dumps({"task": task, "acceptance": "pass",
                                   "cleanup": "clean", "evidence": "ok"}))
        return self.cli("finish", "--task", task, "--ledger", str(led),
                        "--receipt", str(rec), project=project)

    def record_path(self):
        name = hashlib.sha256(b"T").hexdigest() + ".json"
        return (self.home / ".local/state/ai-toolkit/projects" / self.pid
                / "exact-text" / name)

    def assert_refused(self, r):
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(r.stdout, "")
        for text in (OLD, NEW):
            self.assertNotIn(text, r.stderr)

    def test_probe_unchanged_text_is_refused(self):
        p = self.plan()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stdout, r"\A[0-9a-f]{64}\n\Z")
        self.assert_refused(self.finish())
        self.assert_refused(self.finish())  # repeat stays refused

    def test_applied_text_is_accepted(self):
        self.assertEqual(self.plan().returncode, 0)
        self.doc.write_text(f"head {NEW} tail\n", encoding="utf-8")
        r = self.finish()
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["text"], "exact")
        self.assertIn("coverage", out)
        self.assertIn("cleanup", out)

    def test_record_storage_and_idempotence(self):
        first = self.plan()
        self.assertEqual(first.returncode, 0, first.stderr)
        path = self.record_path()
        self.assertTrue(path.is_file())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        data = path.read_bytes()
        for text in (OLD, NEW):
            self.assertNotIn(text.encode(), data)
        again = self.plan()
        self.assertEqual((again.returncode, again.stdout), (0, first.stdout))
        other = self.plan(new="OTHER-FRAGMENT-Z")
        self.assertNotEqual(other.returncode, 0)
        self.assertEqual(path.read_bytes(), data)
        self.assert_refused(self.finish())

    def test_controls_without_plan_or_project(self):
        self.assertEqual(self.finish().returncode, 0)          # no plan registered
        self.assertEqual(self.plan().returncode, 0)
        self.assertEqual(self.finish(task="U").returncode, 0)  # other task unaffected
        r = self.finish(project=False)                         # no launcher variable
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_plan_without_project_variable(self):
        r = self.plan(project=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.record_path().exists())

    def test_corrupted_record_blocks(self):
        self.assertEqual(self.plan().returncode, 0)
        self.record_path().write_text("not json")
        r = self.finish()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.record_path().read_text(), "not json")

    def test_failed_source_check_creates_no_plan(self):
        r = self.cli("plan-text", "--task", "T", "--file", str(self.doc),
                     "--source-sha256", "0" * 64,
                     stdin=json.dumps({"old": OLD, "new": NEW}))
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.record_path().exists())


if __name__ == "__main__":
    unittest.main()
