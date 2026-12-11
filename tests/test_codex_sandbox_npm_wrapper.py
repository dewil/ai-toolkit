"""Synthetic tests for the npm-installed sh wrapper branch of codex-sandbox.

Dry-run only: no real bwrap, npm, home, network, sockets or model calls.
"""
import json
import os
import platform
import shlex
import shutil
import types
import unittest
from pathlib import Path

from test_codex_sandbox import SandboxFixture

ARCH = {"x86_64": "x64", "amd64": "x64",
        "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
INERT = "inert synthetic fixture\n"
ARGS = ("synthetic-arg", "--flag=two words")
WRITABLE = ("bind", "bind-try")


def real(path):
    return Path(os.path.realpath(path))


def under(path, ancestor):
    return path == ancestor or ancestor in path.parents


def wrapper_text(prefix, home="$HOME", final_lf=True):
    text = '#!/bin/sh\nexec "%s/%s/bin/codex" "$@"' % (home, prefix)
    return text + ("\n" if final_lf else "")


class NpmWrapperTests(SandboxFixture):
    def setUp(self):
        super().setUp()
        target = Path("/usr/bin/node")
        if not (target.exists() and str(real(target)).startswith("/usr/")):
            target = Path("/usr/bin/true")
        (self.bin / "node").symlink_to(target)
        self.wrapper_path = self.base / "shell launcher" / "codex"
        self.wrapper_path.parent.mkdir()
        (self.bin / "codex").rename(self.wrapper_path)
        self.env["PATH"] = str(self.wrapper_path.parent) + os.pathsep + self.env["PATH"]

    # ---- fixture builders (inert files only) ----
    def put(self, path, text=INERT, mode=0o644):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(mode)
        return path

    def layout(self, prefix=".npm-global", native=True, nested=False):
        pre = self.home.joinpath(*prefix.split("/"))
        mods = pre / "lib" / "node_modules"
        pkg = mods / "@openai" / "codex"
        entry = self.put(pkg / "bin" / "codex.js", "#!/usr/bin/env node\n", 0o755)
        self.put(pkg / "package.json",
                 json.dumps({"name": "@openai/codex", "version": "0.0.0-synthetic"}))
        nat = None
        if native:
            if ARCH is None:
                self.skipTest("unsupported architecture for native fixture")
            holder = pkg / "node_modules" / "@openai" if nested else mods / "@openai"
            nat = holder / ("codex-linux-" + ARCH)
            self.put(nat / "package.json", json.dumps(
                {"name": "@openai/codex", "version": "0.0.0-synthetic-linux-" + ARCH}))
            self.put(nat / "inert.txt")
        others = []
        for rel in ("neighbor", "@openai/unrelated"):
            d = mods.joinpath(*rel.split("/"))
            self.put(d / "package.json", json.dumps({"name": rel, "version": "0.0.0"}))
            self.put(d / "index.js")
            others.append(d)
        others.append(self.put(pre / "bin" / "other-tool", "#!/bin/sh\n", 0o755))
        shim = pre / "bin" / "codex"
        shim.symlink_to(os.path.relpath(entry, shim.parent))
        return types.SimpleNamespace(pre=pre, pkg=pkg, entry=entry, native=nat,
                                     shim=shim, others=others)

    def install(self, text):
        wrapper = self.wrapper_path
        if wrapper.is_symlink() or wrapper.exists():
            wrapper.unlink()
        wrapper.write_bytes(text.encode())
        wrapper.chmod(0o755)
        return wrapper

    # ---- mount analysis ----
    def binds(self, tokens):
        return [(o.lstrip("-"), real(s), Path(d))
                for o, s, d in self.mounts(tokens) if "bind" in o]

    def check_mounts(self, tokens, lay, mode, target):
        binds = self.binds(tokens)
        home = real(self.home)
        pkg = real(lay.pkg)
        needed = [pkg] + ([real(lay.native)] if lay.native else [])
        others = [real(p) for p in lay.others]
        # wrapper, codex package and selected native package are reachable read-only
        self.assertTrue(any(under(real(self.wrapper_path), s) for _, s, _ in binds))
        for p in needed:
            self.assertTrue(any(n.startswith("ro-bind") and under(p, s)
                                for n, s, _ in binds), p)
        pre = real(lay.pre)
        broad = [pre, pre / "bin", pre / "lib", pre / "lib" / "node_modules",
                 pre / "lib" / "node_modules" / "@openai"]
        for n, s, d in binds:
            # no strict ancestor of the package (HOME, prefix, lib, node_modules...)
            self.assertFalse(s != pkg and under(pkg, s), (n, s))
            for p in others:  # nothing touching unrelated packages/tools
                self.assertFalse(under(p, s) or under(s, p), (n, s))
            if n in WRITABLE:  # extra mounts are never writable
                for p in needed:
                    self.assertFalse(under(p, s) or under(s, p), ("writable", s))
            for p in broad + others:  # destination side, HOME-relative suffix
                rel = p.relative_to(home).parts
                self.assertNotEqual(d.parts[-len(rel):], rel, (n, s, d))
        for p in needed:  # destinations keep HOME-relative topology
            rel = p.relative_to(home).parts
            for n, s, d in binds:
                if s == p:
                    self.assertEqual(d.parts[-len(rel):], rel)
        # access policy of the mode is unchanged
        tgt = real(target if target else self.root)
        covers = [n for n, s, _ in binds if under(tgt, s)]
        if mode == "audit":
            self.assertTrue(any(n.startswith("ro-bind") for n in covers))
            self.assertFalse(any(n in WRITABLE for n in covers))
        else:
            self.assertTrue(any(n in WRITABLE for n in covers))

    def assert_untouched(self, wrapper, text):
        self.assertEqual(wrapper.read_bytes(), text.encode())
        self.assertTrue(os.access(wrapper, os.X_OK))

    # ---- tests ----
    def vpn_layout(self):
        lay = self.layout()
        real_shim = lay.shim.with_name("codex.real")
        lay.shim.rename(real_shim)
        text = (
            "#!/usr/bin/env bash\n# vpn-egress-wrapper v2\n"
            f"_BACKEND='{real_shim}'\n_ORIG_PATH='{lay.entry}'\n"
            'HTTP_PROXY="http://127.0.0.1:1081"\nHTTPS_PROXY="http://127.0.0.1:1081"\n'
            'exit 96 # fixture body must never run\nexec "$_BACKEND" "$@"\n'
        )
        self.put(lay.shim, text, 0o755)
        self.install(wrapper_text(".npm-global"))
        return lay, real_shim

    def test_vpn_wrapper_mounts_only_validated_backend(self):
        lay, real_shim = self.vpn_layout()
        target, _ = self.worktree()
        self.env.update(HTTP_PROXY="http://192.0.2.1:9", all_proxy="socks5h://192.0.2.2:9",
                        no_proxy="*")
        for mode, root in (("audit", None), ("implement", target)):
            with self.subTest(mode=mode):
                tokens, _ = self.dry_command(mode=mode, target=root, args=ARGS)
                self.assert_sequence(tokens, "--symlink", str(lay.entry), str(real_shim))
                self.assert_sequence(tokens, "--", str(real_shim), "exec", "-C", str(root or self.root), *ARGS)
                for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    self.assert_sequence(tokens, "--setenv", name, "http://127.0.0.1:1081")
                for name in ("NO_PROXY", "no_proxy"):
                    self.assert_sequence(tokens, "--setenv", name, "localhost,127.0.0.1,::1")
                self.assertNotIn("socks5h://192.0.2.2:9", tokens)
                self.assertNotIn("http://192.0.2.1:9", tokens)
                self.assertFalse(any(under(real(lay.shim), src) for _, src, _ in self.binds(tokens)))
                self.assertTrue(any(op=="ro-bind" and src==lay.pkg for op,src,_ in self.binds(tokens)))
                if lay.native:
                    self.assertTrue(any(op=="ro-bind" and src==lay.native for op,src,_ in self.binds(tokens)))
                self.assertFalse(any(under(lay.pkg, src) and src!=lay.pkg
                                     for _,src,_ in self.binds(tokens)))
                mount = "ro-bind" if mode == "audit" else "bind"
                self.assertIn((mount, root or self.root, root or self.root), self.binds(tokens))
        self.no_codex()

    def test_vpn_wrapper_rejects_bad_route_or_backend(self):
        lay, real_shim = self.vpn_layout()
        original = lay.shim.read_text()
        for value in (original.replace("v2", "v3"), original.replace(":1081", ":1082"),
                      original.replace(str(real_shim), str(lay.others[-1]))):
            with self.subTest(bad_wrapper=value):
                self.put(lay.shim, value, 0o755)
                self.rejected(dry=True, args=ARGS)
        self.put(lay.shim, original, 0o755)
        real_shim.unlink()
        self.rejected(dry=True, args=ARGS)
        real_shim.symlink_to(lay.others[-1])
        self.rejected(dry=True, args=ARGS)

    def test_exact_forms_mount_only_the_codex_package(self):
        wt, _ = self.worktree()
        forms = ((".npm-global", "$HOME", True, False, "# trusted launcher\n"),
                 (".npm-braced", "${HOME}", False, False, "\n"),
                 (".local/share/npm-global", "$HOME", True, False,
                  "# a\n\n# b # not continued\n"),
                 (".npm-nested", "$HOME", True, True, ""))
        for prefix, home, lf, nested, pre in forms:
            text = wrapper_text(prefix, home, lf).replace(
                "\nexec ", "\n" + pre + "exec ", 1)
            lay = self.layout(prefix, nested=nested)
            wrapper = self.install(text)
            for mode, target in (("audit", None), ("implement", wt)):
                with self.subTest(prefix=prefix, home=home, lf=lf,
                                  nested=nested, mode=mode):
                    tokens, _ = self.dry_command(mode=mode, target=target, args=ARGS)
                    self.assert_sequence(tokens, *ARGS)
                    self.check_mounts(tokens, lay, mode, target)
                    self.assert_untouched(wrapper, text)
        self.no_codex()

    def test_unrecognized_forms_get_no_npm_mount(self):
        wt, _ = self.worktree()
        base = wrapper_text(".npm-global")
        variants = {
            "bom": "\ufeff" + base,
            "crlf": base.replace("\n", "\r\n"),
            "comment-continued": base.replace("\nexec", "\n# note \\\nexec"),
            "comment-continued-spaces": base.replace("\nexec", "\n# note \\  \nexec"),
            "comment-indented": base.replace("\nexec", "\n # note\nexec"),
            "comment-nul": base.replace("\nexec", "\n# note\0\nexec"),
            "comment-cr": base.replace("\nexec", "\n# note\r\nexec"),
            "operator-between-comments": base.replace(
                "\nexec", "\n# a\ntrue\n# b\nexec"),
            "extra-command": base + "true\n",
            "trailing-words": base.replace('"$@"', '"$@" extra'),
            "unquoted": base.replace('"$HOME/.npm-global/bin/codex"',
                                     "$HOME/.npm-global/bin/codex"),
        }
        lay = self.layout(".npm-global")
        npm = [real(lay.pkg), real(lay.entry), real(lay.native)] + \
              [real(p) for p in lay.others]
        for name, text in variants.items():
            wrapper = self.install(text)
            for mode, target in (("audit", None), ("implement", wt)):
                with self.subTest(variant=name, mode=mode):
                    r = self.invoke(mode=mode, target=target, args=ARGS, dry=True)
                    self.assertIn(r.returncode, (0, 2))  # pre-existing branch decides
                    if r.returncode == 0:
                        for _, s, _ in self.binds(shlex.split(r.stdout)):
                            for p in npm:
                                self.assertFalse(under(p, s) or under(s, p), (name, s))
                    self.assert_untouched(wrapper, text)
        self.no_codex()

    def test_recognizable_wrapper_with_invalid_backend_is_refused(self):
        wt, _ = self.worktree()
        outside = self.base / "outside"
        self.put(outside / "codex.js", "#!/usr/bin/env node\n", 0o755)

        def relink(lay, target):
            lay.shim.unlink()
            lay.shim.symlink_to(str(target))

        def to_neighbor(lay):
            relink(lay, self.put(lay.others[0] / "bin" / "codex.js", mode=0o755))

        def wrong_name(lay):
            self.put(lay.pkg / "package.json", json.dumps({"name": "not-codex"}))

        def escape_home(lay):
            dest = self.base / "outside-prefix"
            shutil.move(str(lay.pre), str(dest))
            lay.pre.symlink_to(dest)

        cases = {
            "missing-shim": lambda l: l.shim.unlink(),
            "missing-entry": lambda l: l.entry.unlink(),
            "missing-package-json": lambda l: (l.pkg / "package.json").unlink(),
            "wrong-package-name": wrong_name,
            "shim-to-neighbor-package": to_neighbor,
            "shim-to-outside-file": lambda l: relink(l, outside / "codex.js"),
            "prefix-escapes-home": escape_home,
        }
        for i, (name, mutate) in enumerate(cases.items()):
            prefix = ".npm-case%d" % i
            lay = self.layout(prefix)
            mutate(lay)
            self.install(wrapper_text(prefix))
            for mode, target in (("audit", None), ("implement", wt)):
                with self.subTest(case=name, mode=mode):
                    r = self.invoke(mode=mode, target=target, args=ARGS, dry=True)
                    self.assertEqual(r.returncode, 2)
                    self.assertTrue((r.stderr + r.stdout).strip())  # diagnostic exists
                    self.assertNotIn(ARGS[0], r.stdout)  # no argv was produced
            self.no_codex()


if __name__ == "__main__":
    unittest.main()
