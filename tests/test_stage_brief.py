import hashlib, json, os, stat, subprocess, sys, tempfile, unittest, uuid
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "stage-brief.py"
MARK = "ПробаЗ9Q"  # маркер текста выжимки: не должен утекать в stdout и в уведомление
FAKE_HC = """#!{py}
import json, os, sys
d = os.environ["FAKE_HC"]; a = sys.argv[1:]
if a[0] == "get":
    cwd = open(d + "/cwd").read()
    queue = os.path.expanduser("~/.local/state/ai-toolkit/portfolio-v1")
    if os.path.exists(d + "/bad-project-after-reserve") and os.listdir(queue):
        with open(cwd + "/.AI/project.json", "w") as out:
            json.dump({{"project_id": 42}}, out)
    print(json.dumps({{"address": a[1], "foreground": {{"cwd": cwd}}}}))
elif a[0] == "send":
    open(d + "/sends", "a").write(json.dumps(a) + "\\n")
    if os.path.exists(d + "/fail"):
        sys.exit(1)
    print(json.dumps({{"started": True}}))
"""


class StageBriefTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(os.path.realpath(self.tmp.name))
        self.home, self.fake, self.bin = t / "home", t / "fake", t / "bin"
        for p in (self.home, self.fake, self.bin):
            p.mkdir(mode=0o700)
        self.pid = {"a": str(uuid.uuid4()), "b": str(uuid.uuid4())}
        self.root = {}
        for k in "ab":
            self.root[k] = t / ("proj-" + k)
            (self.root[k] / ".AI").mkdir(parents=True)
            (self.root[k] / ".AI" / "project.json").write_text(json.dumps({"project_id": self.pid[k]}))
        hc = self.bin / "hc"
        hc.write_text(FAKE_HC.format(py=sys.executable))
        hc.chmod(0o755)
        (self.fake / "cwd").write_text(str(self.root["b"]))
        self.term = "tab12"
        self.set_route(True)
        self.sid = str(uuid.uuid4())

    def set_route(self, enabled):
        d = self.home / ".config" / "ai-toolkit" / "portfolio"
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        f = d / (self.pid["a"] + ".json")
        f.write_text(json.dumps({"schema_version": 1, "enabled": enabled,
                                 "recipient_project_id": self.pid["b"], "terminal": self.term}))
        f.chmod(0o600)

    def pkg(self, rev=1):
        f = {k: "Значение без секретов" for k in ("project", "constraint", "choice", "risk", "personal",
             "others", "result", "environment", "unchecked", "basis")}
        f.update(schema_version=1, id=self.sid, revision=rev, accepted=True, event="stage",
                 date="2026-12-14", stage=MARK, publication="separate-approval")
        raw = json.dumps(f, ensure_ascii=False).encode()
        return f, raw, hashlib.sha256(raw).hexdigest()

    def run_cli(self, *args, data=b"", term=None, encoding=None):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_HC": str(self.fake),
               "PYTHONDONTWRITEBYTECODE": "1"}
        if term:
            env["HC_TERMINAL_ID"] = term
        if encoding:
            env["PYTHONIOENCODING"] = encoding
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=data, env=env,
                              capture_output=True, timeout=30)

    def submit(self, rev=1, retry=False, sha=None, raw=None):
        _, r, h = self.pkg(rev)
        args = ["submit", "--root", str(self.root["a"]), "--approved-sha256", sha or h] + (["--retry"] if retry else [])
        return self.run_cli(*args, data=raw if raw is not None else r)

    def status(self):
        return self.run_cli("status", "--root", str(self.root["a"]), "--id", self.sid)

    def receive(self, rev=1, term="tab12", sha=None, encoding=None):
        return self.run_cli("receive", "--root", str(self.root["b"]), "--id", self.sid, "--revision", str(rev),
                            "--sha256", sha or self.pkg(rev)[2], term=term, encoding=encoding)

    def sends(self):
        p = self.fake / "sends"
        return p.read_text().splitlines() if p.exists() else []

    def state(self, r, rev=1):
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(r.stdout)
        self.assertEqual(list(o), ["id", "revision", "sha256", "state"])
        self.assertEqual((o["id"], o["revision"], o["sha256"]), (self.sid, rev, self.pkg(rev)[2]))
        return o["state"]

    def test_default_submit_privacy(self):
        r = self.submit()
        self.assertEqual(self.state(r), "pending")
        self.assertNotIn(MARK.encode(), r.stdout)
        s = self.sends()
        self.assertEqual(len(s), 1)
        argv = json.loads(s[0])
        self.assertEqual(argv[:2], ["send", self.term])
        self.assertNotIn("--force", argv)
        for leak in (MARK, str(self.root["a"]), str(self.root["b"]), self.pid["a"], self.pid["b"]):
            self.assertNotIn(leak, s[0])
        for part in (self.sid, self.pkg()[2]):
            self.assertIn(part, s[0])
        q = self.home / ".local/state/ai-toolkit/portfolio-v1"
        self.assertEqual(stat.S_IMODE(q.stat().st_mode), 0o700)
        files = list(q.glob("*.json"))
        self.assertEqual([f.name for f in files], [self.sid + ".json"])
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)

    def test_repeat_and_retry(self):
        self.submit()
        self.assertEqual(self.state(self.submit()), "pending")
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.state(self.submit(retry=True)), "pending")
        self.assertEqual(len(self.sends()), 2)
        q = self.home / ".local/state/ai-toolkit/portfolio-v1"
        self.assertEqual(len(list(q.glob("*.json"))), 1)

    def test_refusals_rc2_empty_stdout(self):
        _, raw, h = self.pkg()
        bad = json.loads(raw)
        bad["stage"] = "см. https://example.invalid/x"
        cases = [self.submit(sha="0" * 64), self.submit(raw=json.dumps(bad).encode(), sha=hashlib.sha256(json.dumps(bad).encode()).hexdigest())]
        (self.fake / "cwd").write_text(str(self.root["a"]))  # подмена получателя
        cases.append(self.submit())
        (self.fake / "cwd").write_text(str(self.root["b"]))
        self.set_route(False)
        cases.append(self.submit())
        for r in cases:
            self.assertEqual((r.returncode, r.stdout), (2, b""))
        self.assertEqual(self.sends(), [])

    def test_transport_failure_rc3_then_status(self):
        (self.fake / "fail").write_text("1")
        r = self.submit()
        self.assertEqual(r.returncode, 3)
        self.assertEqual(json.loads(r.stdout)["state"], "pending")
        self.assertEqual(self.state(self.status()), "pending")
        (self.fake / "fail").unlink()
        self.assertEqual(self.state(self.submit(retry=True)), "pending")

    def test_numeric_recipient_project_after_reserve(self):
        (self.fake / "bad-project-after-reserve").touch()
        r = self.submit()
        self.assertEqual(self.state(self.status()), "pending")
        self.assertEqual(self.sends(), [])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(json.loads(r.stdout), json.loads(self.status().stdout))

    def test_receive_acceptance_and_idempotence(self):
        self.submit()
        self.assertEqual(self.state(self.status()), "pending")
        for bad in (self.receive(term="tzzz9"), self.receive(sha="f" * 64), self.receive(rev=2)):
            self.assertEqual((bad.returncode, bad.stdout), (2, b""))
        self.assertEqual(self.state(self.status()), "pending")
        for _ in range(2):
            r = self.receive()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout), self.pkg()[0])
        self.assertEqual(self.state(self.status()), "received")
        n = len(self.sends())
        self.assertEqual(self.state(self.submit()), "received")
        self.assertEqual(len(self.sends()), n)

    def test_receive_requires_active_route(self):
        self.submit()
        self.set_route(False)
        r = self.receive()
        self.assertEqual((r.returncode, r.stdout), (2, b""))
        self.assertEqual(self.state(self.status()), "pending")  # status доступен при отзыве

    def test_receive_with_ascii_stdout(self):
        self.assertEqual(self.state(self.submit()), "pending")
        r = self.receive(encoding="ascii:strict")
        self.assertEqual(self.state(self.status()), "received")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.decode("ascii")), self.pkg()[0])

    def test_clarification_after_acceptance_only(self):
        self.submit()
        r = self.submit(rev=2)
        self.assertEqual((r.returncode, r.stdout), (2, b""))
        self.receive()
        self.assertEqual(self.state(self.submit(rev=2), 2), "pending")
        self.assertEqual(self.state(self.status(), 2), "pending")
        r = self.receive(rev=1)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), self.pkg()[0])
        self.assertEqual(self.state(self.status(), 2), "pending")
        self.assertEqual(self.receive(rev=1, sha=self.pkg(2)[2]).returncode, 2)
        self.assertEqual(self.receive(rev=2).returncode, 0)
        self.assertEqual(self.receive(rev=1).returncode, 2)


    def test_no_route_no_notification(self):
        (self.home / ".config/ai-toolkit/portfolio" / (self.pid["a"] + ".json")).unlink()
        self.assertEqual(self.submit().returncode, 2)
        self.assertFalse((self.home / ".local").exists())
        self.assertEqual(self.sends(), [])

    def test_reject_unaccepted_or_sensitive_content(self):
        packet, raw, _ = self.pkg()
        invalid = [dict(accepted=False), dict(accepted=1), dict(schema_version=True),
                   dict(event="pr"), dict(event="PASS"), dict(publication="allowed"),
                   dict(date="2026-02-30"), dict(revision=True), dict(stage=" "),
                   dict(basis="name@example.invalid"), dict(others="/private/file"),
                   dict(risk="token=example"), dict(personal="a\nb"), dict(log="raw")]
        samples = [json.dumps(dict(packet, **x)).encode() for x in invalid]
        samples += [raw[:-1] + b', "stage":"duplicate"}', raw + b' ' * 16384]
        for body in samples:
            r = self.submit(raw=body, sha=hashlib.sha256(body).hexdigest())
            self.assertEqual((r.returncode, r.stdout), (2, b""))
            self.assertNotIn(MARK.encode(), r.stderr)
        self.assertEqual(self.sends(), [])

    def test_conflict_and_revocation(self):
        self.assertEqual(self.submit().returncode, 0)
        record = self.home / ".local/state/ai-toolkit/portfolio-v1" / (self.sid + ".json")
        before = record.read_bytes()
        new = json.dumps(dict(self.pkg()[0], result="Other")).encode()
        self.assertEqual(self.submit(raw=new, sha=hashlib.sha256(new).hexdigest()).returncode, 2)
        self.assertEqual(self.run_cli("receive", "--root", self.root["a"], "--id", self.sid,
                         "--revision", "1", "--sha256", self.pkg()[2], term=self.term).returncode, 2)
        self.set_route(False)
        self.assertEqual(self.submit(retry=True).returncode, 2)
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(len(self.sends()), 1)

    def test_concurrent_submit_and_amendment(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: self.submit(), range(2)))
        self.assertEqual([self.state(r) for r in outcomes], ["pending", "pending"])
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.receive().returncode, 0)
        self.assertEqual(self.state(self.submit(2), 2), "pending")
        self.assertEqual(self.receive(2).returncode, 0)
        self.assertEqual(self.receive().returncode, 2)
        self.assertEqual(self.state(self.status(), 2), "received")
        self.assertEqual(len(self.sends()), 2)


    def test_deep_input_is_refused_without_traceback(self):
        raw = b'{"a":' + b"[" * 1500 + b"]" * 1500 + b"}"
        r = self.submit(raw=raw, sha=hashlib.sha256(raw).hexdigest())
        self.assertEqual((r.returncode, r.stdout), (2, b""))
        self.assertNotIn(b"Traceback", r.stderr)
        self.assertEqual(self.sends(), [])

    def test_directory_sync_error_after_reserve(self):
        # Fail only the directory sync after the atomic rename, with no production hook.
        program = """
import os, stat, sys, runpy
real = os.fsync
def sync(fd):
    if stat.S_ISDIR(os.fstat(fd).st_mode):
        raise OSError("synthetic directory failure")
    real(fd)
os.fsync = sync
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        _, raw, digest = self.pkg()
        env = dict(HOME=str(self.home), PATH=str(self.bin), FAKE_HC=str(self.fake))
        r = subprocess.run([sys.executable, "-B", "-c", program, str(SCRIPT), "submit",
                            "--root", str(self.root["a"]), "--approved-sha256", digest],
                           input=raw, env=env, capture_output=True, timeout=30)
        self.assertEqual(self.state(self.status()), "pending")
        self.assertEqual(self.sends(), [])
        self.assertEqual(r.returncode, 3)
        self.assertEqual(json.loads(r.stdout), json.loads(self.status().stdout))
        self.assertEqual(self.state(self.submit(retry=True)), "pending")
        self.assertEqual(len(self.sends()), 1)

    def test_receive_after_uncertain_rename(self):
        self.assertEqual(self.state(self.submit()), "pending")
        program = """
import os, stat, sys, runpy
sync, replace = os.fsync, os.replace
fail = sys.argv[1] == "persistent"
def rename(*args, **kwargs):
    global fail
    replace(*args, **kwargs)
    fail = True
def check(fd):
    if fail and stat.S_ISDIR(os.fstat(fd).st_mode):
        raise OSError("synthetic directory failure")
    sync(fd)
os.replace, os.fsync = rename, check
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        env = dict(HOME=str(self.home), PATH=str(self.bin), FAKE_HC=str(self.fake),
                   HC_TERMINAL_ID=self.term)
        _, raw, digest = self.pkg()

        def refused(mode, *args, data=None):
            r = subprocess.run([sys.executable, "-B", "-c", program, mode, SCRIPT, *args],
                               input=data, capture_output=True, env=env, timeout=30)
            self.assertEqual((r.returncode, r.stdout), (2, b""))
            self.assertNotIn(b"Traceback", r.stderr)

        receive = ["receive", "--root", self.root["b"], "--id", self.sid,
                   "--revision", "1", "--sha256", digest]
        refused("after-rename", *receive)
        record = self.home / ".local/state/ai-toolkit/portfolio-v1" / (self.sid + ".json")
        self.assertEqual(json.loads(record.read_bytes())["received"], raw.decode())
        refused("persistent", *receive)
        refused("persistent", "status", "--root", self.root["a"], "--id", self.sid)
        for flags in ([], ["--retry"]):
            refused("persistent", "submit", "--root", self.root["a"],
                    "--approved-sha256", digest, *flags, data=raw)
        self.assertEqual(self.receive().returncode, 0)
        self.assertEqual(self.state(self.status()), "received")
        self.assertEqual(len(self.sends()), 1)


    def test_first_submit_needs_durable_parent_chain(self):
        # Fail only the parent of the newly created queue, including on retry.
        program = """
import os, sys, runpy
sync = os.fsync
def check(fd):
    parent = os.path.expanduser("~/.local/state/ai-toolkit")
    if os.path.exists(parent) and os.path.samestat(os.stat(parent), os.fstat(fd)):
        raise OSError("synthetic parent sync failure")
    sync(fd)
os.fsync = check
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        _, raw, digest = self.pkg()
        env = dict(HOME=str(self.home), PATH=str(self.bin), FAKE_HC=str(self.fake))
        for flags, code in (([], 3), (["--retry"], 2)):
            r = subprocess.run([sys.executable, "-B", "-c", program, SCRIPT, "submit",
                                "--root", self.root["a"], "--approved-sha256", digest, *flags],
                               input=raw, env=env, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, code)
            self.assertEqual(self.sends(), [])
        self.assertEqual(self.state(self.status()), "pending")
        self.assertEqual(self.state(self.submit(retry=True)), "pending")
        self.assertEqual(len(self.sends()), 1)


if __name__ == "__main__":
    unittest.main()

# Независимые примеры A (для проверки читателем, не исполняются).
# Положительный контроль: «Для доставки внутри одного хоста выбран приватный локальный пакет
#   вместо пересылки текста в терминал. Иначе при смене адреса выжимку видит другая сессия.
#   Цена: общий HOME и локальное состояние. Контроль: подмена получателя не раскрывает текст
#   (test_refusals_rc2_empty_stdout, test_default_submit_privacy), повтор не дублирует запись
#   (test_repeat_and_retry). Остаток: процессы того же пользователя; владелец данных
#   переоценивает при смене хоста или прав.» -> содержит мотив, альтернативу, цену,
#   отказ->мера->проверку, остаток, владельца и условие пересмотра: читатель ПРИНИМАЕТ.
# Отрицательный контроль: «Выбрана пересылка полного текста в терминал, так проще.» -> нет
#   альтернатив, цены, отказа/меры/проверки, остатка, владельца и условия пересмотра; контрпример:
#   смена адреса показывает текст чужой сессии. Читатель ОТКЛОНЯЕТ.
