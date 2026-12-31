#!/usr/bin/env python3
"""Конвертация markdown -> PDF через Chrome headless. Без зависимостей.

Пайплайн: md -> HTML (встроенный мини-конвертер + дефолтные стили) ->
Chrome headless + CDP (Page.printToPDF). Нужен только установленный Google Chrome.

Использование:
    python3 scripts/md-pdf.py note.md                  # рядом появится note.pdf
    python3 scripts/md-pdf.py note.md --out /path/x.pdf
    python3 scripts/md-pdf.py note.md --css custom.css --title "Отчет"
    python3 scripts/md-pdf.py note.md --author "Имя"   # /Author в метаданные PDF

Автор - первое непустое значение: --author -> DOC_AUTHOR -> dwl.
Chrome сам /Author не пишет - выбранное имя дописывается инкрементальным
обновлением Info-словаря готового PDF (см. add_author).

Поддерживаемый markdown: YAML-frontmatter (пропускается), заголовки H1-H4,
абзацы (соседние текстовые строки склеиваются в один абзац - мягкий перенос,
как в стандартном markdown), плоские списки (- и 1.), **bold**, *italic*,
`code`, fenced-блоки из обратных кавычек или тильд (от трех символов),
цитаты "> ", ссылки [текст](url) и голые URL,
картинки ![alt](путь) (локальные встраиваются base64 data-URI), разделитель ---,
GFM-таблицы. Контракт строгий: КАЖДАЯ строка таблицы начинается с "|", вторая
строка обязана быть разделителем |---| и совпадать с шапкой по числу ячеек,
иначе блок таблицей не считается и уходит абзацем. Ширина строк тела приводится
к шапке: недостающие ячейки добиваются пустыми, лишние склеиваются в последнюю
колонку с предупреждением в stderr (молча терять текст нельзя - документ уходит
наружу). \\| в ячейке экранирует разделитель. Таблица не может
начаться внутри абзаца - строка с "|" посреди текста остается текстом.
Содержимое `code` выводится буквально: разметка внутри него не разбирается.
Забор допускает до трех пробелов отступа; закрывающий - того же символа,
не короче открывающего, без текста после него. Незакрытый блок идет до конца
файла. В PDF блоки mermaid рисует локальный Mermaid CLI.
Вложенные списки, выравнивание колонок (:--:), жесткий перенос (два пробела в
конце строки) и таблицы без ведущего "|" не поддерживаются - при необходимости
дорабатывать конвертер, не менять формат исходника.
"""

import argparse
import base64
import datetime
import html
import json
import math
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable

DEFAULT_AUTHOR = "dwl"

# Порядок важен: сначала точные пути (дешевая проверка существования файла),
# потом PATH - страховка для нестандартных установок (snap, свой префикс).
# Flatpak сюда не попадает: он экспортирует не chromium, а org.chromium.Chromium
# через flatpak run - такую установку задают через MD_PDF_CHROME.
# Первым все равно идет MD_PDF_CHROME - см. find_chrome.
CHROME_CANDIDATES = (
    # macOS
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    # Linux
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/opt/google/chrome/chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
)
CHROME_COMMANDS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


def find_chrome() -> str:
    """Путь к Chrome: MD_PDF_CHROME -> типовые пути -> PATH. Пусто, если не нашли."""
    env = os.environ.get("MD_PDF_CHROME")
    if env:
        # which() пропускает абсолютный путь как есть, но дает задать
        # MD_PDF_CHROME=google-chrome именем команды
        return shutil.which(env) or env

    for path in CHROME_CANDIDATES:
        if pathlib.Path(path).exists():
            return path

    for name in CHROME_COMMANDS:
        found = shutil.which(name)
        if found:
            return found

    return ""


CHROME = find_chrome()

DEFAULT_CSS = """
@page { size: A4; margin: 18mm 17mm; }
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, "Helvetica Neue", Arial, sans-serif;
  font-size: 10.5pt; line-height: 1.45; color: #1c1e21;
  /* неразрывный дефис (nb_hyphen) делает длинную цепочку составных слов одним
     токеном: без этого она вылезает за поля страницы или за край ячейки */
  overflow-wrap: break-word;
}
h1 { font-size: 17pt; margin: 0 0 3mm; }
h2 { font-size: 13pt; margin: 5mm 0 2mm; page-break-after: avoid; }
h3 { font-size: 11.5pt; margin: 4mm 0 1.5mm; page-break-after: avoid; }
h4 { font-size: 10.5pt; margin: 3mm 0 1mm; page-break-after: avoid; }
p { margin: 1.5mm 0; }
ul, ol { margin: 1.5mm 0 2mm 5mm; }
li { margin: .8mm 0; page-break-inside: avoid; }
blockquote { margin: 2mm 0 2mm 3mm; padding-left: 3mm; border-left: 2px solid #bbb; color: #444; }
pre { background: #f4f4f4; padding: 2.5mm; margin: 2mm 0; font-size: 9pt; white-space: pre-wrap; page-break-inside: avoid; }
code { font-family: "SF Mono", Menlo, monospace; font-size: .92em; background: #f4f4f4; padding: 0 .3em; }
pre code { padding: 0; background: none; }
hr { border: none; border-top: 1px solid #ccc; margin: 4mm 0; }
table { border-collapse: collapse; margin: 2mm 0 3mm; font-size: 9.5pt; }
th, td { border: 1px solid #ccc; padding: 1.2mm 2mm; text-align: left; vertical-align: top; }
th { background: #f2f2f2; page-break-after: avoid; }
tr { page-break-inside: avoid; }
a { color: #1a5276; text-decoration: none; }
img { max-width: 100%; }
"""

PHONE_BREAK = "<!-- pagebreak -->"
PHONE_WIDTH_MM = 120
PHONE_MARGIN_X_MM = 8
PHONE_MARGIN_Y_MM = 9
PHONE_CONTENT_MM = PHONE_WIDTH_MM - 2 * PHONE_MARGIN_X_MM
PHONE_FONT_PT = 11
PHONE_WARN_MM = 500
PHONE_MAX_MM = 1000
PHONE_CSS = f"""
body {{
  font-family: Arial, sans-serif; font-size: {PHONE_FONT_PT}pt;
  line-height: 1.36; overflow-wrap: anywhere;
}}
section.phone-sheet {{ display: flow-root; width: {PHONE_CONTENT_MM}mm; }}
section.phone-sheet > h2:first-child {{ margin-top: 0; }}
h1 {{ font-size: 18pt; line-height: 1.2; }}
h2 {{ font-size: 14pt; }}
table {{ width: 100%; table-layout: fixed; font-size: 10.5pt; }}
pre, code, th, td {{ overflow-wrap: anywhere; }}
img.md-mermaid {{ max-height: none; }}
"""

# Стили --separators. Как и PHOTO_CSS, дописываются ПОСЛЕ используемого CSS.
# Черта под заголовком секции и тонкая черта над должностью: в многостраничном
# документе они держат ритм страницы лучше, чем одни отступы.
SEPARATORS_CSS = """
h2 {
  color: #1a5276;
  border-bottom: 1.2px solid #1a5276;
  padding-bottom: .8mm;
}
h4 {
  padding-top: 2mm;
  border-top: 1px solid #c9d4dc;
}
/* первый h4 сразу после h3 - без черты, иначе две линии подряд */
h3 + h4 { border-top: none; padding-top: 0; }
"""


# Стили --photo. Дописываются ПОСЛЕ используемого CSS (в том числе после
# пользовательского --css): флаг работает с чужими стилями без знания про
# класс, а кто хочет переопределить - пишет более специфичный селектор.
PHOTO_CSS = """
img.photo {{
  float: right;
  width: {width};
  height: {height};
  /* у фото на входе произвольные пропорции - без cover портрет растягивается */
  object-fit: cover;
  border-radius: 1.5mm;
  margin: 0 0 3mm 5mm;
  shape-outside: margin-box;
}}
"""


def resolve_photo(photo: pathlib.Path, src_dir: pathlib.Path) -> pathlib.Path:
    """Путь фото: как задан (абсолютный или от cwd), иначе от каталога исходника.
    Нет нигде - падаем до запуска Chrome, а не собираем PDF молча без фото."""
    for cand in (photo, src_dir / photo):
        if cand.is_file():
            resolved = cand.resolve()
            if '"' in str(resolved):
                # src вставляется в HTML-атрибут без эскейпа (embed_images ищет
                # src="([^"]+)" буквально) - кавычка в пути дала бы битый <img>
                sys.exit(f"кавычка в пути фото не поддерживается: {resolved} - переименуйте файл")
            return resolved
    sys.exit(f"нет файла фото: {photo} (искали от текущего каталога и рядом с исходником)")


# Экранированный бэктик вне кода не открывает его. Внутри кода слеш буквален.
INLINE_CODE_RE = re.compile(r"\\`|`([^`]+)`")


def inline(text: str) -> str:
    """Inline-разметка одной строки в HTML.

    Готовые фрагменты (содержимое `code`, собранные ссылки) прячутся в stash
    под сентинелы \\x02N\\x03 и возвращаются в самом конце. Это не украшение, а
    единственный способ не дать последующим regex залезть внутрь уже
    разобранного: без stash разметка внутри кода разбиралась повторно
    ("`[x](y)`" терял скобки и url), а autolink дописывал вторую ссылку внутрь
    href уже готовой первой.
    """
    # сентинелы, пришедшие из исходника, вычищаем: иначе чужой индекс подставит
    # не тот фрагмент, а несуществующий уронит скрипт с IndexError
    s = html.escape(text.replace("\x02", "").replace("\x03", ""))
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x02{len(stash) - 1}\x03"

    s = INLINE_CODE_RE.sub(
        lambda m: keep(f"<code>{m.group(1)}</code>") if m.group(1) is not None else m.group(0),
        s,
    )
    # Экранированные маркеры сохраняются буквально; код уже спрятан выше.
    s = re.sub(r"\\([*`_])", lambda m: keep(m.group(1)), s)
    # HTML-сущности из исходника (&nbsp; &mdash; &#8212; &#x2014;) markdown
    # пропускает как есть, а html.escape выше превратил их в "&amp;nbsp;" -
    # в PDF они печатались буквально (HR, 06.09.2026: опись вложения с &nbsp;
    # как отступом). Возвращаем только синтаксически валидные сущности и
    # только вне кода (он уже спрятан в stash и печатается буквально);
    # одиночный "&" в тексте и в URL остается экранированным.
    s = re.sub(r"&amp;(#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});", r"&\1;", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
    # \x02\x03 исключены из КАЖДОГО класса URL-символов ниже: сентинел кода,
    # попавший в адрес ("[x](https://e/`path`)"), иначе уезжает внутрь href и
    # разворачивается там в <code> - ссылка выглядит целой, а ведет в никуда.
    # Текст ссылки сентинел содержать может: "[`код`](url)" - нормальная
    # разметка, и <code> внутри метки корректен. А вот alt картинки - атрибут,
    # тег в нем недопустим, поэтому сентинелы исключены и оттуда.
    s = re.sub(r"!\[([^\]\x02\x03]*)\]\(([^)\s\x02\x03]+)\)", r'<img src="\2" alt="\1">', s)
    # собранную ссылку прячем целиком: иначе autolink ниже найдет URL внутри ее
    # текста и выдаст вложенный <a> - у части метки оказывался чужой адрес
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s\x02\x03]+)\)",
        lambda m: keep(f'<a href="{m.group(2)}">{m.group(1)}</a>'),
        s,
    )
    s = re.sub(r"(?<![\"'>=\w])(https?://[^\s<)\x02\x03]+)", r'<a href="\1">\1</a>', s)

    # разворачиваем по кругу: спрятанная ссылка может содержать сентинел кода
    for _ in range(len(stash) + 1):
        unstashed = re.sub(r"\x02(\d+)\x03", lambda m: stash[int(m.group(1))], s)
        if unstashed == s:
            break
        s = unstashed
    return s


FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
ANY_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def closes_fence(line: str, fence: str, *, allow_any_indent: bool = False) -> bool:
    """Закрывающий забор: тот же символ, не короче, после только пробелы/табы."""
    indent = r"\s*" if allow_any_indent else r" {0,3}"
    return re.fullmatch(
        rf"{indent}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", line
    ) is not None


def strip_html_comments(
    md: str, *, allow_any_indent: bool = True, phone: bool = False,
) -> tuple[str, int]:
    """Вырезает HTML-комментарии вне кода. Возвращает (текст, сколько вырезано).

    Автор исходника прячет в `<!-- ... -->` служебное, потому что ни один
    markdown-рендерер комментарии не показывает. Наш разбор их не знал и
    выводил абзацем - служебные заметки уезжали в документ, уходящий наружу.

    Код не трогаем: там комментарий - пример, а не заметка автора, и вырезать
    его значило бы испортить документацию. "Код" здесь определяется **теми же
    правилами вызывающего конвертера**, иначе защита оказывается уже обещанной:
    PPTX сохраняет прежние заборы с любым отступом, PDF задает предел в три
    пробела. Оба вида забора и inline-код защищены. Закрытие учитывает
    символ, длину забора и отсутствие текста после него. Первая версия
    этой функции резала по сегментам `^``` ... ^```` и молча съедала комментарий
    из блока с отступом, из `~~~`-забора и из одинарных бэктиков.
    """
    # Тот же разбор строк, что у md_to_html через splitlines(): CRLF и CR
    # не должны мешать закрытию забора перед служебным комментарием.
    md = md.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    total = 0
    fence: str | None = None   # открывающий забор целиком, пока блок не закрыт
    in_comment = False         # многострочный комментарий продолжается

    for line in md.split("\n"):
        m = (ANY_FENCE_RE if allow_any_indent else FENCE_RE).match(line)

        if fence is not None:            # внутри блока кода - отдаем как есть
            out.append(line)
            if closes_fence(line, fence, allow_any_indent=allow_any_indent):
                fence = None
            continue
        if m and not in_comment:         # забор открывается только вне комментария
            fence = m.group(1)
            out.append(line)
            continue
        if phone and not in_comment and line.rstrip() == PHONE_BREAK:
            out.append(PHONE_BREAK)
            continue

        # Inline-код прячем: `<!-- ... -->` в бэктиках - тоже пример, не заметка.
        stash: list[str] = []

        def keep(mo: re.Match) -> str:
            stash.append(mo.group(0))
            return f"\x00{len(stash) - 1}\x00"

        # Прячем то, где `<!--` - литерал, а не комментарий: inline-код и
        # ссылки (внутри url делимитер встречается и менять адрес нельзя).
        text = line
        if not in_comment:
            text = INLINE_CODE_RE.sub(
                lambda m: keep(m) if m.group(1) is not None else m.group(0), text
            )
            text = re.sub(r"\]\([^)\s]*\)", keep, text)

        i = 0
        while True:
            if in_comment:
                end = text.find("-->", i)
                if end == -1:
                    text = text[:i]
                    break
                text = text[:i] + text[end + 3:]
                in_comment = False
                continue
            start = text.find("<!--", i)
            if start == -1:
                break
            if start and text[start - 1] == "\\":   # \<!-- - экранированный литерал
                i = start + 4
                continue
            total += 1
            end = text.find("-->", start + 4)
            if end == -1:
                text = text[:start]
                in_comment = True
                break
            text = text[:start] + text[end + 3:]
            i = start

        # Разворачиваем по кругу: спрятанная ссылка может содержать сентинел
        # спрятанного до нее inline-кода (тот же прием, что в inline() ниже).
        for _ in range(len(stash) + 1):
            grown = text
            for idx, chunk in enumerate(stash):
                grown = grown.replace(f"\x00{idx}\x00", chunk)
            if grown == text:
                break
            text = grown
        out.append(text)

    return "\n".join(out), total


def md_to_html(
    md: str, *, render_mermaid: Callable[[str], str] | None = None, phone: bool = False,
) -> tuple[str, str]:
    """Возвращает (title из первого H1 или '', html-тело).

    Без render_mermaid общие потребители разбирают Mermaid как код.
    """
    md, stripped = strip_html_comments(md, allow_any_indent=False, phone=phone)
    if stripped:
        print(f"md-pdf: вырезано HTML-комментариев: {stripped} "
              f"(в документ они не попадают)", file=sys.stderr)
    lines = md.splitlines()
    # пропустить YAML-frontmatter
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                lines = lines[i + 1 :]
                break

    title = ""
    out: list[str] = []
    mode = ""  # "", "ul", "ol", "quote", "pre", "mermaid", "table", "p"
    diagram: list[str] = []
    fence = ""  # открывающий забор целиком: символ и длина
    tbl: list[str] = []   # сырые строки таблицы - до валидации
    para: list[str] = []  # сырые строки абзаца - до склейки
    # Продолжение нумерации между фрагментами (решение пользователя,
    # 21.09.2026): списки НЕ склеиваются - каждый фрагмент остается своим
    # <ol>. Если первый номер фрагмента в исходнике не 1, это продолжение
    # предыдущего нумерованного списка ДОКУМЕНТА (что стоит между ними -
    # абзац, код, цитата, заголовок - значения не имеет): start считается как
    # start предыдущего плюс число его пунктов, а не берется из исходника -
    # вставленный в предыдущий фрагмент пункт сдвигает продолжение. Предыдущего
    # списка нет вовсе - start берется буквально из исходника.
    prev_ol_start: int | None = None  # start последнего закрытого в документе <ol>
    prev_ol_count = 0                 # число его пунктов
    cur_ol_start = 0                  # start открытого сейчас <ol>
    cur_ol_count = 0                  # число его пунктов до сих пор

    def split_row(row: str) -> list[str]:
        """Ячейки строки таблицы: снимает ровно один крайний |, уважает \\|.

        Экранирование разбирается подменой на сентинелы, а не через lookbehind
        (?<!\\): тот смотрит только на один предыдущий символ и на входе
        "\\\\|" (литерал бэкслеша + НАСТОЯЩИЙ разделитель) ошибочно склеивал
        соседние ячейки. После подмены любой оставшийся | - разделитель.
        """
        s = row.strip()
        if s.startswith("|"):
            s = s[1:]
        s = s.replace("\\\\", "\x00").replace("\\|", "\x01")
        if s.endswith("|"):
            s = s[:-1]
        return [
            c.replace("\x01", "|").replace("\x00", "\\").strip() for c in s.split("|")
        ]

    def is_delim_row(cells: list[str]) -> bool:
        """Строка-разделитель GFM: только ячейки вида ---, :--, --:, :-:."""
        return bool(cells) and all(re.fullmatch(r":?-+:?", c) for c in cells)

    def flush_table() -> None:
        """Буфер tbl -> <table>, но только если это валидная GFM-таблица.

        Валидность определяет ВТОРАЯ строка: она обязана быть разделителем и
        совпадать с шапкой по числу ячеек. Иначе блок - не таблица (формула
        |x|, текст с чертой), и строки уходят ОДНИМ абзацем: молча терять их
        нельзя, а разбивать по строкам - значит ломать мягкий перенос.
        """
        rows = [split_row(r) for r in tbl]
        if len(rows) < 2 or not is_delim_row(rows[1]) or len(rows[0]) != len(rows[1]):
            out.append(f"<p>{inline(' '.join(r.strip() for r in tbl))}</p>")
            return
        header = rows[0]
        width = len(header)
        out.append("<table>")
        out.append("<tr>" + "".join(f"<th>{inline(c)}</th>" for c in header) + "</tr>")
        # разделитель отсеиваем ПО ПОЗИЦИИ (строка 1), а не по виду строки:
        # иначе легитимная ячейка-прочерк "| - |" исчезает из документа
        for cells in rows[2:]:
            if len(cells) > width:
                # лишние ячейки НЕ отбрасываем: молча потерянный текст в
                # документе, ушедшем заказчику, хуже склейки в последней
                # колонке. Про расхождение с шапкой предупреждаем в stderr
                extra = cells[width - 1 :]
                print(
                    f"warning: строка таблицы шире шапки ({len(cells)} > {width}); "
                    f"лишнее склеено в последнюю колонку: {' | '.join(extra)}",
                    file=sys.stderr,
                )
                # inline() применяем к каждой бывшей ячейке ОТДЕЛЬНО и только
                # потом склеиваем: иначе разметка, разорванная границей ячеек
                # ("| [текст | ](url) |"), после склейки соберется и подменит
                # содержимое - в документе появится ссылка, которой не было
                done = [inline(c) for c in cells[: width - 1]]
                done.append(" ".join(inline(c) for c in extra))
            else:
                done = [inline(c) for c in cells + [""] * (width - len(cells))]
            out.append("<tr>" + "".join(f"<td>{c}</td>" for c in done) + "</tr>")
        out.append("</table>")

    def flush_para() -> None:
        """Склеенный абзац. inline() применяется ПОСЛЕ склейки - иначе разметка,
        разорванная переносом строки (**bold\\ntext**), не соберется обратно."""
        if para:
            out.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()

    def close() -> None:
        nonlocal mode, prev_ol_start, prev_ol_count
        if mode == "ul":
            out.append("</ul>")
        elif mode == "ol":
            out.append("</ol>")
            prev_ol_start, prev_ol_count = cur_ol_start, cur_ol_count
        elif mode == "quote":
            out.append("</blockquote>")
        elif mode == "pre":
            out.append("</code></pre>")
        elif mode == "table":
            flush_table()
            tbl.clear()
        elif mode == "p":
            flush_para()
        mode = ""

    for raw in lines:
        line = raw.rstrip()
        if mode == "mermaid":
            if closes_fence(raw, fence):
                out.append(render_mermaid("\n".join(diagram)))
                diagram.clear()
                mode = ""
            else:
                diagram.append(raw)
            continue
        if mode == "pre":
            if closes_fence(raw, fence):
                out.append("</code></pre>")
                mode = ""
            else:
                out.append(html.escape(raw))
            continue
        m = FENCE_RE.match(raw)
        if m:
            close()
            fence = m.group(1)
            language = raw[m.end():].split(maxsplit=1)
            if render_mermaid and language and language[0].lower() == "mermaid":
                mode = "mermaid"
            else:
                out.append("<pre><code>")
                mode = "pre"
            continue
        if not line:
            close()
            continue
        if phone and line == PHONE_BREAK:
            close()
            out.append(PHONE_BREAK)
            continue
        m = re.match(r"(#{1,4}) (.*)", line)
        if m:
            close()
            level = len(m.group(1))
            text = m.group(2).strip()
            if level == 1 and not title:
                title = text
            out.append(f"<h{level}>{inline(text)}</h{level}>")
        elif re.fullmatch(r"-{3,}", line.strip()):
            close()
            out.append("<hr>")
        elif mode != "p" and line.lstrip().startswith("|"):
            # таблица не может прервать абзац (так же в GFM): иначе строка
            # вида "|x| - модуль числа" посреди текста рвала бы его на куски
            if mode != "table":
                close()
                mode = "table"
            tbl.append(line)
        elif line.startswith("- ") or line.startswith("* "):
            if mode != "ul":
                close()
                out.append("<ul>")
                mode = "ul"
            out.append(f"<li>{inline(line[2:])}</li>")
        elif re.match(r"\d+\.(?: |$)", line):  # пустой пункт "2." - тоже пункт, иначе он выпадает из счета старта
            num = int(re.match(r"(\d+)\.(?: |$)", line).group(1))
            if mode != "ol":
                close()
                if num == 1:
                    start = 1
                elif prev_ol_start is not None:
                    start = prev_ol_start + prev_ol_count  # считаем, не берем из исходника
                else:
                    start = num  # нет предыдущего списка - буквально как в исходнике
                out.append("<ol>" if start == 1 else f'<ol start="{start}">')
                mode = "ol"
                cur_ol_start, cur_ol_count = start, 0
            cur_ol_count += 1
            text = re.sub(r"^\d+\.(?: |$)", "", line)
            out.append(f"<li>{inline(text)}</li>")
        elif line.startswith("> "):
            if mode != "quote":
                close()
                out.append("<blockquote>")
                mode = "quote"
            out.append(f"<p>{inline(line[2:])}</p>")
        else:
            # мягкий перенос: копим сырые строки, склеиваем и размечаем в flush_para
            if mode != "p":
                close()
                mode = "p"
            para.append(line.strip())
    if mode == "mermaid":
        raise RuntimeError("незакрытый блок Mermaid")
    close()
    return title, "\n".join(out)


NB_HYPHEN = "\u2011"
# Буква - любая юникодная (кроме цифры и подчеркивания): "cafe-bar" и
# "наукові-дослідження" ломались бы ровно так же, как русское составное слово.
_LETTER = r"[^\W\d_]"
# Замена идет ПО ЦЕЛОМУ ТОКЕНУ, а не по одному дефису: "john-smith@example.com"
# и "example.com/a-b" - машинно значимые строки, подменять в них символ нельзя.
# Токен под замену - слово из букв с дефисами, вокруг могут быть только знаки
# препинания и html-сущности (кавычки после html.escape); @ / \ исключены явно.
_TOKEN_RE = re.compile(r"\S+")
_ENTITY_RE = re.compile(r"&\w+;")
_AFFIX = r"[^\s\w@/\\]*"
_WORD_TOKEN_RE = re.compile(rf"{_AFFIX}{_LETTER}+(?:-{_LETTER}+)+{_AFFIX}")
_WORD_HYPHEN_RE = re.compile(rf"(?<={_LETTER})-(?={_LETTER})")
_TAG_OR_TEXT_RE = re.compile(r"<[^>]*>|[^<]+")
_SKIP_TAG_RE = re.compile(r"</?\s*(?:code|pre|a)\b", re.I)


def nb_hyphen(body: str) -> str:
    """Дефис внутри слова -> неразрывный U+2011 (только в видимом тексте).

    Chrome рвет строку по обычному дефису, и потребитель PDF (извлечение
    текста, конвертация в docx) читает дефис в конце строки как след переноса
    и выбрасывает его: "инженер-исследователь" приезжает "инженерисследователь".
    Сам символ в текстовом слое при этом есть - теряется он при склейке строк,
    поэтому лечится не CSS, а символом, по которому строка не рвется вовсе.

    Что НЕ трогается и почему - три уровня отсечения:

    1. внутренности тегов и содержимое <code>/<pre>/<a>. Под шаблон
       "буква-буква" попадают и href (".../claude-toolkit" - битая ссылка), и
       код ("--no-ner" - некопируемая команда). <a> целиком, а не только href:
       autolink кладет адрес и в атрибут, и в видимый текст, а из PDF копируют
       именно видимое;
    2. токен, в котором есть что-то кроме букв, дефисов и обрамляющей
       пунктуации. Так отсекаются почта ("john-smith@example.com" - подмена
       дает другой адрес), домен и путь без протокола, номера ("2019-2024");
    3. одиночное тире между пробелами - оно и так не внутри слова.

    Вызывается из пайплайна PDF, а не из md_to_html: разбор общий с md-docx.py,
    а docx редактируют в Word - там дефис не теряется, и подменять его
    неразрывным незачем.

    Остаточное, названное явно:

    - дефис на границе разметки ("инженер-**исследователь**") не лечится:
      буквы по разные стороны тега лежат в разных чанках, и токен целиком не
      виден. Исходный дефект там остается - это пропуск, не порча;
    - токен из одних букв, который на самом деле машинный ("ru-RU", "data-test"
      в тексте без обратных кавычек), отличить от обычного слова нечем;
    - длинная цепочка ("event-driven-microservice-...") становится неразрывной
      целиком. Страховка - overflow-wrap в DEFAULT_CSS; с пользовательским
      --css ее нет;
    - глиф U+2011 есть не в каждом шрифте. Chrome обычно подставляет его из
      фолбэка, но на голом окружении без такого шрифта возможен пустой
      прямоугольник.
    """

    def swap(text: str) -> str:
        out: list[str] = []
        pos = 0
        for m in _TOKEN_RE.finditer(text):
            tok = m.group()
            out.append(text[pos:m.start()])
            core = _ENTITY_RE.sub("", tok)
            out.append(_WORD_HYPHEN_RE.sub(NB_HYPHEN, tok)
                       if _WORD_TOKEN_RE.fullmatch(core) else tok)
            pos = m.end()
        out.append(text[pos:])
        return "".join(out)

    out: list[str] = []
    depth = 0
    for m in _TAG_OR_TEXT_RE.finditer(body):
        chunk = m.group()
        if chunk.startswith("<"):
            if _SKIP_TAG_RE.match(chunk):
                depth = max(0, depth - 1) if chunk.startswith("</") else depth + 1
            out.append(chunk)
        else:
            out.append(chunk if depth else swap(chunk))
    return "".join(out)


def embed_images(body: str, base: pathlib.Path) -> str:
    """Локальные <img src> заменяет на base64 data-URI (file:// в печать не попадет)."""

    def repl(m: re.Match) -> str:
        src = m.group(1)
        if src.startswith(("http://", "https://", "data:")):
            return m.group(0)
        p = (base / src).resolve()
        if not p.exists():
            return m.group(0)
        ext = p.suffix.lstrip(".").lower().replace("jpg", "jpeg")
        b64 = base64.b64encode(p.read_bytes()).decode()
        return m.group(0).replace(src, f"data:image/{ext};base64,{b64}")

    return re.sub(r'<img[^>]+src="([^"]+)"', repl, body)


# Полезная ширина штатного A4 - 176 мм. Высота ограничена полями,
# чтобы даже высокая схема целиком помещалась на одной странице.
MERMAID_HEIGHT_MM = 255
MERMAID_CSS = f"""
img.md-mermaid {{
  display: block; clear: both; max-width: 100%; height: auto;
  max-height: {MERMAID_HEIGHT_MM}mm; object-fit: contain;
  break-inside: avoid; margin: 2mm auto;
}}
"""


def svg_font_sizes(node: ET.Element) -> list[str]:
    """Оценка по атрибутам SVG и правилам CSS, без вычисления каскада."""
    classes = {name for el in node.iter() for name in el.get("class", "").split()}
    sizes = []

    def declarations(css):
        for declaration in css.split(";"):
            name, sep, value = declaration.partition(":")
            if sep and name.strip().lower() == "font-size":
                sizes.append(value.lower().split("!", 1)[0].strip())

    for el in node.iter():
        if "font-size" in el.attrib:
            sizes.append(el.attrib["font-size"].strip())
        if "style" in el.attrib:
            declarations(el.attrib["style"])
        if el.tag.rsplit("}", 1)[-1] == "style":
            selectors = ""
            # Каждая итерация начинается у очередной скобки и доходит до
            # следующей скобки или конца CSS, включая незакрытый фрагмент.
            css = re.sub(r"/\*.*?\*/", "", el.text or "", flags=re.S)
            for rule in re.finditer(r"([^{}]*)([{}]|$)", css):
                if rule[2] == "{":
                    selectors = rule[1]
                elif rule[2] == "}" and selectors:
                    # Отбрасываем правило, только если все простые селекторы
                    # требуют класс, которого нет в SVG. Сложные сохраняем.
                    if not (re.fullmatch(r"[\w\s#.*,>+~-]+", selectors)
                            and all(set(re.findall(r"\.([\w-]+)", selector)) - classes
                                    for selector in selectors.split(","))):
                        declarations(rule[1])
                    selectors = ""
    return sizes


def mermaid_image(source: str, work: pathlib.Path, number: int,
                  *, custom_css: bool, phone: bool = False) -> str:
    """Mermaid -> автономное SVG-изображение для HTML."""
    from toolkit_mermaid import MERMAID_MAX_UPSCALE, mermaid_print_source, mermaid_profile

    mmdc = shutil.which("mmdc")
    if not mmdc:
        raise RuntimeError("не найден mmdc. Установите Mermaid CLI и добавьте его в PATH")
    root = pathlib.Path(os.environ.get("AI_TOOLKIT_PROJECT_ROOT")
                        or pathlib.Path(__file__).resolve().parents[1])
    config = mermaid_profile(root, light=True)
    if not config.is_file():
        raise RuntimeError(f"не найден светлый профиль Mermaid: {config}")

    diagram = work / f"mermaid-{number}.mmd"
    image = diagram.with_suffix(".svg")
    puppeteer = work / "puppeteer.json"
    puppeteer.write_text(json.dumps({
        "executablePath": str(pathlib.Path(CHROME).absolute()),
        "userDataDir": str(work / "mermaid-chrome"),
        # Локальная страница CLI открывается с диска; HTTP(S) направлен
        # на недоступный локальный прокси, в том числе для IP-адресов.
        "args": ["--disable-background-networking", "--disable-quic",
                 "--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=<-loopback>"],
    }), encoding="utf-8")
    diagram.write_text(mermaid_print_source(source), encoding="utf-8")
    try:
        # CLI может включить в диагностику исходный текст схемы.
        subprocess.run(
            [str(pathlib.Path(mmdc).absolute()), "-i", str(diagram), "-o", str(image),
             "-c", str(config.absolute()),
             "-p", str(puppeteer), "-b", "transparent"],
            check=True, capture_output=True, timeout=60, cwd=work,
        )
        svg = image.read_bytes()
        node = ET.fromstring(svg)
        _, _, width, height = map(float, node.attrib["viewBox"].split())
        if (node.tag != "{http://www.w3.org/2000/svg}svg"
                or node.get("aria-roledescription") == "error"
                or not all(math.isfinite(x) and x > 0 for x in (width, height))
                or not any(el.tag.rsplit("}", 1)[-1] in ("text", "foreignObject")
                           and "".join(el.itertext()).strip() for el in node.iter())):
            raise ValueError("нет непустой SVG-схемы с подписями")
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"mmdc завершился с кодом {exc.returncode}. "
                           "Проверьте синтаксис схемы и запуск Chrome") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("mmdc не завершил отрисовку за 60 с") from exc
    except (OSError, ET.ParseError, KeyError, ValueError) as exc:
        raise RuntimeError("mmdc не создал пригодную SVG-схему с подписями") from exc

    # Оценка для штатной страницы. Для чужого CSS и диаграмм с HTML-подписями
    # итоговый размер зависит от верстки, поэтому предупреждаем явно.
    sizes = svg_font_sizes(node)
    fonts = [float(size.removesuffix("px")) for size in sizes
             if re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:px)?", size)]
    if phone:
        # На телефонном листе высота следует за схемой, ограничения A4 нет.
        scale = PHONE_CONTENT_MM * 96 / 25.4 / width
        image_width = f"{PHONE_CONTENT_MM}mm"
        min_font_px = PHONE_FONT_PT * 96 / 72
    else:
        scale = min(MERMAID_MAX_UPSCALE, 176 * 96 / 25.4 / width,
                    MERMAID_HEIGHT_MM * 96 / 25.4 / height)
        image_width = f"{width * MERMAID_MAX_UPSCALE}px"
        min_font_px = 14
    if (custom_css or not fonts or len(fonts) != len(sizes)
            or any(el.tag.rsplit("}", 1)[-1] == "foreignObject" for el in node.iter())
            or min(fonts) * scale < min_font_px):
        print(f"warning: Mermaid {number}: проверьте размер подписей в PDF, "
              "они могут быть мельче основного текста", file=sys.stderr)
    data = base64.b64encode(svg).decode("ascii")
    return (f'<img class="md-mermaid" alt="Схема {number}" '
            f'style="width: {image_width}" '
            f'src="data:image/svg+xml;base64,{data}">')


def check_phone_page_count(pdf: bytes, expected: int) -> None:
    # У Skia корень дерева страниц - незапакованный /Pages без /Parent.
    # /Count включает все листья, даже если промежуточных узлов несколько.
    counts = []
    for node in re.finditer(rb"(?m)^\d+ 0 obj\s*<<\s*/Type\s*/Pages\b([^>]*)>>", pdf):
        fields = node[1]
        if not re.search(rb"/Parent\b", fields):
            count = re.search(rb"/Count\s+(\d+)\b", fields)
            if count:
                counts.append(int(count[1]))
    if len(counts) != 1:
        raise RuntimeError("не удалось проверить число страниц телефонного PDF")
    if counts[0] != expected:
        raise RuntimeError(f"страниц {counts[0]}, ожидалось {expected}. Проверьте разрывы и верстку")


def add_author(pdf: bytes, author: str) -> bytes:
    """Дописывает /Author в Info-словарь инкрементальным обновлением PDF.

    Chrome (Skia) пишет только Title/Creator/Producer/даты. Рассчитано на
    классическую структуру (trailer + xref-таблица); если структура другая -
    возвращает PDF без изменений.
    """
    t = re.search(
        rb"trailer\s*<<(.*?)>>\s*startxref\s+(\d+)\s+%%EOF\s*$", pdf[-2048:], re.S
    )
    info_ref = re.search(rb"/Info (\d+) \d+ R", t.group(1)) if t else None
    if not (t and info_ref):
        return pdf
    num = int(info_ref.group(1))
    obj = re.search(rb"(?s)(?:^|\n)%d 0 obj\s*(<<.*?>>)\s*endobj" % num, pdf)
    size = re.search(rb"/Size (\d+)", t.group(1))
    root = re.search(rb"/Root (\d+ \d+ R)", t.group(1))
    if not (obj and size and root):
        return pdf

    # hex-строка UTF-16BE с BOM (как Skia пишет /Title) - не-ASCII корректен,
    # экранирование не нужно
    hexstr = b"<FEFF" + author.encode("utf-16-be").hex().upper().encode() + b">"
    new_dict = obj.group(1)[:-2] + b"\n/Author " + hexstr + b">>"
    out = pdf if pdf.endswith(b"\n") else pdf + b"\n"
    obj_off = len(out)
    out += b"%d 0 obj\n" % num + new_dict + b"\nendobj\n"
    xref_off = len(out)
    out += b"xref\n%d 1\n%010d 00000 n \n" % (num, obj_off)
    out += (
        b"trailer\n<</Size " + size.group(1)
        + b"\n/Root " + root.group(1)
        + b"\n/Info %d 0 R" % num
        + b"\n/Prev " + t.group(2)
        + b">>\nstartxref\n%d\n%%%%EOF\n" % xref_off
    )
    return out


# --- Печать через CDP -------------------------------------------------------
# Раньше печатали CLI-флагом --print-to-pdf. Он не умеет колонтитулы вовсе:
# кастомный header/footer есть только у Page.printToPDF, а CSS-обходов нет -
# Chrome не поддерживает margin-боксы @page (@bottom-center и counters).
# Мини-клиент CDP - тот же, что в chrome-cookies.py (websocket RFC 6455 на
# голых сокетах, без внешних зависимостей); скрипты канона самодостаточны.

def _ws_connect(url: str, timeout: float = 300.0) -> socket.socket:
    m = re.match(r"ws://([^:/]+):(\d+)(/.*)", url)
    if not m:
        raise RuntimeError(f"неожиданный ws-url: {url}")
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    s = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(
        (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            raise RuntimeError("ws handshake: соединение закрыто")
        resp += chunk
    if b" 101 " not in resp.split(b"\r\n", 1)[0]:
        raise RuntimeError("ws handshake: upgrade отклонен")
    return s


def _ws_send(s: socket.socket, payload: bytes, opcode: int = 0x1) -> None:
    mask = os.urandom(4)
    ln = len(payload)
    hdr = bytes([0x80 | opcode])
    if ln < 126:
        hdr += bytes([0x80 | ln])
    elif ln < 65536:
        hdr += bytes([0x80 | 126]) + ln.to_bytes(2, "big")
    else:
        hdr += bytes([0x80 | 127]) + ln.to_bytes(8, "big")
    s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def _ws_recv_exact(s: socket.socket, n: int) -> bytes:
    # список + join, а не buf += chunk: PDF приезжает одним кадром в десятки
    # мегабайт, и конкатенация в цикле дает квадратичное копирование
    parts, got = [], 0
    while got < n:
        chunk = s.recv(min(1 << 20, n - got))
        if not chunk:
            raise RuntimeError("ws: соединение закрыто")
        parts.append(chunk)
        got += len(chunk)
    return b"".join(parts)


def _ws_recv_msg(s: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        h = _ws_recv_exact(s, 2)
        fin, opcode = h[0] & 0x80, h[0] & 0x0F
        ln = h[1] & 0x7F
        if ln == 126:
            ln = int.from_bytes(_ws_recv_exact(s, 2), "big")
        elif ln == 127:
            ln = int.from_bytes(_ws_recv_exact(s, 8), "big")
        if h[1] & 0x80:
            mask = _ws_recv_exact(s, 4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(_ws_recv_exact(s, ln)))
        else:
            payload = _ws_recv_exact(s, ln)
        if opcode == 0x9:
            _ws_send(s, payload, opcode=0xA)
            continue
        if opcode == 0xA:
            # unsolicited Pong разрешен RFC 6455 и приходить может в любой
            # момент, в том числе между фрагментами. Без этой ветки он попадал
            # бы в данные и ронял json.loads (и обрывал сборку фрагментов).
            continue
        if opcode == 0x8:
            raise RuntimeError("ws: закрыто со стороны Chrome")
        chunks.append(payload)
        if fin:
            return b"".join(chunks)


def _cdp(s: socket.socket, msg_id: int, method: str, params: dict | None = None) -> dict:
    _ws_send(s, json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode())
    while True:
        msg = json.loads(_ws_recv_msg(s))
        if msg.get("id") == msg_id:
            if "error" in msg:
                raise RuntimeError(f"CDP {method}: {msg['error']}")
            return msg.get("result", {})


LOAD_TIMEOUT = 30.0    # сколько ждем полной загрузки документа перед печатью
PRINT_TIMEOUT = 300.0  # сколько ждем сам PDF: на длинном документе это минуты

FOOTER_STYLE = ("font-size:8px;color:#7a7a7a;width:100%;padding:0 15mm;"
                # box-sizing обязателен: стили страницы в шаблон колонтитула не
                # наследуются, и при content-box ширина стала бы 100%+30mm,
                # а "центр" уехал бы вправо на половину падинга
                "box-sizing:border-box;"
                "font-family:-apple-system,Helvetica,Arial,sans-serif;")


def expand_placeholders(tpl: str, today: str) -> str:
    """{page}/{pages}/{date} -> подстановки Chrome и текущая дата.

    Chrome подставляет номера сам, но только в спаны с классами pageNumber и
    totalPages; писать их руками - лишняя церемония для вызывающего.

    Пользовательский текст экранируется ДО подстановки: колонтитул объявлен
    текстом, а не разметкой, и "<b>черновик</b>" должен напечататься как есть,
    а не сломать оболочку шаблона.
    """
    return (html.escape(tpl)
            .replace("{page}", '<span class="pageNumber"></span>')
            .replace("{pages}", '<span class="totalPages"></span>')
            .replace("{date}", html.escape(today)))


def print_params(header: str = "", footer: str = "") -> dict:
    """Параметры Page.printToPDF. Вынесено отдельно, чтобы проверять на входах,
    а не грепом по исходнику.

    Поля и размер берем из @page используемого CSS (preferCSSPageSize): без
    флагов PDF обязан остаться таким же, каким был на прежней CLI-печати.
    Бриф предлагал задавать marginTop/marginBottom числами - тогда результат
    разошелся бы с текущими документами, а колонтитул и так рисуется внутри
    поля страницы (18 мм по умолчанию, запаса хватает).
    """
    params = {
        "printBackground": True,
        "preferCSSPageSize": True,
        "displayHeaderFooter": bool(header or footer),
    }
    if params["displayHeaderFooter"]:
        # пустой шаблон Chrome подменяет своим дефолтом (URL документа и
        # системная дата), поэтому отсутствующую половину гасим пустым спаном
        params["headerTemplate"] = _tpl(header)
        params["footerTemplate"] = _tpl(footer)
    return params


def _tpl(text: str) -> str:
    # nb_hyphen и здесь: колонтитул Chrome печатает отдельно от body, мимо
    # общей сборки, - без этого "научно-исследовательский" в шапке теряет
    # дефис на каждой странице
    return (f'<div style="{FOOTER_STYLE}text-align:center">{nb_hyphen(text)}</div>'
            if text else "<span></span>")


def fit_phone_sheets(s: socket.socket) -> None:
    """Замерить каждый лист после загрузки и задать его физический размер."""
    layout = _cdp(s, 2, "Runtime.evaluate", {
        "expression": """
            Array.from(document.querySelectorAll('section.phone-sheet'), sheet => [
                sheet.getBoundingClientRect().height,
                sheet.scrollWidth > sheet.clientWidth + 1,
                Array.from(sheet.querySelectorAll('img')).some(img => !img.naturalWidth)
            ])
        """,
        "returnByValue": True,
    })
    sheets = layout.get("result", {}).get("value")
    if not sheets:
        raise RuntimeError("Chrome не смог измерить телефонные листы")
    rules = []
    for number, (pixels, overflow, broken_image) in enumerate(sheets, 1):
        if pixels <= 0:
            raise RuntimeError(f"телефонный лист {number} пуст")
        if overflow:
            raise RuntimeError(f"содержимое листа {number} выходит за ширину {PHONE_CONTENT_MM} мм")
        if broken_image:
            raise RuntimeError(f"на телефонном листе {number} не загрузилось изображение")
        # Миллиметр запаса учитывает округление Chrome при печати.
        height = math.ceil(pixels * 25.4 / 96) + 2 * PHONE_MARGIN_Y_MM + 1
        split_hint = f"Разделите лист строкой {PHONE_BREAK}"
        if height > PHONE_MAX_MM:
            raise RuntimeError(f"телефонный лист {number}: {height} мм, предел {PHONE_MAX_MM} мм. "
                               + split_hint)
        if height > PHONE_WARN_MM:
            print(f"warning: телефонный лист {number} длиннее {PHONE_WARN_MM} мм "
                  f"({height} мм). {split_hint} для удобства чтения", file=sys.stderr)
        rules.append(f"@page phone-{number} {{ size: {PHONE_WIDTH_MM}mm {height}mm; "
                     f"margin: {PHONE_MARGIN_Y_MM}mm {PHONE_MARGIN_X_MM}mm; }}")
    # Разные имена страниц сами задают разрыв между соседними секциями.
    css = "\n".join(rules)
    result = _cdp(s, 3, "Runtime.evaluate", {
        "expression": "document.head.appendChild(document.createElement('style')).textContent = "
                      + json.dumps(css),
    })
    if "exceptionDetails" in result:
        raise RuntimeError("Chrome не смог задать размеры телефонных листов")


def cdp_print(chrome: str, html_path: pathlib.Path,
              header: str = "", footer: str = "", *, phone: bool = False) -> bytes:
    """html -> байты PDF через headless Chrome и Page.printToPDF."""
    with tempfile.TemporaryDirectory() as profile:
        # stderr в файл, а не в PIPE: трубу никто не вычитывает во время
        # ожидания, и болтливый Chrome (verbose-логи, ошибки D-Bus) забил бы
        # ее буфер и встал бы намертво. Из файла причину падения читаем так же
        err_path = pathlib.Path(profile) / "chrome-stderr.log"
        err_file = err_path.open("wb")
        proc = subprocess.Popen(
            [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars",
             "--remote-debugging-port=0", f"--user-data-dir={profile}",
             "--no-first-run", html_path.as_uri()],
            stdout=subprocess.DEVNULL, stderr=err_file,
        )
        try:
            # порт Chrome пишет в файл профиля; --remote-debugging-port=0 просит
            # свободный порт, поэтому заранее он неизвестен
            port_file = pathlib.Path(profile) / "DevToolsActivePort"
            for _ in range(100):
                if port_file.exists() and port_file.read_text().strip():
                    break
                if proc.poll() is not None:
                    # Chrome упал сразу (sandbox, policy, неизвестный флаг) -
                    # ждать 10 секунд и жаловаться на отсутствие файла порта
                    # значит прятать настоящую причину
                    err_file.flush()
                    err = err_path.read_bytes().decode(errors="replace").strip()
                    raise RuntimeError(
                        f"Chrome завершился сразу (код {proc.returncode}): "
                        f"{err[-500:] or 'без вывода'}")
                time.sleep(0.1)
            else:
                raise RuntimeError("Chrome не открыл DevToolsActivePort за 10 с")
            port = int(port_file.read_text().splitlines()[0])

            page = None
            for _ in range(50):
                # свой opener без прокси: системный HTTP_PROXY увел бы запрос
                # к 127.0.0.1 в прокси, и discovery падал бы в корпоративной сети
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
                        targets = json.load(r)
                except (OSError, ValueError):
                    # порт уже записан, но слушатель еще не поднялся - это
                    # штатная гонка старта, а не отказ: пробуем снова
                    time.sleep(0.1)
                    continue
                page = next((x for x in targets if x.get("type") == "page"
                             and x.get("url", "").startswith("file:")), None)
                if page:
                    break
                time.sleep(0.1)
            if not page:
                raise RuntimeError("CDP: вкладка с документом не найдена")

            s = _ws_connect(page["webSocketDebuggerUrl"])
            try:
                # Ждем полной загрузки (шрифты, картинки) И непустой верстки.
                # Молча печатать по истечении ожидания нельзя: недогруженный
                # документ дает пустой PDF, а вызывающий видит бодрое "ok" -
                # поймано на длинном документе, где 5 секунд не хватало.
                # Дедлайн по часам: считать итерации нельзя - каждая делает
                # сетевой вызов неизвестной длительности, и "300 раз по 0.1 с"
                # не равно 30 секундам.
                deadline = time.monotonic() + LOAD_TIMEOUT
                # На время ожидания ставим сокету КОРОТКИЙ таймаут: с общим
                # (300 с, он нужен самой печати) один зависший Runtime.evaluate
                # висел бы впятеро дольше заявленного дедлайна, а проверка
                # времени делается только между вызовами
                s.settimeout(5.0)
                if phone:
                    _cdp(s, 4, "Emulation.setEmulatedMedia", {"media": "print"})
                i = 0
                while True:
                    # fonts.ready обязателен: на лениво загружаемом @font-face
                    # печать по одному readyState уходит на fallback-шрифте, а
                    # это другие метрики, переносы и разбиение на страницы
                    r = _cdp(s, 100 + i, "Runtime.evaluate", {
                        # fonts.ready, а не fonts.status: статус означает лишь
                        # "сейчас ничего не грузится" и бывает loaded после
                        # ошибки, а promise разрешается после перерасчета верстки
                        "expression": "(document.fonts ? document.fonts.ready : Promise.resolve())"
                                      ".then(() => 'loaded|' + document.readyState + '|' +"
                                      " (document.body ? document.body.scrollHeight : 0))",
                        "awaitPromise": True,
                        "returnByValue": True})
                    fonts, state, height = (
                        str(r.get("result", {}).get("value", "")).split("|") + ["", "", ""])[:3]
                    if (fonts == "loaded" and state == "complete"
                            and height.isdigit() and int(height) > 0):
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError(
                            f"документ не загрузился за {LOAD_TIMEOUT:.0f} с "
                            f"(readyState={state!r}, шрифты={fonts!r}) - печать "
                            f"отменена, чтобы не выдать пустой PDF за готовый")
                    i += 1
                    time.sleep(0.1)
                if phone:
                    fit_phone_sheets(s)
                s.settimeout(PRINT_TIMEOUT)   # печать большого документа - минуты
                res = _cdp(s, 1, "Page.printToPDF", print_params(header, footer))
            finally:
                s.close()
            return base64.b64decode(res["data"])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()      # без reap остается zombie в долгоживущем процессе
            err_file.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="markdown -> PDF через Chrome headless")
    ap.add_argument("src", type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path, default=None)
    ap.add_argument("--phone", action="store_true", help=f"листы для телефона, разрыв {PHONE_BREAK}")
    ap.add_argument("--css", type=pathlib.Path, default=None, help="заменить дефолтные стили")
    ap.add_argument("--title", default=None, help="иначе - первый H1 или имя файла")
    ap.add_argument("--author", default=None, help="автор PDF: первое непустое --author, DOC_AUTHOR, иначе " + DEFAULT_AUTHOR)
    ap.add_argument("--photo", type=pathlib.Path, default=None,
                    help="фото в правом верхнем углу первой страницы (для резюме); "
                         "markdown-исходник не трогается")
    ap.add_argument("--photo-width", default="30mm", help="ширина фото (по умолчанию 30mm)")
    ap.add_argument("--photo-height", default="38mm", help="высота фото (по умолчанию 38mm, пропорция 3x4)")
    ap.add_argument("--footer", default=None,
                    help="нижний колонтитул; плейсхолдеры {page}, {pages}, {date}. "
                         "Типовой случай: --footer \"стр. {page}/{pages}\"")
    ap.add_argument("--header", default=None, help="верхний колонтитул, те же плейсхолдеры")
    ap.add_argument("--separators", action="store_true",
                    help="горизонтальные разделители: черта под H2 и тонкая черта над H4")
    ap.add_argument("--pages-dir", type=pathlib.Path,
                    help="сохранить PNG всех страниц в новый каталог (нужен pdftoppm)")
    args = ap.parse_args()

    if args.phone and any(value is not None for value in (args.css, args.header, args.footer)):
        ap.error("--phone несовместим с --css, --header и --footer")

    if args.pages_dir is not None:
        pdftoppm = shutil.which("pdftoppm")
        if not pdftoppm:
            sys.exit("не найден pdftoppm (Poppler), необходимый для --pages-dir")
        if args.pages_dir.exists():
            sys.exit(f"каталог страниц уже существует: {args.pages_dir}")
    if not args.src.exists():
        sys.exit(f"нет исходника: {args.src}")
    if not CHROME or not pathlib.Path(CHROME).exists():
        sys.exit(
            "не найден Chrome. Установите Google Chrome или Chromium, "
            "либо задайте его через MD_PDF_CHROME - полным путем "
            "(/путь/к/chrome) или именем команды из PATH"
        )

    out = args.out or args.src.with_suffix(".pdf")
    css = args.css.read_text(encoding="utf-8") if args.css else DEFAULT_CSS
    diagram_count = 0
    phone_options = {"phone": True} if args.phone else {}

    def render(source: str) -> str:
        nonlocal diagram_count
        diagram_count += 1
        with tempfile.TemporaryDirectory() as tmp:
            try:
                return mermaid_image(source, pathlib.Path(tmp), diagram_count,
                                     custom_css=args.css is not None, **phone_options)
            except RuntimeError as exc:
                raise RuntimeError(f"Mermaid {diagram_count}: {exc}") from exc

    try:
        title, body = md_to_html(args.src.read_text(encoding="utf-8"),
                                 render_mermaid=render, **phone_options)
    except RuntimeError as exc:
        sys.exit(f"md-pdf: {exc}")
    body = nb_hyphen(body)
    if diagram_count:
        css += MERMAID_CSS
    if args.photo:
        photo_path = resolve_photo(args.photo, args.src.parent)
        # абсолютный src без эскейпа: embed_images ищет src="([^"]+)" буквально
        # и заменит его на data-URI (существование файла уже проверено)
        body = f'<img class="photo" src="{photo_path}">' + body
        css += PHOTO_CSS.format(width=args.photo_width, height=args.photo_height)
    if args.separators:
        css += SEPARATORS_CSS
    if args.phone:
        sheets = body.split(PHONE_BREAK)
        for number, sheet in enumerate(sheets, 1):
            if not sheet.strip():
                sys.exit(f"md-pdf: телефонный лист {number} пуст. Проверьте разрывы")
        body = "\n".join(f'<section class="phone-sheet" style="page:phone-{number}">'
                         f'{sheet.strip()}</section>' for number, sheet in enumerate(sheets, 1))
        css += PHONE_CSS
    body = embed_images(body, args.src.parent)
    title = args.title or title or args.src.stem
    doc = (
        f'<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title><style>{css}</style></head>"
        f"<body>{body}</body></html>"
    )

    today = datetime.date.today().strftime("%d.%m.%Y")
    footer = expand_placeholders(args.footer, today) if args.footer else ""
    header = expand_placeholders(args.header, today) if args.header else ""

    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp)
        html_path = work / "doc.html"
        html_path.write_text(doc, encoding="utf-8")
        try:
            data = cdp_print(CHROME, html_path, header=header, footer=footer, **phone_options)
            if args.phone:
                check_phone_page_count(data, len(sheets))
        except RuntimeError as exc:
            sys.exit(f"печать не удалась: {exc}")
        out.parent.mkdir(parents=True, exist_ok=True)
        author = args.author or os.environ.get("DOC_AUTHOR") or DEFAULT_AUTHOR
        data = add_author(data, author)
        out.write_bytes(data)

        if args.pages_dir is not None:
            try:
                subprocess.run([pdftoppm, "-r", "120", "-png", str(out), str(work / "page")],
                               check=True)
                pages = sorted(work.glob("page-*.png"))
                if not pages:
                    sys.exit("pdftoppm не создал изображения страниц")
                if args.phone and len(pages) != len(sheets):
                    sys.exit(f"pdftoppm создал {len(pages)} PNG, ожидалось {len(sheets)}")
                args.pages_dir.mkdir(parents=True)
                for page in pages:
                    shutil.move(page, args.pages_dir / page.name)
            except (OSError, subprocess.CalledProcessError) as exc:
                sys.exit(f"PNG страниц не созданы: {exc}")
            print(f"PNG: {args.pages_dir} ({len(pages)} стр.)")

    print(f"ok: {out} ({out.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
