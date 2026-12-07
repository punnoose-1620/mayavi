"""Internet and Atlas flags for the host process. Agents never import this file.

Flags live in memory and runtime/state/health.json. They are not written to .env.
A 6-hour worker probes both; a down mongo flag allows one reconnect on the next task.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

import config

PROBE_SECONDS = 6 * 60 * 60
_OFFLINE = "offline"
_LOCK = threading.Lock()
_state: dict[str, Any] = {
    "net": False,
    "mongo": False,
    "net_reason": "",
    "mongo_reason": "",
    "checked": "",
}
_serving = False
_mongo_retry = False
_net_retry = False
_worker_started = False


def serving() -> bool:
    return _serving


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return {
            "ok": True,
            "net": bool(_state["net"]),
            "mongo": bool(_state["mongo"]),
            "net_reason": str(_state.get("net_reason") or ""),
            "mongo_reason": str(_state.get("mongo_reason") or ""),
            "checked": str(_state.get("checked") or ""),
        }


def net_up() -> bool:
    return bool(_state["net"])


def mongo_up() -> bool:
    return bool(_state["mongo"])


def set_net(ok: bool, reason: str = "") -> None:
    with _LOCK:
        _state["net"] = bool(ok)
        _state["net_reason"] = "" if ok else str(reason or _OFFLINE)
        _state["checked"] = _now()
        if not ok:
            global _net_retry
            _net_retry = True
    _save()


def set_mongo(ok: bool, reason: str = "") -> None:
    with _LOCK:
        _state["mongo"] = bool(ok)
        _state["mongo_reason"] = "" if ok else str(reason or "unavailable")
        _state["checked"] = _now()
        if not ok:
            global _mongo_retry
            _mongo_retry = True
    _save()


def consume_mongo_retry() -> bool:
    """True once after mongo goes down (or a probe), so the next task may reconnect."""
    global _mongo_retry
    with _LOCK:
        if _state["mongo"]:
            return False
        if not _mongo_retry:
            return False
        _mongo_retry = False
        return True


def consume_net_retry() -> bool:
    global _net_retry
    with _LOCK:
        if _state["net"]:
            return False
        if not _net_retry:
            return False
        _net_retry = False
        return True


def require_net() -> bool:
    """Gate WAN tools. Tests (not serving) stay open. A down flag gets one live probe."""
    if not _serving:
        return True
    if net_up():
        return True
    if not consume_net_retry():
        return False
    ok = _probe_net()
    set_net(ok, "" if ok else _OFFLINE)
    return ok


def mark_net_ok() -> None:
    if _serving:
        set_net(True)


def mark_net_down() -> None:
    if _serving:
        set_net(False, _OFFLINE)


def start(probe_now: bool = True) -> dict[str, Any]:
    """Call from serve(). Turns on live gates and the 6-hour worker."""
    global _serving, _mongo_retry, _net_retry
    _serving = True
    _mongo_retry = True
    _net_retry = True
    flags = probe() if probe_now else snapshot()
    _start_worker()
    return flags


def reset() -> None:
    """Tests. Does not touch the 6-hour thread."""
    global _serving, _mongo_retry, _net_retry
    with _LOCK:
        _serving = False
        _mongo_retry = False
        _net_retry = False
        _state["net"] = False
        _state["mongo"] = False
        _state["net_reason"] = ""
        _state["mongo_reason"] = ""
        _state["checked"] = ""


def probe() -> dict[str, Any]:
    """Ping the internet and Atlas. Flush the offline queue when mongo is back."""
    net = _probe_net()
    set_net(net, "" if net else _OFFLINE)
    mongo_ok, mongo_reason = _probe_mongo()
    set_mongo(mongo_ok, mongo_reason)
    global _mongo_retry, _net_retry
    with _LOCK:
        _mongo_retry = not mongo_ok
        _net_retry = not net
    if mongo_ok:
        try:
            import persist

            persist.flush_queue()
        except Exception:
            pass
    return snapshot()


def _probe_net() -> bool:
    try:
        import search

        return bool(search.net_ok())
    except Exception:
        return False


def _probe_mongo() -> tuple[bool, str]:
    try:
        import persist

        if persist.ping():
            return True, ""
        result = persist.connect()
        if result.get("ok"):
            return True, ""
        return False, str(result.get("error") or "unavailable")
    except Exception as exc:
        return False, type(exc).__name__


def _start_worker() -> None:
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    thread = threading.Thread(target=_loop, name="mayavi-health", daemon=True)
    thread.start()


def _loop() -> None:
    while True:
        if not threading.Event().wait(PROBE_SECONDS):
            try:
                probe()
            except Exception:
                continue


def _path():
    return config.DATA_DIR / "health.json"


def _save() -> None:
    blob = snapshot()
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(blob, indent=2), encoding="utf-8")
    except OSError:
        return


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
