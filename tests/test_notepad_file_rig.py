"""Interactive notepad file-dialog rig: drives Wine notepad's Open, Save and
Save As flows end to end under real Wine and asserts the MSAA payload Orca
receives — dialog announcement (title + stripped-accelerator labels), the
file-name edit without its duplicate combo-container re-announcement, menu
items with shortcut and position, silent Save, and the resulting disk files.

Run: python3 tests/test_notepad_file_rig.py   (needs wine + xdotool + Xvfb)
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "extension", "wine_bridge"))

from client import WineBridgeClient  # noqa: E402

PREFIX = os.path.expanduser("~/.cache/linda-notepad-rig-prefix")
HELLO_TXT = os.path.join(PREFIX, "drive_c", "hello.txt")
OUT_TXT = os.path.join(PREFIX, "drive_c", "out.txt")
HELLO_BODY = "Wine bridge rig text\nSecond line\n"


def main() -> int:
    sock_bin = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")
    agent_exe = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-bridge.exe")
    sock_path = os.path.join("/tmp", f"owb-notepad-rig-{os.getpid()}.sock")

    os.makedirs(os.path.join(PREFIX, "drive_c"), exist_ok=True)
    with open(HELLO_TXT, "w", encoding="utf-8") as fh:
        fh.write(HELLO_BODY)
    if os.path.exists(OUT_TXT):
        os.remove(OUT_TXT)

    env = os.environ.copy()
    env["DISPLAY"] = f":{(os.getpid() % 70) + 30}"
    env["WINEPREFIX"] = PREFIX

    xvfb = subprocess.Popen(["Xvfb", env["DISPLAY"], "-screen", "0", "1024x768x24"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    events: list[dict] = []
    agent = app = client = None
    try:
        time.sleep(0.5)
        agent = subprocess.Popen([sock_bin, "--sock", sock_path, "--wine", "wine", "--agent", agent_exe],
                                 env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        client = WineBridgeClient(sock_path=sock_path, on_event=events.append)
        for _ in range(40):
            if os.path.exists(sock_path):
                try:
                    client.connect(timeout=0.5)
                    if client.ping():
                        break
                    client.close()
                except OSError:
                    pass
            time.sleep(0.15)
        assert client.connected, "Bridge client failed to connect"

        app = subprocess.Popen(["wine", "notepad"], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def wait_event(pred, timeout: float, what: str) -> dict:
            deadline = time.monotonic() + timeout
            start = len(events)
            while time.monotonic() < deadline:
                for e in reversed(events[start:]):
                    if pred(e):
                        return e
                # also scan everything (the first foreground may predate a
                # late assertion start point)
                for e in reversed(events):
                    if pred(e):
                        return e
                time.sleep(0.1)
            raise AssertionError(f"timed out waiting for {what}")

        def node(e: dict) -> dict:
            return e.get("node") or {}

        def key(k: str, wait: float = 1.0) -> None:
            subprocess.run(["xdotool", "key", k], env=env, check=False)
            time.sleep(wait)

        def type_text(t: str) -> None:
            subprocess.run(["xdotool", "type", "--", t], env=env, check=False)
            time.sleep(0.4)

        def fg_names() -> list[str]:
            return [node(e).get("name") or "" for e in events if e.get("event") == "foreground"]

        # --- 1. notepad is up and announced ---
        wait_event(lambda e: e.get("event") == "foreground"
                   and "notepad" in (node(e).get("name") or "").lower(),
                   30.0, "notepad foreground window")
        print("1. notepad foreground:", fg_names()[-1])

        # --- 2. Ctrl+O opens the Open dialog, announced once, labels stripped ---
        key("ctrl+o", 1.8)
        dlg = wait_event(lambda e: e.get("event") == "foreground"
                         and node(e).get("className") == "#32770",
                         8.0, "Open dialog foreground")
        dlg_node = node(dlg)
        print("2. dialog:", dlg_node.get("name"), "| desc:", dlg_node.get("description"))
        assert "open" in (dlg_node.get("name") or "").lower(), f"expected Open dialog, got {dlg_node.get('name')!r}"
        desc = dlg_node.get("description") or ""
        assert desc and "&" not in desc, f"dialog description still carries accelerators: {desc!r}"
        assert "File name:" in desc, f"dialog description missing labels: {desc!r}"

        # the file-name edit is announced, its combo container is NOT repeated
        focus_names = [(node(e).get("name"), node(e).get("className"))
                       for e in events if e.get("event") == "focus"]
        edit_focus = [(n, c) for n, c in focus_names if c == "Edit" and n == "*.txt"]
        combo_focus = [(n, c) for n, c in focus_names if c == "ComboBoxEx32" and n == "*.txt"]
        assert edit_focus, f"file-name edit never announced: {focus_names[-8:]}"
        assert not combo_focus, f"combo container re-announced the edit (dedupe failed): {combo_focus}"
        print("3. file-name edit announced once, combo duplicate suppressed")

        # --- 4. Tab walks the dialog controls ---
        key("Tab", 0.9)
        f = client.get_focus()
        assert f and f.get("name") == "Text files (*.txt)", f"files-of-type combo not announced: {f}"
        key("Tab", 0.9)
        f = client.get_focus()
        assert f and "Open" in (f.get("name") or ""), f"Open button not announced: {f}"
        print("4. Tab cycle: combo + Open button announced:", f.get("name"))

        # --- 5. open C:\hello.txt through the dialog ---
        key("alt+n", 0.8)
        type_text(r"C:\hello.txt")
        key("Return", 2.2)
        wait_event(lambda e: e.get("event") == "nameChange"
                   and "hello.txt" in (node(e).get("name") or ""),
                   8.0, "notepad title change to hello.txt")
        f = client.get_focus()
        assert f and f.get("className") == "Edit" and "Wine bridge rig text" in (f.get("value") or ""), \
            f"editor content not readable after open: {f}"
        print("5. hello.txt opened; editor value readable:", repr((f.get("value") or "")[:40]))

        # --- 6. Ctrl+S on an opened file saves silently, no dialog ---
        type_text("APPENDED-FOR-SAVE\n")
        marked = len(events)
        key("ctrl+s", 1.8)
        late_fgs = [n for n in fg_names() if "save" in n.lower()]
        assert not late_fgs, f"Ctrl+S unexpectedly opened a dialog: {late_fgs}"
        with open(HELLO_TXT, encoding="utf-8") as fh:
            saved = fh.read()
        assert "APPENDED-FOR-SAVE" in saved, f"silent Save did not reach disk: {saved[:80]!r}"
        print("6. Ctrl+S saved silently to disk (no Save As dialog)")
        _ = marked  # events since the save already inspected above

        # --- 7. Alt+F opens the File menu; Save/Save As items carry pos + shortcut ---
        key("alt+f", 1.2)

        def menu_node(substr: str) -> dict | None:
            for e in reversed(events):
                n = node(e)
                if e.get("event") == "focus" and n.get("className") == "#32768" \
                        and substr in (n.get("name") or ""):
                    return n
            return None

        def menu_node_exact(name: str) -> dict | None:
            for e in reversed(events):
                n = node(e)
                if e.get("event") == "focus" and n.get("className") == "#32768" \
                        and (n.get("name") or "") == name:
                    return n
            return None

        file_item = menu_node("File")
        assert file_item, f"menubar item File never announced: {fg_names()[-3:]}"
        assert file_item.get("role") == 11, f"menubar item role should be 11: {file_item}"
        assert file_item.get("description"), f"menu item missing owner-title description: {file_item}"

        save_plain = save_item = None
        for _ in range(4):
            key("Down", 0.8)
            save_plain = save_plain or menu_node_exact("Save")
            save_item = save_item or menu_node_exact("Save As...")
            if save_plain and save_item:
                break
        assert save_plain, "Save menu item never announced"
        assert save_plain.get("shortcut") == "Ctrl+S", f"Save shortcut missing: {save_plain}"
        assert save_plain.get("pos") == [3, 8, 0], f"Save position unexpected: {save_plain.get('pos')}"
        assert save_item, "Save As... menu item never announced"
        assert save_item.get("pos") == [4, 8, 0], f"Save As position unexpected: {save_item.get('pos')}"
        print("7. File menu: Save", save_plain.get("pos"), "Ctrl+S; Save As...", save_item.get("pos"))

        # --- 8. Enter opens Save As; dialog announced, Tab cycle, save C:\out.txt ---
        key("Return", 2.0)
        dlg2 = wait_event(lambda e: e.get("event") == "foreground"
                          and node(e).get("className") == "#32770"
                          and "save" in (node(e).get("name") or "").lower(),
                          8.0, "Save As dialog foreground")
        print("8. Save As dialog:", node(dlg2).get("name"), "| desc:", node(dlg2).get("description"))
        assert "&" not in (node(dlg2).get("description") or ""), "Save As labels still carry accelerators"
        key("Tab", 0.9)
        f = client.get_focus()
        assert f and f.get("name") == "Text files (*.txt)", f"Save As combo not announced: {f}"
        key("Tab", 0.9)
        f = client.get_focus()
        assert f and (f.get("name") or "").lstrip("&").lower() == "save", f"Save button not announced: {f}"
        key("alt+n", 0.8)
        type_text(r"C:\out.txt")
        key("Return", 2.4)
        wait_event(lambda e: e.get("event") == "nameChange"
                   and "out.txt" in (node(e).get("name") or ""),
                   8.0, "notepad title change to out.txt")
        assert os.path.isfile(OUT_TXT), "Save As did not write C:\\out.txt"
        with open(OUT_TXT, encoding="utf-8") as fh:
            body = fh.read()
        assert "APPENDED-FOR-SAVE" in body, f"out.txt missing editor content: {body[:80]!r}"
        f = client.get_focus()
        assert f and f.get("className") == "Edit" and "APPENDED-FOR-SAVE" in (f.get("value") or ""), \
            f"focus not restored to the editor after Save As: {f}"
        print("9. Save As wrote C:\\out.txt; title + disk + focus verified")

        print("ALL NOTEPAD FILE-DIALOG CHECKS PASSED!")
        return 0
    finally:
        subprocess.run(["wineserver", "-k"], env=env, check=False)
        for p in (app, agent, client, xvfb):
            try:
                if p is client:
                    client.close()
                elif p is not None:
                    p.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
