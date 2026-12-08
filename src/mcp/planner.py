"""Filename-only file tools plus capped search_web / browse_url. No write_doc / write_pdf."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import logger
import planner
import planner_web
from store import Agent, Run


def bind(run: Run, agent: Agent) -> dict[str, Any]:
    pack = Path(str(getattr(run, "planner_pack", "") or ""))
    aid = agent.agent_name
    tools: dict[str, Any] = {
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
    if run.web:
        tools["search_web"] = lambda **kw: _done(
            run,
            aid,
            "search_web",
            planner_web.search_web(run, pack, str(kw.get("query") or ""), kw.get("max_n") or 10),
        )
        tools["browse_url"] = lambda **kw: _done(
            run,
            aid,
            "browse_url",
            planner_web.browse_url(run, pack, str(kw.get("url") or "")),
        )
    return tools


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
