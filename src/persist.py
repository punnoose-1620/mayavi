"""Host Mongo persistence for profiles, chat logs, job PDFs, audit, notebooks, and expenses.

Agents never import this file. app.py connects at startup and binds hooks.
When Atlas is up, writes go there only. When it is down, rows land in persist_queue
and keep their original timestamps until flush.
"""

from __future__ import annotations

import secrets
import threading
from datetime import datetime, timezone
from typing import Any

import database
import persist_queue
import profiledoc

_MAX_PDF = 15 * 1024 * 1024
_handle: dict[str, Any] | None = None
_LOCK = threading.Lock()
_IGNORE_DOWN = frozenset(
    {
        "exists",
        "not_found",
        "bad_entry",
        "missing_id",
        "empty_update",
        "bad_filter",
        "missing_key",
        "missing_value",
        "bad_collection",
        "no_db",
    }
)


def bind_handle(db: Any) -> None:
    """Tests inject a fake database. Production uses connect()."""
    global _handle
    with _LOCK:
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
    with _LOCK:
        old = _handle
        if result.get("ok"):
            _handle = result
        else:
            _handle = None
    _close_client(old, keep=result.get("client") if result.get("ok") else None)
    if result.get("ok"):
        _ensure_indexes(result)
        return {"ok": True}
    return {"ok": False, "error": str(result.get("error") or "connect_failed")}


def ready() -> bool:
    return bool(_handle and _handle.get("ok"))


def db_handle() -> Any:
    """Shared connectToDb result. None if Atlas is off. Collection wrappers use this."""
    return _handle if ready() else None


def ping() -> bool:
    """Cheap liveness check on the existing client. Fake handles (no client) count as up."""
    if not ready():
        return False
    client = _handle.get("client") if isinstance(_handle, dict) else None
    if client is None:
        return True
    try:
        client.admin.command("ping")
        return True
    except Exception as exc:
        _mark_down(type(exc).__name__)
        return False


def ensure_connected() -> bool:
    """On a new task: if mongo is flagged down, try one reconnect and flush."""
    import health

    if ready():
        return True
    if not health.serving():
        return False
    uri = str(database.loadConnectionParamsFromEnv().get("uri") or "").strip()
    if not uri:
        health.set_mongo(False, "not_configured")
        return False
    if not health.consume_mongo_retry():
        return False
    result = connect()
    if result.get("ok"):
        health.set_mongo(True)
        flush_queue()
        return True
    health.set_mongo(False, str(result.get("error") or "unavailable"))
    return False


def flush_queue() -> dict[str, Any]:
    """Push queued rows to Atlas. Keep original time/created. Drop a local row only on success."""
    if not ready():
        return {"ok": False, "error": "no_db", "flushed": 0}
    flushed = 0
    flushed += _flush_logs()
    flushed += _flush_profiles()
    flushed += _flush_documents()
    flushed += _flush_audit()
    flushed += _flush_notebooks()
    flushed += _flush_expenses()
    return {"ok": True, "flushed": flushed}


def save_profile(device_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
    if not device_id:
        return None
    profile = profiledoc.normalize_profile(data if isinstance(data, dict) else None)
    email = profiledoc.normalize_email(profile["contact"]["email"])
    if not profiledoc.email_ok(email):
        raise ValueError("bad_email")
    profile["contact"]["email"] = email
    now = datetime.now(timezone.utc)
    if ready():
        saved = _save_profile_mongo(device_id, profile, email, now)
        if saved is not None:
            return saved
    _queue_profile(device_id, profile, email, now)
    return profile


def read_profile(device_id: str) -> dict[str, Any] | None:
    if not device_id:
        return None
    if ready():
        row = _mongo_profile_row(device_id)
        if row is None and not ready():
            return _local_profile(device_id)
        if row is None:
            return None
        blob = row.get("profile")
        return profiledoc.normalize_profile(blob if isinstance(blob, dict) else None)
    return _local_profile(device_id)


def write_turn(device_id: str, turn: dict[str, Any]) -> bool:
    if not device_id or not isinstance(turn, dict):
        return False
    row = _log_payload(device_id, turn)
    rid = str(row.get("_id") or row.get("run_id") or "")
    if ready():
        made = database.createEntry(_handle, database.LOG_COLLECTION_NAME, row)
        if _accepted(made):
            return True
        if _should_queue(made):
            _mark_down(made.get("error"))
        else:
            return False
    persist_queue.put(database.LOG_COLLECTION_NAME, rid, row)
    return True


def read_turns(device_id: str) -> list[dict[str, Any]] | None:
    if not device_id:
        return None
    if ready():
        out = database.getEntryByFilter(_handle, database.LOG_COLLECTION_NAME, {"device": device_id})
        if out.get("ok"):
            return [_plain(row) for row in out.get("entries") or []]
        _mark_down(out.get("error"))
    rows = []
    for _key, row in persist_queue.items(database.LOG_COLLECTION_NAME):
        if str(row.get("device") or "") != device_id:
            continue
        rows.append(_plain(row))
    rows.sort(key=lambda item: str(item.get("time") or ""))
    return rows


def save_document(
    *,
    device_id: str,
    reference_id: str,
    name: str,
    kind: str,
    payload: bytes,
    time: datetime | None = None,
) -> bool:
    if not device_id or not reference_id or not name:
        return False
    blob = bytes(payload or b"")
    if not blob or len(blob) > _MAX_PDF:
        return False
    when = time or datetime.now(timezone.utc)
    row = {
        "referenceId": str(reference_id),
        "name": str(name),
        "kind": str(kind or "pdf"),
        "device": device_id,
        "time": when,
        "pdf": blob,
    }
    token = _doc_key(reference_id, name)
    if ready():
        made = database.createEntry(_handle, database.DOCUMENTS_COLLECTION_NAME, row)
        if _accepted(made):
            return True
        if _should_queue(made):
            _mark_down(made.get("error"))
        else:
            return False
    return persist_queue.put(database.DOCUMENTS_COLLECTION_NAME, token, row)


def list_documents(reference_id: str, device_id: str) -> list[dict[str, str]]:
    if not reference_id or not device_id:
        return []
    if ready():
        out = database.getByKey(
            _handle,
            database.DOCUMENTS_COLLECTION_NAME,
            {"referenceId": str(reference_id), "device": device_id},
            omit=["pdf"],
        )
        if out.get("ok"):
            return _doc_meta(out.get("entries") or [], reference_id)
        _mark_down(out.get("error"))
    rows = []
    for _key, row in persist_queue.items(database.DOCUMENTS_COLLECTION_NAME):
        if str(row.get("device") or "") != device_id:
            continue
        if str(row.get("referenceId") or "") != str(reference_id):
            continue
        rows.append(row)
    return _doc_meta(rows, reference_id)


def get_document(device_id: str, reference_id: str, name: str) -> dict[str, Any] | None:
    if not device_id or not reference_id or not name:
        return None
    if ready():
        out = database.getByKey(
            _handle,
            database.DOCUMENTS_COLLECTION_NAME,
            {"referenceId": str(reference_id), "name": str(name), "device": device_id},
        )
        if out.get("ok"):
            rows = out.get("entries") or []
            if rows:
                return _doc_payload(rows[0], name)
        elif _should_queue(out):
            _mark_down(out.get("error"))
        else:
            return None
    queued = persist_queue.get(database.DOCUMENTS_COLLECTION_NAME, _doc_key(reference_id, name))
    if queued is None:
        return None
    if str(queued.get("device") or "") != device_id:
        return None
    return _doc_payload(queued, name)


def write_audit(record: dict[str, Any]) -> None:
    if not isinstance(record, dict):
        return
    row = dict(record)
    row["time"] = database._as_time(row.get("time")) or datetime.now(timezone.utc)
    token = str(row.get("run_id") or "none") + "_" + secrets.token_hex(6)
    if ready():
        made = database.createEntry(_handle, database.AUDIT_COLLECTION_NAME, row)
        if _accepted(made):
            return
        if _should_queue(made):
            _mark_down(made.get("error"))
        else:
            return
    persist_queue.put(database.AUDIT_COLLECTION_NAME, token, row)


def _save_profile_mongo(
    device_id: str,
    profile: dict[str, Any],
    email: str,
    when: datetime,
) -> dict[str, Any] | None:
    by_email = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "email", email)
    if not by_email.get("ok"):
        if _should_queue(by_email):
            _mark_down(by_email.get("error"))
        return None
    if by_email.get("entries"):
        existing = by_email["entries"][0]
        devices = _devices_of(existing)
        if device_id not in devices:
            devices.append(device_id)
        stamp = database._as_time(existing.get("time")) or when
        out = database.updateByKey(
            _handle,
            database.PROFILE_COLLECTION_NAME,
            "email",
            email,
            {
                "device": device_id,
                "devices": devices,
                "email": email,
                "time": stamp,
                "profile": profile,
            },
        )
        if _accepted(out):
            _share_notebooks(devices)
            return profile
        if _should_queue(out):
            _mark_down(out.get("error"))
        return None
    by_device = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "devices", device_id)
    if not by_device.get("ok"):
        if _should_queue(by_device):
            _mark_down(by_device.get("error"))
        return None
    if not (by_device.get("entries")):
        by_device = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "device", device_id)
        if not by_device.get("ok"):
            if _should_queue(by_device):
                _mark_down(by_device.get("error"))
            return None
    if by_device.get("entries"):
        existing = by_device["entries"][0]
        devices = _devices_of(existing)
        if device_id not in devices:
            devices.append(device_id)
        filt = {"devices": device_id} if "devices" in existing else {"device": device_id}
        stamp = database._as_time(existing.get("time")) or when
        out = database.updateByKey(
            _handle,
            database.PROFILE_COLLECTION_NAME,
            filt,
            {
                "device": device_id,
                "devices": devices,
                "email": email,
                "time": stamp,
                "profile": profile,
            },
        )
        if _accepted(out):
            _share_notebooks(devices)
            return profile
        if _should_queue(out):
            _mark_down(out.get("error"))
        return None
    made = database.createEntry(
        _handle,
        database.PROFILE_COLLECTION_NAME,
        {
            "device": device_id,
            "devices": [device_id],
            "email": email,
            "time": when,
            "profile": profile,
        },
    )
    if _accepted(made):
        return profile
    if _should_queue(made):
        _mark_down(made.get("error"))
    return None


def _mongo_profile_row(device_id: str) -> dict[str, Any] | None:
    out = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "devices", device_id)
    if not out.get("ok"):
        if _should_queue(out):
            _mark_down(out.get("error"))
        return None
    rows = out.get("entries") or []
    if not rows:
        out = database.getByKey(_handle, database.PROFILE_COLLECTION_NAME, "device", device_id)
        if not out.get("ok"):
            if _should_queue(out):
                _mark_down(out.get("error"))
            return None
        rows = out.get("entries") or []
    if not rows:
        return None
    return rows[0]


def _queue_profile(device_id: str, profile: dict[str, Any], email: str, when: datetime) -> None:
    queued = persist_queue.get(database.PROFILE_COLLECTION_NAME, device_id) or {}
    stamp = database._as_time(queued.get("time")) or when
    persist_queue.put(
        database.PROFILE_COLLECTION_NAME,
        device_id,
        {
            "device": device_id,
            "devices": [device_id],
            "email": email,
            "time": stamp,
            "profile": profile,
        },
    )
    try:
        import career

        path = career.resume_path(device_id)
        profiledoc.save_profile(path, profile)
    except Exception:
        return


def _local_profile(device_id: str) -> dict[str, Any] | None:
    queued = persist_queue.get(database.PROFILE_COLLECTION_NAME, device_id)
    if queued and isinstance(queued.get("profile"), dict):
        return profiledoc.normalize_profile(queued["profile"])
    try:
        import career

        path = career.resume_path(device_id)
        if path.is_file():
            return profiledoc.load_profile(path)
    except Exception:
        return None
    return None


def _flush_logs() -> int:
    count = 0
    for key, row in persist_queue.items(database.LOG_COLLECTION_NAME):
        if not isinstance(row, dict):
            continue
        made = database.createEntry(_handle, database.LOG_COLLECTION_NAME, dict(row))
        if _accepted(made):
            persist_queue.remove(database.LOG_COLLECTION_NAME, key)
            count += 1
    return count


def _flush_profiles() -> int:
    count = 0
    for key, row in persist_queue.items(database.PROFILE_COLLECTION_NAME):
        if not isinstance(row, dict):
            continue
        device_id = str(row.get("device") or key)
        profile = row.get("profile")
        if not isinstance(profile, dict) or not device_id:
            continue
        email = profiledoc.normalize_email((profile.get("contact") or {}).get("email") if isinstance(profile.get("contact"), dict) else "")
        if not profiledoc.email_ok(email):
            continue
        when = database._as_time(row.get("time")) or datetime.now(timezone.utc)
        saved = _save_profile_mongo(device_id, profile, email, when)
        if saved is None:
            continue
        persist_queue.remove(database.PROFILE_COLLECTION_NAME, key)
        try:
            import career

            career.resume_path(device_id).unlink(missing_ok=True)
        except Exception:
            pass
        count += 1
    return count


def _flush_documents() -> int:
    count = 0
    for key, row in persist_queue.items(database.DOCUMENTS_COLLECTION_NAME):
        if not isinstance(row, dict):
            continue
        made = database.createEntry(_handle, database.DOCUMENTS_COLLECTION_NAME, dict(row))
        if _accepted(made):
            persist_queue.remove(database.DOCUMENTS_COLLECTION_NAME, key)
            count += 1
    return count


def _flush_audit() -> int:
    count = 0
    for key, row in persist_queue.items(database.AUDIT_COLLECTION_NAME):
        if not isinstance(row, dict):
            continue
        made = database.createEntry(_handle, database.AUDIT_COLLECTION_NAME, dict(row))
        if _accepted(made):
            persist_queue.remove(database.AUDIT_COLLECTION_NAME, key)
            count += 1
    return count


def _flush_expenses() -> int:
    count = 0
    try:
        import persist_expenses
    except Exception:
        return 0
    for key, row in persist_queue.items(database.EXPENSE_COLLECTION_NAME):
        if not isinstance(row, dict):
            continue
        if persist_expenses.flush_row(row):
            persist_queue.remove(database.EXPENSE_COLLECTION_NAME, key)
            count += 1
    return count


def _flush_notebooks() -> int:
    count = 0
    try:
        import persist_notebooks
    except Exception:
        return 0
    for key, row in persist_queue.items(database.NOTEBOOK_COLLECTION_NAME):
        if not isinstance(row, dict):
            continue
        if persist_notebooks.flush_row(row):
            persist_queue.remove(database.NOTEBOOK_COLLECTION_NAME, key)
            count += 1
    return count


def _share_notebooks(devices: list[str]) -> None:
    try:
        import persist_notebooks

        persist_notebooks.updateCreators(devices)
    except Exception:
        return


def _devices_of(row: dict[str, Any]) -> list[str]:
    found: list[str] = []
    raw = row.get("devices")
    if isinstance(raw, list):
        found.extend(str(item) for item in raw if str(item).strip())
    extra = str(row.get("device") or "").strip()
    if extra and extra not in found:
        found.append(extra)
    return found


def _ensure_indexes(handle: Any) -> None:
    db = handle["db"] if isinstance(handle, dict) and "db" in handle else handle
    try:
        db[database.LOG_COLLECTION_NAME].create_index([("device", 1), ("time", 1)])
        db[database.DOCUMENTS_COLLECTION_NAME].create_index([("referenceId", 1), ("device", 1)])
        db[database.PROFILE_COLLECTION_NAME].create_index("email", unique=True)
        db[database.PROFILE_COLLECTION_NAME].create_index("devices")
        db[database.PROFILE_COLLECTION_NAME].create_index("device")
        db[database.AUDIT_COLLECTION_NAME].create_index("time")
        db[database.NOTEBOOK_COLLECTION_NAME].create_index("creators")
        db[database.EXPENSE_COLLECTION_NAME].create_index([("server_id", 1), ("time", 1)])
        db[database.EXPENSE_COLLECTION_NAME].create_index([("server_id", 1), ("category", 1)])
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


def _doc_key(reference_id: str, name: str) -> str:
    return f"{reference_id}__{name}"


def _doc_meta(rows: list[dict[str, Any]], reference_id: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in rows:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "kind": str(row.get("kind") or "pdf"),
                "referenceId": str(row.get("referenceId") or reference_id),
            }
        )
    return out


def _doc_payload(row: dict[str, Any], name: str) -> dict[str, Any] | None:
    blob = _as_bytes(row.get("pdf"))
    if not blob:
        return None
    return {
        "name": str(row.get("name") or name),
        "kind": str(row.get("kind") or "pdf"),
        "pdf": blob,
    }


def _accepted(result: dict[str, Any] | None) -> bool:
    if not result:
        return False
    if result.get("ok"):
        return True
    return str(result.get("error") or "") == "exists"


def _should_queue(result: dict[str, Any] | None) -> bool:
    err = str((result or {}).get("error") or "")
    if not err:
        return True
    return err not in _IGNORE_DOWN


def _mark_down(error: Any) -> None:
    global _handle
    with _LOCK:
        old = _handle
        _handle = None
    _close_client(old, keep=None)
    try:
        import health

        if health.serving():
            health.set_mongo(False, str(error or "unavailable"))
    except Exception:
        return


def _close_client(handle: dict[str, Any] | None, keep: Any) -> None:
    if not isinstance(handle, dict):
        return
    client = handle.get("client")
    if client is None or client is keep:
        return
    try:
        client.close()
    except Exception:
        return
