"""Discover Wine / Proton / CrossOver process environment from /proc/<pid>.

Ported from the original ``linda-wine-bridge`` add-on. The only change from
the original naming is the socket: the Orca port uses ``orca-wine-*.sock``
(override with ``ORCA_WINE_BRIDGE_SOCK``) instead of ``linda-wine-*.sock`` so
the two screen readers never fight over the same socket.

Universal launcher support
--------------------------
Wine forks from every common launcher carry the variables that make their
wine binary find its prefix, loader, server, DLL search path, and runtime
libraries — *inside their own install*, not on the system. The focused
window's process already carries those variables, so this module captures
the Wine-relevant subset of that environment and the launcher forwards it to
the supervisor and the deploy commands. That single mechanism covers:

- **Steam / Proton** — ``WINEPREFIX``, ``WINELOADER``, ``WINESERVER``,
  ``WINEDLLPATH``, ``STEAM_COMPAT_*``.
- **Epic Games** (via Heroic / Legendary / a manual Wine prefix) — same
  Wine variables the launcher sets.
- **Heroic Games Launcher** — its downloaded Wine/Proton runners set
  ``WINEPREFIX``/``WINELOADER``/``WINEDLLPATH``; ``HEROIC_*`` tunables are
  forwarded too.
- **Lutris** — its Wine-GE / lutris-fshack runners set the Wine variables;
  ``LUTRIS_*`` is forwarded.
- **Bottles** — bottle dirs are real Wine prefixes; ``BOTTLE``/``BOTTLE_*``
  are forwarded.
- **CrossOver** — bottles live under ``~/.cxoffice/<bottle>/`` and the wine
  binary under ``/opt/cxoffice/bin/wine``; ``CX_BOTTLE``/``CX_ROOT``/``CX_*``
  are detected and forwarded, and the prefix is derived from ``CX_BOTTLE``
  when ``WINEPREFIX`` is absent.

When the focused window's *own* process has lost the Wine variables (some
launchers spawn a helper that strips its env, and some Steam Runtime
wrappers do too), the parent-process tree is walked: each ancestor's
``/proc/<pid>/environ`` is inspected and the first one carrying Wine
variables is merged in, so detection still works.

``LD_PRELOAD`` is deliberately NOT forwarded — it is usually Steam-overlay /
anti-cheat glue that must not attach to our native Linux supervisor; the
wine child does not need it for prefix operation.
"""

from __future__ import annotations

import os
import shutil
import zlib
from dataclasses import dataclass, field


# Environment variables that change how Wine (or a Wine fork) finds its
# prefix, loader, server, DLLs, and runtime libraries. These are forwarded
# from the focused process to the bridge supervisor and the deploy
# (regsvr32/reg) commands so the agent runs inside exactly the same Wine as
# the game. Any variable whose name starts with one of these prefixes is
# forwarded too, so launcher-specific and future tunables are picked up
# automatically.
_ENV_FORWARD_PREFIXES = (
    "WINE", "STEAM", "PROTON", "DXVK", "VKD3D", "GST", "LC_",
    "CX", "BOTTLE", "FLATPAK", "HEROIC", "LUTRIS",
    # Epic Games Launcher (the Windows store app run under Wine), the
    # Legendary CLI that fetches Epic games, and the UMU launcher that
    # Heroic/Lutris now use to provide a Steam-Runtime Proton for non-Steam
    # titles. Forwarding their tunables keeps the bridge universal: any
    # launcher built on top of Wine/Proton is covered as long as it sets the
    # standard Wine variables, which every one of them does.
    "EPIC", "LEGENDARY", "UMU", "GAMEMODE", "MANGOHUD", "GAMESCOPE",
    # itch.io app (runs Windows games through its bundled Wine) and the older
    # PlayOnLinux / GameHub front-ends, which also set WINEPREFIX.
    "ITCH", "POL", "GAMEHUB",
)
_ENV_FORWARD_EXACT = frozenset({
    # Wine core
    "WINEPREFIX", "WINELOADER", "WINESERVER", "WINEDLLPATH", "WINEDEBUG",
    "WINEESYNC", "WINEFSYNC", "WINEARCH", "WINEDLLOVERRIDES",
    "WINE_LARGE_ADDRESS_AWARE", "WINE_CPU_TOPOLOGY",
    # Proton / Steam runtime
    "STEAM_COMPAT_DATA_PATH", "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    "STEAM_COMPAT_APP_ID", "STEAM_COMPAT_CONFIG", "STEAM_COMPAT_LAUNCH_COMMAND",
    "STEAM_COMPAT_MOUNTS", "STEAM_COMPAT_TOOL_PATHS",
    "SteamAppId", "SteamPath", "SteamGameId", "SteamClientLaunch", "SteamEnv",
    "STEAM_RUNTIME", "STEAM_RUNTIME_LIBRARY_PATH",
    # CrossOver
    "CX_BOTTLE", "CX_ROOT", "CX_OFFICE",
    # Bottles / Flatpak identification
    "BOTTLE", "FLATPAK_ID",
    # Linux runtime / display / locale
    "PATH", "LD_LIBRARY_PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
    "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE", "DBUS_SESSION_BUS_ADDRESS",
    "LANG", "LC_ALL", "LC_MESSAGES",
    # Proton/DXVK tunables commonly read by the wine binary
    "DXVK_HUD", "DXVK_CONFIG_FILE", "DXVK_LOG_LEVEL",
    "PROTON_USE_WINED3D", "PROTON_NO_ESYNC", "PROTON_NO_FSYNC",
    "WINE_FULLSCREEN_FSR", "WINE_X11_DRV",
})

# Any of these in a process's environ marks it as a Wine/launcher process,
# even when WINEPREFIX itself is not directly visible (some Steam Runtime
# wrappers and launcher helpers strip it).
_WINE_ENV_MARKERS = (
    "WINEPREFIX", "WINELOADER",
    "STEAM_COMPAT_DATA_PATH", "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    "CX_BOTTLE", "CX_ROOT", "CX_OFFICE",
    "BOTTLE",
    # UMU sets STEAM_COMPAT_* (it mimics Steam's Proton), so it is already
    # caught above; no separate marker needed.
)

# Well-known CrossOver wine binary locations, tried when WINELOADER is absent
# but a CrossOver bottle was detected.
_CROSSOVER_WINE_CANDIDATES = (
    "/opt/cxoffice/bin/wine",
    "/opt/cxoffice/bin/wine64",
    os.path.expanduser("~/cxoffice/bin/wine"),
)


def _has_wine_env(env: dict[str, str]) -> bool:
    """True if ``env`` carries any marker that identifies a Wine/launcher process."""
    return any(key in env for key in _WINE_ENV_MARKERS)


def _forward_env(proc_env: dict[str, str]) -> dict[str, str]:
    """Host environment with the Wine/launcher-relevant vars from ``proc_env`` overlaid.

    The supervisor (a native Linux binary) and the deploy commands inherit
    this, so they run the launcher's wine with that launcher's
    WINEDLLPATH/WINESERVER and never fall back to the system wine against a
    foreign prefix. ``LD_PRELOAD`` is deliberately NOT forwarded: it is
    usually Steam-overlay/anti-cheat glue that must not attach to our
    supervisor process.
    """
    merged = os.environ.copy()
    for key, value in proc_env.items():
        if key in _ENV_FORWARD_EXACT or any(key.startswith(p) for p in _ENV_FORWARD_PREFIXES):
            merged[key] = value
    return merged


def _resolve_wine_bin(proc_env: dict[str, str]) -> str:
    """Resolve the wine loader binary for a process, honoring its own PATH.

    Proton/CrossOver/Heroic/Lutris set ``WINELOADER`` to an absolute path
    inside their install; some launchers set it to the bare name ``wine``.
    The old code treated a bare name as missing (``os.path.exists("wine")``
    is False) and fell back to the *system* ``wine`` — which then ran against
    a foreign prefix and silently failed (version/wineserver mismatch). A
    bare name is now resolved against the process's own ``PATH`` so the
    launcher's wine is found. When no ``WINELOADER`` is present but a
    CrossOver bottle was detected, the well-known CrossOver wine locations
    are tried. Only when nothing is available does it fall back to the
    system wine.
    """
    loader = proc_env.get("WINELOADER") or ""
    candidates: list[str] = []
    if loader:
        candidates.append(loader)
        if not os.path.isabs(loader):
            proc_path = proc_env.get("PATH") or os.environ.get("PATH") or ""
            resolved = shutil.which(loader, path=proc_path)
            if resolved:
                candidates.append(resolved)
    # CrossOver: WINELOADER is often unset even though a bottle is active.
    if "CX_BOTTLE" in proc_env or "CX_ROOT" in proc_env or "CX_OFFICE" in proc_env:
        # A relocated CrossOver install keeps its wine under <CX_ROOT>/bin,
        # so prefer that over the well-known /opt/cxoffice locations.
        cx_root = proc_env.get("CX_ROOT")
        if cx_root:
            candidates.append(os.path.join(cx_root, "bin", "wine"))
            candidates.append(os.path.join(cx_root, "bin", "wine64"))
        candidates.extend(_CROSSOVER_WINE_CANDIDATES)
    sys_wine = shutil.which("wine") or "/usr/bin/wine"
    candidates.append(sys_wine)
    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand
    return sys_wine


def _detect_launcher(proc_env: dict[str, str], wine_bin: str) -> str:
    """Best-effort launcher name for status reporting (Proton/CrossOver/...).

    Heuristic only — drives nothing functional, it just makes the bridge
    status report tell the user which launcher's prefix is active. Detection
    is layered: a launcher like Heroic that runs games through the UMU
    Proton runner is reported by the *launcher* (Heroic), not the runner,
    because UMU mimics Steam's STEAM_COMPAT_* variables — so the UMU/runner
    check must come after the launcher checks but before the generic
    "Proton (Steam)" fallback, and the Steam check must distinguish a real
    Steam app id from a UMU-borrowed one.
    """
    loader = (proc_env.get("WINELOADER") or wine_bin or "").lower()
    # CrossOver / Bottles / Heroic / Lutris are identified by their own
    # variables or by their wine-binary path, independent of the Proton
    # runner underneath (Heroic+UMU still shows as Heroic).
    if "CX_BOTTLE" in proc_env or "CX_ROOT" in proc_env or "CX_OFFICE" in proc_env \
            or "cxoffice" in loader:
        return "CrossOver"
    if "BOTTLE" in proc_env or "bottles" in loader:
        return "Bottles"
    if any(k.startswith("HEROIC") for k in proc_env) or "heroic" in loader:
        return "Heroic"
    if any(k.startswith("LUTRIS") for k in proc_env) or "lutris" in loader:
        return "Lutris"
    # UMU is the Proton runner Heroic/Lutris now default to for non-Steam
    # titles; it sets STEAM_COMPAT_* exactly like Steam, so distinguish it
    # by its own UMU_* variables or by the runner path before falling back
    # to "Proton (Steam)".
    if any(k.startswith("UMU") for k in proc_env) or "/umu" in loader or "umu" in loader:
        return "Proton (UMU)"
    if "STEAM_COMPAT_DATA_PATH" in proc_env or "STEAM_COMPAT_APP_ID" in proc_env \
            or "steamm" in loader or "/proton" in loader or "proton" in loader:
        return "Proton (Steam)"
    # The Epic Games Launcher itself is a Windows app run under Wine; it is
    # surfaced as the launcher only when its own variables are present.
    if any(k.startswith("EPIC") for k in proc_env) or "epicgames" in loader:
        return "Epic Games"
    if "FLATPAK_ID" in proc_env:
        return "Flatpak Wine"
    return "Wine"


@dataclass(frozen=True)
class WineProcessInfo:
    pid: int
    wine_prefix: str
    display: str | None
    wayland_display: str | None
    wine_bin: str
    sock_path: str
    # Wine/launcher-relevant environment captured from the focused process
    # (and its ancestors) and forwarded to the supervisor + deploy commands.
    # Empty when the process could not be inspected (socket-polling
    # fallback) — the launcher then falls back to the host environment.
    env: dict[str, str] = field(default_factory=dict)
    # Best-effort launcher label ("Proton (Steam)", "CrossOver", "Bottles",
    # "Heroic", "Lutris", "Flatpak Wine", or "Wine") for status reporting.
    launcher: str = "Wine"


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


def _read_proc_ppid(pid: int) -> int:
    """Return the parent PID of ``pid`` from ``/proc/<pid>/status``, or 0."""
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("PPid:"):
                    return int(line.split(":", 1)[1].strip())
    except (OSError, ValueError):
        pass
    return 0


def _collect_wine_env(pid: int) -> dict[str, str]:
    """Wine/launcher environment for ``pid``, walking the parent tree if needed.

    Some launchers spawn a helper process that strips the Wine variables, and
    the Steam Runtime wrapper occasionally does too. When the focused
    window's own ``environ`` lacks every Wine marker, each ancestor's
    ``environ`` is inspected and the first one that carries Wine markers is
    returned (so the launcher's setup is recovered). The walk is capped to
    avoid runaway loops on pathological process trees.
    """
    proc_env = _read_proc_environ(pid)
    if _has_wine_env(proc_env):
        return proc_env
    seen = {pid}
    cur = pid
    for _ in range(16):  # cap the climb
        ppid = _read_proc_ppid(cur)
        if ppid <= 0 or ppid in seen:
            break
        seen.add(ppid)
        parent_env = _read_proc_environ(ppid)
        if _has_wine_env(parent_env):
            return parent_env
        cur = ppid
    # No ancestor carried Wine markers; return whatever the focused pid had
    # (may be empty) so the caller can still derive a default prefix.
    return proc_env


def is_wine_process(pid: int, app_name: str = "") -> bool:
    """Return True if pid or app_name looks like a Wine/launcher process."""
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
    # CrossOver (CX_*) and Bottles mark a Wine process even without a direct
    # WINEPREFIX, as do the Steam compat variables.
    return _has_wine_env(env)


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


def _derive_prefix(proc_env: dict[str, str], fallback: str) -> str:
    """Resolve WINEPREFIX, deriving it when the launcher leaves it implicit.

    - Proton sets ``WINEPREFIX`` directly; when a launcher/Steam Runtime
      wrapper strips it and only sets ``STEAM_COMPAT_DATA_PATH``, the prefix
      is ``<compatdata>/pfx``.
    - CrossOver bottles live under ``~/.cxoffice/<CX_BOTTLE>/`` (or under
      ``$CX_ROOT``) and ARE Wine prefixes; when ``WINEPREFIX`` is unset but
      ``CX_BOTTLE`` is set, the bottle directory is used.
    """
    prefix = proc_env.get("WINEPREFIX")
    if prefix:
        return prefix
    compat = proc_env.get("STEAM_COMPAT_DATA_PATH")
    if compat:
        derived = os.path.join(compat, "pfx")
        if os.path.isdir(derived):
            return derived
    cx_bottle = proc_env.get("CX_BOTTLE")
    if cx_bottle:
        # CrossOver stores bottles under ~/.cxoffice/<name>/ by default, or
        # under $CX_ROOT when the install is relocated.
        cx_root = proc_env.get("CX_ROOT") or os.path.expanduser("~/.cxoffice")
        bottle_dir = os.path.join(cx_root, cx_bottle)
        if os.path.isdir(bottle_dir):
            return bottle_dir
        # An absolute CX_BOTTLE is used as-is.
        if os.path.isabs(cx_bottle) and os.path.isdir(cx_bottle):
            return cx_bottle
    return os.path.expanduser(fallback)


def inspect_wine_process(pid: int, default_prefix: str = "~/.wine") -> WineProcessInfo | None:
    """Extract WINEPREFIX, display, wine loader, launcher, and launch env for pid.

    The returned ``env`` is the host environment with the Wine/launcher-relevant
    variables from the process (and its ancestors, if the focused process
    itself had none) overlaid — forward it to anything that runs the wine
    binary against this prefix (the supervisor, regsvr32/reg deploy
    commands). For Proton/CrossOver/Heroic/Lutris/Bottles this carries
    WINEDLLPATH/WINESERVER/CX_*/STEAM_COMPAT_* so the launcher's wine
    targets the right prefix instead of silently failing.
    """
    if pid <= 0:
        return None
    proc_env = _collect_wine_env(pid)
    wine_prefix = _derive_prefix(proc_env, default_prefix)
    display = proc_env.get("DISPLAY") or os.environ.get("DISPLAY")
    wayland_display = proc_env.get("WAYLAND_DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    wine_bin = _resolve_wine_bin(proc_env)
    launch_env = _forward_env(proc_env)
    launcher = _detect_launcher(proc_env, wine_bin)
    return WineProcessInfo(
        pid=pid,
        wine_prefix=wine_prefix,
        display=display,
        wayland_display=wayland_display,
        wine_bin=wine_bin,
        sock_path=sock_for_prefix(wine_prefix),
        env=launch_env,
        launcher=launcher,
    )
