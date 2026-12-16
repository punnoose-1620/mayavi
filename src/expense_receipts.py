"""Durable, host-local receipt work, serialized with other model tasks."""

import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

from pymongo.errors import PyMongoError

import expense
import expense_uploads as uploads
import expense_views
import persist
import persist_expenses


class ReviewError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ReceiptQueue:
    def __init__(self, model_task, folder, *, no_model, has_model_ram=lambda: True):
        self.model_task, self.folder, self.no_model = model_task, folder, no_model
        self.has_model_ram = has_model_ram
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="expense-receipts", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=2)

    def upload(self, source, length, original, device, note):
        name = uploads.store_upload(self.folder(), source, length, original,
                                    state={"status": "queued", "device": device, "note": note})
        self._wake.set()
        return name

    def retry(self, name, device):
        path = uploads.receipt_file(self.folder(), name)
        if path is None:
            return None
        with self._lock:
            state = uploads.receipt_state(path)
            status = state.get("status")
            if status in {"queued", "running", "ready", "syncing", "recorded"}:
                return status
            uploads.save_receipt_state(path, status="queued", device=state.get("device", device),
                                       note=state.get("note", ""), corrections=state.get("corrections", ""))
        self._wake.set()
        return "queued"

    def preview(self, name):
        path = self._path(name)
        state = uploads.receipt_state(path)
        if state.get("status") not in {"ready", "syncing"}:
            raise ReviewError(409, "This receipt does not have a draft ready to review.")
        raw = state["draft"]
        row = expense_views.json_amounts(expense_views.ledger_rows([raw])[0])
        return {
            "receipt": name, "version": state["version"], "entry": row,
            "status": state["status"], "corrections": state.get("corrections", ""),
            "repaymentFor": raw.get("repayment_for"), "repaymentOn": raw.get("repayment_on"),
            "model": state.get("model", ""), "elapsedSeconds": state.get("elapsed_seconds", 0),
        }

    def rebuild(self, name, device, version, corrections):
        path = self._path(name)
        with self._lock:
            state = uploads.receipt_state(path)
            if state.get("status") not in {"ready", "failed", "unprocessed", None}:
                raise ReviewError(409, "This receipt cannot be re-built while it is being processed or after syncing.")
            if state.get("version") and state["version"] != version:
                raise ReviewError(409, "This draft has changed. Open the receipt again before re-building.")
            uploads.save_receipt_state(path, status="queued", device=state.get("device", device),
                                       note=state.get("note", ""), corrections=corrections)
        self._wake.set()
        return "queued"

    def sync(self, name, version):
        path = self._path(name)
        with self._lock:
            state = uploads.receipt_state(path)
            if state.get("status") == "recorded":
                return "recorded"
            if state.get("status") not in {"ready", "syncing"} or state.get("version") != version:
                raise ReviewError(409, "This draft has changed. Open the receipt again before syncing.")
            persist.ensure_connected()
            handle = persist.db_handle()
            if handle is None:
                raise ReviewError(503, "MongoDB is unavailable. The draft is still saved here; try syncing again later.")
            # A crash or uncertain write must not permit editing a possibly committed receipt.
            uploads.save_receipt_state(path, **{**state, "status": "syncing"})
            try:
                prior = persist_expenses.receipt_file_entry(name)
                if prior and prior["_id"] != state["draft"]["_id"]:
                    # Preserve a receipt recorded by the pre-review workflow.
                    if not persist_expenses.resume_receipt_return(prior, state["device"]).get("ok"):
                        raise ReviewError(409, "The existing repayment receipt could not close its loan.")
                else:
                    persist_expenses.sync_receipt_draft(state["draft"], handle)
            except persist_expenses.ReceiptSyncConflict as exc:
                if not exc.partial:
                    uploads.save_receipt_state(path, **{**state, "status": "ready"})
                raise ReviewError(409, str(exc)) from exc
            except PyMongoError as exc:
                raise ReviewError(503, "Could not confirm the database write. Use Sync to DB again to check or finish it.") from exc
            uploads.save_receipt_state(path, status="recorded")
        return "recorded"

    def _path(self, name):
        path = uploads.receipt_file(self.folder(), name)
        if path is None:
            raise ReviewError(404, "Receipt not found.")
        return path

    def _loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                state = self.step()
            except OSError:
                state = "busy"
            if state != "worked":
                self._wake.wait(timeout=2 if state == "busy" else None)

    def step(self):
        """Leave pending receipts queued until the model slot and RAM are available."""
        folder = self.folder()
        # Sidecars without originals (for example after an interrupted upload) are not work.
        with self._lock:
            for entry in sorted(folder.glob(".receipt-*.json")):
                path = uploads.receipt_file(folder, entry.name[1:-5])
                state = uploads.receipt_state(path) if path else {}
                if state.get("status") in {"queued", "running"} and state.get("device"):
                    break
            else:
                return "idle"
            if not self.model_task.acquire("expense"):
                return "busy"
            claimed = False
            try:
                if not self.no_model() and not self.has_model_ram():
                    return "busy"
                started = time.monotonic()
                running = {
                    **state, "status": "running", "stage": "Starting receipt processing", "model": "",
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                uploads.save_receipt_state(path, **running)
                claimed = True
            finally:
                if not claimed:
                    self.model_task.release()

        def progress(key, value):
            if running.get(key) != value:
                running[key] = value
                uploads.save_receipt_state(path, **running)

        try:
            out = self._prepare(path, state, lambda stage: progress("stage", stage),
                                lambda model: progress("model", model))
            summary = {
                "device": state["device"], "note": state.get("note", ""), "corrections": state.get("corrections", ""),
                "model": running["model"], "elapsed_seconds": int(time.monotonic() - started),
            }
            with self._lock:
                if out.get("draft"):
                    uploads.save_receipt_state(path, status="ready", version=uuid4().hex, draft=out["draft"], **summary)
                elif not out.get("recorded"):
                    uploads.save_receipt_state(path, status="failed", error=out["error"], **summary)
                else:
                    uploads.save_receipt_state(path, status="recorded")
        finally:
            self.model_task.release()
        return "worked"

    def _prepare(self, path, state, status, report_model):
        try:
            try:
                prior = persist_expenses.receipt_file_entry(path.name)
            except PyMongoError:
                prior = None  # A draft can be prepared offline; sync checks for existing rows again.
            if prior:
                # The expense may have committed just before an interruption.
                resumed = persist_expenses.resume_receipt_return(prior, state["device"])
                return {"recorded": True} if resumed.get("ok") else {
                    "error": "Repayment receipt saved, but its loan could not be closed.",
                }
            if self.no_model():
                return {"error": "Receipt processing needs a local model. Retry when one is available."}
            out = expense.run_expense(state.get("note", ""), status, device_id=state["device"],
                                      photo=path, receipt_file=path.name, draft_only=True,
                                      corrections=state.get("corrections", ""), report_model=report_model)
            return out if out.get("draft") else {"error": out.get("answer") or "No expense draft was created."}
        except Exception:
            return {"error": "Receipt processing stopped unexpectedly. Retry to use the saved original."}
