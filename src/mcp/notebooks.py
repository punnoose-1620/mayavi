"""Read-only notebook pack for factory workers. Host creates and updates the cards."""

from __future__ import annotations

from typing import Any

import blackboard

NAME = "notebooks"
TOOLS = ("list_notebooks", "get_notebook")


def bind(run: Any, agent: Any) -> dict[str, Any]:
    did = str(getattr(run, "device_id", "") or "")
    return {
        "list_notebooks": lambda **kw: _list(did),
        "get_notebook": lambda **kw: _get(did, str(kw.get("id") or kw.get("workbook") or "")),
    }


def _list(device_id: str) -> dict[str, Any]:
    rows = blackboard.list_workbooks(device_id)
    return {
        "ok": True,
        "notebooks": [
            {
                "id": str(row.get("id") or ""),
                "title": str(row.get("title") or row.get("id") or ""),
                "updated": str(row.get("updated") or ""),
            }
            for row in rows
            if row.get("id")
        ],
    }


def _get(device_id: str, notebook_id: str) -> dict[str, Any]:
    blob = blackboard.resolve_workbook(device_id, notebook_id)
    if blob is None:
        return {"ok": False, "error": "not_found"}
    return {
        "ok": True,
        "id": str(blob.get("id") or notebook_id),
        "title": str(blob.get("title") or ""),
        "updated": str(blob.get("updated") or ""),
        "content": blob,
        "card": blackboard.context_card(blob),
    }
