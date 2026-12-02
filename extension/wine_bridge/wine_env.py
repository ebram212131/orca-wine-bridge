"""Discover Wine / Proton process environment from /proc/<pid>.

Ported from the original ``linda-wine-bridge`` add-on. The only change is
the socket naming: the Orca port uses ``orca-wine-*.sock`` (override with
``ORCA_WINE_BRIDGE_SOCK``) instead of ``linda-wine-*.sock`` so the two
screen readers never fight over the same socket.
"""

from __future__ import annotations

import os
import shutil
import zlib
from dataclasses import dataclass


@dataclass(frozen=True)
class WineProcessInfo:
    pid: int
    wine_prefix: str
    display: str | None
    wayland_display: str | None
    wine_bin: str
    sock_path: str


def _read_proc_environ(pid: int) -> dict[str, str]:
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return env


def _read_proc_cmdline(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]


def _read_proc_comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def is_wine_process(pid: int, app_name: str = "") -> bool:
    """Return True if pid or app_name looks like a Wine/Proton process."""
    if pid <= 0:
        return False
    lower_app = (app_name or "").lower()
    if lower_app.endswith(".exe") or "wine" in lower_app or "proton" in lower_app:
        return True
    comm = _read_proc_comm(pid).lower()
    if comm.endswith(".exe") or "wine" in comm:
        return True
    cmdline = _read_proc_cmdline(pid)
    if cmdline:
        first = os.path.basename(cmdline[0]).lower()
        if first.endswith(".exe") or "wine" in first or "proton" in first:
            return True
    env = _read_proc_environ(pid)
    return "WINEPREFIX" in env or "WINELOADER" in env


def sock_for_prefix(wine_prefix: str) -> str:
    """Deterministic Linux AF_UNIX .sock path for a given WINEPREFIX."""
    override = os.environ.get("ORCA_WINE_BRIDGE_SOCK")
    if override:
        return override
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir or not os.path.isdir(runtime_dir):
        runtime_dir = f"/tmp/orca-wine-{os.getuid()}"
        os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
    tag = zlib.crc32(os.path.realpath(wine_prefix).encode("utf-8")) & 0xFFFFFFFF
    return os.path.join(runtime_dir, f"orca-wine-{tag:08x}.sock")


def inspect_wine_process(pid: int) -> WineProcessInfo | None:
    """Extract WINEPREFIX, display, and wine loader binary for pid."""
    if pid <= 0:
        return None
    env = _read_proc_environ(pid)
    wine_prefix = env.get("WINEPREFIX") or os.path.expanduser("~/.wine")
    display = env.get("DISPLAY") or os.environ.get("DISPLAY")
    wayland_display = env.get("WAYLAND_DISPLAY") or os.environ.get("WAYLAND_DISPLAY")

    wine_bin = env.get("WINELOADER") or ""
    if not wine_bin or not os.path.exists(wine_bin):
        wine_bin = shutil.which("wine") or "/usr/bin/wine"

    return WineProcessInfo(
        pid=pid,
        wine_prefix=wine_prefix,
        display=display,
        wayland_display=wayland_display,
        wine_bin=wine_bin,
        sock_path=sock_for_prefix(wine_prefix),
    )
