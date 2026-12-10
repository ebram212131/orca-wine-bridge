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
import re
import shutil
import time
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
    """Full clone of the focused process's environ for launching our agent.

    The agent must join the *running* wineserver session, so its launch
    environment has to be the environment that session actually runs under
    — every variable. Hand-picked whitelists silently omit launcher/runtime
    variables and the join then fails in ways that are painful to diagnose.
    A few things are deliberately pruned:

    1. ``LD_PRELOAD`` / ``LD_AUDIT`` — Steam overlay and anti-cheat glue
       that must not attach to our supervisor or the agent.
    2. ``WINESERVERSOCKET`` — a raw fd number the wine loader passes to its
       OWN children so they can inherit the wineserver connection. ntdll
       validates it with ``fcntl()`` in the new process and dies instantly
       ("Bad server socket 38 : Bad file descriptor", rc=1) because our
       supervisor-spawned children have no such fd. ``/proc/<pid>/environ``
       keeps showing the stale bytes even after the live process unsets the
       variable, so it has to be dropped here before anything inherits it.
    3. Wine variables pointing at paths that do not exist on the host
       (``WINESERVER``/``WINELOADER``/``WINEDLLPATH`` inside a
       pressure-vessel container): the container's tmpfs is not mounted
       outside of it, and wine would try to exec a nonexistent wineserver
       instead of the one sitting next to its own binary.
    """
    merged = dict(proc_env)
    merged.pop("LD_PRELOAD", None)
    merged.pop("LD_AUDIT", None)
    merged.pop("WINESERVERSOCKET", None)
    for var in ("WINESERVER", "WINELOADER", "WINEDLLPATH"):
        val = merged.get(var)
        if not val:
            continue
        parts = [p for p in val.split(":") if p]
        if parts and any(not os.path.exists(p) for p in parts):
            merged.pop(var)
    # Host essentials a container-stripped environ may lack: without them
    # the agent cannot reach the session bus or the display.
    for key in ("XDG_RUNTIME_DIR", "DISPLAY", "WAYLAND_DISPLAY",
                "DBUS_SESSION_BUS_ADDRESS"):
        if key not in merged and os.environ.get(key):
            merged[key] = os.environ[key]
    return merged


def _map_loader_exe(exe: str) -> str | None:
    """Map a wine loader exe path to the wine binary that should be exec'd."""
    name = os.path.basename(exe).lower()
    if "wine" not in name and "proton" not in name:
        return None
    directory = os.path.dirname(exe)
    for cand in (os.path.join(directory, "wine"),
                 os.path.join(directory, "wine64")):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    if os.path.isfile(exe) and os.access(exe, os.X_OK):
        return exe
    return None


def _wine_bin_from_proc_exe(pid: int) -> str | None:
    """The wine loader the focused process actually exec'd, from its exe link.

    Prefer the *running* loader over anything the environment says: it is
    the binary whose wineserver session we want to join, regardless of what
    the launcher stripped from the environ. Proton's loaders end in
    ``-preloader``; the matching wine binary is the sibling ``wine`` (or
    ``wine64``) in the same directory. A plain ``wine`` exe is returned
    as-is. Returns None when the link is unreadable or clearly not wine.
    """
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return None
    return _map_loader_exe(exe)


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


# --- ptrace-safe fallbacks ------------------------------------------------
#
# On distros with ``kernel.yama.ptrace_scope = 1`` (the Ubuntu/Debian
# default), a process may NOT read ``/proc/<other-pid>/environ`` unless the
# other process is its descendant. Orca is not a parent of a Steam/launcher
# game, so ``_read_proc_environ(game_pid)`` returns EACCES and every Wine
# variable is lost — the bridge then launched the agent into ``~/.wine``
# (the wrong prefix) and the agent never connected. The helpers below recover
# the prefix and loader from proc files that ARE readable without ptrace
# (``cmdline``, ``comm``, ``status``) and, where permitted, ``maps``; and as a
# last resort they scan the Steam compatdata tree for the prefix that is
# active right now. Enable verbose logging with ``ORCA_WINE_BRIDGE_DEBUG=1``.

_DEBUG_LOG_PATH: str | None = None


def debug_log_path() -> str:
    """Return (and lazily fix) the path of the bridge debug log.

    The supervisor writes its own trace and the wine/agent stderr here, so
    one file tells the whole launch story.
    """
    global _DEBUG_LOG_PATH
    if _DEBUG_LOG_PATH is None:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        _DEBUG_LOG_PATH = os.path.join(base, "orca", "wine-bridge.log")
    return _DEBUG_LOG_PATH


def repair_agent_launch_env(env: dict[str, str], wine_bin: str) -> dict[str, str]:
    """Make ``env`` safe for exec'ing ``wine_bin`` on the host (outside any
    Steam-Runtime container).

    The environment captured from the focused game was assembled for the
    pressure-vessel container, not for a host-side exec of the launcher's
    wine. Three things bite us:

    1. ``XAUTHORITY`` may point into the container namespace; a stale path
       makes the agent fail to open the X display, and a Windows process
       that needs user32 (ours hooks events) then never starts.
    2. ``LD_LIBRARY_PATH`` carries container-only dirs (``/run/host``,
       pressure-vessel mounts) that do not exist on the host; ld.so skips
       missing dirs, but the order still shadows the wine build's own
       libraries with incompatible host/runtime versions.
    3. The wine build's bundled libs (``files/lib64`` / ``files/lib`` for
       Proton and friends) are usually found via rpath, but an inherited
       library path can override them — prepend the build's own dirs.
    """
    out = dict(env)
    xauth = out.get("XAUTHORITY")
    if xauth and not os.path.exists(xauth):
        out.pop("XAUTHORITY", None)
    # Prepend the wine build's bundled lib dirs (Proton: files/lib64).
    wine_dir = os.path.dirname(os.path.abspath(wine_bin)) if wine_bin else ""
    build_dir = os.path.dirname(wine_dir) if wine_dir else ""
    own = [
        os.path.join(build_dir, "lib64"),
        os.path.join(build_dir, "lib"),
    ] if build_dir else []
    own = [p for p in own if os.path.isdir(p)]
    lib_dirs = [p for p in (out.get("LD_LIBRARY_PATH") or "").split(":") if p]
    if not lib_dirs and not own:
        return out
    cleaned: list[str] = list(own)
    for path in lib_dirs:
        if path.startswith("/run/host/") or path.startswith("/run/pressure_vessel/"):
            continue
        if "pressure-vessel" in path or "/steamrt" in path:
            continue
        if not os.path.isdir(path):
            continue
        if path not in cleaned:
            cleaned.append(path)
    if cleaned:
        out["LD_LIBRARY_PATH"] = ":".join(cleaned)
    else:
        out.pop("LD_LIBRARY_PATH", None)
    return out


def _debug_log(msg: str) -> None:
    """Append a line to the bridge log.

    Always on — the log is the only way to diagnose why the agent did not
    come up on a real desktop, so it must exist even when the user did not
    set any env var. Set ``ORCA_WINE_BRIDGE_DEBUG=0`` to suppress. The path
    is ``~/.local/state/orca/wine-bridge.log`` (shown by Orca+Shift+B).
    """
    if os.environ.get("ORCA_WINE_BRIDGE_DEBUG") == "0":
        return
    global _DEBUG_LOG_PATH
    if _DEBUG_LOG_PATH is None:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        _DEBUG_LOG_PATH = os.path.join(base, "orca", "wine-bridge.log")
    try:
        os.makedirs(os.path.dirname(_DEBUG_LOG_PATH), exist_ok=True)
        with open(_DEBUG_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def _read_proc_maps(pid: int) -> str:
    """Read ``/proc/<pid>/maps``; returns "" on EACCES (ptrace_scope=1)."""
    try:
        with open(f"/proc/{pid}/maps", "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _derive_prefix_from_maps(maps_text: str) -> str | None:
    """Extract a Wine prefix from mapped DLL paths in ``/proc/<pid>/maps``.

    A Wine process maps files like
    ``/<prefix>/drive_c/windows/system32/kernel32.dll``; the directory above
    ``/drive_c`` is the prefix. Returns the first real directory found, or
    None when maps is empty/unreadable or no such path appears.
    """
    for line in maps_text.splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        path = parts[-1]
        idx = path.find("/drive_c/")
        if idx > 0:
            candidate = path[:idx]
            if os.path.isdir(candidate):
                return candidate
    return None


def _wineloader_from_cmdline(cmdline: list[str]) -> str | None:
    """Resolve the wine binary from argv[0] when WINELOADER is unavailable.

    ``/proc/<pid>/cmdline`` is readable without ptrace, and for a Wine
    process argv[0] is the loader (e.g.
    ``.../Proton 9/files/bin/wine64-preloader``). Used as the WINELOADER
    fallback when ``environ`` was blocked.
    """
    if not cmdline:
        return None
    cand = cmdline[0]
    if not cand:
        return None
    base = os.path.basename(cand).lower()
    if "wine" in base and os.path.exists(cand):
        return cand
    return None


def _steam_library_roots() -> list[str]:
    """All Steam library roots that may hold a ``steamapps/compatdata`` tree."""
    roots: list[str] = []
    seen: set[str] = set()
    home = os.path.expanduser("~")
    for primary in (
        os.path.join(home, ".steam", "steam"),
        os.path.join(home, ".local", "share", "Steam"),
        os.path.join(home, ".steam", "root"),
    ):
        real = os.path.realpath(primary) if os.path.isdir(primary) else ""
        if real and real not in seen:
            seen.add(real)
            roots.append(real)
    # Parse steamapps/libraryfolders.vdf for additional library paths.
    for root in list(roots):
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        try:
            with open(vdf, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        for match in re.finditer(r'"path"\s+"([^"]+)"', text):
            p = match.group(1).replace("\\\\", "/")
            real = os.path.realpath(p) if os.path.isdir(p) else ""
            if real and real not in seen:
                seen.add(real)
                roots.append(real)
    return roots


def _find_active_steam_prefix(wine_bin_hint: str = "") -> str | None:
    """Best-effort: the Proton compatdata prefix active right now.

    Scans every Steam library's ``steamapps/compatdata/<appid>/pfx`` for one
    whose ``system.reg`` was touched recently (the running game keeps it
    warm), preferring a prefix whose Proton version matches the loader hint.
    Used only when ``environ`` could not be read, so the bridge still finds
    the right prefix under ``ptrace_scope=1``.
    """
    now = time.time()
    hint_lower = wine_bin_hint.lower()
    scored: list[tuple[float, int, str]] = []
    for root in _steam_library_roots():
        compat = os.path.join(root, "steamapps", "compatdata")
        if not os.path.isdir(compat):
            continue
        try:
            entries = os.listdir(compat)
        except OSError:
            continue
        for appid in entries:
            pfx = os.path.join(compat, appid, "pfx")
            reg = os.path.join(pfx, "system.reg")
            try:
                mtime = os.path.getmtime(reg)
            except OSError:
                continue
            if now - mtime > 7200:  # not active in the last 2 hours
                continue
            # Prefer a prefix whose tracked Proton version matches the loader.
            score = 1
            try:
                with open(os.path.join(pfx, "system.reg"), "r",
                          encoding="utf-8", errors="replace") as fh:
                    head = fh.read(4096)
                if hint_lower and any(
                    part.lower() in head.lower()
                    for part in ("proton", "ge-proton")
                ):
                    score = 2
            except OSError:
                pass
            scored.append((mtime, score, pfx))
    if not scored:
        return None
    # Highest score, then most recently modified.
    scored.sort(key=lambda t: (t[1], t[0]), reverse=True)
    return scored[0][2]


def _environ_readable(pid: int) -> bool:
    """True when ``/proc/<pid>/environ`` is openable (ptrace permits it)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as _fh:
            return True
    except OSError:
        return False


def _merge_ancestor_wine_vars(pid: int, proc_env: dict[str, str]) -> dict[str, str]:
    """Fill in Wine toolchain variables from ancestor processes.

    The game-exe process usually carries ``WINEPREFIX`` and
    ``STEAM_COMPAT_DATA_PATH`` but NOT ``WINELOADER``/``WINEDLLPATH``/
    ``WINESERVER`` — those live on the wine loader / launcher-script ancestor
    that spawned it. Without them the resolver fell back to the *system* wine,
    which cannot talk to the running Proton wineserver, so the agent never
    came up. This walks the parent tree and merges in any of the forwarded
    Wine/Proton/runtime variables that the focused process lacks, so the
    supervisor launches with the launcher's real loader, DLL path, and server.
    """
    missing = {k for k in _ENV_FORWARD_EXACT if k not in proc_env}
    if not missing:
        return proc_env
    merged = dict(proc_env)
    seen = {pid}
    cur = pid
    for _ in range(16):
        if not missing:
            break
        ppid = _read_proc_ppid(cur)
        if ppid <= 0 or ppid in seen:
            break
        seen.add(ppid)
        penv = _read_proc_environ(ppid)
        if penv:
            for key in list(missing):
                if key in penv:
                    merged[key] = penv[key]
                    missing.discard(key)
        cur = ppid
    return merged


def _find_proton_wine_in_steam(proc_env: dict[str, str]) -> str | None:
    """Locate a Proton wine binary when WINELOADER is unavailable everywhere.

    Tries ``STEAM_COMPAT_TOOL_PATHS`` (Steam/UMU point this at the Proton
    install) first, then scans every Steam library's ``steamapps/common`` for
    a ``Proton*/files/bin/wine*`` install, preferring the most recently used.
    """
    tool_paths = proc_env.get("STEAM_COMPAT_TOOL_PATHS", "")
    for tp in tool_paths.split(":"):
        tp = tp.strip()
        if not tp:
            continue
        for cand in ("files/bin/wine64", "files/bin/wine", "bin/wine64", "bin/wine"):
            p = os.path.join(tp, cand)
            if os.path.exists(p):
                return p
    best: str | None = None
    best_mtime = 0.0
    for root in _steam_library_roots():
        common = os.path.join(root, "steamapps", "common")
        if not os.path.isdir(common):
            continue
        try:
            entries = os.listdir(common)
        except OSError:
            continue
        for name in entries:
            if "proton" not in name.lower():
                continue
            for cand in ("files/bin/wine64", "files/bin/wine"):
                p = os.path.join(common, name, cand)
                if os.path.exists(p):
                    try:
                        m = os.path.getmtime(p)
                    except OSError:
                        m = 0.0
                    if m > best_mtime:
                        best_mtime = m
                        best = p
                    break
    return best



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
    if lower_app.endswith(".exe") or "wine" in lower_app or "proton" in lower_app or "umu" in lower_app:
        return True
    comm = _read_proc_comm(pid).lower()
    if comm.endswith(".exe") or "wine" in comm or "umu" in comm:
        return True
    cmdline = _read_proc_cmdline(pid)
    if cmdline:
        first = os.path.basename(cmdline[0]).lower()
        if first.endswith(".exe") or "wine" in first or "proton" in first or "umu" in first:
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

    When ``/proc/<pid>/environ`` is unreadable (Ubuntu/Debian ship
    ``kernel.yama.ptrace_scope=1`` by default, which blocks reading another
    process's environ unless it is your descendant — and Orca is not a parent
    of a Steam/launcher game), the prefix is recovered from ``/proc/<pid>/maps``
    or, failing that, an active-prefix scan of the Steam compatdata tree, and
    the loader from ``/proc/<pid>/cmdline`` (both readable without ptrace).
    WINEPREFIX and WINELOADER are then written into the launch env explicitly
    so the supervisor still targets the right prefix.
    """
    if pid <= 0:
        return None
    proc_env = _collect_wine_env(pid)
    cmdline = _read_proc_cmdline(pid)
    environ_ok = _has_wine_env(proc_env)
    method = "environ" if environ_ok else "fallback"
    if environ_ok:
        # The focused process's environ has Wine markers, but it may still
        # lack WINELOADER/WINEDLLPATH/WINESERVER (those often live on the
        # wine-loader/launcher ancestor). Merge them in from ancestors so the
        # resolver picks the launcher's real wine binary instead of the
        # system wine — otherwise the system wine cannot reach the running
        # Proton wineserver and the agent never comes up.
        proc_env = _merge_ancestor_wine_vars(pid, proc_env)
        wine_prefix = _derive_prefix(proc_env, default_prefix)
        wine_bin = _resolve_wine_bin(proc_env)
        # Final guard: if we STILL ended up at the system wine on a Proton
        # prefix, locate the Proton wine binary from the Steam install.
        sys_wine = shutil.which("wine") or "/usr/bin/wine"
        if (not wine_bin or wine_bin == sys_wine) and (
            "STEAM_COMPAT_DATA_PATH" in proc_env or "compatdata" in proc_env.get("WINEPREFIX", "")
        ):
            proton_wine = _find_proton_wine_in_steam(proc_env)
            if proton_wine:
                wine_bin = proton_wine
                method = "environ+proton-scan"
    else:
        # environ blocked/stripped — recover from ptrace-safe proc files.
        proc_env = _merge_ancestor_wine_vars(pid, proc_env)
        wine_bin = _resolve_wine_bin(proc_env)
        loader_from_cmd = _wineloader_from_cmdline(cmdline)
        if loader_from_cmd and (not wine_bin
                                or wine_bin == (shutil.which("wine") or "/usr/bin/wine")):
            wine_bin = loader_from_cmd
        maps = _read_proc_maps(pid)
        wine_prefix = _derive_prefix_from_maps(maps)
        if not wine_prefix:
            wine_prefix = _find_active_steam_prefix(wine_bin)
        if not wine_prefix:
            wine_prefix = _derive_prefix(proc_env, default_prefix)
        sys_wine = shutil.which("wine") or "/usr/bin/wine"
        if (not wine_bin or wine_bin == sys_wine) and (
            "STEAM_COMPAT_DATA_PATH" in proc_env or "compatdata" in proc_env.get("WINEPREFIX", "")
        ):
            proton_wine = _find_proton_wine_in_steam(proc_env)
            if proton_wine:
                wine_bin = proton_wine
    display = proc_env.get("DISPLAY") or os.environ.get("DISPLAY")
    wayland_display = proc_env.get("WAYLAND_DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    # The exe link is authoritative: whatever binary the focused process
    # actually exec'd is the build whose wineserver session we join. This
    # outranks env-based resolution (launchers strip WINELOADER) and the
    # Proton directory scan (which only guesses the version).
    exe_bin = _wine_bin_from_proc_exe(pid)
    if exe_bin:
        if wine_bin != exe_bin:
            method = f"{method}+proc-exe"
        wine_bin = exe_bin
    launch_env = _forward_env(proc_env)
    # Guarantee WINEPREFIX/WINELOADER reach the supervisor even when environ
    # was blocked, so the agent launches into the recovered prefix with the
    # recovered loader rather than the system wine against ~/.wine.
    launch_env["WINEPREFIX"] = wine_prefix
    if wine_bin:
        launch_env["WINELOADER"] = wine_bin
    launcher = _detect_launcher(proc_env, wine_bin)
    _debug_log(
        f"inspect pid={pid} method={method} environ_readable={_environ_readable(pid)} "
        f"prefix={wine_prefix} wine_bin={wine_bin} launcher={launcher} "
        f"wineloader_env={'yes' if proc_env.get('WINELOADER') else 'no'} "
        f"winedllpath_env={'yes' if proc_env.get('WINEDLLPATH') else 'no'} "
        f"cmdline0={cmdline[0] if cmdline else ''}"
    )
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
