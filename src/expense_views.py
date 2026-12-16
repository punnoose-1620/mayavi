"""Expense page projections and full-ledger rollups."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
from statistics import median

import database
from persist_expenses import normalize_currency

PAGE_SIZE = 25
SPENDING_VIEWS = {"all", "monthly", "annual"}
SUMMARY_FIELDS = {key: 1 for key in (
    "receipt_id", "purchase_time", "time", "category", "amount", "items.total", "currency", "lent_flag",
)}


def _money(raw):
    try:
        value = Decimal(str(raw))
        return value if value.is_finite() else None
    except (ValueError, InvalidOperation):
        return None


def _date(value):
    parsed = database._as_time(value)
    return parsed.astimezone() if parsed else None


def _lines(rows):
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        amount = _money(row.get("amount"))
        if row.get("name") and amount is not None:
            yield {"name": str(row["name"]), "amount": amount}


def ledger_rows(records, *, details=True):
    rows = []
    for record in records:
        when = _date(record.get("purchase_time")) or _date(record.get("time"))
        items = record.get("items")
        items = items if isinstance(items, dict) else {}
        amount = _money(record.get("amount"))
        if amount is None:
            amount = _money(items.get("total"))
        if when is None or amount is None:
            continue
        lent = bool(record.get("lent_flag"))
        row = {
            "id": str(record.get("receipt_id") or record["_id"]),
            "purchaseTime": when.isoformat(),
            "currency": normalize_currency(record.get("currency")),
            "amount": amount,
            "category": str(record.get("category") or ("Lent" if lent else "Other")),
            "lent": lent,
        }
        if details:
            returned = _date(record.get("lent_returned_date"))
            row.update(
                merchant=str(record.get("store") or "Receipt"),
                location=", ".join(str(record[k]) for k in ("landmark", "city", "country") if record.get(k)),
                comments=str(record.get("comments") or ""),
                returnedOn=returned.isoformat() if returned else None,
                returnTransactionId=str(record.get("return_transaction_id") or ""),
                receiptFile=str(record.get("receipt_file") or ""),
                items=list(_lines(items.get("lines"))),
                adjustments=list(_lines(items.get("adjustments"))),
                subtotal=_money(items.get("subtotal")),
            )
        rows.append((when, row["id"], row))
    return [row for _, _, row in sorted(rows, key=lambda entry: entry[:2], reverse=True)]


def _categories(rows):
    sums, labels = defaultdict(Decimal), {}
    for row in rows:
        if not row["lent"]:
            key = row["currency"], row["category"].casefold()
            sums[key] += row["amount"]
            labels.setdefault(key, row["category"])
    return [{"currency": key[0], "category": labels[key], "amount": value}
            for key, value in sorted(sums.items(), key=lambda item: (-item[1], item[0]))]


def periods(ledger, *, annual=False):
    groups = defaultdict(list)
    for row in ledger:
        groups[row["purchaseTime"][:4 if annual else 7]].append(row)
    out = []
    for key, rows in sorted(groups.items(), reverse=True):
        categories = _categories(rows)
        totals = defaultdict(Decimal)
        for item in categories:
            totals[item["currency"]] += item["amount"]
        out.append({
            "key": key, "count": len(rows), "categories": categories,
            "totals": [{"currency": currency, "amount": amount} for currency, amount in sorted(totals.items())],
            "children": periods(rows) if annual else rows,
        })
    return out


def statistics(ledger, view):
    samples, totals_by_period = defaultdict(list), defaultdict(Decimal)
    for row in ledger:
        if row["lent"]:
            continue
        if view == "all":
            samples[row["currency"]].append(row["amount"])
        else:
            period = row["purchaseTime"][:4 if view == "annual" else 7]
            totals_by_period[row["currency"], period] += row["amount"]
    for (currency, _), total in totals_by_period.items():
        samples[currency].append(total)
    categories = defaultdict(list)
    for row in _categories(ledger):
        categories[row["currency"]].append(row)
    return [
        {"currency": currency, "total": sum(values), "average": sum(values) / len(values),
         "median": median(values), "categories": categories[currency]}
        for currency, values in sorted(samples.items(), key=lambda entry: (-len(entry[1]), entry[0]))
    ]


def page(rows, number):
    total = len(rows)
    number = min(number, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    start = (number - 1) * PAGE_SIZE
    end = min(start + PAGE_SIZE, total)
    return {"rows": rows[start:end], "page": number, "total": total, "start": start + 1 if total else 0,
            "end": end, "hasNext": end < total}


def json_amounts(value):
    """Keep decimal arithmetic exact until emitting JSON numbers for the UI."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: json_amounts(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_amounts(item) for item in value]
    return value
