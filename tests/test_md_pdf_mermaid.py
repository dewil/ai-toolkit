"""Offline Mermaid and page preview tests for the Markdown-to-PDF CLI."""

import base64
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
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


def svg(width, height=100):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">'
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
        config = "---\ntitle: Collection\nconfig:\n  theme: dark\n---\n%%{init: {\n 'theme':'dark'\n}}%%\n"
        paint = "\nclassDef main fill:black;\nstyle B color:white\nlinkStyle 0 stroke:white\n"
        self.assertEqual(mermaid_print_source(config + GRAPH + paint),
                         config + GRAPH + "\nstyle B outline:none\n")

    def test_flow_style_retains_implicitly_declared_vertex(self):
        source = 'flowchart TD\nA --> B\nstyle Isolated fill:black;'
        self.assertEqual(mermaid_print_source(source), source.replace('fill:black;', 'outline:none'))

    def test_strip_standalone_paint_from_supported_diagrams(self):
        for diagram, paint in (
            ('stateDiagram-v2\nA --> B', 'classDef main fill:black;'),
            ('classDiagram\nclass A', 'style A fill:black'),
            ('erDiagram\nA }o--o{ B : owns', 'style A fill:black'),
            ('block\nA B', 'classDef main fill:black'),
        ):
            with self.subTest(diagram=diagram):
                self.assertEqual(mermaid_print_source(diagram + '\n' + paint), diagram)

    def test_style_words_in_diagram_content_survive(self):
        for source in (
            'gantt\n  dateFormat YYYY-MM-DD\n  style guide :a1, 2026-12-01, 2d',
            'gantt\n  dateFormat YYYY-MM-DD\n  style guide text :a1, 2026-12-01, 2d',
            'flowchart TD\nA["Use; style guide"] --> B',
            'graph TD\nA["Use; classDef main"] --> B',
            'flowchart TD\nA["Line one\nstyle B fill:black\nLine three"] --> B',
            'flowchart TD\nA -->|Use; style guide| B',
            'stateDiagram-v2\nA --> B: Use; style guide',
            'classDiagram\nclass A {\n    style guide\n}',
            'flowchart TD; A["First\nstyle A fill:black\nLast"]',
            'flowchart TD\nstyle B fill:black; C --> D',
        ):
            with self.subTest(source=source):
                self.assertEqual(mermaid_print_source(source), source)

    def test_comment_with_directive_marker_does_not_swallow_the_diagram(self):
        self.assertEqual(mermaid_print_source('flowchart TD\n%% mention %%{ in comment\nA --> B'),
                         'flowchart TD\nA --> B')

        self.assertEqual(mermaid_print_source('gantt\n%% mention %%{ in comment\nTask :a1, 2026-12-01, 2d'),
                         'gantt\nTask :a1, 2026-12-01, 2d')
        self.assertEqual(mermaid_print_source('sequenceDiagram\nA->>B: Display 27"\n%% mention %%{ in comment\nB-->>A: OK'),
                         'sequenceDiagram\nA->>B: Display 27"\nB-->>A: OK')

    def test_quote_in_yaml_title_does_not_keep_dark_colors(self):
        head = '---\ntitle: Display 27"\n---\nflowchart TD\nA-->B\n'
        self.assertEqual(mermaid_print_source(head + 'style A fill:black,color:white'),
                         head + 'style A outline:none')

    def test_directive_markers_in_labels_survive(self):
        for source in (
            'pie\n"Line one\n%% literal text\nLine three" : 1',
            'flowchart TD\n%% plain comment\nA --> B',
            'flowchart TD\nA["literal %%{init: x}%% text"] --> B',
            'sequenceDiagram\nA->>B: literal %%{init: x}%% text',
        ):
            with self.subTest(source=source):
                self.assertEqual(mermaid_print_source(source), source)

    def test_mermaid_fence_with_parameters_renders(self):
        calls = []
        source = '```MeRmAiD title="Example"\n' + GRAPH + '\n```'
        _, body = pdf.md_to_html(source, render_mermaid=lambda src: calls.append(src) or '<svg>')
        self.assertEqual(calls, [GRAPH])
        self.assertIn('<svg>', body)

    def render_svg(self, drawing, *, custom_css=False, phone=False):
        def run(cmd, **kwargs):
            Path(cmd[cmd.index('-o') + 1]).write_bytes(drawing)

        warnings = io.StringIO()
        with patch.object(pdf, 'CHROME', sys.executable), \
             patch.object(pdf.shutil, 'which', return_value='/local/mmdc'), \
             patch.object(pdf.subprocess, 'run', side_effect=run), \
             contextlib.redirect_stderr(warnings):
            image = pdf.mermaid_image(GRAPH, self.work, 1, custom_css=custom_css, phone=phone)
        return image, warnings.getvalue()

    def test_megabyte_svg_font_check_runs_under_two_seconds(self):
        drawing = svg(600).replace('Экземпляр'.encode(), b'A' * 1_000_000)

        def timed_out(*_):
            raise AssertionError('1 MB SVG took more than two seconds')

        previous = signal.signal(signal.SIGALRM, timed_out)
        started = time.monotonic()
        signal.setitimer(signal.ITIMER_REAL, 2)
        try:
            _, warning = self.render_svg(drawing)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(warning, '')

    def test_font_check_ignores_label_text_and_keeps_active_mixed_selector(self):
        for rules, label, warns in (
            ('text{font-size:16px}', 'font-size:1px', False),
            ('text{font-size:16px}.grid text,.nodeLabel{font-size:1px}', 'small', True),
            ('text{font-size:16px}.grid text,.mermaidTooltip{font-size:1px}', 'normal', False),
            ('text{font-size:16px}.nodeLabel{/* hint */font-size:1px}', 'small', True),
            ('text{font-size:16px}/* hint */.mermaidTooltip{font-size:1px}', 'normal', False),
        ):
            with self.subTest(rules=rules, label=label):
                drawing = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 100">'
                           f'<style>{rules}</style><text class="nodeLabel">{label}</text></svg>')
                _, warning = self.render_svg(drawing.encode())
                self.assertEqual(bool(warning), warns)

    def test_small_mermaid_is_centered_and_limited_to_135_percent(self):
        image, warning = self.render_svg(svg(200))
        self.assertIn('width: 270.0px', image)
        self.assertIn('max-width: 100%', pdf.MERMAID_CSS)
        self.assertIn('margin: 2mm auto', pdf.MERMAID_CSS)
        self.assertEqual(warning, '')
        _, warning = self.render_svg(svg(200).replace(b'style="font-size:16px"', b'font-size="10"'))
        self.assertIn('Mermaid 1', warning)

    def test_phone_mermaid_warns_by_sheet_width_and_has_no_a4_height_cap(self):
        for drawing, a4_warns, phone_warns in (
            (svg(444), False, True),
            (svg(200, 1900), True, False),
            (svg(420), False, False),
        ):
            with self.subTest(drawing=drawing):
                _, a4_warning = self.render_svg(drawing)
                image, phone_warning = self.render_svg(drawing, phone=True)
                self.assertEqual(bool(a4_warning), a4_warns)
                self.assertEqual(bool(phone_warning), phone_warns)
                self.assertNotIn('104mm', image)
        image, _ = self.render_svg(svg(200), phone=True)
        self.assertIn('width: 270.0px', image)
        self.assertIn('max-height: none', pdf.PHONE_CSS)

    def test_installed_profile_has_priority(self):
        installed = self.work / ".AI/skills/project-ontology/mermaid-light.json"
        installed.parent.mkdir(parents=True)
        installed.touch()
        self.assertEqual(mermaid_profile(self.work, light=True), installed)
        self.assertEqual(mermaid_profile(ROOT, light=False),
                         ROOT / "skills/project-ontology/mermaid.json")

    def test_light_profile_locks_theme_and_retains_mermaid_default_locks(self):
        config = json.loads(mermaid_profile(ROOT, light=True).read_text(encoding='utf-8'))
        self.assertEqual(config['theme'], 'base')
        self.assertTrue({'theme', 'themeVariables', 'themeCSS', 'securityLevel', 'secure',
                         'startOnLoad', 'maxTextSize', 'suppressErrorRendering', 'maxEdges'}
                        <= set(config['secure']))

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
            self.assertIn("max-width: 100%;", html)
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

    @unittest.skipUnless(pdf.CHROME and all(shutil.which(tool) for tool in
                         ("mmdc", "pdfinfo", "pdftotext", "pdftoppm")),
                         "Chrome, mmdc and Poppler required")
    def test_native_phone_pages(self):
        destination = self.work / "pages"
        source = ("# First sheet\n\n" + FENCED + "\nEnd of first sheet.\n\n"
                  "<!-- pagebreak -->\n\n## Second sheet\n\n"
                  "| Reference |\n| --- |\n| " + "A" * 100 + " |\n\n"
                  "1. Check the reference.\n\n```\n" + "B" * 100 + "\n```\n")
        try:
            self.assertEqual(self.main(source, "--phone", "--pages-dir", str(destination)), 0)
        except SystemExit as err:
            if "Operation not permitted" in str(err) or "No usable sandbox" in str(err):
                self.skipTest(f"Chrome unavailable in this sandbox: {err}")
            raise
        info = subprocess.check_output(
            ["pdfinfo", "-f", "1", "-l", "2", str(self.output)], text=True)
        sizes = re.findall(r"Page\s+\d+ size:\s+([\d.]+) x ([\d.]+) pts", info)
        self.assertEqual(len(sizes), 2)
        for width, _ in sizes:
            self.assertAlmostEqual(float(width), 120 / 25.4 * 72, delta=1)
        self.assertNotEqual(sizes[0][1], sizes[1][1])
        first, second, _ = subprocess.check_output(
            ["pdftotext", "-layout", str(self.output), "-"], text=True).split("\f")
        self.assertIn("End of first sheet.", first)
        self.assertIn("Second sheet", second)
        self.assertIn("A" * 100, "".join(second.split()))
        self.assertIn("B" * 100, "".join(second.split()))
        self.assertEqual(len(list(destination.glob("page-*.png"))), 2)


if __name__ == "__main__":
    unittest.main()
