"""Filename-only file tools for a planner pack. No write_doc / write_pdf."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import logger
import planner
from store import Agent, Run


def bind(run: Run, agent: Agent) -> dict[str, Any]:
    pack = Path(str(getattr(run, "planner_pack", "") or ""))
    aid = agent.agent_name
    return {
        "search_dir": lambda **kw: _done(run, aid, "search_dir", planner.search_dir_tool(pack, **kw)),
        "read_file": lambda **kw: _done(
            run,
            aid,
            "read_file",
            planner.read_named(
                pack,
                name=kw.get("name"),
                directory=kw.get("directory"),
                file_path=kw.get("file_path"),
                start=kw.get("start") or 1,
                end=kw.get("end") or 1,
            ),
        ),
        "update_plan": lambda **kw: _done(
            run,
            aid,
            "update_plan",
            planner.update_plan(pack, str(kw.get("content") or "")),
        ),
    }


def _done(run: Run, agent_name: str, tool: str, result: dict[str, Any]) -> dict[str, Any]:
    return logger.finish(
        event="tool",
        tool=tool,
        run_id=run.run_id,
        agent_name=agent_name,
        result=result,
        level=run.level,
        stakes=run.stakes,
        mail_cal=run.mail_cal,
        summary=str(result.get("name") or result.get("error") or result.get("count") or ""),
    )
