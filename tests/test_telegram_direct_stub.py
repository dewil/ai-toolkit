import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
COPIED = [
    "telegram-snapshot.py",
    "telegram-pull-one.py",
    "telegram-send.py",
    "telegram-send-one.py",
    "telegram_owner_cli.py",
    "telegram_owner_client.py",
    "telegram_session_owner.py",
    "telegram_mirror.py",
]
LEGACY_SENTINEL = 97
TIMEOUT = 10

SITECUSTOMIZE = '''
import os
import sys

_LOG = os.environ["STUB_EVENT_LOG"]


def _w(line):
    fd = os.open(_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (line + "\\n").encode())
    finally:
        os.close(fd)


def _hook(event, args):
    if event == "socket.connect":
        _w("audit socket.connect")
        raise RuntimeError("network forbidden in synthetic test")
    if event == "open":
        p = args[0]
        if isinstance(p, (str, bytes, os.PathLike)):
            name = os.path.basename(os.fsdecode(p))
            if name == "auth.json" or name.endswith(".session"):
                _w("audit open " + name)
                raise RuntimeError("credential open forbidden in synthetic test")


sys.addaudithook(_hook)
'''

FAKE_TELETHON = '''
import os
fd = os.open(os.environ["STUB_EVENT_LOG"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
os.write(fd, b"telethon-import\\n")
os.close(fd)
os.write(2, b"fake telethon reached (legacy path)\\n")
os._exit(97)
'''


class Scenario:
    def __init__(self, owner_in_project=False):
        self.base = Path(tempfile.mkdtemp(prefix="tg-stub-"))
        os.chmod(self.base, 0o700)
        self.project = self.base / "project"
        (self.project / "scripts").mkdir(parents=True)
        for name in COPIED:
            shutil.copyfile(SCRIPTS / name, self.project / "scripts" / name)
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.pypath = self.base / "pypath"
        self.pypath.mkdir()
        (self.pypath / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        (self.pypath / "telethon.py").write_text(FAKE_TELETHON, encoding="utf-8")
        self.log = self.base / "events.log"
        self.mirror = self.base / "mirror"
        self.mirror.mkdir()
        self.owner = self.base / "owner"
        self.owner.mkdir()
        os.chmod(self.owner, 0o700)
        cfg = {"chats": {"fixture": 101}}
        if owner_in_project:
            cfg["owner_root"] = str(self.owner)
            hb = self.owner / "heartbeat.json"
            hb.write_text(json.dumps({
                "schema_version": 1,
                "instance": str(uuid.uuid4()),
                "pid": os.getpid(),
                "state": "ready",
            }), encoding="utf-8")
            os.chmod(hb, 0o600)
        (self.project / ".telegram-snapshot.json").write_text(json.dumps(cfg), encoding="utf-8")

    @property
    def marker_dir(self):
        return self.home / ".config" / "telegram-owner"

    @property
    def marker(self):
        return self.marker_dir / "direct-disabled"

    def marker_file(self):
        self.marker_dir.mkdir(parents=True)
        self.marker.write_text("", encoding="utf-8")

    def marker_broken_symlink(self):
        self.marker_dir.mkdir(parents=True)
        os.symlink(str(self.base / "no-such-target"), str(self.marker))

    def marker_enotdir(self):
        (self.home / ".config").mkdir()
        self.marker_dir.write_text("not a directory", encoding="utf-8")

    def argv(self, name):
        return {
            "telegram-snapshot.py": [],
            "telegram-pull-one.py": ["101", str(self.mirror)],
            "telegram-send.py": ["--to", "fixture", "--text", "synthetic"],
            "telegram-send-one.py": ["101", "--text", "synthetic"],
        }[name]

    def run(self, name, args, json_flag=False):
        if self.log.exists():
            self.log.unlink()
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "PYTHONPATH": str(self.pypath),
            "STUB_EVENT_LOG": str(self.log),
            "TMPDIR": str(self.base),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cmd = [sys.executable, str(self.project / "scripts" / name), *args]
        if json_flag:
            cmd.append("--json")
        return subprocess.run(
            cmd, cwd=str(self.project), env=env, capture_output=True,
            text=True, encoding="utf-8", timeout=TIMEOUT, stdin=subprocess.DEVNULL,
        )

    def events(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def cleanup(self):
        shutil.rmtree(self.base, ignore_errors=True)


class DirectStubTests(unittest.TestCase):
    def scenario(self, **kw):
        s = Scenario(**kw)
        self.addCleanup(s.cleanup)
        return s

    def describe(self, name, r, s):
        legacy = (" LEGACY SENTINEL 97: fake Telethon was reached"
                  if r.returncode == LEGACY_SENTINEL else "")
        return (f"{name}: rc={r.returncode}{legacy}\nstdout={r.stdout!r}\n"
                f"stderr={r.stderr!r}\nevents={s.events()!r}")

    def parse(self, name, r, s):
        try:
            payload = json.loads(r.stdout)
        except ValueError:
            self.fail("stdout is not exactly one JSON object: " + self.describe(name, r, s))
        self.assertIsInstance(payload, dict, self.describe(name, r, s))
        return payload

    def assert_blocked_json(self, s):
        for name in COPIED[:4]:
            with self.subTest(command=name):
                r = s.run(name, s.argv(name), json_flag=True)
                msg = self.describe(name, r, s)
                self.assertEqual(r.returncode, 2, msg)
                p = self.parse(name, r, s)
                self.assertEqual(p.get("code"), "DIRECT_DISABLED", msg)
                self.assertEqual(p.get("state"), "rejected", msg)
                self.assertEqual(p.get("exit_code"), 2, msg)
                step = p.get("next_step")
                self.assertIsInstance(step, str, msg)
                self.assertIn("--owner-config", step, msg)
                self.assertIn("dry-run", step.lower(), msg)
                paths = {t.strip(".,;:()'\"`") for t in step.split() if "/" in t}
                self.assertGreaterEqual(len(paths), 2, "need a path for each of two skills: " + msg)
                self.assertTrue(r.stderr.strip(), msg)
                self.assertIn("owner", r.stderr.lower(), msg)
                self.assertEqual(s.events(), "", msg)

    def test_marker_file_blocks_all_cli_json(self):
        s = self.scenario()
        s.marker_file()
        self.assert_blocked_json(s)

    def test_broken_symlink_marker_blocks(self):
        s = self.scenario()
        s.marker_broken_symlink()
        self.assert_blocked_json(s)

    def test_marker_check_enotdir_fails_closed(self):
        s = self.scenario()
        s.marker_enotdir()
        for name in COPIED[:4]:
            with self.subTest(command=name):
                r = s.run(name, s.argv(name), json_flag=True)
                msg = self.describe(name, r, s)
                self.assertEqual(r.returncode, 2, msg)
                p = self.parse(name, r, s)
                self.assertEqual(p.get("code"), "INVALID_CONFIG", msg)
                self.assertEqual(p.get("exit_code"), 2, msg)
                self.assertNotIn("telethon-import", s.events(), msg)
                self.assertEqual(s.events(), "", msg)

    def test_human_mode_message(self):
        s = self.scenario()
        s.marker_file()
        for name in COPIED[:4]:
            with self.subTest(command=name):
                r = s.run(name, s.argv(name))
                msg = self.describe(name, r, s)
                out = r.stdout + r.stderr
                self.assertEqual(r.returncode, 2, msg)
                self.assertIn("DIRECT_DISABLED", out, msg)
                self.assertTrue(any(t in out for t in
                                    ("owner_config", "owner_root", "--owner-config", "--owner-root")), msg)
                self.assertIn("dry-run", out.lower(), msg)
                self.assertEqual(s.events(), "", msg)

    def test_help_unaffected_by_marker(self):
        s = self.scenario()
        s.marker_file()
        for name in COPIED[:4]:
            with self.subTest(command=name):
                r = s.run(name, ["--help"])
                msg = self.describe(name, r, s)
                self.assertEqual(r.returncode, 0, msg)
                self.assertIn("Шлюз Telegram", r.stdout, msg)
                self.assertEqual(s.events(), "", msg)

    def test_control_marker_absent_reaches_legacy_sentinel(self):
        s = self.scenario()
        r = s.run("telegram-pull-one.py", s.argv("telegram-pull-one.py"), json_flag=True)
        msg = self.describe("telegram-pull-one.py", r, s)
        self.assertEqual(r.returncode, LEGACY_SENTINEL, msg)
        self.assertIn("telethon-import", s.events(), msg)
        self.assertNotIn("DIRECT_DISABLED", r.stdout, msg)

    def test_owner_errors_keep_own_codes_with_marker(self):
        s = self.scenario()
        s.marker_file()
        base = s.argv("telegram-pull-one.py")
        cases = [
            ("owner-root-no-heartbeat", ["--owner-root", str(s.owner)], "OWNER_UNAVAILABLE", 7),
            ("missing-owner-config", ["--owner-config", str(s.base / "missing.json")], "INVALID_CONFIG", 2),
        ]
        for label, extra, code, rc in cases:
            with self.subTest(case=label):
                r = s.run("telegram-pull-one.py", base + extra, json_flag=True)
                msg = self.describe(label, r, s)
                self.assertEqual(r.returncode, rc, msg)
                p = self.parse(label, r, s)
                self.assertEqual(p.get("code"), code, msg)
                self.assertEqual(p.get("exit_code"), rc, msg)
                self.assertEqual(s.events(), "", msg)

    def test_marker_with_ready_project_owner_dry_run(self):
        s = self.scenario(owner_in_project=True)
        s.marker_file()
        r = s.run("telegram-send-one.py", s.argv("telegram-send-one.py"), json_flag=True)
        msg = self.describe("telegram-send-one.py", r, s)
        self.assertEqual(r.returncode, 0, msg)
        p = self.parse("telegram-send-one.py", r, s)
        self.assertEqual(p.get("code"), "LOCAL_CHECK_OK", msg)
        self.assertEqual(p.get("exit_code"), 0, msg)
        self.assertEqual(s.events(), "", msg)

    def test_wrong_option_follows_parser(self):
        s = self.scenario()
        s.marker_file()
        r = s.run("telegram-send-one.py", s.argv("telegram-send-one.py") + ["--no-such-option"])
        msg = self.describe("telegram-send-one.py", r, s)
        self.assertEqual(r.returncode, 2, msg)
        self.assertNotIn("DIRECT_DISABLED", r.stdout, msg)
        self.assertEqual(s.events(), "", msg)


if __name__ == "__main__":
    unittest.main()
