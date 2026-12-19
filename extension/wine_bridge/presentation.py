"""Formats Wine bridge MSAA/UIA nodes as Orca speech and braille text.

This module replaces the ``WineNVDAObject`` layer of the original NVDA
add-on: Orca user extensions receive no AT-SPI objects for Wine windows,
so events from the ``wine-a11y-bridge`` agent are formatted into plain
strings and presented through the Orca controller API instead.

Note the scope: only the bridge's own MSAA/UIA events are formatted here.
Text that Prism and the other controller clients hand over through the
NVDA Controller RPC ("controllerSpeak") is the program's own wording and
reaches Orca untouched.
"""

from __future__ import annotations

import re
from typing import Any

# MSAA role IDs -> readable labels (from Win32 oleacc.h)
# Corrected MSAA role table (oleacc.h — the old table was shifted by one
# from 0x1C onward: push buttons announced as "check box" and so on).
_MSAA_ROLE_MAP: dict[int, str] = {
    0x01: "title bar",
    0x02: "menu bar",
    0x03: "scroll bar",
    0x04: "grip",
    0x05: "sound",
    0x06: "cursor",
    0x07: "caret",
    0x08: "alert",
    0x09: "window",
    0x0B: "menu",
    0x0C: "menu item",
    0x0D: "tooltip",
    0x0E: "application",
    0x0F: "document",
    0x10: "panel",
    0x11: "chart",
    0x12: "dialog",
    0x14: "grouping",
    0x15: "separator",
    0x16: "tool bar",
    0x17: "status bar",
    0x18: "table",
    0x19: "column header",
    0x1A: "row header",
    0x1B: "tear off menu",
    0x1C: "table column",
    0x1D: "table row",
    0x1E: "table cell",
    0x1F: "link",
    0x20: "help balloon",
    0x21: "character",
    0x22: "list",
    0x23: "list item",
    0x24: "tree",
    0x25: "tree item",
    0x26: "page tab",
    0x27: "page",
    0x28: "indicator",
    0x29: "image",
    0x2A: "text",
    0x2B: "edit field",
    0x2C: "push button",
    0x2D: "check box",
    0x2E: "radio button",
    0x2F: "combo box",
    0x30: "combo box",
    0x31: "progress bar",
    0x32: "dial",
    0x33: "hot key field",
    0x34: "slider",
    0x35: "spin button",
    0x36: "diagram",
    0x37: "animation",
    0x38: "equation",
    0x39: "drop down button",
    0x3A: "menu button",
    0x3B: "drop down grid button",
    0x3C: "white space",
    0x3D: "page tab list",
    0x3E: "clock",
    0x3F: "split button",
    0x40: "IP address",
    0x41: "tree view button",
}

# Win32 className fallback (used when Wine's oleacc returns generic ROLE_SYSTEM_CLIENT = 0x0A)
_CLASS_ROLE_MAP: dict[str, str] = {
    "button": "push button",
    "edit": "edit field",
    "richedit20w": "edit field",
    "richedit20a": "edit field",
    "richedit50w": "edit field",
    "richedit50a": "edit field",
    "richedit60w": "edit field",
    "static": "text",
    "combobox": "combo box",
    "listbox": "list",
    "syslistview32": "list",
    "systreeview32": "tree",
    "systabcontrol32": "page tab list",
    "msctls_statusbar32": "status bar",
    "msctls_trackbar32": "slider",
    "msctls_progress32": "progress bar",
    "msctls_updown32": "spin button",
    "syslink": "link",
    "toolbarwindow32": "tool bar",
    "rebarwindow32": "tool bar",
    "sysheader32": "column header",
    "sysdatetimepick32": "combo box",
    "sysmonthcal32": "calendar",
    "sysipaddress32": "edit field",
    "msctls_hotkey32": "edit field",
    "msctls_netaddress": "edit field",
    "comboboxex32": "combo box",
    "sysanimate32": "animation",
    "scrollbar": "scroll bar",
    "tooltips_class32": "tooltip",
    "#32770": "dialog",
    "#32768": "menu",
    # Web content hosts (MSHTML / Chromium render host) — Orca reads a web
    # page's document as "document", so the class fallback must say it too.
    "internet explorer_server": "document",
    "chrome_renderwidgethosthwnd": "document",
    "mozilladocviewclass": "document",
}

# UIA ControlTypeId fallback
_UIA_ROLE_MAP: dict[int, str] = {
    50000: "push button",
    50001: "calendar",
    50002: "check box",
    50003: "combo box",
    50004: "edit field",
    50005: "link",
    50006: "image",
    50007: "list item",
    50008: "list",
    50009: "menu",
    50010: "menu bar",
    50011: "menu item",
    50012: "progress bar",
    50013: "radio button",
    50014: "scroll bar",
    50015: "slider",
    50016: "spin button",
    50017: "status bar",
    50018: "page tab",
    50019: "page tab list",
    50020: "text",
    50021: "tool bar",
    50022: "tooltip",
    50023: "tree",
    50024: "tree item",
    50025: "custom",
    50026: "grouping",
    50027: "thumb",
    50028: "data grid",
    50029: "data item",
    50030: "document",
    50031: "split button",
    50032: "window",
    50033: "panel",
    50034: "header",
    50035: "header item",
    50036: "table",
    50037: "title bar",
    50038: "separator",
    50040: "tool bar",
    50041: "header item",
}

# MSAA state bitmask -> readable label
_MSAA_STATE_MAP: list[tuple[int, str]] = [
    (0x00000001, "unavailable"),
    (0x00000002, "selected"),
    (0x00000004, "focused"),
    (0x00000008, "pressed"),
    (0x00000010, "checked"),
    (0x00000020, "half checked"),
    (0x00000040, "read only"),
    (0x00000080, "hot tracked"),
    (0x00000100, "default button"),
    (0x00000200, "expanded"),
    (0x00000400, "collapsed"),
    (0x00000800, "busy"),
    (0x00400000, "linked"),
    (0x00800000, "visited"),
    (0x01000000, "multi selectable"),
    (0x20000000, "protected"),
    (0x40000000, "has popup"),
]
_STATE_FOCUSABLE = 0x00100000

# --- Linda-style snapshot fields (v2.3.0+) --------------------------------
# The agent resolves roles/states Wine-side into NVDA controlTypes names
# ("BUTTON", "CHECKBOX", "FOCUSED", ...) — see wine-agent/bridge_snapshot.c.
# These tables translate those finished names into Orca speech labels; the
# numeric maps above remain only as a fallback for agents older than v2.3.

_NVDA_ROLE_LABELS: dict[str, str] = {
    "UNKNOWN": "unknown",
    "WINDOW": "window",
    "TITLEBAR": "title bar",
    "PANE": "panel",
    "DIALOG": "dialog",
    "CHECKBOX": "check box",
    "RADIOBUTTON": "radio button",
    "STATICTEXT": "text",
    "EDITABLETEXT": "edit field",
    "PASSWORDEDIT": "password field",
    "BUTTON": "push button",
    "MENUBAR": "menu bar",
    "MENUITEM": "menu item",
    "POPUPMENU": "menu",
    "MENU": "menu",
    "COMBOBOX": "combo box",
    "DROPLIST": "combo box",
    "LIST": "list",
    "LISTITEM": "list item",
    "GRAPHIC": "image",
    "TOOLTIP": "tooltip",
    "LINK": "link",
    "TREEVIEW": "tree",
    "TREEVIEWITEM": "tree item",
    "TAB": "page tab",
    "TABCONTROL": "page tab list",
    "SLIDER": "slider",
    "PROGRESSBAR": "progress bar",
    "SCROLLBAR": "scroll bar",
    "STATUSBAR": "status bar",
    "TABLE": "table",
    "DATAGRID": "data grid",
    "DATAITEM": "data item",
    "TABLECELL": "table cell",
    "TABLECOLUMN": "table column",
    "TABLEROW": "table row",
    "TABLECOLUMNHEADER": "column header",
    "TABLEROWHEADER": "row header",
    "HEADER": "header",
    "HEADERITEM": "header item",
    "FRAME": "frame",
    "TOOLBAR": "tool bar",
    "DROPDOWNBUTTON": "drop down button",
    "MENUBUTTON": "menu button",
    "SPLITBUTTON": "split button",
    "DROPDOWNBUTTONGRID": "drop down grid button",
    "TOGGLEBUTTON": "toggle button",
    "SEPARATOR": "separator",
    "GROUPING": "grouping",
    "PROPERTYPAGE": "page",
    "ALERT": "alert",
    "ANIMATION": "animation",
    "CALENDAR": "calendar",
    "CANVAS": "canvas",
    "CAPTION": "caption",
    "CARET": "caret",
    "CHARACTER": "character",
    "CHART": "chart",
    "CLOCK": "clock",
    "CURSOR": "cursor",
    "DIAL": "dial",
    "DIAGRAM": "diagram",
    "DOCUMENT": "document",
    "APPLICATION": "application",
    "EQUATION": "equation",
    "FOOTER": "footer",
    "FOOTNOTE": "footnote",
    "FORM": "form",
    "GRIP": "grip",
    "HEADING": "heading",
    "HELPBALLOON": "help balloon",
    "HOTKEYFIELD": "hot key field",
    "ICON": "icon",
    "IPADDRESS": "IP address",
    "LABEL": "label",
    "MATH": "math",
    "NOTE": "note",
    "PAGE": "page",
    "PARAGRAPH": "paragraph",
    "RADIOMENUITEM": "radio menu item",
    "CHECKMENUITEM": "check menu item",
    "SECTION": "section",
    "SOUND": "sound",
    "TERMINAL": "terminal",
    "THUMB": "thumb",
    "TREEVIEWBUTTON": "tree view button",
    "TEAROFFMENU": "tear off menu",
    "WHITESPACE": "white space",
    "MARQUEED": "marquee",
    "BORDER": "border",
    "HOTTRACKED": "hot tracked",
}

_NVDA_STATE_LABELS: dict[str, str] = {
    "UNAVAILABLE": "unavailable",
    "SELECTED": "selected",
    "FOCUSED": "focused",
    "PRESSED": "pressed",
    "CHECKED": "checked",
    "HALFCHECKED": "half checked",
    "READONLY": "read only",
    "HOTTRACKED": "hot tracked",
    "DEFAULT": "default button",
    "EXPANDED": "expanded",
    "COLLAPSED": "collapsed",
    "BUSY": "busy",
    "MARQUEED": "marquee",
    "ANIMATED": "animated",
    "INVISIBLE": "invisible",
    "OFFSCREEN": "offscreen",
    "SIZEABLE": "sizable",
    "MOVEABLE": "moveable",
    "FOCUSABLE": "focusable",
    "SELECTABLE": "selectable",
    "LINKED": "linked",
    "VISITED": "visited",
    "MULTISELECTABLE": "multi selectable",
    "PROTECTED": "protected",
    "HASPOPUP": "has popup",
}


def _role_words(text: str) -> list[str]:
    """Lowercased word list of a name/role label ("Push Button" -> ["push", "button"])."""
    return [w for w in re.split(r"[^a-z0-9]+", str(text).lower()) if w]


def role_in_name(name: str, role: str) -> bool:
    """True when the accessible name already carries the role's wording.

    Programs that name their controls "Hello button" or "Sound check box"
    would otherwise be announced as "Hello button, push button" — the double
    role. Orca reads such a control once: "Hello button".
    """
    name_words = _role_words(name)
    role_words = _role_words(role)
    if not name_words or not role_words:
        return False
    if len(name_words) >= len(role_words) and name_words[-len(role_words):] == role_words:
        return True
    return name_words[-1] == role_words[-1]


def resolve_role(node: dict[str, Any]) -> str:
    """Return a readable role label for a bridge node.

    v2.3 agents resolve the role Wine-side (Linda model): node["role"] is
    already an NVDA controlTypes name ("BUTTON", "CHECKBOX", ...) — the
    label table below turns it into Orca speech wording. Agents older than
    v2.3 carry the MSAA role number, and the numeric tables (kept below)
    resolve it instead.
    """
    raw_role = node.get("role")
    if isinstance(raw_role, str) and raw_role:
        return _NVDA_ROLE_LABELS.get(raw_role.upper(), "unknown")
    msaa_role = int(raw_role or 0)
    if msaa_role in _MSAA_ROLE_MAP:
        return _MSAA_ROLE_MAP[msaa_role]
    cls = str(node.get("className") or "").lower()
    id_child = int(node.get("idChild") or 0)
    item_handle = str(node.get("itemHandle") or "0x0")
    if id_child > 0 or item_handle not in ("", "0x0"):
        if cls in ("listbox", "combolbox", "syslistview32"):
            return "list item"
        if cls == "systreeview32":
            return "tree item"
        if cls == "systabcontrol32":
            return "page tab"
        if cls == "toolbarwindow32":
            return "push button"
        if cls == "sysheader32":
            return "column header"
    if cls in _CLASS_ROLE_MAP:
        return _CLASS_ROLE_MAP[cls]
    uia_type = int(node.get("uiaControlType") or 0)
    if uia_type in _UIA_ROLE_MAP:
        return _UIA_ROLE_MAP[uia_type]
    return "window"


def resolve_states(node: dict[str, Any], detailed: bool = False) -> list[str]:
    """Return the readable state labels of a bridge node.

    v2.3 agents send node["states"] as a list of NVDA controlTypes state
    names (["FOCUSED", "CHECKED", ...]) — Wine-side resolved, Linda model.
    Agents older than v2.3 send the MSAA bitmask; the numeric table below
    resolves that instead.
    """
    raw = node.get("states")
    if isinstance(raw, (list, tuple, set, frozenset)):
        labels = []
        for name in raw:
            if not isinstance(name, str):
                continue
            label = _NVDA_STATE_LABELS.get(name.upper())
            if label and label not in labels:
                labels.append(label)
        if detailed and "focusable" not in labels:
            labels.append("focusable")
        return labels
    bits = int(raw or 0)
    labels = [label for mask, label in _MSAA_STATE_MAP if bits & mask]
    if detailed and bits & _STATE_FOCUSABLE:
        labels.append("focusable")
    return labels


def _position_parts(node: dict[str, Any]) -> list[str]:
    """Return "item x of y" / "level n" fragments for a node.

    v2.3 agents (Linda model) send "posInSet"/"setSize"/"level" fields;
    older agents packed them into the "pos" array.
    """
    pos_in_set = node.get("posInSet")
    size_in_set = node.get("setSize")
    level = node.get("level")
    parts: list[str] = []
    if pos_in_set is not None or size_in_set is not None:
        try:
            idx = int(pos_in_set or 0)
            total = int(size_in_set or 0)
        except (TypeError, ValueError):
            idx = total = 0
        if idx > 0 and total > 0:
            parts.append(f"{idx} of {total}")
        try:
            lvl = int(level or 0)
        except (TypeError, ValueError):
            lvl = 0
        if lvl > 0:
            parts.append(f"level {lvl}")
        return parts
    pos = node.get("pos")
    if isinstance(pos, list) and len(pos) >= 2:
        try:
            idx = int(pos[0])
            total = int(pos[1])
        except (TypeError, ValueError):
            return parts
        if idx > 0 and total > 0:
            parts.append(f"{idx} of {total}")
        if len(pos) >= 3 and int(pos[2]) > 0:
            parts.append(f"level {int(pos[2])}")
    return parts


def _table_parts(node: dict[str, Any]) -> list[str]:
    tbl = node.get("table")
    parts: list[str] = []
    if isinstance(tbl, dict):
        if tbl.get("row"):
            row = int(tbl["row"])
            col = int(tbl["col"]) if tbl.get("col") else 0
            if col:
                parts.append(f"row {row}, column {col}")
            else:
                parts.append(f"row {row}")
    return parts


def current_line_text(node: dict[str, Any]) -> str:
    """Return the current line of an Edit/RichEdit node around the caret offset."""
    value = node.get("value")
    if value is None:
        return ""
    text = str(value)
    caret = node.get("caret")
    offset = 0
    if isinstance(caret, list) and caret:
        try:
            offset = max(0, min(int(caret[0]), len(text)))
        except (TypeError, ValueError):
            offset = 0
    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    if end == -1:
        end = len(text)
    return text[start:end]


# A crossed control character has no letter form; name the ones that carry
# meaning the way Orca names them.
_CROSSED_CHAR_NAMES = {" ": "space", "\t": "tab", "*": "star"}


def caret_speech(node: dict[str, Any], prev_offset: int | None = None) -> str:
    """Speech for caret movement inside an editable field, Orca style.

    Moving the caret by exactly one position (the Left/Right arrows) reads
    the single character the caret just crossed, so arrowing through a text
    control reads it character by character. Windows Edit controls place the
    caret index between characters, so a Right move (offset grows by one)
    crosses the character now left of the caret, and a Left move (offset
    shrinks by one) crosses the character now right of it.

    Any bigger jump — Up/Down, Home/End, PageUp/PageDown, a mouse click —
    reads the line the caret landed on. A shifted move reads the newly
    selected text, "... selected". Returns "" to say nothing (for instance
    when the crossed character is the newline, or the caret cannot be
    resolved).
    """
    value = node.get("value")
    if value is None:
        return ""
    text = str(value)
    caret = node.get("caret")
    if not (isinstance(caret, list) and caret):
        return current_line_text(node)
    try:
        start = max(0, min(int(caret[0]), len(text)))
        end = max(0, min(int(caret[1]), len(text))) if len(caret) > 1 else start
    except (TypeError, ValueError):
        return current_line_text(node)

    if end > start:
        selected = text[start:end].replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        return f"{selected} selected" if selected.strip() else ""

    if prev_offset is not None and start - prev_offset == 1:
        crossed = text[start - 1]  # Right: the character the caret moved onto's left
    elif prev_offset is not None and start - prev_offset == -1:
        crossed = text[start]      # Left: the character just passed over
    else:
        return current_line_text(node)

    if crossed in ("\r", "\n"):
        return ""
    return _CROSSED_CHAR_NAMES.get(crossed, crossed)


def _is_editable(node: dict[str, Any], role: str) -> bool:
    if role == "edit field":
        return True
    cls = str(node.get("className") or "").lower()
    return cls.startswith("richedit") or cls == "edit"


def format_node(node: dict[str, Any], event: str = "focus", verbosity: str = "brief",
                prev_caret: int | None = None) -> str:
    """Format a bridge node for presentation, or return "" to present nothing.

    Ports the presentation behaviour that NVDA/Linda provided through its
    NVDAObject event system (gainFocus, nameChange, valueChange, stateChange,
    caret, menuStart, selection) onto plain text presentation.

    ``prev_caret`` carries the caret offset this control reported on the
    previous caret event, so single-position moves read the crossed
    character instead of the whole line.
    """
    name = str(node.get("name") or "")
    value = node.get("value")
    value_text = str(value) if value is not None else ""
    role = resolve_role(node)
    detailed = verbosity == "detailed"

    if event == "menuEnd":
        return ""
    if event == "caret":
        return caret_speech(node, prev_offset=prev_caret)
    if event == "nameChange":
        if not name:
            return ""
        return f"Name changed to {name}." if detailed else name
    if event == "valueChange":
        if not value_text:
            return ""
        if detailed:
            parts = [part for part in (name, role) if part]
            parts.append(value_text)
            return ", ".join(parts)
        return value_text

    # focus / foreground / selection / stateChange / menuStart
    states = resolve_states(node, detailed=detailed)
    # Orca never says "focused": the control that gains focus is announced
    # as "name, role" and that is the whole story. The focus bit travels on
    # every focused node and on the stateChange that follows, so it is
    # filtered from every event, not only focus.
    states = [s for s in states if s != "focused"]

    # NVDA/Linda-style negative states: an unchecked check box is announced
    # as "not checked", and a selectable item that lost the selection says
    # "not selected" — silence would read as "still selected" to many users.
    raw_states = node.get("states")
    if isinstance(raw_states, (list, tuple, set, frozenset)):
        # Linda model: states are names; check membership directly.
        names = {str(s).upper() for s in raw_states if isinstance(s, str)}
        if role == "check box" and "CHECKED" not in names and "HALFCHECKED" not in names:
            states.append("not checked")
        elif role == "radio button" and "CHECKED" not in names and "SELECTED" not in names:
            states.append("not selected")
        elif (
            role in ("list item", "tree item", "table cell", "table row", "page tab")
            and "SELECTABLE" in names
            and "SELECTED" not in names
        ):
            states.append("not selected")
    else:
        try:
            bits = int(raw_states or 0)
        except (TypeError, ValueError):
            bits = 0
        if role == "check box" and not (bits & 0x00000010) and not (bits & 0x00000020):
            states.append("not checked")
        elif role == "radio button" and not (bits & 0x00000002):
            states.append("not selected")
        elif (
            role in ("list item", "tree item", "table cell", "table row", "page tab")
            and (bits & 0x00200000)
            and not (bits & 0x00000002)
        ):
            states.append("not selected")

    parts: list[str] = []
    if _is_editable(node, role):
        line = current_line_text(node)
        if line:
            parts.append(line)
        elif name:
            # An empty field still says its label ("File name:, edit field") —
            # the user must never land in an unnamed, silent edit box.
            parts.append(name)
        caret = node.get("caret")
        if isinstance(caret, list) and len(caret) >= 2 and detailed:
            try:
                start, end = int(caret[0]), int(caret[1])
                if end > start:
                    parts.append(f"{end - start} characters selected")
            except (TypeError, ValueError):
                pass
        if role and not (name and role_in_name(name, role)):
            parts.append(role)
    else:
        if name:
            parts.append(name)
        if role and role != "window" and not (name and role_in_name(name, role)):
            parts.append(role)
        if value_text and value_text != name and role not in ("text",):
            parts.append(value_text)

    parts.extend(_position_parts(node))
    parts.extend(_table_parts(node))
    parts.extend(states)
    # Description and shortcut read on every verbosity — NVDA reads both by
    # default, and they were the only real content of "Detailed" here.
    description = node.get("description")
    if description:
        parts.append(str(description))
    shortcut = node.get("shortcut")
    if shortcut:
        parts.append(str(shortcut))
    return ", ".join(part for part in parts if part)
