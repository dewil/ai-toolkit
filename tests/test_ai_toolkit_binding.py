"""Contract checks based on independent Stage B scenarios."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "scripts" / "ai-toolkit.py"
ID = "781efda5-61ff-41a6-8a4c-a2e1cd826848"
TOOL = """import json, os, sys
from pathlib import Path
from helper import value
print(json.dumps([value, os.environ["AI_TOOLKIT_PROJECT_ROOT"], str(Path.cwd()),
                  sys.argv[1:], sys.stdin.read()]))
sys.stderr.write("synthetic-stderr\\n")
sys.exit(17)
"""


class BindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(self.unlock, temp.name)
        self.base = Path(temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        (self.repo / "scripts").mkdir()
        self.home = self.base / "home"
        self.home.mkdir()
        self.data = self.base / "data"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
                    "XDG_DATA_HOME": str(self.data), "LC_ALL": "C.UTF-8"}
        self.git("init", "-q")
        (self.repo / "manifest.yaml").write_text(
            "universal:\n  - scripts/demo.py\n  - scripts/helper.py\n",
        )
        self.old = self.revision("first")

    @staticmethod
    def unlock(folder):
        for parent, _, _ in os.walk(folder):
            os.chmod(parent, 0o700)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, env=self.env, text=True, timeout=8,
        ).strip()

    def revision(self, value):
        (self.repo / "scripts" / "demo.py").write_text(TOOL)
        (self.repo / "scripts" / "helper.py").write_text(f"value = {value!r}\n")
        self.git("add", ".")
        self.git("commit", "-qm", value)
        return self.git("rev-parse", "HEAD")

    def invoke(self, *args, cwd=None, stdin="", extra_env=None):
        return subprocess.run(
            [sys.executable, "-B", str(CLI), *args], cwd=cwd or self.base,
            env={**self.env, **(extra_env or {})}, text=True, input=stdin,
            capture_output=True, timeout=15,
        )

    def project(self, name, revision):
        root = self.base / name
        record = root / ".AI" / "canon"
        record.mkdir(parents=True)
        (root / ".AI" / "project.json").write_text(json.dumps({"project_id": ID}))
        self.pin(root, revision)
        return root

    def pin(self, root, revision):
        path = root / ".AI" / "canon" / "canon.state.json"
        path.write_text(json.dumps({
            "project_id": ID, "source": {"commit_sha": revision},
            "source_files": {
                "scripts/demo.py": {"path": "scripts/demo.py",
                                    "sha256": sha256(TOOL.encode()).hexdigest()},
            },
        }))

    def install(self, revision):
        result = self.invoke("install", "--source-repo", str(self.repo), "--revision", revision)
        self.assertEqual(result.returncode, 0, result.stderr)

    def bind(self, root, revision, tool="scripts/demo.py"):
        return self.invoke("bind", "--root", str(root), "--revision", revision, "--allow", tool)

    def test_exact_dispatch_and_distinct_physical_roots(self):
        self.install(self.old)
        new = self.revision("second")
        self.install(new)
        a, b = self.project("alpha", self.old), self.project("beta", new)
        for root, pin in ((a, self.old), (b, new), (a, self.old)):
            result = self.bind(root, pin)
            self.assertEqual(result.returncode, 0, result.stderr)
        sub = a / "child"
        sub.mkdir()
        for argv, here, root, value in (
            (["run", "demo.py"], sub, a, "first"),
            (["run", "--root", str(b), "scripts/demo.py"], self.base, b, "second"),
        ):
            result = self.invoke(*argv, "--", "a; $b", "--option=two words", cwd=here,
                                 stdin="exact\n", extra_env={"AI_TOOLKIT_PROJECT_ROOT": "/wrong"})
            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertEqual(json.loads(result.stdout),
                             [value, str(root), str(here), ["a; $b", "--option=two words"], "exact\n"])
            self.assertEqual(result.stderr, "synthetic-stderr\n")
        self.assertEqual({p.name for p in a.iterdir()}, {".AI", "child"})
        self.assertEqual({p.name for p in b.iterdir()}, {".AI"})

    def test_rejects_unbound_selection_and_drift_before_dispatch(self):
        self.install(self.old)
        new = self.revision("second")
        self.install(new)
        a = self.project("alpha", self.old)
        for result in (self.bind(a, new), self.bind(a, self.old, "scripts/helper.py")):
            self.assertEqual(result.returncode, 2)
            self.assertTrue(result.stderr)
        self.assertEqual(self.invoke("run", "--root", str(a), "demo.py").returncode, 2)
        self.assertEqual(self.bind(a, self.old).returncode, 0)
        denied = self.invoke("run", "--root", str(a), "helper.py")
        self.assertEqual(denied.returncode, 2)
        self.assertFalse(denied.stdout)
        self.pin(a, new)
        denied = self.invoke("run", "--root", str(a), "demo.py")
        self.assertEqual(denied.returncode, 2)
        self.assertFalse(denied.stdout)


    def test_move_plan_checks_actual_bytes_without_writes(self):
        self.install(self.old)
        root = self.project("alpha", self.old)
        path = root / "scripts" / "demo.py"
        path.parent.mkdir()
        path.write_text(TOOL)
        path.chmod(0o755)
        state_path = root / ".AI" / "canon" / "canon.state.json"
        state = json.loads(state_path.read_text())
        state["source_files"]["scripts/demo.py"]["mode"] = "100755"
        state_path.write_text(json.dumps(state))
        before = state_path.read_bytes()
        def plan():
            r = self.invoke("plan-relocate", "--root", str(root))
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)
        observed = plan()
        self.assertEqual(observed["files"][0]["status"], "eligible")
        self.assertEqual(observed, plan())
        self.assertEqual(path.read_text(), TOOL)
        path.write_text("changed")
        altered = plan()
        self.assertEqual(altered["files"][0]["status"], "modified")
        self.assertNotEqual(altered["plan_sha256"], observed["plan_sha256"])
        path.write_text(TOOL)
        intent = root / ".AI" / "canon" / "canon.intent.yaml"
        intent.write_text(json.dumps({"overrides": ["scripts/demo.py"]}))
        self.assertEqual(plan()["files"][0]["status"], "excluded")
        self.assertEqual(path.read_text(), TOOL)
        self.assertEqual(state_path.read_bytes(), before)


    def test_path_returns_only_bound_data_and_run_refuses_it(self):
        manifest = self.repo / "manifest.yaml"
        manifest.write_text(manifest.read_text() + "  - scripts/resource.json\n")
        data = b'{"value":1}\n'
        (self.repo / "scripts" / "resource.json").write_bytes(data)
        revision = self.revision("resource")
        self.install(revision)
        root = self.project("alpha", revision)
        state_path = root / ".AI" / "canon" / "canon.state.json"
        state = json.loads(state_path.read_text())
        state["source_files"]["scripts/resource.json"] = {
            "path": "scripts/resource.json", "sha256": sha256(data).hexdigest(),
        }
        state_path.write_text(json.dumps(state))
        result = self.bind(root, revision, "scripts/resource.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.invoke("path", "--root", str(root), "resource.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = Path(result.stdout.strip())
        self.assertTrue(path.is_relative_to(self.data))
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.invoke("run", "--root", str(root), "resource.json").returncode, 2)
        self.assertEqual(self.invoke("path", "--root", str(root), "demo.py").returncode, 2)


if __name__ == "__main__":
    unittest.main()
