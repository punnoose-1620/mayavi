"""Physical identity of this Mayavi host. Not an env var.

`current()` is a stable hash of machine-id + hostname + OS + logged-in user.
The current IPv4 is stored on expense rows as `server.ip` but is not part of
the id, so a DHCP change does not split the collection.
"""

from __future__ import annotations

import getpass
import hashlib
import platform
import socket
from pathlib import Path
from typing import Any

_cached: str | None = None


def current() -> str:
    global _cached
    if _cached is None:
        _cached = _hash(_identity_parts())
    return _cached


def detail() -> dict[str, str]:
    parts = _identity_parts()
    return {
        "hostname": parts["hostname"],
        "os": parts["os"],
        "user": parts["user"],
        "ip": _primary_ip(),
        "machine": parts["machine"],
    }


def snapshot() -> dict[str, Any]:
    return {"id": current(), **detail()}


def reset() -> None:
    global _cached
    _cached = None


def _identity_parts() -> dict[str, str]:
    system = platform.system() or "unknown"
    release = platform.release() or ""
    return {
        "machine": _machine_id(),
        "hostname": platform.node() or "unknown",
        "os": f"{system}-{release}".strip("-"),
        "user": getpass.getuser() or "unknown",
    }


def _hash(parts: dict[str, str]) -> str:
    blob = "|".join((parts["machine"], parts["hostname"], parts["os"], parts["user"]))
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:24]


def _machine_id() -> str:
    for path in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    guid = _windows_guid()
    if guid:
        return guid
    return ""


def _windows_guid() -> str:
    if platform.system() != "Windows":
        return ""
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography")
        try:
            value, _kind = winreg.QueryValueEx(key, "MachineGuid")
        finally:
            winreg.CloseKey(key)
        return str(value or "").strip()
    except OSError:
        return ""


def _primary_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("1.1.1.1", 80))
            ip = sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return ""
    if not ip or ip.startswith("127."):
        return ""
    return str(ip)
