# AGENTS.md — guidance for coding agents working on this repository

This file tells any automated agent (or new contributor) how the repo is
structured, how to build and test it, and which design decisions are already
settled — do not relitigate them without new evidence from the game logs or a
proven reference.

## What this repo is

An **Orca 51 user extension** (`extension/wine_bridge/`) that, whenever a
Wine/Proton window gets focus on Linux, launches a lightweight accessibility
bridge inside that Wine prefix and translates Win32/MSAA/UIA/NVDA-Controller/
SAPI 5 calls into native Orca speech and braille. It is a port of the
`linda-wine-bridge` NVDA add-on. The Windows side ("agents") are mingw-w64
executables under `wine-agent/`; the Linux side is `wine-a11y-sock`, an
AF_UNIX supervisor that spawns the agents and relays JSON IPC to Orca.

The proven reference implementation this port mirrors is the **BlindGameTalk
(Crosstalk) stand-in**: it ships `build/x64/nvda.exe` + `uiautomationcore.dll`
and nothing else — no slave, no client DLLs. When in doubt about a detection
behaviour, match that reference.

## Layout

- `wine-agent/wine_a11y_bridge.c` — the agent itself: fake NVDA window
  (`wxWindowClassNR`/"NVDA"), `SPI_SETSCREENREADER`, control reads, focus
  events, JSON-over-stdio IPC.
- `wine-agent/bridge_nvda_rpc.c` + `wine-agent/idl/nvdaController.idl` +
  `wine-agent/nvdaController{,_s,_s_x86}.c/.h` — the NVDA Controller RPC
  server and its widl-generated stubs.
- `wine-agent/wine_a11y_hook.c`, `wine_sapi_tts.c`, `wine_uia_proxy.c` — the
  hook DLL, the SAPI 5 engine, and the `uiautomationcore.dll` proxy.
- `wine-agent/wine_a11y_sock.c` — Linux supervisor; spawns both agents,
  fans requests out, relays events.
- `wine-agent/nvda_controller_client.c` — the old `nvdaControllerClient`
  shim; **kept for reference, NOT built**.
- `extension/wine_bridge/` — the Orca extension (Python): detection, deploy,
  IPC client, Orca presentation.
- `tests/` — unit tests (no Wine needed) + Wine e2e rigs.

## Settled design decisions (do not undo without new evidence)

1. **The Controller RPC server lives ONLY in the 64-bit agent.** Real NVDA
   hosts the controller interfaces in `nvda.exe` and 32-bit clients reach
   them through bitness-agnostic `ncalrpc`. The 32-bit (WoW64) agent is
   compiled with `-DAGENT_NO_RPC` and links `AGENT32_SRCS` (no
   `bridge_nvda_rpc.c`, no 32-bit stub). It keeps every other duty: WoW64
   hooks, control reads, UIA/MSAA, SAPI.
2. **The server serves ONLY the public `NvdaController`/`NvdaController2`/
   `NvdaController3` interfaces** — the ones client libraries
   (`nvdaControllerClient.dll`, Tolk, SRAL, Prism) connect to. NVDA's
   `NvdaControllerInternal` (the in-process control interface between
   `nvda.exe` and `nvda_slave.exe`) is deliberately never served.
3. **No `nvdaControllerClient32/64.dll` build or deployment.** Controller
   clients reach the agent's RPC server directly over `ncalrpc`; the
   reference ships no client DLLs. `nvda_controller_client.c` stays in the
   tree for reference only.
4. **No `nvda_slave.exe`.** Real NVDA's slave is an on-demand helper driving
   `NvdaControllerInternal`; the reference has none, and process-list scans
   look for `nvda.exe`. Only the 64-bit agent is deployed/launched as
   `nvda.exe`; the 32-bit agent runs under its own name
   (`wine-a11y-bridge32.exe`).
5. **The 32-bit agent stays.** WoW64 games (32-bit processes) can never be
   read by a 64-bit agent; the pair runs side by side, ownership decided per
   window with `IsWow64Process`.
6. **The widl stubs are committed.** The regular build must not depend on a
   host widl; only `./build.sh widl` regenerates them (after changing the
   IDL), for both bitnesses so the 32-bit stub stays in sync.
7. **Starting Orca never starts Wine.** The one-time default-prefix
   preflight ran `wine` against `~/.wine` while Orca was coming up, which
   booted the prefix all by itself — that is gone on purpose. The start
   mechanism mirrors the Linda add-on: the watcher tracks focus only, and
   the agents join a prefix the moment one of its windows gets focus (its
   prefix is provably up then). `Orca+Shift+W` is a plain on/off toggle of
   the whole bridge — launching agents is never bound to a keypress. Do
   not reintroduce any startup
   preflight or anything else that runs Wine before a Wine window exists.
8. **The full game environ is forwarded, never reconstructed or
   whitelisted.** `wine_env._forward_env` clones EVERY variable of the
   focused process's environment (plus ancestors) and hands it to the
   supervisor and the deploy commands — the agent joins the running
   wineserver session, so its env must be the env that session runs under.
   Exactly three prunes: `LD_PRELOAD`/`LD_AUDIT` (overlay/anti-cheat glue),
   `WINESERVERSOCKET` (a raw fd number meaningful only inside the loader's
   own children; inheriting it makes ntdll die instantly with
   `Bad server socket <fd> : Bad file descriptor`), and `WINESERVER`/
   `WINELOADER`/`WINEDLLPATH` values whose paths do not exist on the host
   (pressure-vessel container paths). The wine binary comes from the
   authoritative `/proc/<pid>/exe` link first (`_map_loader_exe` maps a
   Proton `-preloader` to its sibling `wine`), env resolution second. The
   supervisor prints one `READY` line on stdout when its socket is bound
   and children are spawned; `_wait_agent_ready` blocks on that single
   event (or stdout EOF when the supervisor left) — there is NO timed
   polling loop anywhere in the launch path. Do not reintroduce whitelists,
   `repair_agent_launch_env` call sites, connect-retry loops, or a fallback
   to the system wine against Proton prefixes. This single mechanism covers Steam/Proton, Epic (via
   Heroic/Legendary), Heroic, Lutris, Bottles, and CrossOver: the system
   wine cannot target any of their prefixes, and each launcher's wine needs
   its own WINEDLLPATH/WINESERVER. `LD_PRELOAD` is deliberately NOT forwarded
   (Steam-overlay/anti-cheat glue must not attach to the native supervisor).
   Do not replace this with a hand-built env or a fallback to the system wine —
   both silently break every foreign launcher. `WINELOADER` is resolved
   against the process's own PATH when bare; WINEPREFIX is derived from
   STEAM_COMPAT_DATA_PATH/pfx (Proton) or ~/.cxoffice/<CX_BOTTLE>/ (CrossOver)
   when absent; CrossOver's wine binary is found via <CX_ROOT>/bin/wine and
   the /opt/cxoffice/bin/wine well-known locations; and the parent-process
   tree is walked when the focused process itself lost the Wine variables —
   keep all of these behaviours.
9. **Flatpak launchers are a known limitation, not a silent failure.** A
   flatpak'd launcher runs its wine under `/app/...`, invisible from the
   host, so the supervisor cannot exec `WINELOADER`. The prefix path is
   still host-accessible (flatpak HOME maps to ~/.var/app/<id>/ on the host).
   Document this honestly (the status report surfaces `Flatpak Wine`) and
   tell users to install the launcher natively; do not invent a host→flatpak
   path translation for the wine binary.

## Build / test / package

```sh
./build.sh build      # agents + hook/sapi/uia DLLs + Linux supervisor
./build.sh test       # python unit tests (+ sock routing); e2e when wine+xvfb exist
./build.sh package    # builds, then zips extension/wine_bridge -> orca-wine-bridge.zip
./build.sh widl       # regenerate the widl stubs (needs mingw-w64-tools)
./build.sh clean      # also wipes retired artifacts (nvda_slave.exe, client DLLs)
```

- Compilers: `x86_64-w64-mingw32-gcc` AND `i686-w64-mingw32-gcc` (the 32-bit
  agent is still built) plus host `gcc`. Portable/relocated toolchains need
  `MINGW_SYSROOT_64` / `MINGW_SYSROOT_32`.
- 64-bit agent compile includes `-I.` because the widl stub includes its
  header as `wine-agent/nvdaController.h` (mirrors the `-H` path), and
  `-Wl,--allow-multiple-definition` (mingw ships `IID_IAccessible` twice).
- 32-bit DLL builds need `-Wl,--kill-at` (stdcall name decoration).
- `BRIDGE_VERSION` (auto-generated `bridge_version.py`) is a sha256 of the
  agent sources + IPC headers + RPC inputs. It must stay derived from that
  hash so the extension can kill outdated agents. The hash covers the 64-bit
  RPC stub; the client shim and the 32-bit stub are not part of it.

## Deploy rules (extension `__init__.py`)

- SAPI engine under ONE name (`wine-sapi-tts.dll`) in both `system32` and
  `syswow64`, one CLSID registration pointing at the `system32` path. Never
  write `Wow6432Node` keys — on Wine that flips the whole 32-bit view of
  `HKLM\Software`.
- Agents mirrored into `system32` (64-bit) / `syswow64` (32-bit); the 64-bit
  agent additionally as `nvda.exe` in `system32`.
- Retired artifacts (`nvda_slave.exe`, `nvdaControllerClient32/64.dll`,
  per-bitness `wine-sapi-tts64/32.dll`) are removed from prefixes on deploy —
  keep adding retired names to that stale-cleanup list, never ship them again.

## Orca extension rules (Orca 51+)

- Install path: `~/.local/share/orca/extensions/wine_bridge/`; approval via
  `orca --approve-extension wine_bridge` (or Preferences → User Extensions).
- ANY change to the extension's files invalidates the approval — a rebuild
  always requires a re-approve before Orca loads it. Say so in release notes.
- Extension keyboard shortcuts that collide are left unbound; the extension
  must still load fine without any shortcuts.

## Testing expectations

- `python3 tests/test_extension_unit.py` must pass before every commit; it
  covers deploy layout (including stale-name removal) and presentation.
  `python3 tests/test_proton_env.py` and `python3 tests/test_launcher_env.py`
  must pass too; they lock in the launcher env-forwarding, WINELOADER
  resolution, STEAM_COMPAT_DATA_PATH prefix derivation, CrossOver
  (CX_BOTTLE/CX_ROOT) detection, the parent-process env walk, and launcher
  identification.
- `tests/test_bridge_e2e.py` runs under `wine` + `xvfb-run` when available;
  skipping it on CI-less sandboxes is acceptable, but never skip the unit
  tests.

## Release process

1. Commit to `main`, tag `vX.Y.Z`, push both.
2. `./build.sh package` → `orca-wine-bridge.zip`.
3. Create the GitHub release for the tag and upload `orca-wine-bridge.zip`
   as the asset. Release notes must mention: what changed, that re-approval
   (`orca --approve-extension wine_bridge`) is needed after upgrading, and
   that old prefixes get the retired files cleaned on next deploy.
