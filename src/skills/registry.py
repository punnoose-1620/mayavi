"""Skill registry. Add a skill by calling register() from its module, then import that module in load()."""

from __future__ import annotations

import re
from typing import Any, Callable

_SKILLS: dict[str, "Skill"] = {}
_LOADED = False
_PATENT_MARK = re.compile(r"[/\\]patent-relevance", re.I)
_RENAME_MARK = re.compile(r"[/\\]rename-notebook\b", re.I)


class Skill:
    def __init__(
        self,
        *,
        id: str,
        label: str,
        title: str,
        run: Callable[..., dict],
        flag: str = "",
        ui: bool = True,
    ):
        self.id = id
        self.label = label
        self.title = title
        self.run = run
        self.flag = flag
        self.ui = ui

    def public(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label, "title": self.title}


def register(skill: Skill) -> Skill:
    if skill.id in _SKILLS:
        raise ValueError(f"skill already registered: {skill.id}")
    _SKILLS[skill.id] = skill
    return skill


def get(skill_id: str) -> Skill | None:
    return _SKILLS.get(str(skill_id or "").strip())


def listed() -> list[dict[str, str]]:
    """Skills the chat UI may show as checkboxes. Hidden skills stay callable by id or slash mark."""
    return [skill.public() for skill in _SKILLS.values() if skill.ui]


def prompt_selects(prompt: str) -> str:
    """Hidden skills the user named in the prompt. Empty when they did not."""
    if _PATENT_MARK.search(prompt or ""):
        return "patent_relevance"
    return ""


def strip_marks(prompt: str) -> str:
    """Drop slash skill tokens so the rest of the prompt (JSON, notes) can parse."""
    text = _PATENT_MARK.sub(" ", prompt or "")
    return _RENAME_MARK.sub(" ", text).strip()


def selected(body: dict | None) -> tuple[str, str | None]:
    """The one skill this request asked for. A second choice is an error."""
    payload: dict[str, Any] = body if isinstance(body, dict) else {}
    ids: list[str] = []
    explicit = str(payload.get("skill") or "").strip()
    if explicit:
        ids.append(explicit)
    for skill in _SKILLS.values():
        if skill.flag and payload.get(skill.flag) and skill.id not in ids:
            ids.append(skill.id)
    named = prompt_selects(str(payload.get("prompt") or ""))
    blocked = any(payload.get(key) for key in ("coding", "job", "expenses", "update_profile"))
    if named and named not in ids and not blocked:
        ids.append(named)
    if len(ids) > 1:
        return "", "many_skills"
    if not ids:
        return "", None
    if get(ids[0]) is None:
        return "", "unknown_skill"
    return ids[0], None


def load() -> None:
    """Import skill modules once. Each module registers itself."""
    global _LOADED
    if _LOADED:
        return
    import skills.career_ops  # noqa: F401
    import skills.humanizer  # noqa: F401
    import skills.patent_relevance  # noqa: F401
    import skills.planner  # noqa: F401

    _LOADED = True
