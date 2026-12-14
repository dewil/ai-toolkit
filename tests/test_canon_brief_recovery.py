import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "canon-brief.py"
PAYLOAD = "Тест brief: ключ=значение\nвторая строка\n".encode("utf-8")


class CanonBriefRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home, self.inbox, self.cwd = root / "home", root / "inbox", root / "proj"
        for d in (self.home, self.inbox, self.cwd):
            d.mkdir()
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home),
                    "CANON_INBOX": str(self.inbox)}
        self.local = self.cwd / "toolkit-log" / "upstream-pending" / "sample.md"

    def run_cli(self, *args, data=b""):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=data,
                              cwd=self.cwd, env=self.env, capture_output=True, timeout=60)

    def queue_files(self):
        return [p for p in self.inbox.rglob("*") if p.is_file()]

    def break_local(self):
        # A regular file in place of the parent directory fails even under root.
        (self.cwd / "toolkit-log").write_bytes(b"not a directory")

    def test_positive_control(self):
        r = self.run_cli("deliver", "--name", "sample", "--slug", "demo", data=PAYLOAD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        files = self.queue_files()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), PAYLOAD)
        self.assertEqual(self.run_cli("check", "--slug", "demo").returncode, 0)

    def test_local_failure_hint_flags(self):
        self.break_local()
        r = self.run_cli("deliver", "--name", "sample", "--slug", "demo", data=PAYLOAD)
        self.assertEqual(r.returncode, 3, r.stderr)
        err = r.stderr.decode("utf-8", "replace")
        self.assertIn("--restore-local", err)
        self.assertNotIn("--redeliver", err)
        low = err.lower()
        self.assertTrue(any(w in low for w in ("owner", "project", "slug", "принадлеж", "проект")))
        # Queue written, no automatic restore or change.
        files = self.queue_files()
        self.assertEqual([p.read_bytes() for p in files], [PAYLOAD])
        self.assertTrue((self.cwd / "toolkit-log").is_file())

    def test_recovery_independent_of_hint(self):
        self.break_local()
        r = self.run_cli("deliver", "--name", "sample", "--slug", "demo", data=PAYLOAD)
        self.assertEqual(r.returncode, 3, r.stderr)
        before = [p.read_bytes() for p in self.queue_files()]
        (self.cwd / "toolkit-log").unlink()
        self.assertEqual(self.run_cli("check", "--slug", "demo").returncode, 4)
        # --redeliver never restores local copies.
        self.run_cli("check", "--redeliver", "--slug", "demo")
        self.assertFalse(self.local.exists())
        self.run_cli("check", "--restore-local", "--slug", "demo")
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        self.assertEqual([p.read_bytes() for p in self.queue_files()], before)
        self.assertEqual(self.run_cli("check", "--slug", "demo").returncode, 0)


if __name__ == "__main__":
    unittest.main()
