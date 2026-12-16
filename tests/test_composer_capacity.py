"""Model admission and HTTP behavior of the RAM-aware composer."""

from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import app
import models


@pytest.fixture
def server(monkeypatch, tmp_path):
    app.config.use_temp(tmp_path)
    monkeypatch.setattr(app, "_MODEL_TASK", app._ModelTask())
    monkeypatch.setattr(app, "NO_MODEL", False)
    monkeypatch.setattr(app.config, "COMPLETIONS_TOKEN", "test-token")
    monkeypatch.setattr(app.persist, "ensure_connected", lambda: None)
    monkeypatch.setattr(app.Handler, "_resolve_tenant", lambda *_args, **_kw: SimpleNamespace(id="dev_abcdefabcdef"))
    monkeypatch.setattr(app.Handler, "_note_device", lambda *_args, **_kw: None)
    monkeypatch.setattr(app.expense, "photo_ocr_error", lambda: "")
    with ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as httpd:
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def request(path, data=None, headers=None):
            req = Request(
                f"http://127.0.0.1:{httpd.server_port}{path}",
                data=None if data is None else json.dumps(data).encode(),
                headers=headers or {},
            )
            try:
                response = urlopen(req, timeout=5)
            except HTTPError as exc:
                response = exc
            with response:
                return response.status, response.read().decode()

        try:
            yield request
        finally:
            httpd.shutdown()
            thread.join()


def test_capacity_and_quick_reply_do_not_start_a_normal_turn(server, monkeypatch):
    replies = []
    saved = []
    state = {"fresh": False, "warm": False}
    monkeypatch.setattr(models, "loadable_models", lambda **kw: [{}] if state["fresh"] else [])
    monkeypatch.setattr(models, "has_warm_model", lambda: state["warm"])
    monkeypatch.setattr(app, "append_turn", lambda turn, _device: saved.append(turn))

    def quick(prompt):
        replies.append(prompt)
        assert app._MODEL_TASK.kind == "quick"
        return {"ok": True, "text": "Short answer."}

    monkeypatch.setattr(models, "generate_quick", quick)
    assert json.loads(server("/health")[1])["chat_capacity"] == "unavailable"
    assert server("/turns", {"prompt": "draft", "quick_reply": True})[0] == 409
    state["warm"] = True
    assert json.loads(server("/health")[1])["chat_capacity"] == "warm"
    assert server("/turns", {"prompt": "draft"})[0] == 409
    code, body = server("/turns", {"prompt": "draft", "quick_reply": True, "coding": True})
    assert code == 200 and "Short answer." in body
    assert replies == ["draft"]
    assert saved[0]["shape"] == "quick_reply"
    assert saved[0]["thread_id"] is None
    assert saved[0]["attachments"] == []
    assert json.loads(server("/health")[1])["chat_capacity"] == "warm"
    state["fresh"] = True
    assert json.loads(server("/health")[1])["chat_capacity"] == "ready"


def test_api_can_wait_for_quick_but_other_chat_is_busy(server, monkeypatch):
    quick_entered = Event()
    release_quick = Event()
    api_ran = Event()
    monkeypatch.setattr(models, "loadable_models", lambda *, include_loaded=True: [{}] if include_loaded else [])
    monkeypatch.setattr(models, "has_warm_model", lambda: True)
    monkeypatch.setattr(app, "append_turn", lambda *_: None)

    def quick(_prompt):
        quick_entered.set()
        assert release_quick.wait(3)
        return {"ok": True, "text": "quick"}

    def completion(*_args, **_kwargs):
        api_ran.set()
        return {"ok": True, "text": "API"}

    monkeypatch.setattr(models, "generate_quick", quick)
    monkeypatch.setattr(models, "generate_open", completion)
    messages = [{"role": "system", "content": "Answer"}, {"role": "user", "content": "Test"}]
    with ThreadPoolExecutor(max_workers=2) as pool:
        reply = pool.submit(server, "/turns", {"prompt": "draft", "quick_reply": True})
        try:
            assert quick_entered.wait(2)
            api = pool.submit(server, "/v1/chat/completions", {"messages": messages}, {"Authorization": "Bearer test-token"})
            assert json.loads(server("/health")[1])["chat_capacity"] == "active"
            assert server("/turns", {"prompt": "other draft", "quick_reply": True})[0] == 409
            assert not api_ran.is_set()
        finally:
            release_quick.set()
        assert reply.result()[0] == 200
        assert api.result()[0] == 200
        assert api_ran.is_set()


def test_quick_generation_reuses_model_but_resets_context(monkeypatch, tmp_path):
    app.config.use_temp(tmp_path)
    calls = []

    class WarmModel:
        def reset(self):
            calls.append("reset")

        def create_chat_completion(self, **kwargs):
            calls.append(kwargs)
            return {"choices": [{"message": {"content": "Answer"}}]}

    warm = WarmModel()
    monkeypatch.setattr(models, "_LLM", warm)
    monkeypatch.setattr(models, "_LOADED_ROLE", "builder_qwen")
    monkeypatch.setattr(models, "_LOADED_N_CTX", 4096)
    monkeypatch.setattr(models, "_NO_SYSTEM_ROLE", False)
    monkeypatch.setattr(models, "_available_ram", lambda: models.GENERATE_MIN_AVAILABLE)
    assert models.generate_quick("new question")["text"] == "Answer"
    assert calls[0] == calls[2] == "reset"
    assert calls[1]["messages"][-1] == {"role": "user", "content": "new question"}
    assert calls[1]["max_tokens"] == 192
    assert models._LLM is warm
    monkeypatch.setattr(models, "_available_ram", lambda: 0)
    assert models.generate_quick("new question")["error"] == "ram_dropped"
    assert models._LLM is warm


def test_photo_upload_rejected_before_accepting_data(server, monkeypatch):
    seen = []
    assert server("/upload-photo?check=1", {}) == (200, '{"ok": true}')
    monkeypatch.setattr(app.expense, "photo_ocr_error", lambda: "ocr_weights_missing")
    monkeypatch.setattr(app.expense, "audit_photo_failure", lambda code, *, stage: seen.append((code, stage)) or "run_test")
    monkeypatch.setattr(app.Handler, "_form_parts", lambda *_args: pytest.fail("unavailable OCR must not accept photos"))
    assert json.loads(server("/health")[1])["receipt_ocr_error"] == "ocr_weights_missing"
    code, body = server("/upload-photo?check=1", {})
    assert code == 503
    assert json.loads(body)["error"] == "ocr_weights_missing"
    code, body = server("/upload-photo", {"data": "private receipt"})
    assert code == 503
    assert json.loads(body) == {"ok": False, "error": "ocr_weights_missing", "run_id": "run_test"}
    assert seen == [("ocr_weights_missing", "upload")] * 2
