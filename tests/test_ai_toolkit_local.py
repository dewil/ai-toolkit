import hashlib, json, os, subprocess, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "ai-toolkit.py"
A1, A2, B = b"print('a1')\n", b"print('a2')\n", b"print('b')\n"
# Current public manifest uses YAML sections and two-space list indentation.
MANIFEST = b"universal:\n  - scripts/a.py\ncoding:\n  - skills/coding/b.py\n"


class AiToolkitLocal(unittest.TestCase):
    def setUp(self):
        if not CLI.is_file():
            self.fail("API_ABSENT: scripts/ai-toolkit.py is missing")
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.addCleanup(self.unlock, td.name)  # runs first: bundles are read-only
        self.tmp = Path(td.name)
        self.repo, self.cwd = self.tmp / "src", self.tmp / "cwd"
        self.repo.mkdir(); self.cwd.mkdir()
        self.genv = self.env("git")
        self.git("init", "-q")
        self.write_commit(A1, "r1")
        self.r1 = self.git("rev-parse", "HEAD")

    @staticmethod
    def unlock(root):
        for dp, _, _ in os.walk(root):
            os.chmod(dp, 0o700)

    def env(self, name):
        home, xdg = self.tmp / name / "home", self.tmp / name / "xdg"
        home.mkdir(parents=True); xdg.mkdir()
        return {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_DATA_HOME": str(xdg)}

    def git(self, *a):  # identity exists only inside this fixture command
        cmd = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "commit.gpgsign=false", *a]
        return subprocess.run(cmd, cwd=self.repo, env=self.genv, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write_commit(self, a_bytes, msg):
        for rel, data in (("scripts/a.py", a_bytes), ("skills/coding/b.py", B),
                          ("manifest.yaml", MANIFEST)):
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)

    def run_cli(self, env, *args):
        return subprocess.run(["python3", str(CLI), *args], env=env, cwd=self.cwd,
                              capture_output=True, text=True, timeout=60)

    def install(self, env, rev):
        return self.run_cli(env, "install", "--source-repo", str(self.repo), "--revision", rev)

    def ok(self, p):
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def found(self, env, name):
        return sorted(Path(env["XDG_DATA_HOME"]).rglob(name))

    def test_help_positive(self):
        p = self.run_cli(self.env("h"), "--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue("install" in p.stdout and "verify" in p.stdout)

    def test_exact_bytes_dirty_tree_reuse(self):
        (self.repo / "scripts/a.py").write_bytes(b"DIRTY\n")  # uncommitted edit
        (self.repo / "untracked.py").write_bytes(b"x\n")
        env = self.env("e")
        out = self.ok(self.install(env, self.r1))
        self.assertEqual(out["status"], "installed")
        self.assertEqual(out["revision"], self.r1)
        self.assertEqual(out["manifest_sha256"], hashlib.sha256(MANIFEST).hexdigest())
        (a,) = self.found(env, "a.py")
        self.assertEqual(a.read_bytes(), A1)
        (b,) = self.found(env, "b.py")
        self.assertEqual(b.read_bytes(), B)
        (receipt,) = self.found(env, "receipt.json")
        root = receipt.parent
        files = [f for f in root.rglob("*") if f.is_file() and f != receipt]
        self.assertEqual(out["files"], len(files))
        self.assertIn(hashlib.sha256(A1).hexdigest(), receipt.read_text())
        self.assertFalse(list(root.rglob("__pycache__")))
        self.assertEqual(root.stat().st_mode & 0o222, 0)
        again = self.ok(self.install(env, self.r1))
        self.assertEqual(again["status"], "up-to-date")
        self.assertEqual(self.ok(self.run_cli(env, "verify", "--revision", self.r1))["status"], "ok")

    def test_two_revisions_stay_independent(self):
        env = self.env("t")
        self.ok(self.install(env, self.r1))
        self.write_commit(A2, "r2")
        r2 = self.git("rev-parse", "HEAD")
        self.assertEqual(self.ok(self.install(env, r2))["status"], "installed")
        self.assertEqual({p.read_bytes() for p in self.found(env, "a.py")}, {A1, A2})
        for rev in (self.r1, r2):
            self.assertEqual(self.ok(self.run_cli(env, "verify", "--revision", rev))["revision"], rev)
        self.assertEqual(self.ok(self.install(env, self.r1))["status"], "up-to-date")

    def test_corruption_is_refused_without_overwrite(self):
        def modify(env, a, root):
            os.chmod(a.parent, 0o700); os.chmod(a, 0o600); a.write_bytes(b"tampered")
        def extra(env, a, root):
            os.chmod(root, 0o700); (root / "extra.txt").write_bytes(b"x")
        def dangling(env, a, root):
            os.chmod(a.parent, 0o700); os.symlink(root / "nowhere", a.parent / "dangling")
        def incomplete(env, a, root):
            os.chmod(root, 0o700); (root / "receipt.json").unlink()
        for fn in (modify, extra, dangling, incomplete):
            with self.subTest(fn.__name__):
                env = self.env(fn.__name__)
                self.ok(self.install(env, self.r1))
                (a,) = self.found(env, "a.py")
                (receipt,) = self.found(env, "receipt.json")
                fn(env, a, receipt.parent)
                for p in (self.run_cli(env, "verify", "--revision", self.r1),
                          self.install(env, self.r1)):
                    self.assertEqual(p.returncode, 2)
                    self.assertTrue(p.stderr.strip())
                if fn is modify:
                    self.assertEqual(a.read_bytes(), b"tampered")

    def test_concurrent_installers(self):
        env = self.env("c")
        cmd = ["python3", str(CLI), "install", "--source-repo", str(self.repo),
               "--revision", self.r1]
        procs = [subprocess.Popen(cmd, env=env, cwd=self.cwd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(2)]
        res = [(p.communicate(timeout=60), p.returncode) for p in procs]
        for (out, err), rc in res:
            self.assertEqual(rc, 0, err)
        statuses = sorted(json.loads(out)["status"] for (out, _), _ in res)
        self.assertEqual(statuses, ["installed", "up-to-date"])
        self.assertEqual(len(self.found(env, "receipt.json")), 1)
        self.assertEqual(self.ok(self.run_cli(env, "verify", "--revision", self.r1))["status"], "ok")


if __name__ == "__main__":
    unittest.main()
