"""Server-local, restart-safe checkpoints for paused non-coding chat runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, fields
from pathlib import Path

from store import Agent, Blackboard, Run

VERSION = 1
SERVICES = {"gmail": "Gmail", "calendar": "Calendar"}
_RUN_ID = re.compile(r"run_[a-f0-9]{16}")
_TRANSIENT = {
    "oauth", "google_connection", "generate_fn", "exclusive_lock", "committee",
    "sandbox_proc", "agents", "blackboard", "session_path", "keep_path", "sandbox_path",
}


class NeedGoogle(Exception):
    def __init__(self, service, reason, agent_name, next_step):
        self.service = service
        self.reason = reason
        self.agent_name = agent_name
        self.next_step = next_step


def snapshot(run: Run, need: NeedGoogle, remaining: list[str], summary_agent: str) -> dict:
    return {
        "version": VERSION,
        "run": {field.name: getattr(run, field.name) for field in fields(Run) if field.name not in _TRANSIENT},
        "agents": [asdict(agent) for agent in run.agents.values()],
        "board": asdict(run.blackboard) if run.blackboard is not None else None,
        "keep": str(run.keep_path) if run.keep_path is not None else "",
        "active_agent": need.agent_name,
        "next_step": need.next_step,
        "remaining": remaining,
        "summary_agent": summary_agent,
        "service": need.service,
        "reason": need.reason,
    }


def restore(checkpoint: dict) -> Run:
    if checkpoint.get("version") != VERSION:
        raise ValueError("unsupported_checkpoint")
    run = Run(**checkpoint["run"])
    run.agents = {row["agent_name"]: Agent(**row) for row in checkpoint["agents"]}
    if checkpoint["board"] is not None:
        run.blackboard = Blackboard(**checkpoint["board"])
    if checkpoint["keep"]:
        run.keep_path = Path(checkpoint["keep"])
    return run


def browser_key(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest() if session else ""


def path_for(device_dir: Path, run_id: str) -> Path:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("invalid_run_id")
    return device_dir / "paused-chats" / (run_id + ".json")


def read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(row, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def public_turn(row: dict, session: str) -> dict:
    turn = dict(row["turn"])
    if row["status"] in {"paused", "running"} and session and row["browser"] == browser_key(session):
        turn["google_continue"] = {
            "service": row["checkpoint"]["service"],
            "step": row["step"],
            "status": row["status"],
        }
    return turn
