"""Planner skill. Factory tool loop over a durable pack. Host writes plan.pdf on /finalize."""

from __future__ import annotations

from typing import Any

import planner
from skills.registry import Skill, register

_SKILL_ID = "planner"


def run_turn(
    prompt: str,
    status,
    *,
    device_id: str = "",
    no_model: bool = False,
    thread_id: str | None = None,
    folder_row: dict[str, Any] | None = None,
    folder_meta: dict[str, Any] | None = None,
    web: Any = False,
) -> dict:
    return planner.run_planner_session(
        prompt,
        status,
        device_id=device_id,
        no_model=no_model,
        thread_id=thread_id,
        folder_row=folder_row,
        folder_meta=folder_meta,
        web=web,
    )


register(
    Skill(
        id=_SKILL_ID,
        label="Planner",
        title="Plan a trip, event, project, or decision from a brief and an optional research folder. Check Web to search or open document URLs. Follow-up uses the same notebook.",
        run=run_turn,
        flag="planner",
        ui=True,
    )
)
