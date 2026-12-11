"""The context verifier can consume a declared pinned tool without a vault copy."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_ai_bootstrap as fixture

CLI = Path(__file__).resolve().parents[1] / "scripts" / "ai-toolkit.py"
TOOL = "scripts/helper.py"


class ExternalContextTests(unittest.TestCase):
    def setUp(self):
        client = fixture.AiBootstrapContract()
        client.setUp()
        self.addCleanup(client.doCleanups)
        self.client = client
        self.addCleanup(self.unlock)
        self.environment = patch.dict(os.environ, XDG_DATA_HOME=str(client.base / "local"))
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client.command("apply")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.revision = self.git("rev-parse", "HEAD")
        cmd = [sys.executable, "-B", str(CLI), "install", "--source-repo",
               str(client.bundle), "--revision", self.revision]
        result = subprocess.run(cmd, check=True, text=True, capture_output=True, timeout=15)
        self.manifest = json.loads(result.stdout)["manifest_sha256"]
        self.path = client.root / ".AI/canon/canon.state.json"
        self.copy = client.root / TOOL
        self.original = self.copy.read_bytes()
        self.state = json.loads(self.path.read_bytes())
        self.state["source"]["commit_sha"] = self.revision
        self.state["tool_placement"] = {
            "schema_version": 1, "revision": self.revision,
            "manifest_sha256": self.manifest, "paths": [TOOL],
        }
        self.path.write_text(json.dumps(self.state))
        self.copy.unlink()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.client.bundle, timeout=10, text=True,
        ).strip()

    def unlock(self):
        for where, _, _ in os.walk(self.client.base / "local"):
            os.chmod(where, 0o700)

    def test_check_pinned_external_source_without_vault_copy(self):
        before = fixture.snapshot(self.client.root)
        self.client.command("check")
        self.assertEqual(fixture.snapshot(self.client.root), before)
        self.assertFalse(self.copy.exists())
        self.copy.write_bytes(self.original)
        result = self.client.command("check", expected=1)
        self.assertIn("Legacy tool copy", result.stderr)
        self.assertEqual(self.copy.read_bytes(), self.original)

    def test_check_rejects_mismatched_trusted_package(self):
        before = fixture.snapshot(self.client.root)
        tool = (self.client.base / "local" / "ai-toolkit" / "tools" / self.revision / TOOL)
        tool.chmod(0o600)
        tool.write_bytes(b"changed")
        tool.chmod(0o400)
        self.assertNotEqual(sha256(tool.read_bytes()).hexdigest(),
                            self.state["source_files"][TOOL]["sha256"])
        result = self.client.command("check", expected=1)
        self.assertIn("hash mismatch", result.stderr)
        self.assertEqual(fixture.snapshot(self.client.root), before)


    def test_bootstrap_can_install_documents_without_tool_copies(self):
        target = self.client.base / "new-client"
        target.mkdir()
        harness = """
import importlib.util
import sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('bootstrap_test', sys.argv[1])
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
mod.loader = loader
sys.exit(mod.main(sys.argv[3:]))
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", harness, str(fixture.SCRIPT), str(self.client.bundle),
             "apply", "--root", str(target), "--source-base",
             "https://raw.githubusercontent.com/example/toolkit/" + self.revision,
             "--project-id", fixture.PROJECT_ID, "--types", "coding,wiki",
             "--adapters", "codex", "--external-tools"], text=True, capture_output=True,
             timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((target / TOOL).exists())
        self.assertTrue((target / ".AI/rules/wiki.md").is_file())
        state = json.loads((target / ".AI/canon/canon.state.json").read_text())
        self.assertEqual(state["tool_placement"]["paths"], [TOOL])
        checked = subprocess.run(
            [sys.executable, "-B", str(fixture.SCRIPT), "check", "--root", str(target)],
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)


if __name__ == "__main__":
    unittest.main()
