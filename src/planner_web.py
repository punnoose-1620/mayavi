"""Planner search_web / browse_url host. Agents never import this file.

Visit rows live in the pack's visits.json. Caps and dives are enforced here.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import health
import search
import web_scrape

VISITS_JSON = "visits.json"
SEARCH_CAP = 15
BROWSE_CAP = 15
HOP_CAP = 10
RECRAWL_HOPS = 2
RECRAWL_RETRIES = 2
HINT_CAP = 200
TEXT_CAP = 4000
_HARD_FAIL = frozenset(
    {
        "captcha",
        "blocked",
        "http_403",
        "http_404",
        "http_410",
        "scheme_denied",
        "ssrf_denied",
        "search_page_denied",
        "dns_failed",
    }
)
_TRANSIENT = frozenset(
    {
        "offline",
        "timeout",
        "TimeoutError",
        "ConnectTimeout",
        "ConnectionError",
        "connecttimeout",
        "connectionerror",
    }
)
_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_FETCH = None  # tests inject a stub: (url) -> dict


def attach(run: Any, pack: Path, prompt: str) -> None:
    """Bind this run's search/browse counters and seed URLs."""
    run.planner_web_state = {
        "pack": str(pack),
        "searches": 0,
        "browses": 0,
        "follow_up": _is_follow_up(pack),
        "seeds": extract_seeds(pack, prompt),
        "dives": {},
        "recrawl": {},
    }


def visit_listing(pack: Path) -> str:
    rows = load_visits(pack)
    if not rows:
        return "No web visits logged in this notebook yet."
    lines = ["Visited URLs (host-owned; do not invent rows):"]
    for row in rows[-30:]:
        kind = str(row.get("type") or "")
        ok = "ok" if row.get("ok") else "fail"
        err = str(row.get("error") or "")
        hint = str(row.get("hint") or "")
        if kind == "search":
            q = str(row.get("query") or row.get("url") or "")
            extra = (f" [{err}]" if err else "") + (f" — {hint}" if hint else "")
            lines.append(f"- search {ok}: {q[:80]}{extra}")
        else:
            extra = (f" [{err}]" if err else "") + (f" — {hint}" if hint else "")
            lines.append(f"- browse {ok}: {row.get('url')}{extra}")
    return "\n".join(lines)


def extract_seeds(pack: Path | None, prompt: str) -> list[str]:
    blobs = [str(prompt or "")]
    if pack is not None and pack.is_dir():
        for path in sorted(pack.rglob("*")):
            if not path.is_file():
                continue
            if path.name in {VISITS_JSON, "task.json", "plan.pdf"}:
                continue
            if path.suffix.lower() not in {".md", ".txt", ".html", ".htm", ".csv", ".json"}:
                continue
            try:
                blobs.append(path.read_text(encoding="utf-8", errors="replace")[:80_000])
            except OSError:
                continue
    found: list[str] = []
    seen: set[str] = set()
    for blob in blobs:
        for match in _URL.finditer(blob):
            raw = match.group(0).rstrip(").,;]")
            canon = canonicalize(raw)
            if not canon or canon in seen:
                continue
            seen.add(canon)
            found.append(canon)
    return found


def canonicalize(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.casefold()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunparse((parsed.scheme.lower(), host, path, "", parsed.query, ""))


def registrable_domain(host: str) -> str:
    labels = [part for part in str(host or "").casefold().split(".") if part]
    if len(labels) >= 2:
        return ".".join(labels[-2:])
    return ".".join(labels)


def same_site(url: str, seed: str) -> bool:
    host = (urlparse(url).hostname or "").casefold()
    seed_host = (urlparse(seed).hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    if seed_host.startswith("www."):
        seed_host = seed_host[4:]
    base = registrable_domain(seed_host)
    if not host or not base:
        return False
    return host == base or host.endswith("." + base)


def load_visits(pack: Path) -> list[dict[str, Any]]:
    path = pack / VISITS_JSON
    if not path.is_file():
        return []
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(blob, dict):
        rows = blob.get("visits")
    else:
        rows = blob
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def save_visits(pack: Path, rows: list[dict[str, Any]]) -> None:
    pack.mkdir(parents=True, exist_ok=True)
    (pack / VISITS_JSON).write_text(
        json.dumps({"visits": rows}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def search_web(run: Any, pack: Path, query: str, max_n: int = 10) -> dict[str, Any]:
    state = _state(run)
    if not health.require_net():
        return {"ok": False, "error": "offline"}
    q = str(query or "").strip()
    if not q:
        return {"ok": False, "error": "empty_query"}
    if int(state.get("searches") or 0) >= SEARCH_CAP:
        return {"ok": False, "error": "search_limit"}
    state["searches"] = int(state.get("searches") or 0) + 1
    try:
        count = max(1, min(int(max_n or 10), 10))
    except (TypeError, ValueError):
        count = 10
    raw = search.webSearch(q, num=count, start=1)
    ok = bool(raw.get("ok"))
    err = str(raw.get("error") or "")
    if err.lower() in _TRANSIENT:
        health.mark_net_down()
    elif ok:
        health.mark_net_ok()
    items = list(raw.get("items") or []) if ok else []
    _upsert(
        pack,
        url="search:" + re.sub(r"\s+", " ", q).strip().casefold()[:180],
        kind="search",
        ok=ok,
        error="" if ok else (err or "fail"),
        hint=q[:HINT_CAP],
        query=q[:200],
    )
    if ok:
        for item in items:
            hit = canonicalize(str(item.get("url") or ""))
            if not hit:
                continue
            title = str(item.get("title") or "")
            snippet = str(item.get("snippet") or item.get("text") or "")
            _upsert(
                pack,
                url=hit,
                kind="search",
                ok=True,
                error="",
                hint=(title + " " + snippet).strip()[:HINT_CAP],
                query=q[:200],
            )
    if not ok:
        return {"ok": False, "error": err or "fail"}
    return {"ok": True, "items": items}


def browse_url(run: Any, pack: Path, url: str) -> dict[str, Any]:
    state = _state(run)
    if not health.require_net():
        return {"ok": False, "error": "offline"}
    check = web_scrape._check_url(url)
    if not check.get("ok"):
        return {"ok": False, "error": str(check.get("error") or "scheme_denied")}
    if _search_page(url):
        return {"ok": False, "error": "search_page_denied"}
    canon = canonicalize(url)
    if not canon:
        return {"ok": False, "error": "scheme_denied"}
    browse_row = _find_kind(pack, canon, "browse")
    if browse_row and not browse_row.get("ok") and str(browse_row.get("error") or "") in _HARD_FAIL:
        return {
            "ok": False,
            "error": "already_failed",
            "stored": str(browse_row.get("error") or ""),
            "hint": str(browse_row.get("hint") or ""),
        }
    seed = _matching_seed(canon, list(state.get("seeds") or []))
    recrawl = bool(state.get("follow_up")) and _known_ok_site(pack, canon)
    if seed is None and not recrawl:
        return {
            "ok": False,
            "error": "not_a_seed",
            "hint": "Search hits cannot start a browse dive. Use a URL from the pack or brief.",
        }
    if seed is None:
        seed = canon
    if browse_row and browse_row.get("ok") and not recrawl:
        cached = _read_extract(pack, canon)
        if cached.get("text"):
            return {
                "ok": True,
                "url": canon,
                "cached": True,
                "title": str(browse_row.get("hint") or "").split(" — ")[0],
                "text": cached.get("text"),
                "links": cached.get("links") or [],
                "hint": str(browse_row.get("hint") or ""),
            }
    slot, hop, is_reload = _prepare_nav(state, seed, canon, recrawl)
    if isinstance(slot, dict) and slot.get("error"):
        return {"ok": False, "error": str(slot.get("error"))}
    if not recrawl and not is_reload and int(state.get("browses") or 0) >= BROWSE_CAP:
        return {"ok": False, "error": "browse_limit"}
    retries = RECRAWL_RETRIES if recrawl else 1
    fetched = _load(canon, retries=retries, recrawl=recrawl, state=state)
    if not fetched.get("ok"):
        err = str(fetched.get("error") or "fail")
        if recrawl and err in _TRANSIENT and int(_recrawl_slot(state, canon).get("retries") or 0) >= RECRAWL_RETRIES:
            err = "retry_limit"
        if err.lower() in _TRANSIENT or err in _TRANSIENT:
            health.mark_net_down()
        _upsert(pack, url=canon, kind="browse", ok=False, error=err, hint=err[:HINT_CAP], query="")
        return {"ok": False, "error": err}
    landed = canonicalize(str(fetched.get("url") or canon)) or canon
    if _search_page(landed):
        _upsert(pack, url=canon, kind="browse", ok=False, error="search_page_denied", hint="search page", query="")
        return {"ok": False, "error": "search_page_denied"}
    if not same_site(landed, seed):
        if hop == 0 and not recrawl:
            seeds = list(state.get("seeds") or [])
            if landed not in seeds:
                seeds.append(landed)
                state["seeds"] = seeds
            seed = landed
            slot = _dive_slot(state, seed)
        else:
            return {"ok": False, "error": "off_site"}
    text = str(fetched.get("text") or "")[:TEXT_CAP]
    title = str(fetched.get("title") or "")
    lower = (title + " " + text[:1500]).lower()
    if "captcha" in lower or "unusual traffic" in lower:
        _upsert(pack, url=landed, kind="browse", ok=False, error="captcha", hint="captcha", query="")
        return {"ok": False, "error": "captcha"}
    links = [
        link
        for link in (fetched.get("links") or [])
        if isinstance(link, dict) and same_site(str(link.get("url") or ""), seed)
    ]
    hint = _hint(title, text)
    _write_extract(pack, landed, text, links)
    _upsert(pack, url=landed, kind="browse", ok=True, error="", hint=hint, query="")
    slot["opened"] = True
    slot["hops"] = hop
    slot["last"] = landed
    if not recrawl and not is_reload:
        state["browses"] = int(state.get("browses") or 0) + 1
    return {
        "ok": True,
        "url": landed,
        "title": title,
        "text": text,
        "links": links,
        "hint": hint,
        "hop": hop,
        "recrawl": recrawl,
        "cached": False,
    }


def _load(url: str, *, retries: int, recrawl: bool, state: dict[str, Any]) -> dict[str, Any]:
    fetched = _fetch(url)
    attempts = 0
    while (
        not fetched.get("ok")
        and str(fetched.get("error") or "") in _TRANSIENT
        and attempts < retries
    ):
        attempts += 1
        if recrawl:
            slot = _recrawl_slot(state, url)
            if int(slot.get("retries") or 0) >= RECRAWL_RETRIES:
                break
            slot["retries"] = int(slot.get("retries") or 0) + 1
        fetched = _fetch(url)
    return fetched


def _prepare_nav(state: dict[str, Any], seed: str, url: str, recrawl: bool) -> tuple[dict[str, Any], int, bool]:
    if recrawl:
        slot = _recrawl_slot(state, url)
        last = str(slot.get("last") or "")
        is_reload = bool(slot.get("opened") and last and canonicalize(last) == url)
        if not slot.get("opened"):
            return slot, 0, False
        if is_reload:
            return slot, int(slot.get("hops") or 0), True
        hop = int(slot.get("hops") or 0) + 1
        if hop > RECRAWL_HOPS:
            return {"error": "depth_limit"}, 0, False
        return slot, hop, False
    slot = _dive_slot(state, seed)
    last = str(slot.get("last") or "")
    is_reload = bool(slot.get("opened") and last and canonicalize(last) == url)
    if not slot.get("opened"):
        return slot, 0, False
    if is_reload:
        return slot, int(slot.get("hops") or 0), True
    hop = int(slot.get("hops") or 0) + 1
    if hop > HOP_CAP:
        return {"error": "depth_limit"}, 0, False
    return slot, hop, False


def _fetch(url: str) -> dict[str, Any]:
    fn = _FETCH
    if callable(fn):
        return fn(url)
    import chromium

    return chromium.fetch(url)


def _state(run: Any) -> dict[str, Any]:
    blob = getattr(run, "planner_web_state", None)
    if not isinstance(blob, dict):
        blob = {
            "pack": "",
            "searches": 0,
            "browses": 0,
            "follow_up": False,
            "seeds": [],
            "dives": {},
            "recrawl": {},
        }
        if run is not None:
            run.planner_web_state = blob
    return blob


def _is_follow_up(pack: Path) -> bool:
    return any(str(row.get("type") or "") == "browse" for row in load_visits(pack))


def _matching_seed(url: str, seeds: list[str]) -> str | None:
    for seed in seeds:
        if canonicalize(seed) == url or same_site(url, seed):
            return seed
    return None


def _search_page(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").casefold()
    if host.startswith("google.") and (path.startswith("/search") or path.startswith("/url")):
        return True
    return False


def _dive_slot(state: dict[str, Any], seed: str) -> dict[str, Any]:
    key = registrable_domain(urlparse(seed).hostname or "")
    dives = state.setdefault("dives", {})
    slot = dives.get(key)
    if not isinstance(slot, dict):
        slot = {"hops": 0, "last": "", "seed": seed, "opened": False}
        dives[key] = slot
    return slot


def _recrawl_slot(state: dict[str, Any], url: str) -> dict[str, Any]:
    key = registrable_domain(urlparse(url).hostname or "")
    rec = state.setdefault("recrawl", {})
    slot = rec.get(key)
    if not isinstance(slot, dict):
        slot = {"hops": 0, "retries": 0, "last": "", "opened": False}
        rec[key] = slot
    return slot


def _known_ok_site(pack: Path, url: str) -> bool:
    for row in load_visits(pack):
        if str(row.get("type") or "") != "browse" or not row.get("ok"):
            continue
        prior = str(row.get("url") or "")
        if prior == url or same_site(url, prior):
            return True
    return False


def _find_kind(pack: Path, url: str, kind: str) -> dict[str, Any] | None:
    for row in load_visits(pack):
        if str(row.get("url") or "") == url and str(row.get("type") or "") == kind:
            return row
    return None


def _upsert(
    pack: Path,
    *,
    url: str,
    kind: str,
    ok: bool,
    error: str,
    hint: str,
    query: str,
) -> None:
    rows = load_visits(pack)
    now = datetime.now(timezone.utc).isoformat()
    found = None
    for row in rows:
        if str(row.get("url") or "") == url and str(row.get("type") or "") == kind:
            found = row
            break
    if found is None:
        found = {"url": url, "type": kind, "visits": 0}
        rows.append(found)
    found["visits"] = int(found.get("visits") or 0) + 1
    found["ok"] = bool(ok)
    found["error"] = error
    found["hint"] = (hint or "")[:HINT_CAP]
    found["query"] = (query or "")[:200]
    found["updated"] = now
    save_visits(pack, rows)


def _extract_path(pack: Path, url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    folder = pack / ".visits"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{digest}.json"


def _write_extract(pack: Path, url: str, text: str, links: list[dict[str, str]]) -> None:
    path = _extract_path(pack, url)
    path.write_text(
        json.dumps({"url": url, "text": text, "links": links}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _read_extract(pack: Path, url: str) -> dict[str, Any]:
    path = _extract_path(pack, url)
    if not path.is_file():
        return {}
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return blob if isinstance(blob, dict) else {}


def _hint(title: str, text: str) -> str:
    body = " ".join((text or "").split())
    head = (title or "").strip()
    if head and body:
        line = head + " — " + body
    else:
        line = head or body
    return line[:HINT_CAP]
