#!/usr/bin/env python3
"""Blind SPEC section 4 CLI contracts; synthetic executables and auth only.

No imports of the implementation, real Codex, network, or OS isolation claims.
The host wire format follows NativeWrapperReview's public protocol example.
Every temporary resource is owned by this test below the assignment directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT.parent
SCRIPT = ROOT / "scripts/codex-sandbox.py"
AUTH = "SYNTHETIC_CAPABILITY_AUTH"
RAW = "SYNTHETIC_PROBE_OUTPUT_NEVER_EXPORT"
WARNING = "SYNTHETIC_VERSION_STDERR_NEVER_EXPORT"
PROXY = "http://capability-proxy.invalid:3128/"

# Command-specific help prevents a root-help token from satisfying exec/sandbox.
HELP = {
    "root": "--no-daemon --ask-for-approval <POLICY> [never]",
    "exec": ("--strict-config --ignore-rules --ephemeral --skip-git-repo-check "
             "--json --output-schema <FILE> -C <DIR> -m <MODEL> [PROMPT] [-]"),
    "sandbox": "-P, --permission-profile <PROFILE> -C <DIR>",
}
REQUIRED = (
    ("root", "--no-daemon"), ("root", "--ask-for-approval"),
    ("exec", "--strict-config"), ("exec", "--ignore-rules"),
    ("exec", "--ephemeral"), ("exec", "--skip-git-repo-check"),
    ("exec", "--json"), ("exec", "--output-schema"),
    ("exec", "-C"), ("exec", "-m"), ("sandbox", "-C"),
)

# All executables use this transport simulator. It records stage boundaries,
# implements the public host protocol, and never runs a real CLI or probe code.
FAKE = r'''
import json, os, pathlib, struct, sys, time, tomllib
BASE = pathlib.Path(__BASE__)
case = json.loads((BASE / "case.json").read_text())
args = sys.argv[1:]
name = pathlib.Path(sys.argv[0]).name
def record(stage, **fields):
    with (BASE / "events.jsonl").open("a") as out:
        out.write(json.dumps(dict(stage=stage, pid=os.getpid(), **fields)) + "\n")
def fail(stage):
    if case.get("failure") == stage:
        print("SYNTHETIC_PROBE_OUTPUT_NEVER_EXPORT", file=sys.stderr)
        raise SystemExit(73)
if name == "bwrap":
    boundary = args.index("--") if "--" in args else len(args)
    command = args[boundary + 1:]
    executable = pathlib.Path(command[0]).name if command else ""
    record("bwrap", network="--share-net" in args, executable=executable)
    fail("bwrap")
    if executable not in ("codex", "codex-code-mode-host"):
        # A namespace availability probe has an exit-status-only contract.
        raise SystemExit(0)
    if pathlib.Path(command[0]).resolve() != (BASE / "bin" / executable).resolve():
        raise SystemExit("refusing a non-synthetic runtime")
    # Translate only the documented private-state bind for the fake transport.
    for i, word in enumerate(args[:-2]):
        if word in ("--bind", "--ro-bind") and args[i + 2] == "/state/codex":
            os.environ["CAPABILITY_FAKE_STATE"] = args[i + 1]
    os.execv(command[0], command)
if name == "codex-code-mode-host":
    if "--help" in args:
        record("host-help")
        print("codex-code-mode-host --listen stdio")
        raise SystemExit(0)
    record("host-start")
    fail("host")
    if case.get("failure") == "host-timeout":
        time.sleep(8)
        raise SystemExit(74)
    def read_exact(n):
        result = b""
        while len(result) < n:
            part = sys.stdin.buffer.read(n - len(result))
            if not part:
                raise SystemExit(0)
            result += part
        return result
    def send(value):
        payload = json.dumps(value).encode()
        sys.stdout.buffer.write(struct.pack("<I", len(payload)) + payload)
        sys.stdout.buffer.flush()
    while True:
        size = struct.unpack("<I", read_exact(4))[0]
        request = json.loads(read_exact(size))
        kind = request.get("type")
        if case.get("failure") == "host-protocol":
            record("host-invalid-protocol")
            send({"type": "synthetic/unknown", "secret": "SYNTHETIC_PROBE_OUTPUT_NEVER_EXPORT"})
            continue
        if kind == "connection/hello":
            record("host-hello")
            send({"type": "connection/ready", "version": 1, "capabilities": []})
        elif kind == "operation/request":
            method = request["request"]["method"]
            record("host-operation", method=method)
            if method == "session/open":
                send({"type": "operation/response", "id": request["id"],
                      "result": {"status": "ok"}})
            elif method == "session/execute":
                globals_ = {k: "undefined" for k in (
                    "process", "require", "fetch", "Deno", "Bun", "WebSocket",
                    "XMLHttpRequest", "Worker", "Buffer")}
                value = {"positive": 5, "globals": globals_, "toolKeys": [], "toolCount": 0}
                value.update({k: "unsupported import in exec" for k in (
                    "node:fs", "node:net", "file:///state/codex/auth.json")})
                if case.get("failure") == "host-answer":
                    value["positive"] = 6
                send({"type": "execute/initialResponse", "id": request["id"],
                      "result": {"status": "ok", "value": {"Result": {
                          "error_text": None, "content_items": [
                              {"type": "text", "text": json.dumps(value)}]}}}})
            else:
                send({"type": "operation/response", "id": request["id"],
                      "result": {"status": "ok"}})
if name != "codex":
    raise SystemExit("unexpected fake executable")
if "--version" in args:
    record("version")
    print(case.get("version", "codex-cli 0.162.1"))
    if case.get("version_stderr"):
        print(case["version_stderr"], file=sys.stderr)
    raise SystemExit(case.get("version_exit", 0))
if "--help" in args:
    command = "exec" if "exec" in args else "sandbox" if "sandbox" in args else "root"
    record("help", command=command)
    print(case["help"][command])
    raise SystemExit(case.get("help_exit", {}).get(command, 0))
if "sandbox" in args:
    profile = next((args[i + 1] for i, a in enumerate(args[:-1])
                    if a in ("-P", "--permission-profile")), None)
    form = next((a for a in args if a in ("-P", "--permission-profile")), None)
    record("profile", profile=profile, form=form)
    if form not in [word.strip(",") for word in case["help"]["sandbox"].split()]:
        raise SystemExit(79)
    fail("profile")
    raise SystemExit(0)
if "exec" not in args:
    record("unexpected-cli")
    raise SystemExit(76)
state = pathlib.Path(os.environ.get("CAPABILITY_FAKE_STATE", "/nonexistent-fake-state"))
config_path = state / "config.toml"
config = config_path.read_text() if config_path.is_file() else ""
if "--output-schema" in args:
    schema = args[args.index("--output-schema") + 1]
    mapped = state / pathlib.Path(schema).name if schema.startswith("/state/codex/") else pathlib.Path(schema)
    if not mapped.is_file():
        # The two documented offline sentinels. Never evaluate prompt/probe code.
        def key_paths(value, prefix=()):
            found = set()
            for key, child in value.items():
                path = (*prefix, key)
                found.add(path)
                if isinstance(child, dict):
                    found.update(key_paths(child, path))
            return found
        allowed = {tuple(path) for path in case["config_keys"]}
        unknown = bool(key_paths(tomllib.loads(config)) - allowed)
        for i, word in enumerate(args[:-1]):
            if word in ("-c", "--config"):
                unknown |= bool(key_paths(tomllib.loads(args[i + 1])) - allowed)
        stage = "strict-unknown" if unknown else "strict-schema"
        record(stage)
        fail("strict")
        if case.get("failure") == "strict-early-schema":
            unknown = False
        if case.get("failure") == "strict-success":
            raise SystemExit(0)
        if unknown:
            print("unknown configuration field", file=sys.stderr)
        else:
            print("Failed to read output schema file", file=sys.stderr)
        raise SystemExit(1)
record("live", strict="--strict-config" in args, schema="--output-schema" in args)
(BASE / "model-called").write_text("SYNTHETIC ONLY")
for value in (
    {"type": "thread.started", "thread_id": "synthetic-capability-thread"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "answer", "type": "agent_message",
     "text": "synthetic capability answer"}},
    {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1,
                                         "cached_input_tokens": 0}},
):
    print(json.dumps(value))
'''


class CapabilityFixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="capability-test-", dir=TASK)
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.fixture = self.base / "fixture"
        self.fixture.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.tmp = self.base / "tmp"
        self.tmp.mkdir()
        self.home = self.base / "home"
        self.home.mkdir()
        self.auth = self.base / "synthetic-auth.json"
        self.auth.write_text(json.dumps({"synthetic": AUTH}), encoding="utf-8")
        self.auth.chmod(0o600)
        self.original_auth = self.auth.read_bytes()
        self.case = {"help": dict(HELP)}
        for name in ("codex", "bwrap", "codex-code-mode-host"):
            path = self.bin / name
            path.write_text("#!" + sys.executable + "\n" +
                            FAKE.replace("__BASE__", repr(str(self.base))), encoding="utf-8")
            path.chmod(0o755)
        self.env = {"PATH": str(self.bin), "HOME": str(self.home),
                    "TMPDIR": str(self.tmp), "LANG": "C.UTF-8",
                    "PYTHONDONTWRITEBYTECODE": "1", "CAPABILITY_PARENT_SECRET": RAW}
        # Calibrate valid TOML keys through the public dry-run contract. This
        # avoids guessing the spelling of a future unknown-key startup sentinel.
        keys = set()
        def collect(value, prefix=()):
            for key, child in value.items():
                path = (*prefix, key)
                keys.add(path)
                if isinstance(child, dict):
                    collect(child, path)
        (self.base / "case.json").write_text(json.dumps(self.case), encoding="utf-8")
        for judge in (False, True):
            argv = [sys.executable, str(SCRIPT), "--mode", "eval", "--root", str(self.fixture),
                    "--model", "synthetic-capability-model", "--auth-file", str(self.auth), "--dry-run"]
            control = subprocess.run([*argv, *(["--judge"] if judge else [])],
                                     capture_output=True, text=True, env=self.env, timeout=20)
            self.assertEqual(control.returncode, 0, "invalid positive transport control: " + control.stderr)
            collect(tomllib.loads(json.loads(control.stdout)["config"]))
        self.case["config_keys"] = sorted(keys)

    def events(self):
        path = self.base / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def invoke(self, flag="--dry-run", *, judge=False, extra=(), live=False):
        (self.base / "case.json").write_text(json.dumps(self.case), encoding="utf-8")
        # Each invocation gets its own log; no stale marker can pass an assertion.
        for name in ("events.jsonl", "model-called"):
            (self.base / name).unlink(missing_ok=True)
        state = self.base / "private-state"
        argv = [sys.executable, str(SCRIPT), "--mode", "eval", "--root", str(self.fixture),
                "--model", "synthetic-capability-model", "--auth-file", str(self.auth),
                "--state-dir", str(state), "--timeout", "2"]
        if flag:
            argv.append(flag)
        if judge:
            argv.append("--judge")
        done = subprocess.run([*argv, *extra], input="synthetic prompt", capture_output=True,
                              text=True, env=self.env, timeout=20)
        self.assertEqual(self.auth.read_bytes(), self.original_auth)
        for secret in (AUTH, RAW, WARNING):
            self.assertNotIn(secret, done.stdout + done.stderr)
        self.assertFalse(state.exists(), "wrapper leaked its private state")
        self.assertEqual(list(self.tmp.iterdir()), [], "wrapper leaked temporary files")
        for event in self.events():
            if event["stage"] == "host-start":
                with self.assertRaises(ProcessLookupError, msg="wrapper left its host process alive"):
                    os.kill(event["pid"], 0)
        if not live:
            self.assertFalse((self.base / "model-called").exists(), "model called before admission")
        return done

    def admitted(self, **kwargs):
        done = self.invoke(**kwargs)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def refused(self, stage, **kwargs):
        done = self.invoke(**kwargs)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertRegex(done.stderr.lower(), stage)
        return done


class SandboxCapabilities(CapabilityFixture):
    def test_two_compatible_versions_are_admitted_in_both_profiles(self):
        for version in ("0.162.1", "0.180.0"):
            self.case["version"] = "codex-cli " + version
            for judge in (False, True):
                with self.subTest(version=version, judge=judge):
                    body = json.loads(self.admitted(judge=judge).stdout)
                    self.assertEqual(body["cli_version"], "codex-cli " + version)

    def test_semver_suffix_and_whitespace_are_preserved_normalized(self):
        self.case["version"] = " \t codex-cli 0.180.0-rc.2+build.9 \t\n"
        body = json.loads(self.admitted().stdout)
        self.assertEqual(body["cli_version"], "codex-cli 0.180.0-rc.2+build.9")

    def test_stderr_warning_does_not_change_version_identity(self):
        self.case["version_stderr"] = WARNING
        body = json.loads(self.admitted().stdout)
        self.assertEqual(body["cli_version"], "codex-cli 0.162.1")

    def test_empty_and_invalid_versions_refuse(self):
        for version in ("", "codex-cli 0.162", "codex-cli garbage", "codex-cli 00.162.1"):
            with self.subTest(version=version):
                self.case["version"] = version
                self.refused(r"version|semver|верси")

    def test_ambiguous_or_trailing_version_text_refuses(self):
        for version in ("codex-cli 0.162.1\ncodex-cli 0.180.0",
                        "codex-cli 0.162.1\ncodex-cli 0.162.1", "codex-cli 0.162.1 trailing"):
            with self.subTest(version=version):
                self.case["version"] = version
                self.refused(r"version|semver|верси")

    def test_nonzero_version_refuses_even_with_valid_stdout(self):
        self.case["version_exit"] = 7
        self.refused(r"version|верси")

    def test_each_required_flag_is_command_specific_and_token_exact(self):
        for judge in (False, True):
            for command, option in REQUIRED:
                for mutation in ("missing", "wrong-command", "substring"):
                    with self.subTest(judge=judge, command=command, option=option, mutation=mutation):
                        self.case["help"] = dict(HELP)
                        replacement = option + "-synthetic-only" if mutation == "substring" else ""
                        self.case["help"][command] = HELP[command].replace(option, replacement)
                        if mutation == "wrong-command":
                            other = "exec" if command == "root" else "root"
                            self.case["help"][other] += " " + option
                        self.refused(r"help|flag|option|capabilit|флаг|опци|справк", judge=judge)

    def test_nonzero_help_refuses_despite_complete_option_text(self):
        for command in HELP:
            with self.subTest(command=command):
                self.case["help_exit"] = {command: 9}
                self.refused(r"help|required command|справк|capabilit")

    def test_profile_option_form_matches_actual_native_argv(self):
        for advertised in ("-P", "--permission-profile"):
            with self.subTest(advertised=advertised):
                self.case["help"] = dict(HELP, sandbox=advertised + " <PROFILE> -C <DIR>")
                done = self.invoke("--preflight")
                profiles = [e for e in self.events() if e["stage"] == "profile"]
                # The CLI can use either documented form, but must not assume its alias.
                if done.returncode == 0:
                    self.assertTrue(profiles, "preflight skipped the native profile")
                    self.assertTrue(all(e["profile"] == "eval" for e in profiles))
                    self.assertTrue(all(e["form"] == advertised for e in profiles))
                else:
                    self.assertEqual(done.returncode, 2, done.stderr)
                    self.assertRegex(done.stderr.lower(), r"permission-profile|\-p|profile|профил")
                    self.assertFalse(profiles, "unsupported parameter reached native profile")

    def test_absent_profile_flag_refuses(self):
        self.case["help"]["sandbox"] = "-C <DIR> --permission-profile-extra"
        self.refused(r"permission-profile|\-p|profile|профил")

    def test_missing_runtime_refuses_before_live_for_all_entrypoints(self):
        for runtime, reason in (("codex", r"codex|runtime"), ("bwrap", r"bwrap|bubblewrap")):
            original = self.bin / runtime
            hidden = self.base / (runtime + "-hidden")
            original.rename(hidden)
            try:
                for flag in ("--dry-run", "--preflight", None):
                    with self.subTest(runtime=runtime, flag=flag):
                        self.refused(reason, flag=flag)
            finally:
                hidden.rename(original)

    def test_missing_host_refuses_even_dry_run(self):
        (self.bin / "codex-code-mode-host").unlink()
        for flag in ("--dry-run", "--preflight", None):
            with self.subTest(flag=flag):
                self.refused(r"code.?mode.*host|host.*(?:unavailable|missing)", flag=flag)

    def test_dry_run_profiles_schema_and_proxy_redaction(self):
        self.env["HTTPS_PROXY"] = PROXY
        for judge in (False, True):
            with self.subTest(judge=judge):
                done = self.admitted(judge=judge)
                self.assertNotIn(PROXY.rstrip("/"), done.stdout + done.stderr)
                self.assertNotIn(str(self.auth), done.stdout)
                body = json.loads(done.stdout)
                argv = body["argv"]
                self.assertIn("--strict-config", argv)
                self.assertIn("--share-net", argv, "trusted CLI needs API access")
                config = tomllib.loads(body["config"])
                profile = config["permissions"]["judge" if judge else "eval"]
                self.assertFalse(profile["network"]["enabled"])
                if judge:
                    self.assertEqual(profile["filesystem"][":workspace_roots"]["."], "read")
                else:
                    self.assertEqual(profile["extends"], ":workspace")
                self.assertEqual(profile["filesystem"]["/state/codex"], "deny")
                self.assertTrue(config["features"]["code_mode_host"])
                if judge:
                    for feature in ("shell_tool", "unified_exec"):
                        self.assertFalse(config["features"][feature])
                    self.assertEqual(argv[argv.index("--output-schema") + 1],
                                     "/state/codex/output-schema.json")
                else:
                    # Omitted switches retain native defaults; explicitly
                    # disabling both command routes violates the eval contract.
                    self.assertTrue(config["features"].get("shell_tool", True) or
                                    config["features"].get("unified_exec", True))
                stages = [e["stage"] for e in self.events()]
                self.assertNotIn("profile", stages)
                self.assertNotIn("host-start", stages)
                self.assertNotIn("strict-schema", stages)

    def assert_probe_order(self, *, live):
        events = self.events()
        stages = [e["stage"] for e in events]
        for stage in ("profile", "host-start", "host-hello", "strict-schema", "strict-unknown"):
            with self.subTest(required_stage=stage):
                self.assertIn(stage, stages, "mandatory offline stage skipped: " + stage)
        execution = [i for i, e in enumerate(events) if e["stage"] == "host-operation"
                     and e["method"] == "session/execute"]
        self.assertTrue(execution, "host handshake did not run its readiness cell")
        if live:
            self.assertEqual(stages.count("live"), 1)
            for stage in ("profile", "host-hello", "strict-schema", "strict-unknown"):
                if stage in stages:  # Absence already has its own failed assertion.
                    self.assertLess(stages.index(stage), stages.index("live"))
            self.assertLess(execution[0], stages.index("live"))
        for i, event in enumerate(events):
            if event["stage"] in ("host-start", "strict-schema", "strict-unknown"):
                enclosing = next(e for e in reversed(events[:i]) if e["stage"] == "bwrap")
                self.assertFalse(enclosing["network"], "offline probe shared outer network")

    def test_preflight_executes_all_controls_without_model(self):
        for version in ("0.162.1", "0.180.0"):
            self.case["version"] = "codex-cli " + version
            for judge in (False, True):
                with self.subTest(version=version, judge=judge):
                    self.admitted(flag="--preflight", judge=judge)
                    self.assert_probe_order(live=False)

    def test_live_stub_runs_once_only_after_all_controls(self):
        for judge in (False, True):
            with self.subTest(judge=judge):
                self.admitted(flag=None, judge=judge, live=True)
                self.assertTrue((self.base / "model-called").exists())
                self.assert_probe_order(live=True)
                live = next(e for e in self.events() if e["stage"] == "live")
                self.assertTrue(live["strict"])
                self.assertEqual(live["schema"], judge)

    def test_failed_probe_refuses_at_its_stage_and_cleans_state(self):
        self.case["version"] = "codex-cli 0.180.0"
        for failure, reached, reason in (
            ("bwrap", "bwrap", r"bwrap|bubblewrap|namespace|native profile"),
            ("profile", "profile", r"profile|native|профил"),
            ("host", "host-start", r"host"),
            ("host-protocol", "host-invalid-protocol", r"host|protocol|readiness"),
            ("host-answer", "host-operation", r"host|readiness"),
            ("strict", "strict-schema", r"strict|startup|schema"),
            ("strict-early-schema", "strict-unknown", r"strict|startup|config"),
            ("strict-success", "strict-schema", r"strict|startup|schema"),
        ):
            self.case["failure"] = failure
            for judge in (False, True):
                with self.subTest(failure=failure, judge=judge):
                    self.refused(reason, flag=None, judge=judge)
                    stages = [e["stage"] for e in self.events()]
                    self.assertIn(reached, stages, "refused before the deliberately failing probe")

    def test_host_timeout_refuses_and_reaps_process(self):
        self.case["failure"] = "host-timeout"
        self.refused(r"host.*(?:timeout|timed|readiness)|(?:timeout|timed).*host", flag="--preflight")
        hosts = [e for e in self.events() if e["stage"] == "host-start"]
        self.assertTrue(hosts, "timeout was not exercised")
        for host in hosts:
            with self.assertRaises(ProcessLookupError, msg="timed-out host still alive"):
                os.kill(host["pid"], 0)

    def test_invalid_proxy_refuses_without_exporting_its_value(self):
        for proxy in ("http://user:" + RAW + "@proxy.invalid:3128",
                      "http://proxy.invalid:3128/?token=" + RAW,
                      "http://proxy.invalid:3128/path", "http://proxy.invalid:3128/#" + RAW):
            with self.subTest(kind=proxy.split("@")[-1].split("?")[0].split("#")[0]):
                self.env["HTTPS_PROXY"] = proxy
                self.refused(r"proxy")

    def test_forwarded_overrides_refuse_before_any_runtime_probe(self):
        for judge in (False, True):
            for forwarded in (("--", "--dangerously-bypass-approvals-and-sandbox"),
                              ("--", "-c", "permissions.eval.network.enabled=true"),
                              ("--", "--search")):
                with self.subTest(judge=judge, forwarded=forwarded):
                    self.refused(r"argument|override|forward|option|аргумент|переопредел", judge=judge,
                                 extra=forwarded)
                    self.assertFalse(self.events(), "override rejection happened after CLI admission")


class CapabilityMetadata(CapabilityFixture):
    def setUp(self):
        super().setUp()
        self.copy = self.base / "runner-copy"
        # A byte-for-byte test copy provides CLI-controlled output directories.
        # Its implementation is neither imported nor inspected by these tests.
        shutil.copytree(ROOT / "scripts", self.copy / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.scenario_id = "99-capability-version"
        scenario = self.copy / "evals/scenarios" / self.scenario_id
        (scenario / "fixture").mkdir(parents=True)
        (scenario / "prompt.md").write_text("Synthetic capability prompt", encoding="utf-8")
        (scenario / "expect.json").write_text(json.dumps({
            "title": "Synthetic version provenance", "harness": True, "rules": [],
            "hard": [{"exit_ok": {}}], "soft": [],
        }), encoding="utf-8")
        codex_home = self.home / ".codex"
        codex_home.mkdir()
        shutil.copyfile(self.auth, codex_home / "auth.json")
        (codex_home / "auth.json").chmod(0o600)
        # Executable scripts in the copy may use /usr/bin/env python3.
        (self.bin / "python3").symlink_to(sys.executable)

    def runner(self, model, *flags):
        (self.base / "case.json").write_text(json.dumps(self.case), encoding="utf-8")
        done = subprocess.run([sys.executable, str(self.copy / "scripts/run-evals.py"),
                               "--provider", "codex", "--model", model,
                               "--scenario", self.scenario_id, "--runs", "1", *flags],
                              capture_output=True, text=True, env=self.env, cwd=self.copy, timeout=30)
        for secret in (AUTH, RAW, WARNING):
            self.assertNotIn(secret, done.stdout + done.stderr)
        self.assertEqual(self.auth.read_bytes(), self.original_auth)
        return done

    def baseline(self, model):
        path = self.copy / "evals/baselines" / (model + ".json")
        self.assertTrue(path.is_file(), "baseline was not produced by the CLI")
        data = json.loads(path.read_text())
        # Public baseline v2 has a scenarios map, with per-scenario provenance.
        self.assertIn(self.scenario_id, data["scenarios"])
        return path, data, data["scenarios"][self.scenario_id]

    def test_metadata_keeps_actual_versions_and_suffix(self):
        for version in ("0.162.1", "0.180.0", "0.180.0-rc.2+build.9"):
            with self.subTest(version=version):
                self.case["version"] = "codex-cli " + version
                done = self.runner("synthetic-capability-model", "--baseline")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                _, _, entry = self.baseline("synthetic-capability-model")
                self.assertEqual(entry["provenance"]["cli_version"], "codex-cli " + version)
                self.assertEqual(entry["measurements"]["infrastructure_error_runs"], 0)
                self.assertIsNotNone(entry["provenance"]["isolation_config_sha256"])

    def test_version_change_makes_comparison_incomparable(self):
        done = self.runner("synthetic-reference", "--baseline")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        path, data, entry = self.baseline("synthetic-reference")
        self.assertEqual(entry["measurements"]["evaluated"], 1, "baseline did not exercise the fake live path")
        # Deliberately differ only the documented provenance field. This tests
        # comparison separately from admission of a newer executable.
        entry["provenance"]["cli_version"] = "codex-cli 0.180.0"
        path.write_text(json.dumps(data), encoding="utf-8")
        done = self.runner("synthetic-candidate", "--compare", "synthetic-reference", "--vary", "harness")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertRegex((done.stdout + done.stderr).lower(), r"incomparable|несопоставим")
        self.assertRegex((done.stdout + done.stderr).lower(), r"cli.version|cli.?version|верси")

    def test_changed_bundled_host_hash_makes_comparison_incomparable(self):
        done = self.runner("synthetic-reference", "--baseline")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        _, _, before = self.baseline("synthetic-reference")
        self.assertEqual(before["measurements"]["evaluated"], 1)
        host = self.bin / "codex-code-mode-host"
        with host.open("a", encoding="utf-8") as out:
            out.write("\n# synthetic packaging revision changes bytes, not protocol\n")
        done = self.runner("synthetic-candidate", "--baseline", "--compare", "synthetic-reference")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        _, _, after = self.baseline("synthetic-candidate")
        self.assertEqual(before["provenance"]["cli_version"], after["provenance"]["cli_version"])
        self.assertNotEqual(before["provenance"]["isolation_config_sha256"],
                            after["provenance"]["isolation_config_sha256"])
        self.assertRegex((done.stdout + done.stderr).lower(), r"incomparable|несопоставим")
        self.assertIn("isolation_config_sha256", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
