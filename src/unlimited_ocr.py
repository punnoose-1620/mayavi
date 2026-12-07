"""Host wrapper for Baidu Unlimited-OCR. Load from models/UnlimitedOcr, then unload.

unlimitedOcr(image) returns a list of text rows. The GGUF is not loaded at the same time.
Does not download weights. Hugging Face fetch is manual.
"""

from __future__ import annotations

import gc
import threading
from pathlib import Path
from typing import Any

import config

_LOCK = threading.Lock()
_model: Any = None
_tokenizer: Any = None
_PROMPT = "<image>document parsing."


def weights_dir() -> Path:
    candidates: list[Path] = []
    if config.MODELS_DIR is not None:
        candidates.append(Path(config.MODELS_DIR) / "UnlimitedOcr")
    candidates.append(config.REPO_ROOT / "models" / "UnlimitedOcr")
    for path in candidates:
        if _has_weights(path):
            return path
    for path in candidates:
        path.mkdir(parents=True, exist_ok=True)
    return candidates[0]


def ready() -> bool:
    return _has_weights(weights_dir())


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
    if not path.is_dir():
        return False
    if (path / "config.json").is_file():
        return True
    return any(path.glob("*.safetensors")) or any(path.glob("*.bin"))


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
    if not _has_weights(root):
        raise RuntimeError("ocr_weights_missing")
    use_cuda = bool(torch.cuda.is_available())
    if use_cuda and torch.cuda.is_bf16_supported():
        dtype = torch.bfloat16
    elif use_cuda:
        dtype = torch.float16
    else:
        dtype = torch.float32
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
            try:
                loaded = AutoModel.from_pretrained(str(root), use_safetensors=True, **kwargs)
            except Exception:
                loaded = AutoModel.from_pretrained(str(root), **kwargs)
            loaded = loaded.eval()
            if use_cuda:
                loaded = loaded.cuda()
            _model = loaded
        model = _model
        tokenizer = _tokenizer
    infer = getattr(model, "infer", None)
    if not callable(infer):
        raise RuntimeError("ocr_infer_missing")
    out_dir = path.parent / "ocr-out"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with torch.no_grad():
            raw = infer(
                tokenizer,
                prompt=_PROMPT,
                image_file=str(path),
                output_path=str(out_dir),
                base_size=1024,
                image_size=640,
                crop_mode=True,
                max_length=4096,
                no_repeat_ngram_size=35,
                ngram_window=128,
                save_results=False,
            )
    except TypeError:
        with torch.no_grad():
            raw = infer(tokenizer, prompt=_PROMPT, image_file=str(path))
    text = _result_text(raw)
    if not text:
        text = _read_sidecar(out_dir)
    return text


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
