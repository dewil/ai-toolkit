"""Find the project root for tools that also support legacy direct launches."""

from pathlib import Path
import os


def project_root(script):
    supplied = os.environ.get("AI_TOOLKIT_PROJECT_ROOT")
    if supplied is None:
        return Path(script).resolve().parent.parent
    root = Path(supplied)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("AI_TOOLKIT_PROJECT_ROOT must be an existing physical project root")
    marker = root / ".AI" / "project.json"
    if marker.is_symlink() or marker.parent.is_symlink() or not marker.is_file():
        raise ValueError("AI_TOOLKIT_PROJECT_ROOT has no regular .AI/project.json")
    return root
