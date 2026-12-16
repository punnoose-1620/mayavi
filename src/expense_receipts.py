"""Durable, host-local receipt work, serialized with other model tasks."""

import threading

from pymongo.errors import PyMongoError

import expense
import expense_uploads as uploads
import persist
import persist_expenses


class ReceiptQueue:
    def __init__(self, model_task, folder, *, no_model):
        self.model_task, self.folder, self.no_model = model_task, folder, no_model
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
            if status in {"queued", "running", "recorded"}:
                return status
            uploads.save_receipt_state(path, status="queued", device=state.get("device", device),
                                       note=state.get("note", ""))
        self._wake.set()
        return "queued"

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
        """Return promptly when the shared inference slot is busy."""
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
            try:
                uploads.save_receipt_state(path, **{**state, "status": "running"})
            except OSError:
                self.model_task.release()
                raise
        try:
            error = self._record(path, state)
            with self._lock:
                if error:
                    uploads.save_receipt_state(path, **{**state, "status": "failed", "error": error})
                else:
                    uploads.save_receipt_state(path, status="recorded")
        finally:
            self.model_task.release()
        return "worked"

    def _record(self, path, state):
        try:
            persist.ensure_connected()
            if prior := persist_expenses.receipt_file_entry(path.name):
                # The expense may have committed just before an interruption.
                resumed = persist_expenses.resume_receipt_return(prior, state["device"])
                return "" if resumed.get("ok") else "Repayment receipt saved, but its loan could not be closed."
            if self.no_model():
                return "Receipt processing needs a local model. Retry when one is available."
            out = expense.run_expense(state.get("note", ""), lambda _: None, device_id=state["device"],
                                      photo=path, receipt_file=path.name)
            if not out.get("recorded"):
                return out.get("answer") or "No expense was recorded."
            return ""
        except PyMongoError:
            return "Could not check the expense ledger. Retry when the database is available."
        except Exception:
            return "Receipt processing stopped unexpectedly. Retry to use the saved original."
