"""Disk queue for Atlas writes while the network is down. Agents never import this file.

Each collection is a folder of JSON files. Bytes (job PDFs) are stored as base64.
A row is deleted only after the Mongo write reports ok (or already exists).
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import config
import database

KINDS = frozenset(
    {
        database.LOG_COLLECTION_NAME,
        database.PROFILE_COLLECTION_NAME,
        database.DOCUMENTS_COLLECTION_NAME,
        database.AUDIT_COLLECTION_NAME,
        database.NOTEBOOK_COLLECTION_NAME,
        database.EXPENSE_COLLECTION_NAME,
    }
)
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_BYTES = "$b64"


def root() -> Path:
    return config.DATA_DIR / "offline"


def put(kind: str, key: str, doc: dict[str, Any]) -> bool:
    name = _kind(kind)
    token = _key(key)
    if not name or not token or not isinstance(doc, dict):
        return False
    folder = root() / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{token}.json"
    try:
        path.write_text(json.dumps(_encode(doc), ensure_ascii=False), encoding="utf-8")
    except OSError:
        return False
    return True


def get(kind: str, key: str) -> dict[str, Any] | None:
    path = _path(kind, key)
    if path is None or not path.is_file():
        return None
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(blob, dict):
        return None
    return _decode(blob)


def items(kind: str) -> list[tuple[str, dict[str, Any]]]:
    name = _kind(kind)
    if not name:
        return []
    folder = root() / name
    if not folder.is_dir():
        return []
    rows: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(folder.glob("*.json")):
        try:
            blob = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(blob, dict):
            continue
        rows.append((path.stem, _decode(blob)))
    return rows


def remove(kind: str, key: str) -> None:
    path = _path(kind, key)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return


def _kind(kind: str) -> str:
    name = str(kind or "").strip()
    return name if name in KINDS else ""


def _key(key: str) -> str:
    text = _SAFE.sub("_", str(key or "").strip()).strip("._")
    return text[:180]


def _path(kind: str, key: str) -> Path | None:
    name = _kind(kind)
    token = _key(key)
    if not name or not token:
        return None
    return root() / name / f"{token}.json"


def _encode(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return {_BYTES: base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(k): _encode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    return value


_TIME_KEYS = frozenset({"time", "created", "updated", "purchase_time", "lent_returned_date"})


def _decode(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        if set(value.keys()) == {_BYTES} and isinstance(value.get(_BYTES), str):
            try:
                return base64.b64decode(value[_BYTES])
            except (ValueError, TypeError):
                return b""
        return {str(k): _decode(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if isinstance(value, str) and key in _TIME_KEYS:
        parsed = database._as_time(value)
        if parsed is not None:
            return parsed
        return value
    return value
