"""Loopback chat UI. Agents never import this file."""

from __future__ import annotations

import argparse
import email
import hmac
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from email.policy import default as email_default
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import blackboard
import career
import career_search
import chat_checkpoint
import config
import expense
import expense_receipts
import expense_uploads
import expense_views
import skills
import executor
import formatter
import google_web_auth
import health
import logger
import main
import models
import persist
import persist_expenses
import planner
import profile
import respond_or_route
import router
import search
import tenant
import ui_version

HOST = "0.0.0.0"
PORT = 9001
UI_FILE = config.REPO_ROOT / "ui" / "index.html"
PROFILE_FILE = config.REPO_ROOT / "ui" / "profile.html"
_DOWNLOAD_NAME = re.compile(
    r"^[A-Za-z0-9._-]+\.(pdf|md|markdown|html|txt|py|csv|json|js|css)$",
    re.I,
)
NO_MODEL = False
KEEP_SUMMARY_FILE = "SUMMARY.md"
_KEEP_DIR_OK = re.compile(r"^[A-Za-z0-9._-]+$")
_KEEP_PDF = re.compile(r"^[A-Za-z0-9._-]+\.pdf$", re.I)
class _ModelTask:
    """Serialize inference across HTTP endpoints and model slots."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self.kind = ""

    def acquire(self, kind: str) -> bool:
        with self._changed:
            if kind == "completions":
                self._changed.wait_for(lambda: self.kind != "quick")
            if self.kind:
                return False
            self.kind = kind
            return True

    def release(self) -> None:
        with self._changed:
            self.kind = ""
            self._changed.notify_all()


_MODEL_TASK = _ModelTask()
_GOOGLE_AUTH = google_web_auth.Requests()
_CAREER = career_search.CareerSearch(_MODEL_TASK, no_model=lambda: NO_MODEL,
                                     has_model_ram=lambda: _agent_ram_available("career"))
_RECEIPTS = expense_receipts.ReceiptQueue(_MODEL_TASK, lambda: config.DATA_DIR / "expenses-uploads",
                                         no_model=lambda: NO_MODEL,
                                         has_model_ram=lambda: _receipt_queue_can_start())
_SESSION_LOCK = threading.Lock()
_RESTART = False
LOG_TYPES = ("audit", "chat", "process")
LOG_LIMIT_DEFAULT = 500
LOG_LIMIT_MAX = 2000
LOG_WINDOW_MAX = timedelta(hours=48)
LOG_ANSWER_CAP = 4000
PROCESS_LOG_BYTES = 8 * 1024 * 1024
_ACTIVE: dict[str, Any] | None = None

SKIP_TOOLS = {
    "sendMessageToBlackboard",
    "viewBlackboardMessages",
    "viewSessionDetails",
    "createThread",
    "startThread",
    "endThread",
    "deleteThread",
    "createLog",
    "checkLogExists",
    "createAgent",
    "deleteAgent",
    "setBlackBoardRules",
    "createBlackBoard",
    "viewBlackBoard",
    "setSessionDetails",
}

TOOL_PHRASES = {
    "read_file": "Reading",
    "search_dir": "Searching",
    "write_doc": "Writing",
    "write_file": "Writing",
    "write_pdf": "Writing PDF",
    "write_json": "Writing JSON",
    "append_file": "Appending",
    "mkdir": "Making folder",
    "get_url": "Fetching",
    "search_web": "Searching",
    "post_url": "Posting to",
    "sandbox_read": "Reading sandbox",
    "sandbox_write": "Writing sandbox",
    "executeScriptInSandbox": "Running sandbox script",
    "getResultsFromSandbox": "Reading sandbox results",
    "sandbox_fetch": "Checking sandbox app",
    "openSandbox": "Opening sandbox",
    "createSandbox": "Creating sandbox",
    "deleteSandbox": "Removing sandbox",
    "createKeepDir": "Creating keep folder",
    "updateBoard": "Updating board",
    "viewCommitteeBoard": "Reading board",
    "viewSourceBoard": "Reading source board",
    "callVote": "Opening vote",
    "git_login": "Git login",
    "git_commit": "Git commit",
    "git_push": "Git push",
    "committeeTurn": "Committee",
    "listMails": "Listing mail",
    "openMail": "Opening mail",
    "sendMail": "Sending mail",
    "searchMails": "Searching mail",
    "replyMail": "Replying to mail",
    "mapRoute": "Routing",
}


def parse_device_id(raw: Any) -> str | None:
    return tenant.parse_device_id(raw)


def device_dir(device_id: str) -> Path | None:
    return tenant.device_dir(device_id)


def rotate_ui_session() -> None:
    """Ensure the UI session root exists. Per-device tapes survive process start."""
    config.UI_SESSION_DIR.mkdir(parents=True, exist_ok=True)
    (config.UI_SESSION_DIR / "active.json").unlink(missing_ok=True)


def read_history(device_id: str) -> list[dict[str, Any]]:
    cloud = persist.read_turns(device_id) or []
    if persist.ready():
        return [_with_stored_documents(turn, device_id) for turn in cloud]
    file_turns = _read_jsonl_history(device_id)
    seen = {str(turn.get("run_id") or turn.get("id") or "") for turn in cloud}
    merged = list(cloud)
    for turn in file_turns:
        rid = str(turn.get("run_id") or turn.get("id") or "")
        if rid and rid in seen:
            continue
        merged.append(turn)
        if rid:
            seen.add(rid)
    return [_with_stored_documents(turn, device_id) for turn in merged]


def _chat_history(device_id: str, browser_session: str) -> list[dict[str, Any]]:
    turns = read_history(device_id)
    seen = {turn.get("run_id") or turn.get("id") for turn in turns}
    folder = device_dir(device_id)
    if folder is not None:
        for path in (folder / "paused-chats").glob("run_*.json"):
            row = chat_checkpoint.read(path)
            if not row or path.stem in seen or row.get("browser") != chat_checkpoint.browser_key(browser_session):
                continue
            turns.append(chat_checkpoint.public_turn(row, browser_session))
    return sorted(turns, key=lambda turn: str(turn.get("time") or ""))


def _read_jsonl_history(device_id: str) -> list[dict[str, Any]]:
    folder = device_dir(device_id)
    if folder is None:
        return []
    path = folder / "session.jsonl"
    if not path.is_file():
        return []
    turns: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            blob = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(blob, dict):
            turns.append(blob)
    return turns


def _is_pdf_doc(doc: dict[str, Any]) -> bool:
    kind = str(doc.get("kind") or "").strip().lstrip(".").lower()
    name = str(doc.get("name") or "").strip().lower()
    return kind == "pdf" or name.endswith(".pdf")


def _with_stored_documents(turn: dict[str, Any], device_id: str) -> dict[str, Any]:
    blob = dict(turn)
    rid = str(blob.get("run_id") or blob.get("id") or "").strip()
    stored = persist.list_documents(rid, device_id) if rid else []
    existing = [item for item in (blob.get("documents") or []) if isinstance(item, dict)]
    if stored:
        rest = [item for item in existing if not _is_pdf_doc(item)]
        blob["documents"] = rest + stored
    return blob


def _store_turn_pdfs(device_id: str, run_id: str, documents: list[Any]) -> list[dict[str, Any]]:
    rows = [item for item in documents if isinstance(item, dict)]
    if not run_id:
        return rows
    out: list[dict[str, Any]] = []
    for item in rows:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if not _is_pdf_doc(item):
            out.append(item)
            continue
        target = resolve_download(str(item.get("dir") or ""), name, device_id=device_id)
        if target is None:
            out.append(item)
            continue
        try:
            payload = target.read_bytes()
        except OSError:
            out.append(item)
            continue
        if persist.save_document(
            device_id=device_id,
            reference_id=run_id,
            name=name,
            kind="pdf",
            payload=payload,
        ):
            out.append({"name": name, "kind": "pdf", "referenceId": run_id})
        else:
            out.append(item)
    return out


def _reply_to_blob(raw: Any) -> dict[str, Any] | None:
    """Sanitize a Reply pointer. The UI sends an id; the host fills the rest from history."""
    if isinstance(raw, str):
        raw = {"id": raw}
    if not isinstance(raw, dict):
        return None
    tid = str(raw.get("id") or raw.get("run_id") or "").strip()
    if not tid or len(tid) > 80 or not re.fullmatch(r"[A-Za-z0-9._-]+", tid):
        return None
    side = str(raw.get("side") or "model").strip().lower()
    side = "you" if side in {"you", "user"} else "model"
    preview = str(raw.get("preview") or "").strip()[:400]
    elapsed_s: int | None = None
    raw_elapsed = raw.get("elapsed_s")
    if raw_elapsed is not None and str(raw_elapsed) != "":
        try:
            elapsed_s = max(0, int(raw_elapsed))
        except (TypeError, ValueError):
            elapsed_s = None
    attachments: list[dict[str, Any]] = []
    for row in raw.get("attachments") or []:
        if not isinstance(row, dict):
            continue
        entries: list[dict[str, str]] = []
        for entry in (row.get("entries") or [])[:12]:
            if isinstance(entry, dict) and entry.get("name"):
                entries.append({"name": str(entry.get("name") or "")[:180]})
            elif isinstance(entry, str) and entry.strip():
                entries.append({"name": entry.strip()[:180]})
        attachments.append(
            {
                "kind": str(row.get("kind") or "folder")[:16],
                "name": str(row.get("name") or "")[:120],
                "entries": entries,
            }
        )
        if len(attachments) >= 4:
            break
    pack = None
    raw_pack = raw.get("pack")
    if isinstance(raw_pack, dict):
        files: list[dict[str, str]] = []
        for entry in (raw_pack.get("files") or [])[:40]:
            if isinstance(entry, dict) and entry.get("name"):
                files.append(
                    {
                        "name": str(entry.get("name") or "")[:180],
                        "kind": str(entry.get("kind") or "")[:16],
                    }
                )
        if files:
            pack = {
                "name": str(raw_pack.get("name") or "Folder")[:120],
                "dir": str(raw_pack.get("dir") or "")[:240],
                "files": files,
            }
    return {
        "id": tid,
        "side": side,
        "preview": preview,
        "elapsed_s": elapsed_s,
        "attachments": attachments,
        "pack": pack,
    }


_REPLY_PRIOR_CAP = 4000


def _reply_preview(text: str) -> str:
    lines = [
        re.sub(r"^#{1,6}\s+", "", re.sub(r"^>\s+", "", line)).strip()
        for line in str(text or "").replace("\r", "").split("\n")
    ]
    kept = [part for part in lines if part][:2]
    return "\n".join(kept)[:280]


def _hydrate_reply_to(blob: dict[str, Any] | None, device_id: str) -> dict[str, Any] | None:
    """Look up the original turn so the worker sees it and the You card can paint a pointer."""
    if not blob:
        return None
    turn = find_turn(str(blob.get("id") or ""), device_id)
    if turn is None:
        return blob
    side = str(blob.get("side") or "model").strip().lower()
    side = "you" if side in {"you", "user"} else "model"
    raw = str(turn.get("prompt") or "") if side == "you" else str(turn.get("answer") or turn.get("text") or "")
    attachments = []
    for row in turn.get("attachments") or []:
        if isinstance(row, dict):
            attachments.append(row)
    pack = turn.get("pack") if isinstance(turn.get("pack"), dict) else None
    elapsed = turn.get("elapsed_s")
    try:
        elapsed_s = int(elapsed) if elapsed is not None and str(elapsed) != "" else None
    except (TypeError, ValueError):
        elapsed_s = None
    return {
        "id": str(turn.get("run_id") or turn.get("id") or blob.get("id") or ""),
        "side": side,
        "preview": _reply_preview(raw) or str(blob.get("preview") or ""),
        "elapsed_s": elapsed_s,
        "attachments": attachments[:4],
        "pack": pack,
        "prior": raw.strip()[:_REPLY_PRIOR_CAP],
    }


def _reply_public(blob: dict[str, Any] | None) -> dict[str, Any] | None:
    if not blob:
        return None
    out = dict(blob)
    out.pop("prior", None)
    return out


def _reply_work_prompt(prompt: str, reply_to: dict[str, Any] | None) -> str:
    """Append the original turn for the worker. The You card stores only the new prompt."""
    if not reply_to:
        return prompt
    prior = str(reply_to.get("prior") or reply_to.get("preview") or "").strip()
    if not prior:
        return prompt
    return (
        "The user is replying to this earlier message. Continue from it.\n\n"
        f"{prior}\n\n"
        f"{prompt}"
    )


def decorate_turn(turn: dict[str, Any], device_id: str | None = None) -> dict[str, Any]:
    """Format at display time. Session tape keeps the raw answer."""
    blob = dict(turn)
    formatted = formatter.format_answer(str(blob.get("answer") or ""))
    run_id = str(blob.get("run_id") or blob.get("id") or "none")
    blob["answer_html"] = formatted["html"]
    blob["html_pages"] = formatter.save_pages(run_id, formatted["pages"], device_id=device_id)
    return blob


def _parse_log_time(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when.astimezone()


def _secret_ok(expected: str, body: dict[str, Any], header: str) -> bool:
    secret = str(expected or "").strip()
    if not secret:
        return False
    got = str(body.get("token") or "").strip()
    auth = str(header or "").strip()
    if not got and auth.lower().startswith("bearer "):
        got = auth[7:].strip()
    if not got:
        return False
    left = got.encode("utf-8")
    right = secret.encode("utf-8")
    if len(left) != len(right):
        hmac.compare_digest(right, right)
        return False
    return hmac.compare_digest(left, right)


def _debug_token_ok(body: dict[str, Any], header: str) -> bool:
    return _secret_ok(config.DEBUG_TOKEN, body, header)


def _completions_token_ok(body: dict[str, Any], header: str) -> bool:
    return _secret_ok(config.COMPLETIONS_TOKEN, body, header)


def _models_fit() -> bool:
    if NO_MODEL:
        return True
    return bool(models.loadable_models())


def _chat_capacity() -> str:
    if _MODEL_TASK.kind:
        return "active"
    if NO_MODEL or respond_or_route.RESIDENT.backend or models.loadable_models(include_loaded=False):
        return "ready"
    return "warm" if models.has_warm_model() else "unavailable"


def _agent_ram_available(work: str) -> bool:
    if NO_MODEL:
        return False
    if work == "receipt":
        # OCR releases the shared model before the expense model is loaded.
        return any(models.role_is_ready(role) for role in (models.load_manifest().get("roles") or {}))
    reusable = (not _MODEL_TASK.kind and models.has_warm_model()
                and models._available_ram() >= models.GENERATE_MIN_AVAILABLE)
    return bool(models.loadable_models(include_loaded=reusable))


def _receipt_queue_can_start() -> bool:
    # Called with the model slot acquired; OCR would drop the cached GGUF anyway.
    if _agent_ram_available("receipt"):
        return True
    if models.has_warm_model():
        models.unloadModel()
        return _agent_ram_available("receipt")
    return False


def log_completions_meta(*, ip: str, user_agent: str, path: str, ok: bool, reason: str) -> None:
    """Sidecar for completions callers. Never stores the API key."""
    folder = config.DATA_DIR
    folder.mkdir(parents=True, exist_ok=True)
    row = {
        "time": datetime.now(timezone.utc).isoformat(),
        "ip": str(ip or "")[:80],
        "user_agent": str(user_agent or "")[:400],
        "path": str(path or "")[:80],
        "ok": bool(ok),
        "reason": str(reason or "")[:80],
    }
    with _SESSION_LOCK:
        with (folder / "completions.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _log_limit(raw: Any) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = LOG_LIMIT_DEFAULT
    return max(1, min(n, LOG_LIMIT_MAX))


def _log_window(body: dict[str, Any]) -> tuple[datetime, datetime] | str:
    now = datetime.now(timezone.utc)
    start = _parse_log_time(body.get("from")) or (now - timedelta(hours=24))
    end = _parse_log_time(body.get("to")) or now
    if end < start:
        start, end = end, start
    if end - start > LOG_WINDOW_MAX:
        return "window_too_long"
    return start, end


def _log_matches(blob: str, grep: str) -> bool:
    if not grep:
        return True
    return grep.casefold() in blob.casefold()


def _audit_records(start: datetime, end: datetime, *, run_id: str, status: str, grep: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    truncated = False
    for row in logger.records_between(start, end):
        if run_id and str(row.get("run_id") or "") != run_id:
            continue
        if status and str(row.get("status") or "") != status:
            continue
        if not _log_matches(json.dumps(row, ensure_ascii=False), grep):
            continue
        rows.append(row)
        if len(rows) >= limit:
            truncated = True
            break
    return rows, truncated


def _chat_log_row(turn: dict[str, Any]) -> dict[str, Any]:
    answer = str(turn.get("answer") or "")
    if len(answer) > LOG_ANSWER_CAP:
        answer = answer[: LOG_ANSWER_CAP - 3] + "..."
    return {
        "id": turn.get("id") or turn.get("run_id"),
        "time": turn.get("time"),
        "started": turn.get("started"),
        "elapsed_s": turn.get("elapsed_s"),
        "prompt": turn.get("prompt") or "",
        "answer": answer,
        "thread_id": turn.get("thread_id"),
        "run_id": turn.get("run_id"),
        "level": turn.get("level"),
        "shape": turn.get("shape"),
        "coding": turn.get("coding"),
        "notices": list(turn.get("notices") or []),
    }


def _chat_records(
    device_id: str,
    start: datetime,
    end: datetime,
    *,
    run_id: str,
    thread_id: str,
    grep: str,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    truncated = False
    for turn in _read_jsonl_history(device_id):
        when = _parse_log_time(turn.get("time") or turn.get("started"))
        if when is not None and (when < start or when > end):
            continue
        if run_id and str(turn.get("run_id") or turn.get("id") or "") != run_id:
            continue
        if thread_id and str(turn.get("thread_id") or "") != thread_id:
            continue
        row = _chat_log_row(turn)
        if not _log_matches(json.dumps(row, ensure_ascii=False), grep):
            continue
        rows.append(row)
        if len(rows) >= limit:
            truncated = True
            break
    return rows, truncated


def _process_records(*, grep: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
    path = config.DATA_DIR / "ui.log"
    if not path.is_file():
        return [], False
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > PROCESS_LOG_BYTES:
                fh.seek(size - PROCESS_LOG_BYTES)
                blob = fh.read()
                skip = blob.find(b"\n")
                if skip >= 0:
                    blob = blob[skip + 1 :]
            else:
                blob = fh.read()
    except OSError:
        return [], False
    lines = blob.decode("utf-8", "replace").splitlines()
    picked: list[dict[str, Any]] = []
    for text in lines:
        if not _log_matches(text, grep):
            continue
        picked.append({"text": text})
    truncated = len(picked) > limit
    if truncated:
        picked = picked[-limit:]
    return picked, truncated


def read_active(device_id: str | None = None) -> dict[str, Any] | None:
    if _ACTIVE is None:
        return None
    if device_id and str(_ACTIVE.get("device") or "") != device_id:
        return None
    return dict(_ACTIVE)


def set_active(
    prompt: str,
    thread_id: str | None,
    progress: str = "Working…",
    *,
    device_id: str,
    started: str,
    attachments: list[dict[str, Any]] | None = None,
    reply_to: dict[str, Any] | None = None,
    resuming: str = "",
) -> None:
    global _ACTIVE
    _ACTIVE = {
        "prompt": prompt,
        "thread_id": thread_id,
        "progress": progress,
        "device": device_id,
        "started": started,
        "attachments": list(attachments or []),
        "reply_to": reply_to,
        "resuming": resuming,
    }
    _write_active()


def update_active_progress(text: str, model: str | None = None) -> None:
    if _ACTIVE is None:
        return
    _ACTIVE["progress"] = text
    if model:
        _ACTIVE["model"] = model
    _write_active()


def clear_active() -> None:
    global _ACTIVE
    device = None if _ACTIVE is None else str(_ACTIVE.get("device") or "")
    _ACTIVE = None
    if device:
        folder = device_dir(device)
        if folder is not None:
            (folder / "active.json").unlink(missing_ok=True)
            return
    (config.UI_SESSION_DIR / "active.json").unlink(missing_ok=True)


def _write_active() -> None:
    if _ACTIVE is None:
        return
    folder = device_dir(str(_ACTIVE.get("device") or ""))
    if folder is None:
        return
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "active.json"
    with _SESSION_LOCK:
        path.write_text(json.dumps(_ACTIVE, ensure_ascii=False), encoding="utf-8")


def append_turn(turn: dict[str, Any], device_id: str) -> bool:
    folder = device_dir(device_id)
    if folder is None:
        return False
    folder.mkdir(parents=True, exist_ok=True)
    row = dict(turn)
    row.setdefault("device", device_id)
    if not persist.write_turn(device_id, row):
        return False
    try:
        import memory

        memory.index_turn(
            device_id,
            str(row.get("prompt") or ""),
            str(row.get("answer") or ""),
            run_id=str(row.get("run_id") or row.get("id") or ""),
            workbook=str(row.get("thread_id") or ""),
            ts=str(row.get("time") or ""),
            skip_existing=True,
        )
    except Exception:
        pass
    return True


def _append_agent_log(device_id: str, slug: str, row: dict[str, Any]) -> None:
    folder = device_dir(device_id)
    name = blackboard.agent_slug(slug)
    if folder is None or not name:
        return
    path = folder / "agents" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SESSION_LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def log_device_meta(
    device_id: str,
    *,
    ip: str,
    user_agent: str,
    language: str,
    path: str,
) -> None:
    """Sidecar for later analytics. Never used to look up a session."""
    folder = device_dir(device_id)
    if folder is None:
        return
    folder.mkdir(parents=True, exist_ok=True)
    row = {
        "time": datetime.now(timezone.utc).isoformat(),
        "device": device_id,
        "ip": str(ip or "")[:80],
        "user_agent": str(user_agent or "")[:400],
        "language": str(language or "")[:32],
        "path": str(path or "")[:80],
    }
    with _SESSION_LOCK:
        with (folder / "meta.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def resolve_keep_summary(dir_name: str | None, file_name: str | None, device_id: str | None = None) -> Path | None:
    """Map /keep query args to SUMMARY.md or a PDF under outputs/."""
    return resolve_output_file(dir_name, file_name, device_id=device_id)


def _owned_output(parts: list[str], device_id: str | None) -> bool:
    did = parse_device_id(device_id)
    if not did:
        return True
    return bool(parts) and parts[0].casefold() == did


def resolve_output_file(dir_name: str | None, file_name: str | None, device_id: str | None = None) -> Path | None:
    folder = unquote(str(dir_name or "")).strip().replace("\\", "/")
    name = unquote(str(file_name or "")).strip()
    parts = [p for p in folder.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts) or not all(_KEEP_DIR_OK.fullmatch(p) for p in parts):
        return None
    if not _owned_output(parts, device_id):
        return None
    if name != KEEP_SUMMARY_FILE and not _KEEP_PDF.fullmatch(name):
        return None
    root = config.OUTPUTS.resolve()
    target = root.joinpath(*parts, name).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    if not target.is_file():
        return None
    return target


def resolve_download(dir_name: str | None, file_name: str | None, device_id: str | None = None) -> Path | None:
    folder = unquote(str(dir_name or "")).strip().replace("\\", "/")
    name = unquote(str(file_name or "")).strip()
    parts = [p for p in folder.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts) or not all(_KEEP_DIR_OK.fullmatch(p) for p in parts):
        return None
    if not _owned_output(parts, device_id):
        return None
    if not _DOWNLOAD_NAME.fullmatch(name):
        return None
    root = config.OUTPUTS.resolve()
    target = root.joinpath(*parts, name).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    if not target.is_file():
        return None
    return target


def _preview_page(title: str, inner: str) -> bytes:
    page = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title>"
        "<style>"
        "body{margin:0 auto;max-width:820px;padding:24px 16px 48px;background:#141414;color:#ececec;"
        "font:15px/1.5 system-ui,Segoe UI,sans-serif}"
        "a{color:#c8a45a} pre{background:#111;border:1px solid #2e2e2e;padding:12px;overflow:auto;"
        "white-space:pre-wrap} code{font-family:ui-monospace,Consolas,monospace}"
        "h1,h2,h3{font-weight:600} blockquote{border-left:3px solid #c8a45a;margin-left:0;padding-left:10px;color:#9a9a9a}"
        "</style></head><body>"
        f"<p><a href=\"/\">Back to chat</a></p>"
        f"{inner}</body></html>"
    )
    return page.encode("utf-8")


def find_turn(run_id: str, device_id: str) -> dict[str, Any] | None:
    rid = str(run_id or "").strip()
    if not rid:
        return None
    for turn in reversed(read_history(device_id)):
        if str(turn.get("run_id") or turn.get("id") or "") == rid:
            return turn
    return None


def progress_line(record: dict[str, Any]) -> str | None:
    """One operator sentence from an audit record. Never a transcript."""
    event = record.get("event")
    if event == "spawn":
        role = str(record.get("role") or "agent").replace("_", " ")
        return f"Started {role}"
    tool = str(record.get("tool") or "")
    if not tool or tool in SKIP_TOOLS:
        return None
    status = record.get("status")
    detail = _summary_detail(str(record.get("summary") or ""))
    if tool == "committeeTurn":
        role = detail or "agent"
        stage = _stage_detail(str(record.get("summary") or ""))
        return f"Committee {role}" + (f" ({stage})" if stage else "")
    verb = TOOL_PHRASES.get(tool)
    if event == "route" or tool == "mapRoute":
        return f"Routed as {detail}" if detail else "Routed"
    if status == "fail":
        base = verb or tool
        return f"{base} failed" + (f" ({detail})" if detail else "")
    if verb:
        return f"{verb} {detail}".strip() if detail else verb
    return None


def _summary_detail(summary: str) -> str:
    for key in ("path", "host", "name", "directory", "role"):
        match = re.search(rf"{key}=([^\s]+)", summary)
        if not match:
            continue
        value = match.group(1).strip().strip("'\"")
        if key == "host":
            return value
        return Path(value).name if key in {"path", "directory"} else value
    match = re.search(r"level=(\w+)", summary)
    if match:
        return match.group(1)
    return ""


def _stage_detail(summary: str) -> str:
    match = re.search(r"stage=([^\s]+)", summary)
    return match.group(1) if match else ""


def google_account_ready() -> bool:
    import google_backend

    return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET and google_backend.HAS_GOOGLE)


def source_documents(name: str, kind: str, body: str) -> list[dict[str, str]]:
    """Split extracted upload text into board entries. The text stays out of the user prompt."""
    text = str(body or "").strip()
    if not text:
        return []
    label = str(name or kind or "document").strip() or "document"
    if kind == "file":
        return [{"name": label, "kind": "file", "text": text}]
    docs: list[dict[str, str]] = []
    for part in re.split(r"\n(?=## )", text):
        part = part.strip()
        if not part:
            continue
        if part.startswith("## "):
            title, _, rest = part.partition("\n")
            title = title[3:].strip() or label
            docs.append({"name": title, "kind": kind, "text": rest.strip() or part})
        else:
            docs.append({"name": label, "kind": kind, "text": part})
    return docs or [{"name": label, "kind": kind, "text": text}]


def _applicant_line(device_id: str) -> str:
    """Name and place from the saved profile. Job history stays out of the report notes."""
    try:
        contact = (career.read_resume(device_id) or {}).get("contact") or {}
    except (OSError, ValueError):
        return ""
    if not isinstance(contact, dict):
        return ""
    name = str(contact.get("name") or "").strip()
    location = str(contact.get("location") or "").strip()
    return ", ".join(bit for bit in (name, location) if bit)


def _chat_content(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        return str(raw.get("text") or raw.get("content") or "")
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
        return "".join(parts)
    return str(raw)


def _chat_messages(rows: Any) -> tuple[str, str] | None:
    if not isinstance(rows, list) or not rows:
        return None
    system = ""
    user = ""
    for row in rows:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "").strip().lower()
        text = _chat_content(row.get("content"))
        if role == "system":
            system = text
        elif role == "user":
            user = text
    if not system.strip() or not user.strip():
        return None
    return system, user


def run_turn(
    prompt: str,
    thread_id: str | None,
    *,
    coding: Any = False,
    git_remote: str | None = None,
    web: Any = False,
    gmail: Any = False,
    calendar: Any = False,
    sources: list[dict[str, str]] | None = None,
    applicant: str = "",
    device_id: str | None = None,
    extra_system: str = "",
    caller_agent: str = "",
    lift_small_thread: bool = True,
    status=None,
    user_prompt: str | None = None,
    requires_worker: bool = False,
    google_connection: dict[str, Any] | None = None,
    google_pause_enabled: bool = False,
) -> dict[str, Any]:
    if not NO_MODEL and not caller_agent:
        return respond_or_route.run(
            prompt,
            {"coding": coding, "git_remote": git_remote, "web": web, "gmail": gmail, "calendar": calendar},
            status=status,
            user_prompt=user_prompt,
            requires_worker=requires_worker,
            thread_id=thread_id,
            sources=sources,
            applicant=applicant,
            device_id=device_id,
            extra_system=extra_system,
            lift_small_thread=lift_small_thread,
            google_connection=google_connection,
            google_pause_enabled=google_pause_enabled,
        )
    fields = main._route_fields(prompt, NO_MODEL)
    fields = router.apply_user_controls(
        fields,
        coding=coding,
        git_remote=git_remote,
        web=web,
        gmail=gmail,
        calendar=calendar,
    )
    generate_fn = main.stub_generate if NO_MODEL else None
    return executor.run_session(
        prompt,
        fields,
        generate_fn=generate_fn,
        thread_id=thread_id,
        sources=sources,
        applicant=applicant,
        device_id=device_id,
        extra_system=extra_system,
        caller_agent=caller_agent,
        lift_small_thread=lift_small_thread,
        google_connection=google_connection,
        google_pause_enabled=google_pause_enabled,
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "mayavi-ui"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _client_ip(self) -> str:
        if not self.client_address:
            return ""
        return str(self.client_address[0] or "")

    def _note_device(self, device_id: str, *, user_agent: str = "", language: str = "") -> None:
        ua = str(user_agent or "").strip() or (self.headers.get("User-Agent") or "")
        lang = str(language or "").strip() or (self.headers.get("Accept-Language") or "").split(",")[0]
        peer = self._client_ip()
        log_device_meta(
            device_id,
            ip=peer,
            user_agent=ua,
            language=lang,
            path=urlparse(self.path).path,
        )
        tenant.record_ip(device_id, peer)

    def _claimed_device(self, qs: dict[str, list[str]] | None = None, body: dict[str, Any] | None = None) -> str | None:
        if body is not None:
            return parse_device_id(body.get("device"))
        if qs is not None:
            return parse_device_id((qs.get("device") or [""])[0])
        return None

    def _resolve_tenant(
        self,
        qs: dict[str, list[str]] | None = None,
        body: dict[str, Any] | None = None,
        *,
        mint: bool = False,
    ) -> tenant.Tenant | None:
        found = tenant.resolve(
            ip=self._client_ip(),
            cookie=tenant.parse_cookie(self.headers.get("Cookie")),
            claimed=self._claimed_device(qs, body),
            mint=mint,
        )
        if found is not None:
            self._pending_cookie = tenant.cookie_header(found.id)
        return found

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        qs = parse_qs(urlparse(self.path).query)
        if path in {google_web_auth.CALLBACK, "/auth/google/status"}:
            self._google_authorization(path, qs)
            return
        if path == "/":
            self._send_index()
            return
        if path == "/whoami":
            found = self._resolve_tenant(qs, mint=True)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            folder = device_dir(found.id)
            if folder is not None:
                folder.mkdir(parents=True, exist_ok=True)
            self._note_device(found.id, language=(qs.get("language") or [""])[0])
            self._send_json(200, {"ok": True, "device": found.id, "source": found.source})
            return
        if path == "/threads":
            found = self._resolve_tenant(qs)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            self._send_json(
                200,
                {"ok": True, "device": found.id, "threads": blackboard.list_threads(found.id)},
            )
            return
        if path == "/history":
            found = self._resolve_tenant(qs)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            device = found.id
            self._send_json(
                200,
                {
                    "ok": True,
                    "device": device,
                    "turns": [decorate_turn(t, device) for t in _chat_history(
                        device, google_web_auth.browser_session(self.headers.get("Cookie"))
                    )],
                    "active": read_active(device),
                },
                no_store=True,
            )
            return
        if path == "/active":
            found = self._resolve_tenant(qs)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            self._send_json(200, {"ok": True, "device": found.id, "active": read_active(found.id)})
            return
        if path == "/keep":
            self._send_keep()
            return
        if path == "/html":
            self._send_html()
            return
        if path == "/profile":
            self._send_ui(PROFILE_FILE)
            return
        if path == "/career":
            self._send_ui(UI_FILE.with_name("career.html"))
            return
        if path.startswith("/career/api/"):
            self._career_request(path.removeprefix("/career/api/"), qs)
            return
        if path == "/expenses":
            self._send_ui(UI_FILE.with_name("expenses.html"))
            return
        if path.startswith("/expenses/api/"):
            self._expense_request(path.removeprefix("/expenses/api/"), qs)
            return
        if path == "/read-profile":
            found = self._resolve_tenant(qs)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            _, saved_profile = career_search.profile_for(found.id)
            self._send_json(200, {"ok": True, "device": found.id, "profile": saved_profile})
            return
        if path == "/board":
            found = self._resolve_tenant(qs)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            device = found.id
            self._note_device(device, language=(qs.get("language") or [""])[0])
            board = profile.public_board(device_id=device)
            self._send_json(200, {"ok": True, "device": device, **board})
            return
        if path == "/download":
            self._send_download()
            return
        if path == "/skills":
            skills.load()
            self._send_json(200, {"ok": True, "skills": skills.listed()})
            return
        if path == "/models":
            self._send_json(200, {"ok": True, "models": models.loadable_models()})
            return
        if path == "/health":
            self._send_json(200, {
                **health.snapshot(),
                "chat_capacity": _chat_capacity(),
                "receipt_ocr_error": expense.photo_ocr_error(),
            })
            return
        if path == "/web-status":
            data = search.status()
            if health.serving():
                health.set_net(bool(data.get("online")), str(data.get("reason") or ""))
            self._send_json(200, data)
            return
        if path == "/google-status":
            ready = google_account_ready()
            online = (not health.serving()) or health.net_up()
            available = ready and online
            reason = "" if available else ("not_configured" if not ready else "offline")
            self._send_json(200, {"available": available, "reason": reason,
                                  "browser_auth": bool(google_web_auth.redirect_uri())})
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/career/api/"):
            self._career_request(path.removeprefix("/career/api/"), {}, write=True)
            return
        if path.startswith("/expenses/api/"):
            self._expense_request(path.removeprefix("/expenses/api/"), {}, write=True)
            return
        if path == "/profile":
            self._save_profile()
            return
        if path == "/update-profile":
            self._update_resume()
            return
        if path == "/upload-folder":
            self._upload(kind="folder")
            return
        if path == "/upload-file":
            self._upload(kind="file")
            return
        if path == "/upload-photo":
            check_only = parse_qs(urlparse(self.path).query).get("check") == ["1"]
            self._upload(kind="image", check_only=check_only)
            return
        if path == "/agent-turns":
            self._agent_turn()
            return
        if path == "/v1/chat/completions":
            self._chat_completions()
            return
        if path == "/logs":
            self._debug_logs()
            return
        if path not in {"/turns", "/turns/continue"}:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_length"})
            return
        raw = self.rfile.read(max(length, 0)) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        found = self._resolve_tenant(body=body)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        device = found.id
        persist.ensure_connected()
        if path == "/turns/continue":
            self._continue_google_turn(body, device)
            return
        prompt = str((body or {}).get("prompt") or "").strip()
        if (body or {}).get("quick_reply") is True:
            self._quick_reply(prompt, device)
            return
        wanted = str((body or {}).get("thread_id") or "").strip() or None
        coding = bool((body or {}).get("coding"))
        job = bool((body or {}).get("job"))
        expenses = bool((body or {}).get("expenses"))
        skills.load()
        skill_id, skill_error = skills.selected(body)
        update_profile = bool((body or {}).get("update_profile"))
        web = (body or {}).get("web")
        account = google_account_ready() and not job and not update_profile and not skill_id and not expenses
        gmail = bool((body or {}).get("gmail")) and account
        calendar = bool((body or {}).get("calendar")) and account
        git_remote = str((body or {}).get("git_remote") or "").strip() or None
        seed_id = str((body or {}).get("seed_id") or "").strip()
        folder_id = str((body or {}).get("folder_id") or "").strip()
        file_id = str((body or {}).get("file_id") or "").strip()
        photo_id = str((body or {}).get("photo_id") or "").strip()
        reply_to = _hydrate_reply_to(_reply_to_blob((body or {}).get("reply_to")), device)
        user_agent = str((body or {}).get("user_agent") or "")
        language = str((body or {}).get("language") or "")
        if update_profile and not file_id:
            self._send_json(400, {"ok": False, "error": "resume_required"})
            return
        if skill_error:
            self._send_json(400, {"ok": False, "error": skill_error})
            return
        if job and coding:
            self._send_json(400, {"ok": False, "error": "job_and_coding"})
            return
        if job and update_profile:
            self._send_json(400, {"ok": False, "error": "job_and_update"})
            return
        if skill_id and coding:
            self._send_json(400, {"ok": False, "error": "skill_and_coding"})
            return
        if skill_id and job:
            self._send_json(400, {"ok": False, "error": "skill_and_job"})
            return
        if skill_id and update_profile:
            self._send_json(400, {"ok": False, "error": "skill_and_update"})
            return
        if expenses and coding:
            self._send_json(400, {"ok": False, "error": "expenses_and_coding"})
            return
        if expenses and job:
            self._send_json(400, {"ok": False, "error": "expenses_and_job"})
            return
        if expenses and update_profile:
            self._send_json(400, {"ok": False, "error": "expenses_and_update"})
            return
        if expenses and skill_id:
            self._send_json(400, {"ok": False, "error": "expenses_and_skill"})
            return
        if not skill_id and not coding and not job and not expenses and not update_profile and wanted:
            loaded = blackboard.load_thread(wanted, device_id=device)
            if planner.is_planner_thread(loaded):
                skill_id = "planner"
        planner_on = skill_id == "planner"
        if coding and git_remote and seed_id:
            self._send_json(400, {"ok": False, "error": "git_and_folder"})
            return
        if job and career.profile_is_empty(device):
            self._send_json(400, {"ok": False, "error": "empty_profile"})
            return
        document_text = ""
        seed_listing = ""
        photo_row = career.get_upload(photo_id) if expenses and photo_id else None
        if expenses and photo_id and photo_row is None:
            self._send_json(400, {"ok": False, "error": "unknown_upload"})
            return
        if expenses and photo_row is not None and photo_row.get("kind") != "image":
            self._send_json(400, {"ok": False, "error": "unsupported_image"})
            return
        if not prompt and not update_profile and not skill_id and not (expenses and photo_row):
            self._send_json(400, {"ok": False, "error": "empty_prompt"})
            return
        file_row = None if expenses else (career.get_upload(file_id) if file_id else None)
        folder_ok = bool(folder_id) and not expenses and not job and not update_profile and (not skill_id or planner_on)
        folder_row = career.get_upload(folder_id) if folder_ok else None
        raw_folder_meta = (body or {}).get("folder")
        folder_meta = raw_folder_meta if isinstance(raw_folder_meta, dict) else None
        seed_row = career.get_upload(seed_id) if seed_id and coding else None
        if file_id and not expenses and file_row is None:
            self._send_json(400, {"ok": False, "error": "unknown_upload"})
            return
        if folder_id and folder_ok and folder_row is None:
            self._send_json(400, {"ok": False, "error": "unknown_upload"})
            return
        if seed_id and coding and seed_row is None:
            self._send_json(400, {"ok": False, "error": "unknown_upload"})
            return
        if file_row:
            document_text = file_row["body"]
        if seed_row:
            seed_listing = seed_row["listing"]
        sources: list[dict[str, str]] = []
        if file_row and not update_profile and not job and not skill_id and not expenses:
            sources.extend(source_documents(str(file_row.get("name") or "file"), "file", str(file_row.get("body") or "")))
        if folder_row and not planner_on:
            sources.extend(source_documents(str(folder_row.get("name") or "folder"), "folder", str(folder_row.get("body") or "")))
        if seed_row:
            sources.extend(source_documents(str(seed_row.get("name") or "project"), "project", str(seed_row.get("body") or "")))
        attachments: list[dict[str, Any]] = []
        if photo_row:
            attachments.append({"kind": "image", "name": photo_row.get("name") or "receipt", "entries": list(photo_row.get("entries") or [])})
        if file_row and not job and not skill_id and not expenses:
            attachments.append(file_row)
        if folder_row:
            attachments.append(folder_row)
        if seed_row:
            attachments.append(seed_row)
        if photo_row and (ocr_error := expense.photo_ocr_error()):
            run_id = expense.audit_photo_failure(ocr_error, stage="turn")
            career.drop_upload(photo_id)
            self._send_json(503, {"ok": False, "error": ocr_error, "run_id": run_id})
            return
        google_connection = {}
        ticket = body.get("google_auth_request", "")
        browser_session = google_web_auth.browser_session(self.headers.get("Cookie"))
        if ticket and (not isinstance(ticket, str) or not (gmail or calendar)
                       or _GOOGLE_AUTH.status(ticket, device, browser_session, body=body) != "authorized"):
            self._send_json(409, {"ok": False, "error": "google_auth_not_pending"}, no_store=True)
            return
        if ticket and (capacity := _chat_capacity()) != "ready":
            self._send_json(409, {"ok": False, "error": "busy", "chat_capacity": capacity}, no_store=True)
            return
        if (gmail or calendar) and not (planner_on or blackboard.wants_rename(prompt)):
            from google_backend import connectToGoogle

            redirect = google_web_auth.redirect_uri()
            origin = self.headers.get("Origin")
            if self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"} or (
                redirect and origin and origin != google_web_auth.origin()
            ):
                self._send_json(403, {"ok": False, "error": "google_auth_origin"}, no_store=True)
                return
            if redirect and not browser_session:
                google_connection = {"ok": False, "error": "browser_required"}
            else:
                token = google_web_auth.token_path(browser_session) if redirect else None
                google_connection = connectToGoogle(open_browser=False, token_path=token)
            if not google_connection.get("ok"):
                if google_connection.get("error") != "browser_required":
                    self._send_json(503, {"ok": False, "error": "google_connect_failed"}, no_store=True)
                    return
                if not redirect:
                    self._send_json(503, {"ok": False, "error": "google_browser_auth_not_configured"}, no_store=True)
                    return
                browser_session = browser_session or secrets.token_urlsafe(32)
                try:
                    auth_request, url = _GOOGLE_AUTH.begin(device, browser_session, body)
                except Exception:
                    self._send_json(503, {"ok": False, "error": "google_connect_failed"}, no_store=True)
                    return
                self._send_json(428, {"ok": False, "error": "google_authorization_required",
                                      "request": auth_request, "url": url}, no_store=True,
                                extra_cookie=google_web_auth.session_cookie(browser_session))
                return
        if _chat_capacity() != "ready" or not _MODEL_TASK.acquire("chat"):
            self._send_json(409, {"ok": False, "error": "busy", "chat_capacity": _chat_capacity()})
            return
        photo_blob = photo_row.get("blob") if photo_row else None
        photo_bytes = bytes(photo_blob) if isinstance(photo_blob, (bytes, bytearray)) else None
        try:
            if ticket and _GOOGLE_AUTH.status(ticket, device, browser_session, body=body, claim=True) != "authorized":
                self._send_json(409, {"ok": False, "error": "google_auth_not_pending"}, no_store=True)
                return
            pause_session = ""
            if account and not NO_MODEL and not coding and google_web_auth.redirect_uri() and self._google_origin_allowed():
                pause_session = browser_session or secrets.token_urlsafe(32)
            self._stream_turn(
                prompt,
                wanted,
                coding=coding,
                git_remote=git_remote,
                web=web and not job and not update_profile and not expenses and (not skill_id or planner_on),
                gmail=gmail,
                calendar=calendar,
                device_id=device,
                user_agent=user_agent,
                language=language,
                job=job,
                skill_id=skill_id,
                update_profile=update_profile,
                expenses=expenses,
                photo=photo_bytes,
                photo_name=str((photo_row or {}).get("name") or ""),
                document_text=document_text,
                seed_listing=seed_listing,
                attachments=attachments,
                sources=sources,
                folder_row=folder_row,
                folder_meta=folder_meta,
                reply_to=reply_to,
                google_connection=google_connection,
                pause_session=pause_session,
            )
        finally:
            if photo_id:
                career.drop_upload(photo_id)
            _MODEL_TASK.release()

    def _google_origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        return (self.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"}
                and (not origin or origin == google_web_auth.origin()))

    def _continue_google_turn(self, body: dict[str, Any], device: str) -> None:
        from google_backend import connectToGoogle

        def error(status: int, code: str) -> None:
            self._send_json(status, {"ok": False, "error": code}, no_store=True)

        if not google_web_auth.redirect_uri() or not self._google_origin_allowed():
            error(403, "google_auth_origin")
            return
        session = google_web_auth.browser_session(self.headers.get("Cookie"))
        folder = device_dir(device)
        if not session or folder is None:
            error(404, "continuation_not_found")
            return
        try:
            path = chat_checkpoint.path_for(folder, str(body.get("run_id") or ""))
        except ValueError:
            error(404, "continuation_not_found")
            return
        row = chat_checkpoint.read(path)
        if not row or row.get("browser") != chat_checkpoint.browser_key(session):
            error(404, "continuation_not_found")
            return
        if row.get("status") != "paused" or row.get("step") != body.get("step"):
            error(409, "continuation_not_pending")
            return
        checkpoint = row["checkpoint"]
        if checkpoint.get("version") != chat_checkpoint.VERSION:
            error(409, "continuation_version")
            return
        service = checkpoint["service"]
        if body.get("service") != service or body.get("action") not in {"connect", "continue"}:
            error(400, "invalid_google_selection")
            return
        binding = {"run_id": path.stem, "step": row["step"], "service": service}
        connection = connectToGoogle(open_browser=False, token_path=google_web_auth.token_path(session))
        if not connection.get("ok"):
            if connection.get("error") != "browser_required":
                error(503, "google_connect_failed")
                return
            try:
                request, url = _GOOGLE_AUTH.begin(device, session, binding)
            except Exception:
                error(503, "google_connect_failed")
                return
            self._send_json(428, {"ok": False, "error": "google_authorization_required",
                                  "request": request, "url": url}, no_store=True)
            return
        previous_account = str(checkpoint["run"].get("account_email") or "").casefold()
        if previous_account and previous_account != str(connection.get("email") or "").casefold():
            error(409, "google_account_changed")
            return
        if body["action"] == "connect":
            self._send_json(200, {"ok": True}, no_store=True)
            return
        if NO_MODEL:
            error(503, "continuation_model_disabled")
            return
        if not _MODEL_TASK.acquire("chat"):
            error(409, "busy")
            return
        try:
            current = chat_checkpoint.read(path)
            if current is None or current.get("status") != "paused" or current.get("step") != row["step"]:
                error(409, "continuation_not_pending")
                return
            # The durable claim is written before generation. An interrupted resume
            # is never retried automatically: it may have already performed a write.
            chat_checkpoint.write(path, {**row, "status": "running"})
            self._stream_turn(
                row["turn"]["prompt"], row["turn"]["thread_id"], device_id=device,
                google_connection=connection, pause_session=session, continuation=row,
            )
        finally:
            _MODEL_TASK.release()

    def _google_authorization(self, path, qs) -> None:
        found = self._resolve_tenant()
        session = google_web_auth.browser_session(self.headers.get("Cookie"))
        if path == "/auth/google/status":
            status = _GOOGLE_AUTH.status((qs.get("request") or [""])[0], found.id, session) if found and session else "invalid"
            self._send_json(200, {"status": status}, no_store=True)
            return
        result = "invalid"
        if found and session and google_web_auth.redirect_uri():
            state = (qs.get("state") or [""])[0]
            code = "" if qs.get("error") else (qs.get("code") or [""])[0]
            result = _GOOGLE_AUTH.complete(session, found.id, state, code)
        message = {
            "authorized": "Google connected. Return to your Mayavi tab to continue.",
            "denied": "Authorization was cancelled. Return to Mayavi to try again.",
        }.get(result, "Google could not be connected. Return to Mayavi to try again.")
        data = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                f'<title>Google authorization · Mayavi</title><p>{message}</p>').encode("utf-8")
        self.send_response(200 if result in {"authorized", "denied"} else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _quick_reply(self, prompt: str, device_id: str) -> None:
        if not prompt:
            self._send_json(400, {"ok": False, "error": "empty_prompt"})
            return
        if len(prompt) > 4000:
            self._send_json(400, {"ok": False, "error": "quick_prompt_too_long"})
            return
        if _chat_capacity() != "warm" or not _MODEL_TASK.acquire("quick"):
            self._send_json(409, {"ok": False, "error": "quick_unavailable", "chat_capacity": _chat_capacity()})
            return
        try:
            self._stream_turn(prompt, None, device_id=device_id, quick_reply=True)
        finally:
            _MODEL_TASK.release()

    def _chat_completions(self) -> None:
        """OpenAI-shaped door. One generation, no workbook, no tools. LAN + API key."""
        ip = self._client_ip()
        ua = self.headers.get("User-Agent") or ""
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_plain(400, "bad_length")
            return
        raw = self.rfile.read(max(length, 0)) if length else b""
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_plain(400, "bad_json")
            return
        if not isinstance(body, dict):
            self._send_plain(400, "bad_body")
            return
        if not str(config.COMPLETIONS_TOKEN or "").strip():
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason="not_configured")
            self._send_plain(503, "not_configured")
            return
        if not _completions_token_ok(body, self.headers.get("Authorization") or ""):
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason="unauthorized")
            self._send_plain(401, "unauthorized")
            return
        parsed = _chat_messages(body.get("messages"))
        if parsed is None:
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason="bad_body")
            self._send_plain(400, "bad_body")
            return
        system, user = parsed
        model = body.get("model")
        if model is not None and not isinstance(model, str):
            self._send_plain(400, "bad_body")
            return
        shared_model = body.get("shared-model") is True
        stream = bool(body.get("stream"))
        try:
            temperature = float(body["temperature"]) if "temperature" in body else 0.4
        except (TypeError, ValueError):
            self._send_plain(400, "bad_body")
            return
        try:
            max_tokens = int(body["max_tokens"]) if "max_tokens" in body else 32768
        except (TypeError, ValueError):
            self._send_plain(400, "bad_body")
            return
        if NO_MODEL:
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason="no_model")
            self._send_plain(503, "no local model")
            return
        if not _MODEL_TASK.acquire("completions"):
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason="busy")
            self._send_plain(409, "busy")
            return
        try:
            respond_or_route.prepare_other_work()
            out = models.generate_open(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                model=model or "",
                shared_model=shared_model,
                temperature=temperature,
                max_tokens=max_tokens,
                agent_name="completions",
            )
        except Exception as exc:
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason=type(exc).__name__)
            self._send_plain(500, type(exc).__name__)
            return
        finally:
            _MODEL_TASK.release()
        if not out.get("ok"):
            err = str(out.get("error") or "generate_failed")
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason=err)
            if err in {"ram", "ram_dropped", "busy"}:
                self._send_plain(409, "busy")
                return
            code = 404 if err == "unknown_model" else 500
            self._send_plain(code, err)
            return
        text = str(out.get("text") or "")
        if not text.strip():
            log_completions_meta(ip=ip, user_agent=ua, path=path, ok=False, reason="empty_content")
            self._send_plain(500, "empty_content")
            return
        log_completions_meta(ip=ip, user_agent=ua, path=path, ok=True, reason="ok")
        if stream:
            self._send_chat_stream(text)
            return
        self._send_json(
            200,
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    def _send_chat_stream(self, text: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        step = 120
        try:
            for i in range(0, len(text), step):
                chunk = text[i : i + step]
                payload = json.dumps(
                    {"choices": [{"index": 0, "delta": {"content": chunk}}]},
                    ensure_ascii=False,
                )
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
            done = json.dumps(
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ensure_ascii=False,
            )
            self.wfile.write(f"data: {done}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except OSError:
            return

    def _send_plain(self, code: int, text: str) -> None:
        blob = str(text or "").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def _agent_turn(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_length"})
            return
        raw = self.rfile.read(max(length, 0)) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        if not parse_device_id((body or {}).get("device")):
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        found = self._resolve_tenant(body=body)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        device = found.id
        persist.ensure_connected()
        agent_name = str((body or {}).get("agent") or "").strip()
        prompt = str((body or {}).get("user") or (body or {}).get("prompt") or "").strip()
        extra = str((body or {}).get("system") or "").strip()
        if not prompt:
            self._send_json(400, {"ok": False, "error": "empty_prompt"})
            return
        workbook = blackboard.ensure_agent_thread(device, agent_name)
        if workbook is None:
            self._send_json(400, {"ok": False, "error": "bad_agent"})
            return
        slug = blackboard.agent_slug(agent_name) or ""
        if not _MODEL_TASK.acquire("agent"):
            self._send_json(409, {"ok": False, "error": "busy"})
            return
        started = datetime.now(timezone.utc)
        try:
            respond_or_route.prepare_other_work()
            if not _models_fit():
                self._send_json(409, {"ok": False, "error": "busy"})
                return
            result = run_turn(
                prompt,
                workbook["id"],
                coding=bool((body or {}).get("coding")),
                web=(body or {}).get("web"),
                device_id=device,
                extra_system=extra,
                caller_agent=slug,
                lift_small_thread=False,
            )
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": main._failure_text(exc)})
            return
        finally:
            _MODEL_TASK.release()
        finished = datetime.now(timezone.utc)
        row = {
            "time": finished.isoformat(),
            "started": started.isoformat(),
            "elapsed_s": max(0, int((finished - started).total_seconds())),
            "device": device,
            "agent": slug,
            "workbook": workbook["id"],
            "prompt": prompt,
            "answer": result.get("answer") or "",
            "run_id": result.get("run_id"),
            "thread_id": result.get("thread_id") or workbook["id"],
            "level": result.get("level"),
            "ok": bool(result.get("ok")),
        }
        _append_agent_log(device, slug, row)
        self._note_device(device)
        self._send_json(
            200 if result.get("ok") else 500,
            {
                "ok": bool(result.get("ok")),
                "device": device,
                "agent": slug,
                "workbook": workbook["id"],
                "thread_id": result.get("thread_id") or workbook["id"],
                "answer": result.get("answer") or "",
                "run_id": result.get("run_id"),
                "level": result.get("level"),
                "notices": list(result.get("notices") or []),
                "error": result.get("error"),
            },
        )

    def _stream_turn(
        self,
        prompt: str,
        thread_id: str | None,
        *,
        coding: Any = False,
        git_remote: str | None = None,
        web: Any = False,
        gmail: Any = False,
        calendar: Any = False,
        device_id: str,
        user_agent: str = "",
        language: str = "",
        job: bool = False,
        skill_id: str = "",
        update_profile: bool = False,
        expenses: bool = False,
        photo: bytes | None = None,
        photo_name: str = "",
        document_text: str = "",
        seed_listing: str = "",
        attachments: list[dict[str, Any]] | None = None,
        sources: list[dict[str, str]] | None = None,
        folder_row: dict[str, Any] | None = None,
        folder_meta: dict[str, Any] | None = None,
        reply_to: dict[str, Any] | None = None,
        quick_reply: bool = False,
        google_connection: dict[str, Any] | None = None,
        pause_session: str = "",
        continuation: dict[str, Any] | None = None,
    ) -> None:
        shown = prompt or ("(receipt photo)" if expenses and photo else prompt)
        work_prompt = _reply_work_prompt(prompt, reply_to)
        reply_saved = _reply_public(reply_to)
        saved_attachments = [
            {
                "kind": "image" if row.get("kind") == "image" else ("file" if row.get("kind") == "file" else "folder"),
                "name": row.get("name") or "",
                "entries": list(row.get("entries") or []),
                "truncated": bool(row.get("truncated")),
            }
            for row in (attachments or [])
        ]
        continuing_id = ""
        if continuation is not None:
            previous = continuation["turn"]
            continuing_id = previous["run_id"]
            reply_saved = previous.get("reply_to")
            saved_attachments = previous.get("attachments") or []
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        cookie = getattr(self, "_pending_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if pause_session and not google_web_auth.browser_session(self.headers.get("Cookie")):
            self.send_header("Set-Cookie", google_web_auth.session_cookie(pause_session))
        self.end_headers()
        started = datetime.now(timezone.utc)
        set_active(
            shown,
            thread_id,
            "Working…",
            device_id=device_id,
            started=started.isoformat(),
            attachments=saved_attachments,
            reply_to=reply_saved,
            resuming=continuing_id,
        )
        self._note_device(device_id, user_agent=user_agent, language=language)
        self._emit_progress("Working…", model="")

        def on_log(record: dict[str, Any]) -> None:
            line = progress_line(record)
            model = models.loaded_short_name()
            loaded = record.get("tool") == "loadModel" and record.get("status") == "ok" and bool(model)
            if line:
                self._emit_progress(line, model=model)
                return
            if loaded:
                self._emit_progress(
                    str((_ACTIVE or {}).get("progress") or "Working…"),
                    model=model,
                )

        def status(text: str) -> None:
            self._emit_progress(text)

        logger.add_listener(on_log)
        try:
            try:
                if continuation is not None:
                    respond_or_route.prepare_other_work()
                elif quick_reply or skill_id or expenses or job or update_profile or blackboard.wants_rename(prompt):
                    respond_or_route.prepare_other_work()
                if continuation is not None:
                    result = executor.resume_session(
                        continuation["checkpoint"], google_connection or {},
                    )
                elif quick_reply:
                    quick = models.generate_quick(prompt)
                    answer = str(quick.get("text") or "").strip()
                    if not quick.get("ok") or not answer:
                        text = (
                            "Shorten your draft to use the loaded model."
                            if quick.get("error") == "quick_prompt_too_long"
                            else "The loaded model couldn't give a quick reply. Your draft was kept."
                        )
                        self._sse("error", {"text": text})
                        self._sse("done", {"ok": False})
                        return
                    result = {"ok": True, "answer": answer, "shape": "quick_reply"}
                elif blackboard.wants_rename(prompt):
                    result = blackboard.rename_notebook_turn(
                        prompt,
                        status,
                        device_id=device_id,
                        thread_id=thread_id,
                        no_model=NO_MODEL,
                    )
                elif skill_id == "planner":
                    result = planner.run_planner_session(
                        skills.strip_marks(work_prompt),
                        status,
                        device_id=device_id,
                        no_model=NO_MODEL,
                        thread_id=thread_id,
                        folder_row=folder_row,
                        folder_meta=folder_meta,
                        web=web,
                    )
                elif skill_id:
                    result = skills.get(skill_id).run(
                        skills.strip_marks(work_prompt),
                        status,
                        device_id=device_id,
                        no_model=NO_MODEL,
                    )
                elif expenses:
                    result = expense.run_expense(
                        work_prompt,
                        status,
                        device_id=device_id,
                        no_model=NO_MODEL,
                        photo=photo,
                        photo_name=photo_name,
                    )
                elif job:
                    result = career.run_job(work_prompt, status, device_id=device_id, no_model=NO_MODEL)
                elif update_profile:
                    result = career.run_update(document_text, work_prompt, status, device_id=device_id, no_model=NO_MODEL)
                else:
                    result = run_turn(
                        work_prompt,
                        thread_id,
                        coding=coding,
                        git_remote=None if seed_listing else git_remote,
                        web=web,
                        gmail=gmail,
                        calendar=calendar,
                        sources=sources,
                        applicant=_applicant_line(device_id) if sources else "",
                        device_id=device_id,
                        status=status,
                        user_prompt=prompt,
                        requires_worker=bool(attachments),
                        google_connection=google_connection,
                        google_pause_enabled=bool(pause_session),
                    )
            except executor.ResumeModelUnavailable as exc:
                folder = device_dir(device_id)
                if folder is not None and continuation is not None:
                    chat_checkpoint.write(chat_checkpoint.path_for(folder, continuing_id), continuation)
                text = ("Not enough RAM to reload the original model. Try Continue again when the server is free."
                        if str(exc) == "ram" else
                        "Mayavi couldn’t load the original model. Restore it on the server, then click Continue again.")
                self._sse("error", {"text": text})
                self._sse("done", {"ok": False})
                return
            except Exception as exc:
                text = main._failure_text(exc)
                update_active_progress(text)
                self._sse("error", {"text": text})
                self._sse("done", {"ok": False})
                return
            if expenses and photo and not result.get("ok") and any(
                code in expense.PHOTO_ERRORS for code in result.get("notices") or []
            ):
                self._sse("error", {"text": result["answer"], "run_id": result["run_id"]})
                self._sse("done", {"ok": False})
                return
            finished = datetime.now(timezone.utc)
            run_id = str(result.get("run_id") or "").strip() or ("run_" + secrets.token_hex(8))
            documents = _store_turn_pdfs(device_id, run_id, list(result.get("documents") or []))
            turn = {
                "id": run_id,
                "time": finished.isoformat(),
                "started": started.isoformat(),
                "elapsed_s": max(0, int((finished - started).total_seconds())),
                "prompt": shown,
                "reply_to": reply_saved,
                "attachments": saved_attachments,
                "answer": result.get("answer") or "",
                "thread_id": result.get("thread_id"),
                "summary_url": result.get("summary_url"),
                "level": result.get("level"),
                "run_id": run_id,
                "stakes": result.get("stakes"),
                "shape": result.get("shape"),
                "coding": result.get("coding"),
                "git_remote": result.get("git_remote"),
                "web": result.get("web"),
                "gmail": result.get("gmail"),
                "calendar": result.get("calendar"),
                "pdfs": list(result.get("pdfs") or []),
                "documents": documents,
                "pack": result.get("pack") if isinstance(result.get("pack"), dict) else None,
                "profile_update": result.get("profile_update"),
                "profile_record": result.get("profile_record"),
                "notices": list(result.get("notices") or []),
                "committee": result.get("committee"),
            }
            checkpoint = result.get("checkpoint")
            folder = device_dir(device_id)
            if checkpoint is not None and folder is not None and pause_session:
                row = {"status": "paused", "step": secrets.token_urlsafe(24),
                       "browser": chat_checkpoint.browser_key(pause_session), "turn": turn, "checkpoint": checkpoint}
                try:
                    chat_checkpoint.write(chat_checkpoint.path_for(folder, run_id), row)
                except (OSError, ValueError, TypeError):
                    self._sse("error", {"text": "Mayavi couldn’t save the paused run."})
                    self._sse("done", {"ok": False})
                    return
                turn = chat_checkpoint.public_turn(row, pause_session)
            elif result.get("ok"):
                if continuing_id and folder is not None:
                    path = chat_checkpoint.path_for(folder, continuing_id)
                    # Preserve the final answer locally if the normal chat tape rejects it.
                    chat_checkpoint.write(path, {"status": "complete", "browser": continuation["browser"], "turn": turn})
                    if append_turn(turn, device_id):
                        path.unlink(missing_ok=True)
                else:
                    append_turn(turn, device_id)
            painted = decorate_turn(turn, device_id)
            notices = [
                main.NOTICE_TEXT.get(str(item).split(":", 1)[0], str(item))
                for item in turn["notices"]
            ]
            self._sse(
                "answer",
                {
                    "text": painted["answer"],
                    "answer_html": painted.get("answer_html") or "",
                    "html_pages": painted.get("html_pages") or [],
                    "level": painted["level"],
                    "run_id": painted["run_id"],
                    "thread_id": painted["thread_id"],
                    "summary_url": painted["summary_url"],
                    "stakes": painted["stakes"],
                    "shape": painted.get("shape"),
                    "coding": painted.get("coding"),
                    "git_remote": painted.get("git_remote"),
                    "web": painted.get("web"),
                    "gmail": painted.get("gmail"),
                    "calendar": painted.get("calendar"),
                    "pdfs": painted.get("pdfs") or [],
                    "documents": painted.get("documents") or [],
                    "pack": painted.get("pack") if isinstance(painted.get("pack"), dict) else None,
                    "profile_update": painted.get("profile_update"),
                    "profile_record": painted.get("profile_record"),
                    "elapsed_s": painted.get("elapsed_s"),
                    "started": painted.get("started"),
                    "notices": notices,
                    "committee": painted.get("committee"),
                    "google_continue": painted.get("google_continue"),
                },
            )
            self._sse("done", {"ok": bool(result.get("ok")), "thread_id": turn["thread_id"]})
        finally:
            logger.remove_listener(on_log)
            clear_active()

    def _save_profile(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_length"})
            return
        raw = self.rfile.read(max(length, 0)) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        found = self._resolve_tenant(body=body)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        device = found.id
        persist.ensure_connected()
        run_id = str((body or {}).get("run_id") or "").strip()
        turn = find_turn(run_id, device)
        if turn is None:
            self._send_json(404, {"ok": False, "error": "turn_not_found"})
            return
        self._note_device(
            device,
            user_agent=str((body or {}).get("user_agent") or ""),
            language=str((body or {}).get("language") or ""),
        )
        update = turn.get("profile_update")
        result = profile.apply_update(update, run_id, device_id=device)
        if not result.get("ok"):
            self._send_json(400, result)
            return
        self._send_json(200, result)

    def _send_html(self) -> None:
        qs = parse_qs(urlparse(self.path).query)
        found = self._resolve_tenant(qs)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        device = found.id
        target = formatter.resolve_page(
            (qs.get("run") or [""])[0],
            (qs.get("n") or [""])[0],
            device_id=device,
        )
        if target is None:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        self._note_device(device)
        payload = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", formatter.CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_keep(self) -> None:
        qs = parse_qs(urlparse(self.path).query)
        found = self._resolve_tenant(qs)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        folder = (qs.get("dir") or [""])[0]
        name = (qs.get("file") or [""])[0]
        download = str((qs.get("download") or [""])[0]).strip() in {"1", "true", "yes"}
        target = resolve_output_file(folder, name, device_id=found.id)
        if target is None:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if target.suffix.lower() in {".md", ".markdown"}:
            body = target.read_text(encoding="utf-8", errors="replace")
            page = _preview_page(target.name, formatter.render_markdown(body))
            self._send_bytes(page, "text/html; charset=utf-8")
            return
        if target.suffix.lower() == ".pdf":
            payload = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header(
                "Content-Disposition",
                f'{"attachment" if download else "inline"}; filename="{target.name}"',
            )
            self.end_headers()
            self.wfile.write(payload)
            return
        body = target.read_text(encoding="utf-8", errors="replace")
        page = (
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(target.name)}</title></head><body>"
            f"<pre style=\"white-space:pre-wrap;font:14px/1.45 system-ui,sans-serif\">{html.escape(body)}</pre>"
            "</body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def _form_parts(self, raw: bytes) -> tuple[str, list[tuple[str, bytes]]]:
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/" not in ctype.lower():
            raise ValueError("bad_upload")
        header = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = email.message_from_bytes(header + raw, policy=email_default)
        label = ""
        pending = ""
        files: list[tuple[str, bytes]] = []
        for part in msg.walk():
            if part.is_multipart():
                continue
            payload = part.get_payload(decode=True) or b""
            field = str(part.get_param("name", header="content-disposition") or "")
            filename = part.get_filename()
            if field == "name":
                label = payload.decode("utf-8", "replace").strip()
            elif field == "rel":
                pending = payload.decode("utf-8", "replace").strip()
            elif filename or field == "file":
                files.append((pending or filename or "upload", payload))
                pending = ""
        return label, files

    def _upload(self, *, kind: str, check_only: bool = False) -> None:
        if kind == "image" and (ocr_error := expense.photo_ocr_error()):
            persist.ensure_connected()
            run_id = expense.audit_photo_failure(ocr_error, stage="upload")
            self.close_connection = True
            self._send_json(503, {"ok": False, "error": ocr_error, "run_id": run_id})
            return
        if check_only:
            self._send_json(200, {"ok": True})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_length"})
            return
        if length <= 0 or length > 80 * 1024 * 1024:
            self._send_json(400, {"ok": False, "error": "file_too_large"})
            return
        raw = self.rfile.read(length)
        try:
            label, files = self._form_parts(raw)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        if kind == "file":
            if len(files) != 1:
                self._send_json(400, {"ok": False, "error": "one_file"})
                return
            label = label or Path(files[0][0]).name
        elif kind == "image":
            if len(files) != 1:
                self._send_json(400, {"ok": False, "error": "one_file"})
                return
            label = label or Path(files[0][0]).name
        else:
            label = label or "Folder"
        try:
            if kind == "image":
                result = career.store_image(files, label=label)
            else:
                result = career.store_files(files, label=label, kind=kind)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        self._send_json(200, result)

    def _update_resume(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_length"})
            return
        raw = self.rfile.read(max(length, 0)) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        found = self._resolve_tenant(body=body)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        device = found.id
        persist.ensure_connected()
        data = (body or {}).get("profile")
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "bad_profile"})
            return
        try:
            saved = career.save_resume(device, data, merge=bool((body or {}).get("merge")))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc) or "bad_profile"})
            return
        self._send_json(200, {"ok": True, "profile": saved})

    def _send_download(self) -> None:
        qs = parse_qs(urlparse(self.path).query)
        found = self._resolve_tenant(qs)
        if found is None:
            self._send_json(400, {"ok": False, "error": "missing_device"})
            return
        ref = unquote(str((qs.get("ref") or [""])[0])).strip()
        name = unquote(str((qs.get("file") or [""])[0])).strip()
        if ref:
            stored = persist.get_document(found.id, ref, name)
            if stored is None:
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            payload = stored["pdf"]
            download = str((qs.get("download") or [""])[0]).strip() in {"1", "true", "yes"}
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            disposition = "attachment" if download else "inline"
            safe_name = stored["name"].replace('"', "")
            self.send_header("Content-Disposition", f'{disposition}; filename="{safe_name}"')
            self.end_headers()
            self.wfile.write(payload)
            return
        target = resolve_download((qs.get("dir") or [""])[0], (qs.get("file") or [""])[0], device_id=found.id)
        if target is None:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        download = str((qs.get("download") or [""])[0]).strip() in {"1", "true", "yes"}
        suffix = target.suffix.lower()
        if download or suffix == ".pdf":
            payload = target.read_bytes()
            kind = "application/pdf" if suffix == ".pdf" else "application/octet-stream"
            if suffix in {".md", ".markdown", ".txt", ".py", ".csv", ".json", ".js", ".css", ".html"}:
                kind = "text/plain; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            disposition = "attachment" if download else "inline"
            self.send_header("Content-Disposition", f'{disposition}; filename="{target.name}"')
            self.end_headers()
            self.wfile.write(payload)
            return
        body = target.read_text(encoding="utf-8", errors="replace")
        if suffix in {".html", ".htm"}:
            self._send_bytes(formatter.wrap_document(body).encode("utf-8"), "text/html; charset=utf-8")
            return
        if suffix in {".md", ".markdown"}:
            inner = formatter.render_markdown(body)
        else:
            lang = html.escape(suffix.lstrip(".") or "text")
            inner = f'<pre class="code" data-lang="{lang}"><code>{html.escape(body)}</code></pre>'
        self._send_bytes(_preview_page(target.name, inner), "text/html; charset=utf-8")

    def _send_ui(self, path: Path) -> None:
        if not path.is_file():
            self._send_json(500, {"ok": False, "error": "ui_missing"})
            return
        self._send_bytes(ui_version.page_bytes(path, config.REPO_ROOT), "text/html; charset=utf-8")

    def _send_bytes(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _debug_logs(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_length"})
            return
        raw = self.rfile.read(max(length, 0)) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        if not str(config.DEBUG_TOKEN or "").strip():
            self._send_json(503, {"ok": False, "error": "not_configured"})
            return
        if not _debug_token_ok(body, self.headers.get("Authorization") or ""):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        kind = str(body.get("type") or "").strip().casefold()
        if kind not in LOG_TYPES:
            self._send_json(400, {"ok": False, "error": "bad_type"})
            return
        window = _log_window(body)
        if isinstance(window, str):
            self._send_json(400, {"ok": False, "error": window})
            return
        start, end = window
        limit = _log_limit(body.get("limit"))
        grep = str(body.get("grep") or "").strip()
        run_id = str(body.get("run_id") or "").strip()
        status = str(body.get("status") or "").strip()
        thread_id = str(body.get("thread_id") or "").strip()
        if kind == "audit":
            records, truncated = _audit_records(
                start, end, run_id=run_id, status=status, grep=grep, limit=limit
            )
        elif kind == "chat":
            found = self._resolve_tenant(body=body, mint=False)
            if found is None:
                self._send_json(400, {"ok": False, "error": "missing_device"})
                return
            records, truncated = _chat_records(
                found.id,
                start,
                end,
                run_id=run_id,
                thread_id=thread_id,
                grep=grep,
                limit=limit,
            )
        else:
            records, truncated = _process_records(grep=grep, limit=limit)
        payload: dict[str, Any] = {
            "ok": True,
            "type": kind,
            "from": start.isoformat(),
            "to": end.isoformat(),
            "count": len(records),
            "truncated": truncated,
            "records": records,
        }
        self._send_json(200, payload)

    def _career_request(self, action, qs, *, write=False) -> None:
        from pymongo.errors import PyMongoError

        try:
            body = None
            if write:
                if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                    raise career_search.Problem("json_required", 415)
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536:
                        raise ValueError
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict):
                        raise ValueError
                except (ValueError, UnicodeDecodeError):
                    raise career_search.Problem("bad_json") from None
                if action not in {"preferences", "search", "stop-discovery", "ignore", "rebuild",
                                  "apply", "mark-applied", "answers", "check-questions"}:
                    raise career_search.Problem("not_found", 404)
            found = self._resolve_tenant(qs, body, mint=action == "state" and not write)
            if not found:
                raise career_search.Problem("missing_device")
            owner, profile = career_search.profile_for(found.id)
            if write:
                _CAREER.change(owner, profile, action, body)
                data = {}
            elif action == "state":
                data = _CAREER.state(owner, profile)
            elif action == "counts":
                data = {"counts": _CAREER.counts(owner)}
            elif action == "jobs":
                data = _CAREER.page(owner, (qs.get("status") or ["found"])[0], (qs.get("cursor") or [""])[0])
            elif action == "manual-details":
                data = _CAREER.manual_details(owner, profile, (qs.get("key") or [""])[0])
            elif action == "browser-packet":
                key = (qs.get("key") or [""])[0]
                blob = json.dumps(_CAREER.browser_packet(owner, profile, key), ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(blob)))
                self.send_header("Content-Disposition", 'attachment; filename="mayavi-autofill.json"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(blob)
                return
            elif action == "document":
                key, kind = (qs.get("key") or [""])[0], (qs.get("kind") or [""])[0]
                blob = _CAREER.document(owner, key, kind)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(blob)))
                self.send_header("Content-Disposition", f'inline; filename="{kind}.pdf"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(blob)
                return
            else:
                raise career_search.Problem("not_found", 404)
            self._send_json(200, {"ok": True, **data}, no_store=True)
        except career_search.Problem as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.code}, no_store=True)
        except PyMongoError:
            self._send_json(503, {"ok": False, "error": "career_database_unavailable"}, no_store=True)

    def _expense_request(self, action, qs, *, write=False) -> None:
        from pymongo.errors import PyMongoError

        def send(http_status, /, **data):
            try:
                self._send_json(http_status, data, no_store=True)
            except ConnectionError:
                pass  # The browser can cancel when switching expense filters.

        if self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
            return send(403, error="Open Expenses directly in Mayavi.")
        if write and action not in {"receipts", "record", "retry", "rebuild", "sync"}:
            return send(404, error="Not found.")
        found = self._resolve_tenant(mint=not write and action == "ledger")
        if not found:
            return send(400, error="Open the Expenses page before making this request.")

        def receipt_capacity():
            if NO_MODEL:
                return False, "Start Mayavi with a local model to process receipts."
            if not _agent_ram_available("receipt"):
                return False, "No receipt model fits the available RAM. Retry and Re-build will re-enable when one fits."
            return True, ""

        if not write and action == "capacity":
            available, reason = receipt_capacity()
            return send(200, available=available, reason=reason)
        folder = config.DATA_DIR / "expenses-uploads"
        if write:
            try:
                size = int(self.headers.get("Content-Length", ""))
                if size < 0 or self.headers.get("Transfer-Encoding"):
                    raise ValueError
            except ValueError:
                return send(400, error="Missing or invalid request body.")
            if action == "receipts":
                original = self.headers.get("X-Receipt-Name")
                if not original:
                    return send(400, error="Attach a file first.")
                note = unquote(self.headers.get("X-Receipt-Note", "")).strip()
                if len(note) > 2000:
                    return send(400, error="Expense notes can be up to 2,000 characters.")
                try:
                    name = _RECEIPTS.upload(self.rfile, size, unquote(original), found.id, note)
                except EOFError:
                    return send(400, error="The upload was interrupted.")
                except OSError:
                    return send(500, error="Could not save the receipt on the server.")
                return send(201, name=name, message="Original saved. Mayavi will read it when the model is free.")
            if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                return send(415, error="Expected JSON.")
            try:
                if not 0 < size <= 16384:
                    raise ValueError
                body = json.loads(self.rfile.read(size))
                field = body.get("note" if action == "record" else "receipt", "")
                if not isinstance(field, str) or not field.strip() or len(field) > 2000:
                    raise ValueError
                version = body.get("version", "")
                corrections = body.get("corrections", "")
                if not isinstance(version, str) or len(version) > 32 or (
                    not isinstance(corrections, str) or len(corrections) > 2000
                ):
                    raise ValueError
            except (ValueError, AttributeError):
                return send(400, error="Invalid expense note or receipt.")
            if action != "record":
                try:
                    if action == "sync":
                        return send(200, status=_RECEIPTS.sync(field, version))
                    available, reason = receipt_capacity()
                    if not available:
                        return send(503, error=reason, code="agent_ram_unavailable")
                    if action == "rebuild":
                        return send(202, status=_RECEIPTS.rebuild(field, found.id, version, corrections.strip()))
                    status = _RECEIPTS.retry(field, found.id)
                except expense_receipts.ReviewError as exc:
                    return send(exc.status, error=str(exc))
                except OSError:
                    return send(500, error="Could not update the receipt on disk. Try again.")
                if status is None:
                    return send(404, error="Receipt not found.")
                return send(202 if status in {"queued", "running"} else 200, status=status)
            if not _MODEL_TASK.acquire("expense"):
                return send(409, error="The local model is busy. Try again when it finishes.")
            try:
                persist.ensure_connected()
                out = expense.run_expense(field.strip(), lambda _: None, device_id=found.id, no_model=NO_MODEL)
                if not out.get("recorded"):
                    return send(422, error=out.get("answer") or "No expense was recorded.")
                return send(200, recorded=True, message=out["answer"])
            except PyMongoError:
                return send(503, error="Could not check the expense ledger. Try again later.")
            finally:
                _MODEL_TASK.release()
        if action == "preview":
            try:
                return send(200, **_RECEIPTS.preview((qs.get("receipt") or [""])[0]))
            except expense_receipts.ReviewError as exc:
                return send(exc.status, error=str(exc))
        if action.startswith("receipts/"):
            name = action.removeprefix("receipts/")
            path = expense_uploads.receipt_file(folder, name)
            try:
                source = path.open("rb") if path else None
            except OSError:
                source = None
            if source is None:
                return send(404, error="Receipt not found.")
            with source:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    shutil.copyfileobj(source, self.wfile, expense_uploads.CHUNK_SIZE)
                except ConnectionError:
                    pass
            return
        if action not in {"ledger", "stats"}:
            return send(404, error="Not found.")
        view = (qs.get("view") or ["all"])[0]
        if action == "stats":
            if view not in expense_views.SPENDING_VIEWS:
                return send(400, error="Unknown spending view.")
            records, complete = persist_expenses.ledger_snapshot(expense_views.SUMMARY_FIELDS)
            rows = expense_views.ledger_rows(records, details=False)
            return send(200, stats=expense_views.json_amounts(expense_views.statistics(rows, view)), complete=complete)
        try:
            number = max(1, int((qs.get("page") or ["1"])[0]))
        except ValueError:
            return send(400, error="Invalid page number.")
        if view == "added":
            try:
                rows = expense_uploads.stored_uploads(folder)
            except OSError:
                return send(500, error="Could not read receipt upload history.")
            complete = True
        elif view in expense_views.SPENDING_VIEWS:
            records, complete = persist_expenses.ledger_snapshot()
            rows = expense_views.ledger_rows(records)
            if view != "all":
                rows = expense_views.periods(rows, annual=view == "annual")
        else:
            return send(400, error="Unknown expense view.")
        return send(200, complete=complete, **expense_views.json_amounts(expense_views.page(rows, number)))

    def _send_index(self) -> None:
        self._send_ui(UI_FILE)

    def _send_json(self, code: int, payload: dict[str, Any], *, no_store: bool = False, extra_cookie: str = "") -> None:
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        if no_store:
            self.send_header("Cache-Control", "no-store")
        cookie = getattr(self, "_pending_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if extra_cookie:
            self.send_header("Set-Cookie", extra_cookie)
        self.end_headers()
        self.wfile.write(blob)

    def _sse(self, event: str, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False)
        try:
            self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
            self.wfile.flush()
        except OSError:
            return

    def _emit_progress(self, text: str, *, model: str | None = None) -> None:
        name = model if model is not None else models.loaded_short_name()
        update_active_progress(text, model=name)
        payload: dict[str, Any] = {"text": text}
        if name:
            payload["model"] = name
        self._sse("progress", payload)


def _lan_ips() -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(ip: str) -> None:
        text = str(ip or "").strip()
        if not text or text in seen:
            return
        if text.startswith("127.") or text.startswith("169.254.") or text in {"0.0.0.0", "::1"}:
            return
        if ":" in text:
            return
        seen.add(text)
        found.append(text)

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2, stderr=subprocess.DEVNULL)
        for bit in out.split():
            add(bit)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass
    return found


def _print_listen_urls(host: str, port: int) -> None:
    print(f"Mayavi ui  http://{host}:{port}/", flush=True)
    print(f"This machine: http://127.0.0.1:{port}/", flush=True)
    if host in {"127.0.0.1", "localhost", "::1"}:
        return
    others = _lan_ips()
    if host not in {"0.0.0.0", "::", ""} and host not in others:
        others = [host, *others]
    if not others:
        print("LAN: no address found; other devices cannot reach this bind yet.", flush=True)
        return
    print("Other devices on this network:", flush=True)
    for ip in others:
        print(f"  http://{ip}:{port}/", flush=True)


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(config.REPO_ROOT), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return ""


def _watch_git(httpd: ThreadingHTTPServer) -> None:
    global _RESTART
    start = _git_head()
    if not start:
        return
    while True:
        time.sleep(4)
        now = _git_head()
        if now and now != start:
            print(f"git HEAD {start[:7]} -> {now[:7]}; restarting", flush=True)
            _RESTART = True
            httpd.shutdown()
            return


def _reexec() -> None:
    argv = [sys.executable, "-u", *sys.argv]
    os.execv(sys.executable, argv)


def serve(host: str = HOST, port: int = PORT, *, no_model: bool = False) -> None:
    global NO_MODEL
    NO_MODEL = no_model
    rotate_ui_session()
    persist.connect()
    career.bind_cloud(save=persist.save_profile, read=persist.read_profile)
    logger.add_listener(persist.write_audit)
    flags = health.start()
    _CAREER.start()
    _RECEIPTS.start()
    print(f"mongo: {'on' if flags.get('mongo') else 'off'}" + ("" if flags.get("mongo") else f" ({flags.get('mongo_reason') or 'unavailable'})"), flush=True)
    print(f"net: {'on' if flags.get('net') else 'off'}", flush=True)
    try:
        import memory

        memory.start_local(hash_embeddings=no_model)
    except Exception as exc:
        print(f"memory index: {type(exc).__name__}", flush=True)
    httpd = ThreadingHTTPServer((host, port), Handler)
    _print_listen_urls(host, port)
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print("LAN bind: each browser is keyed by Wi-Fi MAC when ARP can see it; cookie/UUID otherwise.", flush=True)
    if no_model:
        print("stub replies (--no-model); weights are not loaded", flush=True)
    threading.Thread(target=_watch_git, args=(httpd,), daemon=True, name="git-watch").start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        return
    finally:
        httpd.server_close()
        _CAREER.stop()
        _RECEIPTS.stop()
        # A Git-triggered exec does not run atexit handlers.
        respond_or_route.RESIDENT.release()
    if _RESTART:
        _reexec()


def main_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mayavi local chat UI")
    parser.add_argument("--no-model", action="store_true", help="Heuristic route + stub reply (no GGUF load)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument(
        "--host",
        default=HOST,
        help="Bind address (default 0.0.0.0, all interfaces). Use 127.0.0.1 for loopback only.",
    )
    args = parser.parse_args(argv)
    serve(args.host, args.port, no_model=args.no_model)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
