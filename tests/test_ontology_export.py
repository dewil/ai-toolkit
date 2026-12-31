"""Black-box contract tests; synthetic documents only, Python stdlib only.

Install in tests/ to use ../scripts/ontology-export.py. While staged in /tmp:
ONTOLOGY_EXPORT_SCRIPT=/absolute/path/scripts/ontology-export.py python3 /tmp/test_ontology_export.py
The blank-page probe reads renderer arguments. Python networking is disabled in CLI children;
this guard does not prove that native renderer subprocesses cannot use a network.
"""

import hashlib
import json
import os
import runpy
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib


SCRIPT = Path(os.environ.get(
    "ONTOLOGY_EXPORT_SCRIPT",
    str(Path(__file__).resolve().parent.parent / "scripts" / "ontology-export.py"),
)).resolve()


class OntologyExportContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ontology-contract-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.out = self.root / "bundle"
        self.guard = self.root / "guard"
        self.guard.mkdir()
        self.network_log = self.root / "network-attempts"
        (self.guard / "sitecustomize.py").write_text(
            "import os, socket\n"
            "def deny(*args, **kwargs):\n"
            "    with open(os.environ['ONTOLOGY_TEST_NETWORK_LOG'], 'a') as f:\n"
            "        f.write('attempt\\n')\n"
            "    raise RuntimeError('network disabled by synthetic contract tests')\n"
            "socket.socket.connect = deny\n"
            "socket.socket.connect_ex = deny\n"
            "socket.socket.sendto = deny\n"
            "socket.create_connection = deny\n",
            encoding="utf-8",
        )
        self.env = {
            "PATH": os.defpath,
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root),
            "LANG": "C.UTF-8",
            "PYTHONPATH": str(self.guard),
            "PYTHONDONTWRITEBYTECODE": "1",
            "ONTOLOGY_TEST_NETWORK_LOG": str(self.network_log),
        }
        Path(self.env["HOME"]).mkdir()

    def cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            cwd=self.root, env=self.env, text=True, capture_output=True,
            timeout=60, check=False,
        )
        self.assertFalse(self.network_log.exists(), "CLI attempted Python networking")
        diagnostic = f"exit={result.returncode}\nstdout={result.stdout}\nstderr={result.stderr}"
        if ok:
            self.assertEqual(result.returncode, 0, diagnostic)
        else:
            self.assertNotEqual(result.returncode, 0, diagnostic)
        return result

    def document(self, name="first.md", body="# First\n\nSynthetic body.\n"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def build(self, target=None):
        args = ["build", "--source", self.source, "--out", self.out]
        if target is not None:
            args += ["--target", target]
        self.cli(*args)
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))

    def plan(self, ok=True):
        return self.cli("plan", "--bundle", self.out, "--target", "telegram", ok=ok)

    def manifest_files(self, manifest):
        paths = []
        self.assertIsInstance(manifest["sections"], list)
        self.assertTrue(manifest["sections"])
        for section in manifest["sections"]:
            self.assertIsInstance(section["id"], str)
            self.assertIsInstance(section["title"], str)
            self.assertIsInstance(section["text"], str)
            self.assertTrue(section["text"].strip())
            self.assertIsInstance(section["files"], list)
            self.assertTrue(section["files"], "each exported section needs a managed artifact")
            for entry in section["files"]:
                name = Path(entry["name"])
                self.assertFalse(name.is_absolute())
                self.assertNotIn("..", name.parts)
                path = self.out / name
                self.assertTrue(path.is_file(), str(path))
                self.assertTrue(path.resolve().is_relative_to(self.out.resolve()))
                self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
                paths.append(path)
        return paths

    @staticmethod
    def snapshot(root):
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}

    def test_default_build_uses_relative_markdown_ids_and_h1_titles(self):
        self.document("alpha/board.md", "# Alpha title\n\nAlpha synthetic body.\n")
        self.document("beta/board.md", "# Beta title\n\nBeta synthetic body.\n")
        self.document("доска.md", "# Русский заголовок\n\nСинтетический текст.\n")
        before = self.snapshot(self.source)
        manifest = self.build()
        sections = {s["id"]: s for s in manifest["sections"]}
        self.assertEqual(set(sections), {"alpha/board.md", "beta/board.md", "доска.md"})
        self.assertEqual(sections["alpha/board.md"]["title"], "Alpha title")
        self.assertEqual(sections["beta/board.md"]["title"], "Beta title")
        self.assertEqual(sections["доска.md"]["title"], "Русский заголовок")
        self.manifest_files(manifest)
        self.assertEqual(before, self.snapshot(self.source))

    def test_explicit_target_builds_have_hash_verified_artifacts(self):
        self.document()
        for target in ("asana", "telegram"):
            with self.subTest(target=target):
                self.out = self.root / ("bundle-" + target)
                self.manifest_files(self.build(target))

    def native_browser_unavailable(self):
        # Probe a blank page separately from the input. A PDF failure on a
        # capable host must never turn into a skip.
        browser = runpy.run_path(str(SCRIPT))["Browser"]
        with patch.object(subprocess, "Popen") as start:
            browser()
        args = start.call_args.args[0]
        chrome = args.index("/opt/google/chrome/chrome")
        probe = args[:args.index("/bin/sh")] + args[chrome:-1] + ["--dump-dom", "about:blank"]
        try:
            result = subprocess.run(probe, capture_output=True, timeout=30, env=self.env)
        except FileNotFoundError:
            reason = "bwrap unavailable"
        else:
            if result.returncode == 0:
                self.assertIn(b"<html", result.stdout)
                return None
            reason = result.stderr.decode(errors="replace")[-1400:]
            self.assertRegex(reason, r"(?i)no usable sandbox|operation not permitted|permission denied|no such file or directory|failed to move to new namespace|creating new namespace failed")
        return reason.strip()

    def test_pdf_build_or_fail_closed_on_restricted_host(self):
        reason = self.native_browser_unavailable()
        self.document()
        if not reason:
            self.manifest_files(self.build("pdf"))
            return
        self.cli("build", "--source", self.source, "--out", self.out, "--target", "pdf", ok=False)
        self.assertFalse(self.out.exists())
        print("PDF native renderer unavailable, verified safe refusal:", reason, file=sys.stderr)

    def test_default_target_matches_explicit_asana_semantics(self):
        self.document()
        implicit = self.build()
        self.out = self.root / "explicit"
        explicit = self.build("asana")
        for key in ("id", "title", "text"):
            self.assertEqual([s[key] for s in implicit["sections"]],
                             [s[key] for s in explicit["sections"]])
        self.assertEqual(
            [Path(f["name"]).suffix for s in implicit["sections"] for f in s["files"]],
            [Path(f["name"]).suffix for s in explicit["sections"] for f in s["files"]],
        )

    def test_structural_links_keep_labels_and_literal_code(self):
        self.document(body=(
            "# Links\n\n"
            "Visible [[Hidden target|Visible label]] and [[Plain target]].\n\n"
            "## Detail\n\n- **Strong item** and [Web label](https://example.invalid/ref).\n\n"
            "Literal `[[Code target|Code label]]`.\n\n"
            "```text\n[[Fence target|Fence label]]\n```\n"
        ))
        text = self.build()["sections"][0]["text"]
        for label in ("Visible label", "Plain target", "Detail", "Strong item", "Web label"):
            self.assertIn(label, text)
        self.assertNotIn("[[Hidden target|Visible label]]", text)
        self.assertNotIn("[[Plain target]]", text)
        self.assertIn("[[Code target|Code label]]", text)
        self.assertIn("[[Fence target|Fence label]]", text)

    def test_empty_source_is_rejected(self):
        self.cli("build", "--source", self.source, "--out", self.out, ok=False)
        self.assertFalse((self.out / "manifest.json").exists())

    def test_empty_section_body_is_rejected(self):
        for index, content in enumerate(("", "   \n", "# Only heading\n\n")):
            with self.subTest(content=repr(content)):
                self.document(body=content)
                out = self.root / f"empty-{index}"
                self.cli("build", "--source", self.source, "--out", out, ok=False)
                self.assertFalse((out / "manifest.json").exists())

    def test_output_inside_source_is_rejected_without_changing_source(self):
        self.document()
        before = self.snapshot(self.source)
        self.cli("build", "--source", self.source, "--out", self.source / "export", ok=False)
        self.assertEqual(before, self.snapshot(self.source))

    def test_symlink_to_external_markdown_is_rejected(self):
        self.document()
        outside = self.root / "outside.md"
        outside.write_text("# Outside\n\nMust not be exported.\n", encoding="utf-8")
        (self.source / "escape.md").symlink_to(outside)
        self.cli("build", "--source", self.source, "--out", self.out, ok=False)
        self.assertFalse((self.out / "manifest.json").exists())

    def test_symlink_to_external_directory_is_rejected(self):
        self.document()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "escape.md").write_text("# Escape\n\nOutside body.\n", encoding="utf-8")
        (self.source / "escape").symlink_to(outside, target_is_directory=True)
        self.cli("build", "--source", self.source, "--out", self.out, ok=False)
        self.assertFalse((self.out / "manifest.json").exists())

    def test_existing_output_is_not_overwritten(self):
        self.document()
        self.out.mkdir()
        sentinel = self.out / "keep.txt"
        sentinel.write_bytes(b"do not overwrite")
        self.cli("build", "--source", self.source, "--out", self.out, ok=False)
        self.assertEqual(sentinel.read_bytes(), b"do not overwrite")

    def test_plan_emits_repeatable_json_without_network_or_bundle_changes(self):
        self.document(body="# Planned\n\nSynthetic planned payload.\n")
        self.build("telegram")
        before = self.snapshot(self.out)
        first = json.loads(self.plan().stdout)
        second = json.loads(self.plan().stdout)
        self.assertRegex(first["digest"], r"^[0-9a-f]{64}$")
        self.assertIsInstance(first["messages"], list)
        self.assertTrue(first["messages"])
        self.assertIn("Synthetic planned payload", json.dumps(first["messages"], ensure_ascii=False))
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual(first["messages"], second["messages"])
        self.assertEqual(before, self.snapshot(self.out))

    def test_each_managed_artifact_change_or_removal_blocks_plan(self):
        self.document()
        self.document("nested/second.md", "# Second\n\nSecond synthetic body.\n")
        paths = set(self.manifest_files(self.build("telegram")))
        for path in sorted(paths):
            original = path.read_bytes()
            with self.subTest(path=path.name, mutation="changed"):
                path.write_bytes(original + b"\nTAMPERED\n")
                self.plan(ok=False)
                path.write_bytes(original)
            with self.subTest(path=path.name, mutation="removed"):
                path.unlink()
                self.plan(ok=False)
                path.write_bytes(original)
        self.plan()

    def test_manifest_semantic_change_without_integrity_update_blocks_plan(self):
        self.document()
        self.build("telegram")
        path = self.out / "manifest.json"
        original = path.read_bytes()
        for field in ("id", "title", "text"):
            with self.subTest(field=field):
                tampered = json.loads(original)
                tampered["sections"][0][field] += " TAMPERED"
                path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
                self.plan(ok=False)
                path.write_bytes(original)
        self.plan()

    def test_manifest_raw_bytes_change_blocks_plan(self):
        self.document()
        self.build("telegram")
        path = self.out / "manifest.json"
        path.write_bytes(path.read_bytes() + b"\n ")
        self.plan(ok=False)

    def test_manifest_hash_change_blocks_plan(self):
        self.document()
        manifest = self.build("telegram")
        manifest["sections"][0]["files"][0]["sha256"] = "0" * 64
        (self.out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.plan(ok=False)


    def test_asana_no_service_files(self):
        self.document()
        self.build()
        task, = json.loads(self.cli("plan", "--bundle", self.out, "--target", "asana").stdout)["tasks"]
        self.assertEqual(task["files"], [])
        self.assertIn("Synthetic body", task["text"])

    def test_pages_and_scoped_images(self):
        export = runpy.run_path(str(SCRIPT))
        doc = self.document(body="# Short\n\nFirst body\n\n```mermaid\nflowchart TD\nA-->B\n```\n")
        for count in (1, 2):
            if count == 2:
                self.document("next.md", "# Second\n\nAnother body\n")
            folder = self.root / str(count)
            folder.mkdir()
            rows = export["sources"](self.source)
            with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]), \
                    patch.object(export["Browser"], "__init__", return_value=None), \
                    patch.object(export["Browser"], "__exit__", return_value=None), \
                    patch.object(export["Browser"], "start"), \
                    patch.object(export["Browser"], "image", return_value=(b"fixture", 200)), \
                    patch.object(export["Browser"], "pdf", return_value=b"pdf") as pdf:
                artifact = export["render"](folder, rows, "pdf", doc)
            body = pdf.call_args.args[0]
            self.assertIn('style="width: 270.0px"', body)
            self.assertIn('img{max-width:100%', body)
            self.assertIn('text-align:center', body)
            self.assertEqual("<nav>" in body, count > 1)
            self.assertNotIn("nav{break-after:page}", body)
            self.assertNotIn("}article{break-before:page}", body.replace("\n", ""))
            if count > 1:
                for anchor in __import__("re").findall(r'href="#([^"]+)"', body):
                    self.assertIn('id="' + anchor + '"', body)
                self.assertEqual(body.count('href="#'), 2)
            data = dict(sections=rows, pdf=artifact)
            tasks = export["plan"](data, "asana")["tasks"]
            self.assertEqual(tasks[0]["files"], [rows[0]["files"][0]])
            if count > 1:
                self.assertEqual(tasks[1]["files"], [])
            self.assertEqual(export["plan"](data, "telegram")["messages"][0]["file"], "ontology.pdf")

    def test_check_pinned_digest_and_plan(self):
        self.document(body="# Example\n\n| A | B |\n|---|---|\n| value | example |\n")
        bundle = self.build()
        self.assertIn("A — value", bundle['sections'][0]['text'])
        manifest = self.out / "manifest.json"
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        args = ["check", "--bundle", self.out]
        self.assertEqual(json.loads(self.cli(*args).stdout)["digest"], digest)
        self.cli(*args, "--expect", digest)
        self.cli(*args, "--expect", "0"*64, ok=False)
        plan = json.loads(self.cli("plan", "--bundle", self.out, "--target", "asana").stdout)
        self.assertEqual(plan["digest"], digest)
        self.assertNotEqual(plan["preview_digest"], digest)
        bundle["sections"][0]["title"] = "Other"
        manifest.write_text(json.dumps(bundle, sort_keys=True, ensure_ascii=False, separators=(",",":")))
        (self.out / "manifest.sha256").write_text(hashlib.sha256(manifest.read_bytes()).hexdigest()+"\n")
        self.cli(*args, "--expect", digest, ok=False)

    def test_single_section(self):
        self.document("a.md")
        self.document("b.md")
        self.cli("build", "--source", self.source, "--out", self.out, "--section", "b.md")
        self.assertEqual([x["id"] for x in json.loads((self.out/"manifest.json").read_text())["sections"]], ["b.md"])

    def test_unsupported_inclusion_and_renderer(self):
        for text in ["![[another]]","![hidden](secret.png)","```plantuml\n@startuml\n@enduml\n```"]:
            self.document(body="# Note\n\n"+text)
            r=self.cli("build","--source",self.source,"--out",self.out,ok=False)
            if "plantuml" in text:
                self.assertIn("PlantUML",r.stderr)
                self.assertNotIn("--mermaid-js",r.stderr)
            self.assertFalse(self.out.exists())

    def test_export_uses_white_canvas_for_pdf_and_asana(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            code = runpy.run_path(str(SCRIPT))
            render = code["render"]
            browser_cls = code["Browser"]
            for target, background, profile in [
                ("pdf", "#fff", "base"), ("asana", "#fff", "base"),
                ("telegram", "#1e1e1e", "redux-dark-color"),
            ]:
                with self.subTest(target=target), patch.object(subprocess, "Popen"):
                    browser = browser_cls()
                    (self.root / target).mkdir()
                    library = self.root / "library.js"
                    library.write_text("/* local test library */", encoding="utf-8")
                    code_globals = render.__globals__
                    with patch.dict(code_globals, {"JS_SHA": hashlib.sha256(library.read_bytes()).hexdigest()}), \
                         patch.object(browser, "js") as js, \
                         patch.object(browser, "call", return_value={"targetId": "tab", "sessionId": "sess"}), \
                         patch.object(browser, "image", return_value=(b"fixture", 200)), \
                         patch.object(browser, "pdf", return_value=b"fixture"), \
                         patch.object(browser_cls, "__exit__"):
                        with patch.dict(code_globals, {"Browser": lambda: browser}):
                            render(self.root / target, [
                                {"id": "sample.md", "title": "Sample", "files": [],
                                 "chunks": [("mermaid", "flowchart TD\nA-->B")]}
                            ], target, library)
                    expressions = [call.args[0] for call in js.call_args_list]
                    self.assertTrue(any(f"background:{background};" in js for js in expressions))
                    config, = [js for js in expressions if js.startswith("mermaid.initialize(")]
                    self.assertIn(f'"theme": "{profile}"', config)

    def png_corner(self, image):
        """First pixel of Chrome's RGB(A) PNG. All PNG filters leave it unchanged."""
        data = image.read_bytes()
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        offset = 8
        idat = []
        while offset < len(data):
            size, kind = struct.unpack_from(">I4s", data, offset)
            chunk = data[offset + 8:offset + 8 + size]
            if kind == b"IHDR":
                self.assertEqual(chunk[8], 8)
                self.assertIn(chunk[9], (2, 6))
                self.assertEqual(chunk[12], 0)
            elif kind == b"IDAT":
                idat.append(chunk)
            offset += size + 12
        return zlib.decompress(b"".join(idat))[1:4]

    @unittest.skipUnless(os.environ.get("ONTOLOGY_MERMAID_JS"),"local Mermaid library not configured")
    def test_native_diagram_and_pdf(self):
        reason = self.native_browser_unavailable()
        if reason:
            self.skipTest(f"isolated Chrome unavailable: {reason}")
        self.document(body=(
            "# Коллекция\n\n~~~mermaid\n"
            "%%{init: {'theme':'dark'}}%%\n"
            "flowchart TD\na[Коллекция] -->|содержит| b[Экземпляр]:::main\n"
            "classDef main fill:black,color:white\n~~~\n"
        ))
        for target in ("pdf", "asana"):
            with self.subTest(target=target):
                self.out = self.root / f"native-{target}"
                self.cli("build", "--source", self.source, "--out", self.out, "--target", target,
                         "--mermaid-js", os.environ["ONTOLOGY_MERMAID_JS"])
                manifest = json.loads((self.out / "manifest.json").read_bytes())
                img, = self.out.glob("*.png")
                self.assertEqual(self.png_corner(img), b"\xff\xff\xff")
                self.assertIn(img.name, manifest["sections"][0]["text"])
                if target == "pdf":
                    self.assertTrue((self.out / manifest["pdf"]["name"]).read_bytes().startswith(b"%PDF-"))
                    self.assertEqual(len(json.loads(self.plan().stdout)["messages"]), 1)
                    self.cli("plan", "--bundle", self.out, "--target", "pdf")
                img.write_bytes(b"corrupt")
                self.cli("check", "--bundle", self.out, ok=False)



if __name__ == "__main__":
    unittest.main()
