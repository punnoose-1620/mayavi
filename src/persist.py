"""Host Mongo persistence for profiles, chat logs, job PDFs, and audit.

Agents never import this file. app.py connects at startup and binds hooks.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any

import database
import profiledoc

_MAX_PDF = 15 * 1024 * 1024
_handle: dict[str, Any] | None = None
_imported: set[str] = set()


def bind_handle(db: Any) -> None:
    """Tests inject a fake database. Production uses connect()."""
    global _handle
    if db is None:
        _handle = None
        return
    if isinstance(db, dict) and "ok" in db:
        _handle = db if db.get("ok") else None
        return
    _handle = {"ok": True, "db": db}


def connect() -> dict[str, Any]:
    global _handle
    result = database.connectToDb()
    if result.get("ok"):
        _handle = result
        _ensure_indexes(result)
        return {"ok": True}
    _handle = None
    return {"ok": False, "error": str(result.get("error") or "connect_failed")}


def ready() -> bool:
    return bool(_handle and _handle.get("ok"))


def save_profile(device_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
    if not ready() or not device_id:
        return None
    profile = profiledoc.normalize_profile(data if isinstance(data, dict) else None)
    email = profiledoc.normalize_email(profile["contact"]["email"])
    if not profiledoc.email_ok(email):
        raise ValueError("bad_email")
    profile["contact"]["email"] = email
    now = datetime.now(timezone.utc)
    by_email = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "email", email)
    if by_email.get("ok") and by_email.get("entries"):
        devices = _devices_of(by_email["entries"][0])
        if device_id not in devices:
            devices.append(device_id)
        database.updateByKey(
            _handle,
            database.PROFILE_COLLECTION_NAME,
            "email",
            email,
            {"device": device_id, "devices": devices, "email": email, "time": now, "profile": profile},
        )
        return profile
    by_device = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "devices", device_id)
    if not (by_device.get("ok") and by_device.get("entries")):
        by_device = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "device", device_id)
    if by_device.get("ok") and by_device.get("entries"):
        devices = _devices_of(by_device["entries"][0])
        if device_id not in devices:
            devices.append(device_id)
        filt = {"devices": device_id} if "devices" in by_device["entries"][0] else {"device": device_id}
        database.updateByKey(
            _handle,
            database.PROFILE_COLLECTION_NAME,
            filt,
            {"device": device_id, "devices": devices, "email": email, "time": now, "profile": profile},
        )
        return profile
    made = database.createEntry(
        _handle,
        database.PROFILE_COLLECTION_NAME,
        {"device": device_id, "devices": [device_id], "email": email, "time": now, "profile": profile},
    )
    if not made.get("ok"):
        return None
    return profile


def read_profile(device_id: str) -> dict[str, Any] | None:
    if not ready() or not device_id:
        return None
    out = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "devices", device_id)
    rows = out.get("entries") or []
    if not rows:
        out = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "device", device_id)
        rows = out.get("entries") or []
    if not rows:
        return None
    blob = rows[0].get("profile")
    return profiledoc.normalize_profile(blob if isinstance(blob, dict) else None)


def _devices_of(row: dict[str, Any]) -> list[str]:
    found: list[str] = []
    raw = row.get("devices")
    if isinstance(raw, list):
        found.extend(str(item) for item in raw if str(item).strip())
    extra = str(row.get("device") or "").strip()
    if extra and extra not in found:
        found.append(extra)
    return found


def write_turn(device_id: str, turn: dict[str, Any]) -> bool:
    if not ready() or not device_id or not isinstance(turn, dict):
        return False
    row = _log_payload(device_id, turn)
    made = database.createEntry(_handle, database.LOG_COLLECTION_NAME, row)
    if made.get("ok"):
        return True
    return made.get("error") == "exists"


def read_turns(device_id: str) -> list[dict[str, Any]] | None:
    if not ready() or not device_id:
        return None
    out = database.getEntryByFilter(_handle, database.LOG_COLLECTION_NAME, {"device": device_id})
    if not out.get("ok"):
        return None
    return [_plain(row) for row in out.get("entries") or []]


def import_turns(device_id: str, turns: list[dict[str, Any]]) -> None:
    if not ready() or not device_id or device_id in _imported:
        return
    for turn in turns:
        if isinstance(turn, dict):
            write_turn(device_id, turn)
    _imported.add(device_id)


def save_document(
    *,
    device_id: str,
    reference_id: str,
    name: str,
    kind: str,
    payload: bytes,
) -> bool:
    if not ready() or not device_id or not reference_id or not name:
        return False
    blob = bytes(payload or b"")
    if not blob or len(blob) > _MAX_PDF:
        return False
    made = database.createEntry(
        _handle,
        database.DOCUMENTS_COLLECTION_NAME,
        {
            "referenceId": str(reference_id),
            "name": str(name),
            "kind": str(kind or "pdf"),
            "device": device_id,
            "time": datetime.now(timezone.utc),
            "pdf": blob,
        },
    )
    return bool(made.get("ok"))


def list_documents(reference_id: str, device_id: str) -> list[dict[str, str]]:
    if not ready() or not reference_id or not device_id:
        return []
    out = database.getByKey(
        _handle,
        database.DOCUMENTS_COLLECTION_NAME,
        {"referenceId": str(reference_id), "device": device_id},
        omit=["pdf"],
    )
    rows: list[dict[str, str]] = []
    for row in out.get("entries") or []:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        rows.append(
            {
                "name": name,
                "kind": str(row.get("kind") or "pdf"),
                "referenceId": str(row.get("referenceId") or reference_id),
            }
        )
    return rows


def get_document(device_id: str, reference_id: str, name: str) -> dict[str, Any] | None:
    if not ready() or not device_id or not reference_id or not name:
        return None
    out = database.getByKey(
        _handle,
        database.DOCUMENTS_COLLECTION_NAME,
        {"referenceId": str(reference_id), "name": str(name), "device": device_id},
    )
    rows = out.get("entries") or []
    if not rows:
        return None
    blob = _as_bytes(rows[0].get("pdf"))
    if not blob:
        return None
    return {
        "name": str(rows[0].get("name") or name),
        "kind": str(rows[0].get("kind") or "pdf"),
        "pdf": blob,
    }


def write_audit(record: dict[str, Any]) -> None:
    if not ready() or not isinstance(record, dict):
        return
    row = dict(record)
    row["time"] = database._as_time(row.get("time")) or datetime.now(timezone.utc)
    database.createEntry(_handle, database.AUDIT_COLLECTION_NAME, row)


def _ensure_indexes(handle: Any) -> None:
    db = handle["db"] if isinstance(handle, dict) and "db" in handle else handle
    try:
        db[database.LOG_COLLECTION_NAME].create_index([("device", 1), ("time", 1)])
        db[database.DOCUMENTS_COLLECTION_NAME].create_index([("referenceId", 1), ("device", 1)])
        db[database.PROFILE_COLLECTION_NAME].create_index("email", unique=True)
        db[database.PROFILE_COLLECTION_NAME].create_index("devices")
        db[database.PROFILE_COLLECTION_NAME].create_index("device")
        db[database.AUDIT_COLLECTION_NAME].create_index("time")
    except Exception:
        return


def _log_payload(device_id: str, turn: dict[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in turn.items() if key != "pdf" and not isinstance(value, (bytes, bytearray))}
    rid = str(row.get("run_id") or row.get("id") or "").strip()
    if not rid:
        rid = "run_" + secrets.token_hex(8)
        row["id"] = rid
        row["run_id"] = rid
    row["_id"] = rid
    row["device"] = device_id
    row["time"] = database._as_time(row.get("time")) or datetime.now(timezone.utc)
    docs: list[dict[str, Any]] = []
    for item in row.get("documents") or []:
        if not isinstance(item, dict):
            continue
        docs.append({key: value for key, value in item.items() if key != "pdf" and not isinstance(value, (bytes, bytearray))})
    row["documents"] = docs
    return row


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key == "pdf" or isinstance(value, (bytes, bytearray)):
            continue
        out[str(key)] = _plain_value(value)
    return out


def _plain_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return _plain(value)
    if isinstance(value, list):
        return [_plain_value(item) for item in value]
    name = type(value).__name__
    if name == "ObjectId":
        return str(value)
    return value


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    try:
        return bytes(value)
    except (TypeError, ValueError):
        return b""
