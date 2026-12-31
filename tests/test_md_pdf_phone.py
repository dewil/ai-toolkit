"""Offline tests for the phone layout, with Chrome replaced at the CDP boundary."""

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("md_pdf", ROOT / "scripts/md-pdf.py")
pdf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pdf)

BREAK = "<!-- pagebreak -->"
SOURCE = f"# Наблюдения\n\nТропа у пруда.\n\n{BREAK}\n\n## Записи\n\n1. Сверить записи."


def skia_pdf(count):
    return (b"%PDF-1.4\n2 0 obj\n<</Type /Pages\n/Count "
            + str(count).encode() + b"\n/Kids [3 0 R]>>\nendobj\n"
            b"4 0 obj\n<</Title (Notes)>>\nendobj\n"
            b"trailer\n<</Size 5 /Root 1 0 R /Info 4 0 R>>\nstartxref\n0\n%%EOF\n")


class Phone(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.source = self.work / "note.md"
        self.output = self.source.with_suffix(".pdf")
        self.printed = []

    def run_cli(self, text, *flags, count=2):
        self.source.write_text(text, encoding="utf-8")

        def print_pdf(chrome, path, **kwargs):
            self.printed.append((path.read_text(encoding="utf-8"), kwargs))
            return skia_pdf(count)

        with patch.object(sys, "argv", ["md-pdf.py", str(self.source), *flags]), \
             patch.object(pdf, "CHROME", sys.executable), \
             patch.object(pdf, "cdp_print", side_effect=print_pdf), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return pdf.main()

    def test_explicit_pages_and_phone_css(self):
        self.assertEqual(self.run_cli(SOURCE, "--phone"), 0)
        doc, options = self.printed[0]
        self.assertTrue(options["phone"])
        self.assertIn("104mm", doc)
        self.assertIn("font-size: 11pt", doc)
        self.assertIn("font-size: 10.5pt", doc)
        self.assertIn("font-size: 18pt", doc)
        self.assertIn("font-size: 14pt", doc)
        self.assertIn("overflow-wrap: anywhere", doc)
        self.assertIn("table-layout: fixed", doc)
        self.assertIn('style="page:phone-1"><h1>Наблюдения</h1>', doc)
        self.assertIn('style="page:phone-2"><h2>Записи</h2>', doc)
        self.assertNotIn(BREAK, doc)

    def test_code_and_frontmatter_do_not_create_pages(self):
        text = f"---\n{BREAK}\n---\n# Записи\n\n~~~text\n{BREAK}\n~~~"
        self.assertEqual(self.run_cli(text, "--phone", count=1), 0)
        doc, _ = self.printed[0]
        self.assertEqual(doc.count('<section class="phone-sheet"'), 1)
        self.assertIn("&lt;!-- pagebreak --&gt;", doc)

    def test_empty_sections_rejected_before_printing(self):
        for text in ("", f"{BREAK}\nАбзац", f"Абзац\n{BREAK}", f"До\n{BREAK}\n{BREAK}\nПосле"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(SystemExit, "лист .* пуст"):
                    self.run_cli(text, "--phone")
        self.assertEqual(self.printed, [])
        self.assertFalse(self.output.exists())

    def test_a4_treats_the_marker_as_an_ordinary_comment(self):
        self.run_cli(SOURCE)
        self.run_cli(SOURCE.replace(BREAK, ""))
        self.assertEqual(self.printed[0], self.printed[1])
        doc, _ = self.printed[0]
        self.assertEqual(
            doc,
            '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            f"<title>Наблюдения</title><style>{pdf.DEFAULT_CSS}</style></head>"
            "<body><h1>Наблюдения</h1>\n<p>Тропа у пруда.</p>\n<h2>Записи</h2>\n"
            "<ol>\n<li>Сверить записи.</li>\n</ol></body></html>",
        )

    def test_custom_layout_flags_are_rejected(self):
        for flag in ("--css", "--header", "--footer"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit) as exc:
                self.run_cli(SOURCE, "--phone", flag, "custom")
            self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.printed, [])

    def test_wrong_page_count_preserves_previous_pdf(self):
        self.output.write_bytes(b"previous")
        with self.assertRaisesRegex(SystemExit, "страниц 3, ожидалось 2"):
            self.run_cli(SOURCE, "--phone", count=3)
        self.assertEqual(self.output.read_bytes(), b"previous")

    def test_title_and_author_metadata(self):
        explicit_author = "Редакция"
        with patch.dict(pdf.os.environ, {"DOC_AUTHOR": "Отдел"}):
            self.run_cli(SOURCE, "--phone", "--title", "Памятка", "--author", explicit_author)
        self.assertIn("<title>Памятка</title>", self.printed[0][0])
        encoded = explicit_author.encode("utf-16-be").hex().upper().encode()
        self.assertIn(b"/Author <FEFF" + encoded + b">", self.output.read_bytes())

    def test_pages_dir_gets_one_preview_per_phone_sheet(self):
        pages = self.work / "previews"

        def pdftoppm(cmd, **kwargs):
            self.assertEqual(cmd[-2], str(self.output))
            for number in (1, 2):
                Path(f"{cmd[-1]}-{number}.png").write_bytes(b"png")

        with patch.object(pdf.shutil, "which", return_value="/local/pdftoppm"), \
             patch.object(pdf.subprocess, "run", side_effect=pdftoppm):
            self.assertEqual(self.run_cli(SOURCE, "--phone", "--pages-dir", str(pages)), 0)
        self.assertEqual(sorted(p.name for p in pages.iterdir()), ["page-1.png", "page-2.png"])

    def test_measured_heights_generate_separate_page_sizes(self):
        measurements = [[96, False, False], [192, False, False]]
        result = {"result": {"value": measurements}}
        with patch.object(pdf, "_cdp", side_effect=[result, {}]) as cdp:
            pdf.fit_phone_sheets(None)
        script = cdp.call_args.args[3]["expression"]
        self.assertIn("@page phone-1 { size: 120mm 45mm; margin: 9mm 8mm; }", script)
        self.assertIn("@page phone-2 { size: 120mm 70mm; margin: 9mm 8mm; }", script)

    def test_long_sheet_warns_and_oversize_sheet_refuses_printing(self):
        err = io.StringIO()
        with patch.object(pdf, "_cdp", side_effect=[{"result": {"value": [[2000, False, False]]}}, {}]), \
             contextlib.redirect_stderr(err):
            pdf.fit_phone_sheets(None)
        self.assertIn("лист 1", err.getvalue())
        self.assertIn(BREAK, err.getvalue())
        for measurements, error in (
            ([[4000, False, False]], "предел"),
            ([[100, True, False]], "ширину"),
            ([[100, False, True]], "изображение"),
            ([[0, False, False]], "пуст"),
        ):
            with self.subTest(measurements=measurements), \
                 patch.object(pdf, "_cdp", return_value={"result": {"value": measurements}}) as cdp:
                with self.assertRaisesRegex(RuntimeError, error):
                    pdf.fit_phone_sheets(None)
                cdp.assert_called_once()


if __name__ == "__main__":
    unittest.main()
