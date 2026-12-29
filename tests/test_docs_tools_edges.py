#!/usr/bin/env python3
"""Три регресса и отдельные проверки прежнего поведения.

Запуск: nice -n 19 python3 -B test_docs_tools_edges.py -v
Другой комплект: CANON_ROOT=/path/to/canon nice -n 19 python3 -B test_docs_tools_edges.py
Только stdlib; браузер и сеть не нужны. Временное создается рядом с тестом.
"""
from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

BASE = Path(__file__).resolve().parent
CANON_ROOT = Path(os.environ.get("CANON_ROOT", str(BASE.parent))).resolve()
SCRIPTS = CANON_ROOT / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location("tested_" + name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pdf = load("md-pdf")
docx = load("md-docx")
pptx = load("md-pptx")
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
DC = "{http://purl.org/dc/elements/1.1/}"
TABLE = "| A | B |\n|---|---|\n| 1 | 2 |\n"


def xml_part(data, name):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return ET.fromstring(z.read(name))


def texts(el, ns):
    return "".join(node.text or "" for node in el.iter(ns + "t"))


def build_deck(md):
    title, slides = pptx.parse_md(md)
    return pptx.build(slides, "Учебный автор", title or "Учебный документ")


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix=".docs-test-", dir=BASE)
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)

    def run_pptx(self, md, *args):
        src = self.work / "source-name.md"
        src.write_text(md, encoding="utf-8")
        out = self.work / "result.pptx"
        # Изолированные учебные значения, без наследования DOC_AUTHOR и прочих данных.
        env = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(self.work)}
        proc = subprocess.run(
            ["nice", "-n", "19", sys.executable, "-B", str(SCRIPTS / "md-pptx.py"),
             str(src), "--out", str(out), *args],
            capture_output=True, text=True, cwd=self.work, env=env, timeout=30,
        )
        return proc, out

    def cli_title(self, md, *args):
        proc, out = self.run_pptx(md, *args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return xml_part(out.read_bytes(), "docProps/core.xml").findtext(DC + "title")


class Findings(CliCase):
    """По одному падающему тесту на каждую из трех находок; без expectedFailure."""

    def test_title_slide_table_builds_as_real_table(self):
        proc, out = self.run_pptx("# Доклад\n\n" + TABLE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        slide = xml_part(out.read_bytes(), "ppt/slides/slide1.xml")
        tables = list(slide.iter(A + "tbl"))
        self.assertEqual(len(tables), 1)
        self.assertEqual([[texts(c, A) for c in r.findall(A + "tc")]
                          for r in tables[0].findall(A + "tr")], [["A", "B"], ["1", "2"]])
        self.assertIn("Доклад", texts(slide, A))
        pres = xml_part(out.read_bytes(), "ppt/presentation.xml")
        self.assertEqual(len(list(pres.iter(P + "sldId"))), 1)

    def test_escaped_backticks_are_literal_in_all_three_formats(self):
        cases = [(r"до \`literal\` после", "до `literal` после"),
                 (r"\`open`", "`open`")]
        actual, expected = [], []
        for md, literal in cases:
            html = pdf.md_to_html(md)[1]
            word = xml_part(docx.build(html, "Учебный автор", "T"), "word/document.xml")
            slide = xml_part(build_deck("## Слайд\n\n" + md), "ppt/slides/slide1.xml")
            word_code = any(n.get(W + "ascii") == "Consolas" for n in word.iter(W + "rFonts"))
            slide_code = any(n.get("typeface") == "Consolas" for n in slide.iter(A + "latin"))
            actual.append((html, texts(word, W), texts(slide, A), word_code, slide_code))
            expected.append((f"<p>{literal}</p>", literal, "Слайд" + literal, False, False))
        self.assertEqual(actual, expected)

    def test_first_h1_after_preamble_is_metadata_title(self):
        self.assertEqual(self.cli_title("Вступление\n\n# Первый H1\n\n# Второй H1\n"), "Первый H1")


class PreservedBehavior(CliCase):
    def test_table_on_regular_slide(self):
        slide = xml_part(build_deck("## Слайд\n\n" + TABLE), "ppt/slides/slide1.xml")
        self.assertEqual(len(list(slide.iter(A + "tbl"))), 1)
        self.assertEqual([texts(c, A) for c in slide.iter(A + "tc")], ["A", "B", "1", "2"])

    def test_title_subtitle_and_bullets(self):
        slide = xml_part(build_deck("# Доклад\n\nПодзаголовок\n- Пункт\n  - Вложенный\n"),
                         "ppt/slides/slide1.xml")
        self.assertEqual(texts(slide, A), "ДокладПодзаголовокПунктВложенный")
        self.assertEqual([n.get("char") for n in slide.iter(A + "buChar")], ["•", "-"])

    def test_first_h1_at_start_is_metadata_title(self):
        self.assertEqual(self.cli_title("# Первый\n\n# Второй\n"), "Первый")

    def test_explicit_title_overrides_h1_after_preamble(self):
        self.assertEqual(self.cli_title("Вступление\n\n# H1\n", "--title", "Выбранный"), "Выбранный")

    def test_filename_fallback_without_h1(self):
        self.assertEqual(self.cli_title("Вступление\n\n## Секция\n"), "source-name")

    def test_preamble_slide_layout_stays_separate(self):
        _, slides = pptx.parse_md("Вступление\n\n# Один\n\n# Два\n")
        self.assertEqual([s["title"] for s in slides], [None, "Один", "Два"])
        self.assertFalse(any(s.get("is_title") for s in slides))

    def test_escaped_star_and_underscore_are_literal(self):
        self.assertEqual(pdf.inline(r"\*x\* \_y\_"), "*x* _y_")
        self.assertEqual(pptx.runs_of(r"\*x\* \_y\_"), [("*x* _y_", "")])

    def test_real_code_keeps_backslashes_and_markup_literal(self):
        value = r"a\*b \_c <!--keep--> &nbsp; [x](https://example.invalid)"
        html = pdf.inline("`" + value + "`")
        self.assertTrue(html.startswith("<code>"))
        self.assertIn(r"a\*b \_c", html)
        self.assertIn("&amp;nbsp;", html)
        self.assertNotIn("<a ", html)
        self.assertEqual(pptx.runs_of("`" + value + "`"), [(value, "c")])
        # После настоящего открытия code слеш перед закрытием тоже буквален.
        self.assertEqual(pdf.inline("`tail\\`"), "<code>tail\\</code>")
        self.assertEqual(pptx.runs_of("`tail\\`"), [("tail\\", "c")])

    def test_unmatched_backtick_stays_text(self):
        self.assertEqual(pdf.inline("до `literal после"), "до `literal после")

    def test_bold_italic_and_real_code(self):
        self.assertEqual(pptx.runs_of("**bold** *italic* `code`"),
                         [("bold", "b"), (" ", ""), ("italic", "i"), (" ", ""), ("code", "c")])

    def test_valid_packages_have_wellformed_xml(self):
        md = "# Заголовок\n\nТекст\n\n## Слайд\n\n" + TABLE
        for data in (build_deck(md), docx.build(pdf.md_to_html(md)[1], "Автор", "T")):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                self.assertIsNone(z.testzip())
                for name in z.namelist():
                    with self.subTest(part=name):
                        ET.fromstring(z.read(name))


if __name__ == "__main__":
    unittest.main()
