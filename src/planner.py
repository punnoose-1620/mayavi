"""Planner host: durable pack, filename jail, OCR ingest, Markdown plan, host PDF.

Agents never import this file. Factory workers see only the MCP wrappers.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import blackboard
import config
import file_tools
import paging

PLAN_MD = "plan.md"
PLAN_PDF = "plan.pdf"
TASK_JSON = "task.json"
PDF_MAX_BYTES = 2 * 1024 * 1024
MAX_FILES = 40
MAX_FILE_BYTES = 20 * 1024 * 1024
THIN_PAGE = 40
_HIDDEN = {TASK_JSON, PLAN_PDF, "visits.json"}
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_TOOL_STUB = re.compile(r"^the last tool failed\b", re.I)
_FINALIZE = re.compile(r"[/\\]finalize", re.I)
_DOC_EXT = {".pdf", ".html", ".htm", ".txt", ".md", ".csv", ".json", ".docx", ".xlsx"}
_MONTH_YEAR = re.compile(
    r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|"
    r"july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)"
    r"\s+(\d{4})\b",
    re.I,
)
_YEAR = re.compile(r"\b(20\d{2}|19\d{2})\b")
_LEAD = re.compile(
    r"^(?:please\s+)?(?:help me\s+)?(?:i want to\s+)?(?:let'?s\s+)?"
    r"(?:plan|planning|write|draft|make|create)\s+(?:a|an|the|my)?\s*",
    re.I,
)
_MONTH_ABBR = {
    "january": "Jan",
    "jan": "Jan",
    "february": "Feb",
    "feb": "Feb",
    "march": "Mar",
    "mar": "Mar",
    "april": "Apr",
    "apr": "Apr",
    "may": "May",
    "june": "Jun",
    "jun": "Jun",
    "july": "Jul",
    "jul": "Jul",
    "august": "Aug",
    "aug": "Aug",
    "september": "Sep",
    "sept": "Sep",
    "sep": "Sep",
    "october": "Oct",
    "oct": "Oct",
    "november": "Nov",
    "nov": "Nov",
    "december": "Dec",
    "dec": "Dec",
}

MENU = """Planner is on. Describe the plan (dates, constraints, people). A research folder is optional.

The local model reads files in this notebook's pack by filename, rewrites plan.md each turn, and the host turns that Markdown into plan.pdf when the prompt includes /finalize (or \\finalize). Include /rename-notebook (or \\rename-notebook) to have the larger model rename this notebook from the plan and the original brief. Check Web to search or open URLs from the pack or brief."""


def wants_finalize(prompt: str) -> bool:
    return bool(_FINALIZE.search(prompt or ""))


def strip_finalize(prompt: str) -> str:
    return _FINALIZE.sub(" ", prompt or "").strip()


def notebook_title(prompt: str, when: datetime | None = None) -> str:
    """Topic plus month-year. Missing date uses the current month."""
    now = when or datetime.now()
    text = blackboard.strip_rename(strip_finalize(prompt or ""))
    match = _MONTH_YEAR.search(text)
    if match:
        month = _MONTH_ABBR[match.group(1).casefold()]
        year = match.group(2)
        text = (text[: match.start()] + " " + text[match.end() :]).strip()
    else:
        month = now.strftime("%b")
        year_match = _YEAR.search(text)
        year = year_match.group(1) if year_match else str(now.year)
        if year_match:
            text = (text[: year_match.start()] + " " + text[year_match.end() :]).strip()
    cleaned = _LEAD.sub("", text)
    cleaned = re.sub(r"\b(?:in|for|on|to)\b", " ", cleaned, flags=re.I)
    words = [part for part in cleaned.split() if part]
    topic = " ".join(_title_word(word) for word in words[:6]).strip() or "Plan"
    return f"{topic} {month} {year}"[:80]


def is_planner_thread(thread: dict[str, Any] | None) -> bool:
    if not isinstance(thread, dict):
        return False
    if str(thread.get("kind") or "") == "planner":
        return True
    if str(thread.get("planner_pack") or "").strip():
        return True
    return any(str(item).startswith("planner:") for item in (thread.get("artifacts") or []))


def pack_rel(pack: Path) -> str:
    try:
        return pack.resolve().relative_to(config.OUTPUTS.resolve()).as_posix()
    except ValueError:
        return pack.name


def resolve_pack(thread: dict[str, Any] | None) -> Path | None:
    if not isinstance(thread, dict):
        return None
    rel = str(thread.get("planner_pack") or "").strip().replace("\\", "/")
    if not rel:
        for item in thread.get("artifacts") or []:
            text = str(item)
            if text.startswith("planner:"):
                rel = text[8:].strip().replace("\\", "/")
                break
    if not rel:
        return None
    parts = [part for part in rel.split("/") if part and part not in {".", ".."}]
    if not parts:
        return None
    pack = (config.OUTPUTS.joinpath(*parts)).resolve()
    try:
        pack.relative_to(config.OUTPUTS.resolve())
    except ValueError:
        return None
    if not pack.is_dir():
        return None
    return pack


def create_pack(
    *,
    device_id: str,
    title: str,
    brief: str,
    thread_id: str,
    folder_meta: dict[str, Any] | None = None,
) -> Path:
    slug = _slug(title)
    root = _planner_root(device_id)
    pack = _unique_dir(root, slug, thread_id)
    pack.mkdir(parents=True, exist_ok=True)
    task = {
        "title": title,
        "brief": (brief or "")[:2000],
        "created": _now(),
        "thread_id": thread_id,
        "folder_name": _meta_name(folder_meta),
        "folder_rel": _meta_rel(folder_meta),
        "files": [],
        "ocr": [],
    }
    _save_task(pack, task)
    if not (pack / PLAN_MD).is_file():
        (pack / PLAN_MD).write_text(f"# {title}\n\n", encoding="utf-8")
    return pack


def attach_pack(thread: dict[str, Any], pack: Path) -> None:
    thread["kind"] = "planner"
    thread["planner_pack"] = pack_rel(pack)
    artifacts = list(thread.get("artifacts") or [])
    mark = f"planner:{pack_rel(pack)}"
    if mark not in artifacts:
        artifacts.append(mark)
    thread["artifacts"] = artifacts[-8:]
    blackboard.save_thread(thread)


def ingest_upload(
    pack: Path,
    folder_row: dict[str, Any] | None,
    *,
    status=None,
    folder_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Copy uploaded planner files into the pack. Never opens a client filesystem path."""
    notices: list[str] = []
    names: list[str] = []
    ocr_names: list[str] = []
    pending: list[dict[str, Any]] = []
    if folder_row:
        root = _upload_root(folder_row)
        if root is not None:
            if status:
                status("Planner: storing sources")
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                if len(names) >= MAX_FILES:
                    notices.append("folder_truncated")
                    break
                stored = _store_file(pack, path.name, path.read_bytes())
                if not stored:
                    continue
                names.append(stored)
                if Path(stored).suffix.lower() == ".pdf":
                    pending.append({"name": stored, "path": pack / stored})
    extract_jobs: list[dict[str, Any]] = []
    for item in pending:
        pages, images = _pdf_pages(item["path"])
        extract_jobs.append({"name": item["name"], "pages": pages, "images": images})
    if any(job["images"] for job in extract_jobs):
        filled = _ocr_pages(extract_jobs, status)
        if filled is None:
            notices.append("ocr_skipped")
        else:
            extract_jobs = filled
            ocr_names = [job["name"] for job in extract_jobs if job.get("ocr")]
    for job in extract_jobs:
        text = "\n\n".join(str(page or "").strip() for page in job["pages"]).strip()
        if text:
            _write_extract(pack, job["name"], text)
    task = load_task(pack)
    files = _uniq(list(task.get("files") or []) + names)
    task["files"] = files
    task["ocr"] = _uniq(list(task.get("ocr") or []) + ocr_names)
    if folder_meta:
        if _meta_name(folder_meta):
            task["folder_name"] = _meta_name(folder_meta)
        if _meta_rel(folder_meta):
            task["folder_rel"] = _meta_rel(folder_meta)
    _save_task(pack, task)
    return {"ok": True, "files": names, "ocr": ocr_names, "notices": notices}


def list_files(pack: Path, name: str | None = None, type: str | None = None) -> dict[str, Any]:
    if not _inside(pack):
        return {"ok": False, "error": "path_denied"}
    needle = str(name or "").strip().lower()
    suffix = _dot(type)
    hits: list[dict[str, str]] = []
    for path in sorted(pack.iterdir()):
        if not path.is_file() or _hidden(path.name):
            continue
        if needle and needle not in path.name.lower():
            continue
        if suffix and path.suffix.lower() != suffix:
            continue
        hits.append({"name": path.name})
        if len(hits) >= config.SEARCH_CAP:
            break
    return {"ok": True, "hits": hits, "count": len(hits)}


def read_named(
    pack: Path,
    name: str | None = None,
    directory: str | None = None,
    file_path: str | None = None,
    start: int = 1,
    end: int = 1,
) -> dict[str, Any]:
    asked = _leaf_arg(name) or _leaf_arg(file_path)
    target, err, files = _resolve_in_pack(pack, asked)
    if err:
        payload = {"ok": False, "error": err, "files": files}
        if asked:
            payload["asked"] = asked
        return payload
    if target is None or _hidden(target.name):
        return {"ok": False, "error": "path_denied", "files": files}
    extract = _extract_path(pack, target.name)
    try:
        if extract is not None and extract.is_file():
            text = extract.read_text(encoding="utf-8", errors="replace")
            chunk, s, e, total = paging.slice_chars(text, start, end)
            payload = {"text": chunk, "start": s, "end": e, "total_pages": total}
        else:
            payload = file_tools._read_dispatch(target, start or 1, end or 1)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "name": target.name}
    payload["ok"] = True
    payload["name"] = target.name
    return payload


def _norm_plan_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").casefold()).strip()


def _h2_blocks(content: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    heading = ""
    buf: list[str] = []
    for line in (content or "").replace("\r\n", "\n").split("\n"):
        if line.startswith("## "):
            if heading or any(part.strip() for part in buf):
                blocks.append((heading, "\n".join(buf).strip()))
            heading = line[3:].strip()
            buf = []
            continue
        buf.append(line)
    if heading or any(part.strip() for part in buf):
        blocks.append((heading, "\n".join(buf).strip()))
    return blocks


def _goal_body(content: str) -> str:
    for heading, body in _h2_blocks(content):
        if heading.casefold() == "goal":
            return body
    return ""


def _echoes_brief(text: str, brief: str) -> bool:
    left = _norm_plan_text(text)
    right = _norm_plan_text(brief)
    if len(left) < 40 or len(right) < 40:
        return False
    if left in right or right in left:
        return True
    window = right[: max(len(left), 80)]
    return SequenceMatcher(None, left, window).ratio() >= 0.86


def plan_issues(content: str, brief: str = "") -> str | None:
    """Host gates for a pasted brief or a Goal-only draft."""
    body = str(content or "").strip()
    if not body:
        return "empty_content"
    headings = [heading for heading, _chunk in _h2_blocks(body) if heading]
    goal = _goal_body(body)
    if _echoes_brief(goal, brief) or _echoes_brief(re.sub(r"^#+\s+.*$", " ", body, flags=re.M), brief):
        return "rephrase_goal"
    others = [heading for heading in headings if heading.casefold() != "goal"]
    words = re.findall(r"[A-Za-z0-9]+", goal or body)
    if headings and not others and len(words) < 120:
        return "thin_plan"
    return None


def update_plan(pack: Path, content: str) -> dict[str, Any]:
    if not _inside(pack):
        return {"ok": False, "error": "path_denied"}
    body = str(content or "").strip()
    if not body:
        return {"ok": False, "error": "empty_content"}
    err = plan_issues(body, str(load_task(pack).get("brief") or ""))
    if err:
        return {"ok": False, "error": err}
    dest = pack / PLAN_MD
    dest.write_text(body + ("" if body.endswith("\n") else "\n"), encoding="utf-8")
    return {"ok": True, "name": PLAN_MD}


def write_plan_pdf(pack: Path) -> dict[str, Any]:
    if not _inside(pack):
        return {"ok": False, "error": "path_denied"}
    md = pack / PLAN_MD
    if not md.is_file():
        return {"ok": False, "error": "missing_plan"}
    text = md.read_text(encoding="utf-8", errors="replace")
    dest = pack / PLAN_PDF
    try:
        _markdown_pdf(dest, text)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    size = dest.stat().st_size if dest.is_file() else 0
    if size > PDF_MAX_BYTES:
        try:
            dest.unlink()
        except OSError:
            pass
        return {"ok": False, "error": "pdf_too_large"}
    return {"ok": True, "name": PLAN_PDF, "dir": pack_rel(pack), "bytes": size}


def set_pack_title(pack: Path, title: str) -> None:
    """Display title on task.json. Does not move the pack folder."""
    if not _inside(pack):
        return
    task = load_task(pack)
    task["title"] = str(title or "").strip()[:80]
    _save_task(pack, task)


def load_task(pack: Path) -> dict[str, Any]:
    path = pack / TASK_JSON
    if not path.is_file():
        return {}
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return blob if isinstance(blob, dict) else {}


def file_listing(pack: Path) -> str:
    names = [path.name for path in sorted(pack.iterdir()) if path.is_file() and not _hidden(path.name)]
    if not names:
        return "No source files in this pack yet. Plan from the user brief."
    return "Files in this pack (read with filename only): " + ", ".join(names)


def run_planner_session(
    prompt: str,
    status,
    *,
    device_id: str = "",
    no_model: bool = False,
    thread_id: str | None = None,
    folder_row: dict[str, Any] | None = None,
    folder_meta: dict[str, Any] | None = None,
    web: Any = False,
) -> dict[str, Any]:
    """Create or continue a planner notebook, then run the factory tool loop."""
    from skills import host

    text = blackboard.strip_rename(strip_finalize(prompt or ""))
    finalize = wants_finalize(prompt or "")
    wanted = str(thread_id or "").strip() or None
    thread = blackboard.load_thread(wanted, device_id=device_id) if wanted else None
    if thread is not None and not is_planner_thread(thread):
        thread = None
    if thread is None:
        if not text and folder_row is None:
            return host.result("planner", MENU)
        title = notebook_title(text or _meta_name(folder_meta) or "Plan")
        thread = blackboard.create_thread(
            title=title,
            goal=title,
            prompt=text,
            device_id=device_id,
        )
    title = str(thread.get("title") or notebook_title(text or "Plan"))
    pack = resolve_pack(thread)
    if pack is None:
        pack = create_pack(
            device_id=device_id,
            title=title,
            brief=text,
            thread_id=str(thread["id"]),
            folder_meta=folder_meta,
        )
        attach_pack(thread, pack)
    notices: list[str] = []
    if folder_row or folder_meta:
        ingested = ingest_upload(pack, folder_row, status=status, folder_meta=folder_meta)
        notices.extend(ingested.get("notices") or [])
    if no_model:
        stub = f"# {title}\n\nStub plan (no local model).\n\n{file_listing(pack)}\n"
        update_plan(pack, stub)
        documents = _documents(pack, finalize=False)
        out = host.result("planner", stub, notices=notices, documents=documents)
        out["thread_id"] = thread["id"]
        out["run_id"] = ""
        out["pack"] = pack_folder(pack)
        return out
    if status:
        status("Planner: writing the plan")
    extra = file_listing(pack)
    if web:
        import planner_web

        extra += "\n" + planner_web.visit_listing(pack)
    extra += (
        "\nRewrite plan.md with update_plan before the user-facing final. "
        "Open with your understanding of the job (not a paste of the user message). "
        "Write a complete plan for this kind of task — not a trip template. "
        "Include what you found, what you recommend, and what is still unknown. "
        "Ground the plan in pack files"
        + (" and pages you actually opened" if web else "")
        + ". Do not invent sources."
    )
    import executor
    import router

    fields = router.heuristic_route(text or title)
    result = executor.run_session(
        text or title,
        fields,
        thread_id=str(thread["id"]),
        device_id=device_id,
        extra_system=extra,
        lift_small_thread=False,
        planner_pack=str(pack),
        web=bool(web),
    )
    answer = str(result.get("answer") or "").strip()
    existing = (pack / PLAN_MD).read_text(encoding="utf-8", errors="replace") if (pack / PLAN_MD).is_file() else ""
    if finalize:
        if not existing.strip() or existing.strip() == f"# {title}":
            if answer:
                update_plan(pack, answer)
    elif answer and not is_tool_stub(answer):
        written = update_plan(pack, answer)
        if not written.get("ok") and existing.strip() and not is_tool_stub(existing):
            answer = existing.strip()
    pdfs: list[dict[str, str]] = [
        row
        for row in (result.get("pdfs") or [])
        if isinstance(row, dict) and str(row.get("name") or "") == PLAN_PDF
    ]
    if finalize:
        if status:
            status("Planner: writing plan.pdf")
        written = write_plan_pdf(pack)
        if not written.get("ok"):
            notices.append(str(written.get("error") or "pdf_failed"))
        else:
            from urllib.parse import urlencode

            rel = pack_rel(pack)
            pdfs = [
                {
                    "name": PLAN_PDF,
                    "dir": rel,
                    "url": "/keep?" + urlencode({"dir": rel, "file": PLAN_PDF, "device": device_id or ""}),
                }
            ]
            if not answer:
                answer = existing.strip() or f"Wrote {PLAN_PDF}."
    result["answer"] = answer or result.get("answer") or ""
    result["notices"] = list(result.get("notices") or []) + notices
    result["shape"] = "planner"
    result["level"] = result.get("level") or "planner"
    result["thread_id"] = thread["id"]
    result["documents"] = _documents(pack, finalize=finalize)
    result["pdfs"] = pdfs
    result["pack"] = pack_folder(pack)
    result["ok"] = True
    return result


def search_dir_tool(pack: Path, **kwargs: Any) -> dict[str, Any]:
    return list_files(pack, name=kwargs.get("name"), type=kwargs.get("type"))


def is_tool_stub(text: str) -> bool:
    body = (text or "").strip()
    if not body:
        return False
    if _TOOL_STUB.search(body):
        return True
    if body[:1] != "{":
        return False
    try:
        blob = json.loads(body)
    except json.JSONDecodeError:
        return False
    if not isinstance(blob, dict):
        return False
    if blob.get("tool_calls") or blob.get("tool"):
        return not str(blob.get("final") or "").strip()
    return False


def _title_word(word: str) -> str:
    if word.isupper() and len(word) > 1:
        return word
    return word[:1].upper() + word[1:] if word else word


def _slug(title: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (title or "").casefold()).strip("-")
    return (text[:60] or "plan")


def _planner_root(device_id: str) -> Path:
    did = str(device_id or "").strip()
    if did:
        return config.OUTPUTS / did / "planner"
    return config.OUTPUTS / "planner"


def _unique_dir(root: Path, slug: str, thread_id: str) -> Path:
    candidate = root / slug
    if not candidate.exists():
        return candidate
    task = load_task(candidate) if candidate.is_dir() else {}
    if str(task.get("thread_id") or "") in {"", thread_id}:
        return candidate
    n = 2
    while True:
        other = root / f"{slug}-{n}"
        if not other.exists():
            return other
        task = load_task(other) if other.is_dir() else {}
        if str(task.get("thread_id") or "") in {"", thread_id}:
            return other
        n += 1


def _save_task(pack: Path, task: dict[str, Any]) -> None:
    (pack / TASK_JSON).write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _meta_name(meta: dict[str, Any] | None) -> str:
    if not isinstance(meta, dict):
        return ""
    return str(meta.get("name") or meta.get("folder_name") or "")[:120]


def _meta_rel(meta: dict[str, Any] | None) -> str:
    """Log-only client label. Never used as a filesystem path."""
    if not isinstance(meta, dict):
        return ""
    raw = str(meta.get("rel") or meta.get("path") or meta.get("folder_rel") or "")[:400]
    return raw.replace("\n", " ").strip()


def _upload_root(row: dict[str, Any]) -> Path | None:
    raw = str(row.get("root") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_dir():
        return None
    return path


def _store_file(pack: Path, name: str, blob: bytes) -> str | None:
    if not blob or len(blob) > MAX_FILE_BYTES:
        return None
    safe = _leaf(name)
    if safe is None:
        return None
    suffix = Path(safe).suffix.lower()
    if suffix not in _DOC_EXT:
        return None
    dest_name = _unique_name(pack, safe)
    dest = pack / dest_name
    dest.write_bytes(blob)
    if suffix in {".html", ".htm"}:
        text = _html_text(blob)
        if text.strip():
            _write_extract(pack, dest_name, text)
    return dest_name


def _leaf(name: str) -> str | None:
    raw = str(name or "").replace("\\", "/").strip().split("/")[-1].strip()
    if not raw or raw in {".", ".."}:
        return None
    if not _NAME.fullmatch(raw):
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")
        if not cleaned or not _NAME.fullmatch(cleaned):
            return None
        raw = cleaned
    return raw


def _unique_name(pack: Path, name: str) -> str:
    dest = pack / name
    if not dest.exists() and not _extract_path(pack, name).exists():
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix
    n = 2
    while True:
        candidate = f"{stem}-{n}{suffix}"
        if not (pack / candidate).exists():
            return candidate
        n += 1


def _leaf_arg(value: str | None) -> str:
    raw = str(value or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    parts = raw.replace("\\", "/").split("/")
    if ".." in parts or raw in {".", ".."}:
        return ""
    return parts[-1].strip()


def _visible_names(pack: Path) -> list[str]:
    if not pack.is_dir():
        return []
    return [path.name for path in sorted(pack.iterdir()) if path.is_file() and not _hidden(path.name)]


def _resolve_in_pack(pack: Path, asked: str) -> tuple[Path | None, str | None, list[str]]:
    names = _visible_names(pack)
    if not _inside(pack):
        return None, "path_denied", names
    leaf = str(asked or "").strip()
    if not leaf:
        return None, "filename_only", names
    if leaf in {".", ".."} or "/" in leaf or "\\" in leaf:
        return None, "filename_only", names
    if _hidden(leaf):
        return None, "path_denied", names
    exact = [name for name in names if name == leaf]
    if len(exact) == 1:
        return pack / exact[0], None, names
    lowered = leaf.casefold()
    ci = [name for name in names if name.casefold() == lowered]
    if len(ci) == 1:
        return pack / ci[0], None, names
    stem = Path(leaf).stem.casefold()
    stems = [name for name in names if Path(name).stem.casefold() == stem]
    if len(stems) == 1:
        return pack / stems[0], None, names
    prefs = [name for name in names if name.casefold().startswith(lowered)]
    if len(prefs) == 1:
        return pack / prefs[0], None, names
    if len(stem) >= 6:
        subs = [name for name in names if stem in name.casefold()]
        if len(subs) == 1:
            return pack / subs[0], None, names
        if len(subs) > 1:
            return None, "ambiguous", subs
    if len(prefs) > 1:
        return None, "ambiguous", prefs
    return None, "not_found", names


def _inside(pack: Path) -> bool:
    try:
        resolved = pack.resolve()
        resolved.relative_to(config.OUTPUTS.resolve())
    except (ValueError, OSError):
        return False
    return resolved.is_dir()


def _hidden(name: str) -> bool:
    if name in _HIDDEN or name.startswith("."):
        return True
    return name.casefold() == TASK_JSON


def _dot(kind: str | None) -> str:
    text = str(kind or "").strip().lower().lstrip(".")
    return f".{text}" if text else ""


def _extract_path(pack: Path, name: str) -> Path:
    return pack / f".{name}.extract.md"


def _write_extract(pack: Path, name: str, text: str) -> None:
    _extract_path(pack, name).write_text(text.strip() + "\n", encoding="utf-8")


def _pdf_pages(path: Path) -> tuple[list[str], list[tuple[int, bytes]]]:
    try:
        from pypdf import PdfReader
    except ImportError:
        return [], []
    try:
        reader = PdfReader(str(path))
    except Exception:
        return [], []
    pages: list[str] = []
    images: list[tuple[int, bytes]] = []
    for index, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        pages.append(text)
        if len(text.strip()) >= THIN_PAGE:
            continue
        blob = _first_image(page)
        if blob:
            images.append((index, blob))
    return pages, images


def _first_image(page: Any) -> bytes | None:
    try:
        images = list(page.images or [])
    except Exception:
        return None
    for image in images:
        data = getattr(image, "data", None)
        if data:
            return bytes(data)
    return None


def _ocr_pages(jobs: list[dict[str, Any]], status) -> list[dict[str, Any]] | None:
    try:
        import unlimited_ocr
    except Exception:
        return None
    if not unlimited_ocr.ready():
        return None
    if status:
        status("Planner: reading scanned pages")
    try:
        for job in jobs:
            if not job.get("images"):
                continue
            pages = list(job["pages"])
            for index, blob in job["images"]:
                try:
                    lines = unlimited_ocr.unlimitedOcr(blob)
                except Exception:
                    continue
                text = "\n".join(str(line) for line in lines if str(line).strip())
                if text.strip():
                    pages[index] = text
                    job["ocr"] = True
            job["pages"] = pages
    finally:
        try:
            unlimited_ocr.unload()
        except Exception:
            pass
    return jobs


def _html_text(blob: bytes) -> str:
    parser = _HTMLText()
    try:
        parser.feed(blob.decode("utf-8", errors="replace"))
        parser.close()
    except Exception:
        return ""
    return parser.text()


def _documents(pack: Path, *, finalize: bool) -> list[dict[str, str]]:
    rel = pack_rel(pack)
    rows: list[dict[str, str]] = []
    md = pack / PLAN_MD
    if md.is_file():
        rows.append({"name": PLAN_MD, "dir": rel, "kind": "md"})
    if finalize and (pack / PLAN_PDF).is_file():
        rows.append({"name": PLAN_PDF, "dir": rel, "kind": "pdf"})
    return rows


def pack_folder(pack: Path) -> dict[str, Any]:
    """Source files for the chat folder chip. plan.md / plan.pdf stay as artifacts."""
    task = load_task(pack)
    title = str(task.get("folder_name") or task.get("title") or pack.name or "Folder").strip() or "Folder"
    files: list[dict[str, str]] = []
    if pack.is_dir():
        for path in sorted(pack.iterdir()):
            if not path.is_file() or _hidden(path.name):
                continue
            if path.name in {PLAN_MD, PLAN_PDF}:
                continue
            files.append({"name": path.name, "kind": path.suffix.lower().lstrip(".")})
    return {"name": title, "dir": pack_rel(pack), "files": files}


def _uniq(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _markdown_pdf(dest: Path, text: str) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

    styles = getSampleStyleSheet()
    if "PlanH1" not in styles.byName:
        styles.add(ParagraphStyle(name="PlanH1", parent=styles["Heading1"], fontSize=16, spaceAfter=10, textColor=colors.HexColor("#222222")))
        styles.add(ParagraphStyle(name="PlanH2", parent=styles["Heading2"], fontSize=13, spaceBefore=12, spaceAfter=6, textColor=colors.HexColor("#222222")))
        styles.add(ParagraphStyle(name="PlanH3", parent=styles["Heading3"], fontSize=11, spaceBefore=8, spaceAfter=4, textColor=colors.HexColor("#333333")))
        styles.add(ParagraphStyle(name="PlanBody", parent=styles["BodyText"], fontSize=10, leading=14, spaceAfter=4))
    story: list[Any] = []
    lines = (text or "").splitlines()
    i = 0
    in_fence = False
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            i += 1
            continue
        if in_fence:
            story.append(Paragraph(escape(line) or "&nbsp;", styles["Code"] if "Code" in styles else styles["PlanBody"]))
            i += 1
            continue
        if re.match(r"^\s*\|.+\|\s*$", line) and i + 1 < len(lines) and re.match(
            r"^\s*\|?\s*:?-{3,}", lines[i + 1]
        ):
            table_lines = [line]
            i += 1
            while i < len(lines) and re.match(r"^\s*\|.+\|\s*$", lines[i]):
                table_lines.append(lines[i])
                i += 1
            story.append(_pdf_table(table_lines, styles["PlanBody"]))
            story.append(Spacer(1, 8))
            continue
        if stripped.startswith("# "):
            story.append(Paragraph(_inline(stripped[2:]), styles["PlanH1"]))
        elif stripped.startswith("## "):
            story.append(Paragraph(_inline(stripped[3:]), styles["PlanH2"]))
        elif stripped.startswith("### "):
            story.append(Paragraph(_inline(stripped[4:]), styles["PlanH3"]))
        elif re.match(r"^[-*+]\s+", stripped):
            items: list[Any] = []
            while i < len(lines) and re.match(r"^[-*+]\s+", lines[i].strip()):
                items.append(ListItem(Paragraph(_inline(re.sub(r"^[-*+]\s+", "", lines[i].strip())), styles["PlanBody"])))
                i += 1
            story.append(ListFlowable(items, bulletType="bullet", leftIndent=18, spaceAfter=6))
            continue
        elif re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < len(lines) and re.match(r"^\d+\.\s+", lines[i].strip()):
                items.append(ListItem(Paragraph(_inline(re.sub(r"^\d+\.\s+", "", lines[i].strip())), styles["PlanBody"])))
                i += 1
            story.append(ListFlowable(items, bulletType="1", leftIndent=18, spaceAfter=6))
            continue
        elif not stripped:
            story.append(Spacer(1, 6))
        else:
            story.append(Paragraph(_inline(stripped), styles["PlanBody"]))
        i += 1
    if not story:
        story.append(Paragraph("&nbsp;", styles["PlanBody"]))
    dest.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(dest),
        pagesize=letter,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
        topMargin=0.7 * inch,
        bottomMargin=0.7 * inch,
    )
    doc.build(story)


def _pdf_table(lines: list[str], style: Any) -> Any:
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Table, TableStyle

    rows: list[list[str]] = []
    for index, line in enumerate(lines):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if index == 1 and all(re.match(r"^:?-{3,}:?$", cell or "") for cell in cells):
            continue
        rows.append(cells)
    if not rows:
        rows = [[""]]
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    data = [[Paragraph(_inline(cell), style) for cell in row] for row in padded]
    table = Table(data, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0ece4")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#888888")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return table


def _inline(text: str) -> str:
    body = escape(text or "")
    body = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", body)
    body = re.sub(r"`([^`]+)`", r"<font face='Courier'>\1</font>", body)
    body = body.replace("→", "&rarr;")
    return body or "&nbsp;"


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "tr"}:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        text = html.unescape(data)
        if text.strip():
            self._chunks.append(text)

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "".join(self._chunks)).strip()
