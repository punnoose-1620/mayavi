"""Inference for the tool-free responder, separate from the factory model slot."""

from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import models

CONTEXT = 4096
MAX_TOKENS = 192
_MIB = 1024**2
_DEVICE = re.compile(r"^\s*(Vulkan\d+):\s*(.*?)\s+\(([\d.,]+)\s*MiB,\s*([\d.,]+)\s*MiB free\)", re.I | re.M)
_HTTP = build_opener(ProxyHandler({}))


def radeon_device(devices: str, properties: str, model_bytes: int) -> str | None:
    """Choose only a visible discrete Radeon with enough free dedicated memory."""
    discrete = []
    for section in re.split(r"^\s*GPU\d+:\s*$", properties, flags=re.M):
        if not re.search(r"vendorID\s*=\s*0x1002\b", section, re.I):
            continue
        if "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU" not in section:
            continue
        match = re.search(r"deviceName\s*=\s*(.+)", section)
        if match and "radeon" in match[1].casefold():
            discrete.append(match[1].strip().casefold())
    need = model_bytes * 1.2 + 512 * _MIB
    ready = []
    for device, name, total, free in _DEVICE.findall(devices):
        normalized = name.casefold()
        if not any(normalized == n or normalized.startswith(n + " (") or n.startswith(normalized + " (") for n in discrete):
            continue
        # Capacity and live budget can differ considerably on a desktop GPU.
        available = min(float(total.replace(",", "")), float(free.replace(",", ""))) * _MIB
        if available >= need:
            ready.append((available, device))
    return max(ready, default=(0, None))[1]


def _probe_vulkan(binary: str, model_bytes: int) -> str | None:
    info = shutil.which("vulkaninfo")
    if not info:
        return None
    try:
        opts = {"capture_output": True, "encoding": "utf-8", "errors": "replace", "timeout": 12, "check": True}
        props = subprocess.run([info, "--summary"], **opts).stdout
        detected = subprocess.run([binary, "--list-devices"], **opts)
        return radeon_device(detected.stdout + "\n" + detected.stderr, props, model_bytes)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class VulkanResponder:
    name = "vulkan"

    def __init__(self, binary: str, device: str, path: Path):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.key = secrets.token_urlsafe(24)
        self.process = subprocess.Popen(
            [
                binary, "--model", str(path), "--device", device, "--n-gpu-layers", "999",
                "--split-mode", "none", "--ctx-size", str(CONTEXT), "--parallel", "1",
                "--host", "127.0.0.1", "--port", str(port), "--api-key", self.key, "--no-webui",
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and self.alive():
                try:
                    with self._request("/health", timeout=1) as response:
                        status = json.load(response)
                        if isinstance(status, dict) and status.get("status") == "ok" and self.alive():
                            return
                except (URLError, OSError, ValueError):
                    pass
                time.sleep(0.25)
            raise RuntimeError("vulkan_start_failed")
        except BaseException:
            self.close()
            raise

    def _request(self, path: str, data: dict | None = None, *, timeout: float):
        return _HTTP.open(Request(
            self.base + path, data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"},
        ), timeout=timeout)

    def alive(self) -> bool:
        return self.process.poll() is None

    def close(self) -> None:
        if self.alive():
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def chunks(self, messages: list[dict[str, str]]):
        data = {
            "messages": messages, "stream": True, "max_tokens": MAX_TOKENS,
            "temperature": 0, "cache_prompt": False, "response_format": {"type": "json_object"},
        }
        with self._request("/v1/chat/completions", data, timeout=90) as response:
            for line in response:
                if not line.startswith(b"data: "):
                    continue
                payload = line[6:].strip()
                if payload == b"[DONE]":
                    break
                row = json.loads(payload)
                if row.get("error"):
                    raise RuntimeError("vulkan_generation_failed")
                choices = row.get("choices") or []
                if choices:
                    yield choices[0].get("delta", {}).get("content") or ""


class CPUResponder:
    name = "cpu"

    def __init__(self, path: Path):
        from llama_cpp import Llama

        # Short prefills benefit from the same few physical cores on laptops;
        # don't let batch prefill oversubscribe every logical CPU.
        threads = max(1, min(6, (os.cpu_count() or 2) // 2))
        self.model = Llama(
            model_path=str(path), n_ctx=CONTEXT, n_gpu_layers=0,
            n_threads=threads, n_threads_batch=threads, use_mmap=True, verbose=False,
        )

    def alive(self) -> bool:
        return self.model is not None

    def close(self) -> None:
        model, self.model = self.model, None
        if model is not None:
            model.close()

    def chunks(self, messages: list[dict[str, str]]):
        self.model.reset()
        try:
            for chunk in self.model.create_chat_completion(
                messages=messages, temperature=0, max_tokens=MAX_TOKENS, stream=True,
                response_format={"type": "json_object"},
            ):
                yield chunk["choices"][0]["delta"].get("content") or ""
        finally:
            self.model.reset()


class ResidentResponder:
    """One tool-free model, lazily started and reclaimable under RAM pressure."""

    def __init__(self, *, cpu_only: bool = False):
        self.cpu_only = cpu_only
        self._lock = threading.RLock()
        self._path: Path | None = None
        self._backend: CPUResponder | VulkanResponder | None = None
        self._retry_vulkan_after = 0.0

    @property
    def backend(self) -> str:
        backend = self._backend
        return backend.name if backend is not None and backend.alive() else ""

    def release(self, *, cpu_only: bool = False) -> None:
        with self._lock:
            backend = self._backend
            if backend is None or (cpu_only and backend.name != "cpu"):
                return
            self._backend, self._path = None, None
            backend.close()

    def _load(self, candidate: dict[str, Any], *, use_vulkan: bool = True):
        path = candidate["path"]
        warm = self._backend if self.backend and self._path == path else None
        if warm and warm.name == "vulkan" and use_vulkan:
            return warm
        if not warm or warm.name != "cpu":
            self.release()
        if not warm and models.config.VERIFY_MODEL_HASH and candidate.get("sha256") and models._sha256(path) != candidate["sha256"]:
            raise RuntimeError("responder_hash_mismatch")
        binary = os.environ.get("MAYAVI_VULKAN_SERVER", "").strip()
        if use_vulkan and binary and not self.cpu_only and time.monotonic() >= self._retry_vulkan_after:
            if models._available_ram() >= models.RESERVE_BYTES:
                device = _probe_vulkan(binary, candidate["bytes"])
                if device:
                    self.release()
                    warm = None
                    try:
                        self._backend = VulkanResponder(binary, device, path)
                        self._path = path
                        return self._backend
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
            self._retry_vulkan_after = time.monotonic() + 120
        if warm and warm.name == "cpu" and models._available_ram() >= models.GENERATE_MIN_AVAILABLE:
            return warm
        self.release()
        if not models.fits_cold(path):
            raise RuntimeError("responder_low_ram")
        self._backend = CPUResponder(path)
        self._path = path
        return self._backend

    def complete(self, candidate: dict[str, Any], messages: list[dict[str, str]]) -> tuple[str, str, float | None]:
        with self._lock:
            started = time.monotonic()
            backend = self._load(candidate)
            try:
                return self._collect(backend, messages, started)
            except Exception:
                if backend.name != "vulkan":
                    self.release()
                    raise
                self._retry_vulkan_after = time.monotonic() + 120
                try:
                    return self._collect(self._load(candidate, use_vulkan=False), messages, started)
                except Exception:
                    self.release()
                    raise

    @staticmethod
    def _collect(backend, messages, started):
        first = None
        parts = []
        for text in backend.chunks(messages):
            if text:
                if first is None:
                    first = time.monotonic() - started
                parts.append(text)
        return "".join(parts), backend.name, first


RESIDENT = ResidentResponder()
atexit.register(RESIDENT.release)
