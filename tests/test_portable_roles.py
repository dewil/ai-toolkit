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
NATIVE = {
    "code-reviewer": dict(tools=["Read", "Grep", "Glob", "Bash"], model="sonnet",
                          effort="medium", color="yellow", memory="project"),
    "debugger": dict(tools=["Read", "Edit", "Bash", "Grep", "Glob"], model="sonnet",
                     effort="medium", color="red", memory=None),
}
LEGACY = {
    "code-reviewer": b"---\nname: code-reviewer\ndescription: Old reviewer\ntools: Read, Grep\n"
                     b"model: opus\neffort: high\ncolor: blue\nmemory: project\n---\nOld reviewer body\n",
    "debugger": b"---\nname: debugger\ndescription: Old debugger\ntools: Read, Bash\n"
                b"model: opus\neffort: high\ncolor: green\n---\nOld debugger body\n",
}


def run(script, verb, root, *extra):
    cmd = [sys.executable, "-B", str(ROOT / "scripts" / script), verb, "--root", str(root), *extra]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(root))


def parse(path):
    text = Path(path).read_bytes().decode()
    assert text.startswith("---\n"), f"no frontmatter in {path}"
    head, body = text[4:].split("\n---\n", 1)
    fm = {}
    for line in head.splitlines():
        if ":" in line and not line.startswith((" ", "-")):
            key, value = line.split(":", 1)
            fm[key.strip()] = value.strip()
    return fm, body.encode()


def tool_list(value):
    return [x.strip() for x in value.strip("[] ").split(",") if x.strip()]


class PortableRolesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        os.chmod(self.tmp, 0o700)
        self.proj = self.tmp / "proj"
        self.proj.mkdir(mode=0o700)
        os.chmod(self.proj, 0o700)

    def ok(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def install(self, bundle):
        self.ok(run("ai-bootstrap.py", "apply", self.proj, "--bundle", str(bundle), "--types", "coding",
                    "--adapters", "codex,claude,kimi", "--project-id", str(uuid.uuid4())))

    def legacy_bundle(self):
        dest = self.tmp / "legacy"
        dest.mkdir(mode=0o700)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copy2(ROOT / "manifest.yaml", dest / "manifest.yaml")
        shutil.copytree(ROOT / "templates" / "ai", dest / "templates" / "ai", symlinks=True, ignore=ignore)
        for name in ("rules", "commands", "skills", "agents", "scripts"):
            shutil.copytree(ROOT / name, dest / name, symlinks=True, ignore=ignore)
        for name, data in LEGACY.items():
            (dest / "agents" / f"{name}.md").write_bytes(data)
        return dest

    def roles(self):
        return self.proj / ".AI" / "roles"

    def native(self):
        return self.proj / ".claude" / "agents"

    def force_legacy_link(self, target="../.AI/roles"):
        link = self.native()
        if link.is_symlink():
            link.unlink()
        elif link.exists():
            shutil.rmtree(link)
        link.parent.mkdir(exist_ok=True)
        os.symlink(target, link)

    def plan(self):
        proc = self.ok(run("ai-sync.py", "plan", self.proj, "--bundle", str(ROOT)))
        return json.loads(proc.stdout)

    def sync_apply(self):
        data = self.plan()
        self.assertIs(data["applicable"], True)
        self.assertEqual(data["status"], "planned")
        self.ok(run("ai-sync.py", "apply", self.proj, "--bundle", str(ROOT), "--expect-plan", data["plan_sha256"]))

    def assert_roles_current(self):
        for name, want in NATIVE.items():
            generic, gbody = parse(self.roles() / f"{name}.md")
            self.assertEqual(set(generic), {"name", "description"})
            self.assertEqual(generic["name"], name)
            self.assertIn("MODELS", gbody.decode())
            fm, body = parse(self.native() / f"{name}.md")
            self.assertEqual(fm["name"], name)
            self.assertEqual(tool_list(fm["tools"]), want["tools"])
            for key in ("model", "effort", "color"):
                self.assertEqual(fm[key], want[key])
            self.assertEqual(fm.get("memory"), want["memory"])
            self.assertEqual(body, gbody)
        text = (self.roles() / "code-reviewer.md").read_text()
        for word in ("BLOCKED", "PASS with notes", "PASS"):
            self.assertIn(word, text)
        start = (self.proj / ".AI" / "START.md").read_text()
        for name in NATIVE:
            self.assertIn(name, start)
        self.assertEqual((self.roles() / "explorer.md").read_bytes(), (self.native() / "explorer.md").read_bytes())

    def test_fresh_install(self):
        self.install(ROOT)
        self.assert_roles_current()
        self.ok(run("ai-bootstrap.py", "check", self.proj))
        self.ok(run("ai-sync.py", "check", self.proj))

    def test_unchanged_generic_roles_control(self):
        self.install(ROOT)
        before = {n: (self.roles() / f"{n}.md").read_bytes() for n in NATIVE}
        # First sync records the template and its own provenance.
        if self.plan()["status"] == "planned":
            self.sync_apply()
        data = self.plan()
        self.assertEqual(data["status"], "up-to-date")
        self.assertIsInstance(data["plan_sha256"], str)
        self.ok(run("ai-bootstrap.py", "build", self.proj))
        self.assertEqual(before, {n: (self.roles() / f"{n}.md").read_bytes() for n in NATIVE})

    def test_portable_edit_updates_native(self):
        self.install(ROOT)
        with open(self.roles() / "debugger.md", "a", encoding="utf-8") as fh:
            fh.write("\nPortable edit marker.\n")
        self.ok(run("ai-bootstrap.py", "build", self.proj))
        self.assertIn("Portable edit marker.", (self.native() / "debugger.md").read_text())
        self.assert_roles_current()

    def test_manual_generated_edit_not_silently_lost(self):
        self.install(ROOT)
        target = self.native() / "code-reviewer.md"
        self.assertNotEqual(target.resolve(), (self.roles() / "code-reviewer.md").resolve())
        target.write_text(target.read_text() + "\nManual generated edit.\n")
        proc = run("ai-bootstrap.py", "build", self.proj)
        self.assertTrue(proc.returncode != 0 or "Manual generated edit." in target.read_text(),
                        proc.stdout + proc.stderr)

    def test_legacy_symlink_upgrade(self):
        self.install(self.legacy_bundle())
        self.force_legacy_link()
        self.assertEqual((self.roles() / "debugger.md").read_bytes(), LEGACY["debugger"])
        self.sync_apply()
        self.assert_roles_current()
        self.assertEqual(self.plan()["status"], "up-to-date")
        self.ok(run("ai-sync.py", "check", self.proj))
        self.ok(run("ai-bootstrap.py", "check", self.proj))

    def test_local_only_role_survives_sync(self):
        self.install(self.legacy_bundle())
        self.force_legacy_link()
        intent = self.proj / ".AI" / "canon" / "canon.intent.yaml"
        data = json.loads(intent.read_text())
        data.setdefault("local_only", []).append("agents/mine.md")
        intent.write_text(json.dumps(data, indent=2))
        (self.roles() / "mine.md").write_text("---\nname: mine\ndescription: Local role\n---\nLocal body\n")
        self.sync_apply()
        self.assertTrue((self.roles() / "mine.md").is_file())
        self.assertTrue((self.native() / "mine.md").is_file())
        self.assertIn("Local body", (self.native() / "mine.md").read_text())
        self.assert_roles_current()

    def test_switch_recovery_keeps_native_limits(self):
        from test_ai_sync_recovery import WRAPPER
        from test_ai_bootstrap import snapshot
        for timing in ("before", "after"):
            with self.subTest(timing=timing):
                self.proj = self.tmp / timing
                self.proj.mkdir()
                self.install(self.legacy_bundle() if timing == "before" else self.tmp / "legacy")
                digest = self.plan()["plan_sha256"]
                proc = subprocess.run([sys.executable, "-B", "-c", WRAPPER,
                    str(ROOT / "scripts/ai-sync.py"), str(self.proj), str(ROOT),
                    digest, ".claude/agents", timing, "fail"], capture_output=True, timeout=60)
                self.assertIn(b"FAULT_POINT", proc.stdout)
                self.assertNotEqual(proc.returncode, 0)
                for name, profile in NATIVE.items():
                    entry = self.native() / (name + ".md")
                    if timing == "before":
                        self.assertEqual(entry.read_bytes(), LEGACY[name])
                    else:
                        self.assertEqual(tool_list(parse(entry)[0]["tools"]), profile["tools"])
                self.ok(run("ai-sync.py", "recover", self.proj))
                self.assert_roles_current()
                prior = snapshot(self.proj)
                self.ok(run("ai-sync.py", "recover", self.proj))
                self.assertEqual(snapshot(self.proj), prior)

    def test_unregistered_role_is_never_hidden(self):
        from test_ai_bootstrap import snapshot
        self.install(self.legacy_bundle())
        extra = self.roles() / "extra.md"
        extra.write_text("local-only")
        before = snapshot(self.proj)
        plan = run("ai-sync.py", "plan", self.proj, "--bundle", str(ROOT))
        self.assertTrue(plan.returncode or not json.loads(plan.stdout)["applicable"])
        self.assertEqual(before, snapshot(self.proj))
        self.assertEqual((self.native() / extra.name).read_text(), "local-only")

    def test_native_header_cannot_be_smuggled_into_a_shared_role(self):
        self.install(ROOT)
        role = self.roles() / "code-reviewer.md"
        native = self.native() / role.name
        original = native.read_bytes()
        role.write_bytes(original.replace(b"Read, Grep", b"Read, Edit, Grep"))
        self.assertNotEqual(run("ai-bootstrap.py", "build", self.proj).returncode, 0)
        self.assertNotEqual(run("ai-sync.py", "plan", self.proj, "--bundle", str(ROOT)).returncode, 0)
        self.assertEqual(native.read_bytes(), original)

    def test_explicit_migration_keeps_local_agents(self):
        import test_ai_migrate
        legacy = test_ai_migrate.AiMigrationContract()
        legacy.setUp()
        self.addCleanup(legacy.doCleanups)
        self.proj = legacy.root
        self.ok(run("ai-migrate.py", "apply", self.proj, "--bundle", str(ROOT),
                    "--types", "coding", "--adapters", "claude,codex,kimi",
                    "--project-id", str(uuid.uuid4())))
        self.ok(run("ai-migrate.py", "check", self.proj))
        self.assert_roles_current()
        self.assertEqual((self.native() / "private.md").read_bytes(), b"# Private role\n")

    def test_native_override_without_tools_is_preserved(self):
        self.install(self.legacy_bundle())
        source = self.roles() / "debugger.md"
        local = b"---\r\nname: debugger\r\ndescription: My role\r\nmodel: opus\r\n---\r\nKeep this.\r\n"
        source.write_bytes(local)
        intent = self.proj / ".AI/canon/canon.intent.yaml"
        data = json.loads(intent.read_text())
        data["overrides"].append("agents/debugger.md")
        intent.write_text(json.dumps(data))
        self.sync_apply()
        self.assertEqual(source.read_bytes(), local)
        self.assertEqual((self.native() / source.name).read_bytes(), local)
        self.ok(run("ai-bootstrap.py", "check", self.proj))

    def test_interrupted_role_replace_recovers(self):
        # A process killed before rename does not execute Python finally blocks.
        inject = """
import os, sys, runpy
main = runpy.run_path(sys.argv[1])['main']
original = os.replace
def stop(src, dst):
    if str(dst).endswith(sys.argv[2]):
        os._exit(79)
    return original(src, dst)
os.replace = stop
sys.exit(main(sys.argv[3:]))
"""
        for phase in ("apply", "build", "sync", "migration"):
            with self.subTest(phase=phase):
                self.proj = self.tmp / ("case-" + phase)
                self.proj.mkdir()
                script, verb = "ai-bootstrap.py", "apply"
                extra = ["--bundle", str(ROOT), "--types", "coding", "--project-id", str(uuid.uuid4())]
                target = "/.AI/claude-roles/debugger.md"
                if phase == "build":
                    self.install(ROOT)
                    with (self.roles() / "debugger.md").open("a") as out:
                        out.write("\nLocal change.\n")
                    verb, extra = "build", []
                elif phase == "sync":
                    self.install(self.legacy_bundle())
                    script = "ai-sync.py"
                    target = "/.AI/roles/debugger.md"
                    extra = ["--bundle", str(ROOT), "--expect-plan", self.plan()["plan_sha256"]]
                elif phase == "migration":
                    import test_ai_migrate
                    legacy = test_ai_migrate.AiMigrationContract()
                    legacy.setUp()
                    self.addCleanup(legacy.doCleanups)
                    self.proj, script = legacy.root, "ai-migrate.py"
                proc = subprocess.run([sys.executable, "-B", "-c", inject, str(ROOT / "scripts" / script),
                                       target, verb, "--root", str(self.proj), *extra],
                                      capture_output=True, timeout=60)
                self.assertEqual(proc.returncode, 79, proc.stderr)
                # A local role arriving during downtime must stop replay before
                # any write. Resolve the collision only in this test fixture.
                from test_ai_bootstrap import snapshot
                for folder in (self.roles(), self.proj / ".AI/claude-roles"):
                    with self.subTest(extra=folder.name):
                        extra_role = folder / "extra.md"
                        extra_role.write_bytes(b"Unregistered local role")
                        before = snapshot(self.proj)
                        refusal = run(script, "recover", self.proj)
                        self.assertNotEqual(refusal.returncode, 0)
                        self.assertEqual(before, snapshot(self.proj))
                        extra_role.rename(self.tmp / (phase + "-" + folder.name + ".saved"))
                self.ok(run(script, "recover", self.proj))
                self.ok(run(script, "check", self.proj))
                self.assert_roles_current()
                for path in self.roles().glob("*.md"):
                    if path.stem not in NATIVE:
                        self.assertEqual((self.native() / path.name).read_bytes(), path.read_bytes())

    def _override_case(self, first, second):
        self.install(self.legacy_bundle())
        intent = self.proj / ".AI/canon/canon.intent.yaml"
        data = json.loads(intent.read_text(encoding="utf-8"))
        data.setdefault("overrides", []).append("agents/debugger.md")
        intent.write_text(json.dumps(data, indent=2), encoding="utf-8")
        head = {"name": "name: debugger\n", "description": "description: Local synthetic debugger\n"}
        def make(body):
            return ("---\n" + head[first] + head[second] + "---\n" + body).encode("utf-8")
        src, view = self.roles() / "debugger.md", self.native() / "debugger.md"
        src.write_bytes(make("Local body one.\n"))
        self.sync_apply()
        self.assertEqual(self.plan()["status"], "up-to-date")
        for expected in (make("Local body one.\n"), make("Local body two.\n")):
            if expected != src.read_bytes():
                src.write_bytes(expected)
                self.ok(run("ai-bootstrap.py", "build", self.proj))
            for _ in range(2):
                self.ok(run("ai-bootstrap.py", "check", self.proj))
                self.ok(run("ai-bootstrap.py", "build", self.proj))
                self.assertEqual(src.read_bytes(), expected)
                self.assertEqual(view.read_bytes(), expected)
        text = view.read_text(encoding="utf-8")
        self.assertNotIn("tools:", text)
        self.assertNotIn("model:", text)
        self.assertIn("tools", (self.native() / "code-reviewer.md").read_text(encoding="utf-8"))
        self.assertNotIn("tools:", (self.roles() / "code-reviewer.md").read_text(encoding="utf-8"))

    def test_override_name_description_order_is_preserved_byte_for_byte(self):
        self._override_case("name", "description")

    def test_override_description_name_order_is_preserved_byte_for_byte(self):
        self._override_case("description", "name")

    def test_migration_preserves_local_two_field_role(self):
        import test_ai_migrate
        legacy = test_ai_migrate.AiMigrationContract()
        legacy.setUp()
        self.addCleanup(legacy.doCleanups)
        self.proj = legacy.root
        data = b"---\nname: debugger\ndescription: Local role\n---\nOnly diagnose.\n"
        (self.native() / "debugger.md").write_bytes(data)
        self.ok(run("ai-migrate.py", "apply", self.proj, "--bundle", str(ROOT),
                    "--types", "coding", "--project-id", str(uuid.uuid4())))
        self.ok(run("ai-migrate.py", "check", self.proj))
        self.assertEqual((self.native() / "debugger.md").read_bytes(), data)
        self.assertEqual((self.roles() / "debugger.md").read_bytes(), data)

    def test_both_overrides_after_adoption(self):
        self.install(ROOT)
        intent = self.proj / ".AI/canon/canon.intent.yaml"
        data = json.loads(intent.read_text())
        data["overrides"] = ["agents/" + name + ".md" for name in NATIVE]
        intent.write_text(json.dumps(data))
        expected = {}
        for name in NATIVE:
            p = self.roles() / (name + ".md")
            expected[name] = p.read_bytes() + b"\nLocal body.\n"
            p.write_bytes(expected[name])
        self.sync_apply()
        for name in NATIVE:
            self.assertEqual((self.native() / (name + ".md")).read_bytes(), expected[name])
        self.ok(run("ai-bootstrap.py", "check", self.proj))
        self.assertEqual(self.plan()["status"], "up-to-date")

    def test_unexpected_link_target_refused(self):
        self.install(self.legacy_bundle())
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (elsewhere / "keep.md").write_text("precious\n")
        self.force_legacy_link(str(elsewhere))
        before = {p.name: p.read_bytes() for p in self.roles().iterdir()}
        plan = run("ai-sync.py", "plan", self.proj, "--bundle", str(ROOT))
        refused = plan.returncode != 0
        if not refused:
            data = json.loads(plan.stdout)
            refused = data.get("applicable") is not True
            if not refused:
                apply = run("ai-sync.py", "apply", self.proj, "--bundle", str(ROOT),
                            "--expect-plan", data["plan_sha256"])
                self.assertNotEqual(apply.returncode, 0, apply.stdout)
        self.assertTrue(self.native().is_symlink())
        self.assertEqual(os.readlink(self.native()), str(elsewhere))
        self.assertEqual([p.name for p in elsewhere.iterdir()], ["keep.md"])
        self.assertEqual((elsewhere / "keep.md").read_text(), "precious\n")
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.roles().iterdir()})


if __name__ == "__main__":
    unittest.main()
