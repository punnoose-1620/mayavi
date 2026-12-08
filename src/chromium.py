"""One headless Chromium for the host process. Agents never import this file.

Planner browse_url and DuckDuckGo HTML fallback share this instance.
A missing Playwright wheel is chromium_unavailable; the GGUF stays loaded.
"""

from __future__ import annotations

import threading
from typing import Any
from urllib.parse import urljoin, urlparse

_LOCK = threading.Lock()
_playwright = None
_browser = None
_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_TIMEOUT_MS = 20_000


def available() -> bool:
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        return False
    return True


def fetch(url: str, *, timeout_ms: int = _TIMEOUT_MS) -> dict[str, Any]:
    """Open url in a new tab on the resident browser. Close the tab, keep Chromium."""
    target = str(url or "").strip()
    if not target:
        return {"ok": False, "error": "empty_url"}
    with _LOCK:
        err = _ensure()
        if err:
            return {"ok": False, "error": err}
        page = None
        try:
            page = _browser.new_page(user_agent=_UA)
            resp = page.goto(target, wait_until="domcontentloaded", timeout=timeout_ms)
            final = str(page.url or target)
            status = int(getattr(resp, "status", 200) or 200) if resp is not None else 200
            if status in {403, 404, 410}:
                return {"ok": False, "url": final, "error": f"http_{status}"}
            if status == 429:
                return {"ok": False, "url": final, "error": "timeout"}
            title = str(page.title() or "")
            html = page.content() or ""
            try:
                text = str(page.inner_text("body") or "")
            except Exception:
                text = html
            raw_links = page.eval_on_selector_all(
                "a[href]",
                "els => els.slice(0, 40).map(a => ({href: a.href, text: (a.innerText || '').trim().slice(0, 80)}))",
            )
            links = _clean_links(final, raw_links)
            return {
                "ok": True,
                "url": final,
                "title": title[:200],
                "text": text,
                "html": html,
                "links": links,
            }
        except Exception as exc:
            lowered = str(exc).lower()
            if "executable doesn't exist" in lowered or "playwright install" in lowered:
                _drop()
                return {"ok": False, "error": "chromium_unavailable"}
            name = type(exc).__name__
            if "timeout" in name.lower() or "timeout" in lowered:
                return {"ok": False, "error": "timeout"}
            return {"ok": False, "error": name}
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass


def close() -> None:
    with _LOCK:
        _drop()


def _ensure() -> str | None:
    global _playwright, _browser
    if _browser is not None:
        return None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "chromium_unavailable"
    try:
        _playwright = sync_playwright().start()
        _browser = _playwright.chromium.launch(headless=True)
    except Exception as exc:
        _drop()
        lowered = str(exc).lower()
        if "executable doesn't exist" in lowered or "playwright install" in lowered:
            return "chromium_unavailable"
        return type(exc).__name__
    return None


def _drop() -> None:
    global _playwright, _browser
    browser = _browser
    playwright = _playwright
    _browser = None
    _playwright = None
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    if playwright is not None:
        try:
            playwright.stop()
        except Exception:
            pass


def _clean_links(base: str, raw: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    rows = raw if isinstance(raw, list) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        href = str(row.get("href") or "").strip()
        if not href:
            continue
        joined = urljoin(base, href)
        parsed = urlparse(joined)
        if parsed.scheme not in {"http", "https"}:
            continue
        if joined in seen:
            continue
        seen.add(joined)
        out.append({"url": joined, "text": str(row.get("text") or "")[:80]})
        if len(out) >= 20:
            break
    return out
