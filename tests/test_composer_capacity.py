"""HTTP model admission, quick replies, and completion lifecycle."""

import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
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


@pytest.fixture
def completion_models(server, monkeypatch, tmp_path):
    root = tmp_path / "weights"
    root.mkdir()
    files = ("big.gguf", "small.gguf")
    (root / files[0]).write_bytes(b"b" * 50)
    (root / files[1]).write_bytes(b"s" * 20)
    manifest = {
        "roles": {
            "worker": {
                "primary": {"filename": files[0], "repo_id": "test/big", "bytes": 50},
                "backup": {"filename": files[1], "repo_id": "test/small", "bytes": 20},
            },
            "alternate": {"primary": {"filename": files[1], "bytes": 20}},
        }
    }
    monkeypatch.setattr(models.config, "BACKUP_MODELS_DIR", root)
    monkeypatch.setattr(models, "load_manifest", lambda: manifest)
    monkeypatch.setattr(models.config, "VERIFY_MODEL_HASH", False)
    monkeypatch.setattr(models, "_gpu_check", lambda: SimpleNamespace(use_gpu=lambda *_: {}))
    for key in ("_LLM", "_LOADED_ROLE", "_LOADED_PATH", "_LOADED_ROOT", "_LOADED_N_CTX"):
        monkeypatch.setattr(models, key, None)
    ample = 8 * 1024**3
    state = {"free": ample, "error": False, "loads": [], "closes": [], "calls": []}
    monkeypatch.setattr(models, "_available_ram", lambda: state["free"])

    class FakeLlama:
        def __init__(self, *, model_path, n_ctx, **_kw):
            self.name = Path(model_path).name
            self.context = ["constructor state"]
            state["loads"].append((self.name, n_ctx))

        def reset(self):
            self.context.clear()

        def close(self):
            state["closes"].append(self.name)

        def create_chat_completion(self, *, messages, **_kw):
            assert not self.context, "request inherited old inference state"
            self.context.extend(messages)
            state["calls"].append((self.name, messages))
            if state["error"]:
                raise RuntimeError("test generation failure")
            return {"choices": [{"message": {"content": f"Answer from {self.name}"}}]}

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=FakeLlama))

    def call(prompt="test", **body):
        body.setdefault("max_tokens", 128)
        body["messages"] = [
            {"role": "system", "content": "Answer briefly."},
            {"role": "user", "content": prompt},
        ]
        return server("/v1/chat/completions", body, {"Authorization": "Bearer test-token"})

    try:
        yield call, state, root
    finally:
        if models.has_warm_model():
            models.unloadModel()


def test_shared_completions_reuse_exact_backup_with_fresh_context(completion_models, server, monkeypatch):
    call, state, _root = completion_models
    flags = {"shared-model": True}
    assert call("first", model="small.gguf", **flags)[0] == 200
    assert models._LLM.context == []
    state["free"] = 1024**3  # Can't load a fresh model, but the warm one still fits.
    assert json.loads(server("/health")[1])["chat_capacity"] == "warm"
    monkeypatch.setattr(models, "_NO_SYSTEM_ROLE", True)  # A previous model had a different template.
    code, body = call("second", model="alternate", stream=True, **flags)
    assert code == 200 and "Answer from small.gguf" in body and "data: [DONE]" in body
    assert call("third", **flags)[0] == 200
    assert state["loads"] == [("small.gguf", 4096)]
    assert state["closes"] == []
    assert [turn[-1]["content"] for _, turn in state["calls"]] == ["first", "second", "third"]
    assert all(turn[0]["role"] == "system" for _, turn in state["calls"])
    assert models._LLM.context == []


def test_auto_selects_largest_and_resizes_context(completion_models):
    call, state, _root = completion_models
    flags = {"shared-model": True}
    assert call(model="test/small", **flags)[0] == 200
    assert call(**flags)[0] == 200
    assert call(model="big", max_tokens=5000, **flags)[0] == 200
    assert state["loads"] == [("small.gguf", 4096), ("big.gguf", 4096), ("big.gguf", 8192)]
    assert state["closes"] == ["small.gguf", "big.gguf"]


@pytest.mark.parametrize("flags", [{}, {"shared-model": False}, {"shared-model": "true"}, {"shared-model": 1}, {"shared-model": None}])
def test_only_literal_true_retains_completion_model(completion_models, flags):
    call, state, _root = completion_models
    assert call(**{"shared-model": True})[0] == 200
    assert call(**flags)[0] == 200
    assert state["loads"] == [("big.gguf", 4096)]
    assert state["closes"] == ["big.gguf"]
    assert not models.has_warm_model()


def test_rejected_model_preserves_warm_slot_and_errors_unload_when_not_shared(completion_models):
    call, state, root = completion_models
    assert call(model="small", **{"shared-model": True})[0] == 200
    assert call(model="unknown.gguf") == (404, "unknown_model")
    assert call(model=3) == (400, "bad_body")
    (root / "big.gguf").unlink()
    assert call(model="big") == (404, "unknown_model")
    assert state["closes"] == []
    state["error"] = True
    assert call(model="small")[0] == 500
    assert state["closes"] == ["small.gguf"]
    assert not models.has_warm_model()


def test_explicit_cold_model_does_not_fall_back_to_smaller_weights(completion_models, monkeypatch):
    call, state, _root = completion_models
    monkeypatch.setattr(models, "_ram_ok", lambda path: path.name == "small.gguf")
    assert call(model="big") == (409, "busy")
    assert state["loads"] == []
    assert call()[0] == 200
    assert state["loads"] == [("small.gguf", 4096)]


def test_requested_model_can_use_ram_freed_by_the_previous_model(completion_models, monkeypatch):
    call, state, _root = completion_models
    flags = {"shared-model": True}
    assert call(model="small", **flags)[0] == 200
    monkeypatch.setattr(models, "_ram_ok", lambda _path: not models.has_warm_model())
    assert call(model="big", **flags)[0] == 200
    assert state["loads"] == [("small.gguf", 4096), ("big.gguf", 4096)]
    assert state["closes"] == ["small.gguf"]
