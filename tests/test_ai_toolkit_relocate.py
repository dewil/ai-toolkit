"""One pinned relocation preserves old receipts and recovers after a crash."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_ai_bootstrap as fixture
import test_ai_toolkit_external_context as external

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SYNC = SCRIPTS / "ai-sync.py"
TOOL = "scripts/helper.py"

CRASH = """
import importlib.util
import os
import sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('test_ai_sync', sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
before = mod.install_action
def stop_after_delete(root, a):
    before(root, a)
    if a['after'] is None:
        os._exit(79)
mod.install_action = stop_after_delete
sys.exit(mod.main(sys.argv[2:]))
"""


MIRROR = """
import importlib.util
import sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('test_ai_sync', sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
bundle = Path(sys.argv[2])
def loader(args):
    def read(rel, max_bytes=None):
        data = (bundle / rel).read_bytes()
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError('oversize fixture')
        return data
    return read, {'kind': 'https', 'base': args.source_base,
                  'commit_sha': args.source_base.rsplit('/',1)[1]}
mod.ab.loader = loader
sys.exit(mod.main(sys.argv[3:]))
"""


class ToolRelocationTests(unittest.TestCase):
    def setUp(self):
        self.install = external.ExternalContextTests()
        self.install.setUp()
        self.addCleanup(self.install.doCleanups)
        self.root = self.install.client.root
        self.journal = self.root / ".ai-bootstrap/sync.json"
        self.copy = self.install.copy
        self.copy.write_bytes(self.install.original)
        self.copy.chmod(0o755)
        self.state = self.install.state
        self.state.pop("tool_placement")
        self.install.path.write_text(json.dumps(self.state))

    def invoke(self, verb, *extra, crash=False, env=None):
        cmd = [sys.executable, "-B"]
        if crash:
            cmd += ["-c", CRASH]
        cmd += [str(SYNC), verb, "--root", str(self.root), *extra]
        return subprocess.run(cmd, text=True, capture_output=True, timeout=20, env=env)

    def plan(self):
        before = fixture.snapshot(self.root)
        result = self.invoke("relocate-plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(fixture.snapshot(self.root), before)
        return json.loads(result.stdout)

    def assert_relocated(self):
        self.assertFalse(self.copy.exists())
        self.assertFalse(self.journal.exists())
        current = json.loads(self.install.path.read_text())
        self.assertEqual(current["source_files"], self.state["source_files"])
        self.assertEqual(current["tool_placement"]["paths"], [TOOL])
        self.install.client.command("check")
        after = fixture.snapshot(self.root)
        for verb in ("check", "recover"):
            result = self.invoke(verb)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(fixture.snapshot(self.root), after)

    def test_exact_plan_refuses_changed_tool_then_relocates(self):
        plan = self.plan()
        self.assertTrue(plan["applicable"])
        wrong = self.invoke("relocate", "--expect-plan", "0" * 64)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertFalse(self.journal.exists())
        self.copy.write_bytes(b"changed")
        altered = self.plan()
        self.assertFalse(altered["applicable"])
        r = self.invoke("relocate", "--expect-plan", plan["plan_sha256"])
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.copy.read_bytes(), b"changed")
        self.assertFalse(self.journal.exists())
        self.copy.write_bytes(self.install.original)
        outside = self.root / "scripts/local-note.txt"
        outside.write_text("unmanaged")
        actual = self.plan()
        r = self.invoke("relocate", "--expect-plan", actual["plan_sha256"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_relocated()
        self.assertEqual(outside.read_text(), "unmanaged")

    def test_crash_recover_requires_authorized_local_host(self):
        plan = self.plan()
        r = self.invoke("relocate", "--expect-plan", plan["plan_sha256"], crash=True)
        self.assertEqual(r.returncode, 79, r.stderr)
        self.assertFalse(self.copy.exists())
        self.assertTrue(self.journal.is_file())
        self.assertNotIn("tool_placement", json.loads(self.install.path.read_text()))
        snapshot = fixture.snapshot(self.root)
        env = dict(os.environ, XDG_DATA_HOME=str(self.install.client.base / "other-host"))
        denied = self.invoke("recover", env=env)
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(fixture.snapshot(self.root), snapshot)
        recovered = self.invoke("recover")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assert_relocated()


    def test_following_sync_keeps_external_paths_and_updates_pin(self):
        plan = self.plan()
        moved = self.invoke("relocate", "--expect-plan", plan["plan_sha256"])
        self.assertEqual(moved.returncode, 0, moved.stderr)
        bundle = self.install.client.bundle
        (bundle / TOOL).write_bytes(b"synthetic next tool")
        (bundle / "rules/wiki.md").write_bytes(b"# Updated wiki rule\n")
        self.install.git("add", ".")
        self.install.git("commit", "-qm", "next")
        revision = self.install.git("rev-parse", "HEAD")
        url = "https://raw.githubusercontent.com/example/toolkit/" + revision
        def sync(command, *args):
            return subprocess.run(
                [sys.executable, "-B", "-c", MIRROR, str(SYNC), str(bundle),
                 command, "--root", str(self.root), "--source-base", url, *args],
                text=True, capture_output=True, timeout=30,
            )
        before = fixture.snapshot(self.root)
        denied = sync("plan")
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(fixture.snapshot(self.root), before)
        install = subprocess.run(
            [sys.executable, "-B", str(external.CLI), "install", "--source-repo",
             str(bundle), "--revision", revision], text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        proposal = sync("plan")
        self.assertEqual(proposal.returncode, 0, proposal.stderr)
        next_plan = json.loads(proposal.stdout)
        self.assertTrue(next_plan["applicable"], next_plan)
        result = sync("apply", "--expect-plan", next_plan["plan_sha256"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.copy.exists())
        state = json.loads(self.install.path.read_text())
        self.assertEqual(state["source"]["commit_sha"], revision)
        self.assertEqual(state["tool_placement"]["revision"], revision)
        self.assertEqual(state["tool_placement"]["paths"], [TOOL])
        self.assertIn("Updated wiki rule", (self.root / ".AI/rules/wiki.md").read_text())
        self.assertEqual(self.invoke("check").returncode, 0)


if __name__ == "__main__":
    unittest.main()
