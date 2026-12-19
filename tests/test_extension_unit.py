"""Unit tests for the wine_bridge Orca extension, run against stub Orca/gi modules.

These tests exercise the event-dispatch and presentation logic of the
extension without requiring a desktop session or a real Orca 51 install:

    python3 tests/test_extension_unit.py
"""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "stubs"))
sys.path.insert(0, os.path.join(ROOT, "extension"))

import orca  # noqa: E402,F401  (stub, must be imported before wine_bridge)
import gi  # noqa: E402,F401  (stub)

from wine_bridge import WineBridge  # noqa: E402
from wine_bridge.presentation import (  # noqa: E402
    current_line_text,
    format_node,
    resolve_role,
    resolve_states,
    role_in_name,
)
from wine_bridge.wine_env import WineProcessInfo  # noqa: E402


def _speak_log(ext: WineBridge) -> list[str]:
    return [args[0] for kind, args in ext.controller.log if kind == "speak"]


def _braille_log(ext: WineBridge) -> list[str]:
    return [args[0] for kind, args in ext.controller.log if kind == "braille"]


def _execute_log(ext: WineBridge) -> list[tuple[str, str]]:
    return [args for kind, args in ext.controller.log if kind == "execute"]


def _present_log(ext: WineBridge) -> list[str]:
    return [args[0] for kind, args in ext.controller.log if kind == "present"]


class PresentationTests(unittest.TestCase):
    def test_role_from_msaa_id(self):
        self.assertEqual(resolve_role({"role": 0x2C}), "push button")
        self.assertEqual(resolve_role({"role": 0x2D}), "check box")
        self.assertEqual(resolve_role({"role": 0x2B}), "edit field")
        self.assertEqual(resolve_role({"role": 0x2A}), "text")

    def test_role_from_class_fallback(self):
        self.assertEqual(resolve_role({"role": 0x0A, "className": "Edit"}), "edit field")
        self.assertEqual(resolve_role({"role": 0x0A, "className": "#32770"}), "dialog")

    def test_role_from_child_item_classes(self):
        node = {"role": 0x0A, "className": "SysListView32", "idChild": 3, "itemHandle": "0x5"}
        self.assertEqual(resolve_role(node), "list item")

    def test_role_from_uia_fallback(self):
        self.assertEqual(resolve_role({"role": 0x0A, "uiaControlType": 50002}), "check box")

    def test_role_default(self):
        self.assertEqual(resolve_role({}), "window")

    def test_states(self):
        self.assertEqual(resolve_states({"states": 0x10}), ["checked"])
        self.assertEqual(resolve_states({"states": 0x11}), ["unavailable", "checked"])
        self.assertEqual(resolve_states({"states": 0x00100000}), [])
        self.assertEqual(resolve_states({"states": 0x00100000}, detailed=True), ["focusable"])

    def test_focus_brief(self):
        text = format_node({"name": "OK", "role": 0x2C, "className": "Button", "states": 0x100004}, event="focus")
        self.assertEqual(text, "OK, push button")

    def test_focus_checked_checkbox(self):
        text = format_node({"name": "Enable sound", "role": 0x2D, "states": 0x10}, event="focus")
        self.assertEqual(text, "Enable sound, check box, checked")

    def test_focus_list_item_position(self):
        node = {"name": "File.txt", "role": 0x23, "states": 0x2, "pos": [2, 5]}
        self.assertEqual(format_node(node, event="selection"), "File.txt, list item, 2 of 5, selected")

    def test_tree_level(self):
        node = {"name": "Documents", "role": 0x25, "states": 0x400, "pos": [1, 0, 2]}
        self.assertEqual(format_node(node, event="focus"), "Documents, tree item, level 2, collapsed")

    def test_window_focus_is_title_only(self):
        self.assertEqual(format_node({"name": "Notepad", "role": 0x09}, event="focus"), "Notepad")

    def test_edit_field_focus_announces_line(self):
        node = {
            "name": "Untitled - Editor",
            "role": 0x2B,
            "className": "RichEdit20W",
            "value": "first line\nsecond line\nthird line",
            "caret": [17],
        }
        self.assertEqual(format_node(node, event="focus"), "second line, edit field")

    def test_caret_event_announces_line(self):
        node = {"value": "hello world\ncruel world", "caret": [5]}
        self.assertEqual(format_node(node, event="caret"), "hello world")

    def test_name_change(self):
        self.assertEqual(format_node({"name": "Done"}, event="nameChange"), "Done")
        self.assertEqual(
            format_node({"name": "Done"}, event="nameChange", verbosity="detailed"),
            "Name changed to Done.",
        )

    def test_value_change(self):
        self.assertEqual(format_node({"value": "42"}, event="valueChange"), "42")
        self.assertEqual(
            format_node({"name": "Volume", "role": 0x34, "value": "42"}, event="valueChange", verbosity="detailed"),
            "Volume, slider, 42",
        )

    def test_menu_end_is_skipped(self):
        self.assertEqual(format_node({"name": "x"}, event="menuEnd"), "")

    def test_state_change_never_says_focused(self):
        # The state change the focus bit itself raises used to read the
        # control again with "focused" appended; Orca never says "focused".
        text = format_node({"name": "OK", "role": 0x2C, "states": 0x100004}, event="stateChange")
        self.assertEqual(text, "OK, push button")

    def test_role_not_repeated_when_name_carries_it(self):
        self.assertEqual(
            format_node({"name": "Hello button", "role": 0x2C, "className": "Button"}, event="focus"),
            "Hello button",
        )
        self.assertEqual(
            format_node({"name": "Sound check box", "role": 0x2D}, event="focus"),
            "Sound check box, not checked",
        )

    def test_role_still_announced_when_name_differs(self):
        text = format_node({"name": "Apply all", "role": 0x2C, "states": 0}, event="focus")
        self.assertEqual(text, "Apply all, push button")

    def test_role_in_name_matching(self):
        self.assertTrue(role_in_name("Hello button", "push button"))
        self.assertTrue(role_in_name("Open menu item", "menu item"))
        self.assertFalse(role_in_name("Apply all", "push button"))
        self.assertFalse(role_in_name("", "push button"))

    def test_detailed_adds_description_and_shortcut(self):
        node = {"name": "Save", "role": 0x2C, "description": "Saves the file", "shortcut": "Ctrl+S", "states": 0}
        text = format_node(node, event="focus", verbosity="detailed")
        self.assertEqual(text, "Save, push button, Saves the file, Ctrl+S")

    def test_current_line_boundaries(self):
        node = {"value": "one\ntwo\nthree", "caret": [8]}
        self.assertEqual(current_line_text(node), "three")
        node["caret"] = [1]
        self.assertEqual(current_line_text(node), "one")

    def test_arrow_right_reads_crossed_character(self):
        node = {"value": "hello", "caret": [3]}
        self.assertEqual(format_node(node, event="caret", prev_caret=2), "l")

    def test_arrow_left_reads_crossed_character(self):
        node = {"value": "hello", "caret": [2]}
        self.assertEqual(format_node(node, event="caret", prev_caret=3), "l")

    def test_arrow_over_space_names_space(self):
        node = {"value": "a b", "caret": [2]}
        self.assertEqual(format_node(node, event="caret", prev_caret=1), "space")

    def test_line_jump_still_reads_line(self):
        node = {"value": "one\ntwo", "caret": [4]}
        self.assertEqual(format_node(node, event="caret", prev_caret=1), "two")

    def test_shift_arrow_announces_selection(self):
        node = {"value": "hello", "caret": [2, 5]}
        self.assertEqual(format_node(node, event="caret", prev_caret=2), "llo selected")

    def test_crossed_newline_stays_silent(self):
        node = {"value": "ab\ncd", "caret": [3]}
        self.assertEqual(format_node(node, event="caret", prev_caret=2), "")

    def test_unchecked_checkbox_says_not_checked(self):
        text = format_node({"name": "Enable sound", "role": 0x2D, "states": 0}, event="focus")
        self.assertEqual(text, "Enable sound, check box, not checked")

    def test_half_checked_checkbox_is_not_negative(self):
        text = format_node({"name": "Mixed", "role": 0x2D, "states": 0x20}, event="focus")
        self.assertEqual(text, "Mixed, check box, half checked")

    def test_unselected_radio_says_not_selected(self):
        self.assertEqual(
            format_node({"name": "Layout", "role": 0x2E, "states": 0}, event="focus"),
            "Layout, radio button, not selected",
        )
        self.assertEqual(
            format_node({"name": "Layout", "role": 0x2E, "states": 0x2}, event="focus"),
            "Layout, radio button, selected",
        )

    def test_selectable_list_item_without_selection(self):
        text = format_node({"name": "a.txt", "role": 0x23, "states": 0x00200000}, event="focus")
        self.assertEqual(text, "a.txt, list item, not selected")

    def test_brief_reads_description_and_shortcut(self):
        node = {"name": "Save", "role": 0x2C, "description": "Saves the file", "shortcut": "Ctrl+S", "states": 0}
        self.assertEqual(
            format_node(node, event="focus"),
            "Save, push button, Saves the file, Ctrl+S",
        )

    def test_linda_role_labels(self):
        self.assertEqual(resolve_role({"role": 0x3A}), "menu button")
        self.assertEqual(resolve_role({"role": 0x39}), "drop down button")
        self.assertEqual(resolve_role({"role": 0x01}), "title bar")
        self.assertEqual(resolve_role({"role": 0x40}), "IP address")
        self.assertEqual(resolve_role({"role": 0x41}), "tree view button")

    def test_web_document_classes(self):
        self.assertEqual(resolve_role({"role": 0x0A, "className": "Internet Explorer_Server"}), "document")
        self.assertEqual(resolve_role({"role": 0x0A, "className": "Chrome_RenderWidgetHostHWND"}), "document")

    def test_uia_header_roles(self):
        self.assertEqual(resolve_role({"role": 0x0A, "uiaControlType": 50034}), "header")
        self.assertEqual(resolve_role({"role": 0x0A, "uiaControlType": 50035}), "header item")

    def test_linda_state_labels(self):
        self.assertEqual(resolve_states({"states": 0x00400000}), ["linked"])
        self.assertEqual(resolve_states({"states": 0x00800000}), ["visited"])
        self.assertEqual(resolve_states({"states": 0x20000000}), ["protected"])
        self.assertEqual(resolve_states({"states": 0x40000000}), ["has popup"])
        self.assertEqual(resolve_states({"states": 0x00000100}), ["default button"])


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        self.ext = WineBridge()

    def test_metadata(self):
        self.assertEqual(WineBridge.GROUP_LABEL, "Wine Bridge")
        self.assertIn("Wine", WineBridge.DESCRIPTION)
        self.assertTrue(WineBridge.VERSION)
        self.assertTrue(WineBridge.AUTHOR)

    def test_commands(self):
        commands = self.ext._get_commands()
        names = [cmd.get_name() for cmd in commands]
        self.assertEqual(
            names,
            ["open_agent_manager", "toggle_wine_bridge", "report_wine_bridge_status", "refresh_wine_focus"],
        )
        for cmd in commands:
            self.assertEqual(cmd.get_group_label(), "Wine Bridge")
            self.assertTrue(cmd.get_description())
            self.assertIsNotNone(cmd._desktop_keybinding)
            self.assertIsNotNone(cmd._laptop_keybinding)

    def test_preferences_keys(self):
        keys = [pref.key for pref in self.ext.get_preferences()]
        self.assertEqual(
            keys,
            [
                "",
                "enabled",
                "x11-watcher",
                "speech-events",
                "braille-events",
                "announce-typed-characters",
                "launch-agents",
                "verbosity",
                "default-wine-prefix",
            ],
        )

    def test_controller_speak_event(self):
        self.ext._active_prefix = "/prefix"
        self.ext._on_wine_event("/prefix", {"event": "controllerSpeak", "text": "hello from wine"})
        self.assertEqual(_speak_log(self.ext), ["hello from wine"])

    def test_controller_braille_event(self):
        self.ext._active_prefix = "/prefix"
        self.ext._on_wine_event("/prefix", {"event": "controllerBraille", "text": "braille line"})
        self.assertEqual(_braille_log(self.ext), ["braille line"])

    def test_controller_cancel_event(self):
        self.ext._active_prefix = "/prefix"
        self.ext._on_wine_event("/prefix", {"event": "controllerCancel"})
        self.assertEqual(_execute_log(self.ext), [("SpeechManager", "InterruptSpeech")])

    def test_events_from_inactive_prefix_are_dropped(self):
        self.ext._active_prefix = "/other"
        self.ext._on_wine_event("/prefix", {"event": "controllerSpeak", "text": "ignored"})
        self.assertEqual(_speak_log(self.ext), [])

    def test_focus_event_presentation_and_tracking(self):
        self.ext._active_prefix = "/prefix"
        node = {"name": "OK", "role": 0x2C, "className": "Button", "states": 0x100004}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": node})
        self.assertEqual(_speak_log(self.ext), ["OK, push button"])
        self.assertEqual(self.ext._last_focus_node, node)

    def test_duplicate_focus_event_is_spoken_once(self):
        self.ext._active_prefix = "/prefix"
        node = {"name": "OK", "role": 0x2C, "className": "Button", "states": 0x100004}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node)})
        # The focus-bit state change right after focus reads the same text.
        self.ext._on_wine_event("/prefix", {"event": "stateChange", "node": dict(node)})
        self.assertEqual(_speak_log(self.ext), ["OK, push button"])

    def test_next_button_still_spoken(self):
        self.ext._active_prefix = "/prefix"
        first = {"hwnd": "0x1", "name": "OK", "role": 0x2C, "className": "Button"}
        second = {"hwnd": "0x2", "name": "Cancel", "role": 0x2C, "className": "Button"}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": first})
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": second})
        self.assertEqual(_speak_log(self.ext), ["OK, push button", "Cancel, push button"])

    def test_refresh_force_repeats_announcement(self):
        self.ext._active_prefix = "/prefix"
        node = {"name": "OK", "role": 0x2C, "className": "Button", "states": 0x100004}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node)})
        self.ext._present_node("focus", dict(node), force=True)
        self.assertEqual(_speak_log(self.ext), ["OK, push button", "OK, push button"])

    def test_dialog_context_announced_once_per_dialog(self):
        self.ext._active_prefix = "/prefix"
        node = {"hwnd": "0x1", "name": "File name:", "role": 0x2B, "className": "Edit", "states": 0, "dialog": "Open"}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node)})
        self.ext._on_wine_event(
            "/prefix", {"event": "focus", "node": dict(node, name="Cancel", role=0x2C, className="Button")}
        )
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node, hwnd="0x9", dialog="Font")})
        spoken = _speak_log(self.ext)
        self.assertEqual(spoken[0], "Open, dialog, File name:, edit field")
        self.assertEqual(spoken[1], "Cancel, push button")
        self.assertEqual(spoken[2], "Font, dialog, File name:, edit field")

    def test_foreground_resets_dialog_context(self):
        self.ext._active_prefix = "/prefix"
        node = {"hwnd": "0x1", "name": "File name:", "role": 0x2B, "className": "Edit", "states": 0, "dialog": "Open"}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node)})
        self.ext._on_wine_event("/prefix", {"event": "foreground", "node": {"name": "Notepad", "role": 0x09}})
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node)})
        spoken = _speak_log(self.ext)
        self.assertEqual(spoken[-1], "Open, dialog, File name:, edit field")

    def test_focus_on_dialog_object_adds_no_prefix(self):
        self.ext._active_prefix = "/prefix"
        node = {"name": "Open", "role": 0x12, "className": "#32770", "states": 0, "dialog": "Open"}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": dict(node)})
        self.assertEqual(_speak_log(self.ext), ["Open, dialog"])

    def test_controller_speak_is_passed_through_verbatim(self):
        self.ext._active_prefix = "/prefix"
        self.ext._on_wine_event("/prefix", {"event": "controllerSpeak", "text": "hello button focused"})
        self.assertEqual(_speak_log(self.ext), ["hello button focused"])

    def test_typed_character_requires_wine_focus(self):
        self.ext._active_prefix = "/prefix"
        self.ext._on_wine_event("/prefix", {"event": "typedCharacter", "ch": "a"})
        self.assertEqual(_speak_log(self.ext), [])
        self.ext._last_focus_node = {"hwnd": "0x1"}
        self.ext._on_wine_event("/prefix", {"event": "typedCharacter", "ch": "a"})
        self.assertEqual(_speak_log(self.ext), ["a"])

    def test_enter_press_stays_silent(self):
        # Pressing Enter in a Wine edit field hands "\r" to the hook; echoing
        # it only makes Orca say "carriage return"/"line feed". The caret
        # event reads the new line instead, so Enter must say nothing.
        self.ext._active_prefix = "/prefix"
        self.ext._last_focus_node = {"hwnd": "0x1"}
        self.ext._on_wine_event("/prefix", {"event": "typedCharacter", "ch": "\r"})
        self.ext._on_wine_event("/prefix", {"event": "typedCharacter", "ch": "\n"})
        self.ext._on_wine_event("/prefix", {"event": "typedCharacter", "ch": "\t"})
        self.assertEqual(_speak_log(self.ext), [])
        # printable characters keep echoing
        self.ext._on_wine_event("/prefix", {"event": "typedCharacter", "ch": "a"})
        self.assertEqual(_speak_log(self.ext), ["a"])

    def test_first_arrow_after_focus_reads_character(self):
        # The focus event seeds the caret tracker, so the very first Right
        # press already reads the crossed character instead of the line.
        self.ext._active_prefix = "/prefix"
        base = {"hwnd": "0x1", "idChild": 0, "itemHandle": "0x0", "className": "Edit"}
        self.ext._present_event_text("focus", dict(base, value="hello", caret=[2, 2], role=0x2B, states=0))
        self.ext._present_event_text("caret", dict(base, value="hello", caret=[3, 3]))
        self.assertEqual(_speak_log(self.ext), ["hello, edit field", "l"])

    def test_repeated_character_reads_are_not_suppressed(self):
        # Arrowing over the "ll" in "hello" must say "l" twice: the dedupe
        # that collapses double focus announcements must not touch caret reads.
        self.ext._active_prefix = "/prefix"
        base = {"hwnd": "0x1", "idChild": 0, "itemHandle": "0x0", "className": "Edit"}
        self.ext._present_event_text("focus", dict(base, value="hello", caret=[2, 2], role=0x2B, states=0))
        self.ext._present_event_text("caret", dict(base, value="hello", caret=[3, 3]))
        self.ext._present_event_text("caret", dict(base, value="hello", caret=[4, 4]))
        self.assertEqual(_speak_log(self.ext), ["hello, edit field", "l", "l"])

    def test_speech_events_can_be_disabled(self):
        self.ext._active_prefix = "/prefix"
        self.ext.settings.set("speech-events", False)
        self.ext.settings.set("braille-events", False)
        node = {"name": "OK", "role": 0x2C}
        self.ext._on_wine_event("/prefix", {"event": "focus", "node": node})
        self.assertEqual(_speak_log(self.ext), [])
        self.assertEqual(_braille_log(self.ext), [])

    def test_value_change_updates_tracked_focus(self):
        self.ext._active_prefix = "/prefix"
        node = {"hwnd": "0x1", "idChild": 0, "itemHandle": "0x0", "value": "abc"}
        self.ext._last_focus_node = dict(node)
        self.ext._on_wine_event("/prefix", {"event": "valueChange", "node": node})
        self.assertEqual(_speak_log(self.ext), ["abc"])
        self.assertEqual(self.ext._last_focus_node, node)

    def test_toggle_bridge(self):
        self.ext.toggle_bridge()
        self.assertTrue(self.ext._bridging_active)
        self.assertTrue(self.ext.settings.get("enabled"))
        self.ext.toggle_bridge()
        self.assertFalse(self.ext._bridging_active)
        self.assertFalse(self.ext.settings.get("enabled"))

    def test_stop_bridging_is_idempotent(self):
        self.ext._stop_bridging()
        self.assertFalse(self.ext._bridging_active)
        self.ext._stop_bridging()

    def test_bridge_starts_and_waits_on_ready(self):
        """The bridge runs with Orca, but nothing is started inside Wine."""
        self.ext.on_ready()
        self.assertTrue(self.ext._bridging_active)
        self.assertIsNotNone(self.ext._watcher_thread)
        self.assertEqual(self.ext._procs, {})
        self.assertEqual(self.ext._clients, {})
        self.assertIn("active", _present_log(self.ext)[-1])
        self.ext.on_shutdown()

    def test_watcher_start_never_touches_wine(self):
        """Linda-style start: starting Orca must never bring a prefix up.

        The old default-prefix preflight ran wine against ~/.wine as Orca
        came up and thereby booted the prefix. The watcher now only tracks
        the focused window (patched to "none" here) and launches nothing
        on its own.
        """
        import wine_bridge

        orig_probe = wine_bridge._get_x11_active_window_info
        wine_bridge._get_x11_active_window_info = lambda: (None, 0, "")
        try:
            self.ext._stop_event.set()  # the loop exits right after the initial pass
            launched = []
            self.ext._ensure_client = (
                lambda info, launch=True: launched.append((info.wine_prefix, launch)) or None
            )
            self.ext._watch_foreground_loop()
        finally:
            wine_bridge._get_x11_active_window_info = orig_probe
        self.assertEqual(launched, [])
        self.assertEqual(self.ext._procs, {})
        self.assertEqual(self.ext._clients, {})

    def test_wine_focus_launches_agent_automatically(self):
        """Linda mechanism: a focused Wine window means its prefix is up, so
        the agent starts inside it automatically — no setting needed."""
        captured = []
        self.ext._ensure_client = lambda info, launch=True: captured.append(launch) or None
        info = WineProcessInfo(
            pid=0,
            wine_prefix="/tmp/fakeprefix",
            display=None,
            wayland_display=None,
            wine_bin="wine",
            sock_path="/tmp/fakeprefix.sock",
        )
        self.ext._activate_wine_prefix(info)
        self.assertEqual(captured, [True])
        self.assertEqual(_present_log(self.ext), [])  # no waiting hint

    def test_toggle_stops_active_bridge(self):
        """Orca+Shift+W is a plain toggle: pressed while active, it stops."""
        self.ext.on_ready()
        self.ext._active_prefix = None
        self.ext.toggle_bridge()
        self.assertFalse(self.ext._bridging_active)
        self.assertFalse(self.ext.settings.get("enabled"))
        self.assertIn("disabled", _present_log(self.ext)[-1])


class DeployLayoutTests(unittest.TestCase):
    """WoW64 deployment: one SAPI name for both views, stale names removed,
    both agents mirrored into the prefix (64-bit into system32, 32-bit into
    syswow64)."""

    def setUp(self):
        import tempfile

        import wine_bridge

        self.wb = wine_bridge
        self.tmpdir = tempfile.mkdtemp(prefix="winebridge-deploy-")
        self.dummy = {}
        for name in (
            "_SAPI64_DLL", "_SAPI32_DLL",
            "_HOOK64_DLL", "_HOOK32_DLL", "_AGENT_EXE", "_AGENT32_EXE",
        ):
            path = os.path.join(self.tmpdir, name + ".bin")
            with open(path, "wb") as fh:
                fh.write(b"payload-" + name.encode())
            self.dummy[name] = path
        self._orig = {name: getattr(wine_bridge, name) for name in self.dummy}
        for name, path in self.dummy.items():
            setattr(wine_bridge, name, path)
        self._popen_calls = []
        self._orig_popen = wine_bridge.subprocess.Popen
        wine_bridge.subprocess.Popen = self._record_popen

    def tearDown(self):
        self.wb.subprocess.Popen = self._orig_popen
        for name, path in self._orig.items():
            setattr(self.wb, name, path)
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _record_popen(self, cmd, *args, **kwargs):
        self._popen_calls.append(cmd)
        class _Fake:
            def poll(self):
                return 0
        return _Fake()

    def _make_prefix(self, with_syswow_regsvr=False):
        prefix = os.path.join(self.tmpdir, "prefix")
        for d in ("system32", "syswow64"):
            os.makedirs(os.path.join(prefix, "drive_c", "windows", d), exist_ok=True)
        if with_syswow_regsvr:
            with open(os.path.join(prefix, "drive_c", "windows", "syswow64", "regsvr32.exe"), "wb") as fh:
                fh.write(b"MZ")
        return prefix

    def test_sapi_deploys_one_name_into_both_views(self):
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
        syswow = os.path.join(prefix, "drive_c", "windows", "syswow64")
        self.assertTrue(os.path.isfile(os.path.join(sys32, "wine-sapi-tts.dll")))
        self.assertTrue(os.path.isfile(os.path.join(syswow, "wine-sapi-tts.dll")))
        with open(os.path.join(sys32, "wine-sapi-tts.dll"), "rb") as fh:
            self.assertEqual(fh.read(), b"payload-_SAPI64_DLL")
        with open(os.path.join(syswow, "wine-sapi-tts.dll"), "rb") as fh:
            self.assertEqual(fh.read(), b"payload-_SAPI32_DLL")

    def test_stale_names_are_removed(self):
        prefix = self._make_prefix()
        sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
        syswow = os.path.join(prefix, "drive_c", "windows", "syswow64")
        stale = [
            os.path.join(sys32, "wine-sapi-tts64.dll"),
            os.path.join(sys32, "wine-sapi-tts32.dll"),
            os.path.join(syswow, "wine-sapi-tts64.dll"),
            os.path.join(syswow, "wine-sapi-tts32.dll"),
            os.path.join(sys32, "nvdaControllerClient64.dll"),
            os.path.join(sys32, "nvda_slave.exe"),
            os.path.join(syswow, "nvdaControllerClient32.dll"),
            os.path.join(syswow, "nvda_slave.exe"),
        ]
        for path in stale:
            with open(path, "wb") as fh:
                fh.write(b"old")
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        for path in stale:
            self.assertFalse(os.path.exists(path))

    def test_regsvr32_targets_the_system32_path(self):
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self.assertEqual(len(self._popen_calls), 1)
        cmd = self._popen_calls[0]
        self.assertIn("C:\\windows\\system32\\wine-sapi-tts.dll", cmd)
        self.assertNotIn("wine-sapi-tts64.dll", " ".join(cmd))
        self.assertNotIn("wine-sapi-tts32.dll", " ".join(cmd))

    def test_syswow_regsvr32_runs_when_present(self):
        prefix = self._make_prefix(with_syswow_regsvr=True)
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self.assertEqual(len(self._popen_calls), 2)
        self.assertIn("C:\\windows\\syswow64\\regsvr32.exe", self._popen_calls[1])
        self.assertIn("C:\\windows\\system32\\wine-sapi-tts.dll", self._popen_calls[1])

    def test_agents_mirror_into_their_system_dirs(self):
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
        syswow = os.path.join(prefix, "drive_c", "windows", "syswow64")
        agent64 = os.path.join(sys32, "wine-a11y-bridge.exe")
        agent32 = os.path.join(syswow, "wine-a11y-bridge32.exe")
        self.assertTrue(os.path.isfile(agent64))
        self.assertTrue(os.path.isfile(agent32))
        with open(agent64, "rb") as fh:
            self.assertEqual(fh.read(), b"payload-_AGENT_EXE")
        with open(agent32, "rb") as fh:
            self.assertEqual(fh.read(), b"payload-_AGENT32_EXE")

    def test_same_size_different_content_is_replaced(self):
        """The user's 2.1 requirement: a deployed file whose hash no longer
        matches the shipped one is replaced with the new version — even when
        both files have the exact same byte size (the old size-only check
        silently kept the stale copy in that case)."""
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
        dst = os.path.join(sys32, "wine-a11y-bridge.exe")
        self.assertEqual(open(dst, "rb").read(), b"payload-_AGENT_EXE")

        # Rebuild the source with DIFFERENT content of the SAME size.
        src = self.dummy["_AGENT_EXE"]
        with open(src, "wb") as fh:
            fh.write(b"payl04d-_AGENT_EXE")  # same length, different bytes
        self.assertEqual(os.path.getsize(src), os.path.getsize(dst))
        self.assertNotEqual(self.wb._file_sha256(src), self.wb._file_sha256(dst))

        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self.assertEqual(open(dst, "rb").read(), b"payl04d-_AGENT_EXE")

    def test_matching_hash_skips_the_copy(self):
        """An identical copy in the prefix is left untouched: no unlink, no
        rewrite — the inode survives when the hashes match."""
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        dst = os.path.join(prefix, "drive_c", "windows", "system32", "wine-a11y-bridge.exe")
        inode = os.stat(dst).st_ino
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self.assertEqual(os.stat(dst).st_ino, inode, "identical file was rewritten")

    def test_changed_sapi_content_triggers_registration_again(self):
        """Replacing a stale SAPI DLL (hash mismatch) must re-run regsvr32,
        exactly like a first install would."""
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self._popen_calls.clear()

        with open(self.dummy["_SAPI64_DLL"], "wb") as fh:
            fh.write(b"payload-_SAPI64-DLL-2.1.0")
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self.assertEqual(len(self._popen_calls), 1)
        self.assertIn("regsvr32", self._popen_calls[0])
        sys32 = os.path.join(prefix, "drive_c", "windows", "system32")
        self.assertEqual(open(os.path.join(sys32, "wine-sapi-tts.dll"), "rb").read(),
                         b"payload-_SAPI64-DLL-2.1.0")

    def test_no_registration_without_changes(self):
        prefix = self._make_prefix()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self._popen_calls.clear()
        self.wb._deploy_controller_dlls(prefix, wine_bin="/bin/false")
        self.assertEqual(self._popen_calls, [])


class UIAOverrideTests(unittest.TestCase):
    """The DllOverride for uiautomationcore must survive in every prefix —
    Proton/Steam prefix updates can wipe HKCU\\Software\\Wine\\DllOverrides
    between sessions, so the deploy re-asserts it (and falls back to writing
    user.reg directly when `wine reg add` cannot run)."""

    def setUp(self):
        import tempfile
        import wine_bridge
        self.wb = wine_bridge
        self.tmpdir = tempfile.mkdtemp(prefix="uia-override-")
        self.prefix = os.path.join(self.tmpdir, "pfx")
        os.makedirs(os.path.join(self.prefix, "drive_c", "windows", "system32"),
                    exist_ok=True)
        os.makedirs(os.path.join(self.prefix, "drive_c", "windows", "syswow64"),
                    exist_ok=True)
        self.userreg = os.path.join(self.prefix, "user.reg")
        with open(self.userreg, "w") as fh:
            fh.write('WINE REGISTRY Version 2\n\n[Software\\\\Wine\\\\DllOverrides]\n"winemenubuilder"=""\n')
        # Fake the UIA proxy source DLLs with the marker _is_uia_proxy looks
        # for, so the deploy loop runs without needing a real mingw build.
        self._orig_uia = {}
        for name in ("_UIA64_DLL", "_UIA32_DLL"):
            p = os.path.join(self.tmpdir, name + ".dll")
            with open(p, "wb") as fh:
                fh.write(b"wine_bridge_realuia proxy payload " + name.encode())
            self._orig_uia[name] = getattr(wine_bridge, name)
            setattr(wine_bridge, name, p)

    def tearDown(self):
        for name, val in self._orig_uia.items():
            setattr(self.wb, name, val)
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_override_absent_initially(self):
        self.assertFalse(self.wb._uia_override_in_regfile(self.prefix, "user.reg"))

    def test_write_override_to_userreg_inserts_under_section(self):
        self.wb._uia_write_override_to_regfile(self.prefix, "user.reg")
        self.assertTrue(self.wb._uia_override_in_regfile(self.prefix, "user.reg"))
        with open(self.userreg) as fh:
            text = fh.read()
        self.assertLess(text.index('"uiautomationcore"="native,builtin"'),
                        text.index('"winemenubuilder"=""'))

    def test_write_override_idempotent(self):
        self.wb._uia_write_override_to_regfile(self.prefix, "user.reg")
        before = open(self.userreg).read()
        self.wb._uia_write_override_to_regfile(self.prefix, "user.reg")
        after = open(self.userreg).read()
        self.assertEqual(before, after)

    def test_write_override_appends_section_when_missing(self):
        with open(self.userreg, "w") as fh:
            fh.write("WINE REGISTRY Version 2\n")
        self.wb._uia_write_override_to_regfile(self.prefix, "user.reg")
        self.assertTrue(self.wb._uia_override_in_regfile(self.prefix, "user.reg"))

    def test_write_override_to_systemreg_hklm(self):
        # system.reg (HKLM) gets the same override — belt and suspenders.
        sysreg = os.path.join(self.prefix, "system.reg")
        with open(sysreg, "w") as fh:
            fh.write('WINE REGISTRY Version 2\n\n[Software\\Wine\\DllOverrides]\n')
        self.wb._uia_write_override_to_regfile(self.prefix, "system.reg")
        self.assertTrue(self.wb._uia_override_in_regfile(self.prefix, "system.reg"))

    def test_deploy_no_override_written_hook_handles_uia(self):
        """The deploy stages the proxy DLL but writes NO DllOverride — the
        in-process hook patches UIA directly (works in every prefix). This is
        the v0.9 design: no override means no dependency on the launcher's
        DLL-override handling at all."""
        sys32 = os.path.join(self.prefix, "drive_c", "windows", "system32")
        proxy = os.path.join(sys32, "uiautomationcore.dll")
        with open(proxy, "wb") as fh:
            fh.write(b"wine_bridge_realuia deployed proxy")
        with open(os.path.join(self.prefix, "system.reg"), "w") as fh:
            fh.write('WINE REGISTRY Version 2\n\n[Software\\Wine\\DllOverrides]\n')
        self.wb._deploy_uia_proxy_dlls(self.prefix, wine_bin="/bin/false")
        # The proxy DLL stays staged as a dormant fallback...
        self.assertTrue(os.path.isfile(proxy))
        # ...but NO DllOverride is written (the hook patches UIA in-process).
        self.assertFalse(self.wb._uia_override_in_regfile(self.prefix, "user.reg"),
                         "no DllOverride should be written — hook handles UIA")
        self.assertFalse(self.wb._uia_override_in_regfile(self.prefix, "system.reg"))


class UIAUserSettingsTests(unittest.TestCase):
    """The conditional user_settings.py in the Proton install dir injects
    WINEDLLOVERRIDES for our proxy WITHOUT launch options — the researched
    best practice (Proton appends to a user WINEDLLOVERRIDES, never overwrites)."""

    def setUp(self):
        import tempfile
        import wine_bridge
        self.wb = wine_bridge
        self.tmp = tempfile.mkdtemp(prefix="uia-usettings-")
        # A fake Proton install: <tmp>/Proton 9/files/bin/wine64
        self.proton = os.path.join(self.tmp, "Proton 9")
        self.bindir = os.path.join(self.proton, "files", "bin")
        os.makedirs(self.bindir, exist_ok=True)
        self.wine_bin = os.path.join(self.bindir, "wine64")
        with open(self.wine_bin, "w") as fh:
            fh.write("#!/bin/sh\n")
        # A prefix whose system32 has our proxy marker.
        self.cdp = os.path.join(self.tmp, "compatdata", "123")
        self.pfx = os.path.join(self.cdp, "pfx")
        sys32 = os.path.join(self.pfx, "drive_c", "windows", "system32")
        os.makedirs(sys32, exist_ok=True)
        with open(os.path.join(sys32, "uiautomationcore.dll"), "wb") as fh:
            fh.write(b"wine_bridge_realuia proxy payload")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_proton_install_dir_from_wine_bin(self):
        self.assertEqual(self.wb._proton_install_dir(self.wine_bin, None), self.proton)

    def test_proton_install_dir_none_for_plain_wine(self):
        self.assertIsNone(self.wb._proton_install_dir("/usr/bin/wine64", None))
        self.assertIsNone(self.wb._proton_install_dir("", None))

    def test_proton_install_dir_from_steam_compat_tool_paths(self):
        d = self.wb._proton_install_dir("/usr/bin/wine64",
                                        {"STEAM_COMPAT_TOOL_PATHS": self.proton})
        self.assertEqual(d, self.proton)

    def test_writes_conditional_user_settings(self):
        self.wb._deploy_uia_user_settings(self.wine_bin, self.pfx, {})
        us = os.path.join(self.proton, "user_settings.py")
        self.assertTrue(os.path.isfile(us))
        text = open(us).read()
        self.assertIn(self.wb._UIA_USER_SETTINGS_MARKER, text)
        self.assertIn("WINEDLLOVERRIDES", text)
        self.assertIn("uiautomationcore=native,builtin", text)
        # Conditional on the proxy being present.
        self.assertIn("wine_bridge_realuia", text)

    def test_user_settings_is_valid_python_and_conditional(self):
        self.wb._deploy_uia_user_settings(self.wine_bin, self.pfx, {})
        us = os.path.join(self.proton, "user_settings.py")
        # Must import cleanly (no syntax errors).
        import importlib.util as u
        spec = u.spec_from_file_location("owb_us_test", us)
        mod = u.module_from_spec(spec)
        # Without STEAM_COMPAT_DATA_PATH set, the dict must stay empty
        # (no override leaks to other games).
        import os as _os
        old = _os.environ.pop("STEAM_COMPAT_DATA_PATH", None)
        try:
            spec.loader.exec_module(mod)
            self.assertEqual(mod.user_settings, {})
            # With STEAM_COMPAT_DATA_PATH pointing at our compatdata (whose
            # pfx holds the proxy), the override MUST appear.
            _os.environ["STEAM_COMPAT_DATA_PATH"] = self.cdp
            spec = u.spec_from_file_location("owb_us_test2", us)
            mod = u.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertIn("uiautomationcore=native,builtin",
                          mod.user_settings.get("WINEDLLOVERRIDES", ""))
        finally:
            if old is not None:
                _os.environ["STEAM_COMPAT_DATA_PATH"] = old
            else:
                _os.environ.pop("STEAM_COMPAT_DATA_PATH", None)

    def test_existing_user_settings_backed_up_and_merged(self):
        us = os.path.join(self.proton, "user_settings.py")
        with open(us, "w") as fh:
            fh.write('user_settings = {"PROTON_LOG": "1"}\n')
        self.wb._deploy_uia_user_settings(self.wine_bin, self.pfx, {})
        # Backup created.
        self.assertTrue(os.path.isfile(os.path.join(self.proton, "user_settings.user.bak.py")))
        # Our file replaces it (with the marker), but merges the backup in at runtime.
        self.assertIn(self.wb._UIA_USER_SETTINGS_MARKER, open(us).read())

    def test_no_user_settings_for_plain_wine(self):
        # Plain Wine install (no Proton root) -> no user_settings.py written.
        self.wb._deploy_uia_user_settings("/usr/bin/wine64", self.pfx, {})
        self.assertFalse(os.path.isfile(os.path.join("/usr", "user_settings.py")))


class AgentLaunchEnvTests(unittest.TestCase):
    """repair_agent_launch_env: host-safe env for exec'ing the launcher's wine.

    The captured game environment was assembled inside the Steam Runtime /
    pressure-vessel container. Launched from the host, a stale XAUTHORITY or
    a container-only LD_LIBRARY_PATH kills the wine/agent pair before it can
    answer — the exact "launch no-response" seen with Proton games.
    """

    def setUp(self):
        import tempfile

        from wine_bridge.wine_env import repair_agent_launch_env

        self.repair = repair_agent_launch_env
        self.tmpdir = tempfile.mkdtemp(prefix="winebridge-env-")
        # Fake Proton layout: <build>/bin/wine, <build>/lib64, <build>/lib
        self.lib64 = os.path.join(self.tmpdir, "lib64")
        self.lib = os.path.join(self.tmpdir, "lib")
        os.makedirs(self.lib64)
        os.makedirs(self.lib)
        self.wine_bin = os.path.join(self.tmpdir, "bin", "wine")
        os.makedirs(os.path.dirname(self.wine_bin))

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_container_and_missing_lib_dirs_are_dropped(self):
        host_dir = os.path.join(self.tmpdir, "hostlibs")
        os.makedirs(host_dir)
        env = {
            "LD_LIBRARY_PATH": ":".join([
                "/run/host/usr/lib/x86_64-linux-gnu",
                "/run/pressure_vessel/glue/64",
                "/usr/lib/pressure-vessel/overflow",
                "/nonexistent/libdir",
                host_dir,
            ]),
        }
        out = self.repair(env, self.wine_bin)
        parts = out["LD_LIBRARY_PATH"].split(":")
        self.assertEqual(parts[0], self.lib64)
        self.assertEqual(parts[1], self.lib)
        self.assertIn(host_dir, parts)
        for banned in ("/run/host/usr/lib/x86_64-linux-gnu",
                       "/run/pressure_vessel/glue/64",
                       "/usr/lib/pressure-vessel/overflow",
                       "/nonexistent/libdir"):
            self.assertNotIn(banned, parts)

    def test_stale_xauthority_is_removed(self):
        env = {"XAUTHORITY": os.path.join(self.tmpdir, "missing-xauth")}
        out = self.repair(env, self.wine_bin)
        self.assertNotIn("XAUTHORITY", out)
        env = {"XAUTHORITY": self.tmpdir}  # exists
        out = self.repair(env, self.wine_bin)
        self.assertEqual(out["XAUTHORITY"], self.tmpdir)

    def test_other_vars_pass_through_untouched(self):
        env = {"WINEPREFIX": "/pfx", "WINEDEBUG": "+loall", "STEAM_COMPAT_DATA_PATH": "/c"}
        out = self.repair(env, self.wine_bin)
        for key, value in env.items():
            self.assertEqual(out[key], value)
        # No inherited LD_LIBRARY_PATH: the wine build's own lib dirs are
        # still added so the loader finds its bundled libraries.
        self.assertEqual(
            out["LD_LIBRARY_PATH"].split(":")[:1], [self.lib64]
        )


class UniversalJoinEnvTests(unittest.TestCase):
    """_forward_env: full game-environ clone for joining the running session.

    The launch environment must be everything the focused process actually
    runs under — a whitelist silently omits launcher/runtime variables and
    the join fails in ways that are painful to diagnose. Only the variables
    that are actively dangerous to inherit are pruned.
    """

    def test_wineserversocket_fd_var_is_dropped(self):
        """The wine loader's WINESERVERSOCKET fd must never reach children.

        /proc/<pid>/environ keeps showing the stale bytes of variables the
        live process already unset. ntdll validates the number with fcntl()
        in the new process and dies instantly ("Bad server socket 38 : Bad
        file descriptor") because our supervisor children have no such fd.
        """
        from wine_bridge.wine_env import _forward_env

        env = {
            "WINESERVERSOCKET": "38",
            "WINEPREFIX": "/pfx",
            "LD_LIBRARY_PATH": "/real/dir",
        }
        out = _forward_env(env)
        self.assertNotIn("WINESERVERSOCKET", out)
        self.assertEqual(out["WINEPREFIX"], "/pfx")
        self.assertEqual(out["LD_LIBRARY_PATH"], "/real/dir")

    def test_ld_preload_and_audit_are_dropped(self):
        from wine_bridge.wine_env import _forward_env

        env = {"LD_PRELOAD": "/overlay.so", "LD_AUDIT": "/audit.so",
               "WINEPREFIX": "/pfx"}
        out = _forward_env(env)
        self.assertNotIn("LD_PRELOAD", out)
        self.assertNotIn("LD_AUDIT", out)
        self.assertIn("WINEPREFIX", out)

    def test_container_only_wine_paths_are_pruned(self):
        from wine_bridge.wine_env import _forward_env

        real_dir = os.path.dirname(os.path.abspath(__file__))
        env = {
            # A container tmpfs path that does not exist on the host.
            "WINESERVER": "/run/pressure_vessel/glue/wineserver",
            "WINEDLLPATH": "/run/pressure_vessel/glue/lib/wine",
            "WINELOADER": "/run/pressure_vessel/glue/bin/wine",
            "WINEPREFIX": "/pfx",
        }
        out = _forward_env(env)
        for var in ("WINESERVER", "WINEDLLPATH", "WINELOADER"):
            self.assertNotIn(var, out)
        self.assertIn("WINEPREFIX", out)
        # A host-existing path survives.
        out2 = _forward_env({"WINESERVER": real_dir})
        self.assertEqual(out2.get("WINESERVER"), real_dir)

    def test_everything_else_is_cloned_verbatim(self):
        """Full clone: arbitrary launcher vars pass through untouched."""
        from wine_bridge.wine_env import _forward_env

        env = {
            "SOME_LAUNCHER_TUNABLE": "42",
            "PRESSURE_VESSEL_SESSION": "abc",
            "WINEPREFIX": "/pfx",
            "STEAM_COMPAT_DATA_PATH": "/compatdata",
        }
        out = _forward_env(env)
        for key, value in env.items():
            self.assertEqual(out.get(key), value)


class ProcExeLoaderTests(unittest.TestCase):
    """_map_loader_exe: resolve the wine binary from the running exe link."""

    def setUp(self):
        import shutil
        import stat
        import tempfile

        self.tmpdir = tempfile.mkdtemp(prefix="winebridge-exe-")
        self._shutil = shutil

    def tearDown(self):
        self._shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _touch(self, name: str) -> str:
        path = os.path.join(self.tmpdir, name)
        with open(path, "wb") as fh:
            fh.write(b"#!/bin/sh\n")
        os.chmod(path, 0o755)
        return path

    def test_proton_preloader_maps_to_sibling_wine(self):
        from wine_bridge.wine_env import _map_loader_exe

        self._touch("wine64-preloader")
        wine = self._touch("wine")
        exe = os.path.join(self.tmpdir, "wine64-preloader")
        self.assertEqual(_map_loader_exe(exe), wine)

    def test_plain_wine_exe_is_used_as_is(self):
        from wine_bridge.wine_env import _map_loader_exe

        wine = self._touch("wine")
        self.assertEqual(_map_loader_exe(wine), wine)

    def test_non_wine_exe_returns_none(self):
        from wine_bridge.wine_env import _map_loader_exe

        other = self._touch("sleep")
        self.assertIsNone(_map_loader_exe(other))


class AgentReadyWaitTests(unittest.TestCase):
    """_supervisor_reader: event-driven READY handshake, no deadline."""

    def _ext(self) -> WineBridge:
        ext = WineBridge.__new__(WineBridge)
        ext._clients = {}
        ext._stop_event = __import__("threading").Event()
        ext._procs = {}
        return ext

    def _info(self, prefix: str) -> WineProcessInfo:
        from wine_bridge.wine_env import sock_for_prefix

        return WineProcessInfo(
            pid=0, wine_prefix=prefix, display=None, wayland_display=None,
            wine_bin="wine", sock_path=sock_for_prefix(prefix),
        )

    def test_supervisor_exit_without_ready_pops_the_proc(self):
        import io
        from types import SimpleNamespace

        ext = self._ext()
        info = self._info("/tmp/pfx-reader-eof")
        proc = SimpleNamespace(stdout=io.BytesIO(b""), poll=lambda: 1)
        ext._procs[info.wine_prefix] = proc
        ext._supervisor_reader(info, proc)
        self.assertEqual(ext._clients, {})
        self.assertNotIn(info.wine_prefix, ext._procs)

    def test_ready_without_agent_answer_stays_pending_not_fatal(self):
        """READY seen but nothing answers yet: the reader keeps waiting —
        nothing is stored, nothing fails; it simply retries until the
        supervisor exits (event-driven, no deadline)."""
        import io
        from types import SimpleNamespace
        from unittest.mock import patch

        ext = self._ext()
        prefix = os.path.join(os.path.dirname(os.path.abspath(__file__)), "no-such-pfx")
        info = self._info(prefix)
        polls = {"n": 0}

        def poll():
            polls["n"] += 1
            return None if polls["n"] <= 1 else 1

        proc = SimpleNamespace(stdout=io.BytesIO(b"READY\n"), poll=poll)
        with patch("time.sleep", lambda _s: None):
            ext._supervisor_reader(info, proc)
        self.assertEqual(ext._clients, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
