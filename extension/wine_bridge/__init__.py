"""Orca user extension bridging Wine and Proton application accessibility.

Port of the ``wineBridge`` NVDA global plugin from the ``linda-wine-bridge``
project (https://github.com/ashu-choudhury/linda-wine-bridge) to the Orca 51
user-extension API.

While the bridge is active, whenever a Wine or Proton window becomes active on
Linux, the extension deploys a lightweight accessibility agent inside that
Wine prefix and translates Win32, MSAA, UI Automation, NVDA Controller, and
SAPI 5 speech calls into native Orca speech and braille.

The bridge starts together with Orca but never starts Wine itself: no
preflight, nothing is ever run against ``~/.wine`` (or any prefix) while
Orca is coming up. It copies the start mechanism of the original linda
NVDA add-on one to one: the watcher only tracks the focused window, and
the moment a Wine/Proton window gets focus — so its prefix is already up
— the agents start inside that prefix automatically. ``Orca+Shift+W``
simply toggles the whole bridge on and off.

Everything this extension uses is part of the documented Orca 51
user-extension API (``docs/user-extensions.md``): the ``Extension`` base
class, keyboard commands, the controller API, extension settings, and the
generated preferences dialog. Background threads marshal all presentation
calls back onto Orca's main thread with ``GLib.idle_add``.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any

# Orca's extension loader imports user extensions under a synthetic parent
# package name ("orca_user_extension.<namespace>"). Newer Orca builds pre-
# create the parent placeholder in sys.modules via _add_user_extension_package();
# older builds (e.g. some 51.1 releases) do NOT. Without the placeholder,
# every relative import (from . import ..., from .module import ...) fails
# with "No module named 'orca_user_extension'" — the exact load failure users
# saw. Create the placeholder ourselves if it's missing, so relative imports
# work on every Orca version.
if "." in __name__:
    _parent_pkg = __name__.rsplit(".", 1)[0]
    if _parent_pkg not in sys.modules:
        import importlib.machinery
        import importlib.util
        _parent_spec = importlib.machinery.ModuleSpec(_parent_pkg, None, is_package=True)
        sys.modules[_parent_pkg] = importlib.util.module_from_spec(_parent_spec)

from gi.repository import GLib

from orca import keybindings
from orca.command import Command, KeyboardCommand
from orca.extension import Extension, ExtensionPreference

from .bridge_version import BRIDGE_VERSION
from .client import WineBridgeClient
from .presentation import format_node
from .wine_env import WineProcessInfo, inspect_wine_process, is_wine_process, sock_for_prefix
from .wine_env import _debug_log, debug_log_path, repair_agent_launch_env
from . import window_db, agent_state

log = logging.getLogger(__name__)

# Unconditional load banner: written the moment the module imports, so the
# user can confirm the extension is even loaded (Orca silently drops an
# extension that throws on import, with no other trace). The log path is
# shown by Orca+Shift+B; it is always on.
_debug_log("wine_bridge module imported")

_AGENT_EXE = os.path.join(os.path.dirname(__file__), "wine-a11y-bridge.exe")
_AGENT32_EXE = os.path.join(os.path.dirname(__file__), "wine-a11y-bridge32.exe")
# The 64-bit agent is additionally deployed under the process name real NVDA
# runs — nvda.exe — so games that detect screen readers by scanning the
# process list (WMI Win32_Process, Toolhelp32 snapshots, "is there an
# nvda.exe" checks) find it the same way they find the BlindGameTalk
# reference stand-in, which ships exactly that one binary and nothing else.
# It is LAUNCHED under that name; wine-a11y-bridge.exe stays as an alias for
# older setups. Real NVDA's other process, nvda_slave.exe, is an on-demand
# helper that drives NvdaControllerInternal — NVDA's in-process control
# interface, which this bridge deliberately never serves — so it is neither
# shipped nor needed as a detection signal, and the 32-bit agent keeps
# running under its own name.
_NVDA_EXE = os.path.join(os.path.dirname(__file__), "nvda.exe")
_SOCK_BIN = os.path.join(os.path.dirname(__file__), "wine-a11y-sock")
_SAPI64_DLL = os.path.join(os.path.dirname(__file__), "wine-sapi-tts64.dll")
_SAPI32_DLL = os.path.join(os.path.dirname(__file__), "wine-sapi-tts32.dll")
_HOOK64_DLL = os.path.join(os.path.dirname(__file__), "wine-a11y-hook.dll")
_HOOK32_DLL = os.path.join(os.path.dirname(__file__), "wine-a11y-hook32.dll")
_UIA64_DLL = os.path.join(os.path.dirname(__file__), "wine-uia-proxy64.dll")
_UIA32_DLL = os.path.join(os.path.dirname(__file__), "wine-uia-proxy32.dll")


def _force_copy(src: str, dst: str) -> None:
    """Copy src to dst, removing a read-only or symlinked destination first.

    Proton prefixes ship system32 DLLs as symlinks to the Proton install's
    lib dir (read-only) or as read-only files. ``shutil.copy2`` fails with
    PermissionError when the destination is a symlink whose target is
    read-only, because it writes THROUGH the symlink instead of replacing it.
    Removing the symlink/file first and then copying a fresh file is the
    fix — the copy creates a real file owned by the user.
    """
    try:
        if os.path.islink(dst) or os.path.isfile(dst):
            os.unlink(dst)
    except OSError:
        # If we can't remove it, try chmod then remove.
        try:
            os.chmod(dst, 0o644)
            os.unlink(dst)
        except OSError:
            pass
    shutil.copy2(src, dst)


def _deploy_controller_dlls(
    wine_prefix: str, wine_bin: str = "wine", prefix_env: dict[str, str] | None = None
) -> None:
    """Ensure the SAPI5 TTS engine, hook DLLs, and agents are deployed and registered in the prefix.

    ``prefix_env`` is the Wine/Proton-relevant environment captured from the
    focused process (see ``wine_env.inspect_wine_process``). When given, the
    regsvr32 commands run with that environment so Proton's wine — and its
    WINEDLLPATH/WINESERVER — target the prefix instead of the system wine
    (which cannot speak to a Proton wineserver).

    WoW64 layout matters: Wine shares the registry between 32-bit and 64-bit
    views (server-side Software\\Classes is a Wow64 *shared* key), while the
    filesystem redirects every system32 path a 32-bit process touches to
    syswow64 — the same trick Windows uses for its own DLLs. The SAPI engine
    is therefore deployed under ONE name (wine-sapi-tts.dll) in both
    directories, and one CLSID registration pointing at
    C:\\windows\\system32\\wine-sapi-tts.dll serves both bitnesses: 64-bit
    apps load the real system32 file, 32-bit apps get it transparently
    redirected to syswow64. Writing Wow6432Node registry keys instead would
    flip Wine's whole 32-bit view of HKLM\\Software and must be avoided.

    Both agents are also mirrored into the prefix (system32 for the 64-bit
    agent, syswow64 for the 32-bit one); the 64-bit agent additionally under
    nvda.exe in system32 — the process name real NVDA runs, the one binary
    name the BlindGameTalk reference deploys — so process-list scans see
    what they see with the reference. No nvdaControllerClient DLLs are
    deployed: controller clients reach the agent's RPC server directly over
    ncalrpc, exactly the way the reference works.
    """
    targets = [
        (_SAPI64_DLL, os.path.join(wine_prefix, "drive_c", "windows", "system32", "wine-sapi-tts.dll")),
        (_SAPI32_DLL, os.path.join(wine_prefix, "drive_c", "windows", "syswow64", "wine-sapi-tts.dll")),
        (_HOOK64_DLL, os.path.join(wine_prefix, "drive_c", "windows", "system32", "wine-a11y-hook.dll")),
        (_HOOK32_DLL, os.path.join(wine_prefix, "drive_c", "windows", "syswow64", "wine-a11y-hook32.dll")),
        (_AGENT_EXE, os.path.join(wine_prefix, "drive_c", "windows", "system32", "wine-a11y-bridge.exe")),
        (_AGENT32_EXE, os.path.join(wine_prefix, "drive_c", "windows", "syswow64", "wine-a11y-bridge32.exe")),
        (_NVDA_EXE, os.path.join(wine_prefix, "drive_c", "windows", "system32", "nvda.exe")),
    ]
    sapi_updated = False
    for src, dst in targets:
        if not os.path.isfile(src):
            continue
        dst_dir = os.path.dirname(dst)
        if not os.path.isdir(dst_dir):
            continue
        try:
            if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
                _force_copy(src, dst)
                if "wine-sapi-tts" in dst:
                    sapi_updated = True
        except OSError:
            pass

    # Drop files older releases deployed and nothing uses any more: the
    # per-bitness SAPI names (their registration pointed at the 64-bit file,
    # which is exactly what left 32-bit SAPI apps silent on WoW64 prefixes —
    # the engine failed to load there), the nvdaControllerClient shims
    # (controller clients reach the agent's RPC server directly over
    # ncalrpc), and nvda_slave.exe (real NVDA's slave is an on-demand helper
    # for NVDA-internal tasks, not a detection signal).
    for dirname in ("system32", "syswow64"):
        for stale_name in (
            "wine-sapi-tts64.dll",
            "wine-sapi-tts32.dll",
            "nvdaControllerClient64.dll",
            "nvdaControllerClient32.dll",
            "nvda_slave.exe",
        ):
            stale = os.path.join(wine_prefix, "drive_c", "windows", dirname, stale_name)
            if os.path.isfile(stale):
                try:
                    os.remove(stale)
                    if "wine-sapi-tts" in stale_name:
                        sapi_updated = True
                except OSError:
                    pass

    if sapi_updated:
        env = dict(prefix_env) if prefix_env is not None else os.environ.copy()
        env["WINEPREFIX"] = wine_prefix
        reg_cmds = [
            # Full Windows paths: wine's regsvr32 resolves bare names against
            # the process CWD, not system32, so the relative form silently
            # failed on fresh prefixes and left the SAPI voice unregistered.
            # One registration covers both bitnesses on WoW64: the registry
            # view is shared and the syswow64 copy carries the same name.
            [wine_bin, "regsvr32", "/s", "C:\\windows\\system32\\wine-sapi-tts.dll"],
        ]
        syswow_regsvr = os.path.join(wine_prefix, "drive_c", "windows", "syswow64", "regsvr32.exe")
        if os.path.isfile(syswow_regsvr):
            reg_cmds.append([
                wine_bin, "C:\\windows\\syswow64\\regsvr32.exe", "/s",
                "C:\\windows\\system32\\wine-sapi-tts.dll",
            ])
        for cmd in reg_cmds:
            try:
                subprocess.Popen(
                    cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass


def _is_uia_proxy(path: str) -> bool:
    """True when the file is our uiautomationcore proxy (it names its forward target)."""
    try:
        with open(path, "rb") as fh:
            return b"wine_bridge_realuia" in fh.read()
    except OSError:
        return False


def _deploy_uia_proxy_dlls(
    wine_prefix: str, wine_bin: str = "wine", prefix_env: dict[str, str] | None = None
) -> None:
    """Install the UIA notification backend (uiautomationcore proxy) into the prefix.

    ``prefix_env`` is the Wine/Proton-relevant environment captured from the
    focused process; the DllOverride ``reg add`` then runs with Proton's wine
    and WINEDLLPATH/WINESERVER so it targets the right prefix.

    Port of the BlindGameTalk install layout: Wine's own uiautomationcore.dll
    is kept beside the proxy as wine_bridge_realuia.dll (the proxy forwards
    every call it does not intercept there), the proxy takes its place, and
    the override "native,builtin" makes Wine prefer the proxy but still fall
    back to the builtin should the native load ever fail. Programs that use
    Prism import uiautomationcore.dll, so the proxy lands inside their
    process — exactly where the notification events are raised — and hands
    their text to the bridge. Skipped safely when Wine has no
    uiautomationcore.dll to mirror.
    """
    staged = False
    proxy_in_place = False  # True once our proxy is the uiautomationcore.dll
    for src, dirname in ((_UIA64_DLL, "system32"), (_UIA32_DLL, "syswow64")):
        if not os.path.isfile(src):
            continue
        sys_dir = os.path.join(wine_prefix, "drive_c", "windows", dirname)
        if not os.path.isdir(sys_dir):
            continue
        cur = os.path.join(sys_dir, "uiautomationcore.dll")
        real = os.path.join(sys_dir, "wine_bridge_realuia.dll")
        if os.path.isfile(cur):
            if _is_uia_proxy(cur):
                proxy_in_place = True  # ours already; realuia beside it holds the original
            else:
                # Keep Wine's implementation as the forwarding target.
                try:
                    if not os.path.exists(real) or os.path.getsize(real) != os.path.getsize(cur):
                        _force_copy(cur, real)
                except OSError:
                    continue
        elif not os.path.isfile(real):
            continue  # wine has no uiautomationcore.dll here; leave the builtin alone
        try:
            if (not os.path.exists(cur) or os.path.getsize(cur) != os.path.getsize(src)
                    or not _is_uia_proxy(cur)):
                _force_copy(src, cur)
                staged = True
                proxy_in_place = True
        except OSError as err:
            _debug_log(f"uia deploy: copy FAILED {dirname}: {err!r}")
    _debug_log(
        f"uia deploy: prefix={wine_prefix} staged={staged} proxy_in_place={proxy_in_place} "
        f"wine_bin={wine_bin}"
    )
    # No DllOverride is written. The global WH_GETMESSAGE hook DLL
    # (wine-a11y-hook[32].dll) is loaded into every GUI process in the prefix
    # by the agent, and it patches the three UIA notification exports of the
    # builtin uiautomationcore.dll IN MEMORY (overwriting their prologue with
    # a jump to the bridge's handler) — see uia_patch_apply() in
    # wine_a11y_hook.c. That intercepts UiaRaiseNotificationEvent /
    # UiaRaiseAutomationEvent / UiaClientsAreListening and routes them to the
    # bridge's control ring WITHOUT replacing uiautomationcore.dll and WITHOUT
    # any DllOverride, so it works in every prefix (Wine, Proton, CrossOver,
    # Bottles, ...) regardless of how the launcher manages DLL overrides or
    # whether it wipes them on prefix update. The proxy DLL is still staged
    # into system32 as a dormant fallback but is never loaded (no override),
    # so the builtin — patched in-process by the hook — is what runs.
    _debug_log(
        "uia deploy: no DllOverride written — the in-process hook patches UIA "
        "directly (works in every prefix, no override needed)"
    )


def _uia_override_in_regfile(wine_prefix: str, regname: str) -> bool:
    """True when the uiautomationcore DllOverride is in the given prefix reg file."""
    try:
        with open(os.path.join(wine_prefix, regname), "r",
                  encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    return ('"uiautomationcore"' in text
            and "native,builtin" in text
            and "DllOverrides" in text)


def _uia_write_override_to_regfile(wine_prefix: str, regname: str) -> None:
    """Write the uiautomationcore DllOverride directly into a prefix reg file.

    Works for both ``user.reg`` (HKCU) and ``system.reg`` (HKLM). The reg
    files are plain text Wine registry files; the ``[Software\\Wine\\DllOverrides]``
    section already exists in any initialised prefix, so the override line is
    inserted right under it (or the section is appended if missing). Idempotent.
    This is the persistent backbone — it survives ``wineboot -u`` prefix
    updates, which the live ``wine reg add`` alone does not always.
    """
    path = os.path.join(wine_prefix, regname)
    if not os.path.isfile(path):
        _debug_log(f"uia deploy: {regname} missing at {path}")
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as err:
        _debug_log(f"uia deploy: {regname} read FAILED: {err!r}")
        return
    line = '"uiautomationcore"="native,builtin"'
    if line in text:
        return  # already present
    # Wine reg files escape backslashes in section headers as \\.
    section = "[Software\\\\Wine\\\\DllOverrides]"
    needle_variants = (section, "[Software\\Wine\\DllOverrides]")
    insert_at = -1
    for needle in needle_variants:
        idx = text.find(needle)
        if idx >= 0:
            insert_at = idx + len(needle)
            break
    if insert_at < 0:
        text = text.rstrip() + "\n\n" + section + "\n" + line + "\n"
    else:
        nl = text.find("\n", insert_at)
        if nl < 0:
            nl = len(text)
        text = text[:nl + 1] + line + "\n" + text[nl + 1:]
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        _debug_log(f"uia deploy: wrote override to {regname}")
    except OSError as err:
        _debug_log(f"uia deploy: {regname} write FAILED: {err!r}")


# The conditional user_settings.py written into the Proton install dir. It is
# plain Python that Proton imports at launch (proton script line ~1751). It
# sets WINEDLLOVERRIDES="uiautomationcore=native,builtin" ONLY when our proxy
# is the uiautomationcore.dll in the active prefix (STEAM_COMPAT_DATA_PATH/pfx),
# so every other game using that Proton install is unaffected. Proton APPENDS
# to a user-supplied WINEDLLOVERRIDES (proton script line ~2106), so the value
# survives alongside Proton's own overrides. A pre-existing user_settings.py
# is backed up to user_settings.user.bak.py and merged, never destroyed.
_UIA_USER_SETTINGS_MARKER = "# orca-wine-bridge-managed user_settings.py"
_UIA_USER_SETTINGS_BODY = '''# orca-wine-bridge-managed user_settings.py
# Auto-written by the Orca Wine Bridge to load the UIA notification proxy.
# Conditional: sets WINEDLLOVERRIDES="uiautomationcore=native,builtin" ONLY
# when the bridge's proxy IS the uiautomationcore.dll in THIS game's prefix
# (STEAM_COMPAT_DATA_PATH/pfx/...), so other games using this Proton are
# unaffected. Proton appends its own WINEDLLOVERRIDES after this one.
# Safe to delete; the bridge rewrites it on next focus. A pre-existing
# user_settings.py is preserved as user_settings.user.bak.py and merged.
import os as _os

def _owb_uia_needed():
    cdp = _os.environ.get("STEAM_COMPAT_DATA_PATH")
    if not cdp:
        return False
    for sub in ("pfx/drive_c/windows/system32/uiautomationcore.dll",
                "drive_c/windows/system32/uiautomationcore.dll"):
        p = _os.path.join(cdp, sub)
        try:
            with open(p, "rb") as f:
                if b"wine_bridge_realuia" in f.read(65536):
                    return True
        except OSError:
            continue
    return False

user_settings = {}
# Merge a pre-existing user-written user_settings.py (backed up) if present.
try:
    import importlib.util as _u
    _here = _os.path.dirname(_os.path.abspath(__file__))
    _bk = _os.path.join(_here, "user_settings.user.bak.py")
    if _os.path.isfile(_bk):
        _spec = _u.spec_from_file_location("_owb_user_backup", _bk)
        _mod = _u.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        user_settings = dict(getattr(_mod, "user_settings", {}))
except Exception:
    pass

if _owb_uia_needed():
    _owb = "uiautomationcore=native,builtin"
    _existing = user_settings.get("WINEDLLOVERRIDES") or _os.environ.get("WINEDLLOVERRIDES", "")
    user_settings["WINEDLLOVERRIDES"] = (_owb + ";" + _existing) if _existing else _owb
'''


def _proton_install_dir(wine_bin: str, prefix_env: dict[str, str] | None) -> str | None:
    """Return the Proton install root for a wine binary, or None if not Proton.

    Proton lays its wine out as ``<proton>/files/bin/wine[64]`` (and older
    builds as ``<proton>/dist/bin/wine[64]``), so the install root is two
    directories above the bin dir. STEAM_COMPAT_TOOL_PATHS (a colon list
    Steam/UMU set) is also accepted. Returns None for a plain Wine install,
    so the user_settings layer only activates for Proton/UMU prefixes.
    """
    for tp in ((prefix_env or {}).get("STEAM_COMPAT_TOOL_PATHS", "")).split(":"):
        tp = tp.strip()
        if tp and os.path.isdir(tp):
            return tp
    if not wine_bin:
        return None
    bin_dir = os.path.dirname(wine_bin)
    # files/bin or dist/bin -> up two levels to the Proton root.
    parent = os.path.dirname(bin_dir)
    proton_root = os.path.dirname(parent)
    # Confirm it really is a Proton install (has files/ or dist/ + version).
    if os.path.basename(parent) in ("files", "dist") and os.path.isdir(proton_root):
        return proton_root
    return None


def _deploy_uia_user_settings(
    wine_bin: str, wine_prefix: str, prefix_env: dict[str, str] | None
) -> None:
    """Write the conditional user_settings.py into the Proton install dir.

    Only activates for Proton/UMU prefixes (a Proton install root is found).
    The file is conditional Python (see _UIA_USER_SETTINGS_BODY): it injects
    WINEDLLOVERRIDES only when our proxy is in the active prefix, so other
    games are unaffected. A pre-existing user_settings.py is backed up to
    user_settings.user.bak.py (once) and merged, never destroyed.
    """
    proton_dir = _proton_install_dir(wine_bin, prefix_env)
    if not proton_dir:
        _debug_log("uia deploy: user_settings skipped (not a Proton install)")
        return
    target = os.path.join(proton_dir, "user_settings.py")
    backup = os.path.join(proton_dir, "user_settings.user.bak.py")
    try:
        if os.path.isfile(target):
            with open(target, "r", encoding="utf-8", errors="replace") as fh:
                head = fh.read(256)
            if _UIA_USER_SETTINGS_MARKER not in head:
                # The user has their own user_settings.py — back it up once
                # (keep the first backup, so repeated deploys don't clobber
                # the original) and let our file merge it back in.
                if not os.path.isfile(backup):
                    shutil.copy2(target, backup)
                _debug_log("uia deploy: backed up existing user_settings.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(_UIA_USER_SETTINGS_BODY)
        _debug_log(f"uia deploy: wrote user_settings.py to {proton_dir}")
    except OSError as err:
        _debug_log(f"uia deploy: user_settings write FAILED: {err!r}")


_SERVICE_NAME = "OrcaWineBridge"
_SERVICE_CACHE: dict[str, bool] = {}


def _service_registered(wine_prefix: str) -> bool:
    """True when the OrcaWineBridge service key exists in the prefix's HKLM hive.

    Windows services live in HKLM\\System\\CurrentControlSet\\Services, which
    Wine persists as the prefix's ``system.reg`` text file. Reading that file
    directly is a cheap, wine-free check — it lets the focus handler install
    the service exactly once per prefix without spawning a wine process or
    running a timed polling loop. Wine escapes key separators in .reg files,
    so the header looks like ``[System\\\\CurrentControlSet\\\\Services\\\\
    OrcaWineBridge]`` on disk (double backslashes); the lookup below builds
    the same shape. The result is cached per prefix per session; the service
    installer refreshes the entry after a successful install.
    """
    key = os.path.realpath(wine_prefix)
    cached = _SERVICE_CACHE.get(key)
    if cached is not None:
        return cached
    needle = (
        "[system\\currentcontrolset\\services\\" + _SERVICE_NAME.lower() + "]"
    ).replace("\\", "\\\\")
    found = False
    try:
        with open(os.path.join(wine_prefix, "system.reg"), "r",
                  encoding="utf-8", errors="replace") as fh:
            in_section = False
            for line in fh:
                stripped = line.strip()
                if stripped.startswith("["):
                    in_section = stripped.lower().startswith(needle)
                    continue
                if in_section and stripped.startswith('"'):
                    found = True
                    break
    except OSError:
        found = False
    _SERVICE_CACHE[key] = found
    return found


def _agent_diag_path(wine_prefix: str) -> str | None:
    """Path of the staged agent's diagnostic log (prefix-local, host-readable).

    The agent appends its transport/link story (socket() error codes,
    connect attempts, link-ups) to agent-diag.log next to its own exe, so
    the Linux supervisor — which cannot see inside the wine session — can
    mirror exactly why a link has or has not happened into the bridge log.
    The system32 (64-bit) agent is preferred, mirroring _ensure_service's
    agent choice.
    """
    sys32 = os.path.join(wine_prefix, "drive_c", "windows", "system32",
                         "wine-a11y-bridge.exe")
    syswow = os.path.join(wine_prefix, "drive_c", "windows", "syswow64",
                          "wine-a11y-bridge32.exe")
    if os.path.isfile(sys32):
        return os.path.join(wine_prefix, "drive_c", "windows", "system32",
                            "agent-diag.log")
    if os.path.isfile(syswow):
        return os.path.join(wine_prefix, "drive_c", "windows", "syswow64",
                            "agent-diag.log")
    return None


def _svc_flag_path(wine_prefix: str) -> str:
    """Host path of the service's announcement flag inside the prefix.

    The OrcaWineBridge service writes drive_c\\windows\\orca-bridge-svc.flag
    the moment services.exe starts it (derived from its own exe location,
    so system32 and syswow64 installs both land in the same windows
    directory) and deletes it when the prefix-idle watcher stops the
    service. Its existence IS the service's message: the Linux supervisor's
    event-driven wait spawns the stdio pipe agents the moment the flag
    appears, and shuts down when it disappears — the v0.9 pipe transport
    with a service-provided start signal, no socket inside Wine anywhere.
    """
    return os.path.join(wine_prefix, "drive_c", "windows", "orca-bridge-svc.flag")


def _get_x11_active_window_info() -> tuple[str | None, int, str]:
    """Return (window_id_hex, pid, wm_class) of the active X11/XWayland window via xprop."""
    if not os.environ.get("DISPLAY") or not shutil.which("xprop"):
        return (None, 0, "")
    try:
        out = subprocess.check_output(
            ["xprop", "-root", "_NET_ACTIVE_WINDOW"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return (None, 0, "")
    if "window id #" not in out:
        return (None, 0, "")
    wid = out.split("window id #", 1)[1].strip().split()[0].rstrip(",")
    if not wid or wid == "0x0":
        return (None, 0, "")

    pid = 0
    wm_class = ""
    try:
        props = subprocess.check_output(
            ["xprop", "-id", wid, "_NET_WM_PID", "WM_CLASS"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode("utf-8", "replace")
        for line in props.splitlines():
            if line.startswith("_NET_WM_PID") and "=" in line:
                try:
                    pid = int(line.split("=", 1)[1].strip())
                except ValueError:
                    pass
            elif line.startswith("WM_CLASS") and "=" in line:
                wm_class = line.split("=", 1)[1].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return (wid, pid, wm_class)


def _get_x11_window_title(wid: str | None) -> str:
    """Return the _NET_WM_NAME (UTF-8) of an X11 window, or ''.

    Captured the moment an agent is first deployed in a prefix so the
    window-db can record which window triggered the install — the Agent
    Manager then labels the agent with that title (or a user-chosen name).
    """
    if not wid or not shutil.which("xprop"):
        return ""
    try:
        out = subprocess.check_output(
            ["xprop", "-id", wid, "-notype", "_NET_WM_NAME"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    if "=" not in out:
        return ""
    val = out.split("=", 1)[1].strip()
    # xprop prints the value as a quoted string with escapes; strip the quotes.
    if val.startswith('"'):
        val = val.split('"', 2)[1] if val.count('"') >= 2 else val[1:]
    return val


def _is_x11_wine_window(pid: int, wm_class: str) -> bool:
    if pid > 0 and is_wine_process(pid, wm_class):
        return True
    lower_cls = wm_class.lower()
    # Steam Proton windows sometimes carry a "steam_app_<id>" WM_CLASS or the
    # game's exe name; without a readable PID these heuristics still catch them.
    return ('"wine"' in lower_cls or ".exe" in lower_cls
            or "steam_app" in lower_cls or "proton" in lower_cls
            or "wine" in lower_cls)


def _get_wayland_active_window_info() -> tuple[int, str]:
    """Return (pid, wm_class) of the active window on a wlroots/Hyprland session.

    Wine on Wayland runs through XWayland by default, so ``xprop`` already
    covers it; this is the fallback for pure-Wayland compositors that expose
    a focused-window CLI. Hyprland (``hyprctl activewindow -j``) and
    sway/wlroots (``swaymsg -t get_tree``) both return the focused window's
    PID, which is all the bridge needs to read ``/proc/<pid>/environ`` and
    recover the Wine prefix. Returns (0, "") when no compositor CLI is
    available or no window is focused.
    """
    # Hyprland: hyprctl activewindow -j -> {"pid": N, "class": "...", ...}
    hyprctl = shutil.which("hyprctl")
    if hyprctl:
        try:
            out = subprocess.check_output(
                [hyprctl, "activewindow", "-j"],
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            ).decode("utf-8", "replace")
            import json as _json
            data = _json.loads(out) if out.strip() else {}
            if isinstance(data, dict) and data.get("pid", 0) > 0:
                return (int(data["pid"]), str(data.get("class", "")))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    # sway / wlroots: swaymsg -t get_tree -> nested JSON; find the focused leaf.
    swaymsg = shutil.which("swaymsg")
    if swaymsg:
        try:
            out = subprocess.check_output(
                [swaymsg, "-t", "get_tree"],
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            ).decode("utf-8", "replace")
            import json as _json
            tree = _json.loads(out) if out.strip() else {}
            focused = _sway_find_focused(tree)
            if focused and focused.get("pid", 0) > 0:
                return (int(focused["pid"]), str(focused.get("app_id", "") or focused.get("wm_class", "")))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return (0, "")


def _sway_find_focused(node: dict[str, Any]) -> dict[str, Any] | None:
    """Depth-first search for the focused leaf in a sway/i3 get_tree JSON."""
    if not isinstance(node, dict):
        return None
    if node.get("focused") and not node.get("nodes") and not node.get("floating_nodes"):
        return node
    for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
        found = _sway_find_focused(child)
        if found:
            return found
    return None


def _is_wine_focus(pid: int, wm_class: str) -> bool:
    """Wine-window test shared by the X11 and Wayland focus paths."""
    return _is_x11_wine_window(pid, wm_class)


class WineBridge(Extension):
    """Detects focused Wine windows, launches wine-a11y-bridge.exe, and relays events to Orca."""

    GROUP_LABEL = "Wine Bridge"
    DESCRIPTION = (
        "Bridges Win32/MSAA/UIAutomation accessibility from Wine and Proton "
        "applications to Orca speech and braille."
    )
    VERSION = "0.11.1"
    AUTHOR = "ashu-choudhury (original Linda add-on)"
    ORGANIZATION = "linda-wine-bridge project"
    COPYRIGHT = "2026 ashu-choudhury"
    WEBSITE = "https://github.com/ashu-choudhury/linda-wine-bridge"

    def __init__(self) -> None:
        self._clients: dict[str, WineBridgeClient] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        # Last inspected WineProcessInfo per prefix, so the status report can
        # say which launcher (Proton/CrossOver/Bottles/Heroic/Lutris/Wine)
        # owns the active prefix without re-reading /proc.
        self._active_infos: dict[str, WineProcessInfo] = {}
        self._active_prefix: str | None = None
        self._active_linux_pid: int = 0
        self._last_wid: str | None = None
        self._last_focus_node: dict[str, Any] | None = None
        self._last_caret: dict[str, int] = {}  # node key -> caret offset, for arrow char reads
        self._last_spoken_text: str = ""
        self._last_spoken_at: float = 0.0
        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._spy_proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._bridging_active = False
        try:
            super().__init__()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # If the real Orca Extension base class raises (API drift between
            # the stubs this was developed against and the installed Orca),
            # log it loudly instead of letting Orca silently drop us.
            _debug_log(f"WineBridge __init__ ERROR: {exc!r}")
            raise
        _debug_log(
            f"WineBridge __init__ OK version={self.VERSION} bridge_version={BRIDGE_VERSION} "
            f"agent_exe={_AGENT_EXE} exists={os.path.exists(_AGENT_EXE)} "
            f"sock_bin={_SOCK_BIN} exists={os.path.exists(_SOCK_BIN)} "
            f"display={os.environ.get('DISPLAY')} xprop={bool(shutil.which('xprop'))} "
            f"hyprctl={bool(shutil.which('hyprctl'))} swaymsg={bool(shutil.which('swaymsg'))}"
        )
        log.info("WineBridge: extension initialized (agent=%s, version=%s)", _AGENT_EXE, BRIDGE_VERSION)

    # ------------------------------------------------------------------
    # Lifecycle hooks
    # ------------------------------------------------------------------

    def on_ready(self) -> None:
        """Start the watcher once Orca is ready for normal operation.

        The bridge runs and watches, but it never starts Wine itself: agents
        come up only inside prefixes that are already running (a focused
        Wine window proves the prefix is up).
        """
        _debug_log("on_ready called")
        try:
            if self.settings.get("enabled", default=True):
                self._start_bridging()
                self.controller.present_message_internal("Wine accessibility bridge active.")
                _debug_log("on_ready: bridging started")
            else:
                _debug_log("on_ready: bridge disabled in settings")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            _debug_log(f"on_ready ERROR: {exc!r}")
            log.exception("WineBridge on_ready failed")

    def on_enabled(self) -> None:
        if self.settings.get("enabled", default=True):
            self._start_bridging()

    def on_disabled(self) -> None:
        self._stop_bridging()
        self.controller.present_message_internal("Wine accessibility bridge disabled.")

    def on_shutdown(self) -> None:
        self._stop_bridging()

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def _get_commands(self) -> list[Command]:
        return [
            KeyboardCommand(
                "open_agent_manager",
                self.open_agent_manager,
                self.GROUP_LABEL,
                "Opens the Agent Manager window (Insert+Ctrl+Shift+W): lists every "
                "running bridge agent, rename the single selected one, or close "
                "selected / all agents",
                desktop_keybinding=keybindings.KeyBinding(
                    "w", keybindings.ORCA_SHIFT_MODIFIER_MASK | keybindings.CTRL_MODIFIER_MASK),
                laptop_keybinding=keybindings.KeyBinding(
                    "w", keybindings.ORCA_SHIFT_MODIFIER_MASK | keybindings.CTRL_MODIFIER_MASK),
            ),
            KeyboardCommand(
                "toggle_wine_bridge",
                self.toggle_bridge,
                self.GROUP_LABEL,
                "Starts the bridge agent inside the focused Wine prefix on demand, or stops the bridge when it is already connected or no Wine window is focused",
                desktop_keybinding=keybindings.KeyBinding("w", keybindings.ORCA_SHIFT_MODIFIER_MASK),
                laptop_keybinding=keybindings.KeyBinding("w", keybindings.ORCA_SHIFT_MODIFIER_MASK),
            ),
            KeyboardCommand(
                "report_wine_bridge_status",
                self.report_status,
                self.GROUP_LABEL,
                "Reports the status of the Wine accessibility bridge",
                desktop_keybinding=keybindings.KeyBinding("b", keybindings.ORCA_SHIFT_MODIFIER_MASK),
                laptop_keybinding=keybindings.KeyBinding("b", keybindings.ORCA_SHIFT_MODIFIER_MASK),
            ),
            KeyboardCommand(
                "refresh_wine_focus",
                self.refresh_focus,
                self.GROUP_LABEL,
                "Re-announces the focused control in the Wine application",
                desktop_keybinding=keybindings.KeyBinding("f", keybindings.ORCA_SHIFT_MODIFIER_MASK),
                laptop_keybinding=keybindings.KeyBinding("f", keybindings.ORCA_SHIFT_MODIFIER_MASK),
            ),
        ]

    def open_agent_manager(self) -> bool:
        """Insert+Ctrl+Shift+W: open the Agent Manager window.

        Launches ``agent_manager.py`` as a separate GTK subprocess (the Orca
        extension API has no general GUI of its own). The manager reads the
        running-agents snapshot (``agents.json``) the extension keeps current,
        lists every running agent with a check box, and lets the user rename
        the single selected one (persisted to ``window-db.json``) or close
        selected / all agents (a ``quit`` sent to each supervisor socket, which
        the supervisor fans to its agent(s); the agent stops itself).
        """
        # Refresh the snapshot right now so the manager sees the latest state.
        self._write_agent_state()
        manager = os.path.join(os.path.dirname(__file__), "agent_manager.py")
        if not os.path.isfile(manager):
            self.controller.present_message_internal("Agent Manager script not found.")
            return True
        try:
            env = os.environ.copy()
            # Make sure the extension dir is importable for window_db/agent_state.
            ext_dir = os.path.dirname(__file__)
            env["PYTHONPATH"] = ext_dir + os.pathsep + env.get("PYTHONPATH", "")
            subprocess.Popen(
                ["python3", manager],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            self.controller.present_message_internal("Agent Manager opened.")
        except OSError as err:
            _debug_log(f"open_agent_manager FAILED: {err!r}")
            self.controller.present_message_internal("Could not open the Agent Manager.")
        return True

    def toggle_bridge(self) -> bool:
        """Orca+Shift+W: simply toggle the whole bridge on and off.

        Launching agents is never done here: the watcher only launches an
        agent when a Wine window is focused, so launching always happens
        with the focused window and never brings a prefix up on its own.
        """
        if self._bridging_active:
            self._stop_bridging()
            self.settings.set("enabled", False)
            self.controller.present_message_internal("Wine accessibility bridge disabled.")
        else:
            self._start_bridging()
            self.settings.set("enabled", True)
            self.controller.present_message_internal("Wine accessibility bridge enabled.")
        return True

    def report_status(self) -> bool:
        clients = sum(1 for client in self._clients.values() if client.connected)
        parts = [
            "Wine bridge " + ("active" if self._bridging_active else "inactive"),
            f"{clients} agent connection(s)",
            f"agent version {BRIDGE_VERSION}",
        ]
        if self._active_prefix:
            parts.append(f"active prefix {self._active_prefix}")
        # Surface which launcher owns the active prefix (Proton/CrossOver/
        # Bottles/Heroic/Lutris/Wine) so the user knows what is bridged.
        active_info = next(
            (i for i in self._active_infos.values() if i.wine_prefix == self._active_prefix),
            None,
        ) if self._active_prefix else None
        if active_info is not None and active_info.launcher and active_info.launcher != "Wine":
            parts.append(f"launcher {active_info.launcher}")
        if os.environ.get("DISPLAY") and shutil.which("xprop"):
            parts.append("X11 window detection available")
        elif shutil.which("hyprctl") or shutil.which("swaymsg"):
            parts.append("Wayland compositor detection available")
        else:
            parts.append("window detection unavailable, socket polling only")
        # Diagnose the focused window: is it Wine, can we read its environ,
        # and what prefix/loader would we use? This is the key diagnostic for
        # the common Steam/Proton failure where ptrace_scope blocks environ.
        wid, pid, wm_class = _get_x11_active_window_info()
        if not wid and (shutil.which("hyprctl") or shutil.which("swaymsg")):
            pid, wm_class = _get_wayland_active_window_info()
        if pid > 0:
            is_wine = _is_wine_focus(pid, wm_class)
            parts.append("focused window is " + ("Wine" if is_wine else "not Wine"))
            if is_wine:
                from .wine_env import _environ_readable, _has_wine_env, _read_proc_environ
                env_ok = _environ_readable(pid)
                proc_env = _read_proc_environ(pid)
                if env_ok and _has_wine_env(proc_env):
                    parts.append("prefix source environ")
                elif env_ok:
                    parts.append("environ readable but no Wine vars (fallback scan used)")
                else:
                    parts.append(
                        "environ unreadable (ptrace_scope) — prefix recovered from "
                        "maps/cmdline/compatdata scan; set ptrace_scope=0 for full env"
                    )
        elif wid:
            parts.append("focused window is " + ("Wine" if _is_x11_wine_window(pid, wm_class) else "not Wine"))
        from .wine_env import _DEBUG_LOG_PATH
        if _DEBUG_LOG_PATH:
            parts.append(f"log at {_DEBUG_LOG_PATH}")
        self.controller.present_message_internal(". ".join(parts) + ".")
        return True

    def refresh_focus(self) -> bool:
        client = self._clients.get(self._active_prefix or "")
        if client is None or not client.connected:
            client = next((c for c in self._clients.values() if c.connected), None)
        if client is None:
            self.controller.present_message_internal("Wine bridge has no active agent connection.")
            return True
        node = client.get_focus()
        if node:
            self._present_node("focus", node, force=True)
        else:
            self.controller.present_message_internal("Wine bridge could not read the focused control.")
        return True

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------

    def get_preferences(self) -> list[ExtensionPreference]:
        return [
            ExtensionPreference.info(
                "Bridges MSAA, UI Automation, NVDA Controller, and SAPI 5 speech from Wine and "
                "Proton applications into Orca speech and braille.",
            ),
            ExtensionPreference.boolean(
                "enabled",
                "Enable the Wine and Proton bridge",
                True,
            ),
            ExtensionPreference.boolean(
                "x11-watcher",
                "Use the X11 active-window watcher (also covers XWayland)",
                True,
            ),
            ExtensionPreference.boolean(
                "speech-events",
                "Speak Wine application events",
                True,
            ),
            ExtensionPreference.boolean(
                "braille-events",
                "Display Wine application events on the braille display",
                True,
            ),
            ExtensionPreference.boolean(
                "announce-typed-characters",
                "Echo characters typed in Wine edit fields",
                True,
            ),
            ExtensionPreference.boolean(
                "launch-agents",
                "Allow launching bridge agents inside Wine prefixes",
                True,
            ),
            ExtensionPreference.enum(
                "verbosity",
                "Event verbosity",
                (("brief", "Brief"), ("detailed", "Detailed")),
                "brief",
            ),
            ExtensionPreference.path(
                "default-wine-prefix",
                "Default Wine prefix, used when it cannot be detected",
                "~/.wine",
                directory=True,
            ),
        ]

    def _verbosity(self) -> str:
        return str(self.settings.get("verbosity", default="brief"))

    # ------------------------------------------------------------------
    # Bridging start/stop
    # ------------------------------------------------------------------

    def _start_bridging(self) -> None:
        with self._lock:
            if self._bridging_active:
                return
            self._stop_event.clear()
            self._bridging_active = True
        self._watcher_thread = threading.Thread(
            target=self._watch_foreground_loop,
            name="WineBridgeWatcher",
            daemon=True,
        )
        self._watcher_thread.start()
        log.info("WineBridge: watcher started")

    def _stop_bridging(self) -> None:
        with self._lock:
            if not self._bridging_active:
                return
            self._bridging_active = False
        self._stop_event.set()
        spy = self._spy_proc
        if spy is not None and spy.poll() is None:
            try:
                spy.terminate()
            except OSError:
                pass
        self._spy_proc = None
        for client in self._clients.values():
            client.close()
        self._clients.clear()
        for proc in self._procs.values():
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        self._procs.clear()
        self._active_infos.clear()
        self._active_prefix = None
        self._active_linux_pid = 0
        self._last_focus_node = None
        try:
            agent_state.clear()
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        self._last_wid = None
        log.info("WineBridge: watcher stopped")

    # ------------------------------------------------------------------
    # Focus detection
    # ------------------------------------------------------------------

    def _watch_foreground_loop(self) -> None:
        # Linda-style start mechanism: the watcher ONLY tracks the focused
        # window. No preflight, nothing is run inside Wine while Orca is
        # starting — starting Orca can no longer bring ~/.wine up on its
        # own. Agents join a prefix the moment one of its windows gets
        # focus, which is exactly when the prefix is provably already up.
        wid, _pid, _cls = _get_x11_active_window_info()
        if wid:
            self._handle_active_wid(wid)
        while not self._stop_event.is_set():
            if (
                os.environ.get("DISPLAY")
                and shutil.which("xprop")
                and self.settings.get("x11-watcher", default=True)
            ):
                # X11 / XWayland: event-driven via xprop -root -spy. Wine on
                # Wayland runs through XWayland by default, so this covers the
                # common case including GNOME/KDE Wayland sessions.
                self._run_xprop_spy()
                self._stop_event.wait(0.25)
            elif shutil.which("hyprctl") or shutil.which("swaymsg"):
                # Pure-Wayland wlroots/Hyprland without XWayland: poll the
                # compositor's focused-window CLI (hyprctl / swaymsg) for the
                # active window's PID, then read /proc/<pid>/environ as usual.
                self._run_wayland_poll()
                self._stop_event.wait(0.5)
            else:
                self._poll_known_socks()
                self._stop_event.wait(3.0)

    def _run_xprop_spy(self) -> None:
        try:
            self._spy_proc = subprocess.Popen(
                ["xprop", "-root", "-spy", "_NET_ACTIVE_WINDOW"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            assert self._spy_proc.stdout is not None
            for raw_line in self._spy_proc.stdout:
                if self._stop_event.is_set():
                    break
                line = raw_line.decode("utf-8", "replace")
                if "window id #" in line:
                    wid = line.split("window id #", 1)[1].strip().split()[0].rstrip(",")
                    self._handle_active_wid(wid)
        except Exception as error:  # pylint: disable=broad-exception-caught
            log.warning("WineBridge: xprop -spy error: %s", error)
        finally:
            if self._spy_proc is not None and self._spy_proc.poll() is None:
                try:
                    self._spy_proc.terminate()
                except OSError:
                    pass
            self._spy_proc = None

    def _run_wayland_poll(self) -> None:
        """One polling pass on a wlroots/Hyprland compositor's focused window.

        Unlike the X11 ``-spy`` stream this is a single synchronous probe; the
        watcher loop calls it roughly twice a second. The PID it returns is
        fed to the same focus handler the X11 path uses, so prefix detection
        and agent launch are identical across both paths.
        """
        pid, wm_class = _get_wayland_active_window_info()
        if pid <= 0:
            return
        self._handle_focus_candidate(pid, wm_class, source="wayland")

    def _poll_known_socks(self) -> None:
        """Fallback for sessions without xprop: attach to any running bridge socket."""
        candidates: list[str] = []
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir and os.path.isdir(runtime_dir):
            try:
                candidates = [
                    os.path.join(runtime_dir, name)
                    for name in os.listdir(runtime_dir)
                    if name.startswith("orca-wine-") and name.endswith(".sock")
                ]
            except OSError:
                pass
        default_prefix = self.settings.get("default-wine-prefix", default="~/.wine")
        candidates.append(sock_for_prefix(os.path.expanduser(str(default_prefix))))
        for path in candidates:
            if self._stop_event.is_set():
                return
            if any(getattr(c, "sock_path", None) == path for c in self._clients.values()):
                continue
            if not os.path.exists(path):
                continue
            info = WineProcessInfo(
                pid=0,
                wine_prefix=path,
                display=None,
                wayland_display=None,
                wine_bin=shutil.which("wine") or "/usr/bin/wine",
                sock_path=path,
                env=dict(os.environ),
            )
            client = self._ensure_client(info, launch=False)
            if client is not None:
                self._active_prefix = path
                self._active_linux_pid = 0
                log.info("WineBridge: attached to existing agent socket %s", path)
                node = client.get_focus()
                if node:
                    self._present_node("focus", node)

    def _handle_active_wid(self, wid: str | None) -> None:
        if not wid or wid == "0x0":
            return
        pid = 0
        wm_class = ""
        try:
            props = subprocess.check_output(
                ["xprop", "-id", wid, "_NET_WM_PID", "WM_CLASS"],
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            ).decode("utf-8", "replace")
            for line in props.splitlines():
                if line.startswith("_NET_WM_PID") and "=" in line:
                    try:
                        pid = int(line.split("=", 1)[1].strip())
                    except ValueError:
                        pass
                elif line.startswith("WM_CLASS") and "=" in line:
                    wm_class = line.split("=", 1)[1].strip()
        except (OSError, subprocess.SubprocessError):
            return
        self._handle_focus_candidate(pid, wm_class, source="x11", wid=wid)

    def _handle_focus_candidate(
        self, pid: int, wm_class: str, source: str = "x11", wid: str | None = None,
    ) -> None:
        """Core focus handler shared by the X11 (xprop) and Wayland (hyprctl/
        swaymsg) detection paths.

        ``source`` is only for logging; ``wid`` is the X11 window id when
        available (the Wayland path has none, so it dedups on the PID/class
        tuple instead). A focused Wine window proves its prefix is already
        up, so launching the agent here joins the prefix rather than starting
        one — the Linda-style start mechanism.
        """
        is_wine = _is_wine_focus(pid, wm_class)
        # Dedup key: X11 dedups on the window id; Wayland (no id) dedups on
        # (pid, wm_class). Either way, a Wine window with no active prefix
        # yet is always re-evaluated so the agent comes up.
        if source == "x11":
            changed = wid != self._last_wid
            dedup_key = wid
        else:
            dedup_key = f"wl:{pid}:{wm_class}"
            changed = dedup_key != self._last_wid
        _debug_log(
            f"focus source={source} pid={pid} cls={wm_class!r} is_wine={is_wine} "
            f"changed={changed} active_prefix={self._active_prefix}"
        )
        if changed or (is_wine and self._active_prefix is None):
            log.info(
                "WineBridge: %s active window changed %s->%s pid=%s cls=%r is_wine=%s",
                source,
                self._last_wid,
                dedup_key,
                pid,
                wm_class,
                is_wine,
            )
            self._last_wid = dedup_key
            if is_wine:
                if pid > 0:
                    info = inspect_wine_process(pid)
                else:
                    prefix = os.environ.get("WINEPREFIX") or os.path.expanduser(
                        str(self.settings.get("default-wine-prefix", default="~/.wine"))
                    )
                    info = WineProcessInfo(
                        pid=0,
                        wine_prefix=prefix,
                        display=os.environ.get("DISPLAY"),
                        wayland_display=os.environ.get("WAYLAND_DISPLAY"),
                        wine_bin=shutil.which("wine") or "/usr/bin/wine",
                        sock_path=sock_for_prefix(prefix),
                        env=dict(os.environ),
                    )
                if info is not None:
                    # Record the window that triggered this agent install into
                    # the persistent window-db (title + launcher), so the Agent
                    # Manager can label it and the user can rename it. The
                    # default wine prefix is also seeded here on first use.
                    title = _get_x11_window_title(wid) if source == "x11" and wid else wm_class
                    try:
                        window_db.set_default_wine_prefix(
                            os.environ.get("WINEPREFIX")
                            or os.path.expanduser(str(self.settings.get(
                                "default-wine-prefix", default="~/.wine")))
                        )
                        window_db.record_prefix(
                            info.wine_prefix, window_name=title, launcher=info.launcher
                        )
                    except Exception as exc:  # pylint: disable=broad-exception-caught
                        _debug_log(f"window-db record FAILED: {exc!r}")
                    self._activate_wine_prefix(info)
            elif pid > 0 or wm_class:
                self._active_prefix = None
                self._last_focus_node = None

    def _write_agent_state(self) -> None:
        """Snapshot the running agents to agents.json for the Agent Manager.

        The manager runs as a separate GTK subprocess and cannot read the
        extension's in-memory state, so every connect/disconnect rewrites this
        file: one entry per connected supervisor, with the prefix, friendly
        name (from window-db), socket path (so the manager can send ``quit``
        directly), supervisor PID, and launcher.
        """
        entries: list[dict] = []
        for prefix, client in self._clients.items():
            if not client.connected:
                continue
            rec = window_db.get_record(prefix)
            name = (rec.friendly_name if rec else "") or os.path.basename(prefix) or prefix
            proc = self._procs.get(prefix)
            info = self._active_infos.get(prefix)
            entries.append({
                "prefix": prefix,
                "friendly_name": name,
                "socket_path": client.sock_path,
                "supervisor_pid": proc.pid if proc is not None else 0,
                "launcher": info.launcher if info else "",
                "connected": True,
            })
        try:
            agent_state.write_agents(entries)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            _debug_log(f"agent_state write FAILED: {exc!r}")

    def _activate_wine_prefix(self, info: WineProcessInfo) -> None:
        # NOTE: _active_prefix is set only AFTER a client connects, so a failed
        # launch does not permanently mark the prefix "active" and block the
        # dedup from retrying on the next focus event.
        self._active_infos[info.wine_prefix] = info
        if info.launcher and info.launcher != "Wine":
            log.info("WineBridge: activating prefix %s via %s", info.wine_prefix, info.launcher)
        _debug_log(f"activate prefix={info.wine_prefix} wine_bin={info.wine_bin} launcher={info.launcher}")
        # A focused Wine window proves its prefix is already up, so launching
        # the agent here joins the prefix — it never brings one up. This is
        # the linda add-on's start mechanism: launch on focus, automatically.
        client = self._ensure_client(info, launch=True)
        if client is None:
            _debug_log(f"activate FAILED no client for prefix={info.wine_prefix}")
            self._write_agent_state()
            return
        self._active_prefix = info.wine_prefix
        self._active_linux_pid = info.pid
        focus_node = client.get_focus()
        if focus_node:
            log.info(
                "WineBridge: focus hwnd=%s cls=%r role=%s name=%r",
                focus_node.get("hwnd"),
                focus_node.get("className"),
                focus_node.get("role"),
                focus_node.get("name"),
            )
            self._present_node("focus", focus_node)

    # ------------------------------------------------------------------
    # Agent management (ported from the NVDA global plugin)
    # ------------------------------------------------------------------

    def _kill_outdated_bridge(
        self,
        sock_path: str,
        client: WineBridgeClient | None,
        peer_pid: int | None,
    ) -> None:
        if client is not None:
            try:
                client.quit(timeout=0.3)
            except Exception:  # pylint: disable=broad-exception-caught
                pass
            client.close()
        if peer_pid and peer_pid > 0:
            # SIGTERM, then SIGKILL unconditionally — no timed liveness
            # polling loop; a process killed twice just dies once.
            try:
                os.kill(peer_pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                os.kill(peer_pid, signal.SIGKILL)
            except OSError:
                pass
        for path in (sock_path, f"{sock_path}.lock"):
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass

    def _ensure_client(self, info: WineProcessInfo, launch: bool = True) -> WineBridgeClient | None:
        """Return a connected client for this prefix, launching the agent when allowed."""
        if launch:
            _deploy_controller_dlls(info.wine_prefix, info.wine_bin, info.env)
            _deploy_uia_proxy_dlls(info.wine_prefix, info.wine_bin, info.env)
        existing = self._clients.get(info.wine_prefix)
        if existing is not None and existing.connected:
            resp = existing.ping_info()
            if resp and resp.get("ok") and resp.get("version") == BRIDGE_VERSION:
                return existing
            if launch:
                log.warning(
                    "WineBridge: cached bridge on %s is outdated or dead (got=%r expected=%s); replacing",
                    info.sock_path,
                    resp.get("version") if resp else None,
                    BRIDGE_VERSION,
                )
                self._clients.pop(info.wine_prefix, None)
                self._kill_outdated_bridge(info.sock_path, existing, existing.peer_pid())
            else:
                self._clients.pop(info.wine_prefix, None)
                existing.close()
                return None

        if launch and ((not os.path.isfile(_AGENT_EXE) and not os.path.isfile(_AGENT32_EXE))
                       or not os.path.isfile(_SOCK_BIN)):
            log.warning("WineBridge: agent binaries missing (%s, %s, %s)",
                        _AGENT_EXE, _AGENT32_EXE, _SOCK_BIN)
            return None
        if not launch and not self.settings.get("launch-agents", default=True) and not os.path.exists(info.sock_path):
            return None

        # Probe an already-running single-instance bridge on this prefix's
        # .sock file — but never while this session's supervisor is still
        # pending with its reader attached: the reader owns the connecting
        # (event-driven, no timeout), and a probe ping against an agent-less
        # socket would make the supervisor see "client left" and exit.
        proc_now = self._procs.get(info.wine_prefix)
        reader_pending = proc_now is not None and proc_now.poll() is None
        if os.path.exists(info.sock_path) and not reader_pending:
            probe_client = WineBridgeClient(
                sock_path=info.sock_path,
                on_event=lambda msg, p=info.wine_prefix: self._on_wine_event(p, msg),
            )
            try:
                probe_client.connect(timeout=0.3)
                peer_pid = probe_client.peer_pid()
                resp = probe_client.ping_info(timeout=0.8)
                if resp and resp.get("ok") and resp.get("version") == BRIDGE_VERSION:
                    self._clients[info.wine_prefix] = probe_client
                    log.info(
                        "WineBridge: connected to existing agent on %s (version=%s pid=%s)",
                        info.sock_path,
                        BRIDGE_VERSION,
                        peer_pid,
                    )
                    self._write_agent_state()
                    return probe_client
                if launch:
                    log.warning(
                        "WineBridge: running agent on %s is outdated (got=%r expected=%s pid=%s); killing",
                        info.sock_path,
                        resp.get("version") if resp else None,
                        BRIDGE_VERSION,
                        peer_pid,
                    )
                    self._kill_outdated_bridge(info.sock_path, probe_client, peer_pid)
                else:
                    probe_client.close()
            except OSError:
                if launch:
                    self._kill_outdated_bridge(info.sock_path, None, None)

        if not launch or not self.settings.get("launch-agents", default=True):
            return None

        # Build the candidate wine-command chain. The first candidate is the
        # binary the focused process actually exec'd (from /proc/<pid>/exe —
        # see wine_env.inspect_wine_process): joining the RUNNING session
        # with its own loader and its own full environ is the universal
        # mechanism — plain Wine, Proton, UMU, Lutris, Bottles and CrossOver
        # all work the same way because the running session defines every
        # variable. umu-run is the only meaningful fallback for Steam/Proton
        # prefixes (it rebuilds the Steam Runtime environment); the system
        # wine is a last resort for plain prefixes ONLY — running it against
        # a Proton prefix risks a prefix version bump with zero upside.
        candidates: list[str] = []
        if info.wine_bin and os.path.exists(info.wine_bin):
            candidates.append(info.wine_bin)
        is_protonish = ("STEAM_COMPAT_DATA_PATH" in info.env
                        or info.launcher.startswith("Proton"))
        umu = shutil.which("umu-run") or shutil.which("umu")
        if is_protonish and umu and umu not in candidates:
            candidates.append(umu)
        sys_wine = shutil.which("wine") or "/usr/bin/wine"
        if not is_protonish and sys_wine not in candidates and os.path.exists(sys_wine):
            candidates.append(sys_wine)
        if not candidates:
            log.warning("WineBridge: no usable wine binary found for %s", info.wine_prefix)
            _debug_log(f"launch no-candidates prefix={info.wine_prefix}")
            return None

        base_env = dict(info.env) if info.env else os.environ.copy()
        base_env["WINEPREFIX"] = info.wine_prefix
        if info.display:
            base_env["DISPLAY"] = info.display
        if info.wayland_display:
            base_env["WAYLAND_DISPLAY"] = info.wayland_display

        proc = self._procs.get(info.wine_prefix)
        if proc is not None and proc.poll() is None:
            # This session's supervisor is still pending, its reader thread
            # attached — the reader owns the connecting; nothing is killed
            # and nothing is re-probed (the wait is event-driven, with no
            # deadline to enforce from out here).
            return None

        # --- Windows-service layer (universal prefix auto-start) -------------
        # The agent registers itself as a real Windows service inside the
        # prefix, so the prefix's own services.exe starts it at wineserver
        # boot — BEFORE any game — with the session's own loader and full
        # environment. That is what makes UIA notifications (the in-process
        # hook patch) work in Steam/Proton, Bottles, Lutris and CrossOver
        # exactly like in plain .wine. The service announces itself with a
        # flag file inside the prefix; the supervisor sees the flag and
        # spawns the stdio pipe agents itself (the v0.9 transport — the
        # AF_UNIX socket stays Linux-side only); when the last game closes,
        # the service deletes the flag and stops itself so the Proton prefix
        # can shut down. The service is the bridge's one and only starter:
        # there is NO spawn fallback for a missing service — a prefix
        # without the service stays unbridged until the install below
        # succeeds, exactly the way BlindGameTalk runs its stand-in.
        service_env = repair_agent_launch_env(dict(base_env), candidates[0])
        service_state = self._ensure_service(info, candidates[0], service_env)
        if service_state == "installed":
            # One-time cost per prefix: commit the service by shutting the
            # prefix down; the next launch starts with the service up.
            self._close_prefix(info, candidates[0], service_env)
            return None
        if service_state != "registered":
            # No spawn fallback: the service is the only starter. Report and
            # wait for the next window focus to retry the install.
            log.warning(
                "WineBridge: service unavailable in %s (state=%s); bridge stays down "
                "until the service installs — relaunch the game to retry",
                info.wine_prefix, service_state,
            )
            _debug_log(f"launch service-state={service_state} prefix={info.wine_prefix}")
            return None
        client = self._launch_supervisor(info, candidates[0], service_env)
        if client is not None:
            return client
        log.info(
            "WineBridge: supervisor on %s waits for the OrcaWineBridge service flag "
            "(event-driven, no timeout) — the bridge activates the moment the "
            "service announces itself and the agents spawn",
            info.sock_path,
        )
        _debug_log(f"launch pending prefix={info.wine_prefix}")
        return None

    def _try_connect(self, info: WineProcessInfo) -> WineBridgeClient | None:
        """One version-checked connect+ping to an already-bound socket."""
        client = WineBridgeClient(
            sock_path=info.sock_path,
            on_event=lambda msg, p=info.wine_prefix: self._on_wine_event(p, msg),
        )
        try:
            client.connect(timeout=0.5)
            resp = client.ping_info(timeout=1.0)
        except OSError:
            client.close()
            return None
        if resp and resp.get("ok") and resp.get("version") == BRIDGE_VERSION:
            self._clients[info.wine_prefix] = client
            self._write_agent_state()
            return client
        client.close()
        return None

    def _supervisor_reader(self, info: WineProcessInfo, proc: subprocess.Popen) -> None:
        """Daemon reader for the supervisor's stdout — the event-driven link.

        The supervisor writes a single ``READY`` line the moment the
        OrcaWineBridge service has announced itself (its flag file inside
        the prefix appeared) and the stdio pipe agents have been spawned,
        and stdout hits EOF when the supervisor leaves (prefix closing,
        client gone, or a signal). There is deliberately NO give-up
        timeout in between: the service may start long before or after
        the supervisor does (services.exe auto-starts it at wineserver
        boot — nothing starts it manually), so this reader simply
        activates the bridge whenever the spawn happens — two seconds or
        two minutes later. The 2 s sleep in the connect loop below is a
        background retry between attempts, not a deadline: nothing fails
        on it.
        """
        assert proc.stdout is not None
        try:
            line = proc.stdout.readline()
        except (OSError, ValueError):
            line = b""
        if not line or b"READY" not in line:
            _debug_log(
                f"supervisor exited before any agent linked rc={proc.poll()}"
                f" sock={info.sock_path}"
            )
            if self._procs.get(info.wine_prefix) is proc:
                self._procs.pop(info.wine_prefix, None)
            return
        log.info(
            "WineBridge: service agent linked on %s — connecting", info.sock_path
        )
        while proc.poll() is None:
            if self._clients.get(info.wine_prefix) is not None:
                return  # a focus-event probe already connected a client
            client = WineBridgeClient(
                sock_path=info.sock_path,
                on_event=lambda msg, p=info.wine_prefix: self._on_wine_event(p, msg),
            )
            try:
                client.connect(timeout=1.0)
                resp = client.ping_info(timeout=2.0)
            except OSError:
                client.close()
                time.sleep(2.0)
                continue
            if resp and resp.get("ok") and resp.get("version") == BRIDGE_VERSION:
                self._clients[info.wine_prefix] = client
                log.info("WineBridge: connected to agent on %s (version=%s)",
                         info.sock_path, BRIDGE_VERSION)
                _debug_log(f"launch OK (reader) prefix={info.wine_prefix}")
                self._write_agent_state()
                return
            if resp:
                log.warning(
                    "WineBridge: running agent on %s is outdated (got=%r expected=%s); killing",
                    info.sock_path,
                    resp.get("version"),
                    BRIDGE_VERSION,
                )
                self._kill_outdated_bridge(info.sock_path, client, client.peer_pid())
                return
            client.close()
            time.sleep(2.0)
        _debug_log(f"supervisor gone before the reader connected sock={info.sock_path}")

    def _wineserver_for(self, wine_cmd: str) -> str:
        """The wineserver binary belonging to the chosen wine command.

        ``wineserver`` is a host binary, not a Windows exe, so it cannot be
        run as ``<wine> wineserver``; it sits next to the loader (Proton:
        files/bin/wineserver). umu-run is a script — fall back to PATH.
        """
        sibling = os.path.join(os.path.dirname(os.path.abspath(wine_cmd)), "wineserver")
        if os.path.exists(sibling):
            return sibling
        return shutil.which("wineserver") or "wineserver"

    def _ensure_service(
        self, info: WineProcessInfo, wine_cmd: str, env: dict[str, str]
    ) -> str:
        """Register the agent as a Windows service inside this prefix (once).

        Returns "registered" when the prefix already carries the
        OrcaWineBridge service, "installed" when this call installed it (the
        caller then shuts the prefix down once so the registration commits),
        and "failed" when the service path is unavailable (agent not staged,
        wine command failed). There is no spawn fallback: the service is the
        bridge's one and only starter, so "failed" simply keeps the bridge
        down until the next window focus retries the install.
        """
        if _service_registered(info.wine_prefix):
            return "registered"
        sys32 = os.path.join(info.wine_prefix, "drive_c", "windows", "system32",
                             "wine-a11y-bridge.exe")
        syswow = os.path.join(info.wine_prefix, "drive_c", "windows", "syswow64",
                              "wine-a11y-bridge32.exe")
        if os.path.isfile(sys32):
            agent_win_path = "C:\\windows\\system32\\wine-a11y-bridge.exe"
        elif os.path.isfile(syswow):
            agent_win_path = "C:\\windows\\syswow64\\wine-a11y-bridge32.exe"
        else:
            _debug_log(f"service install skipped: agent not staged in {info.wine_prefix}")
            return "failed"
        cmd = [wine_cmd, agent_win_path, "--service-install", "--sock", info.sock_path]
        try:
            run = subprocess.run(cmd, env=env, capture_output=True, timeout=45)
        except (OSError, subprocess.SubprocessError) as error:
            _debug_log(f"service install failed prefix={info.wine_prefix} err={error!r}")
            return "failed"
        err_tail = (run.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        _debug_log(
            f"service install rc={run.returncode} prefix={info.wine_prefix} out={err_tail!r}"
        )
        if run.returncode != 0:
            log.warning(
                "WineBridge: service install failed in %s (rc=%s)%s",
                info.wine_prefix,
                run.returncode,
                f": {err_tail}" if err_tail else "",
            )
            return "failed"
        _SERVICE_CACHE[os.path.realpath(info.wine_prefix)] = True
        log.info("WineBridge: OrcaWineBridge service installed in %s", info.wine_prefix)
        return "installed"

    def _close_prefix(self, info: WineProcessInfo, wine_cmd: str, env: dict[str, str]) -> None:
        """Shut the WHOLE prefix down once so the service registration commits.

        Deliberate one-time cost per prefix (the user's design): the first
        time a prefix is bridged it installs the service and then closes the
        prefix — the running game ends, and its NEXT launch starts with the
        service already up, before the game. wineserver flushes its registry
        to system.reg on exit, which is what makes the CreateService entry
        durable; while the prefix stays open, an uncommitted registry entry
        could be lost.
        """
        log.warning(
            "WineBridge: closing prefix %s once to commit the service — relaunch the game",
            info.wine_prefix,
        )
        _debug_log(f"prefix close begin {info.wine_prefix}")
        self._clients.pop(info.wine_prefix, None)
        self._kill_supervisor(info.wine_prefix)
        shutdown_env = dict(env)
        shutdown_env["WINEPREFIX"] = info.wine_prefix
        try:
            subprocess.run(
                [wine_cmd, "wineboot", "--shutdown"],
                env=shutdown_env, capture_output=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            _debug_log(f"prefix close wineboot err={error!r}")
        try:
            subprocess.run(
                [self._wineserver_for(wine_cmd), "-k"],
                env=shutdown_env, capture_output=True, timeout=20,
            )
        except (OSError, subprocess.SubprocessError) as error:
            _debug_log(f"prefix close wineserver -k err={error!r}")
        _debug_log(f"prefix close done {info.wine_prefix}")

    def _launch_supervisor(
        self, info: WineProcessInfo, wine_cmd: str, env: dict[str, str],
    ) -> WineBridgeClient | None:
        """Start the Linux supervisor for this prefix — event-driven, no timeout.

        The supervisor owns the AF_UNIX socket (Linux-side only — the Orca
        extension is its only peer) and spawns the agents ITSELF as stdio
        pipe children (`wine <agent> --stdio`, the v0.9 transport) the
        moment the OrcaWineBridge service announces itself through its flag
        file inside the prefix. The service may start long before or after
        this supervisor does, so there is deliberately NO deadline anywhere
        (the old 15 s grace window that killed healthy waits is gone). This
        method does not block the focus event either: a daemon reader
        thread waits for the supervisor's READY line (emitted the moment
        the service flag appeared and the agents spawned) and connects the
        client then; the next window focus picks the connected client up
        through the cached-client / socket-probe paths. The service's
        diagnostic log inside the prefix is mirrored into the bridge log
        via --diag, so one file answers "why has nothing spawned yet".
        """
        proc = self._procs.get(info.wine_prefix)
        if proc is not None and proc.poll() is None:
            return None  # already up, reader already attached
        sys32 = os.path.join(info.wine_prefix, "drive_c", "windows", "system32",
                             "wine-a11y-bridge.exe")
        syswow = os.path.join(info.wine_prefix, "drive_c", "windows", "syswow64",
                              "wine-a11y-bridge32.exe")
        env = dict(env)
        env["WINELOADER"] = wine_cmd
        sock_cmd = [_SOCK_BIN, "--sock", info.sock_path,
                    "--wine", wine_cmd,
                    "--svc-flag", _svc_flag_path(info.wine_prefix)]
        if os.path.isfile(sys32):
            sock_cmd += ["--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"]
        if os.path.isfile(syswow):
            sock_cmd += ["--agent32", "C:\\windows\\syswow64\\wine-a11y-bridge32.exe"]
        if "--agent" not in sock_cmd and "--agent32" not in sock_cmd:
            _debug_log(f"launch skipped: no staged agent in {info.wine_prefix}")
            return None
        sock_cmd += ["--log", debug_log_path()]
        diag = _agent_diag_path(info.wine_prefix)
        if diag:
            sock_cmd += ["--diag", diag]
        try:
            # stdout is the supervisor's one-line READY channel; stderr
            # goes to the bridge log alongside the supervisor trace and
            # the wine/agent stderr the supervisor itself dup2's there.
            log_fh = open(debug_log_path(), "ab")
            proc = subprocess.Popen(
                sock_cmd, env=env,
                stdout=subprocess.PIPE, stderr=log_fh,
            )
            log_fh.close()
            self._procs[info.wine_prefix] = proc
            log.info("WineBridge: launched sock supervisor pid=%s wine=%s on %s "
                     "(stdio-pipe agents; event-driven wait for the service flag, "
                     "no timeout)", proc.pid, wine_cmd, info.sock_path)
        except OSError as error:
            log.warning("WineBridge: failed to launch supervisor: %s", error)
            _debug_log(f"launch popen-failed err={error}")
            return None
        reader = threading.Thread(
            target=self._supervisor_reader, args=(info, proc), daemon=True,
        )
        reader.start()
        return None

    def _kill_supervisor(self, prefix: str) -> None:
        """Terminate the supervisor (and its wine children) for a prefix."""
        proc = self._procs.pop(prefix, None)
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
        # Clear the socket and its flock so the next launch attempt cannot
        # be blocked by leftovers (a supervisor that died without cleanup,
        # or an flock the terminated process no longer released).
        try:
            sock_path = sock_for_prefix(prefix)
            os.unlink(sock_path)
        except OSError:
            pass
        try:
            os.unlink(sock_path + ".lock")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Event handling and presentation
    # ------------------------------------------------------------------

    def _on_wine_event(self, prefix: str, msg: dict[str, Any]) -> None:
        event = msg.get("event")
        if prefix != self._active_prefix:
            if event in ("focus", "foreground"):
                _, x_pid, x_cls = _get_x11_active_window_info()
                if _is_x11_wine_window(x_pid, x_cls):
                    self._active_prefix = prefix
                else:
                    return
            else:
                return

        if event == "controllerSpeak":
            text = msg.get("text")
            if isinstance(text, str) and text:
                GLib.idle_add(self._controller_speak, text)
            return
        if event == "controllerCancel":
            GLib.idle_add(self._controller_cancel)
            return
        if event == "controllerBraille":
            text = msg.get("text")
            if isinstance(text, str) and text:
                GLib.idle_add(self._controller_braille, text)
            return
        if event == "typedCharacter":
            ch = msg.get("ch")
            if isinstance(ch, str) and ch and self.settings.get("announce-typed-characters", default=True):
                GLib.idle_add(self._speak_typed_character, ch)
            return

        node = msg.get("node")
        if isinstance(node, dict):
            GLib.idle_add(self._present_event_text, str(event), dict(node))

    def _present_node(self, event: str, node: dict[str, Any], force: bool = False) -> None:
        """Present a node; safe to call from any thread."""
        if isinstance(node, dict):
            GLib.idle_add(self._present_event_text, str(event), dict(node), force)

    @staticmethod
    def _node_caret_key(node: dict[str, Any]) -> str:
        return "{}:{}:{}".format(
            node.get("hwnd"), node.get("idChild") or 0, str(node.get("itemHandle") or "0x0")
        )

    def _present_event_text(self, event: str, node: dict[str, Any], force: bool = False) -> bool:
        try:
            if event in ("valueChange", "stateChange", "nameChange", "caret") and self._last_focus_node:
                same = (
                    node.get("hwnd") == self._last_focus_node.get("hwnd")
                    and int(node.get("idChild") or 0) == int(self._last_focus_node.get("idChild") or 0)
                    and str(node.get("itemHandle") or "0x0") == str(self._last_focus_node.get("itemHandle") or "0x0")
                )
                if same:
                    self._last_focus_node = node
            if event == "focus":
                self._last_focus_node = node

            # Seed the caret tracker from every event that reports a stable
            # (unselected) caret — focus and the value/state updates that
            # follow typing. The very first arrow press after focus must
            # already read the crossed character, not fall back to a line.
            if event in ("focus", "valueChange", "stateChange"):
                caret = node.get("caret")
                if isinstance(caret, list) and len(caret) > 1 and caret[0] == caret[1]:
                    try:
                        if len(self._last_caret) > 64:
                            self._last_caret.clear()
                        self._last_caret[self._node_caret_key(node)] = int(caret[0])
                    except (TypeError, ValueError):
                        pass

            prev_caret = None
            if event == "caret":
                # Track the caret offset per control so a one-position move
                # (Left/Right) can read the single crossed character; anything
                # else falls back to line reading inside presentation.py.
                key = self._node_caret_key(node)
                prev_caret = self._last_caret.get(key)
                caret = node.get("caret")
                if isinstance(caret, list) and caret:
                    try:
                        if len(self._last_caret) > 64:
                            self._last_caret.clear()
                        self._last_caret[key] = int(caret[0])
                    except (TypeError, ValueError):
                        self._last_caret.pop(key, None)
                else:
                    self._last_caret.pop(key, None)

            text = format_node(node, event=event, verbosity=self._verbosity(), prev_caret=prev_caret)
            if not text:
                return False
            # A focused control tends to arrive twice (focus event, then the
            # state change the focus bit itself raises): identical text within
            # a breath is the same announcement coming back, and Orca reads
            # the control once. The refresh command passes force=True. Caret
            # events are exempt: each move is a deliberate user action, and
            # arrowing over "ll" in "hello" must say "l" twice.
            now = time.monotonic()
            if (not force and event != "caret"
                    and text == self._last_spoken_text and (now - self._last_spoken_at) < 0.8):
                return False
            self._last_spoken_text = text
            self._last_spoken_at = now
            if self.settings.get("speech-events", default=True):
                self.controller.speak_message_internal(text)
            if self.settings.get("braille-events", default=True):
                self.controller.display_message_internal(text)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("WineBridge: failed to present event %s", event)
        return False  # remove the GLib idle source

    def _speak_typed_character(self, ch: str) -> bool:
        try:
            if self._last_focus_node is None:
                return False
            # Enter (and its cousins "\r"/"\n") stays silent: echoing it only
            # makes Orca say "carriage return"/"line feed", while the caret
            # event already reads the new line. Non-printable characters in
            # general have no spoken form worth echoing here.
            if not ch.isprintable():
                return False
            if self.settings.get("speech-events", default=True):
                self.controller.speak_message_internal(ch)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("WineBridge: failed to echo typed character")
        return False

    def _controller_speak(self, text: str) -> bool:
        try:
            # Prism and the other controller clients compose their own strings;
            # they are passed through untouched.
            self.controller.speak_message_internal(text)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("WineBridge: controllerSpeak failed")
        return False

    def _controller_cancel(self) -> bool:
        try:
            self.controller.execute_command_internal("SpeechManager", "InterruptSpeech")
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("WineBridge: controllerCancel failed")
        return False

    def _controller_braille(self, text: str) -> bool:
        try:
            self.controller.display_message_internal(text)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("WineBridge: controllerBraille failed")
        return False
