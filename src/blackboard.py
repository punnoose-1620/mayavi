"""Committee boards and durable threads. Agents never import this file.

The live board on a Run is ephemeral: create at session start, drop at teardown.
Durable notes live under runtime/state/threads/ as a context card (not votes). Only medium
creates a thread by default. Attaching a thread_id raises a mapped-small run to
medium; a large run may seed from and distill back to the same card.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
import logger
import store
import tenant
from store import Blackboard, Run

ALLOWED_KINDS = {"draft", "critique", "debug", "vote", "rules", "memory"}
FACTORY_ONLY_KINDS = {"rules", "memory"}
CARD_DIGEST = 800
_AGENT_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
_AGENT_THREAD = re.compile(r"^agent_[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
_RENAME = re.compile(r"[/\\]rename-notebook\b", re.I)
_TITLE_INSTRUCTION = re.compile(
    r"^(?:please\s+)?(?:make|rename|change|set|use|call|focus|reflect|name|title)\b",
    re.I,
)


def create_board(run_id: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    if run is None:
        return _factory("createBlackBoard", None, "script", {"ok": False, "error": "no_run"})
    run.blackboard = Blackboard(
        run_id=run_id,
        max_len=config.BLACKBOARD_MAX_LEN,
        max_count=config.BLACKBOARD_MAX_COUNT,
    )
    return _factory("createBlackBoard", run, run.router_agent or "script", {"ok": True})


def set_rules(run_id: str, *, pin_coding_rules: bool = False) -> dict[str, Any]:
    run = store.get_run(run_id)
    if run is None or run.blackboard is None:
        return _factory("setBlackBoardRules", None, "script", {"ok": False, "error": "no_blackboard"})
    if run.blackboard.frozen:
        return _factory("setBlackBoardRules", run, run.router_agent or "script", {"ok": False, "error": "frozen"})
    run.blackboard.frozen = True
    run.rules_frozen = True
    if pin_coding_rules:
        send_message(
            "Coding rules are in force for this run. Full text is in session details via viewSessionDetails. Agents cannot overwrite rules.",
            "rules",
            agent_id=run.router_agent or "script",
            factory=True,
        )
    return _factory("setBlackBoardRules", run, run.router_agent or "script", {"ok": True})


def view_board(run_id: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    if run is None or run.blackboard is None:
        return _factory("viewBlackBoard", run, "script", {"ok": False, "error": "no_blackboard"})
    return _factory(
        "viewBlackBoard",
        run,
        run.router_agent or "script",
        {"ok": True, "messages": run.blackboard.messages},
    )


def send_message(
    body: str,
    kind: str,
    agent_id: str | None = None,
    factory: bool = False,
) -> dict[str, Any]:
    run, agent_id = _need(agent_id)
    if run is None or run.blackboard is None:
        return _tool("sendMessageToBlackboard", run, agent_id, {"ok": False, "error": "no_blackboard"})
    board = run.blackboard
    if kind not in ALLOWED_KINDS:
        return _tool("sendMessageToBlackboard", run, agent_id, {"ok": False, "error": "unknown_kind"})
    if kind in FACTORY_ONLY_KINDS and not factory:
        return _tool(
            "sendMessageToBlackboard",
            run,
            agent_id,
            {"ok": False, "error": "rules_locked" if kind == "rules" else "memory_locked"},
        )
    if len(body) > board.max_len:
        return _tool("sendMessageToBlackboard", run, agent_id, {"ok": False, "error": "too_long"})
    if len(board.messages) >= board.max_count:
        return _tool("sendMessageToBlackboard", run, agent_id, {"ok": False, "error": "cap"})
    role = run.agents[agent_id].role if agent_id in run.agents else "factory"
    msg = {
        "agent_id": agent_id,
        "role": role,
        "kind": kind,
        "body": body,
        "time": datetime.now(timezone.utc).isoformat(),
    }
    board.messages.append(msg)
    return _tool("sendMessageToBlackboard", run, agent_id, {"ok": True, "count": len(board.messages)})


def view_messages(n: int = 20, agent_id: str | None = None) -> dict[str, Any]:
    run, agent_id = _need(agent_id)
    if run is None or run.blackboard is None:
        return _tool("viewBlackboardMessages", run, agent_id, {"ok": False, "error": "no_blackboard"})
    n = max(1, min(int(n), 50))
    items = run.blackboard.messages[-n:]
    return _tool("viewBlackboardMessages", run, agent_id, {"ok": True, "messages": items})


def pin_context_card(run: Run) -> dict[str, Any] | None:
    """Factory-only memory post. select_vote ignores this kind."""
    if not run.thread_id:
        return None
    card = context_card(run.thread or {})
    if not card.strip():
        return None
    return send_message(card[: config.BLACKBOARD_MAX_LEN], "memory", agent_id=run.router_agent or "script", factory=True)


def bind_thread(run: Run, thread_id: str | None, *, lift_small: bool = True) -> None:
    """Apply the CLI thread id after mapRoute. Small never creates a thread on its own."""
    wanted = (thread_id or "").strip() or None
    if wanted:
        loaded = load_thread(wanted, device_id=run.device_id)
        if loaded is None:
            run.notices.append(f"thread_not_found:{wanted}")
        else:
            run.thread_id = loaded["id"]
            run.thread = loaded
            if lift_small and run.level == "small":
                run.level = "medium"
    if run.level in {"medium", "large"} and not run.thread_id:
        created = create_thread(
            title=_title(run.intent or run.user_prompt),
            goal=run.intent,
            prompt=run.user_prompt,
            device_id=run.device_id,
        )
        run.thread_id = created["id"]
        run.thread = created
    if run.thread_id and run.thread is None:
        run.thread = load_thread(run.thread_id, device_id=run.device_id)


def distill(run: Run, answer: str | None) -> None:
    """Write a context card back to the selected thread. Never copies votes or debug."""
    if not run.thread_id:
        return
    thread = run.thread or load_thread(run.thread_id, device_id=run.device_id) or create_thread(
        title=_title(run.intent or run.user_prompt),
        goal=run.intent,
        prompt=run.user_prompt,
        thread_id=run.thread_id,
        device_id=run.device_id,
    )
    thread["goal"] = (run.intent or thread.get("goal") or "")[:200]
    thread["title"] = thread.get("title") or _title(run.intent or run.user_prompt)
    if not thread.get("initial_prompt"):
        thread["initial_prompt"] = (run.user_prompt or "")[:800]
    thread["last_prompt"] = (run.user_prompt or "")[:300]
    thread["last_answer"] = (answer or "")[:CARD_DIGEST]
    thread["last_run_id"] = run.run_id
    thread["last_level"] = run.level
    thread["updated"] = _now()
    artifacts = list(thread.get("artifacts") or [])
    if run.keep_path is not None:
        note = str(run.keep_path)
        if run.ship_unlocked:
            artifacts = _uniq(artifacts + [f"shipped:{note}"])
        else:
            artifacts = _uniq(artifacts + [f"keep:{note}"])
    thread["artifacts"] = artifacts[-8:]
    if run.ship_unlocked and run.keep_path is not None and run.keep_path.is_dir():
        sources = list(thread.get("sources") or [])
        for path in sorted(run.keep_path.rglob("*")):
            if path.is_file():
                sources = _uniq(sources + [path.name])
        thread["sources"] = sources[-12:]
    open_items = list(thread.get("open") or [])
    if run.level == "large" and not run.ship_unlocked:
        open_items = _uniq(open_items + ["committee did not ship"])
    elif run.level == "large" and run.ship_unlocked:
        open_items = [item for item in open_items if item != "committee did not ship"]
    thread["open"] = open_items[-8:]
    decisions = list(thread.get("decisions") or [])
    if run.coding:
        decisions = _uniq(decisions + ["coding rules in force on coding runs"])
    thread["decisions"] = decisions[-8:]
    save_thread(thread)
    run.thread = thread


def shipped_keep_paths(thread: dict[str, Any] | None) -> list[str]:
    """Keep folders recorded on a durable thread after a ship."""
    out: list[str] = []
    for item in (thread or {}).get("artifacts") or []:
        text = str(item)
        if text.startswith("shipped:"):
            out.append(text[8:])
    return out


def context_card(thread: dict[str, Any]) -> str:
    """The only text copied onto a live committee board from a durable thread."""
    lines = [
        f"thread: {thread.get('id') or ''}",
        f"title: {thread.get('title') or ''}",
        f"goal: {thread.get('goal') or ''}",
    ]
    if thread.get("last_prompt"):
        lines.append(f"last_prompt: {thread['last_prompt']}")
    sources = thread.get("sources") or []
    if sources:
        lines.append("sources:")
        for src in sources[:6]:
            lines.append(f"- {src}")
    artifacts = thread.get("artifacts") or []
    if artifacts:
        lines.append("artifacts:")
        for item in artifacts[:6]:
            lines.append(f"- {item}")
    decisions = thread.get("decisions") or []
    if decisions:
        lines.append("decisions:")
        for item in decisions[:6]:
            lines.append(f"- {item}")
    open_items = thread.get("open") or []
    if open_items:
        lines.append("open:")
        for item in open_items[:6]:
            lines.append(f"- {item}")
    digest = (thread.get("last_answer") or "").strip()
    if digest:
        lines.append("digest:")
        lines.append(digest[:CARD_DIGEST])
    return "\n".join(lines).strip()


def create_thread(
    *,
    title: str,
    goal: str = "",
    prompt: str = "",
    thread_id: str | None = None,
    device_id: str | None = None,
) -> dict[str, Any]:
    tid = thread_id or f"thr_{uuid.uuid4().hex[:12]}"
    now = _now()
    thread = {
        "id": tid,
        "title": _title(title),
        "goal": (goal or "")[:200],
        "initial_prompt": (prompt or "")[:800],
        "last_prompt": (prompt or "")[:300],
        "last_answer": "",
        "last_run_id": None,
        "last_level": None,
        "sources": [],
        "artifacts": [],
        "decisions": [],
        "open": [],
        "device": tenant.parse_device_id(device_id) or "",
        "agent": agent_slug(tid) if is_agent_thread(tid) else "",
        "created": now,
        "updated": now,
    }
    save_thread(thread)
    return thread


def list_threads(device_id: str | None = None) -> list[dict[str, Any]]:
    """Durable notebooks (medium and large). Live committee boards are not listed."""
    return _list_cards(device_id, agents=False)


def list_workbooks(device_id: str | None = None) -> list[dict[str, Any]]:
    """Human notebooks plus durable agent workbooks for that device."""
    return _list_cards(device_id, agents=True)


def _list_cards(device_id: str | None, *, agents: bool) -> list[dict[str, Any]]:
    did = tenant.parse_device_id(device_id)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    if did:
        try:
            import persist_notebooks

            listed = persist_notebooks.getNotebooksByCreator(did)
        except Exception:
            listed = {"ok": False}
        if listed.get("ok"):
            for row in listed.get("notebooks") or []:
                nid = str(row.get("id") or "").strip()
                if not nid or nid in seen:
                    continue
                if not agents and is_agent_thread(nid):
                    continue
                if not agents and not nid.startswith("thr_"):
                    continue
                if agents and not (nid.startswith("thr_") or is_agent_thread(nid)):
                    continue
                seen.add(nid)
                item = {
                    "id": nid,
                    "title": row.get("title") or nid,
                    "updated": row.get("updated"),
                }
                if is_agent_thread(nid):
                    item["agent"] = agent_slug(nid) or ""
                rows.append(item)
    folder = _thread_dir(device_id)
    if folder is not None and folder.is_dir():
        names = ["thr_*.json"]
        if agents:
            names.append("agent_*.json")
        paths = []
        for pattern in names:
            paths.extend(folder.glob(pattern))
        paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for path in paths:
            blob = _load_thread_file(path.stem, device_id=device_id)
            if blob is None or blob["id"] in seen:
                continue
            try:
                import persist as persist_mod
            except Exception:
                persist_mod = None
            if persist_mod is not None and persist_mod.ready() and not blob.get("_pending_sync"):
                continue
            seen.add(blob["id"])
            item = {
                "id": blob["id"],
                "title": blob.get("title") or blob["id"],
                "updated": blob.get("updated"),
                "last_level": blob.get("last_level"),
            }
            if blob.get("agent"):
                item["agent"] = blob.get("agent") or ""
            rows.append(item)
    return rows


def resolve_workbook(device_id: str, workbook: str) -> dict[str, Any] | None:
    """Load a thr_ or agent_ card. Agent names are accepted as well as ids."""
    did = tenant.parse_device_id(device_id)
    wanted = str(workbook or "").strip()
    if not did or not wanted:
        return None
    loaded = load_thread(wanted, device_id=did)
    if loaded is not None:
        return loaded
    tid = agent_thread_id(wanted)
    if tid:
        return load_thread(tid, device_id=did)
    return None


def load_thread(thread_id: str, device_id: str | None = None) -> dict[str, Any] | None:
    did = tenant.parse_device_id(device_id)
    tid = str(thread_id or "").strip()
    if did and tid:
        try:
            import persist_notebooks

            got = persist_notebooks.getNotebookContentById(tid, did)
        except Exception:
            got = {"ok": False}
        if got.get("ok"):
            blob = got.get("content")
            if isinstance(blob, dict) and str(blob.get("id") or tid) == tid:
                blob = dict(blob)
                blob.pop("_pending_sync", None)
                blob["id"] = tid
                if got.get("title") and not blob.get("title"):
                    blob["title"] = got["title"]
                return blob
    return _load_thread_file(tid, device_id=device_id)


def _load_thread_file(thread_id: str, device_id: str | None = None) -> dict[str, Any] | None:
    path = _thread_path(thread_id, device_id=device_id)
    if path is None or not path.is_file():
        return None
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(blob, dict) or blob.get("id") != thread_id:
        return None
    owner = tenant.parse_device_id(blob.get("device"))
    wanted = tenant.parse_device_id(device_id)
    if wanted and owner and owner != wanted:
        return None
    return blob


def save_thread(thread: dict[str, Any]) -> Path:
    device_id = tenant.parse_device_id(thread.get("device"))
    folder = _thread_dir(device_id)
    if folder is None:
        raise ValueError("bad_thread_id")
    folder.mkdir(parents=True, exist_ok=True)
    path = _thread_path(str(thread["id"]), device_id=device_id)
    if path is None:
        raise ValueError("bad_thread_id")
    blob = dict(thread)
    queued = True
    if device_id:
        try:
            import persist_notebooks

            existing = persist_notebooks.getNotebookContentById(str(blob["id"]), device_id)
            if existing.get("ok"):
                out = persist_notebooks.updateNotebookById(str(blob["id"]), device_id, blob)
            else:
                out = persist_notebooks.createNotebook(device_id, blob, notebook_id=str(blob["id"]))
            queued = bool(out.get("queued")) or not out.get("ok")
        except Exception:
            queued = True
    if queued:
        blob["_pending_sync"] = True
        path.write_text(json.dumps(blob, indent=2), encoding="utf-8")
        return path
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return path


def vote_side(body: str | None) -> str | None:
    text = str(body or "").strip().lower()
    if not text:
        return None
    token = text.split()[0].strip(".,:;!")
    if token in {"ship", "accept", "approve"}:
        return "ship"
    if token in {"reject", "deny"}:
        return "reject"
    return None


def last_ship_votes(run: Run) -> dict[str, str]:
    last: dict[str, str] = {}
    if run.blackboard is None:
        return last
    for msg in run.blackboard.messages:
        if msg.get("kind") != "vote":
            continue
        side = vote_side(msg.get("body"))
        agent_id = msg.get("agent_id")
        if side and agent_id:
            last[str(agent_id)] = side
    return last


def protocol_bodies(run: Run, kind: str) -> list[str]:
    if run.blackboard is None:
        return []
    return [
        str(m.get("body") or "")
        for m in run.blackboard.messages
        if m.get("kind") == kind
    ]


def _thread_dir(device_id: str | None) -> Path | None:
    did = tenant.parse_device_id(device_id)
    if did:
        root = tenant.device_dir(did)
        if root is None:
            return None
        return root / "threads"
    return config.THREADS_DIR


def agent_slug(name: str) -> str | None:
    """Stable id for an invoking agent. Empty or punctuation-only names are rejected."""
    text = str(name or "").strip()
    if text.startswith("agent_"):
        text = text[6:]
    slug = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:40]
    if not slug or not _AGENT_SLUG.fullmatch(slug):
        return None
    return slug


def agent_thread_id(name: str) -> str | None:
    slug = agent_slug(name)
    return f"agent_{slug}" if slug else None


def is_agent_thread(thread_id: str | None) -> bool:
    return bool(_AGENT_THREAD.fullmatch(str(thread_id or "").strip()))


def ensure_agent_thread(device_id: str, agent_name: str) -> dict[str, Any] | None:
    """One durable workbook per device + agent name. Creates it on first call."""
    did = tenant.parse_device_id(device_id)
    tid = agent_thread_id(agent_name)
    slug = agent_slug(agent_name)
    if not did or not tid or not slug:
        return None
    loaded = load_thread(tid, device_id=did)
    if loaded is not None:
        return loaded
    return create_thread(title=slug.replace("-", " "), thread_id=tid, device_id=did)


def _thread_path(thread_id: str, device_id: str | None = None) -> Path | None:
    name = (thread_id or "").strip()
    if "/" in name or "\\" in name or ".." in name:
        return None
    if name.startswith("thr_"):
        if not name[4:].replace("_", "").isalnum():
            return None
    elif not _AGENT_THREAD.fullmatch(name):
        return None
    folder = _thread_dir(device_id)
    if folder is None:
        return None
    return folder / f"{name}.json"


def _title(text: str) -> str:
    clean = " ".join(str(text or "").split())
    return (clean or "untitled")[:80]


def wants_rename(prompt: str) -> bool:
    return bool(_RENAME.search(prompt or ""))


def strip_rename(prompt: str) -> str:
    return _RENAME.sub(" ", prompt or "").strip()


def clean_title(raw: str) -> str:
    """One-line notebook name. Empty when the model dumped JSON or a slash tag."""
    text = str(raw or "").strip().strip("\"'`")
    if not text:
        return ""
    text = text.splitlines()[0].strip().strip("\"'`")
    text = _RENAME.sub(" ", text)
    text = re.sub(r"^title:\s*", "", text, flags=re.I).strip()
    text = re.sub(r"\s+", " ", text).strip(" .-")
    if not text or text[:1] == "{":
        return ""
    cleaned = _title(text)
    if cleaned.casefold() in {"untitled", "notebook", "plan"}:
        return ""
    return cleaned


def fallback_title(hint: str, content: str, initial: str, current: str) -> str:
    heading = _first_heading(content)
    cleaned_hint = clean_title(hint)
    if cleaned_hint and not _TITLE_INSTRUCTION.search(cleaned_hint):
        return cleaned_hint
    for source in (heading, initial, current):
        cleaned = clean_title(source)
        if cleaned:
            return cleaned
    return _title(current or heading or initial or "Notebook")


def rename_notebook_turn(
    prompt: str,
    status,
    *,
    device_id: str = "",
    thread_id: str | None = None,
    no_model: bool = False,
    complete=None,
) -> dict[str, Any]:
    """Host-only rename. The tag is the gate; workers never get a rename tool."""
    hint = strip_rename(prompt or "")
    try:
        import planner as planner_mod

        hint = planner_mod.strip_finalize(hint)
    except Exception:
        pass
    wanted = str(thread_id or "").strip() or None
    thread = load_thread(wanted, device_id=device_id) if wanted else None
    if thread is None:
        return {
            "ok": True,
            "answer": "Select a notebook, then include /rename-notebook. You can say what the name should reflect.",
            "level": "rename",
            "shape": "rename",
            "documents": [],
            "notices": ["rename_no_notebook"],
            "thread_id": wanted,
            "stopped": False,
        }
    if status:
        status("Renaming notebook")
    body = _notebook_body(thread)
    initial = str(thread.get("initial_prompt") or thread.get("goal") or thread.get("last_prompt") or "")
    current = str(thread.get("title") or "")
    raw = ""
    if complete is not None:
        raw = str(complete(_rename_messages(current, initial, hint, body)) or "")
    elif no_model:
        raw = fallback_title(hint, body, initial, current)
    else:
        raw = _model_title(current, initial, hint, body)
    title = clean_title(raw) or fallback_title(hint, body, initial, current)
    thread["title"] = title
    thread["updated"] = _now()
    save_thread(thread)
    pack_info = None
    plannerish = str(thread.get("kind") or "") == "planner" or bool(thread.get("planner_pack"))
    try:
        import planner as planner_mod

        pack = planner_mod.resolve_pack(thread)
        if pack is not None:
            planner_mod.set_pack_title(pack, title)
            pack_info = planner_mod.pack_folder(pack)
            plannerish = True
    except Exception:
        pass
    out: dict[str, Any] = {
        "ok": True,
        "answer": f"Notebook renamed to {title}.",
        "level": "planner" if plannerish else "rename",
        "shape": "planner" if plannerish else "rename",
        "documents": [],
        "notices": [],
        "thread_id": thread["id"],
        "stopped": False,
    }
    if pack_info:
        out["pack"] = pack_info
    return out


def _first_heading(content: str) -> str:
    for line in str(content or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("#"):
            return text.lstrip("#").strip()
        return text[:80]
    return ""


def _notebook_body(thread: dict[str, Any]) -> str:
    parts: list[str] = []
    try:
        import planner as planner_mod

        pack = planner_mod.resolve_pack(thread)
        if pack is not None:
            plan = pack / planner_mod.PLAN_MD
            if plan.is_file():
                parts.append(plan.read_text(encoding="utf-8", errors="replace")[:6000])
            listing = planner_mod.file_listing(pack)
            if listing:
                parts.append(listing)
    except Exception:
        pass
    digest = str(thread.get("last_answer") or "").strip()
    if digest:
        parts.append(digest[:3000])
    card = context_card(thread)
    if card:
        parts.append(card)
    return "\n\n".join(parts).strip()[:8000]


def _rename_messages(current: str, initial: str, hint: str, body: str) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "You name a notebook. Reply with the title only. "
                "One line, 3 to 10 words. No quotes, no slash tags, no explanation. "
                "Use the notebook content and the original user prompt. "
                "Honor the user's rename hint when they say what the name should reflect."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Current title: {current or '(none)'}\n"
                f"Original prompt: {initial or '(none)'}\n"
                f"User hint: {hint or '(none — pick a specific title from the content)'}\n\n"
                f"Notebook:\n{(body or '')[:6000]}"
            ),
        },
    ]


def _model_title(current: str, initial: str, hint: str, body: str) -> str:
    import models

    role = models.pick_largest_role() or models.pick_plan_role()
    loaded = models.loadModel(role)
    if not loaded.get("ok"):
        return ""
    try:
        result = models.generate(
            role,
            messages=_rename_messages(current, initial, hint, body),
            max_tokens=48,
            temperature=0.2,
        )
        if not result.get("ok"):
            return ""
        return str(result.get("text") or "")
    except Exception:
        return ""
    finally:
        models.unloadModel()


def _uniq(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _need(agent_id: str | None) -> tuple[Any, str | None]:
    if not agent_id:
        return None, None
    return store.run_for_agent(agent_id), agent_id


def _factory(tool: str, run: Run | None, agent_name: str, result: dict[str, Any]) -> dict[str, Any]:
    return logger.finish(
        event="factory",
        tool=tool,
        run_id=None if run is None else run.run_id,
        agent_name=agent_name,
        result=result,
        level=None if run is None else run.level,
        stakes=None if run is None else run.stakes,
        mail_cal=None if run is None else run.mail_cal,
    )


def _tool(tool: str, run: Any, agent_id: str | None, result: dict[str, Any], summary: str = "") -> dict[str, Any]:
    return logger.finish(
        event="tool",
        tool=tool,
        run_id=None if run is None else run.run_id,
        agent_name=agent_id,
        result=result,
        level=None if run is None else run.level,
        stakes=None if run is None else run.stakes,
        mail_cal=None if run is None else run.mail_cal,
        summary=summary,
    )
