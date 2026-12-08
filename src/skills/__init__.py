"""Local skills. Each skill is one module under this package and shares skills.host.

To add a skill: write skills/<name>.py, call registry.register(Skill(...)) at import,
and import that module from registry.load(). The chat checkbox list comes from listed()
(skills with ui=False stay off the board).
"""

from skills.registry import get, listed, load, prompt_selects, register, selected, strip_marks

__all__ = ["get", "listed", "load", "prompt_selects", "register", "selected", "strip_marks"]
