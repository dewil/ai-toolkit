#!/usr/bin/env python3
"""markdown -> .pptx без зависимостей (stdlib: zipfile + XML руками).

Зачем: собрать презентацию из заметки/плана, не поднимая python-pptx
(канонические скрипты - stdlib-only). Формат 16:9.

Раскладка markdown по слайдам:
  # H1        - титульный слайд (заголовок + абзацы до первого ## как подтитул)
  ## H2       - новый слайд с заголовком
  ---         - новый слайд без заголовка (продолжение мысли)
  - пункт     - буллет; отступ в два+ пробела - вложенный уровень
  1. пункт    - тот же буллет (нумерация не сохраняется намеренно: на слайде
                порядок и так виден, а перенумерация при правках - лишний шов)
  абзац       - текст без буллета
  **b** *i* `c` - жирный / курсив / моноширинный внутри строки

Слайд не резиновый: при переполнении текст ужимается (autofit), но это
костыль - длинную секцию дели на несколько ##. Картинки не поддерживаются
намеренно (v1); появится нужда - обсуждай расширение, не встраивай молча.

Разбор inline, strip_html_comments и границ fenced-кода загружается из
соседнего md-pdf.py. Существующий разбор слайдов допускает любой отступ забора.
Раскладка слайдов и преобразование HTML в PresentationML остаются здесь.

Свойства файла - по rules/document-metadata.md: автор из --author, иначе
DOC_AUTHOR, иначе PPTX_AUTHOR, иначе dwl (DEFAULT_AUTHOR); заголовок из --title, иначе первый H1,
иначе имя файла.

Примеры:
  python3 scripts/md-pptx.py доклад.md                    # доклад.pptx рядом
  python3 scripts/md-pptx.py план.md --out слайды.pptx --author "Имя"
"""

from __future__ import annotations

import argparse
import io
import html.parser
import importlib.util
import os
import pathlib
import re
import sys
import textwrap
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from xml.sax.saxutils import escape

DEFAULT_AUTHOR = "dwl"  # личный канон; в форке замени на свой (rules/addressing.md)

BAD_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
EMU_W, EMU_H = 12192000, 6858000  # 16:9


def clean(text: str) -> str:
    return escape(BAD_CHARS.sub("", text))


def load_markdown():
    """Загружает общий разбор из соседнего md-pdf.py через stdlib."""
    path = pathlib.Path(__file__).resolve().with_name("md-pdf.py")
    if not path.exists():
        sys.exit(
            f"нет {path.name} рядом с {pathlib.Path(__file__).name} - "
            "он нужен для разбора markdown (inline и strip_html_comments).\n"
            "Скопируй scripts/md-pdf.py из канона проекта в ту же папку "
            "(см. skills/md-pdf/SKILL.md)."
        )
    spec = importlib.util.spec_from_file_location("_md_pdf", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    def closes_slide_fence(line: str, fence: str) -> bool:
        return mod.closes_fence(line, fence, allow_any_indent=True)

    return mod.inline, mod.strip_html_comments, mod.ANY_FENCE_RE, closes_slide_fence


inline, strip_html_comments, FENCE_RE, closes_fence = load_markdown()


class InlineRuns(html.parser.HTMLParser):
    """HTML общего inline -> текст и стили PresentationML, без разбора markdown."""

    STYLES = {"strong": "b", "em": "i", "code": "c"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.styles: list[str] = []
        self.runs: list[tuple[str, str]] = []
        self.link: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "a":
            self.link = (dict(attrs).get("href", ""), [])
        elif tag == "img":
            self.handle_data(dict(attrs).get("alt", ""))
        if tag in self.STYLES:
            self.styles.append(self.STYLES[tag])

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.link is not None:
            url, label = self.link
            self.link = None
            if url and "".join(label) != url:
                self.handle_data(f" ({url})")
        if tag in self.STYLES and self.styles:
            self.styles.pop()

    def handle_data(self, data: str) -> None:
        if data:
            if self.link is not None:
                self.link[1].append(data)
            style = "".join(c for c in "bic" if c in self.styles)
            if self.runs and self.runs[-1][1] == style:
                self.runs[-1] = (self.runs[-1][0] + data, style)
            else:
                self.runs.append((data, style))


def runs_of(text: str) -> list[tuple[str, str]]:
    parser = InlineRuns()
    parser.feed(inline(text))
    parser.close()
    return parser.runs


def unescape_md(text: str) -> str:
    """Видимый текст заголовка из общего инлайн-разбора."""
    return "".join(text for text, _ in runs_of(text))


BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
# строка markdown-таблицы: начинается и заканчивается трубой, внутри есть еще одна
TABLE_ROW_RE = re.compile(r"^\|.*\|$")


def parse_md(text: str) -> tuple[str | None, list[dict]]:
    """markdown -> (титул H1 | None, слайды).

    Слайд: {"title": str|None, "paras": [(lvl, runs)]}, lvl: None - абзац,
    0/1 - уровень буллета.
    """
    text, stripped = strip_html_comments(text)
    if stripped:
        print(f"md-pptx: вырезано HTML-комментариев: {stripped} "
              f"(в презентацию они не попадают)", file=sys.stderr)
    title: str | None = None
    slides: list[dict] = []
    current: dict | None = None

    def ensure(slide_title: str | None) -> dict:
        nonlocal current
        current = {"title": slide_title, "paras": []}
        slides.append(current)
        return current

    fence = None  # открывающий маркер: символ и длина
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        if fence is not None:
            # внутри кода: закрывает только ТОТ ЖЕ символ той же или большей
            # длины и без хвоста (CommonMark); все прочее - строки кода как
            # есть, с отступами и пустыми строками
            if closes_fence(line, fence):
                fence = None
                continue
            if current is None:
                ensure(None)
            current["paras"].append((None, [(line.rstrip(), "c")]))
            continue
        if not stripped:
            continue
        m = FENCE_RE.match(line)
        if m:  # открытие fence (инфо-строка после маркера допустима)
            fence = m.group(1)
            continue
        if stripped.startswith("# ") and not stripped.startswith("## "):
            heading = unescape_md(stripped[2:].strip())
            if title is None:
                title = heading
            if current is None:
                ensure(None)  # титульный: paras станут подтитулом
                current["is_title"] = True
                current["title"] = heading
            else:
                ensure(heading)
            continue
        if stripped.startswith("## "):
            ensure(unescape_md(stripped[3:].strip()))
            continue
        h3 = re.match(r"^#{3,6}\s+(.+)$", stripped)
        if h3:  # H3+ - жирная строка внутри слайда
            if current is None:
                ensure(None)
            current["paras"].append((None, [(unescape_md(h3.group(1).strip()), "b")]))
            continue
        # "#hashtag" / "##без пробела" - не заголовки: обычный текст, не терять
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            ensure(None)
            continue
        if TABLE_ROW_RE.match(stripped):
            if current is None:
                ensure(None)
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if current["paras"] and current["paras"][-1][0] == "table":
                table = current["paras"][-1][1]
                if (len(table["rows"]) == 1 and not table["header"]
                        and all(re.fullmatch(r":?-+:?", c) for c in cells)):
                    table["header"] = True
                else:
                    table["rows"].append(cells)
            else:
                current["paras"].append(("table", {"rows": [cells], "header": False}))
            continue
        m = BULLET_RE.match(line)
        if current is None:
            ensure(None)
        if m:
            lvl = 1 if len(m.group(1)) >= 2 else 0
            current["paras"].append((lvl, runs_of(m.group(2))))
        else:
            current["paras"].append((None, runs_of(stripped)))

    # пустые слайды (подряд идущие ---) не рисуем
    slides = [s for s in slides if s.get("is_title") or s["title"] or s["paras"]]
    return title, slides


def run_xml(text: str, style: str, size: int) -> str:
    props = f' lang="ru-RU" sz="{size}"'
    if "b" in style:
        props += ' b="1"'
    if "i" in style:
        props += ' i="1"'
    font = '<a:latin typeface="Consolas"/>' if "c" in style else ""
    space = ' xml:space="preserve"' if text != text.strip() else ""
    return f"<a:r><a:rPr{props}>{font}</a:rPr><a:t{space}>{clean(text)}</a:t></a:r>"


def para_xml(lvl: int | None, runs: list[tuple[str, str]], size: int, *,
             centered: bool = False) -> str:
    if lvl is None:
        align = ' algn="ctr"' if centered else ""
        ppr = f"<a:pPr{align}><a:buNone/></a:pPr>"
    else:
        indent = f' marL="{342900 * (lvl + 1)}" indent="-342900"'
        char = "•" if lvl == 0 else "-"
        ppr = f'<a:pPr{indent}><a:buFont typeface="Arial"/><a:buChar char="{char}"/></a:pPr>'
    body = "".join(run_xml(t, s, size) for t, s in runs) or "<a:endParaRPr/>"
    return f"<a:p>{ppr}{body}</a:p>"


def textbox(shape_id: int, name: str, x: int, y: int, cx: int, cy: int,
            paras: str, *, anchor: str = "t") -> str:
    return (
        "<p:sp>"
        f'<p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/>'
        '<p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square" anchor="{anchor}"><a:normAutofit/></a:bodyPr>'
        f"<a:lstStyle/>{paras}</p:txBody></p:sp>"
    )


ROW_H = 370000          # минимальная высота строки таблицы, EMU
PARA_H = 330000         # оценка высоты текстовой строки 18pt с интервалом
TABLE_FONT = 1400
CELL_INSET = 45720


def table_row_heights(spec: dict, colw: int, room: int, title: str) -> list[int]:
    # 127 EMU за сотую пункта. Средняя ширина знака и межстрочный
    # интервал взяты с запасом, перенос оценивается по словам.
    font = TABLE_FONT * 127
    chars = max(1, (colw - 2 * CELL_INSET) // (font * 2 // 3))
    if chars < 6:
        print(f'{title}: слишком узкие колонки таблицы, сократи их число', file=sys.stderr)
    wrapper = textwrap.TextWrapper(width=chars)
    heights = []
    for i, row in enumerate(spec["rows"]):
        lines = max(len(wrapper.wrap(unescape_md(text))) for text in row)
        height = max(ROW_H, 2 * CELL_INSET + lines * (font * 13 // 10))
        limit = room
        if spec["header"] and len(spec["rows"]) > 1:
            limit -= heights[0] if i else ROW_H  # оставляем место под строку данных
        if height > limit:
            print(f'{title}: строка {i + 1} таблицы не помещается по высоте. '
                  'Сократи текст ячеек, иначе он может обрезаться',
                  file=sys.stderr)
            height = max(ROW_H, limit - CELL_INSET)  # отступ от края слайда
        heights.append(height)
    return heights


def table_xml(shape_id: int, rows: list[list[str]], heights: list[int], header: bool,
              ncols: int, x: int, y: int, cx: int) -> str:
    """graphicFrame с частью таблицы на одном слайде.

    Границы и заливка шапки задаются в каждой ячейке явно (`a:tcPr`), а не
    через `tableStyleId`: тема таблиц - отдельная часть пакета, без нее
    PowerPoint показал бы таблицу вообще без линий.
    """
    colw = cx // ncols
    grid = "".join(f'<a:gridCol w="{colw}"/>' for _ in range(ncols))
    line = ('<a:lnL w="12700" cap="flat"><a:solidFill><a:srgbClr val="9E9E9E"/>'
            '</a:solidFill></a:lnL>')
    borders = line + line.replace("lnL", "lnR") + line.replace("lnL", "lnT") \
        + line.replace("lnL", "lnB")
    trs = []
    for i, (row, height) in enumerate(zip(rows, heights)):
        head = header and i == 0
        cells = list(row) + [""] * (ncols - len(row))
        tcs = []
        for text in cells:
            runs = runs_of(text)
            if head:
                runs = [(t, "b") for t, _ in runs] or [("", "b")]
            para = ('<a:p><a:pPr><a:buNone/></a:pPr>'
                    + ("".join(run_xml(t, s, TABLE_FONT) for t, s in runs)
                       or "<a:endParaRPr/>") + "</a:p>")
            fill = ('<a:solidFill><a:srgbClr val="EFEFEF"/></a:solidFill>'
                    if head else "")
            tcs.append(
                f'<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{para}</a:txBody>'
                f'<a:tcPr marL="{CELL_INSET}" marR="{CELL_INSET}" anchor="ctr">'
                f'{borders}{fill}</a:tcPr></a:tc>'
            )
        trs.append(f'<a:tr h="{height}">{"".join(tcs)}</a:tr>')
    return (
        "<p:graphicFrame>"
        f'<p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="Table {shape_id}"/>'
        '<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr>'
        "<p:nvPr/></p:nvGraphicFramePr>"
        f'<p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{sum(heights)}"/></p:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f'<a:tbl><a:tblPr firstRow="{int(header)}"/>'
        f"<a:tblGrid>{grid}</a:tblGrid>{''.join(trs)}</a:tbl>"
        "</a:graphicData></a:graphic></p:graphicFrame>"
    )


def render_slide(slide: dict) -> Iterator[str]:
    title_shapes = []
    is_title = slide.get("is_title", False)
    slide_bottom = EMU_H - EMU_H // 20
    if is_title:
        left, width = EMU_W // 10, EMU_W * 8 // 10
        body_top = EMU_H * 52 // 100
        bottom = body_top + EMU_H * 2 // 10
        first_shape_id, font_size = 3, 2000
        title_shapes.append(textbox(
            2, "Title", left, EMU_H * 3 // 10, width, EMU_H * 2 // 10,
            f'<a:p><a:pPr algn="ctr"><a:buNone/></a:pPr>{"".join(run_xml(t, s or "b", 4000) for t, s in [(slide["title"], "")])}</a:p>',
            anchor="b",
        ))
    else:
        left, width = EMU_W // 20, EMU_W * 9 // 10
        body_top = EMU_H // 5
        bottom = slide_bottom
        first_shape_id, font_size = 4, 1800
        if slide["title"]:
            title_shapes.append(textbox(
                2, "Title", left, EMU_H // 20, width, EMU_H // 8,
                f'<a:p><a:pPr><a:buNone/></a:pPr>{run_xml(slide["title"], "b", 2800)}</a:p>',
            ))
        else:
            body_top = EMU_H // 10

    # Текст и таблицы идут сверху вниз в порядке исходника.
    shapes, cursor, shape_id = title_shapes.copy(), body_top, first_shape_id
    buf = []
    line_height = ROW_H if is_title else PARA_H

    def flush_text(height: int) -> None:
        nonlocal cursor, shape_id, buf
        if not buf:
            return
        name = "Subtitle" if shape_id == 3 else f"Body {shape_id}"
        shapes.append(textbox(shape_id, name, left, cursor,
                              width, max(height, ROW_H), "".join(buf)))
        cursor += height
        shape_id += 1
        buf = []

    for lvl, payload in slide["paras"]:
        if lvl == "table":
            flush_text(min(len(buf) * line_height, EMU_H - cursor))
            rows, header = payload["rows"], payload["header"]
            ncols = max(len(row) for row in rows)
            title = f'слайд "{slide["title"] or "без заголовка"}"'
            heights = table_row_heights(payload, width // ncols, EMU_H - body_top, title)
            # Шапка занимает место во всех частях, включая первую.
            head = int(header and len(rows) > 1)
            start = head
            while start < len(rows):
                end, used = start, sum(heights[:head])
                while end < len(rows) and cursor + used + heights[end] <= EMU_H:
                    used += heights[end]
                    end += 1
                if end == start:
                    yield slide_xml(shapes)
                    shapes, cursor, shape_id = title_shapes.copy(), body_top, first_shape_id
                    continue
                shapes.append(table_xml(shape_id, rows[:head] + rows[start:end],
                                        heights[:head] + heights[start:end], header,
                                        ncols, left, cursor, width))
                cursor += used + PARA_H // 2   # воздух под таблицей
                shape_id += 1
                start = end
            bottom = slide_bottom
        else:
            if cursor + ROW_H > EMU_H:
                yield slide_xml(shapes)
                shapes, cursor, shape_id = title_shapes.copy(), body_top, first_shape_id
            buf.append(para_xml(lvl, payload, font_size, centered=is_title))
    # Хвост текста получает оставшуюся высоту.
    flush_text(max(bottom - cursor, PARA_H))
    yield slide_xml(shapes)


def slide_xml(shapes: list[str]) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        "<p:grpSpPr/>"
        f"{''.join(shapes)}"
        "</p:spTree></p:cSld></p:sld>"
    )


# Минимальная тема: обязательные clrScheme/fontScheme/fmtScheme. Константа,
# в содержимое слайдов не влияет (текстбоксы стилизуются сами).
THEME = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Минимум">'
    '<a:themeElements>'
    '<a:clrScheme name="М"><a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
    '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
    '<a:accent1><a:srgbClr val="4472C4"/></a:accent1><a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
    '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
    '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
    '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
    "</a:clrScheme>"
    '<a:fontScheme name="М"><a:majorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme>'
    '<a:fmtScheme name="М">'
    '<a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
    '<a:lnStyleLst><a:ln><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    '<a:ln><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    '<a:ln><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
    '<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle>'
    '<a:effectStyle><a:effectLst/></a:effectStyle>'
    '<a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
    '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>'
    "</a:fmtScheme></a:themeElements></a:theme>"
)

CLR_MAP = ('<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
           'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
           'accent6="accent6" hlink="hlink" folHlink="folHlink"/>')

PRES_PROPS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<p:presentationPr xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>'
)

MASTER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
    "<p:cSld><p:spTree>"
    '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
    "<p:grpSpPr/></p:spTree></p:cSld>"
    f"{CLR_MAP}"
    '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
    "</p:sldMaster>"
)

LAYOUT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
    "<p:cSld><p:spTree>"
    '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
    "<p:grpSpPr/></p:spTree></p:cSld>"
    "</p:sldLayout>"
)

REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def rels(pairs: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f'<Relationship Id="{rid}" Type="{rtype}" Target="{target}"/>'
        for rid, rtype, target in pairs
    )
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{PKG_REL}">{body}</Relationships>')


def content_types(slide_count: int) -> str:
    slides = "".join(
        f'<Override PartName="/ppt/slides/slide{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for i in range(1, slide_count + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
        '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
        '<Override PartName="/ppt/presProps.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presProps+xml"/>'
        f"{slides}"
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        "</Types>"
    )


def presentation_xml(slide_count: int) -> str:
    slide_ids = "".join(
        f'<p:sldId id="{255 + i}" r:id="rId{1 + i}"/>' for i in range(1, slide_count + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f"<p:sldIdLst>{slide_ids}</p:sldIdLst>"
        f'<p:sldSz cx="{EMU_W}" cy="{EMU_H}"/><p:notesSz cx="{EMU_H}" cy="{EMU_W}"/>'
        "</p:presentation>"
    )


def core_props(author: str, title: str) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:dcterms="http://purl.org/dc/terms/"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{clean(title)}</dc:title>"
        f"<dc:creator>{clean(author)}</dc:creator>"
        f"<cp:lastModifiedBy>{clean(author)}</cp:lastModifiedBy>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def render_slides(slides: list[dict]) -> list[str]:
    return [page for slide in slides for page in render_slide(slide)]


def build(slides: list[dict], author: str, title: str) -> bytes:
    return build_package(render_slides(slides), author, title)


def build_package(slides: list[str], author: str, title: str) -> bytes:
    n = len(slides)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types(n))
        z.writestr("_rels/.rels", rels([
            ("rId1", f"{REL}/officeDocument", "ppt/presentation.xml"),
            ("rId2", f"{PKG_REL.replace('/relationships', '/relationships/metadata/core-properties')}",
             "docProps/core.xml"),
        ]))
        z.writestr("ppt/presentation.xml", presentation_xml(n))
        z.writestr("ppt/_rels/presentation.xml.rels", rels(
            [("rId1", f"{REL}/slideMaster", "slideMasters/slideMaster1.xml")]
            + [(f"rId{1 + i}", f"{REL}/slide", f"slides/slide{i}.xml")
               for i in range(1, n + 1)]
            + [(f"rId{n + 2}", f"{REL}/presProps", "presProps.xml")]
        ))
        z.writestr("ppt/presProps.xml", PRES_PROPS)
        z.writestr("ppt/slideMasters/slideMaster1.xml", MASTER)
        z.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", rels([
            ("rId1", f"{REL}/slideLayout", "../slideLayouts/slideLayout1.xml"),
            ("rId2", f"{REL}/theme", "../theme/theme1.xml"),
        ]))
        z.writestr("ppt/slideLayouts/slideLayout1.xml", LAYOUT)
        z.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", rels([
            ("rId1", f"{REL}/slideMaster", "../slideMasters/slideMaster1.xml"),
        ]))
        z.writestr("ppt/theme/theme1.xml", THEME)
        for i, slide in enumerate(slides, start=1):
            z.writestr(f"ppt/slides/slide{i}.xml", slide)
            z.writestr(f"ppt/slides/_rels/slide{i}.xml.rels", rels([
                ("rId1", f"{REL}/slideLayout", "../slideLayouts/slideLayout1.xml"),
            ]))
        z.writestr("docProps/core.xml", core_props(author, title))
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description="markdown -> .pptx, только stdlib")
    ap.add_argument("src", type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path, default=None)
    ap.add_argument("--title", default=None, help="иначе - первый H1 или имя файла")
    ap.add_argument("--author", default=None, help="первое непустое: --author, DOC_AUTHOR, PPTX_AUTHOR, иначе " + DEFAULT_AUTHOR)
    args = ap.parse_args()

    if not args.src.exists():
        sys.exit(f"нет исходника: {args.src}")

    out = args.out or args.src.with_suffix(".pptx")
    author = args.author or os.environ.get("DOC_AUTHOR") or os.environ.get("PPTX_AUTHOR") or DEFAULT_AUTHOR
    h1, slides = parse_md(args.src.read_text(encoding="utf-8"))
    if not slides:
        sys.exit(f"пустой исходник: {args.src} (ни заголовков, ни текста)")
    title = args.title or h1 or args.src.stem

    pages = render_slides(slides)
    data = build_package(pages, author, title)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    print(f"ok: {out} ({out.stat().st_size // 1024} KB, слайдов: {len(pages)}, автор: {author})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
