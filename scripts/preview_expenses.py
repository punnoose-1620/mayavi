"""Loopback-only Expenses preview. Uploaded files stay local; the ledger is dummy data."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4


PAGE_SIZE = 25
ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "ui" / "expenses.html"
UPLOADS = ROOT / "runtime" / "state" / "expenses-uploads"
CHUNK_SIZE = 64 * 1024
RECEIPTS = "/expenses/api/receipts"
RECEIPT_NAME = re.compile(r"receipt-(\d{8}T\d{12}Z)-[a-f0-9]{32}(?:\.[a-z0-9]{1,16})?")
SHOPS = (
    ("Lindholm Market", "Groceries", 46850, ("Coffee", "Weekly groceries")),
    ("City Transit", "Transport", 79000, ("Monthly travel pass",)),
    ("North Pier Café", "Dining", 14600, ("Lunch", "Coffee")),
    ("Home Supply", "Household", 32800, ("Cleaning supplies",)),
    ("Harbour Pharmacy", "Health", 22500, ("Pharmacy purchase",)),
    ("City Energy", "Utilities", 65900, ("Electricity bill",)),
)


def sample_expenses():
    rows = []
    # Enough rows to test paging, with multiple years, currencies and loan states.
    months = ("2026-12", "2026-11", "2026-10", "2026-07", "2026-04", "2025-12", "2025-08")
    for i in range(34):
        merchant, category, amount, item_names = SHOPS[i % len(SHOPS)]
        currency = "EUR" if i in (18, 30) else "SEK"
        if currency == "EUR":
            amount //= 10
        amount += i * 120
        parts = [amount // len(item_names)] * len(item_names)
        parts[-1] += amount - sum(parts)
        rows.append({
            "id": f"DEMO-{i + 1:03}",
            "purchaseTime": f"{months[i // 5]}-{14 - i % 5 * 2:02}T{10 + i % 8:02}:{5 + i % 4 * 10:02}:00",
            "merchant": merchant,
            "location": "Gothenburg, Sweden" if currency == "SEK" else "Helsinki, Finland",
            "category": category,
            "amount": amount,
            "currency": currency,
            "comments": "Weekly shop, including coffee and pantry staples." if i == 0 else "",
            "lent": False,
            "items": [{"name": name, "amount": part} for name, part in zip(item_names, parts)],
        })
    for key, stamp, returned in (
        ("DEMO-L01", "2026-12-11T18:20:00", None),
        ("DEMO-L02", "2025-12-15T13:15:00", "2025-12-20T13:00:00"),
    ):
        rows.append({"id": key, "purchaseTime": stamp, "merchant": "Loan to Alex", "category": "Lent",
                     "amount": 200000, "currency": "SEK", "lent": True, "returnedOn": returned,
                     "comments": "Personal loan.", "items": []})
    return sorted(rows, key=lambda row: (row["purchaseTime"], row["id"]), reverse=True)


def spend_by_category(rows):
    categories = defaultdict(int)
    for row in rows:
        if not row["lent"]:
            categories[row["currency"], row["category"]] += row["amount"]
    return [{"currency": currency, "category": category, "amount": amount}
            for (currency, category), amount in sorted(categories.items(), key=lambda item: (-item[1], item[0]))]


def period(ledger, key, children):
    totals = defaultdict(int)
    categories = spend_by_category(ledger)
    for category in categories:
        totals[category["currency"]] += category["amount"]
    return {"key": key, "count": len(ledger), "categories": categories, "children": children,
            "totals": [{"currency": currency, "amount": amount} for currency, amount in sorted(totals.items())]}


def periods(ledger, annual=False):
    groups = defaultdict(list)
    for row in ledger:
        groups[row["purchaseTime"][:4 if annual else 7]].append(row)
    return [period(rows, key, periods(rows) if annual else rows) for key, rows in sorted(groups.items(), reverse=True)]


def statistics(ledger, view):
    purchases = [row for row in ledger if not row["lent"]]
    categories = spend_by_category(purchases)
    currencies = defaultdict(list)
    if view == "all":
        for row in purchases:
            currencies[row["currency"]].append(row["amount"])
    else:
        for group in periods(purchases, annual=view == "annual"):
            for entry in group["totals"]:
                currencies[entry["currency"]].append(entry["amount"])
    return [{"currency": currency, "total": sum(values), "average": sum(values) / len(values),
             "median": median(values), "categories": [row for row in categories if row["currency"] == currency]}
            for currency, values in sorted(currencies.items(), key=lambda entry: (-len(entry[1]), entry[0]))]


def store_upload(folder, source, length, original_name):
    """Keep the original bytes and publish only after the whole upload arrives."""
    stamp = datetime.now(timezone.utc)
    suffix = Path(original_name.replace("\\", "/").rsplit("/", 1)[-1]).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,16}", suffix):
        suffix = ""
    name = f"receipt-{stamp:%Y%m%dT%H%M%S%fZ}-{uuid4().hex}{suffix}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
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
        temp.replace(folder / name)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return name


def stored_uploads(folder):
    if not folder.is_dir():
        return []
    rows = []
    for file in sorted(folder.iterdir(), reverse=True):
        match = RECEIPT_NAME.fullmatch(file.name)
        if match and not file.is_symlink() and file.is_file():
            try:
                timestamp = datetime.strptime(match[1], "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            rows.append({"name": file.name, "addedAt": timestamp.isoformat(), "download": f"{RECEIPTS}/{file.name}"})
    return rows


def make_server(port, uploads_dir=UPLOADS):
    expenses = sample_expenses()
    demo_uploads = [
        {"name": "lindholm-market-14-dec.jpg", "addedAt": "2026-12-14T20:34:00"},
        {"name": "city-transit-dec.png", "addedAt": "2026-12-13T17:08:00"},
        {"name": "north-pier-cafe.heic", "addedAt": "2026-12-11T12:46:00"},
    ]
    uploads_dir = Path(uploads_dir)

    class Preview(BaseHTTPRequestHandler):
        def send(self, code, payload, kind="application/json; charset=utf-8"):
            body = json.dumps(payload).encode() if kind.startswith("application/json") else payload
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path in ("/", "/expenses"):
                return self.send(200, UI.read_bytes(), "text/html; charset=utf-8")
            if url.path.startswith(RECEIPTS + "/"):
                return self.download(url.path.removeprefix(RECEIPTS + "/"))
            if url.path != "/expenses/api/ledger":
                return self.send(404, {"error": "Not found."})
            query = parse_qs(url.query)
            view = query.get("view", ["all"])[0]
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
            except ValueError:
                return self.send(400, {"error": "Invalid page number."})
            if view == "added":
                rows = sorted(stored_uploads(uploads_dir) + demo_uploads, key=lambda row: row["addedAt"], reverse=True)
                stats = []
            elif view in ("all", "monthly", "annual"):
                rows = expenses if view == "all" else periods(expenses, annual=view == "annual")
                stats = statistics(expenses, view)
            else:
                return self.send(400, {"error": "Unknown expense view."})
            start = (page - 1) * PAGE_SIZE
            end = min(start + PAGE_SIZE, len(rows))
            self.send(200, {"preview": True, "rows": rows[start:end], "stats": stats, "total": len(rows),
                            "start": start + 1 if start < end else 0, "end": end, "hasNext": end < len(rows)})

        def download(self, name):
            file = uploads_dir / name
            if not RECEIPT_NAME.fullmatch(name) or file.is_symlink() or not file.is_file():
                return self.send(404, {"error": "Not found."})
            try:
                source = file.open("rb")
            except OSError:
                return self.send(404, {"error": "Not found."})
            with source:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(source, self.wfile, CHUNK_SIZE)

        def do_POST(self):
            if urlsplit(self.path).path != RECEIPTS:
                return self.send(404, {"error": "Not found."})
            original = self.headers.get("X-Receipt-Name")
            if original is None:
                return self.send(400, {"error": "Attach a file first."})
            try:
                size = int(self.headers["Content-Length"])
                if size < 0:
                    raise ValueError
            except (TypeError, ValueError):
                return self.send(400, {"error": "Invalid upload."})
            try:
                name = store_upload(uploads_dir, self.rfile, size, unquote(original))
            except EOFError:
                return self.send(400, {"error": "The upload was interrupted."})
            except OSError:
                return self.send(500, {"error": "Could not save the receipt on this device."})
            self.send(201, {"name": name, "message": "Saved the original file locally. No receipt was processed."})

        def log_message(self, _format, *_args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Preview)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--uploads-dir", type=Path, default=UPLOADS)
    args = parser.parse_args()
    with make_server(args.port, args.uploads_dir) as httpd:
        print(f"Expenses preview: http://127.0.0.1:{httpd.server_port}/expenses", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
