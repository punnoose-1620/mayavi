"""Label Mayavi browser tabs with the latest version in the changelog."""

import re
from functools import lru_cache
from pathlib import Path


_RELEASE = re.compile(r"^## \[(\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?)\]", re.M)


@lru_cache(maxsize=4)
def version_label(root: Path) -> str:
    try:
        changelog = (root / "documentation" / "CHANGELOG.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    release = _RELEASE.search(changelog)
    return release[1] if release else ""


def page_bytes(path: Path, root: Path) -> bytes:
    page = path.read_bytes()
    label = version_label(root)
    return page.replace(b"</title>", f" · {label}</title>".encode("utf-8"), 1) if label else page
