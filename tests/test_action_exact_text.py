import hashlib, json, os, re, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = str(ROOT / "scripts" / "action-check.py")
REC = {"id": "r", "role": "coordinator", "vendor": "unknown", "model": "unknown", "platform": "test",
       "access": "unknown", "status": "unknown", "source": "test", "tokens": None, "reason": "not measured"}
MIB = 1 << 20


def run(*args, stdin=""):
    return subprocess.run([sys.executable, "-B", SCRIPT, *args], input=stdin.encode(),
                          capture_output=True, cwd=ROOT, timeout=60)


class ExactTextTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(os.path.realpath(tmp.name))
        self.f = self.mk("f.txt", b"alpha SECRET-OLD omega\n")

    def mk(self, name, data):
        p = self.d / name
        p.write_bytes(data)
        return str(p)

    def plan(self, path=None, old="SECRET-OLD", new="SECRET-NEW", task="T", sha="auto", raw=None):
        path = path or self.f
        if sha == "auto":
            try:
                sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            except OSError:
                sha = "0" * 64
        body = raw if raw is not None else json.dumps({"old": old, "new": new})
        return run("plan-text", "--task", task, "--file", path, "--source-sha256", sha, stdin=body)

    def pin(self, **kw):
        r = self.plan(**kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.decode(), r"\A[0-9a-f]{64}\n\Z")
        return r.stdout.decode().strip()

    def deny(self, r):
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, b"")
        for leak in (b"SECRET", b"alpha", b"omega"):
            self.assertNotIn(leak, r.stderr)

    def finish(self, pin=None, tf=None, rec=None, led=None):
        r = {"task": "T", "acceptance": "pass", "cleanup": "clean", "evidence": "ok"}
        if tf:
            r["text_file"] = tf
        r.update(rec or {})
        l = {"schema_version": 1, "task_id": "T", "records": [REC]}
        l.update(led or {})
        (self.d / "L.json").write_text(json.dumps(l))
        (self.d / "R.json").write_text(json.dumps(r))
        args = ["finish", "--task", "T", "--ledger", str(self.d / "L.json"), "--receipt", str(self.d / "R.json")]
        return run(*args, *(["--text-pin", pin] if pin else []))

    def apply(self, text=b"alpha SECRET-NEW omega\n"):
        Path(self.f).write_bytes(text)

    def test_manual_positive_finish(self):
        base = self.finish()
        self.assertEqual(base.returncode, 0, base.stderr)
        self.assertNotIn("text", json.loads(base.stdout))
        p = self.pin()
        self.assertEqual(p, self.pin())
        self.apply()
        r = self.finish(p, self.f)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {**json.loads(base.stdout), "text": "exact"})

    def test_pin_is_bound(self):
        p = self.pin()
        other = self.mk("g.txt", Path(self.f).read_bytes())
        for name, q in (("task", self.pin(task="U")), ("new", self.pin(new="SECRET-NEX")),
                        ("path", self.pin(path=other))):
            self.assertNotEqual(p, q, name)

    def test_size_boundary(self):
        big = self.mk("big.txt", b"Q" + b"a" * (MIB - 1))
        self.pin(path=big, old="Q", new="Z")

    def test_plan_rejects_bad_targets_and_requests(self):
        link = self.d / "link.txt"
        link.symlink_to(self.f)
        (self.d / "sub").mkdir()
        (self.d / "dirlink").symlink_to(self.d / "sub")
        self.mk("sub/x.txt", b"SECRET-OLD")
        two, ovl = self.mk("two.txt", b"ab ab"), self.mk("ovl.txt", b"aaa")
        big = self.mk("big.txt", b"Q" + b"a" * (MIB - 1))
        cases = {
            "symlink": dict(path=str(link)), "dirlink": dict(path=str(self.d / "dirlink" / "x.txt")),
            "relative": dict(path="f.txt"), "missing": dict(path=str(self.d / "none")),
            "directory": dict(path=str(self.d / "sub")),
            "nul": dict(path=self.mk("n.txt", b"SECRET-OLD\0")),
            "badutf8": dict(path=self.mk("u.txt", b"SECRET-OLD \xff")),
            "toolarge": dict(path=self.mk("l.txt", b"Q" + b"a" * MIB), old="Q", new="Z"),
            "result_too_large": dict(path=big, old="Q", new="QQ"),
            "two": dict(path=two, old="ab", new="c"), "overlap": dict(path=ovl, old="aa", new="b"),
            "zero": dict(old="missing"), "no_strip": dict(old="SECRET-OLD\t"), "case": dict(old="secret-old"),
            "same": dict(new="SECRET-OLD"), "empty_old": dict(old=""), "empty_new": dict(new=""),
            "nul_new": dict(new="a\0b"), "sha0": dict(sha="0" * 64), "sha_short": dict(sha="ab"),
            "sha_upper": dict(sha=hashlib.sha256(Path(self.f).read_bytes()).hexdigest().upper()),
            "extra_key": dict(raw='{"old":"SECRET-OLD","new":"x","z":1}'),
            "missing_key": dict(raw='{"old":"SECRET-OLD"}'),
            "dup_key": dict(raw='{"old":"a","old":"SECRET-OLD","new":"c"}'),
            "non_string": dict(raw='{"old":"SECRET-OLD","new":5}'), "not_json": dict(raw="SECRET-OLD"),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.deny(self.plan(**kw))

    def test_finish_rejects_substitution_and_skip(self):
        p = self.pin()
        foreign_pin = self.pin(task="U")
        other = self.mk("g.txt", b"alpha SECRET-NEW omega\n")
        link = self.d / "ln.txt"
        link.symlink_to(other)
        self.mk("x.txt", b"x")
        for name, data in (("unchanged", b"alpha SECRET-OLD omega\n"), ("swapped", b"alpha SECRET-NEX omega\n"),
                           ("extra", b"alpha SECRET-NEW omega\n\n"), ("empty", b"")):
            with self.subTest(name):
                self.apply(data)
                self.deny(self.finish(p, self.f))
        self.apply()
        self.deny(self.finish(p, other))
        self.deny(self.finish(p, str(link)))
        self.deny(self.finish(p, "f.txt"))
        self.deny(self.finish(foreign_pin, self.f))
        self.deny(self.finish("A" * 64, self.f))
        self.deny(self.finish(p[:-1], self.f))

    def test_pin_and_text_file_only_together(self):
        p = self.pin()
        self.apply()
        self.deny(self.finish(p, None))
        self.deny(self.finish(None, self.f))

    def test_literal_utf8_and_line_endings(self):
        before = "### Заголовок\r\n\r\nПроверьтте номер 0042.\r\n".encode()
        self.apply(before)
        pin = self.pin(old="Проверьтте", new="Проверьте")
        self.assertEqual(Path(self.f).read_bytes(), before)
        expected = before.replace("тте".encode(), "те".encode())
        for wrong in (before, expected[1:], expected.replace(b"\r\n", b"\n")):
            self.apply(wrong)
            self.deny(self.finish(pin, self.f))
        self.apply(expected)
        self.assertEqual(self.finish(pin, self.f).returncode, 0)
        spaces = self.pin(old=" 0042", new="  ")
        self.apply(expected.replace(b" 0042", b"  "))
        self.assertEqual(self.finish(spaces, self.f).returncode, 0)

    def test_loop_and_fifo(self):
        link = self.d / "loop"
        link.symlink_to(link)
        fifo = self.d / "fifo"
        os.mkfifo(fifo)
        for obj in (link, fifo):
            self.deny(self.plan(path=str(obj), sha="0" * 64))

    def test_no_bypass_of_old_requirements(self):
        p = self.pin()
        self.apply()
        for name, kw in (("acceptance", dict(rec={"acceptance": "fail"})), ("cleanup", dict(rec={"cleanup": "dirty"})),
                         ("task", dict(rec={"task": "U"})), ("ledger", dict(led={"task_id": "U"})),
                         ("records", dict(led={"records": []})), ("schema", dict(led={"schema_version": 2}))):
            with self.subTest(name):
                self.deny(self.finish(p, self.f, **kw))
                self.assertNotEqual(self.finish(**kw).returncode, 0)


if __name__ == "__main__":
    unittest.main()
