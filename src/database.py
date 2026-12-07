"""MongoDB host helpers. Agents never import this file.

Callers pass a database handle from connectToDb into the collection functions.
The URI is never logged.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

AUDIT_COLLECTION_NAME = "audit"
LOG_COLLECTION_NAME = "logs"
DOCUMENTS_COLLECTION_NAME = "documents"
PROFILE_COLLECTION_NAME = "profiles"
NOTEBOOK_COLLECTION_NAME = "notebooks"
EXPENSE_COLLECTION_NAME = "expenses"

COLLECTION_NAMES = frozenset(
    {
        AUDIT_COLLECTION_NAME,
        LOG_COLLECTION_NAME,
        DOCUMENTS_COLLECTION_NAME,
        PROFILE_COLLECTION_NAME,
        NOTEBOOK_COLLECTION_NAME,
        EXPENSE_COLLECTION_NAME,
    }
)

_TIME_FIELD = "time"


def loadConnectionParamsFromEnv() -> dict[str, str]:
    """URI and database name from MAYAVI_MONGO_URI / MAYAVI_MONGO_DB. No secrets in the return keys."""
    uri = (os.environ.get("MAYAVI_MONGO_URI") or "").strip()
    name = (os.environ.get("MAYAVI_MONGO_DB") or "").strip() or "mayavi"
    return {"uri": uri, "database": name}


def connectToDb(params: dict[str, str] | None = None) -> dict[str, Any]:
    """Open a client and ping (10s cap). Returns {ok, db, client} or {ok, error}."""
    blob = dict(params or loadConnectionParamsFromEnv())
    uri = str(blob.get("uri") or "").strip()
    name = str(blob.get("database") or "").strip() or "mayavi"
    if not uri:
        return {"ok": False, "error": "not_configured"}
    try:
        from pymongo import MongoClient
    except ImportError:
        return {"ok": False, "error": "pymongo_missing"}
    client = None
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=10000, tz_aware=True)
        client.admin.command("ping")
        return {"ok": True, "db": client[name], "client": client}
    except Exception as exc:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        return {"ok": False, "error": type(exc).__name__}


def getEntryById(db: Any, collection_name: str, entry_id: Any) -> dict[str, Any]:
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    if entry_id is None or entry_id == "":
        return {"ok": False, "error": "missing_id"}
    try:
        row = coll.find_one({"_id": entry_id})
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    if row is None:
        return {"ok": False, "error": "not_found"}
    return {"ok": True, "entry": row}


def getEntryRange(db: Any, collection_name: str, from_date: Any, to_date: Any) -> dict[str, Any]:
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    start = _as_time(from_date)
    end = _as_time(to_date)
    if start is None or end is None:
        return {"ok": False, "error": "bad_range"}
    if end < start:
        start, end = end, start
    try:
        cursor = coll.find({_TIME_FIELD: {"$gte": start, "$lte": end}}).sort(_TIME_FIELD, 1)
        rows = list(cursor)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": True, "entries": rows}


def createEntry(db: Any, collection_name: str, entry_data: dict[str, Any]) -> dict[str, Any]:
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    if not isinstance(entry_data, dict):
        return {"ok": False, "error": "bad_entry"}
    payload = dict(entry_data)
    try:
        result = coll.insert_one(payload)
    except Exception as exc:
        if _is_duplicate(exc):
            return {"ok": False, "error": "exists"}
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": True, "id": result.inserted_id}


def updateEntry(db: Any, collection_name: str, entry_data: dict[str, Any]) -> dict[str, Any]:
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    if not isinstance(entry_data, dict):
        return {"ok": False, "error": "bad_entry"}
    entry_id = entry_data.get("_id", entry_data.get("id"))
    if entry_id is None or entry_id == "":
        return {"ok": False, "error": "missing_id"}
    fields = {key: value for key, value in entry_data.items() if key not in {"_id", "id"}}
    if not fields:
        return {"ok": False, "error": "empty_update"}
    try:
        result = coll.update_one({"_id": entry_id}, {"$set": fields})
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    matched = getattr(result, "matched_count", 0)
    if not matched:
        return {"ok": False, "error": "not_found"}
    return {"ok": True, "id": entry_id}


def getByKey(
    db: Any,
    collection_name: str,
    key: Any,
    value: Any = None,
    omit: list[str] | None = None,
) -> dict[str, Any]:
    """SELECT * WHERE key = value. Pass a dict of fields for AND. `omit` drops fields (e.g. pdf)."""
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    filt, err = _where(key, value)
    if err:
        return {"ok": False, "error": err}
    try:
        rows = list(coll.find(filt, _projection(omit)))
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": True, "entries": rows}


def getEntryByFilter(
    db: Any,
    collection_name: str,
    filters: Any,
    omit: list[str] | None = None,
) -> dict[str, Any]:
    """Find rows matching an AND dict of field = value, oldest `time` first."""
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    if not isinstance(filters, dict):
        return {"ok": False, "error": "bad_filter"}
    filt, err = _where(filters, None)
    if err:
        return {"ok": False, "error": err}
    try:
        cursor = coll.find(filt, _projection(omit)).sort(_TIME_FIELD, 1)
        rows = list(cursor)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": True, "entries": rows}


def updateByKey(db: Any, collection_name: str, key: Any, value: Any = None, entry_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """UPDATE SET fields WHERE key = value. Dict `key` is AND filters; then `value` is the patch."""
    coll, err = _collection(db, collection_name)
    if err:
        return {"ok": False, "error": err}
    if isinstance(key, dict):
        filt, err = _where(key, None)
        payload = entry_data if entry_data is not None else value
    else:
        filt, err = _where(key, value)
        payload = entry_data
    if err:
        return {"ok": False, "error": err}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad_entry"}
    fields = {name: item for name, item in payload.items() if name not in {"_id", "id"}}
    if not fields:
        return {"ok": False, "error": "empty_update"}
    try:
        result = coll.update_many(filt, {"$set": fields})
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": True, "matched": int(getattr(result, "matched_count", 0))}


def _collection(db: Any, collection_name: str) -> tuple[Any, str | None]:
    name = str(collection_name or "").strip()
    if name not in COLLECTION_NAMES:
        return None, "bad_collection"
    handle = db["db"] if isinstance(db, dict) and "db" in db else db
    if handle is None:
        return None, "no_db"
    try:
        return handle[name], None
    except Exception:
        return None, "no_db"


def _as_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def _projection(omit: list[str] | None) -> dict[str, int] | None:
    if not omit:
        return None
    proj: dict[str, int] = {}
    for raw in omit:
        name = str(raw or "").strip()
        if not name or name.startswith("$") or name == "_id":
            continue
        proj[name] = 0
    return proj or None


def _where(key: Any, value: Any) -> tuple[dict[str, Any] | None, str | None]:
    if isinstance(key, dict):
        filt: dict[str, Any] = {}
        for raw_name, item in key.items():
            name = str(raw_name or "").strip()
            if not name or name.startswith("$"):
                return None, "bad_filter"
            filt[name] = item
        if not filt:
            return None, "missing_key"
        return filt, None
    name = str(key or "").strip()
    if not name:
        return None, "missing_key"
    if name.startswith("$"):
        return None, "bad_filter"
    if value is None:
        return None, "missing_value"
    return {name: value}, None


def _is_duplicate(exc: BaseException) -> bool:
    if type(exc).__name__ == "DuplicateKeyError":
        return True
    return getattr(exc, "code", None) == 11000
