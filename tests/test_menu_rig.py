"""Interactive menubar rig test: File/Edit/Options menus driven with the
keyboard, verifying the full wine-access menu payload the agent now emits —
name, shortcut, submenu role, checked and disabled states, position/count,
and the owner-window title as description."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "extension", "wine_bridge"))

from client import WineBridgeClient  # noqa: E402

# A plain Win32 app with a classic menubar. Menu layout (1-based positions
# exclude separators, include disabled items — the native reader convention):
#   File:    New(1)  Open...(2)  Save As...(3, disabled)  ---  Exit(4)
#   Edit:    Copy(1)  Auto-save(2, checked)
#   Options: Read-only mode(1, checked)  Advanced(2, submenu -> Expert mode)
#   Help:    About(1)
TEST_APP_C = r"""
#include <windows.h>

LRESULT CALLBACK WndProc(HWND h, UINT m, WPARAM w, LPARAM l) {
    if (m == WM_COMMAND && LOWORD(w) == 104) PostQuitMessage(0);
    if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
    return DefWindowProcW(h, m, w, l);
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, PWSTR cmd, int show) {
    (void)prev; (void)cmd;
    WNDCLASSW wc = {0};
    wc.lpfnWndProc = WndProc;
    wc.hInstance = inst;
    wc.lpszClassName = L"MenuTestWnd";
    wc.hCursor = LoadCursor(NULL, IDC_ARROW);
    RegisterClassW(&wc);
    HWND wnd = CreateWindowExW(0, L"MenuTestWnd", L"Menu Test App",
        WS_OVERLAPPEDWINDOW | WS_VISIBLE, 60, 60, 640, 480,
        NULL, NULL, inst, NULL);
    HMENU advanced = CreatePopupMenu();
    AppendMenuW(advanced, MF_STRING, 401, L"&Expert mode");
    HMENU file = CreatePopupMenu();
    AppendMenuW(file, MF_STRING, 101, L"&New");
    AppendMenuW(file, MF_STRING, 102, L"&Open...\tCtrl+O");
    AppendMenuW(file, MF_STRING | MF_GRAYED, 103, L"Save &As...");
    AppendMenuW(file, MF_SEPARATOR, 0, NULL);
    AppendMenuW(file, MF_STRING, 104, L"E&xit");
    HMENU edit = CreatePopupMenu();
    AppendMenuW(edit, MF_STRING, 201, L"&Copy\tCtrl+C");
    AppendMenuW(edit, MF_STRING | MF_CHECKED, 202, L"Auto-save");
    HMENU options = CreatePopupMenu();
    AppendMenuW(options, MF_STRING | MF_CHECKED, 301, L"&Read-only mode");
    AppendMenuW(options, MF_POPUP, (UINT_PTR)advanced, L"&Advanced");
    HMENU help = CreatePopupMenu();
    AppendMenuW(help, MF_STRING, 501, L"&About");
    HMENU bar = CreateMenu();
    AppendMenuW(bar, MF_POPUP, (UINT_PTR)file, L"&File");
    AppendMenuW(bar, MF_POPUP, (UINT_PTR)edit, L"&Edit");
    AppendMenuW(bar, MF_POPUP, (UINT_PTR)options, L"&Options");
    AppendMenuW(bar, MF_POPUP, (UINT_PTR)help, L"&Help");
    SetMenu(wnd, bar);
    ShowWindow(wnd, show);
    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    return 0;
}
"""


def main() -> int:
        agent_exe = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-bridge.exe")
        sock_bin = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")
        tmpdir = tempfile.mkdtemp(prefix="linda-menu-rig-")
        c_path = os.path.join(tmpdir, "apptest.c")
        exe_path = os.path.join(tmpdir, "apptest.exe")
        sock_path = os.path.join(tmpdir, "bridge.sock")
        with open(c_path, "w", encoding="utf-8") as f:
                f.write(TEST_APP_C)

        subprocess.run(
                ["x86_64-w64-mingw32-gcc", "-O2", "-municode", "-mwindows", c_path, "-o", exe_path, "-luser32", "-lgdi32"],
                check=True,
        )

        display = f":{(os.getpid() % 70) + 30}"
        xvfb = subprocess.Popen(["Xvfb", display, "-screen", "0", "1024x768x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        env = os.environ.copy()
        env["DISPLAY"] = display
        env["WINEPREFIX"] = os.path.expanduser("~/.cache/linda-wine-test-prefix")

        events: list[dict] = []
        agent = None
        app = None
        client = None
        try:
                time.sleep(0.5)
                agent = subprocess.Popen([sock_bin, "--sock", sock_path, "--wine", "wine", "--agent", agent_exe], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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

                app = subprocess.Popen(["wine", exe_path], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                top_hwnd = None
                for _ in range(60):
                        focus = client.get_focus()
                        if focus and focus.get("name") == "Menu Test App":
                                top_hwnd = focus["hwnd"]
                                break
                        time.sleep(0.15)
                assert top_hwnd, "Menu Test App window never appeared"
                print("1. App focused:", client.get_focus()["name"])

                def menu_node() -> dict | None:
                        """Latest #32768 focus node (the agent's synthetic menu item)."""
                        for e in reversed(events):
                                node = e.get("node") or {}
                                if e.get("event") == "focus" and node.get("className") == "#32768":
                                        return node
                        return None

                def send_key(k: str, wait: float = 0.9) -> None:
                        before = len(events)
                        subprocess.run(["xdotool", "key", k], env=env, check=False)
                        deadline = time.monotonic() + wait
                        while time.monotonic() < deadline:
                                if any(e.get("event") == "focus" for e in events[before:]):
                                        time.sleep(0.15)
                                        break
                                time.sleep(0.05)

                # --- 2. Alt+F opens the File menu: Wine fires BOTH the menubar item
                # ("File", popup role) and the first highlighted item ("New") ---
                before_open = len(events)
                send_key("alt+f")
                node = menu_node()
                assert node, "no menu focus event after Alt+F"
                file_node = None
                for e in reversed(events[before_open:]):
                        n = e.get("node") or {}
                        if e.get("event") == "focus" and n.get("className") == "#32768" and n.get("name") == "File":
                                file_node = n
                                break
                assert file_node, f"menubar item 'File' never announced: {[e.get('node', {}).get('name') for e in events[before_open:]]}"
                print("2. Menubar File item: role=", file_node["role"], "pos=", file_node["pos"], "desc=", file_node.get("description"))
                assert file_node["role"] == 11, f"Menubar popup should have role 11 (menu), got {file_node['role']}"
                assert file_node["states"] & 0x40000000, f"File missing STATE_SYSTEM_HASPOPUP: {hex(file_node['states'])}"
                assert file_node["pos"] == [1, 4, 0], f"File position should be [1,4,0], got {file_node['pos']}"
                assert file_node.get("description") == "Menu Test App", f"owner title description missing: {file_node.get('description')!r}"
                print("2b. First item:", node["name"], "role=", node["role"], "pos=", node["pos"])
                assert node["name"] == "New", f"Expected New, got {node['name']!r}"
                assert node["role"] == 12, f"menu item role should be 12, got {node['role']}"
                assert node["pos"] == [1, 4, 0], f"New position should be [1,4,0], got {node['pos']}"

                # --- 3. Down to Open...: shortcut + position ---
                send_key("Down")  # Open...
                node = menu_node()
                assert node and node["name"] == "Open...", f"Expected Open..., got {node and node['name']!r}"
                print("3. Open item:", node["name"], "shortcut=", node.get("shortcut"), "pos=", node["pos"], "role=", node["role"])
                assert node.get("shortcut") == "Ctrl+O", f"shortcut missing: {node.get('shortcut')!r}"
                assert node["pos"] == [2, 4, 0], f"Open position should be [2,4,0] (4 non-separator items), got {node['pos']}"
                assert node["role"] == 12, f"menu item role should be 12, got {node['role']}"

                # --- 4. Down to Save As...: disabled state ---
                send_key("Down")
                node = menu_node()
                assert node and node["name"] == "Save As...", f"Expected Save As..., got {node and node['name']!r}"
                print("4. Save As item states:", hex(node["states"]))
                assert node["states"] & 0x1, f"disabled menu item missing STATE_SYSTEM_UNAVAILABLE: {hex(node['states'])}"

                # --- 5. Escape leaves the popup (menu mode stays), second Escape exits:
                # focus must leave #32768 ---
                send_key("Escape", 1.0)
                send_key("Escape", 1.2)
                latest = None
                for e in reversed(events):
                        if e.get("event") == "focus":
                                latest = (e.get("node") or {})
                                break
                assert latest is not None and latest.get("className") != "#32768", (
                        f"menu close did not restore focus: {latest}"
                )
                print("5. Menu closed, focus restored:", latest.get("name"), latest.get("className"))

                # --- 6. Alt+E opens Edit: shortcut + checked item ---
                send_key("alt+e")
                node = menu_node()
                assert node and node["name"] == "Copy", f"Expected Copy, got {node and node['name']!r}"
                assert node.get("shortcut") == "Ctrl+C", f"Ctrl+C shortcut missing: {node.get('shortcut')!r}"
                send_key("Down")
                node = menu_node()
                assert node and node["name"] == "Auto-save", f"Expected Auto-save, got {node and node['name']!r}"
                print("7. Auto-save states:", hex(node["states"]), "pos=", node["pos"])
                assert node["states"] & 0x10, f"checked menu item missing STATE_SYSTEM_CHECKED: {hex(node['states'])}"
                assert node["pos"] == [2, 2, 0], f"Auto-save position should be [2,2,0], got {node['pos']}"

                send_key("Escape", 1.2)
                send_key("Escape", 1.2)

                # --- 7. Alt+O opens Options: checked first item, then submenu ---
                send_key("alt+o")
                node = menu_node()
                assert node and node["name"] == "Read-only mode", f"Expected Read-only mode, got {node and node['name']!r}"
                print("8. Read-only mode states:", hex(node["states"]), "pos=", node["pos"])
                assert node["states"] & 0x10, f"checked menu item missing STATE_SYSTEM_CHECKED: {hex(node['states'])}"
                assert node["pos"] == [1, 2, 0], f"Read-only position should be [1,2,0], got {node['pos']}"

                # --- 8. Down to Advanced: submenu role ---
                send_key("Down")
                node = menu_node()
                assert node and node["name"] == "Advanced", f"Expected Advanced, got {node and node['name']!r}"
                print("9. Advanced item: role=", node["role"], "pos=", node["pos"], "states=", hex(node["states"]))
                assert node["role"] == 11, f"submenu item should have role 11 (menu), got {node['role']}"
                assert node["states"] & 0x40000000, f"submenu missing STATE_SYSTEM_HASPOPUP: {hex(node['states'])}"
                assert node["pos"] == [2, 2, 0], f"Advanced position should be [2,2,0], got {node['pos']}"

                # --- 9. Right opens the submenu: Expert mode, position within its menu ---
                send_key("Right")
                node = menu_node()
                assert node and node["name"] == "Expert mode", f"Expected Expert mode, got {node and node['name']!r}"
                print("10. Expert mode: role=", node["role"], "pos=", node["pos"])
                assert node["role"] == 12, f"Expert mode should be a plain menu item, got {node['role']}"
                assert node["pos"] == [1, 1, 0], f"Expert mode position should be [1,1,0], got {node['pos']}"

                send_key("Escape", 1.2)

                print("ALL MENU READING CHECKS PASSED!")
                return 0
        finally:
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
