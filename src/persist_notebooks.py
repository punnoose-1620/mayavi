"""Host wrappers for the notebooks collection. Agents never import this file.

Uses persist.db_handle() — no extra Mongo client.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import database
import persist
import persist_queue


def createNotebook(
    device_id: str,
    content: dict[str, Any],
    *,
    notebook_id: str | None = None,
    creators: list[str] | None = None,
) -> dict[str, Any]:
    did = str(device_id or "").strip()
    if not did:
        return {"ok": False, "error": "missing_device"}
    if not isinstance(content, dict):
        return {"ok": False, "error": "bad_content"}
    nid = str(notebook_id or content.get("id") or "").strip()
    if not nid:
        return {"ok": False, "error": "missing_id"}
    handle = persist.db_handle()
    owned = _unique_ids(list(creators or []) + [did])
    if not owned:
        return {"ok": False, "error": "missing_device"}
    if handle is None:
        blob = dict(content)
        blob.pop("_pending_sync", None)
        blob["id"] = nid
        created = database._as_time(blob.get("created")) or datetime.now(timezone.utc)
        updated = database._as_time(blob.get("updated")) or created
        persist_queue.put(
            database.NOTEBOOK_COLLECTION_NAME,
            nid,
            {
                "_id": nid,
                "creators": owned,
                "updatedBy": did,
                "created": created,
                "updated": updated,
                "title": str(blob.get("title") or "").strip(),
                "content": blob,
                "device": did,
            },
        )
        return {"ok": True, "id": nid, "queued": True}
    blob = dict(content)
    blob.pop("_pending_sync", None)
    blob["id"] = nid
    title = str(blob.get("title") or "").strip()
    created = database._as_time(blob.get("created")) or datetime.now(timezone.utc)
    updated = database._as_time(blob.get("updated")) or created
    row = {
        "_id": nid,
        "creators": owned,
        "updatedBy": did,
        "created": created,
        "updated": updated,
        "title": title,
        "content": blob,
    }
    made = database.createEntry(handle, database.NOTEBOOK_COLLECTION_NAME, row)
    if made.get("ok"):
        return {"ok": True, "id": nid}
    if str(made.get("error") or "") == "exists":
        return updateNotebookById(nid, did, blob)
    persist_queue.put(database.NOTEBOOK_COLLECTION_NAME, nid, {**row, "device": did})
    return {"ok": True, "id": nid, "queued": True}


def getNotebooksByCreator(device_id: str) -> dict[str, Any]:
    did = str(device_id or "").strip()
    if not did:
        return {"ok": False, "error": "missing_device"}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    handle = persist.db_handle()
    if handle is not None:
        out = database.getByKey(
            handle,
            database.NOTEBOOK_COLLECTION_NAME,
            "creators",
            did,
            omit=["content"],
        )
        if not out.get("ok"):
            return {"ok": False, "error": out.get("error") or "lookup_failed"}
        for row in out.get("entries") or []:
            _append_list_row(rows, seen, row)
    for _key, row in persist_queue.items(database.NOTEBOOK_COLLECTION_NAME):
        if did not in _creators_of(row) and str(row.get("device") or "") != did:
            continue
        _append_list_row(rows, seen, row)
    rows.sort(key=lambda item: str(item.get("updated") or ""), reverse=True)
    return {"ok": True, "notebooks": rows}


def _append_list_row(rows: list[dict[str, Any]], seen: set[str], row: dict[str, Any]) -> None:
    nid = str(row.get("_id") or row.get("id") or "").strip()
    if not nid or nid in seen:
        return
    seen.add(nid)
    rows.append(
        {
            "id": nid,
            "title": str(row.get("title") or nid),
            "updated": _plain_time(row.get("updated")),
        }
    )


def getNotebookContentById(notebook_id: str, device_id: str) -> dict[str, Any]:
    nid = str(notebook_id or "").strip()
    did = str(device_id or "").strip()
    if not nid:
        return {"ok": False, "error": "missing_id"}
    if not did:
        return {"ok": False, "error": "missing_device"}
    handle = persist.db_handle()
    if handle is not None:
        got = database.getEntryById(handle, database.NOTEBOOK_COLLECTION_NAME, nid)
        if got.get("ok"):
            row = got.get("entry") or {}
            if did in _creators_of(row):
                return _content_payload(nid, row)
        elif str(got.get("error") or "") not in {"not_found"}:
            return {"ok": False, "error": got.get("error") or "not_found"}
    queued = persist_queue.get(database.NOTEBOOK_COLLECTION_NAME, nid)
    if queued is not None and (did in _creators_of(queued) or str(queued.get("device") or "") == did):
        return _content_payload(nid, queued)
    return {"ok": False, "error": "not_found"}


def updateNotebookById(notebook_id: str, device_id: str, content: dict[str, Any]) -> dict[str, Any]:
    nid = str(notebook_id or "").strip()
    did = str(device_id or "").strip()
    if not nid:
        return {"ok": False, "error": "missing_id"}
    if not did:
        return {"ok": False, "error": "missing_device"}
    if not isinstance(content, dict):
        return {"ok": False, "error": "bad_content"}
    blob = dict(content)
    blob.pop("_pending_sync", None)
    blob["id"] = nid
    incoming_title = str(blob.get("title") or "").strip()
    handle = persist.db_handle()
    if handle is None:
        return _queue_update(nid, did, blob, incoming_title)
    got = database.getEntryById(handle, database.NOTEBOOK_COLLECTION_NAME, nid)
    if not got.get("ok"):
        if str(got.get("error") or "") == "not_found":
            return createNotebook(did, blob, notebook_id=nid)
        persist_queue.put(
            database.NOTEBOOK_COLLECTION_NAME,
            nid,
            {
                "_id": nid,
                "creators": [did],
                "updatedBy": did,
                "created": database._as_time(blob.get("created")) or datetime.now(timezone.utc),
                "updated": database._as_time(blob.get("updated")) or datetime.now(timezone.utc),
                "title": incoming_title,
                "content": blob,
                "device": did,
            },
        )
        return {"ok": True, "id": nid, "title": incoming_title, "queued": True}
    row = got.get("entry") or {}
    if did not in _creators_of(row):
        return {"ok": False, "error": "not_found"}
    stored_title = str(row.get("title") or "").strip()
    title = incoming_title if incoming_title else stored_title
    patch = {
        "_id": nid,
        "content": blob,
        "updated": database._as_time(blob.get("updated")) or datetime.now(timezone.utc),
        "updatedBy": did,
    }
    if incoming_title and incoming_title != stored_title:
        patch["title"] = incoming_title
    changed = database.updateEntry(handle, database.NOTEBOOK_COLLECTION_NAME, patch)
    if changed.get("ok"):
        return {"ok": True, "id": nid, "title": title}
    persist_queue.put(
        database.NOTEBOOK_COLLECTION_NAME,
        nid,
        {
            "_id": nid,
            "creators": _creators_of(row) or [did],
            "updatedBy": did,
            "created": database._as_time(row.get("created")) or datetime.now(timezone.utc),
            "updated": patch["updated"],
            "title": title,
            "content": blob,
            "device": did,
        },
    )
    return {"ok": True, "id": nid, "title": title, "queued": True}


def flush_row(row: dict[str, Any]) -> bool:
    """Write one queued notebook using the timestamps already on the row."""
    handle = persist.db_handle()
    if handle is None or not isinstance(row, dict):
        return False
    nid = str(row.get("_id") or row.get("id") or "").strip()
    did = str(row.get("updatedBy") or row.get("device") or "").strip()
    blob = row.get("content")
    if not nid or not did or not isinstance(blob, dict):
        return False
    blob = dict(blob)
    blob.pop("_pending_sync", None)
    blob["id"] = nid
    created = database._as_time(row.get("created")) or database._as_time(blob.get("created"))
    updated = database._as_time(row.get("updated")) or database._as_time(blob.get("updated")) or created
    title = str(row.get("title") or blob.get("title") or "").strip()
    payload = {
        "_id": nid,
        "creators": _creators_of(row) or [did],
        "updatedBy": did,
        "created": created or datetime.now(timezone.utc),
        "updated": updated or datetime.now(timezone.utc),
        "title": title,
        "content": blob,
    }
    got = database.getEntryById(handle, database.NOTEBOOK_COLLECTION_NAME, nid)
    if got.get("ok"):
        patch = dict(payload)
        changed = database.updateEntry(handle, database.NOTEBOOK_COLLECTION_NAME, patch)
        return bool(changed.get("ok"))
    made = database.createEntry(handle, database.NOTEBOOK_COLLECTION_NAME, payload)
    return bool(made.get("ok")) or str(made.get("error") or "") == "exists"


def _content_payload(nid: str, row: dict[str, Any]) -> dict[str, Any]:
    blob = row.get("content")
    content = dict(blob) if isinstance(blob, dict) else {}
    return {
        "ok": True,
        "id": nid,
        "title": str(row.get("title") or content.get("title") or nid),
        "content": content,
        "updated": _plain_time(row.get("updated")),
        "updatedBy": str(row.get("updatedBy") or ""),
    }


def _queue_update(nid: str, did: str, blob: dict[str, Any], title: str) -> dict[str, Any]:
    queued = persist_queue.get(database.NOTEBOOK_COLLECTION_NAME, nid) or {}
    created = database._as_time(queued.get("created")) or database._as_time(blob.get("created")) or datetime.now(timezone.utc)
    persist_queue.put(
        database.NOTEBOOK_COLLECTION_NAME,
        nid,
        {
            "_id": nid,
            "creators": _unique_ids(list(_creators_of(queued)) + [did]),
            "updatedBy": did,
            "created": created,
            "updated": database._as_time(blob.get("updated")) or datetime.now(timezone.utc),
            "title": title or str(queued.get("title") or ""),
            "content": blob,
            "device": did,
        },
    )
    return {"ok": True, "id": nid, "title": title or str(queued.get("title") or nid), "queued": True}


def updateCreators(devices: list[str]) -> dict[str, Any]:
    handle = persist.db_handle()
    if handle is None:
        return {"ok": False, "error": "no_db"}
    wanted = _unique_ids(devices)
    if not wanted:
        return {"ok": False, "error": "missing_device"}
    seen: set[str] = set()
    matched = 0
    for did in wanted:
        found = database.getByKey(handle, database.NOTEBOOK_COLLECTION_NAME, "creators", did)
        if not found.get("ok"):
            continue
        for row in found.get("entries") or []:
            nid = str(row.get("_id") or "").strip()
            if not nid or nid in seen:
                continue
            seen.add(nid)
            merged = _unique_ids(list(_creators_of(row)) + wanted)
            out = database.updateEntry(
                handle,
                database.NOTEBOOK_COLLECTION_NAME,
                {"_id": nid, "creators": merged},
            )
            if out.get("ok"):
                matched += 1
    return {"ok": True, "matched": matched}


def _creators_of(row: dict[str, Any]) -> list[str]:
    raw = row.get("creators") if isinstance(row, dict) else None
    if isinstance(raw, list):
        return _unique_ids(raw)
    return []


def _unique_ids(values: list[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in values or []:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def _plain_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")
