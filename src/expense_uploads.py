"""Store original receipt bytes without decoding or modifying them."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4

CHUNK_SIZE = 64 * 1024
RECEIPTS = "/expenses/api/receipts"
RECEIPT_NAME = re.compile(r"receipt-(\d{8}T\d{12}Z)-[a-f0-9]{32}(?:\.[a-z0-9]{1,16})?")
_STATE_LOCK = Lock()


def store_upload(folder, source, length, original_name, *, state=None):
    if length < 0:
        raise ValueError("Invalid upload length.")
    stamp = datetime.now(timezone.utc)
    suffix = Path(original_name.replace("\\", "/").rsplit("/", 1)[-1]).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,16}", suffix):
        suffix = ""
    name = f"receipt-{stamp:%Y%m%dT%H%M%S%fZ}-{uuid4().hex}{suffix}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / name
    temp = None
    try:
        with NamedTemporaryFile(dir=folder, prefix=".incoming-", delete=False) as output:
            temp = Path(output.name)
            while length:
                block = source.read(min(length, CHUNK_SIZE))
                if not block:
                    raise EOFError("The upload was interrupted.")
                output.write(block)
                length -= len(block)
        if state is not None:
            save_receipt_state(target, **state)
        temp.replace(target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
        if state is not None and not target.exists():
            _state_path(target).unlink(missing_ok=True)
    return name


def receipt_file(folder, name):
    if not RECEIPT_NAME.fullmatch(name):
        return None
    path = folder / name
    return path if not path.is_symlink() and path.is_file() else None


def _state_path(path):
    return path.with_name(f".{path.name}.json")


def receipt_state(path):
    try:
        with _STATE_LOCK:
            data = _state_path(path).read_text(encoding="utf-8")
        state = json.loads(data)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_receipt_state(path, **state):
    """Keep retry information with the original, outside the Mongo ledger."""
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".incoming-", mode="w", encoding="utf-8", delete=False) as output:
            temp = Path(output.name)
            json.dump(state, output, ensure_ascii=False)
        # Windows can't replace the sidecar while a history request has it open.
        with _STATE_LOCK:
            temp.replace(_state_path(path))
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def stored_uploads(folder):
    if not folder.is_dir():
        return []
    rows = []
    for path in folder.iterdir():
        match = RECEIPT_NAME.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        try:
            timestamp = datetime.strptime(match[1], "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        state = receipt_state(path)
        row = {"name": path.name, "addedAt": timestamp.isoformat(), "download": f"{RECEIPTS}/{path.name}"}
        status = state.get("status", "unprocessed")
        if status != "recorded":
            row.update(status=status, error=state.get("error", ""))
        if status == "running":
            try:
                started = datetime.fromisoformat(state.get("started_at") or "")
                elapsed = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
            except (TypeError, ValueError):
                elapsed = 0
            row.update(stage=state.get("stage", ""), model=state.get("model", ""), elapsedSeconds=elapsed)
        elif status in {"ready", "syncing"}:
            row.update(model=state.get("model", ""), elapsedSeconds=state.get("elapsed_seconds", 0))
        rows.append(row)
    return sorted(rows, key=lambda row: (row["addedAt"], row["name"]), reverse=True)
