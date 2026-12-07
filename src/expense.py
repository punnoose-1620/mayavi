"""Host expenses turn: optional OCR, then the local GGUF extracts English fields.

Photo present → crop/B&W → Unlimited-OCR → unload OCR → GGUF.
No photo → skip OCR, user text only to the GGUF.
They never share RAM. Agents never import this file.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

import bill_image
import persist_expenses as expenses
import unlimited_ocr
from skills.host import ModelSession, result

SOFT_CATEGORIES = (
    "groceries",
    "household",
    "electronics",
    "clothing",
    "dining",
    "travel",
    "transport",
    "health",
    "housing",
    "utilities",
    "entertainment",
    "education",
    "services",
    "gifts",
    "other",
)

_EXTRACT = (
    "Extract one English JSON object from the receipt OCR (if any) and the user's note. "
    "No markdown. No commentary. Numbers must match the printed bill.\n"
    "Prefer these categories: "
    + ", ".join(SOFT_CATEGORIES)
    + ". A rare shop may use a new short token outside that list. "
    "Do not use Lent unless the user is recording a loan.\n"
    "Keys:\n"
    'intent: "expense" | "lent" | "return"\n'
    "receipt_id: printed id if present, else empty\n"
    "purchase_time: ISO-8601 with the precision printed on the bill "
    "(include microseconds if shown, else .000000). "
    "If the bill has a timezone, convert to UTC; if not, keep the printed clock without Z.\n"
    "store, landmark, city, country: all required and non-empty. Infer country from currency if needed.\n"
    "category: from the soft list or a rare extra token\n"
    "comments: optional for a purchase; for a loan, who and what\n"
    "currency: as printed; Kr means SEK\n"
    'items: {"lines":[{"name","amount"}], "subtotal", "adjustments":[{"name","amount" signed}], "total"}\n'
    "match_receipt_id: for return, the existing Lent receipt_id, else empty\n"
    "returned_on: for return, ISO-8601 of the repayment, else empty"
)

_OCR_CAP = 12_000
_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def run_expense(
    prompt: str,
    status,
    *,
    device_id: str,
    no_model: bool = False,
    photo: bytes | None = None,
    photo_name: str = "",
    complete: Callable[..., str] | None = None,
    ocr: Callable[..., list[str]] | None = None,
    ocr_text: str | None = None,
) -> dict:
    note = (prompt or "").strip()
    session = ModelSession(complete=complete, no_model=no_model)
    if not session.can_generate() and ocr is None and ocr_text is None:
        return result(
            "expenses",
            "Expenses needs a local model. Start the app without --no-model.",
            ok=True,
        )
    lines = _ocr_lines(photo, status, ocr=ocr, ocr_text=ocr_text)
    if isinstance(lines, dict):
        return lines
    ocr_body = "\n".join(lines)
    try:
        fn = session.require()
    except Exception as exc:
        return result("expenses", f"The local model did not load ({exc}).", ok=False)
    try:
        return _run(fn, note, ocr_body, status, device_id=device_id, photo=bool(photo))
    finally:
        session.close()


def _ocr_lines(
    photo: bytes | None,
    status,
    *,
    ocr: Callable[..., list[str]] | None,
    ocr_text: str | None,
) -> list[str] | dict:
    if ocr_text is not None:
        if isinstance(ocr_text, list):
            return [str(line).strip() for line in ocr_text if str(line).strip()]
        body = str(ocr_text).strip()
        return [line.strip() for line in body.splitlines() if line.strip()] if body else []
    if not photo:
        return []
    status("Preparing the receipt")
    path = None
    try:
        import models

        models.unloadModel()
    except Exception:
        pass
    try:
        path = bill_image.prepare(photo)
        status("Reading the receipt")
        if ocr is not None:
            rows = ocr(path)
        else:
            if not unlimited_ocr.ready():
                return result(
                    "expenses",
                    "OCR weights are missing. Put Baidu Unlimited-OCR files in models/UnlimitedOcr/.",
                    ok=False,
                    notices=["ocr_weights_missing"],
                )
            rows = unlimited_ocr.unlimitedOcr(path)
    except ValueError as exc:
        return result("expenses", f"That photo could not be read ({exc}).", ok=False, notices=["unsupported_image"])
    except RuntimeError as exc:
        return result("expenses", f"OCR failed ({exc}).", ok=False, notices=["ocr_failed"])
    except Exception as exc:
        return result("expenses", f"OCR failed ({type(exc).__name__}).", ok=False, notices=["ocr_failed"])
    finally:
        bill_image.cleanup(path)
        unlimited_ocr.unload()
    return [str(line).strip() for line in (rows or []) if str(line).strip()]


def _run(complete, note: str, ocr_body: str, status, *, device_id: str, photo: bool) -> dict:
    status("Extracting the bill")
    lent_rows = _open_loans()
    parsed = _extract(complete, note, ocr_body, lent_rows)
    if parsed is None:
        return result("expenses", "The model did not return bill fields as JSON. Nothing was saved.", ok=True)
    intent = str(parsed.get("intent") or "expense").strip().lower()
    if intent == "return":
        return _return_loan(complete, parsed, note, ocr_body, status, device_id=device_id, photo=photo)
    fields = parsed
    save = expenses.addLentEntry if intent == "lent" else expenses.addExpense
    out = save(device_id, fields, ocr_text=ocr_body)
    if out.get("error") == "bad_totals":
        status("Checking the totals")
        parsed = _extract(
            complete,
            note,
            ocr_body,
            lent_rows,
            mismatch=str(out.get("detail") or "totals"),
            previous=parsed,
        )
        if parsed is None:
            return result(
                "expenses",
                "The printed totals do not add up. Nothing was saved.",
                ok=True,
                notices=["expense_totals"],
            )
        intent = str(parsed.get("intent") or intent).strip().lower()
        save = expenses.addLentEntry if intent == "lent" else expenses.addExpense
        out = save(device_id, parsed, ocr_text=ocr_body)
    if not out.get("ok"):
        return result("expenses", _save_error(out), ok=True, notices=[str(out.get("error") or "expense")])
    row = out.get("expense") or {}
    verb = "Recorded a loan" if intent == "lent" else "Saved"
    queued = " (queued until Atlas is back)" if out.get("queued") else ""
    answer = (
        f"{verb}: {row.get('store') or 'store'} · {_amount_line(row)} · "
        f"{row.get('category') or ''} · {row.get('city') or ''}. "
        f"Receipt {row.get('receipt_id')}.{queued}"
    ).strip()
    return result("expenses", answer, ok=True)


def _return_loan(complete, parsed: dict, note: str, ocr_body: str, status, *, device_id: str, photo: bool) -> dict:
    match_id = str(parsed.get("match_receipt_id") or "").strip()
    open_ids = {str(row.get("receipt_id") or row.get("id") or "") for row in _open_loans()}
    if match_id not in open_ids:
        return result(
            "expenses",
            "I could not match this to an open loan. Name who you lent it to in the message.",
            ok=True,
        )
    slip_id = None
    if photo:
        status("Saving the repayment slip")
        slip = dict(parsed)
        slip["intent"] = "expense"
        out = expenses.addExpense(device_id, slip, ocr_text=ocr_body)
        if out.get("error") == "bad_totals":
            parsed = _extract(
                complete,
                note,
                ocr_body,
                _open_loans(),
                mismatch=str(out.get("detail") or "totals"),
                previous=parsed,
            ) or parsed
            out = expenses.addExpense(device_id, parsed, ocr_text=ocr_body)
        if not out.get("ok"):
            return result("expenses", _save_error(out), ok=True, notices=[str(out.get("error") or "expense")])
        slip_id = str(out.get("id") or "")
    status("Closing the loan")
    updated = expenses.updateLentEntry(
        match_id,
        returned_on=parsed.get("returned_on") or parsed.get("purchase_time"),
        return_transaction_id=slip_id,
        device_id=device_id,
    )
    if not updated.get("ok"):
        return result("expenses", _save_error(updated), ok=True)
    extra = f" Repayment slip {slip_id}." if slip_id else " No repayment photo, so return_transaction_id is empty."
    return result("expenses", f"Marked loan {match_id} as returned.{extra}", ok=True)


def _extract(
    complete,
    note: str,
    ocr_body: str,
    lent_rows: list[dict[str, Any]],
    *,
    mismatch: str | None = None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    user = "User note:\n" + (note or "(none)") + "\n\n"
    if ocr_body:
        user += "OCR text:\n" + ocr_body[:_OCR_CAP] + "\n\n"
    else:
        user += "OCR text:\n(none — no photo was uploaded)\n\n"
    if lent_rows:
        user += "Open Lent rows on this server (for return matching):\n"
        user += json.dumps(lent_rows, ensure_ascii=False) + "\n"
    else:
        user += "Open Lent rows on this server: none\n"
    if mismatch:
        user += (
            f"\nHost math rejected the previous items ({mismatch}, slack 0.05, total must be > 0.5). "
            "Fix items so sum(lines)≈subtotal and subtotal+adjustments≈total.\n"
        )
        if previous:
            user += "Previous JSON:\n" + json.dumps(previous, ensure_ascii=False) + "\n"
    text = complete(
        [{"role": "system", "content": _EXTRACT}, {"role": "user", "content": user}],
        max_tokens=1536,
    )
    return _parse_json(text)


def _open_loans() -> list[dict[str, Any]]:
    listed = expenses.getCategoryExpenses("Lent")
    rows = []
    for row in listed.get("expenses") or []:
        if row.get("lent_returned_date"):
            continue
        rows.append(
            {
                "receipt_id": row.get("receipt_id") or row.get("id"),
                "amount": row.get("amount"),
                "currency": row.get("currency"),
                "comments": row.get("comments"),
                "time": row.get("time"),
                "store": row.get("store"),
            }
        )
        if len(rows) >= 40:
            break
    return rows


def _parse_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    match = _JSON_BLOCK.search(raw)
    if not match:
        return None
    try:
        blob = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return blob if isinstance(blob, dict) else None


def _amount_line(row: dict[str, Any]) -> str:
    amount = row.get("amount")
    currency = row.get("currency") or "SEK"
    try:
        return f"{float(amount):.2f} {currency}"
    except (TypeError, ValueError):
        return str(currency)


def _save_error(out: dict[str, Any]) -> str:
    err = str(out.get("error") or "save_failed")
    known = {
        "bad_totals": "The printed totals do not add up. Nothing was saved.",
        "comments_required": "A loan needs a comment that says who and what. Nothing was saved.",
        "comments_empty": "That comment has no content words. Nothing was saved.",
        "missing_store": "The store name is missing. Nothing was saved.",
        "missing_location": "Landmark, city, and country are all required. Nothing was saved.",
        "missing_time": "The purchase time could not be read. Nothing was saved.",
        "missing_category": "The category is missing. Nothing was saved.",
        "missing_device": "This phone is not signed in.",
        "not_found": "That loan was not found on this server.",
        "not_lent": "That row is not a loan.",
    }
    return known.get(err, f"Could not save this bill ({err}). Nothing was saved.")
