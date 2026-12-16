"""Decode a phone photo, isolate the receipt, and convert it to black-and-white.

The browser only uploads bytes. HEIC/JPEG/WebP conversion happens here.
"""

from __future__ import annotations

import io
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

_HEIF_TRIED = False


def prepare(blob: bytes | Path) -> Path:
    """Write a B&W PNG the OCR model can read. Caller must cleanup()."""
    if not blob:
        raise ValueError("unsupported_image")
    rgb = decode_image(blob)
    page = isolate(rgb)
    folder = Path(tempfile.mkdtemp(prefix="mayavi-ocr-"))
    dest = folder / "receipt.png"
    page.save(dest, "PNG")
    return dest


def cleanup(path: Path | None) -> None:
    if path is None:
        return
    target = Path(path)
    folder = target.parent
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        folder.rmdir()
    except OSError:
        return


def decode_image(blob: bytes | Path) -> Image.Image:
    _register_heif()
    try:
        with Image.open(blob if isinstance(blob, Path) else io.BytesIO(blob)) as image:
            image.load()
            return ImageOps.exif_transpose(image).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError):
        pass
    decoded = _cv_decode(blob)
    if decoded is None:
        raise ValueError("unsupported_image")
    return decoded


def isolate(image: Image.Image) -> Image.Image:
    """Perspective-crop the largest quad when OpenCV is present, then binarize."""
    rgb = image.convert("RGB")
    warped = _warp(rgb)
    return _binarize(warped)


def _register_heif() -> None:
    global _HEIF_TRIED
    if _HEIF_TRIED:
        return
    _HEIF_TRIED = True
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except Exception:
        return


def _cv_decode(blob: bytes | Path) -> Image.Image | None:
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    arr = np.fromfile(blob, dtype=np.uint8) if isinstance(blob, Path) else np.frombuffer(blob, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None:
        return None
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    return Image.fromarray(rgb)


def _warp(image: Image.Image) -> Image.Image:
    try:
        import cv2
        import numpy as np
    except ImportError:
        return image
    arr = np.array(image)
    h, w = arr.shape[:2]
    if h < 32 or w < 32:
        return image
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 50, 150)
    edges = cv2.dilate(edges, None)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    quad = _largest_quad(contours, w * h)
    if quad is None:
        return image
    ordered = _order_quad(quad)
    width = max(int(np.linalg.norm(ordered[1] - ordered[0])), int(np.linalg.norm(ordered[2] - ordered[3])), 32)
    height = max(int(np.linalg.norm(ordered[3] - ordered[0])), int(np.linalg.norm(ordered[2] - ordered[1])), 32)
    if width * height < 0.35 * w * h:
        return image
    dest = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], dtype=np.float32)
    matrix = cv2.getPerspectiveTransform(ordered, dest)
    warped = cv2.warpPerspective(arr, matrix, (width, height))
    return Image.fromarray(warped)


def _largest_quad(contours: Any, area: int):
    import cv2
    import numpy as np

    best = None
    best_area = 0.0
    for contour in contours or []:
        peri = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, 0.02 * peri, True)
        if len(approx) != 4:
            continue
        size = float(cv2.contourArea(approx))
        if size < 0.2 * area or size <= best_area:
            continue
        best = approx.reshape(4, 2).astype(np.float32)
        best_area = size
    return best


def _order_quad(points):
    import numpy as np

    pts = np.array(points, dtype=np.float32)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).reshape(-1)
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]], dtype=np.float32)


def _binarize(image: Image.Image) -> Image.Image:
    try:
        import cv2
        import numpy as np
    except ImportError:
        gray = image.convert("L")
        return gray.point(lambda p: 255 if p > 160 else 0, mode="1").convert("L")
    gray = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 15)
    return Image.fromarray(bw)
