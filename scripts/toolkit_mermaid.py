"""Профили Mermaid и подготовка локальной копии схемы для печати."""
import re
from pathlib import Path


def mermaid_profile(root: Path, *, light: bool) -> Path:
    name = "mermaid-light.json" if light else "mermaid.json"
    relative = Path("skills/project-ontology") / name
    installed = root / ".AI" / relative
    return installed if installed.is_file() else root / relative


MERMAID_STYLE = re.compile(r"(?:^|;)[ \t]*(?:classDef|style|linkStyle)[ \t]+", re.I)


def mermaid_print_source(source: str) -> str:
    """Снять настройки темы и отдельные команды оформления для PDF."""
    source = re.sub(r"\A\s*---[ \t]*\n.*?\n[ \t]*---[ \t]*(?:\n|$)",
                    "", source, flags=re.S)
    source = re.sub(r"%%\{.*?\}%%", "", source, flags=re.S)
    if "%%{" in source:
        raise RuntimeError("незакрытая директива Mermaid")
    lines = []
    for line in source.splitlines():
        if line.lstrip().startswith("%%"):
            continue
        style = MERMAID_STYLE.search(line)
        if style:
            if style.start() or ";" in line.strip().removesuffix(";"):
                raise RuntimeError("вынесите classDef, style и linkStyle на отдельные строки")
            continue
        lines.append(line)
    return "\n".join(lines).strip("\n")
