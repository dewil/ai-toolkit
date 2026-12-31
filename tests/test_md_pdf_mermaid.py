"""Offline Mermaid and page preview tests for the Markdown-to-PDF CLI."""

import base64
import contextlib
import importlib.util
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from toolkit_mermaid import mermaid_print_source, mermaid_profile

spec = importlib.util.spec_from_file_location("md_pdf", ROOT / "scripts/md-pdf.py")
pdf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pdf)

GRAPH = """flowchart TD
    A["Коллекция"] -->|содержит| B["Экземпляр"]:::main
    B -->|может иметь| C["Примечание"]:::extra"""
FENCED = "~~~mermaid\n" + GRAPH + "\n~~~\n"


def svg(width):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} 100">'
            '<text style="font-size:16px">Экземпляр</text></svg>').encode()


class Mermaid(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.source = self.work / "note.md"
        self.output = self.source.with_suffix(".pdf")

    def main(self, text, *args):
        self.source.write_text(text, encoding="utf-8")
        with patch.object(sys, "argv", ["md-pdf.py", str(self.source), *args]):
            with contextlib.redirect_stdout(io.StringIO()):
                return pdf.main()

    def test_parser_keeps_ordinary_code_and_renders_each_mermaid_fence(self):
        calls = []

        def render(text):
            calls.append(text)
            return "<img>"

        source = "<!--\n~~~mermaid\nflowchart TD\nHidden\n~~~\n-->\n" + FENCED + "~~~~text\n" + FENCED + "~~~~\n" + FENCED
        _, body = pdf.md_to_html(source, render_mermaid=render)
        self.assertEqual(calls, [GRAPH, GRAPH])
        self.assertEqual(body.count("<img>"), 2)
        self.assertIn("<pre><code>\n~~~mermaid", body)
        self.assertIn("<pre><code>", pdf.md_to_html(FENCED)[1])
        with self.assertRaisesRegex(RuntimeError, "незакрытый"):
            pdf.md_to_html("~~~mermaid\n" + GRAPH, render_mermaid=render)

    def test_print_source_drops_paint_and_keeps_classes_and_edges(self):
        config = "\n---\nconfig:\n  theme: dark\n---\n%%{init: {\n 'theme':'dark'\n}}%%\n"
        paint = "\nclassDef main fill:black;\nstyle B color:white\nlinkStyle 0 stroke:white\n"
        self.assertEqual(mermaid_print_source(config + GRAPH + paint), GRAPH)
        with self.assertRaisesRegex(RuntimeError, "отдельные строки"):
            mermaid_print_source(GRAPH + "\nstyle B fill:black; C --> D")
        with self.assertRaisesRegex(RuntimeError, "отдельные строки"):
            mermaid_print_source(GRAPH + ";style B fill:black")

    def test_installed_profile_has_priority(self):
        installed = self.work / ".AI/skills/project-ontology/mermaid-light.json"
        installed.parent.mkdir(parents=True)
        installed.touch()
        self.assertEqual(mermaid_profile(self.work, light=True), installed)
        self.assertEqual(mermaid_profile(ROOT, light=False),
                         ROOT / "skills/project-ontology/mermaid.json")

    def test_without_mermaid_does_not_look_up_mmdc(self):
        with patch.object(pdf, "CHROME", sys.executable), \
             patch.object(pdf.shutil, "which", side_effect=AssertionError("unused dependency")), \
             patch.object(pdf, "cdp_print", return_value=b"%PDF-1.4"):
            self.assertEqual(self.main("# Plain text\n"), 0)
        self.assertTrue(self.output.is_file())

    def test_missing_cli_stops_without_a_pdf(self):
        with patch.object(pdf, "CHROME", sys.executable), patch.object(pdf.shutil, "which", return_value=None):
            with self.assertRaisesRegex(SystemExit, "Mermaid 1: не найден mmdc"):
                self.main(FENCED)
        self.assertFalse(self.output.exists())

    def test_svg_is_embedded_at_full_width_and_temp_files_removed(self):
        svg_paths = []

        def run(cmd, **kwargs):
            self.assertEqual(cmd[0], "/local/mmdc")
            self.assertTrue(cmd[cmd.index("-c") + 1].endswith("mermaid-light.json"))
            self.assertTrue(kwargs["capture_output"])
            path = Path(cmd[cmd.index("-i") + 1])
            self.assertEqual(path.read_text(encoding="utf-8"), GRAPH)
            drawing = svg(400 if not svg_paths else 1800)
            target = Path(cmd[cmd.index("-o") + 1])
            target.write_bytes(drawing)
            svg_paths.append(target)

        def print_pdf(chrome, path, **kwargs):
            html = path.read_text(encoding="utf-8")
            self.assertIn("width: 100%;", html)
            self.assertEqual(html.count('class="md-mermaid"'), 2)
            self.assertIn(base64.b64encode(svg(400)).decode(), html)
            self.assertNotIn("classDef", html)
            return b"%PDF-1.4"

        text = FENCED.replace("~~~\n", "classDef main fill:black\n~~~\n") + FENCED
        warnings = io.StringIO()
        with patch.object(pdf, "CHROME", sys.executable), \
             patch.object(pdf.shutil, "which", return_value="/local/mmdc"), \
             patch.object(pdf.subprocess, "run", side_effect=run), \
             patch.object(pdf, "cdp_print", side_effect=print_pdf), \
             contextlib.redirect_stderr(warnings):
            self.assertEqual(self.main(text), 0)
        self.assertIn("Mermaid 2", warnings.getvalue())
        self.assertNotIn("Mermaid 1", warnings.getvalue())
        self.assertEqual(self.source.read_text(encoding="utf-8"), text)
        self.assertFalse(svg_paths[0].parent.exists())

    def test_renderer_failure_does_not_print_or_expose_source(self):
        for error, message in [(None, "пригодную SVG"),
                               (subprocess.CalledProcessError(1, ["mmdc"], stderr=b"private label"),
                                "mmdc завершился с кодом 1")]:
            with self.subTest(message=message):
                with patch.object(pdf, "CHROME", sys.executable), \
                     patch.object(pdf.shutil, "which", return_value="/local/mmdc"), \
                     patch.object(pdf.subprocess, "run", side_effect=error) as run, \
                     patch.object(pdf, "cdp_print") as print_pdf:
                    with self.assertRaisesRegex(SystemExit, message) as raised:
                        self.main(FENCED)
                self.assertNotIn("private label", str(raised.exception))
                self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())
                print_pdf.assert_not_called()
                self.assertFalse(self.output.exists())

    def test_pages_option_collects_all_images(self):
        destination = self.work / "pages"

        def rasterize(cmd, **kwargs):
            self.assertEqual(cmd[-2], str(self.output))
            for number in (1, 2):
                Path(f"{cmd[-1]}-{number}.png").write_bytes(b"fixture")

        with patch.object(pdf, "CHROME", sys.executable), \
             patch.object(pdf.shutil, "which", return_value="/local/pdftoppm"), \
             patch.object(pdf, "cdp_print", return_value=b"%PDF-1.4"), \
             patch.object(pdf.subprocess, "run", side_effect=rasterize):
            self.assertEqual(self.main("# Page\n", "--pages-dir", str(destination)), 0)
            with self.assertRaisesRegex(SystemExit, "уже существует"):
                self.main("# Page\n", "--pages-dir", str(destination))
        self.assertEqual(sorted(p.name for p in destination.iterdir()), ["page-1.png", "page-2.png"])

    @unittest.skipUnless(shutil.which("mmdc") and pdf.CHROME, "mmdc and Chrome required")
    def test_native_mermaid_pdf(self):
        probe = self.work / "probe.html"
        probe.write_text("<p>Probe</p>", encoding="utf-8")
        try:
            pdf.cdp_print(pdf.CHROME, probe)
        except RuntimeError as err:
            if "Operation not permitted" in str(err) or "No usable sandbox" in str(err):
                self.skipTest(f"Chrome unavailable in this sandbox: {err}")
            raise
        self.assertEqual(self.main("# Коллекция\n\n" + FENCED), 0)
        self.assertTrue(self.output.read_bytes().startswith(b"%PDF-"))
        self.assertGreater(self.output.stat().st_size, 1000)


if __name__ == "__main__":
    unittest.main()
