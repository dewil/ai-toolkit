"""Four regressions from spec.md and passing controls; stdlib only.

Run: nice -n 19 python3 -B -m unittest -v test_canon_brief_reliability
CANON_ROOT defaults to this checkout. Fixtures stay beside this file.
The runner and at most one child are active; children inherit nice 19.
"""
from __future__ import annotations

import argparse
import contextlib
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
CANON_ROOT = Path(os.environ.get("CANON_ROOT", HERE.parent)).resolve()
SCRIPT = CANON_ROOT / "scripts" / "canon-brief.py"
PAYLOAD = "Тестовый бриф\n".encode("utf-8")
PENDING = Path("toolkit-log/upstream-pending")

# Pause a real writer with its temporary file still open, after fsync.
# No sleeps: the parent receives READY, runs check, then releases this writer.
WRITER = r'''
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("writer_brief", sys.argv[1])
cb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cb)
original = cb.os.fsync
def pause(fd):
    original(fd)
    print("READY", flush=True)
    sys.stdin.buffer.read(1)
cb.os.fsync = pause
cb.write_atomic(Path(sys.argv[2]), "writer payload\n")
'''


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="tmp-", dir=HERE)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home, self.inbox = self.base / "home", self.base / "inbox"
        self.project, self.other = self.base / "project", self.base / "other"
        for folder in (self.home, self.inbox, self.project, self.other):
            folder.mkdir()
        self.local = self.project / PENDING / "sample.md"
        self.local.parent.mkdir(parents=True)
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home),
                    "CANON_INBOX": str(self.inbox), "TMPDIR": str(self.base),
                    "XDG_DATA_HOME": str(self.base / "data"),
                    "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C.UTF-8"}
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.cb = load("tested_brief", SCRIPT)

    def queue(self, body=PAYLOAD, stamp="2026-12-27", name="sample", slug="project"):
        path = self.inbox / f"{stamp}-{slug}-{name}.md"
        path.write_bytes(body)
        return path

    def cli(self, *args, cwd=None, extra_env=None, data=b""):
        return subprocess.run(
            ["nice", "-n", "19", sys.executable, "-B", str(SCRIPT), *args],
            cwd=cwd or self.project, env={**self.env, **(extra_env or {})},
            input=data, capture_output=True, timeout=30,
        )

    def check(self, redeliver=False, restore_local=False):
        out, err = io.StringIO(), io.StringIO()
        args = argparse.Namespace(project_root=str(self.project), slug=None,
                                  redeliver=redeliver, restore_local=restore_local)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = self.cb.cmd_check(args)
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def writer(self, target):
        proc = subprocess.Popen(
            ["nice", "-n", "19", sys.executable, "-B", "-c", WRITER,
             str(SCRIPT), str(target)], cwd=self.project, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 15)
            self.assertTrue(ready, "writer did not reach fsync in 15 seconds")
            self.assertEqual(proc.stdout.readline(), b"READY\n")
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def launcher(self, *arguments):
        """Real run_tool dispatch with a tiny valid local pin/generation/binding.

        Store discovery/install are outside this test: the brief permits files
        only here, whereas public tool_store refuses project directories.
        No pin/binding/generation validation is mocked. Only child IO is captured.
        """
        launcher = load("tested_launcher", CANON_ROOT / "scripts/ai-toolkit.py")
        ab = launcher.bootstrap
        tool, revision = "scripts/canon-brief.py", "a" * 40
        identity = "781efda5-61ff-41a6-8a4c-a2e1cd826848"
        store = self.base / "store"
        store.mkdir(mode=0o700, exist_ok=True)
        generation = store / revision
        if not generation.exists():
            target = generation / tool
            target.parent.mkdir(parents=True)
            data = SCRIPT.read_bytes()
            target.write_bytes(data)
            target.chmod(0o400)
            receipt = {"schema_version": 1, "revision": revision,
                       "manifest_sha256": sha256(b"fixture manifest\n").hexdigest(),
                       "files": {tool: {"sha256": sha256(data).hexdigest(), "mode": 0o400}}}
            (generation / "receipt.json").write_text(json.dumps(receipt))
            (generation / "receipt.json").chmod(0o400)
            target.parent.chmod(0o500)
            generation.chmod(0o500)
            # Unlock only these own fixture directories before TemporaryDirectory cleanup.
            self.addCleanup(target.parent.chmod, 0o700)
            self.addCleanup(generation.chmod, 0o700)
            record = self.project / ".AI/canon"
            record.mkdir(parents=True)
            (self.project / ab.PROJECT).write_text(json.dumps({"project_id": identity}))
            (self.project / ab.STATE).write_text(json.dumps({
                "project_id": identity, "source": {"commit_sha": revision},
                "source_files": {tool: {"path": tool, "sha256": sha256(data).hexdigest()}},
            }))
            launcher.bind_project(store, argparse.Namespace(
                root=self.project, revision=revision, allow=[tool]))
        captured = []
        real_run = subprocess.run

        def capture(*args, **kwargs):
            result = real_run(*args, capture_output=True, timeout=30, **kwargs)
            captured.append(result)
            return result

        old_cwd = Path.cwd()
        try:
            os.chdir(self.other)
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(launcher.subprocess, "run", side_effect=capture):
                rc = launcher.run_tool(store, argparse.Namespace(
                    root=self.project, tool=tool, arguments=["--", *arguments]))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(len(captured), 1)
        self.assertEqual(rc, captured[0].returncode)
        return captured[0]


class Findings(Base):
    def test_check_keeps_live_writer_and_killed_writer_residue(self):
        """Spec 1: check has no ownership proof for either temporary file."""
        with self.writer(self.inbox / "killed.md") as killed:
            orphan, = self.inbox.glob(".cb-*.tmp")
            killed.kill()
            killed.communicate(timeout=15)
        orphan_body = orphan.read_bytes()
        target = self.inbox / "published.md"
        with self.writer(target) as live:
            active, = (p for p in self.inbox.glob(".cb-*.tmp") if p != orphan)
            rc, out, err = self.check()
            active_survived, orphan_survived = active.exists(), orphan.exists()
            _, writer_err = live.communicate(b"x", timeout=15)
        self.assertEqual(rc, 0, (out, err))
        self.assertTrue(active_survived,
                        f"check removed live temp; orphan={orphan_survived}, "
                        f"writer_rc={live.returncode}, "
                        f"stderr={writer_err.decode('utf-8', 'replace').splitlines()[-1:]}")
        self.assertEqual(live.returncode, 0, writer_err)
        self.assertEqual(target.read_bytes(), b"writer payload\n")
        self.assertTrue(orphan_survived, "check removed an unowned killed-writer residue")
        self.assertEqual(orphan.read_bytes(), orphan_body)

    def test_unreadable_pair_is_incomplete_for_either_copy_and_all_flags(self):
        """Spec 2: deterministic PermissionError, including runs as root."""
        q = self.queue(b"queue version\n")
        self.local.write_bytes(b"local version\n")
        read_bytes = Path.read_bytes
        observed = []
        for unreadable in (q, self.local):
            def guarded(path, blocked=unreadable):
                if path == blocked:
                    raise PermissionError(f"fixture cannot read: {path.name}")
                return read_bytes(path)
            for redeliver, restore in ((False, False), (True, False),
                                      (False, True), (True, True)):
                with mock.patch.object(Path, "read_bytes", guarded):
                    rc, out, err = self.check(redeliver, restore)
                observed.append((rc, out + err, unreadable.name))
        self.assertEqual([rc for rc, _, _ in observed], [4] * 8,
                         "unreadable queue/local copy was reported as checked")
        for _, diagnostic, name in observed:
            self.assertIn(name, diagnostic)
            self.assertNotIn("все доставлены", diagnostic)
        self.assertEqual(q.read_bytes(), b"queue version\n")
        self.assertEqual(self.local.read_bytes(), b"local version\n")

    def test_restore_never_selects_among_conflicting_queue_versions(self):
        """Spec 3: a missing local copy is not authority to select a version."""
        old = self.queue(b"older version\n")
        new = self.queue(b"newer version\n", stamp="2026-12-28")
        observed = []
        for extra in ((), ("--redeliver",)):
            self.local.unlink(missing_ok=True)
            r = self.cli("check", "--restore-local", *extra)
            observed.append((r.returncode, self.local.exists(), r.stdout + r.stderr))
            self.assertIn(b"sample", r.stdout + r.stderr)
            self.assertEqual(old.read_bytes(), b"older version\n")
            self.assertEqual(new.read_bytes(), b"newer version\n")
        self.assertEqual([(rc, exists) for rc, exists, _ in observed], [(4, False)] * 2,
                         "restore with/without --redeliver selected a queue version")

    def test_launcher_root_controls_delivery_slug_and_check_from_other_cwd(self):
        """Spec 4: actual launcher dispatch, correct --root and different CWD."""
        source = self.base / "body.md"
        source.write_bytes(PAYLOAD)
        delivered = self.launcher("deliver", "--name", "sample", "--date", "2026-12-28",
                                  "--from", str(source))
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        (self.local.parent / "undelivered.md").write_bytes(b"not in queue\n")
        checked = self.launcher("check")
        observed = {"target_copy": self.local.exists(),
                    "cwd_copy": (self.other / PENDING / "sample.md").exists(),
                    "queue": sorted(p.name for p in self.inbox.glob("*.md")),
                    "check_rc": checked.returncode}
        self.assertEqual(observed, {"target_copy": True, "cwd_copy": False,
                         "queue": ["2026-12-28-project-sample.md"], "check_rc": 4})
        self.assertEqual(self.local.read_bytes(), PAYLOAD)


class Controls(Base):
    def test_delivery_and_readable_pair_succeed(self):
        r = self.cli("deliver", "--name", "sample", "--date", "2026-12-28", data=PAYLOAD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        q, = self.inbox.glob("*.md")
        self.assertEqual(q.read_bytes(), PAYLOAD)
        self.assertEqual(self.cli("check").returncode, 0)
        self.assertEqual(list(self.inbox.glob(".cb-*.tmp")), [])

    def test_writer_cleans_own_temp_after_failed_publication(self):
        with mock.patch.object(self.cb.os, "replace", side_effect=OSError("fixture replace failure")):
            with self.assertRaises(OSError):
                self.cb.write_atomic(self.inbox / "sample.md", "body\n")
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_retained_temp_does_not_block_new_delivery(self):
        orphan = self.inbox / ".cb-leftover.tmp"
        orphan.write_bytes(b"residue\n")
        r = self.cli("deliver", "--name", "sample", data=PAYLOAD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        self.assertEqual(orphan.read_bytes(), b"residue\n")
        q, = self.inbox.glob("*.md")
        self.assertEqual(q.read_bytes(), PAYLOAD)

    def test_existing_readable_divergence_is_not_repaired(self):
        q = self.queue(b"queue\n")
        self.local.write_bytes(b"local\n")
        r = self.cli("check", "--restore-local", "--redeliver")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertEqual(q.read_bytes(), b"queue\n")
        self.assertEqual(self.local.read_bytes(), b"local\n")

    def test_single_queue_version_restored_only_with_explicit_flag(self):
        q = self.queue()
        self.assertEqual(self.cli("check").returncode, 4)
        self.assertFalse(self.local.exists())
        self.cli("check", "--redeliver")
        self.assertFalse(self.local.exists())
        r = self.cli("check", "--restore-local")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        self.assertEqual(q.read_bytes(), PAYLOAD)
        self.assertEqual(self.cli("check").returncode, 0)

    def test_identical_queue_versions_can_restore(self):
        old = self.queue()
        new = self.queue(stamp="2026-12-28")
        r = self.cli("check", "--restore-local")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        self.assertEqual(old.read_bytes(), PAYLOAD)
        self.assertEqual(new.read_bytes(), PAYLOAD)
        self.assertEqual(self.cli("check").returncode, 0)

    def test_terminal_project_copy_is_not_resurrected(self):
        self.queue()
        done = self.project / "toolkit-log/upstream-applied/sample.md"
        done.parent.mkdir()
        done.write_bytes(PAYLOAD)
        self.assertEqual(self.cli("check", "--restore-local").returncode, 0)
        self.assertFalse(self.local.exists())
        self.assertEqual(done.read_bytes(), PAYLOAD)

    def test_check_ignores_foreign_project(self):
        q = self.queue(slug="foreign")
        self.assertEqual(self.cli("check", "--restore-local").returncode, 0)
        self.assertFalse(self.local.exists())
        self.assertEqual(q.read_bytes(), PAYLOAD)

    def test_explicit_project_root_wins_over_environment(self):
        r = self.cli("deliver", "--name", "sample", "--project-root", str(self.project),
                     cwd=self.other, extra_env={"AI_TOOLKIT_PROJECT_ROOT": str(self.other)},
                     data=PAYLOAD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.local.read_bytes(), PAYLOAD)
        self.assertFalse((self.other / PENDING).exists())
        r = self.cli("check", "--project-root", str(self.project), cwd=self.other,
                     extra_env={"AI_TOOLKIT_PROJECT_ROOT": str(self.other)})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_unset_and_empty_project_environment_use_cwd(self):
        for value in (None, ""):
            extra = {} if value is None else {"AI_TOOLKIT_PROJECT_ROOT": value}
            r = self.cli("deliver", "--name", "sample", extra_env=extra, data=PAYLOAD)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.local.read_bytes(), PAYLOAD)
            self.assertEqual(self.cli("check", extra_env=extra).returncode, 0)

    def test_invalid_explicit_delivery_root_is_rejected(self):
        r = self.cli("deliver", "--name", "sample", "--project-root", str(self.base / "missing"),
                     data=PAYLOAD)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(r.stderr)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_queue_write_failure_returns_2_without_local_copy(self):
        blocked = self.base / "blocked-inbox"
        blocked.write_bytes(b"not a directory\n")
        r = self.cli("deliver", "--name", "sample", data=PAYLOAD,
                     extra_env={"CANON_INBOX": str(blocked)})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(self.local.exists())
        self.assertEqual(blocked.read_bytes(), b"not a directory\n")

    def test_local_write_failure_returns_3_after_queue_written(self):
        self.local.parent.rmdir()  # Own empty fixture; replace it with a file.
        self.local.parent.write_bytes(b"not a directory\n")
        r = self.cli("deliver", "--name", "sample", data=PAYLOAD)
        self.assertEqual(r.returncode, 3, r.stderr)
        q, = self.inbox.glob("*.md")
        self.assertEqual(q.read_bytes(), PAYLOAD)
        self.assertEqual(self.local.parent.read_bytes(), b"not a directory\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
