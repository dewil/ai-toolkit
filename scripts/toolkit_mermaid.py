"""Профили Mermaid и подготовка локальной копии схемы для печати."""
import re
from pathlib import Path


def mermaid_profile(root: Path, *, light: bool) -> Path:
    name = "mermaid-light.json" if light else "mermaid.json"
    relative = Path("skills/project-ontology") / name
    installed = root / ".AI" / relative
    return installed if installed.is_file() else root / relative


MERMAID_MAX_UPSCALE = 1.35
FLOWCHARTS = {"flowchart", "flowchart-elk", "graph"}
STYLED = FLOWCHARTS | {"stateDiagram", "stateDiagram-v2", "classDiagram", "classDiagram-v2",
                       "erDiagram", "block", "block-beta"}
# Вид схемы - первое слово после настроек, директив и комментариев.
KIND = re.compile(r"((?:\s*---[ \t]*\n.*?\n[ \t]*---[ \t]*\n)?)"
                  r"(?:\s|%%\{.*?\}%%|%%(?!\{)[^\n]*\n)*([\w-]+)", re.S)
# Mermaid принимает %%{ внутри комментария за директиву и теряет часть схемы.
BROKEN_COMMENT = re.compile(r"\s*%%(?!\{).*%%\{")
STYLE_LINE = re.compile(r"(classDef|style|linkStyle)[ \t]+([\w.,-]+)[ \t]+"
                        r"[\w-]+[ \t]*:[^;{}\[\]<>]+;?")


def mermaid_print_source(source: str) -> str:
    """Снять команды оформления, занимающие целую строку, и комментарии с "%%{". Тему задает светлый профиль.

    Все остальное, в том числе похожие слова в подписях, остается как есть.
    """
    source = source.replace("\r\n", "\n")
    kind = KIND.match(source)
    if not kind:
        return source
    settings, name = kind.groups()
    lines = []
    quoted = False  # внутри многострочной подписи в кавычках
    for line in source[len(settings):].split("\n"):
        style = None if quoted or name not in STYLED else STYLE_LINE.fullmatch(line.strip())
        if style and style[1] == "style" and name in FLOWCHARTS:
            # Во flowchart style может сам объявлять узел.
            lines.append(f"style {style[2]} outline:none")
        elif not style and not BROKEN_COMMENT.match(line):
            lines.append(line)
            if not line.lstrip().startswith("%%"):
                quoted ^= line.count('"') % 2 == 1
    return settings + "\n".join(lines)
