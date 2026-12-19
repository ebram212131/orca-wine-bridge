# Orca Wine Bridge

**Wine/Proton accessibility bridge for the [Orca screen reader](https://orca.gnome.org) — an Orca 51+ user extension.**

When a Wine or Proton window gets focus, the bridge starts automatically inside that prefix — before the game — and translates the app's announcements into real Orca speech and braille. It works with plain Wine, Steam/Proton, UMU, Bottles, Lutris, CrossOver, Heroic and Epic (through their launchers).

> **Linux only.** Never install this on Windows.

## Installation

1. Download `orca-wine-bridge.zip` from the [Releases](../../releases/latest) page.
2. **Extract it and copy it into the Orca extensions folder:** `~/.local/share/orca/extensions/`
3. Approve the extension once (Orca requires this for security):
   - run `orca --approve-extension wine_bridge` in a terminal, **or**
   - open Orca Preferences → **User Extensions** and approve `wine_bridge` there.
4. Restart Orca. You will hear **"Wine accessibility bridge active."**

That is all. The bridge never starts Wine itself: the moment a Wine window gets focus, the agents start inside that prefix automatically, and when the game closes they exit on their own.

Requirements: Orca 51.0 or later, Linux with Wine (or Proton), and `xprop` (package `x11-utils`).

## Keybindings

All commands appear in Orca Preferences → **Key Bindings** under the **Wine Bridge** group. A default is skipped when it conflicts with something you use — you can rebind every command there.

| Command | Default key | What it does |
| --- | --- | --- |
| `toggle_wine_bridge` | Orca+Shift+W | Turns the whole bridge on or off. |
| `report_wine_bridge_status` | Orca+Shift+B | Announces bridge state, running agents, version, and the active prefix. |
| `refresh_wine_focus` | Orca+Shift+F | Reads the currently focused control in full detail (description, shortcut, position, states), no matter what the verbosity setting says. |
| `open_agent_manager` | Insert+Ctrl+Shift+W | Opens the Agent Manager window (below). |

## Agent Manager

Press **Insert+Ctrl+Shift+W** to open the Agent Manager. It lists every running bridge agent — one per prefix, under the friendly name you gave it — and lets you:

- **Rename** an agent,
- **Close Selected** or **Close All** agents,
- **Refresh** the list.

Closing agents is safe: the next time a window of that prefix gets focus, fresh agents start automatically.

## What gets read

- Standard Windows controls: buttons, checkboxes, radio buttons, edit fields, combo boxes, list views, tree views, tab controls, sliders, progress bars, status bars, links, and dialogs — with name, value, role, and state (checked, unavailable, read-only, expanded).
- **Descriptions and keyboard shortcuts with every control** — "Save, push button, Saves the file, Ctrl+S" — plus the position inside its group ("2 of 5") and tree levels, exactly the way NVDA/Linda reads them. UIA controls contribute their accelerator key, help text, full description, set position and level even when MSAA already had a name.
- **NVDA-style states**: an unchecked box says "not checked" and a lost selection says "not selected" instead of silence; protected (password), "has popup", "linked", "visited", "default button", "hot tracked" and "multi selectable" are announced too.
- **Dialog context, NVDA focus-chain style**: the first control you land on in a dialog is announced as "Open, dialog, File name:, edit field" — you always know which dialog you are in. An empty edit field still says its label, so you never land in a silent, unnamed edit box.
- **Web pages**: embedded MSHTML (`Internet Explorer_Server`) and Chromium (`Chrome_RenderWidgetHostHWND`) content is announced as a document — Orca reads it as the web page it is.
- **Full menus**: menu bar and context menus announce every item with its name, keyboard shortcut (`Ctrl+O`), position inside the menu ("2 of 6"), and state — checked items, disabled items, and submenus included.
- **File dialogs** (`Open`, `Save`, `Save As` in Notepad, WordPad, ...): the dialog announces by title with clean labels ("File name:", no stray ampersands), the file-name edit is announced once, and Tab walks the Open/Save/Cancel buttons. A silent `Ctrl+S` saves without a dialog; `Save As...` walks you through the dialog as usual.

## Troubleshooting

- Nothing announced for a game? Make sure the **game window** (not the launcher) has focus and that `xprop` is installed. Press **Orca+Shift+B** for a status report.
- Updated the extension but nothing changed? Orca requires re-approval after any file change: `orca --approve-extension wine_bridge`, then restart Orca. The copies inside the Wine prefix refresh themselves: on the next focus the supervisor compares **SHA-256 hashes** and replaces any prefix file whose content differs from the shipped one (an older build or a corrupted copy — even one with the same size), so a bridge update reaches the prefix without any manual step.
- Full logs live in `~/.local/state/orca/wine-bridge.log` — press **Orca+Shift+B** to hear the path.

## Building from Source

You need `gcc`, `gcc-mingw-w64-x86-64`, `gcc-mingw-w64-i686` and `zip`.

```sh
./build.sh build     # compile the Windows agents and the Linux supervisor
./build.sh install   # install into the Orca extensions folder and approve
./build.sh test      # unit tests
./build.sh package   # create orca-wine-bridge.zip
```

For a quick install from a checkout without building the binaries first: `./install.sh`

The full technical detail — design, launcher support, architecture, tests — is kept in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Credits

- Original Linda/NVDA add-on and all Wine-side C code: **[ashu-choudhury](https://github.com/ashu-choudhury/linda-wine-bridge)**.
- Orca 51 user-extension port, improved and maintained by **abc team** — this fork: [ebram212131/orca-wine-bridge](https://github.com/ebram212131/orca-wine-bridge).
- Orca user-extension API by the Orca developers (Joanmarie Diggs / Igalia).

## License

Licensed under the **GNU General Public License v3.0** — see [LICENSE](LICENSE).
