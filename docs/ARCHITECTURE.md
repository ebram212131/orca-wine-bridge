# Architecture and technical notes

The full technical detail behind the [user README](../README.md): capabilities, design decisions, launcher support, troubleshooting, and tests.

**Wine/Proton accessibility bridge for the [Orca screen reader](https://orca.gnome.org), built as an Orca 51 user extension.**

This is a port of the [`linda-wine-bridge`](https://github.com/ashu-choudhury/linda-wine-bridge) NVDA add-on (written for the Linda screen reader) to the **Orca 51 user-extension API** (`docs/user-extensions.md` in the Orca source tree). The bridge starts together with Orca but **never starts Wine itself**: no preflight, nothing is run inside `~/.wine` (or any other prefix) while Orca is coming up. It copies the start mechanism of the original Linda add-on one to one: the watcher tracks the focused window, and the moment a Wine or Proton window gets focus — so its prefix is already up — the lightweight accessibility bridge starts inside that prefix automatically, translating Win32, MSAA, UI Automation, NVDA Controller, and SAPI 5 speech calls into native Orca speech and braille.

> **Linux only.** Do not install this on Windows, and do not install the original Linda add-on and this extension side by side expecting both to work at once — they are alternative front-ends for the same bridge protocol (this port uses `orca-wine-*.sock` instead of `linda-wine-*.sock`).

## Capabilities

Same as the original add-on:

- **Zero-configuration detection** of focused Wine/Proton windows on X11 and XWayland (Wine under Wayland sessions runs through XWayland by default), with `WINEPREFIX` inspection via `/proc`.
- **Standard Windows controls**: buttons, checkboxes, radio buttons, edit/rich-edit fields, combo boxes, list views, tree views, tab controls, sliders, progress bars, spin buttons, status bars, links, and dialogs.
- **Linda-grade control reading** (ported from the official Linda wine bridge's walker): every focused control is UIA-enriched unconditionally — toggle/selection/expand-collapse state, `AcceleratorKey`, `FullDescription`/`HelpText` (description fallback), `PositionInSet`/`SizeOfSet`/`Level` (set-position gaps) and `IsPassword` arrive even when MSAA already had a name. Presentation speaks description and shortcut at every verbosity, NVDA-style negative states ("not checked" / "not selected"), the role/state tables cover the full oleacc + UIA ControlType space (menu button, drop down button, title bar, IP address, outline button, header/header item, ...), web content hosts (`Internet Explorer_Server`, `Chrome_RenderWidgetHostHWND`) read as a document, and every node carries the title of its nearest `#32770` ancestor so the extension announces the dialog once per dialog (NVDA focus chain). An empty edit field announces its label instead of silence.
- **Menus, caret & typed-character echo**: full menu reading (item names, keyboard shortcuts, submenu/checked/disabled states, position and count inside the menu, owner window title — the wine-access menu protocol), menu bar/context menu tracking, character-by-character reading of Left/Right arrow moves in edit controls (with line reads for bigger jumps), and typed-character echo (`WM_CHAR`).
- **32-bit & 64-bit support**: deploys both WoW64 and 64-bit DLLs into the prefix (`syswow64` / `system32`), runs **two agents side by side** — the 64-bit `wine-a11y-bridge.exe` serves 64-bit processes, the 32-bit `wine-a11y-bridge32.exe` serves WoW64 ones (a 64-bit process can neither load a 32-bit hook DLL nor reliably read a 32-bit window's controls, so each agent owns its own bitness) — and registers the SAPI engine once for both bitnesses (see *SAPI 5 on WoW64* below).
- **NVDA Controller RPC server** (NVDA's own `NvdaController`/`NvdaController2`/`NvdaController3` interfaces, compiled from NVDA's IDL with widl): audio games using the NVDA Controller protocol speak and output braille directly through Orca. No client DLL is deployed — controller clients reach the server over `ncalrpc` directly, exactly the way the proven BlindGameTalk reference works (it ships `nvda.exe` only, no client DLLs). The agent also carries the BlindGameTalk stand-in behaviour — the hidden `wxWindowClassNR`/"NVDA" window and the system screen-reader flag that Tolk/SRAL-style engines probe for — so those engines trust the controller. Only the **64-bit agent** hosts the RPC server (the way real NVDA's `nvda.exe` does); 32-bit clients reach it through bitness-agnostic `ncalrpc`.
- **UIA notification backend** (`wine-uia-proxy32/64.dll`, installed as the prefix's `uiautomationcore.dll`): programs that announce through UI Automation — **Prism** among them — have their `UiaRaiseNotificationEvent` text, live-region changes and system alerts spoken by Orca, with the interruption semantics each notification asks for. The proxy also mends Wine's `RpcMgmtInqIfIds`/`RpcIfIdVectorFree` stubs in-process, so Prism 0.18.2+ can discover the NVDA controller interfaces and enable its NVDA backend at all.
- **SAPI 5 speech forwarding** (`wine-sapi-tts.dll`, same name in `system32`/`syswow64`): registers a SAPI 5 `ISpTTSEngine` COM voice inside the prefix so Windows apps using SAPI 5 speak through Orca.
- **Local socket IPC only**: per-prefix Linux `AF_UNIX` socket (`$XDG_RUNTIME_DIR/orca-wine-*.sock`) — no TCP/UDP ports.

## Requirements

- **Orca 51.0 or later** (the first version with the user-extension API).
- Linux with **Wine** (or Proton/Steam/Lutris/Heroic prefixes), `xprop` (in `x11-utils` / `xorg-xprop`).

## Installation

### From the release package

1. Download `orca-wine-bridge.zip` from the [Releases](../../releases/latest) page.
2. Unzip it into the Orca extensions folder:
   ```sh
   unzip orca-wine-bridge.zip -d ~/.local/share/orca/extensions/
   ```
3. Approve the extension (Orca 51 requires explicit user approval for security):
   ```sh
   orca --approve-extension wine_bridge
   ```
   Alternatively, open Orca Preferences → **User Extensions** and approve `wine_bridge` there (this is the recommended way, and it also lets you enable/disable it later).
4. Restart Orca. When Orca is ready you will hear **"Wine accessibility bridge active."** The bridge is running and watching, but it never starts Wine itself: starting Orca does not bring `~/.wine` (or any prefix) up. The moment a Wine window gets focus — its prefix is already up then — the agent starts inside that prefix automatically and Orca begins announcing the application's controls. Orca+Shift+W simply toggles the whole bridge on and off ("Wine accessibility bridge enabled/disabled.").

### From source

```sh
./install.sh          # copies extension/wine_bridge into ~/.local/share/orca/extensions and approves it
```

Or build everything (requires `gcc-mingw-w64-x86-64`, `gcc-mingw-w64-i686`, `zip`):

```sh
./build.sh build      # compile the 64-bit agent (hosts the Controller RPC server), the 32-bit agent, and the Linux supervisor
./build.sh install    # install into ~/.local/share/orca/extensions/wine_bridge and approve
./build.sh test       # unit tests; plus Wine end-to-end tests when wine + xvfb-run are available
./build.sh package    # create orca-wine-bridge.zip
./build.sh clean
```

If you change anything inside `extension/wine_bridge/`, Orca will detect the new SHA256 hash and ask you to re-approve the extension.

Portable/relocated mingw toolchains (for example the Debian `gcc-mingw-w64-*`
`.deb` packages extracted without root) bake in an unreachable default
sysroot. Point the build at their target directories explicitly:

```sh
MINGW_SYSROOT_64=<prefix>/usr/x86_64-w64-mingw32 \
MINGW_SYSROOT_32=<prefix>/usr/i686-w64-mingw32 \
./build.sh build
```

On a normal distro install no environment variables are needed.

## Announcements read like Orca's own

Wine/Proton controls announced through the bridge's MSAA/UIA events follow Orca's focus style:

- **Never "focused".** The control that gains focus is announced as "name, role" ("OK, push button") — the way Orca reads native controls. The focus bit travels on every focused node and on the state change it raises, so the word is filtered everywhere, and the agent swallows state changes that only move the focus bit (those are the focus story told twice).
- **No double role.** Programs that name their controls "Hello button" or "Sound check box" are read once — "Hello button" — not "Hello button, push button".
- **No re-reading of the next button.** Tabbing used to read the old control again (its focus bit dropped) and the new one twice; identical announcements within a moment are collapsed, while genuinely different controls still each get their one announcement. The `refresh_wine_focus` command always announces.
- **Dialog labels speak clean.** A `#32770` dialog whose MSAA description is built from its static labels ("Look in: File name: Files of type:") strips the accelerator ampersands first — Open and Save As no longer read "ampersand-in".
- **One combo announcement.** Wine fires `OBJECT_FOCUS` for a combo's inner Edit and again for the wrapping `ComboBoxEx32` with the same accessible name ("*.txt" twice); the duplicate is dropped when the new focus window and the last announced one are ancestor/descendant of each other with the same MSAA name within 250 ms — the file-name edit of the Open/Save dialogs is announced once, like on Windows.
- **No value-change echoes.** Wine re-fires `EVENT_OBJECT_VALUECHANGE` several times for one logical change (notepad's editor blasts an identical burst at startup); a value change whose payload is byte-identical to the previous one is swallowed, so a real change still reaches Orca exactly once.

Text that Prism and the other controller clients compose themselves ("controllerSpeak") is the program's own wording and passes through untouched.

## The NVDA stand-in window (BlindGameTalk behaviour)

Programs that speak through NVDA do not always call the controller RPC right away: Tolk, SRAL and several engines first probe for NVDA itself — `FindWindow(L"wxWindowClassNR", L"NVDA")` — and read the system screen-reader flag, and skip speech when neither is there. While the bridge runs, the agent keeps a hidden, never-shown top-level window with exactly that class and title (a message-only window would be invisible to `FindWindow`, so it is a real top-level window, `WS_EX_TOOLWINDOW`, zero-size — the way the BlindGameTalk stand-in does it) and sets `SPI_SETSCREENREADER` for its lifetime, clearing both on shutdown. The controller RPC additionally listens on all three endpoint names NVDA-style clients derive: `NvdaCtlr.<session>.<desktop>`, `NvdaCtlr.<session>.Default`, and the bare `NvdaCtlr`.

## NVDA's own interfaces, compiled with widl

The controller RPC server is no longer built from a hand-written interface table: `wine-agent/idl/nvdaController.idl` is NVDA's own `nvdaHelper/interfaces/nvdaController/nvdaController.idl` (NvdaController, NvdaController2, NvdaController3 — every interface every `nvdaControllerClient.dll` was built from, and the only interfaces such client libraries talk to; NVDA's `NvdaControllerInternal`, the in-process control interface between `nvda.exe` and `nvda_slave.exe`, is deliberately NOT served), compiled by Wine's MIDL compiler `widl` into the real server stubs (`nvdaController.h` + `nvdaController_s.c`), which are linked into the **64-bit agent only** — the way real NVDA hosts the controller RPC in `nvda.exe` and 32-bit clients reach it through bitness-agnostic `ncalrpc`; the 32-bit agent (`-DAGENT_NO_RPC`) runs without it. The generated stubs carry the genuine MIDL server-info and NDR proc format strings, so Wine's rpcrt4 dispatches `testIfRunning`, `speakText`, `cancelSpeech`, `brailleMessage`, `getProcessId`, `speakSsml` and `isSpeaking` exactly as it does for real NVDA — the hand-built table this file once served made Wine's rpcrt4 reject the very call clients use to probe for NVDA, which is what made programs fall back to SAPI. The only changes against NVDA's IDL are the two NvdaController2 procedures widl cannot compile (`setOnSsmlMarkReachedCallback`, whose parameter is a function pointer, and the `[callback]` `onSsmlMarkReached`); both come after `getProcessId` and `speakSsml`, so every procedure number a client sends is unchanged. Regenerate the stubs after touching the IDL with `./build.sh widl` (needs the `mingw-w64-tools` package). The untouched originals from the NVDA tree (LGPL 2.1; the other interface IDLs, GPL, are there for reference only) live in `wine-agent/idl/nvda-reference/`.

Besides the window and the RPC probe, games may look for NVDA in the process list. The build therefore also installs the 64-bit agent as `nvda.exe` — the process name real NVDA runs, and the only one the BlindGameTalk reference ships (its `build/` has no `nvda_slave.exe`) — into the prefix's `system32`, and the agent launches under that name, so WMI and Toolhelp32 scans see exactly what they see with the reference. Real NVDA's other process, `nvda_slave.exe`, is an on-demand helper that drives `NvdaControllerInternal`; it is neither a detection signal nor shipped here, and the 32-bit agent keeps running under its own name.

## Character-by-character reading and WoW64

- **Arrow reads.** Left/Right (and any pure navigation key) poll the focused edit control shortly after the key, comparing `EM_GETSEL` offsets; a one-position move reads the single crossed character ("l", "space", "star"), a bigger jump reads the line the caret landed on, and a shifted move reads the selection. Because Wine delivers key messages and cross-process answers with noticeable latency, the agent keeps polling (~200 ms) until the caret actually moved before giving up — the first poll no longer races the caret move. Space/Tab/Enter stay silent there (the typed-character echo covers Space; Enter is deliberately silent; Tab moving focus is announced by the focus event).
- **Full menu reading.** The hook DLL reads menus inside the application's own process — Wine does not expose another process's `HMENU` contents — following the [wine-access](https://git.stormux.org/storm/wine-access) menu protocol (LGPL-2.1-or-later): every `WM_MENUSELECT` carries the item name (ampersands stripped, shortcut split off at the tab), the keyboard shortcut (`Ctrl+O`), the submenu / checked / disabled flags, the one-based position and non-separator count inside the current menu (popups are identified by position, commands by ID; separators are skipped, disabled items included), and the owner window title as context. `WM_EXITMENULOOP` and the `WM_MENUSELECT` 0xFFFF sentinel both mark the close, and the agent swallows the duplicate within 150 ms before restoring the standard-control focus. Only the foreground application's menus are announced — a background window's `WM_MENUSELECT` never steals the speech. Menubar items announce with the popup-menu role and `hasPopup` ("File, menu, 1 of 4"), submenu items likewise ("Advanced, menu, 2 of 2"), and every item carries "N of M" plus the shortcut and owner title in detailed verbosity.
- **WoW64 hooking.** 64-bit hook DLLs never load into 32-bit processes, so each agent installs the hooks of its own bitness directly: the 64-bit agent loads `wine-a11y-hook.dll`, the 32-bit agent loads `wine-a11y-hook32.dll` (both sit beside the agent executables). Without the 32-bit half, WoW64 games would get no typed-character echo, no caret reads, and no menu reads at all.

## Two agents, one prefix

Wine (and Proton) prefixes run programs of two bitnesses at once: a 64-bit process cannot load a 32-bit hook DLL, and reading a 32-bit window's controls from a 64-bit process through MSAA/UIA under Wine gives garbled or empty results — and the mirror image for 32-bit reading 64-bit. The supervisor therefore runs a pair of agents side by side, each compiled for its own bitness:

- `wine-a11y-bridge.exe` (64-bit) — owns every 64-bit process; loads `wine-a11y-hook.dll`.
- `wine-a11y-bridge32.exe` (32-bit, WoW64) — owns every WoW64 process; loads `wine-a11y-hook32.dll`. On a 32-bit-only Wine it is the only agent and owns everything.

Ownership is decided per window with `IsWow64Process` on the owning process: WinEvent-hook events, `getFocus`, and every window-addressed command are answered only by the agent that owns the window's bitness; the other stays silent so no garbled reading ever reaches Orca. Each agent keeps its own message-window class, shared-memory ring pair, and single-instance mutex (the in-process helpers — hook DLL, UIA proxy, SAPI engine — prefer their own bitness's pair and fall back to the other agent's when only it runs; the ring layouts are pointer-free and identical in both bitnesses, so this cross-over is safe).

**Hash-checked deploy.** Every copy into the prefix (agents, hook DLLs, SAPI engine) is decided by the file's **SHA-256 content hash**, not its size or existence: if the copy already in the prefix hashes differently from the shipped file — an older build, a corrupted copy, even one with the exact same byte size — it is removed and replaced with the new version on the next deploy, and the SAPI DLL's replacement re-runs `regsvr32`. Identical hashes skip the copy entirely, so a healthy prefix is never rewritten.

Both agents carry the BlindGameTalk stand-in behaviour (the hidden "NVDA" window and the screen-reader flag), so whichever survives keeps the probes satisfied. On the Linux side, `wine-a11y-sock` fans every request out to both agents and relays the first response per request id — a held `null`-node answer gives the owning agent's real node a short grace window to overtake it — while events from both stream through to Orca. Starting Orca never starts Wine: like the Linda add-on, the agents come up only once a prefix is provably up — the moment one of its windows gets focus — so bringing `~/.wine` up is always the user's own doing, and the agent joins the prefix as soon as it exists.

## SAPI 5 on WoW64

Wine shares the registry between bitnesses (server-side `Software\Classes` is a Wow64 *shared* key) and redirects every `system32` path a 32-bit process touches to `syswow64` — the same mechanism Windows uses for its own DLLs. The SAPI engine therefore ships under **one name** (`wine-sapi-tts.dll`) in both directories with a single CLSID registration pointing at `C:\windows\system32\wine-sapi-tts.dll`: 64-bit apps load the real `system32` file, 32-bit apps transparently receive the `syswow64` copy through the redirect. Older releases deployed per-bitness names (`wine-sapi-tts64.dll`/`wine-sapi-tts32.dll`); those files and their registrations are cleaned up automatically on the next deploy. Writing `Wow6432Node` keys is deliberately avoided — on Wine, merely creating that subkey flips the whole 32-bit view of `HKLM\Software`.

## The UIA notification backend (Prism support)

Wine's `UiaRaiseNotificationEvent` is a stub that drops events, and Wine has no cross-process UIA event path, so no outside process can hear a program's UIA announcements. The extension therefore deploys an in-process proxy, following the BlindGameTalk layout:

- Wine's own `uiautomationcore.dll` is kept beside the proxy as `wine_bridge_realuia.dll`; the proxy takes its place and forwards every call it does not intercept there (see `wine_uia_proxy.def`). The `native,builtin` DllOverride makes Wine prefer the proxy but fall back to the builtin should the native load ever fail.
- The proxy intercepts `UiaRaiseNotificationEvent` (notification text; "most recent" processing cancels current speech first, and an empty string with that processing is how clients say "stop"), `UiaRaiseAutomationEvent` for live-region changes and system alerts (their text lives in the element's name), and `UiaClientsAreListening` (true while either agent runs — checked against the stand-in "NVDA" window and both agents' message windows, mirroring the BlindGameTalk reference).
- Because `prism.dll` imports `uiautomationcore.dll`, the proxy is loaded inside every process that uses Prism — before Prism's own code runs — and patches Wine's `RpcMgmtInqIfIds`/`RpcIfIdVectorFree` stubs for the `NvdaCtlr` endpoint, which is exactly the check Prism (0.18.2+) performs before enabling its NVDA backend. The patch is retried on the proxy's first UIA call too, in case `rpcrt4.dll` was not yet mapped when `DllMain` ran. With the bridge's NVDA Controller RPC server answering, Prism's strings then reach Orca untouched.
- Deployment is skipped safely when Wine has no `uiautomationcore.dll` to mirror in a directory.

## No service anywhere — the agents spawn before the game

There is NO Windows service in this design — and no manual start path of any kind. The race that trusting a service creates is gone by construction: Wine's `services.exe` does not reliably auto-start a registered service on every wineserver boot (under Proton it sometimes ran the bridge, sometimes not — a bridge that trusts it goes into the well), so the ONLY starter left is the Linux supervisor's spawn, which is deterministic:

- **One starter: the supervisor's spawn, before the game.** The extension launches the Linux supervisor (`wine-a11y-sock`) the moment a prefix window gets focus — BEFORE the game's UIA clients exist — and the supervisor binds its AF_UNIX socket (Linux-side only, the Orca extension is its only peer) and IMMEDIATELY spawns the agents as stdio pipe children (`wine <agent>.exe --stdio`, `pipe2 + fork + dup2 + execvp` — exactly the v0.9 transport that worked on every Wine and Proton): requests travel into the agent's stdin, responses and events come back from its stdout. Nothing inside Wine ever touches the socket — no AF_UNIX inside ws2_32 (upstream Wine has none), no raw syscalls from a PE process, no transport probing. `READY` is emitted the moment the children are spawned, and the extension's reader connects then.
- **The agent refuses any other start — verified by protocol.** The supervisor's first words over each child's stdin are a `hello` line, and the agent runs ONLY after reading and verifying it: a leftover `services.exe` registration from an older version (a detached start has no stdin at all), an explorer double-click, a `</dev/null` hand run, or a hand launch from a terminal — all exit at once, before they can race the real agent for the single-instance mutex or the prefix's UIA hooks. The handshake also does not care what handle type wine reports for the spawn pipes, so it keeps working on wine builds that map them to an exotic type — the failure mode of the old GetFileType-only check (the reported `stdin type=2` exits). No duplicate agents, no races, ever.
- **Legacy cleanup, once per prefix.** A prefix that still carries the pre-0.14 `OrcaWineBridge` service registration (read straight from `system.reg` — cheap and wine-free) gets it deleted once through the live registry (`wine reg delete "HKLM\System\CurrentControlSet\Services\OrcaWineBridge" /f`), together with the stale `orca-bridge-svc.flag` announcement file, so `services.exe` can never start strays from it again.
- **Auto-stop when the game closes**: the prefix-idle watcher runs inside each stdio agent; when nothing but Wine's own system processes remain (the bridge agents are on the allow list) for three consecutive scans (after a 60 s boot grace), the agent exits — the supervisor sees the pipes close, reaps it, and with no children left it exits too, so `wineserver` exits and the Proton prefix can shut down cleanly. This is deliberate: a background bridge must never keep a Steam prefix alive after the game is closed.
- **The agents run where the games run**: they are ordinary `wine` children of the Linux supervisor, spawned from the user's session — the hidden NVDA window (`wxWindowClassNR` / `NVDA`) that Tolk, SRAL and friends probe with `FindWindow`, the message window, the hooks and the UIA client all live on the interactive desktop naturally, no window-station tricks needed. The supervisor spawns the 64-bit agent from `system32` and, when `syswow64` exists, the 32-bit agent too, so both bitnesses stay hooked; on a 32-bit-only Wine only the 32-bit agent is spawned, and it serves everything.
- **First launch works immediately.** There is no install step and no one-time prefix shutdown: the bridge comes up on the very first focus, in every prefix type alike (plain Wine, Steam/Proton, UMU, Bottles, Lutris, CrossOver).

## Commands

All commands appear in Orca Preferences → Keybindings under the **Wine Bridge** group. Default bindings (they are left unbound if they conflict with something you use — rebind them in preferences):

| Command | Default key | Action |
| --- | --- | --- |
| `open_agent_manager` | Insert+Ctrl+Shift+W | Opens the Agent Manager window: every running bridge agent with a check box — rename the selected one, or close selected / all agents. |
| `toggle_wine_bridge` | Orca+Shift+W | Simply toggles the whole bridge on and off. Agents themselves are launched only when a Wine window is focused — never on keypress alone. |
| `report_wine_bridge_status` | Orca+Shift+B | Announces bridge state, agent connections, agent version, active prefix, and whether the focused window is Wine. |
| `refresh_wine_focus` | Orca+Shift+F | Re-reads the focused control from the agent and announces it again. |

### The Agent Manager

**Insert+Ctrl+Shift+W** opens the Agent Manager (`agent_manager.py`, a separate GTK window). It lists every running bridge agent — one per prefix, under the friendly name you gave it (hover a row for the prefix path and supervisor pid) — with **Rename**, **Close Selected**, **Close All** and **Refresh**. The agents it lists are the ordinary `wine` children the Linux supervisor spawns itself the moment its socket binds — before the game's UIA clients exist; there is no Windows service anywhere. **Close Selected / Close All** send a `quit` to the selected agents' supervisor sockets: the supervisor fans it to the agents it spawned, they answer `{"id":1,"ok":true}` and exit, and the supervisor exits once no children are left. Focusing a window of that prefix again simply starts a fresh supervisor + agents. For tooling, the supervisor also answers a `listAgents` command from its own child table (bitness + pid of every spawned agent), so the live inventory is exact even when an agent is wedged and cannot answer for itself.

## Settings

Open **Orca Preferences → User Extensions → Wine Bridge → Settings** (Orca's generated dialog). Settings are stored per profile in dconf under
`/org/gnome/orca/default/extensions/wine-bridge/settings`, e.g.:

```sh
dconf read /org/gnome/orca/default/extensions/wine-bridge/settings
dconf write /org/gnome/orca/default/extensions/wine-bridge/settings \
  "{'verbosity': <'detailed'>, 'announce-typed-characters': <false>}"
```

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Master switch for the bridge (toggle with Orca+Shift+W). |
| `x11-watcher` | `true` | Use the `xprop -root -spy` active-window watcher. |
| `speech-events` | `true` | Speak Wine application events. |
| `braille-events` | `true` | Display Wine application events on the braille display. |
| `announce-typed-characters` | `true` | Echo characters typed in Wine edit fields. |
| `launch-agents` | `true` | Allow launching/updating bridge agents in Wine prefixes. When off, the extension only attaches to already-running agents. |
| `verbosity` | `"brief"` | `"brief"` or `"detailed"` (detailed adds descriptions, shortcuts, selection sizes, and focusability). |
| `default-wine-prefix` | `"~/.wine"` | Prefix used when `WINEPREFIX` cannot be discovered from the focused process. |

The environment variable `ORCA_WINE_BRIDGE_SOCK` overrides the socket path completely.

## How the port differs from the Linda/NVDA add-on

The bridge agent binaries (`wine-a11y-bridge.exe`, `wine-a11y-sock`, the NVDA Controller and SAPI 5 DLLs, and the hook DLLs) are **unchanged** — they are built from the same `wine-agent/` C sources. What was rewritten is the screen-reader side:

| Linda/NVDA add-on | Orca 51 extension |
| --- | --- |
| `globalPlugins/wineBridge` NVDA global plugin | `extension/wine_bridge` Orca package extension (`Extension` subclass in `__init__.py`) |
| `manifest.ini` metadata | Class metadata (`GROUP_LABEL`, `DESCRIPTION`, `VERSION`, `AUTHOR`, …) shown in the User Extensions page |
| Add-on Manager install | Copy to `~/.local/share/orca/extensions/wine_bridge` + SHA256 approval (`orca --approve-extension`) |
| `event_gainFocus` NVDA hook for Wine detection | `xprop -root -spy` watcher thread + initial active-window check; a socket-polling fallback when no X display is available |
| `queueHandler`/`eventHandler` queuing | All presentation marshalled to Orca's main thread with `GLib.idle_add` |
| `speech.speakText` / `speech.cancelSpeech` / `braille.handler.message` | `controller.speak_message_internal()`, `controller.execute_command_internal("SpeechManager", "InterruptSpeech")`, `controller.display_message_internal()` |
| `WineNVDAObject` (fake NVDAObject with roles/states/TextInfo) | `presentation.py`: nodes are formatted into plain text (role/state label maps ported from `objects.py`) and presented via the controller API |
| Global plugin gestures (layered keys) | Three `KeyboardCommand`s, rebindable in Orca preferences |
| NVDA add-on settings | `self.settings` + generated preferences dialog (`ExtensionPreference`) |
| `terminate()` | `on_disabled()` (reload/disable) and `on_shutdown()` (Orca exit) |

Functional differences to be aware of:

- **No object navigation inside Wine windows.** The NVDA add-on injected fake `NVDAObject`s, so NVDA's object navigation worked inside Wine UIs. Orca user extensions deliberately cannot fabricate focus/navigable objects, so Wine content arrives as spoken/brailled text (focus changes, name/value/state changes, caret lines, menu navigation, typed characters). Use `refresh_wine_focus` to re-announce the current control.
- **Stray AT-SPI focus speech is not suppressed.** The NVDA add-on dropped stray AT-SPI focus events while a Wine window was active; the Orca extension API provides no supported way to do this, so Orca may occasionally announce the desktop frame when nothing has focus.
- The 32-bit agent (`wine-a11y-bridge32.exe`) and its hook DLL (`wine-a11y-hook32.dll`) are deployed into `syswow64`, and the supervisor runs the 32-bit agent beside the 64-bit one so 32-bit applications get typed-character, navigation, menu events, and correct control reads through their own ring.

## Tests

```sh
python3 tests/test_extension_unit.py      # runs anywhere; uses the Orca/gi stubs in tests/stubs/
python3 tests/test_proton_env.py          # runs anywhere; Proton env forwarding + prefix/wine-bin detection
python3 tests/test_launcher_env.py        # runs anywhere; CrossOver, parent-walk, launcher detection
python3 tests/test_sock_routing.py        # runs anywhere; dual-agent routing of the supervisor
python3 tests/test_bridge_e2e.py          # requires wine + xvfb-run
python3 tests/test_expanded_controls.py   # requires wine + xvfb-run
python3 tests/test_regedit_rig.py         # requires wine + xvfb-run
python3 tests/test_builtin_apps_rig.py    # requires wine + xvfb-run
python3 tests/test_menu_rig.py            # requires wine + xvfb-run
python3 tests/test_notepad_file_rig.py    # requires wine + xvfb-run; Open/Save/Save As end to end
```

`tests/stubs/` contains minimal `orca`/`gi` stubs implementing just the documented Orca 51 extension API surface, so the extension logic can be exercised without a desktop session. The remaining rig tests in the upstream repository (`test_notepad_rig.py`, `test_controller_rig.py`, `test_complex_ui_rig.py`, `test_multiapp_rig.py`) launch a full Linda installation and were not ported.

## Universal launcher support (Steam / Epic / Heroic / Lutris / Bottles / CrossOver / UMU)

Every common Wine fork carries, in the focused window's process environment,
the variables that make *its* wine binary find its prefix, loader, server,
DLL search path, and runtime libraries — all *inside the launcher's own
install*, not on the system. The bridge clones the **complete**
`/proc/<pid>/environ` of the focused process (plus ancestors, when the
focused process stripped its own) and hands it to the supervisor and the
deploy (`regsvr32` / `reg`) commands, so the agent joins **exactly the same
Wine session as the game**. Only three things are pruned: `LD_PRELOAD` /
`LD_AUDIT` (overlay/anti-cheat glue), `WINESERVERSOCKET` (the raw fd number
the wine loader passes to its *own* children — ntdll validates it with
`fcntl()` in any other process and dies instantly with
`Bad server socket 38 : Bad file descriptor`; `/proc/<pid>/environ` keeps
showing the stale bytes even after the live process unsets it), and Wine
variables whose paths do not exist on the host (`WINESERVER` /
`WINELOADER` / `WINEDLLPATH` inside a pressure-vessel container). The wine
binary itself is taken from the authoritative `/proc/<pid>/exe` link (a
Proton `wine64-preloader` maps to its sibling `wine`). One mechanism covers
them all — plain Wine, Proton, UMU, Lutris, Bottles, CrossOver — and any
future launcher works without changes:

- **Steam / Proton** — `WINEPREFIX`, `WINELOADER`, `WINESERVER`,
  `WINEDLLPATH`, `STEAM_COMPAT_*`.
- **Epic Games Launcher** — the official store app is a Windows program run
  under Wine via Heroic, Lutris, Legendary, or a manual prefix; whichever
  launcher set the Wine variables is picked up, and `EPIC_*`/`LEGENDARY_*`
  tunables are forwarded. The status report surfaces "Epic Games" when the
  launcher's own variables are present.
- **Heroic Games Launcher** — its Wine/Proton runners set the Wine
  variables; `HEROIC_*` tunables are forwarded. Heroic now defaults to the
  UMU runner for Proton titles (see below), and is still reported as
  "Heroic" (the launcher wins over the runner).
- **Lutris** — its Wine-GE / lutris-fshack runners set the Wine variables;
  `LUTRIS_*` is forwarded.
- **Bottles** — bottle dirs are real Wine prefixes; `BOTTLE`/`BOTTLE_*` are
  forwarded.
- **CrossOver** — bottles live under `~/.cxoffice/<bottle>/` (or
  `<CX_ROOT>/<bottle>/`) and the wine binary under `/opt/cxoffice/bin/wine`
  or `<CX_ROOT>/bin/wine`; `CX_BOTTLE`/`CX_ROOT`/`CX_*` are detected, the
  prefix is derived from `CX_BOTTLE` when `WINEPREFIX` is absent, and the
  CrossOver wine binary is found via the well-known locations.
- **UMU launcher** — the Proton runner Heroic/Lutris now default to for
  non-Steam titles; it mimics Steam's `STEAM_COMPAT_*` variables, so it is
  bridged exactly like Proton, and is reported as "Proton (UMU)" (distinct
  from a real Steam app) when its own `UMU_*` variables are present.

This is what makes foreign prefixes work at all: running the *system* `wine`
against a Proton / CrossOver / Lutris prefix — or running that launcher's
wine without its `WINEDLLPATH` / `WINESERVER` — leaves the agent unable to
find its own parts or talk to the running wineserver, so it never comes up.
The bridge therefore:

- resolves `WINELOADER` against the process's own `PATH` when it is a bare
  name (instead of falling back to the system `wine`, which silently
  version-mismatches a foreign prefix), and tries the well-known CrossOver
  wine locations when a CrossOver bottle is detected;
- derives `WINEPREFIX` from `STEAM_COMPAT_DATA_PATH/pfx` (Proton/UMU) or
  `~/.cxoffice/<CX_BOTTLE>/` (CrossOver) when the launcher leaves it
  implicit;
- recognises `STEAM_COMPAT_*`, `CX_*`, and `BOTTLE` as Wine-process
  signals, so a foreign window is detected even when `WINEPREFIX` is not
  directly visible;
- walks the parent-process tree when the focused process itself has lost
  the Wine variables (some launcher helpers and Steam Runtime wrappers
  strip them), recovering the setup from the first ancestor that carries it.

Press **Orca+Shift+B** for a status report: when a foreign prefix is active
it announces the detected launcher (Proton (Steam), Proton (UMU), CrossOver,
Bottles, Heroic, Lutris, Epic Games, Flatpak Wine, or Wine).

Nothing is run against the prefix until one of its windows is focused — the
Linda-style start mechanism is unchanged, so bringing any prefix up is
always the launcher's doing, never the bridge's.

### Launcher troubleshooting

- **The agent never comes up for a Steam/Proton game (the common case).**
  On Ubuntu/Debian the default `kernel.yama.ptrace_scope=1` blocks Orca
  from reading `/proc/<game-pid>/environ` (the game is not Orca's child),
  so `WINEPREFIX`/`WINELOADER` are invisible. The bridge now recovers the
  prefix from `/proc/<pid>/maps` (mapped Wine DLL paths), the loader from
  `/proc/<pid>/cmdline`, and as a last resort an active-prefix scan of the
  Steam compatdata tree — so it works without any system change. If you
  still have trouble, the cleanest fix is to relax ptrace so the *full*
  env (WINEDLLPATH, WINESERVER, STEAM_COMPAT_*) is readable too:
  ```sh
  echo 0 | sudo tee /proc/sys/kernel/yama/ptrace_scope
  # persist across reboots:
  echo 'kernel.yama.ptrace_scope = 0' | sudo tee /etc/sysctl.d/99-ptrace.conf
  sudo sysctl -p /etc/sysctl.d/99-ptrace.conf
  ```
  Press **Orca+Shift+B**: the status report now says whether the prefix was
  found from ``environ`` or the ``fallback`` (maps/cmdline/compatdata scan),
  and warns when environ was unreadable.
- **"no launcher env — default prefix ~/.wine in use"** in the status report
  means the focused Wine process runs without any launcher variables in its
  environ — the program was started from a plain shell (`wine notepad`, a
  .NET/Windows executable through the loader) with no `WINEPREFIX` set. That
  is not an error: the bridge resolves the prefix through the same fallback
  chain the focus path uses and bridges it; the report names the resolved
  prefix when it is anything other than the default `~/.wine`.
- **See exactly what is happening.** The bridge now logs to
  `~/.local/state/orca/wine-bridge.log` **always** (no env var needed) from
  the moment the module imports — so even if the extension fails to load in
  Orca, the file shows a `wine_bridge module imported` line and any import
  error. It records which PID was focused, whether environ was readable, the
  derived prefix/loader, the legacy service cleanup run, and the supervisor
  launch result. The socket supervisor appends its own trace to the same
  file — every client link (`client link fd=...`), the immediate stdio-pipe
  spawn (`spawn wine=...`), and the prefix-close exit land there, together
  with the agents' stderr that used to go to `/dev/null`. Press **Orca+Shift+B** to hear the log path. Set
  `ORCA_WINE_BRIDGE_DEBUG=0` to suppress.
- **The bridge says nothing for a game.** Make sure the *game* window has
  focus (not the launcher's own window) and that `xprop` is installed — the
  watcher keys off `_NET_ACTIVE_WINDOW`. Press **Orca+Shift+B** for a status
  report: it tells you whether detection is available, whether the focused
  window is seen as Wine, which launcher owns the prefix, and the prefix
  source.
- **Proton wine fails to exec from the host (Steam Runtime libs).** When a
  Proton game runs inside the Steam Linux Runtime, Proton's wine binary may
  not find its runtime libraries from the host. The bridge now retries the
  launch through `umu-run` (the UMU launcher sets up the Steam Runtime)
  when the direct Proton wine exec fails — install `umu-run` if it is not
  already present, and the fallback is automatic.
- **`~/.local/share/orca/extensions/wine_bridge` was updated but nothing
  changed.** Orca 51 requires explicit re-approval after any extension file
  change: `orca --approve-extension wine_bridge`, then restart Orca.
- **A prefix was recreated (Steam verify integrity / Proton change / bottle
  recreate).** The bridge re-deploys its DLLs the next time a window in that
  prefix gets focus; no manual step is needed.
- **Steam Runtime container (pressure-vessel).** The compatdata and Proton
  install paths are bind-mounted at the same host path inside the container,
  so host-side access works. If a container-only path is ever used, point
  `STEAM_COMPAT_DATA_PATH` (or the default prefix setting) at the host path.
- **Flatpak launchers.** A flatpak'd launcher (Bottles, Heroic, Lutris,
  Steam) runs its wine under `/app/...`, which is not visible from the host.
  Install the launcher natively (`.deb` / AppImage / tarball) so the wine
  binary it sets in `WINELOADER` is a real host path the supervisor can
  exec; the prefix itself is always host-accessible. The `Flatpak Wine`
  label in the status report flags when a flatpak env was detected.
- **CrossOver.** Make sure `cxoffice` is installed so `/opt/cxoffice/bin/wine`
  exists (or set `CX_ROOT` for a relocated install). CrossOver bottles are
  detected from `CX_BOTTLE`; no manual prefix configuration is needed.
- **A launcher nothing here mentions.** If it runs Windows programs through
  Wine or a Wine fork, it sets `WINEPREFIX` (mandatory for wine to locate
  the prefix) and almost always `WINELOADER`; the bridge picks those up and
  forwards every `WINE_*`-prefixed variable, so it works out of the box.
  The status report will simply say "Wine" for an unknown launcher.

## Limitations

Same fundamental limits as the original bridge:

- **Linux only**; not compatible with Windows.
- **Owner-drawn / GPU-only UIs** (DirectX/OpenGL/Vulkan canvases without MSAA, UIA, NVDA Controller, or SAPI 5) cannot be read.
- **Embedded web views** (Chromium/WebView2/CEF inside Wine) depend on Wine's `uiautomationcore` and may expose incomplete trees.
- The 64-bit in-process `WH_CALLWNDPROC`/`WH_GETMESSAGE` hook DLL (`wine-a11y-hook.dll`) only ever loads into 64-bit processes; 32-bit processes are covered by `wine-a11y-hook32.dll` inside the 32-bit agent (a global hook DLL of one bitness cannot cross over, which is exactly why the second agent exists).
- Pure-Wayland Wine sessions (with XWayland disabled) are only covered by the socket-polling fallback, which requires an agent to already be running.

## Credits

- Original Linda/NVDA add-on and all Wine-side C code: **[ashu-choudhury](https://github.com/ashu-choudhury/linda-wine-bridge)**.
- Orca 51 user-extension port, improved and maintained by **abc team** — this fork: [ebram212131/orca-wine-bridge](https://github.com/ebram212131/orca-wine-bridge) (`wine_bridge` package; `__init__.py`, `presentation.py`, adapted `wine_env.py`).
- Orca user-extension API by the Orca developers (Joanmarie Diggs / Igalia) — see `docs/user-extensions.md` in the Orca source.
