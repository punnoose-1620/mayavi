"""Host wrapper for Baidu Unlimited-OCR. Load from models/UnlimitedOcr, then unload.

unlimitedOcr(image) returns a list of text rows. The GGUF is not loaded at the same time.
Does not download weights. Hugging Face fetch is manual.
"""

from __future__ import annotations

import gc
import json
import threading
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import config

_LOCK = threading.Lock()
_model: Any = None
_tokenizer: Any = None
_PROMPT = "<image>document parsing."


def weights_dir() -> Path | None:
    if config.OCR_DIR is not None:
        candidates = [config.OCR_DIR]
    else:
        candidates = [
            root / "UnlimitedOcr"
            for root in (config.MODELS_DIR, config.BACKUP_MODELS_DIR, config.REPO_ROOT / "models")
            if root is not None
        ]
    return next((path for path in dict.fromkeys(candidates) if _has_weights(path)), None)


def ready() -> bool:
    return weights_dir() is not None


def unlimitedOcr(image: Any) -> list[str]:
    """OCR a prepared receipt. `image` is a path, PIL image, or PNG/JPEG bytes."""
    path = _as_path(image)
    try:
        text = _infer(path)
    finally:
        if isinstance(image, (bytes, bytearray)) and path is not None:
            try:
                path.unlink(missing_ok=True)
                path.parent.rmdir()
            except OSError:
                pass
    return _as_lines(text)


def unload() -> None:
    global _model, _tokenizer
    with _LOCK:
        _model = None
        _tokenizer = None
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        return


def _has_weights(path: Path) -> bool:
    try:
        for name in (
            "config.json", "tokenizer.json", "tokenizer_config.json",
            "modeling_unlimitedocr.py", "modeling_deepseekv2.py",
            "configuration_deepseek_v2.py", "deepencoder.py", "conversation.py",
        ):
            asset = path / name
            if not asset.is_file() or asset.stat().st_size == 0:
                return False
        single = path / "model.safetensors"
        if single.exists():
            return _complete_safetensors(single)
        index = json.loads((path / "model.safetensors.index.json").read_text(encoding="utf-8"))
        shards = set(index["weight_map"].values())
        return bool(shards) and all(
            name == Path(name).name and name.endswith(".safetensors")
            and _complete_safetensors(path / name) for name in shards
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        return False


def _complete_safetensors(path: Path) -> bool:
    meta = path.stat()
    return _checkpoint_length_ok(path, meta.st_size, meta.st_mtime_ns)


@lru_cache(maxsize=32)
def _checkpoint_length_ok(path: Path, size: int, modified: int) -> bool:
    """Reject partial downloads without reading or hashing the tensor data."""
    with path.open("rb") as stream:
        header_bytes = int.from_bytes(stream.read(8), "little")
        if not 0 < header_bytes <= min(size - 8, 100_000_000):
            return False
        header = json.loads(stream.read(header_bytes))
    end = max((value["data_offsets"][1] for name, value in header.items() if name != "__metadata__"), default=0)
    return end > 0 and size == 8 + header_bytes + end


def _as_path(image: Any) -> Path:
    if isinstance(image, Path):
        return image
    if isinstance(image, str) and image.strip():
        return Path(image)
    if isinstance(image, (bytes, bytearray)):
        import bill_image

        return bill_image.prepare(bytes(image))
    save = getattr(image, "save", None)
    if callable(save):
        folder = Path(__import__("tempfile").mkdtemp(prefix="mayavi-ocr-"))
        dest = folder / "receipt.png"
        save(dest)
        return dest
    raise ValueError("unsupported_image")


def _infer(path: Path) -> str:
    import torch
    from transformers import AutoModel, AutoTokenizer

    root = weights_dir()
    if root is None:
        raise RuntimeError("ocr_weights_missing")
    if not torch.cuda.is_available():
        raise RuntimeError("ocr_runtime_unavailable")
    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    with _LOCK:
        global _model, _tokenizer
        if _tokenizer is None:
            _tokenizer = AutoTokenizer.from_pretrained(
                str(root),
                trust_remote_code=True,
                local_files_only=True,
            )
        if _model is None:
            kwargs: dict[str, Any] = {
                "trust_remote_code": True,
                "local_files_only": True,
                "torch_dtype": dtype,
            }
            _model = AutoModel.from_pretrained(str(root), use_safetensors=True, **kwargs).eval().cuda()
        model = _model
        tokenizer = _tokenizer
    infer = getattr(model, "infer", None)
    if not callable(infer):
        raise RuntimeError("ocr_infer_missing")
    with TemporaryDirectory(prefix="ocr-", dir=path.parent) as output_path:
        with torch.no_grad():
            raw = infer(
                tokenizer,
                prompt=_PROMPT,
                image_file=str(path),
                output_path=output_path,
                base_size=1024,
                image_size=640,
                crop_mode=True,
                max_length=4096,
                no_repeat_ngram_size=35,
                ngram_window=128,
                save_results=False,
                eval_mode=True,
            )
        return _result_text(raw) or _read_sidecar(Path(output_path))


def _result_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (tuple, list)) and raw:
        return _result_text(raw[0])
    if isinstance(raw, dict):
        for key in ("text", "result", "output", "ocr"):
            if raw.get(key):
                return str(raw[key])
    return str(raw)


def _read_sidecar(folder: Path) -> str:
    if not folder.is_dir():
        return ""
    chunks: list[str] = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".txt", ".md", ".json"}:
            continue
        try:
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return "\n".join(chunks)


def _as_lines(text: str) -> list[str]:
    return [line.strip() for line in str(text or "").replace("\r\n", "\n").split("\n") if line.strip()]
