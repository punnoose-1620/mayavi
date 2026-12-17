"""Local GGUF resolve/load. Agents never import this file."""

from __future__ import annotations

import gc
import hashlib
import importlib.util
import json
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import config
import logger

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore

_INFER_LOCK = threading.Lock()
_LLM = None
_LOADED_ROLE: str | None = None
_LOADED_PATH: Path | None = None
_LOADED_ROOT: str | None = None
_LOADED_N_CTX: int | None = None
_LOADED_PARAMETERS_B: float = 0
_LOADED_GPU_LAYERS = 0
DEFAULT_N_CTX = 4096
OPEN_MAX_CTX = 32768
_CTX_STEPS = (4096, 8192, 16384, 32768)
_LETTER = None
_LETTER_LOCK = threading.Lock()
_LETTER_ROLE: str | None = None
_NO_SYSTEM_ROLE = False
RESERVE_BYTES = 2 * 1024 ** 3
GENERATE_MIN_AVAILABLE = 256 * 1024 ** 2
_GPU_CHECK = None
_MIN_WORKER_B: ContextVar[float] = ContextVar("min_worker_b", default=3.0)
_WORKER_CPU: ContextVar[bool] = ContextVar("worker_cpu", default=False)


def parameter_billions(slot: dict[str, Any]) -> float:
    """Read the explicit count for custom entries or the size in a GGUF filename."""
    try:
        if slot.get("parameters_b") is not None:
            return float(slot["parameters_b"])
    except (TypeError, ValueError):
        return 0
    match = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)b(?![a-z0-9])", str(slot.get("filename") or ""), re.I)
    return float(match[1]) if match else 0


@contextmanager
def cpu_workers_above(parameters_b: float):
    floor = _MIN_WORKER_B.set(max(_MIN_WORKER_B.get(), parameters_b))
    cpu = _WORKER_CPU.set(True)
    try:
        yield
    finally:
        _WORKER_CPU.reset(cpu)
        _MIN_WORKER_B.reset(floor)


def routed_workers() -> bool:
    return _WORKER_CPU.get()


def _gpu_check():
    global _GPU_CHECK
    if _GPU_CHECK is None:
        path = Path(__file__).resolve().parent / "gpu-check.py"
        spec = importlib.util.spec_from_file_location("gpu_check", path)
        if spec is None or spec.loader is None:
            raise ImportError("gpu-check.py missing")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _GPU_CHECK = mod
    return _GPU_CHECK


def usb_manifest_path() -> Path | None:
    if config.MODELS_DIR and config.MODELS_DIR.is_dir():
        path = config.MODELS_DIR / "models.json"
        if path.is_file():
            return path
    return None


def manifest_path() -> Path:
    return usb_manifest_path() or config.MODELS_JSON


def load_manifest() -> dict[str, Any]:
    baseline = json.loads(config.MODELS_JSON.read_text(encoding="utf-8"))
    path = usb_manifest_path()
    if path is None:
        return baseline
    manifest = json.loads(path.read_text(encoding="utf-8"))
    roles = manifest.setdefault("roles", {})
    # Keep supported USB weights and migrate old ≤3B slots without requiring a
    # refreshed USB manifest before Mayavi can find the new backup models.
    for role, defaults in (baseline.get("roles") or {}).items():
        spec = roles.setdefault(role, {})
        for key in ("primary", "backup"):
            if parameter_billions(spec.get(key) or {}) <= 3:
                spec[key] = defaults.get(key) or {}
        spec.setdefault("license", defaults.get("license"))
        spec["use"] = list(dict.fromkeys([*(spec.get("use") or []), *(defaults.get("use") or [])]))
    return manifest


def save_manifest(data: dict[str, Any]) -> None:
    manifest_path().write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


_THIN_ROLES = {"router", "executor", "builder_qwen", "builder_llama"}


def pick_role(use: str, fallbacks: tuple[str, ...]) -> str:
    """First ready GGUF for a use tag, else the first ready fallback name."""
    ready = roles_for_use(use)
    if ready:
        return ready[0]
    for name in fallbacks:
        if role_is_ready(name):
            return name
    if routed_workers():
        for name in load_manifest().get("roles", {}):
            if role_is_ready(name):
                return name
    return fallbacks[0]


def roles_for_use(use: str) -> list[str]:
    """Role names tagged for this job, in manifest order, only if a GGUF is on disk."""
    wanted = str(use or "").strip()
    found: list[str] = []
    for name, spec in (load_manifest().get("roles") or {}).items():
        tags = spec.get("use") or []
        if wanted in tags and role_is_ready(name):
            found.append(name)
    return found


def role_is_ready(role: str) -> bool:
    spec = (load_manifest().get("roles") or {}).get(role)
    if not spec:
        return False
    primary_name = (spec.get("primary") or {}).get("filename") or ""
    for item in _candidates(role, spec):
        path = item.get("path")
        if not path or not Path(path).is_file():
            continue
        try:
            if item["bytes"] and Path(path).stat().st_size != item["bytes"]:
                continue
            if not _ram_ok(Path(path)):
                continue
        except OSError:
            continue
        if item.get("filename") == primary_name:
            return True
        if role in _THIN_ROLES:
            return True
    return False


def short_model_name(filename: str) -> str:
    """Family + generation only: 'Qwen 2.5', 'Gemma 3'. Not size or quant."""
    stem = Path(str(filename or "")).stem.replace("_", "-")
    low = stem.casefold()
    marks = (
        (r"qwen[-.]?3", "Qwen 3"),
        (r"qwen[-.]?2\.5", "Qwen 2.5"),
        (r"qwen[-.]?2", "Qwen 2"),
        (r"gemma[-.]?3", "Gemma 3"),
        (r"gemma[-.]?2", "Gemma 2"),
        (r"gemma", "Gemma"),
        (r"llama[-.]?3\.3", "Llama 3.3"),
        (r"llama[-.]?3\.2", "Llama 3.2"),
        (r"llama[-.]?3\.1", "Llama 3.1"),
        (r"llama[-.]?3", "Llama 3"),
        (r"deepseek", "DeepSeek"),
        (r"yi[-.]?coder", "Yi Coder"),
        (r"phi[-.]?3", "Phi 3"),
        (r"mistral", "Mistral"),
    )
    for pattern, name in marks:
        if re.search(pattern, low):
            return name
    token = re.split(r"[-.]", stem)[0].strip()
    return token[:24] if token else "the model"


def loaded_short_name() -> str:
    if _LOADED_PATH is None:
        return ""
    return short_model_name(Path(_LOADED_PATH).name)


def loadable_models(*, include_loaded: bool = True) -> list[dict[str, Any]]:
    """Unique on-disk GGUFs that fit free RAM (file * 1.2 + 2 GB). Largest first."""
    found: dict[str, dict[str, Any]] = {}
    for role, spec in (load_manifest().get("roles") or {}).items():
        for item in _candidates(role, spec):
            path = item.get("path")
            if not path:
                continue
            path = Path(path)
            try:
                if not path.is_file() or not _ram_ok(path):
                    continue
                key = str(path.resolve())
                size = path.stat().st_size
                if not size or (item["bytes"] and size != item["bytes"]):
                    continue
            except OSError:
                continue
            filename = str(item.get("filename") or path.name)
            found[key] = {
                "name": short_model_name(filename),
                "bytes": size,
                "filename": filename,
            }
    if include_loaded and _LOADED_PATH is not None and (
        _LOADED_PARAMETERS_B or parameter_billions({"filename": _LOADED_PATH.name})
    ) > _MIN_WORKER_B.get():
        try:
            path = Path(_LOADED_PATH)
            if path.is_file():
                key = str(path.resolve())
                if key not in found:
                    found[key] = {
                        "name": short_model_name(path.name),
                        "bytes": path.stat().st_size,
                        "filename": path.name,
                    }
        except OSError:
            pass
    return sorted(found.values(), key=lambda row: int(row.get("bytes") or 0), reverse=True)


def pick_plan_role() -> str:
    """Heaviest RAM-ok GGUF among roles tagged plan."""
    best_name = "builder_qwen"
    best_size = -1
    for name, spec in (load_manifest().get("roles") or {}).items():
        if "plan" not in (spec.get("use") or []):
            continue
        for item in _candidates(name, spec):
            path = item.get("path")
            if not path:
                continue
            path = Path(path)
            try:
                if not path.is_file() or not _ram_ok(path):
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            if size > best_size:
                best_size = size
                best_name = name
    return best_name


def pick_largest_role() -> str | None:
    """Role whose on-disk GGUF is the largest that still fits free RAM."""
    ready = loadable_models()
    if not ready:
        return None
    want = str(ready[0].get("filename") or "")
    want_bytes = int(ready[0].get("bytes") or 0)
    if not want:
        return None
    for role, spec in (load_manifest().get("roles") or {}).items():
        for item in _candidates(role, spec):
            path = item.get("path")
            if not path:
                continue
            path = Path(path)
            try:
                if not path.is_file():
                    continue
                if str(item.get("filename") or path.name) != want:
                    continue
                if want_bytes and path.stat().st_size != want_bytes:
                    continue
            except OSError:
                continue
            return role
    return None


def checkRam(role: str, file_path: str | Path | None = None) -> dict[str, Any]:
    run_id, agent = _ctx()
    path = Path(file_path) if file_path else None
    size = path.stat().st_size if path and path.is_file() else 0
    need = int(size * 1.2) + RESERVE_BYTES
    avail = _available_ram()
    ok = avail >= need if size else avail >= RESERVE_BYTES
    result = {
        "ok": ok,
        "role": role,
        "need": need,
        "available": avail,
        "path": str(path) if path else None,
    }
    return logger.finish(
        event="factory",
        tool="checkRam",
        run_id=run_id,
        agent_name=agent,
        result=result,
        summary=f"role={role} available={avail} need={need}",
    )


def resolveModel(role: str) -> dict[str, Any]:
    run_id, agent = _ctx()
    manifest = load_manifest()
    spec = manifest.get("roles", {}).get(role)
    if not spec:
        return logger.finish(
            event="factory",
            tool="resolveModel",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "unknown_role", "role": role},
        )
    candidates = _candidates(role, spec)
    chosen = None
    last_error = "not_found"
    viable: list[tuple[int, dict[str, Any], str, Path]] = []
    for item in candidates:
        path = item["path"]
        if not path.is_file():
            continue
        ram = _ram_ok(path)
        if not ram:
            last_error = "ram"
            continue
        expected = item.get("sha256") or ""
        size = item.get("bytes") or 0
        try:
            actual = path.stat().st_size
        except OSError:
            continue
        if not actual or (size and actual != size):
            last_error = "size_mismatch"
            continue
        digest = ""
        if config.VERIFY_MODEL_HASH:
            digest = _sha256(path)
            if expected and digest != expected:
                last_error = "hash_mismatch"
                continue
        viable.append((actual, item, digest or expected, path))
    if viable:
        viable.sort(key=lambda row: row[0], reverse=True)
        _actual, item, digest, path = viable[0]
        pin_size = item.get("bytes") or 0
        if config.VERIFY_MODEL_HASH:
            _pin_file(role, item["filename"], digest, path.stat().st_size)
        elif not pin_size:
            _pin_file(role, item["filename"], digest, path.stat().st_size)
        chosen = {**item, "path": str(path), "sha256": digest, "ok": True}
    if chosen is None and config.ALLOW_HF_DOWNLOAD:
        chosen = _download_backup(role, spec)
        last_error = chosen.get("error", last_error) if not chosen.get("ok") else last_error
    if not chosen or not chosen.get("ok"):
        return logger.finish(
            event="factory",
            tool="resolveModel",
            run_id=run_id,
            agent_name=agent,
            result={
                "ok": False,
                "error": last_error,
                "role": role,
                "filename": spec["primary"]["filename"],
            },
            summary=f"role={role} {last_error}",
        )
    return logger.finish(
        event="factory",
        tool="resolveModel",
        run_id=run_id,
        agent_name=agent,
        result=chosen,
        summary=f"role={role} root={chosen.get('root')}",
    )


def _estimate_tokens(text: str) -> int:
    raw = text or ""
    if not raw:
        return 0
    return max(1, len(raw) // 4)


def _snap_ctx(needed: int) -> int:
    need = max(DEFAULT_N_CTX, min(int(needed or DEFAULT_N_CTX), OPEN_MAX_CTX))
    for size in _CTX_STEPS:
        if need <= size:
            return size
    return OPEN_MAX_CTX


def loadModel(role: str, n_ctx: int | None = None) -> dict[str, Any]:
    """Load one GGUF with mmap. Not exercised until weights exist on disk."""
    want_ctx = max(512, min(int(n_ctx or DEFAULT_N_CTX), OPEN_MAX_CTX))
    return _load_resolved_model(role, resolveModel(role), want_ctx)


def pin_loaded_model(loaded: dict[str, Any]) -> dict[str, Any]:
    path = Path(loaded["path"]).resolve()
    stat = path.stat()
    return {"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "root": loaded.get("root"), "n_ctx": loaded.get("n_ctx")}


def load_pinned_model(role: str, pin: dict[str, Any]) -> dict[str, Any]:
    """Reopen the logged file, without role-based selection or fallback."""
    path = Path(pin["path"])
    try:
        stat = path.stat()
    except OSError:
        return {"ok": False, "error": "checkpoint_model_missing"}
    if stat.st_size != pin["size"] or stat.st_mtime_ns != pin["mtime_ns"]:
        return {"ok": False, "error": "checkpoint_model_changed"}
    ctx = int(pin.get("n_ctx") or DEFAULT_N_CTX)
    if not _can_reuse(path, ctx):
        if _LLM is not None:
            unloadModel()
        if not _fits_bytes(stat.st_size):
            return {"ok": False, "error": "ram"}
    return _load_resolved_model(role, {**pin, "ok": True, "filename": path.name}, ctx)


def _can_reuse(path: Path, n_ctx: int) -> bool:
    return (
        _LLM is not None and _LOADED_PATH == path and (_LOADED_N_CTX or 0) >= n_ctx
        and (not _WORKER_CPU.get() or _LOADED_GPU_LAYERS == 0)
    )


def _load_resolved_model(
    role: str, resolved: dict[str, Any], want_ctx: int, *, reuse_any_role: bool = False
) -> dict[str, Any]:
    global _LLM, _LOADED_ROLE, _LOADED_PATH, _LOADED_ROOT, _LOADED_N_CTX, _LOADED_PARAMETERS_B, _LOADED_GPU_LAYERS
    run_id, agent = _ctx()
    if not resolved.get("ok"):
        return logger.finish(
            event="factory",
            tool="loadModel",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": resolved.get("error", "resolve_failed"), "role": role},
        )
    path = Path(resolved["path"])
    if _can_reuse(path, want_ctx) and (reuse_any_role or _LOADED_ROLE == role):
        return logger.finish(
            event="factory",
            tool="loadModel",
            run_id=run_id,
            agent_name=agent,
            result={
                "ok": True,
                "role": _LOADED_ROLE,
                "root": _LOADED_ROOT,
                "path": str(path),
                "n_ctx": _LOADED_N_CTX,
                "reused": True,
            },
            summary=f"role={role} reused n_ctx={_LOADED_N_CTX}",
        )
    if _LLM is not None:
        unloadModel()
    try:
        from llama_cpp import Llama
    except ImportError:
        return logger.finish(
            event="factory",
            tool="loadModel",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "llama_cpp_missing", "role": role},
        )
    try:
        gpu = {"n_gpu_layers": 0, "reason": "routed_cpu"} if _WORKER_CPU.get() else _gpu_check().use_gpu(role, path)
    except Exception as exc:
        gpu = {"n_gpu_layers": 0, "reason": f"check_failed:{type(exc).__name__}"}
    layers = int(gpu.get("n_gpu_layers") or 0)
    try:
        _LLM = Llama(
            model_path=str(path),
            use_mmap=True,
            n_ctx=want_ctx,
            n_gpu_layers=layers,
            embedding=True,
            verbose=False,
        )
        _LOADED_ROLE = role
        _LOADED_PATH = path
        _LOADED_ROOT = resolved.get("root")
        _LOADED_N_CTX = want_ctx
        _LOADED_PARAMETERS_B = parameter_billions(resolved)
        _LOADED_GPU_LAYERS = layers
        return logger.finish(
            event="factory",
            tool="loadModel",
            run_id=run_id,
            agent_name=agent,
            result={
                "ok": True,
                "role": role,
                "root": _LOADED_ROOT,
                "path": str(path),
                "n_ctx": want_ctx,
                "n_gpu_layers": layers,
                "gpu": gpu.get("reason"),
            },
        )
    except Exception as exc:
        if layers:
            try:
                _LLM = Llama(
                    model_path=str(path),
                    use_mmap=True,
                    n_ctx=want_ctx,
                    n_gpu_layers=0,
                    embedding=True,
                    verbose=False,
                )
                _LOADED_ROLE = role
                _LOADED_PATH = path
                _LOADED_ROOT = resolved.get("root")
                _LOADED_N_CTX = want_ctx
                _LOADED_PARAMETERS_B = parameter_billions(resolved)
                _LOADED_GPU_LAYERS = 0
                return logger.finish(
                    event="factory",
                    tool="loadModel",
                    run_id=run_id,
                    agent_name=agent,
                    result={
                        "ok": True,
                        "role": role,
                        "root": _LOADED_ROOT,
                        "path": str(path),
                        "n_ctx": want_ctx,
                        "n_gpu_layers": 0,
                        "gpu": "fallback_cpu",
                    },
                    summary=f"gpu_fail={type(exc).__name__} cpu_fallback",
                )
            except Exception as retry_exc:
                exc = retry_exc
        _LLM = None
        _LOADED_ROLE = None
        _LOADED_PATH = None
        _LOADED_ROOT = None
        _LOADED_N_CTX = None
        _LOADED_PARAMETERS_B = 0
        _LOADED_GPU_LAYERS = 0
        return logger.finish(
            event="factory",
            tool="loadModel",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": type(exc).__name__, "role": role},
        )


def unloadModel() -> dict[str, Any]:
    global _LLM, _LOADED_ROLE, _LOADED_PATH, _LOADED_ROOT, _LOADED_N_CTX, _LOADED_PARAMETERS_B, _LOADED_GPU_LAYERS
    run_id, agent = _ctx()
    role = _LOADED_ROLE
    llm = _LLM
    _LLM = None
    _LOADED_ROLE = None
    _LOADED_PATH = None
    _LOADED_ROOT = None
    _LOADED_N_CTX = None
    _LOADED_PARAMETERS_B = 0
    _LOADED_GPU_LAYERS = 0
    if llm is not None:
        close = getattr(llm, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        del llm
        gc.collect()
    return logger.finish(
        event="factory",
        tool="unloadModel",
        run_id=run_id,
        agent_name=agent,
        result={"ok": True, "role": role},
    )


def canPair(role: str) -> dict[str, Any]:
    """True when free memory can hold a second copy of this role beside the one about to load."""
    resolved = resolveModel(role)
    if not resolved.get("ok"):
        return {"ok": False, "role": role, "gpu_copies": 0}
    path = Path(resolved["path"])
    weight = int(path.stat().st_size * 1.2)
    together = _available_ram() >= weight * 2 + RESERVE_BYTES
    copies = _gpu_check().gpu_copies(path, 2) if together else 0
    return {"ok": together, "role": role, "path": str(path), "gpu_copies": copies}


def loadLetter(role: str, *, gpu: bool) -> dict[str, Any]:
    """Load a second copy for the cover letter. The resume model stays loaded."""
    global _LETTER, _LETTER_ROLE
    run_id, agent = _ctx()
    resolved = resolveModel(role)
    if not resolved.get("ok"):
        return {"ok": False, "error": resolved.get("error", "resolve_failed"), "role": role}
    path = Path(resolved["path"])
    layers = 999 if gpu else 0
    try:
        _LETTER = _open_llama(path, layers)
        _LETTER_ROLE = role
    except Exception:
        if layers:
            try:
                _LETTER = _open_llama(path, 0)
                _LETTER_ROLE = role
                layers = 0
            except Exception as exc:
                _LETTER = None
                _LETTER_ROLE = None
                return logger.finish(
                    event="factory",
                    tool="loadLetter",
                    run_id=run_id,
                    agent_name=agent,
                    result={"ok": False, "error": type(exc).__name__, "role": role},
                )
        else:
            _LETTER = None
            _LETTER_ROLE = None
            return logger.finish(
                event="factory",
                tool="loadLetter",
                run_id=run_id,
                agent_name=agent,
                result={"ok": False, "error": "load_failed", "role": role},
            )
    device = "gpu" if layers else "cpu"
    return logger.finish(
        event="factory",
        tool="loadLetter",
        run_id=run_id,
        agent_name=agent,
        result={"ok": True, "role": role, "device": device, "path": str(path)},
        summary=f"role={role} device={device}",
    )


def unloadLetter() -> None:
    global _LETTER, _LETTER_ROLE
    llm = _LETTER
    _LETTER = None
    _LETTER_ROLE = None
    if llm is None:
        return
    close = getattr(llm, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
    del llm
    gc.collect()


def generateLetter(role: str, messages: list[dict[str, str]] | None = None, **kwargs: Any) -> dict[str, Any]:
    run_id, agent = _ctx()
    if _LETTER is None or _LETTER_ROLE != role:
        return logger.finish(
            event="tool",
            tool="generate",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "not_loaded", "role": role},
        )
    with _LETTER_LOCK:
        try:
            text = _chat(_LETTER, messages or [], **kwargs)
        except Exception as exc:
            return logger.finish(
                event="tool",
                tool="generate",
                run_id=run_id,
                agent_name=agent,
                result={"ok": False, "error": type(exc).__name__, "role": role},
            )
    return logger.finish(
        event="tool",
        tool="generate",
        run_id=run_id,
        agent_name=agent,
        result={"ok": True, "role": role, "text": text},
        summary=f"role={role} letter",
    )


def _open_llama(path: Path, layers: int):
    from llama_cpp import Llama

    return Llama(
        model_path=str(path),
        use_mmap=True,
        n_ctx=4096,
        n_gpu_layers=layers,
        embedding=True,
        verbose=False,
    )


def _chat(llm, messages: list[dict[str, str]], **kwargs: Any) -> str:
    payload = _fold_system_messages(messages) if _NO_SYSTEM_ROLE else list(messages)
    try:
        out = llm.create_chat_completion(
            messages=payload,
            temperature=kwargs.get("temperature", 0.2),
            max_tokens=kwargs.get("max_tokens", config.GENERATE_MAX_TOKENS),
        )
    except Exception as exc:
        if "system role not supported" not in str(exc).lower():
            raise
        globals()["_NO_SYSTEM_ROLE"] = True
        payload = _fold_system_messages(messages)
        out = llm.create_chat_completion(
            messages=payload,
            temperature=kwargs.get("temperature", 0.2),
            max_tokens=kwargs.get("max_tokens", config.GENERATE_MAX_TOKENS),
        )
    return out["choices"][0]["message"]["content"] or ""


def embed(texts: list[str]) -> dict[str, Any]:
    """Vectors for the model already loaded. Used to compare a project description with resume text."""
    run_id, agent = _ctx()
    role = _LOADED_ROLE
    if _LLM is None or not role:
        return logger.finish(
            event="tool",
            tool="embed",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "not_loaded"},
        )
    if not _INFER_LOCK.acquire(blocking=False):
        return logger.finish(
            event="tool",
            tool="embed",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "busy", "role": role},
        )
    try:
        vectors = _LLM.embed([str(text or "") for text in texts], normalize=True)
        if vectors and not isinstance(vectors[0], list):
            vectors = [vectors]
        return logger.finish(
            event="tool",
            tool="embed",
            run_id=run_id,
            agent_name=agent,
            result={"ok": True, "role": role, "vectors": vectors},
            summary=f"role={role} n={len(texts)}",
        )
    except Exception as exc:
        return logger.finish(
            event="tool",
            tool="embed",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": type(exc).__name__, "role": role},
        )
    finally:
        _INFER_LOCK.release()


def generate(
    role: str,
    prompt: str | None = None,
    messages: list[dict[str, str]] | None = None,
    agent_name: str | None = None,
    *,
    quick: bool = False,
    fresh_context: bool = False,
    stop_event: threading.Event | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    run_id, agent = _ctx()
    if agent_name:
        agent = agent_name
    if _LLM is None or _LOADED_ROLE != role:
        return logger.finish(
            event="tool",
            tool="generate",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "not_loaded", "role": role},
        )
    if not _INFER_LOCK.acquire(blocking=False):
        return logger.finish(
            event="tool",
            tool="generate",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "busy", "role": role},
        )
    isolated = quick or fresh_context
    try:
        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "error": "stopped"}
        if messages is None:
            messages = [{"role": "user", "content": prompt or ""}]
        payload = _fold_system_messages(messages) if _NO_SYSTEM_ROLE and not fresh_context else list(messages)
        if _available_ram() < GENERATE_MIN_AVAILABLE:
            if not quick:
                unloadModel()
            return logger.finish(
                event="tool",
                tool="generate",
                run_id=run_id,
                agent_name=agent,
                result={"ok": False, "error": "ram_dropped", "role": role},
            )
        if isolated:
            _LLM.reset()

        def complete(payload):
            options = {"messages": payload, "temperature": kwargs.get("temperature", 0.2),
                       "max_tokens": kwargs.get("max_tokens", config.GENERATE_MAX_TOKENS)}
            if stop_event is None:
                out = _LLM.create_chat_completion(**options)
                return out["choices"][0]["message"]["content"] or ""
            # The installed llama-cpp chat API does not expose a stopping criterion.
            # Consume its stream here so cancellation can be checked between chunks.
            chunks = _LLM.create_chat_completion(**options, stream=True)
            pieces = []
            try:
                for chunk in chunks:
                    if stop_event.is_set():
                        break
                    if chunk["choices"]:
                        pieces.append(chunk["choices"][0].get("delta", {}).get("content") or "")
            finally:
                chunks.close()
            return "".join(pieces)

        try:
            text = complete(payload)
        except Exception as exc:
            if "system role not supported" not in str(exc).lower():
                raise
            if not fresh_context:
                globals()["_NO_SYSTEM_ROLE"] = True
            if isolated:
                _LLM.reset()
            payload = _fold_system_messages(messages)
            text = complete(payload)
        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "error": "stopped"}
        return logger.finish(
            event="tool",
            tool="generate",
            run_id=run_id,
            agent_name=agent,
            result={"ok": True, "role": role, "text": text},
            summary=f"role={role}",
        )
    except Exception as exc:
        return logger.finish(
            event="tool",
            tool="generate",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": type(exc).__name__, "role": role},
        )
    finally:
        try:
            if isolated and _LLM is not None:
                _LLM.reset()
        finally:
            _INFER_LOCK.release()


def has_warm_model() -> bool:
    return bool(_LLM is not None and _LOADED_ROLE and not _INFER_LOCK.locked())


def loaded_model_name() -> str:
    return _LOADED_PATH.name if _LOADED_PATH is not None else ""


def generate_quick(prompt: str) -> dict[str, Any]:
    """Answer one short, independent prompt without changing the loaded model."""
    role = _LOADED_ROLE
    if not role or not has_warm_model():
        return {"ok": False, "error": "not_loaded"}
    messages = [
        {"role": "system", "content": "Answer the user briefly. You have no tools or conversation history."},
        {"role": "user", "content": prompt},
    ]
    limit = 192
    if sum(_estimate_tokens(item["content"]) for item in messages) + limit + 96 > (_LOADED_N_CTX or 0):
        return {"ok": False, "error": "quick_prompt_too_long"}
    return generate(role, messages=messages, agent_name="quick_reply", max_tokens=limit, quick=True)


def _completion_model(requested: str, n_ctx: int) -> dict[str, Any]:
    """Select an installed file, not just its role (a role can have several GGUFs)."""
    key = requested.casefold()
    installed = []
    for role, spec in (load_manifest().get("roles") or {}).items():
        for item in _candidates(role, spec):
            path = item["path"]
            names = (role, item["filename"], Path(item["filename"]).stem, item["repo_id"])
            if key and not any(key == name.casefold() for name in names):
                continue
            try:
                if path.is_file():
                    installed.append((path.stat().st_size, item))
            except OSError:
                continue
    installed.sort(key=lambda row: (row[0], _can_reuse(row[1]["path"], n_ctx)), reverse=True)

    ram_blocked = False
    error = "unknown_model" if key else "ram"
    for size, item in installed:
        path = item["path"]
        if not size or (item["bytes"] and item["bytes"] != size):
            error = "size_mismatch"
            continue
        if _can_reuse(path, n_ctx):
            return {**item, "ok": True}
        try:
            if not _ram_ok(path):
                if path == _LOADED_PATH:
                    # The resident file was selected but needs a bigger context.
                    return {"ok": False, "error": "ram"}
                ram_blocked = True
                continue
            digest = _sha256(path) if config.VERIFY_MODEL_HASH else item["sha256"]
        except OSError:
            continue
        if item["sha256"] and digest != item["sha256"]:
            error = "hash_mismatch"
            continue
        if not item["bytes"] or config.VERIFY_MODEL_HASH:
            _pin_file(item["role"], item["filename"], digest, size)
        return {**item, "ok": True}
    return {"ok": False, "error": "ram" if ram_blocked else error}


def responder_candidate() -> dict[str, Any] | None:
    """Smallest installed model by parameters, preferring general-purpose ties."""
    ready = []
    for role, spec in (load_manifest().get("roles") or {}).items():
        general = bool({"respond", "language", "plan"}.intersection(spec.get("use") or []))
        for item in _candidates(role, spec):
            path = item["path"]
            try:
                size = path.stat().st_size
                if path.is_file() and size and (not item["bytes"] or item["bytes"] == size):
                    ready.append({**item, "bytes": size, "general": general})
            except OSError:
                continue
    return min(ready, key=lambda row: (row["parameters_b"], not row["general"], row["bytes"]), default=None)


def fits_cold(path: Path) -> bool:
    try:
        return _ram_ok(path)
    except OSError:
        return False


def generate_open(
    messages: list[dict[str, str]],
    *,
    model: str = "",
    shared_model: bool = False,
    temperature: float = 0.4,
    max_tokens: int = 16384,
    agent_name: str = "completions",
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """One-shot chat completion; only an explicit opt-in retains the GGUF."""
    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "error": "stopped"}
    try:
        requested = int(max_tokens)
    except (TypeError, ValueError):
        requested = 16384
    if requested < 1:
        requested = 16384
    prompt_tokens = sum(_estimate_tokens(str(item.get("content") or "")) for item in messages) + 32
    n_ctx = _snap_ctx(prompt_tokens + requested + 64)
    selected = _completion_model(model.strip(), n_ctx)
    if not selected.get("ok") and selected.get("error") == "ram" and _LLM is not None:
        # A requested model (or larger context) may fit after releasing the old one.
        unloadModel()
        selected = _completion_model(model.strip(), n_ctx)
    if not selected.get("ok"):
        return selected
    loaded = _load_resolved_model(selected["role"], selected, n_ctx, reuse_any_role=True)
    if not loaded.get("ok"):
        return loaded
    role = loaded["role"]
    ctx = int(loaded.get("n_ctx") or n_ctx)
    room = max(1, ctx - prompt_tokens - 64)
    limit = min(requested, room)
    try:
        temp = float(temperature)
    except (TypeError, ValueError):
        temp = 0.4
    temp = max(0.0, min(temp, 2.0))
    try:
        return generate(
            role,
            messages=messages,
            agent_name=agent_name,
            temperature=temp,
            max_tokens=limit,
            fresh_context=True,
            **({"stop_event": stop_event} if stop_event is not None else {}),
        )
    finally:
        if shared_model is not True and _LLM is not None:
            unloadModel()


def _fold_system_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    systems: list[str] = []
    rest: list[dict[str, str]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").lower()
        content = str(msg.get("content") or "")
        if role == "system":
            if content.strip():
                systems.append(content)
            continue
        rest.append({"role": role if role in {"user", "assistant"} else "user", "content": content})
    if not systems:
        return rest or messages
    prefix = "\n\n".join(systems)
    for i, msg in enumerate(rest):
        if msg.get("role") == "user":
            rest[i] = {"role": "user", "content": prefix + "\n\n" + msg.get("content", "")}
            return rest
    return [{"role": "user", "content": prefix}] + rest


def checkAndUpdateModels(used_root: str | None = None) -> dict[str, Any]:
    run_id, agent = _ctx()
    if not config.ALLOW_HF_DOWNLOAD:
        return logger.finish(
            event="factory",
            tool="checkAndUpdateModels",
            run_id=run_id,
            agent_name=agent,
            result={"ok": True, "skipped": True, "reason": "download_disabled"},
        )
    try:
        from huggingface_hub import HfApi, hf_hub_download
    except ImportError:
        return logger.finish(
            event="factory",
            tool="checkAndUpdateModels",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "huggingface_hub_missing"},
        )
    dest_root = _root_dir(used_root)
    if dest_root is None:
        return logger.finish(
            event="factory",
            tool="checkAndUpdateModels",
            run_id=run_id,
            agent_name=agent,
            result={"ok": False, "error": "no_dest_root"},
        )
    manifest = load_manifest()
    api = HfApi(token=config.HF_TOKEN)
    updated = []
    failed = []
    for role, spec in manifest.get("roles", {}).items():
        slot = spec.get("primary" if used_root == "usb" else "backup") or {}
        if parameter_billions(slot) <= 3:
            continue
        try:
            info = api.model_info(slot["repo_id"], revision=None, token=config.HF_TOKEN)
            latest = getattr(info, "sha", None) or "main"
            if latest == slot.get("revision"):
                continue
            path = hf_hub_download(
                repo_id=slot["repo_id"],
                filename=slot["filename"],
                revision=latest,
                local_dir=str(dest_root),
                token=config.HF_TOKEN,
            )
            slot["revision"] = latest
            slot["sha256"] = _sha256(Path(path))
            updated.append(role)
        except Exception:
            failed.append(role)
    save_manifest(manifest)
    ok = not failed
    return logger.finish(
        event="factory",
        tool="checkAndUpdateModels",
        run_id=run_id,
        agent_name=agent,
        result={"ok": ok, "updated": updated, "failed": failed, "root": used_root},
    )


def expected_filename(role: str) -> str:
    spec = load_manifest()["roles"].get(role) or {}
    return (spec.get("primary") or {}).get("filename") or role


def usb_present() -> bool:
    return bool(config.MODELS_DIR and config.MODELS_DIR.is_dir())


def _candidates(role: str, spec: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    primary = spec.get("primary") or {}
    backup = spec.get("backup") or {}
    if config.MODELS_DIR and config.MODELS_DIR.is_dir():
        if primary.get("filename"):
            out.append(_candidate(role, "usb", primary, config.MODELS_DIR / primary["filename"]))
        if backup.get("filename") and backup.get("filename") != primary.get("filename"):
            out.append(_candidate(role, "usb", backup, config.MODELS_DIR / backup["filename"]))
    if config.BACKUP_MODELS_DIR and config.BACKUP_MODELS_DIR.is_dir():
        if backup.get("filename"):
            out.append(_candidate(role, "backup", backup, config.BACKUP_MODELS_DIR / backup["filename"]))
        if primary.get("filename"):
            out.append(_candidate(role, "backup", primary, config.BACKUP_MODELS_DIR / primary["filename"]))
    return [row for row in out if row["parameters_b"] > _MIN_WORKER_B.get()]


def _candidate(role: str, root: str, slot: dict[str, Any], path: Path) -> dict[str, Any]:
    return {
        "role": role,
        "root": root,
        "repo_id": slot.get("repo_id") or "",
        "filename": slot.get("filename") or "",
        "revision": slot.get("revision") or "main",
        "sha256": slot.get("sha256") or "",
        "bytes": slot.get("bytes") or 0,
        "parameters_b": parameter_billions(slot),
        "path": path,
    }


def _download_backup(role: str, spec: dict[str, Any]) -> dict[str, Any]:
    slot = spec.get("backup") or {}
    if parameter_billions(slot) <= _MIN_WORKER_B.get():
        return {"ok": False, "error": "not_found", "role": role}
    if not config.BACKUP_MODELS_DIR:
        return {"ok": False, "error": "no_backup_dir", "role": role}
    size = int(slot.get("bytes") or 0)
    if size and not _fits_bytes(size):
        return {"ok": False, "error": "ram", "role": role}
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        return {"ok": False, "error": "huggingface_hub_missing", "role": role}
    config.BACKUP_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        path = hf_hub_download(
            repo_id=slot["repo_id"],
            filename=slot["filename"],
            revision=slot.get("revision") or "main",
            local_dir=str(config.BACKUP_MODELS_DIR),
            token=config.HF_TOKEN,
        )
        local = Path(path)
        actual = local.stat().st_size
        if not actual or (size and size != actual):
            return {"ok": False, "error": "size_mismatch", "role": role}
        if not _fits_bytes(actual):
            return {"ok": False, "error": "ram", "role": role}
        digest = _sha256(local)
        if slot.get("sha256") and digest != slot["sha256"]:
            return {"ok": False, "error": "hash_mismatch", "role": role}
        _pin_file(role, slot["filename"], digest, actual)
        return {
            "ok": True,
            "role": role,
            "root": "hf_to_backup",
            "repo_id": slot["repo_id"],
            "filename": slot["filename"],
            "revision": slot.get("revision") or "main",
            "sha256": digest,
            "parameters_b": parameter_billions(slot),
            "path": str(path),
        }
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "role": role}


def _pin_file(role: str, filename: str, digest: str, size: int) -> None:
    """First good copy of a file records its pin; later loads check the pin instead of trusting the name."""
    try:
        data = load_manifest()
        spec = data.get("roles", {}).get(role) or {}
        changed = False
        for key in ("primary", "backup"):
            slot = spec.get(key) or {}
            if slot.get("filename") != filename:
                continue
            if digest and not slot.get("sha256"):
                slot["sha256"] = digest
                changed = True
            if size and not slot.get("bytes"):
                slot["bytes"] = size
                changed = True
        if changed:
            save_manifest(data)
    except Exception:
        return


def _ram_ok(path: Path) -> bool:
    return _fits_bytes(path.stat().st_size)


def _fits_bytes(size: int) -> bool:
    need = int(size * 1.2) + RESERVE_BYTES
    # Spec is approximate; mmap does not copy the file, and Windows available RAM jitters.
    return _available_ram() + 256 * 1024 * 1024 >= need


def _available_ram() -> int:
    if psutil is None:
        return RESERVE_BYTES * 4
    return int(psutil.virtual_memory().available)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _root_dir(tag: str | None) -> Path | None:
    if tag == "usb":
        return config.MODELS_DIR
    if tag in {"backup", "hf_to_backup", None}:
        return config.BACKUP_MODELS_DIR
    return config.BACKUP_MODELS_DIR


def _ctx() -> tuple[str | None, str | None]:
    import store

    for run in list(store._RUNS.values()):  # noqa: SLF001
        if run.router_agent:
            return run.run_id, run.router_agent
        if run.agents:
            name = next(iter(run.agents))
            return run.run_id, name
    return None, "script"
