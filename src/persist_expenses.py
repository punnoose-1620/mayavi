"""Host wrappers for the expenses collection. Agents never import this file.

Uses persist.db_handle() — no extra Mongo client. Photos never land here.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import database
import persist
import persist_queue
import server_id
from pymongo.errors import DuplicateKeyError, PyMongoError

SLACK = Decimal("0.05")
MIN_TOTAL = Decimal("0.5")
_SLUG = re.compile(r"[^a-z0-9]+")
_ID_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_WORD = re.compile(r"[A-Za-z]{2,}")
_STOP = frozenset(
    """
    a an the and or of to for from with on in at by as is was were be been being
    this that these those it its if then than so not no nor but into over under
    out up down off per via than too very just only also
    """.split()
)


def expense_totals_ok(items: Any) -> tuple[bool, str]:
    blob = _items_blob(items)
    if blob is None:
        return False, "bad_items"
    lines = blob["lines"]
    if not lines:
        return False, "missing_lines"
    line_sum = sum((row["amount"] for row in lines), Decimal("0"))
    subtotal = blob["subtotal"]
    if abs(line_sum - subtotal) > SLACK:
        return False, "lines_subtotal"
    adj = sum((row["amount"] for row in blob["adjustments"]), Decimal("0"))
    total = blob["total"]
    if abs(subtotal + adj - total) > SLACK:
        return False, "subtotal_total"
    if total <= MIN_TOTAL:
        return False, "total_too_small"
    return True, ""


def leftover_ok(text: str) -> bool:
    tokens = _WORD.findall((text or "").lower())
    return any(token not in _STOP for token in tokens)


def normalize_currency(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return "SEK"
    key = re.sub(r"[^a-z]", "", text.lower())
    if key in {"kr", "sek", "krona", "kronor", "swedishkrona"}:
        return "SEK"
    return text.upper()[:8]


def mint_receipt_id(store: str, location: str, when: datetime) -> str:
    stamp = when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S")
    micro = when.microsecond if when.microsecond else 0
    stamp = f"{stamp}.{micro:06d}"
    return f"{_slug(store)}_{_slug(location)}_{stamp}"


def prepare_expense(
    device_id: str,
    fields: dict[str, Any],
    *,
    lent: bool = False,
    receipt_file: str = "",
    repayment_for: str = "",
    repayment_on: datetime | None = None,
) -> dict[str, Any]:
    did = str(device_id or "").strip()
    if not did:
        return {"ok": False, "error": "missing_device"}
    if not isinstance(fields, dict):
        return {"ok": False, "error": "bad_entry"}
    items = _items_blob(fields.get("items"))
    ok, reason = expense_totals_ok(items)
    if not ok:
        return {"ok": False, "error": "bad_totals", "detail": reason}
    comments = str(fields.get("comments") or "").strip()
    if lent:
        if not leftover_ok(comments):
            return {"ok": False, "error": "comments_required"}
        category = "Lent"
        lent_flag = True
    else:
        if comments and not leftover_ok(comments):
            return {"ok": False, "error": "comments_empty"}
        category = str(fields.get("category") or "").strip()
        if not category:
            return {"ok": False, "error": "missing_category"}
        lent_flag = False
    store = str(fields.get("store") or "").strip()
    landmark = str(fields.get("landmark") or "").strip()
    city = str(fields.get("city") or "").strip()
    country = str(fields.get("country") or "").strip()
    if not store:
        return {"ok": False, "error": "missing_store"}
    if not landmark or not city or not country:
        return {"ok": False, "error": "missing_location"}
    when = purchase_utc(fields.get("purchase_time") or fields.get("time"))
    if when is None:
        return {"ok": False, "error": "missing_time"}
    currency = normalize_currency(fields.get("currency"))
    amount = float(items["total"])
    stored_items = {
        "lines": [{"name": row["name"], "amount": float(row["amount"])} for row in items["lines"]],
        "subtotal": float(items["subtotal"]),
        "adjustments": [{"name": row["name"], "amount": float(row["amount"])} for row in items["adjustments"]],
        "total": float(items["total"]),
    }
    rid = _printed_id(fields.get("receipt_id"))
    if not rid:
        rid = mint_receipt_id(store, f"{landmark}-{city}", when)
    now = datetime.now(timezone.utc)
    row = {
        "_id": rid,
        "receipt_id": rid,
        "server_id": server_id.current(),
        "server": server_id.detail(),
        "device": did,
        "time": when,
        "created": now,
        "purchase_time": when,
        "store": store,
        "landmark": landmark,
        "city": city,
        "country": country,
        "category": category,
        "comments": comments,
        "items": stored_items,
        "amount": amount,
        "currency": currency,
        "lent_flag": lent_flag,
        "lent_returned_date": None,
        "return_transaction_id": None,
    }
    if receipt_file:
        row["receipt_file"] = receipt_file
        if repayment_for:
            row.update(repayment_for=repayment_for, repayment_on=repayment_on or when)
    return {"ok": True, "expense": row}


def addExpense(
    device_id: str,
    fields: dict[str, Any],
    *,
    lent: bool = False,
    ocr_text: str = "",
    receipt_file: str = "",
    repayment_for: str = "",
    repayment_on: datetime | None = None,
) -> dict[str, Any]:
    prepared = prepare_expense(device_id, fields, lent=lent, receipt_file=receipt_file,
                               repayment_for=repayment_for, repayment_on=repayment_on)
    if not prepared.get("ok"):
        return prepared
    row = prepared["expense"]
    rid = _unique_id(row["receipt_id"], ocr_text)
    row["_id"] = row["receipt_id"] = rid
    handle = persist.db_handle()
    if handle is not None:
        made = database.createEntry(handle, database.EXPENSE_COLLECTION_NAME, dict(row))
        if made.get("ok"):
            return {"ok": True, "id": rid, "expense": public_expense(row)}
        if str(made.get("error") or "") == "exists":
            rid = _unique_id(f"{rid}-{_short_hash(ocr_text or rid)}", ocr_text)
            row["_id"] = rid
            row["receipt_id"] = rid
            made = database.createEntry(handle, database.EXPENSE_COLLECTION_NAME, dict(row))
            if made.get("ok"):
                return {"ok": True, "id": rid, "expense": public_expense(row)}
        persist_queue.put(database.EXPENSE_COLLECTION_NAME, rid, dict(row))
        return {"ok": True, "id": rid, "queued": True, "expense": public_expense(row)}
    persist_queue.put(database.EXPENSE_COLLECTION_NAME, rid, dict(row))
    return {"ok": True, "id": rid, "queued": True, "expense": public_expense(row)}


def addLentEntry(device_id: str, fields: dict[str, Any], *, ocr_text: str = "", receipt_file: str = "") -> dict[str, Any]:
    blob = dict(fields) if isinstance(fields, dict) else {}
    blob["category"] = "Lent"
    return addExpense(device_id, blob, lent=True, ocr_text=ocr_text, receipt_file=receipt_file)


def updateLentEntry(
    receipt_id: str,
    *,
    returned_on: Any = None,
    return_transaction_id: str | None = None,
    device_id: str = "",
) -> dict[str, Any]:
    rid = str(receipt_id or "").strip()
    if not rid:
        return {"ok": False, "error": "missing_id"}
    row = _load(rid)
    if row is None:
        return {"ok": False, "error": "not_found"}
    if str(row.get("server_id") or "") != server_id.current():
        return {"ok": False, "error": "not_found"}
    if not row.get("lent_flag"):
        return {"ok": False, "error": "not_lent"}
    when = purchase_utc(returned_on) or datetime.now(timezone.utc)
    rtx = str(return_transaction_id or "").strip() or None
    patch = {"lent_returned_date": when, "return_transaction_id": rtx}
    handle = persist.db_handle()
    if handle is not None:
        out = database.updateEntry(handle, database.EXPENSE_COLLECTION_NAME, {"_id": rid, **patch})
        if out.get("ok"):
            persist_queue.remove(database.EXPENSE_COLLECTION_NAME, rid)
            return {"ok": True, "id": rid}
    queued = persist_queue.get(database.EXPENSE_COLLECTION_NAME, rid) or dict(row)
    queued.update(patch)
    persist_queue.put(database.EXPENSE_COLLECTION_NAME, rid, queued)
    return {"ok": True, "id": rid, "queued": True}


def ledger_snapshot(projection: dict | None = None) -> tuple[list[dict], bool]:
    """Keep ledger scope consistent with existing expense reads, including pending writes."""
    sid = server_id.current()
    # Snapshot pending writes first: a simultaneous flush can remove one only
    # after saving it to Mongo, so it remains visible throughout the handoff.
    pending = {key: row for key, row in persist_queue.items(database.EXPENSE_COLLECTION_NAME)
               if row.get("server_id") == sid}
    handle = persist.db_handle()
    if handle is None:
        return list(pending.values()), False
    coll = handle["db"][database.EXPENSE_COLLECTION_NAME]
    try:
        rows = {str(row["_id"]): row for row in coll.find({"server_id": sid}, projection)}
    except PyMongoError:
        return list(pending.values()), False
    rows.update(pending)
    return list(rows.values()), True


def receipt_file_entry(name: str) -> dict | None:
    sid = server_id.current()
    for _, row in persist_queue.items(database.EXPENSE_COLLECTION_NAME):
        if row.get("server_id") == sid and row.get("receipt_file") == name:
            return row
    handle = persist.db_handle()
    if handle is not None:
        return handle["db"][database.EXPENSE_COLLECTION_NAME].find_one(
            {"server_id": sid, "receipt_file": name}, {"_id": 1, "repayment_for": 1, "repayment_on": 1})
    return None


class ReceiptSyncConflict(ValueError):
    def __init__(self, message, *, partial=False):
        super().__init__(message)
        self.partial = partial


def sync_receipt_draft(draft: dict, handle) -> None:
    """Commit a reviewed draft directly to Mongo. Replays use the same unique ID."""
    row = dict(draft)
    row.pop("id", None)
    row["created"] = datetime.now(timezone.utc)
    for key in ("time", "purchase_time", "repayment_on"):
        if key in row:
            row[key] = database._as_time(row[key])
    collection = handle["db"][database.EXPENSE_COLLECTION_NAME]
    loan = row.get("repayment_for")
    loan_key = {"_id": loan, "server_id": row["server_id"], "lent_flag": True}
    if loan:
        current = collection.find_one(loan_key)
        if not current or (current.get("lent_returned_date") and current.get("return_transaction_id") != row["_id"]):
            partial = bool(collection.find_one({"_id": row["_id"], "receipt_file": row["receipt_file"]}, {"_id": 1}))
            raise ReceiptSyncConflict("The matched loan is not open in MongoDB. Review that loan before syncing this receipt.",
                                      partial=partial)
    try:
        collection.insert_one(row)
    except DuplicateKeyError:
        if not collection.find_one({"_id": row["_id"], "receipt_file": row["receipt_file"], "server_id": row["server_id"]}):
            raise ReceiptSyncConflict("This receipt conflicts with another ledger entry.") from None
    if loan:
        result = collection.update_one(
            {**loan_key, "$or": [{"lent_returned_date": None}, {"return_transaction_id": row["_id"]}]},
            {"$set": {"lent_returned_date": row["repayment_on"], "return_transaction_id": row["_id"]}},
        )
        if not result.matched_count:
            raise ReceiptSyncConflict("The receipt was saved, but the matched loan changed during sync.", partial=True)


def resume_receipt_return(slip: dict, device_id: str) -> dict:
    """Finish a queued repayment if the slip was saved before loan closure."""
    loan = str(slip.get("repayment_for") or "")
    if not loan:
        return {"ok": True}
    slip_id = str(slip["_id"])
    row = _load(loan)
    if row and row.get("server_id") == server_id.current() and row.get("lent_returned_date"):
        if row.get("return_transaction_id") == slip_id:
            return {"ok": True}
        return {"ok": False, "error": "loan_already_returned"}
    return updateLentEntry(loan, returned_on=slip.get("repayment_on"), return_transaction_id=slip_id,
                           device_id=device_id)


def getExpensesFromTo(start: Any, end: Any) -> dict[str, Any]:
    lo = purchase_utc(start)
    hi = purchase_utc(end)
    if lo is None or hi is None:
        return {"ok": False, "error": "bad_range"}
    if hi < lo:
        lo, hi = hi, lo
    sid = server_id.current()
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    handle = persist.db_handle()
    if handle is not None:
        out = database.getEntryRange(handle, database.EXPENSE_COLLECTION_NAME, lo, hi)
        if out.get("ok"):
            for row in out.get("entries") or []:
                if str(row.get("server_id") or "") != sid:
                    continue
                _append(rows, seen, row)
    for _key, row in persist_queue.items(database.EXPENSE_COLLECTION_NAME):
        if str(row.get("server_id") or "") != sid:
            continue
        when = database._as_time(row.get("time") or row.get("purchase_time"))
        if when is None or when < lo or when > hi:
            continue
        _append(rows, seen, row)
    rows.sort(key=lambda item: str(item.get("time") or ""))
    return {"ok": True, "expenses": rows}


def getCategoryExpenses(category: str) -> dict[str, Any]:
    cat = str(category or "").strip()
    if not cat:
        return {"ok": False, "error": "missing_category"}
    sid = server_id.current()
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    handle = persist.db_handle()
    if handle is not None:
        out = database.getByKey(
            handle,
            database.EXPENSE_COLLECTION_NAME,
            {"category": cat, "server_id": sid},
        )
        if out.get("ok"):
            for row in out.get("entries") or []:
                _append(rows, seen, row)
    for _key, row in persist_queue.items(database.EXPENSE_COLLECTION_NAME):
        if str(row.get("server_id") or "") != sid:
            continue
        if str(row.get("category") or "") != cat:
            continue
        _append(rows, seen, row)
    rows.sort(key=lambda item: str(item.get("time") or ""))
    return {"ok": True, "expenses": rows}


def flush_row(row: dict[str, Any]) -> bool:
    handle = persist.db_handle()
    if handle is None or not isinstance(row, dict):
        return False
    rid = str(row.get("_id") or row.get("receipt_id") or "").strip()
    if not rid:
        return False
    payload = dict(row)
    payload["_id"] = rid
    payload.pop("id", None)
    got = database.getEntryById(handle, database.EXPENSE_COLLECTION_NAME, rid)
    if got.get("ok"):
        changed = database.updateEntry(handle, database.EXPENSE_COLLECTION_NAME, payload)
        return bool(changed.get("ok"))
    made = database.createEntry(handle, database.EXPENSE_COLLECTION_NAME, payload)
    return bool(made.get("ok")) or str(made.get("error") or "") == "exists"


def purchase_utc(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        when = raw
    else:
        text = str(raw).strip().replace("Z", "+00:00")
        if not text:
            return None
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            return None
    if when.tzinfo is None:
        local = datetime.now().astimezone().tzinfo or timezone.utc
        when = when.replace(tzinfo=local)
    return when.astimezone(timezone.utc)


def _items_blob(raw: Any) -> dict[str, Any] | None:
    blob: Any = raw
    if isinstance(blob, str):
        try:
            blob = json.loads(blob)
        except json.JSONDecodeError:
            return None
    if not isinstance(blob, dict):
        return None
    lines = _money_rows(blob.get("lines"))
    adjustments = _money_rows(blob.get("adjustments"), allow_signed=True)
    subtotal = _money(blob.get("subtotal"))
    total = _money(blob.get("total"))
    if subtotal is None or total is None:
        return None
    return {
        "lines": lines,
        "adjustments": adjustments,
        "subtotal": subtotal,
        "total": total,
    }


def _money_rows(raw: Any, *, allow_signed: bool = False) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return rows
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        amount = _money(item.get("amount"))
        if not name or amount is None:
            continue
        if not allow_signed and amount < 0:
            continue
        rows.append({"name": name, "amount": amount})
    return rows


def _money(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _printed_id(raw: Any) -> str:
    text = _ID_SAFE.sub("-", str(raw or "").strip()).strip("-._")
    if text.lower() in {"", "n-a", "na", "none", "null", "unknown", "id"}:
        return ""
    return text[:120]


def _slug(text: str, cap: int = 32) -> str:
    return _SLUG.sub("-", (text or "").lower()).strip("-")[:cap] or "x"


def _short_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "replace")).hexdigest()[:8]


def _taken(rid: str) -> bool:
    if persist_queue.get(database.EXPENSE_COLLECTION_NAME, rid) is not None:
        return True
    handle = persist.db_handle()
    if handle is None:
        return False
    got = database.getEntryById(handle, database.EXPENSE_COLLECTION_NAME, rid)
    return bool(got.get("ok"))


def _unique_id(base: str, ocr_text: str) -> str:
    rid = base or _short_hash(ocr_text or "receipt")
    if not _taken(rid):
        return rid
    tagged = f"{rid}-{_short_hash(ocr_text or rid)}"
    if not _taken(tagged):
        return tagged
    n = 2
    while n < 50:
        candidate = f"{tagged}-{n}"
        if not _taken(candidate):
            return candidate
        n += 1
    return f"{tagged}-{_short_hash(rid + str(n))}"


def _load(rid: str) -> dict[str, Any] | None:
    handle = persist.db_handle()
    if handle is not None:
        got = database.getEntryById(handle, database.EXPENSE_COLLECTION_NAME, rid)
        if got.get("ok"):
            entry = got.get("entry")
            if isinstance(entry, dict):
                return entry
    queued = persist_queue.get(database.EXPENSE_COLLECTION_NAME, rid)
    return dict(queued) if isinstance(queued, dict) else None


def _append(rows: list[dict[str, Any]], seen: set[str], row: dict[str, Any]) -> None:
    rid = str(row.get("_id") or row.get("receipt_id") or "").strip()
    if not rid or rid in seen:
        return
    seen.add(rid)
    rows.append(public_expense(row))


def public_expense(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["id"] = str(out.get("_id") or out.get("receipt_id") or "")
    out["receipt_id"] = str(out.get("receipt_id") or out["id"])
    for key in ("time", "created", "purchase_time", "lent_returned_date", "repayment_on"):
        stamp = out.get(key)
        parsed = database._as_time(stamp) if stamp not in (None, "") else None
        if parsed is not None:
            out[key] = parsed.isoformat()
    return out
