#!/usr/bin/env python3
"""Agent Manager window for the Orca Wine Bridge (``Ctrl+Orca+Shift+W``).

A standalone GTK dialog launched as a subprocess by the Orca extension so it
can show its own window (the Orca extension API itself has no general GUI).
It reads the running-agents snapshot written by the extension
(``~/.config/orca-wine-bridge/agents.json``) and the prefix database
(``window-db.json``), lists every running agent with a check box, and offers:

- **Rename** — enabled only when exactly one agent is checked; sets that
  prefix's friendly name in ``window-db.json`` (so the label persists across
  Orca restarts).
- **Close Selected** — enabled when one or more agents are checked; sends a
  ``quit`` command to each selected agent's supervisor socket, which the
  supervisor fans to the stdio-pipe agents it spawned itself; the agents
  stop and the supervisor exits once no children are left.
- **Close All** — sends ``quit`` to every running agent.
- **Refresh** — re-reads the snapshot (the extension rewrites it as agents
  come and go).

The agents listed here are the ordinary ``wine`` children the Linux
supervisor spawns itself (``wine <agent>.exe --stdio`` — the v0.9 stdio-pipe
transport) the moment its socket binds — before the game's UIA clients
exist. There is NO Windows service anywhere: the supervisor's spawn is the
one and only starter, which is why the bridge is up before the game, every
time. The supervisor also answers ``listAgents`` from its own child table
(bitness + pid), so tooling can verify the inventory without trusting
bookkeeping.

Killing is done directly from this process: for each agent we connect to its
``socket_path`` (the Linux AF_UNIX socket the supervisor listens on) and send
``{"id":1,"cmd":"quit"}`` newline-terminated JSON. The supervisor routes that
to the agents it spawned; the agents answer ``{"id":1,"ok":true}`` and exit,
the supervisor reaps them and exits when no children are left, and the Orca
extension's client detects the closed socket and cleans up its bookkeeping.
No new IPC channel is needed — the existing supervisor socket is the kill
path. Focusing a window of that prefix again simply starts a fresh
supervisor + agents.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time

# Resolve the extension dir so we can import window_db/agent_state whether we
# are run as a module (-m wine_bridge.agent_manager) or as a plain script.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_EXT = os.path.dirname(_HERE)
if _EXT not in sys.path:
    sys.path.insert(0, _EXT)

import window_db  # noqa: E402
import agent_state  # noqa: E402

try:
    import gi  # noqa: E402
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib, Gdk  # noqa: E402
    _HAVE_GTK = True
except Exception:  # pragma: no cover - sandbox without GTK
    _HAVE_GTK = False


def _kill_agent(sock_path: str) -> bool:
    """Send a quit command to the supervisor socket; return True on delivery."""
    if not sock_path or not os.path.exists(sock_path):
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(1.0)
        s.connect(sock_path)
        s.sendall(b'{"id":1,"cmd":"quit"}\n')
        try:
            s.recv(64)
        except OSError:
            pass
        s.close()
        return True
    except OSError:
        return False


class AgentManager:
    """The GTK window. Built even when GTK is missing (headless test path)."""

    def __init__(self) -> None:
        self._rows: list[dict] = []  # {check, label, prefix, sock, pid}
        self._window = None
        self._listbox = None
        self._rename_entry = None
        self._btn_rename = None
        self._btn_close_sel = None
        self._btn_close_all = None
        if _HAVE_GTK:
            self._build_ui()

    # ---- UI ----
    def _build_ui(self) -> None:
        self._window = Gtk.Window(title="Wine Bridge — Agent Manager")
        self._window.set_default_size(560, 420)
        self._window.connect("destroy", Gtk.main_quit)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        self._window.add(outer)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        outer.pack_start(scroll, True, True, 0)
        self._listbox = Gtk.ListBox()
        self._listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll.add(self._listbox)

        # Rename row
        rename_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        outer.pack_start(rename_box, False, False, 0)
        self._rename_entry = Gtk.Entry()
        self._rename_entry.set_placeholder_text("Friendly name (rename the single selected agent)")
        self._rename_entry.connect("changed", lambda *_: self._update_sensitivity())
        rename_box.pack_start(self._rename_entry, True, True, 0)
        self._btn_rename = Gtk.Button(label="Rename")
        self._btn_rename.connect("clicked", self._on_rename)
        rename_box.pack_start(self._btn_rename, False, False, 0)

        # Action buttons
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        outer.pack_start(btn_box, False, False, 0)
        self._btn_close_sel = Gtk.Button(label="Close Selected")
        self._btn_close_sel.connect("clicked", self._on_close_selected)
        btn_box.pack_start(self._btn_close_sel, False, False, 0)
        self._btn_close_all = Gtk.Button(label="Close All")
        self._btn_close_all.connect("clicked", self._on_close_all)
        btn_box.pack_start(self._btn_close_all, False, False, 0)
        btn_refresh = Gtk.Button(label="Refresh")
        btn_refresh.connect("clicked", lambda *_: self.populate())
        btn_box.pack_start(btn_refresh, False, False, 0)
        btn_close_window = Gtk.Button(label="Close Window")
        btn_close_window.connect("clicked", lambda *_: Gtk.main_quit())
        btn_box.pack_end(btn_close_window, False, False, 0)

        self.populate()

    def populate(self) -> None:
        """Re-read the snapshot and rebuild the list rows."""
        if self._listbox is None:
            return
        for child in self._listbox.get_children():
            self._listbox.remove(child)
        self._rows = []
        agents = agent_state.read_agents()
        if not agents:
            row = Gtk.ListBoxRow()
            row.set_activatable(False)
            row.add(Gtk.Label(label="No running agents. Focus a Wine/Proton window to start one."))
            self._listbox.add(row)
        else:
            for a in agents:
                prefix = a.get("prefix", "")
                sock = a.get("socket_path", "")
                pid = a.get("supervisor_pid", 0)
                rec = window_db.get_record(prefix)
                # Show ONLY the friendly name in the list — no prefix path, no
                # pid, no launcher, no last-seen. Fall back to the captured
                # window title, then the prefix basename, only when no friendly
                # name has been set yet (so an unnamed agent is still
                # distinguishable, but a renamed one shows just its name).
                if rec and rec.friendly_name:
                    name = rec.friendly_name
                elif rec and rec.window_name:
                    name = rec.window_name
                elif a.get("friendly_name"):
                    name = a["friendly_name"]
                else:
                    name = os.path.basename(prefix) or prefix
                check = Gtk.CheckButton()
                check.set_label(name)
                # The list shows ONLY the friendly name (deliberate since
                # v0.10.1); the full prefix and the supervisor pid go into
                # the tooltip, so two agents with the same game name stay
                # distinguishable without cluttering the list.
                check.set_tooltip_text(
                    f"{prefix}\nsupervisor pid {pid}" if pid else prefix
                )
                check.connect("toggled", lambda *_: self._update_sensitivity())
                row = Gtk.ListBoxRow()
                row.set_activatable(False)
                row.add(check)
                self._listbox.add(row)
                self._rows.append({"check": check, "prefix": prefix, "sock": sock, "pid": pid, "name": name})
        self._listbox.show_all()
        self._update_sensitivity()

    def _selected_rows(self) -> list[dict]:
        return [r for r in self._rows if r["check"].get_active()]

    def _update_sensitivity(self) -> None:
        if self._btn_rename is None:
            return
        sel = self._selected_rows()
        one = len(sel) == 1
        self._btn_rename.set_sensitive(one and bool(self._rename_entry.get_text().strip()))
        self._btn_close_sel.set_sensitive(len(sel) >= 1)
        if one:
            self._rename_entry.set_text(sel[0]["name"])

    def _on_rename(self, _btn) -> None:
        sel = self._selected_rows()
        if len(sel) != 1:
            return
        name = self._rename_entry.get_text().strip()
        if not name:
            return
        window_db.rename_prefix(sel[0]["prefix"], name)
        self.populate()

    def _after_kill_refresh(self) -> None:
        """Refresh twice after a kill: the supervisor exits only after its
        LAST agent dies, so the 400 ms pass can still race a slow teardown;
        the 1.5 s pass self-corrects the list without user action."""
        GLib.timeout_add(400, self.populate)
        GLib.timeout_add(1500, self.populate)

    def _on_close_selected(self, _btn) -> None:
        for r in self._selected_rows():
            _kill_agent(r["sock"])
        self._after_kill_refresh()

    def _on_close_all(self, _btn) -> None:
        for r in self._rows:
            _kill_agent(r["sock"])
        self._after_kill_refresh()

    # ---- run ----
    def run(self) -> int:
        if not _HAVE_GTK:
            print("GTK unavailable — agent manager needs a graphical session.", file=sys.stderr)
            return 1
        self._window.show_all()
        Gtk.main()
        return 0


def main() -> int:
    return AgentManager().run()


if __name__ == "__main__":
    sys.exit(main())
