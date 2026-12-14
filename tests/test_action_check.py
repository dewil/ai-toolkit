import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "action-check.py"


def run(*args, data=None):
    return subprocess.run(["python3", "-B", str(SCRIPT), *map(str, args)],
                          input=data, capture_output=True)


def sha(b):
    return hashlib.sha256(b).hexdigest()


class MailTests(unittest.TestCase):
    def ok(self, payload):
        r = run("mail", "--proofread-sha256", sha(payload), data=payload)
        self.assertEqual((r.returncode, r.stdout), (0, payload))

    def bad(self, payload, digest=None):
        r = run("mail", "--proofread-sha256", digest or sha(payload), data=payload)
        self.assertEqual((r.returncode, r.stdout), (2, b""))
        self.assertTrue(r.stderr)
        if payload:
            self.assertNotIn(payload, r.stderr)

    def test_exact_bytes_returned(self):
        self.ok('{"subject":"Тема","body":"Текст\\nещё"}'.encode())
        self.ok(b'{ "subject": "a", "body": "b" }\n')

    def test_changed_content_rejects_old_hash(self):
        old = b'{"subject":"a","body":"b"}'
        self.bad(b'{"subject":"a2","body":"b"}', sha(old))
        self.bad(b'{"subject":"a","body":"b2"}', sha(old))
        self.bad(old, "0" * 64)

    def test_invalid_payloads(self):
        for p in (b"", b"[]", b'{"subject":"a"}', b'{"subject":"","body":"b"}',
                  b'{"subject":"a","body":""}', b'{"subject":"a\\nb","body":"b"}',
                  b'{"subject":"a","body":"b","x":"y"}', b'{"subject":1,"body":"b"}',
                  b'{"subject":"a","body":"b"', b'\xff\xfe{"subject":"a"}',
                  b'{"subject":"a","subject":"b","body":"c"}'):
            with self.subTest(p=p):
                self.bad(p)


def git(cwd, *a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                   cwd=cwd, check=True, capture_output=True)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.repo = Path(self.td.name).resolve()
        git(self.repo, "init", "-q")
        (self.repo / "f.txt").write_text("1\n")
        git(self.repo, "add", "f.txt")
        git(self.repo, "commit", "-q", "-m", "x")
        self.head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.receipt = Path(outside.name).resolve() / "review.json"
        self.receipt.write_text(json.dumps(dict(schema_version=1, base="ROOT", head=self.head,
                                                verdict="PASS", authors=["a"], reviewer="r",
                                                paths=["f.txt"])))

    def rel(self, tested=None, reviewed=None):
        return run("release", "--repo", self.repo, "--tested", tested or self.head,
                   "--reviewed", reviewed or self.head, "--base", "ROOT",
                   "--review-receipt", self.receipt)

    def test_ok(self):
        self.assertEqual(self.rel().returncode, 0)

    def test_renamed_and_deleted_paths(self):
        base = self.head
        git(self.repo, "mv", "f.txt", "документ.txt")
        git(self.repo, "commit", "-qm", "rename")
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        def release(paths):
            data = dict(schema_version=1, base=base, head=head, verdict="PASS",
                        authors=["a"], reviewer="r", paths=paths)
            self.receipt.write_text(json.dumps(data))
            return run("release", "--repo", self.repo, "--base", base, "--tested", head,
                       "--reviewed", head, "--review-receipt", self.receipt)

        self.assertEqual(release(["документ.txt"]).returncode, 2)
        self.assertEqual(release(["документ.txt", "f.txt"]).returncode, 0)
        git(self.repo, "rm", "документ.txt")
        git(self.repo, "commit", "-qm", "delete")
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.assertEqual(release(["f.txt"]).returncode, 0)
        self.assertEqual(release(["документ.txt"]).returncode, 2)

    def test_sha_mismatch_or_short(self):
        for t, v in (("0" * 40, None), (None, "1" * 40), (self.head[:8], None), (None, self.head[:12])):
            with self.subTest(t=t, v=v):
                r = self.rel(t, v)
                self.assertEqual((r.returncode, r.stdout), (2, b""))
                self.assertTrue(r.stderr)

    def test_hidden_tracked_changes(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                git(self.repo, "update-index", "--" + flag, "f.txt")
                (self.repo / "f.txt").write_text("different")
                self.assertEqual(self.rel().returncode, 2)
                git(self.repo, "update-index", "--no-" + flag, "f.txt")
                git(self.repo, "checkout", "--", "f.txt")

    def test_nested_root_refused(self):
        child = self.repo / "subdir"
        child.mkdir()
        self.assertEqual(run("release", "--repo", child, "--tested", self.head,
                             "--reviewed", self.head, "--base", "ROOT",
                             "--review-receipt", self.receipt).returncode, 2)

    def test_dirty_tree(self):
        (self.repo / "f.txt").write_text("2\n")
        self.assertEqual(self.rel().returncode, 2)
        git(self.repo, "checkout", "-q", "f.txt")
        self.assertEqual(self.rel().returncode, 0)
        (self.repo / "new.txt").write_text("u")
        self.assertEqual(self.rel().returncode, 2)


REC = {"id": "r", "role": "coordinator", "vendor": "unknown", "model": "unknown", "platform": "test",
       "access": "unknown", "status": "unknown", "source": "test", "tokens": None, "reason": "not measured"}


class FinishTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.d = Path(self.td.name)

    def fin(self, receipt, ledger=None, task="T"):
        led = {"schema_version": 1, "task_id": "T", "records": [REC]} if ledger is None else ledger
        for n, o in (("l.json", led), ("r.json", receipt)):
            (self.d / n).write_text(o if isinstance(o, str) else json.dumps(o))
        return run("finish", "--task", task, "--ledger", self.d / "l.json", "--receipt", self.d / "r.json")

    def good(self, **kw):
        return {"task": "T", "acceptance": "pass", "cleanup": "clean", "evidence": "SECRET-EV", **kw}

    def ret(self, days=1, **kw):
        t = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        return self.good(cleanup="retained", reason="нужен", recheck_at=t, **kw)

    def test_positive(self):
        self.assertEqual(self.fin(self.good()).returncode, 0)
        self.assertEqual(self.fin(self.ret()).returncode, 0)

    def test_negative(self):
        naive = datetime.now().replace(tzinfo=None) + timedelta(days=1)
        ret = self.ret()
        no_reason = {k: v for k, v in ret.items() if k != "reason"}
        cases = {
            "task": self.good(task="X"), "accept": self.good(acceptance="fail"),
            "cleanup": self.good(cleanup="done"), "empty_ev": self.good(evidence=""),
            "extra": self.good(extra=1), "missing": {"task": "T"},
            "clean_with_reason": self.good(reason="x"),
            "no_reason": no_reason, "empty_reason": {**ret, "reason": ""},
            "past": self.ret(days=-1), "naive": {**ret, "recheck_at": naive.isoformat()},
            "bad_date": {**ret, "recheck_at": "soon"},
        }
        for name, rc in cases.items():
            with self.subTest(name):
                r = self.fin(rc)
                self.assertEqual((r.returncode, r.stdout), (2, b""))
                self.assertTrue(r.stderr)
                self.assertNotIn(b"SECRET-EV", r.stderr)

    def test_broken_cost_module_refuses_without_traceback(self):
        script = self.d / SCRIPT.name
        script.write_bytes(SCRIPT.read_bytes())
        receipt = self.d / "r.json"
        receipt.write_text(json.dumps(self.good()))
        for body in ("invalid syntax here", "raise SystemExit(0)",
                     "def task_report(path): return 1 / 0",
                     "def task_report(path): return 1", "def task_report(path): return {}",
                     "def task_report(path): return dict(task_id='T',rows='bad',coverage='oops')"):
            with self.subTest(body=body):
                (self.d / "session-cost.py").write_text(body)
                result = subprocess.run(["python3", "-B", str(script), "finish",
                                         "--receipt", str(receipt), "--task", "T",
                                         "--ledger", str(self.d / "l.json")],
                                        capture_output=True)
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertNotIn(b"Traceback", result.stderr)
                self.assertNotIn(b"SECRET-EV", result.stderr)

    def test_bad_ledger(self):
        for led in ({"schema_version": 1, "task_id": "T", "records": []},
                    {"schema_version": 1, "task_id": "Z", "records": [REC]},
                    {"schema_version": 2, "task_id": "T", "records": [REC]},
                    {"schema_version": 1, "task_id": "T", "records": [{"id": "r"}]}, "{bad"):
            with self.subTest(led=led):
                self.assertEqual(self.fin(self.good(), led).returncode, 2)
        self.assertEqual(self.fin(self.good(), task="Z").returncode, 2)


if __name__ == "__main__":
    unittest.main()
