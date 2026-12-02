"""End-to-end test for expanded Win32/CommCtrl controls, password masking, item rects, and setSel/setValue."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "extension", "wine_bridge"))

from client import WineBridgeClient  # noqa: E402

TEST_APP_C = r"""
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <commctrl.h>

#define ID_TB_NEW  101
#define ID_TB_SAVE 102

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    if (msg == WM_CREATE) {
        INITCOMMONCONTROLSEX icc = { sizeof(icc), ICC_BAR_CLASSES | ICC_DATE_CLASSES | ICC_INTERNET_CLASSES | ICC_HOTKEY_CLASS };
        InitCommonControlsEx(&icc);

        HWND tb = CreateWindowExW(0, TOOLBARCLASSNAMEW, NULL,
            WS_CHILD | WS_VISIBLE | TBSTYLE_FLAT, 0, 0, 0, 0, hwnd, (HMENU)1, NULL, NULL);
        SendMessageW(tb, TB_BUTTONSTRUCTSIZE, sizeof(TBBUTTON), 0);
        TBBUTTON btns[2] = {
            { 0, ID_TB_NEW, TBSTATE_ENABLED, BTNS_BUTTON, {0}, 0, (INT_PTR)L"NewDoc" },
            { 1, ID_TB_SAVE, TBSTATE_ENABLED | TBSTATE_CHECKED, BTNS_CHECK, {0}, 0, (INT_PTR)L"SaveDoc" },
        };
        SendMessageW(tb, TB_ADDBUTTONSW, 2, (LPARAM)btns);
        SendMessageW(tb, TB_AUTOSIZE, 0, 0);

        CreateWindowExW(0, DATETIMEPICK_CLASSW, NULL,
            WS_CHILD | WS_VISIBLE | DTS_SHORTDATEFORMAT, 10, 40, 180, 26, hwnd, (HMENU)2, NULL, NULL);

        HWND ip = CreateWindowExW(0, WC_IPADDRESSW, NULL,
            WS_CHILD | WS_VISIBLE, 10, 75, 180, 26, hwnd, (HMENU)3, NULL, NULL);
        SendMessageW(ip, IPM_SETADDRESS, 0, MAKEIPADDRESS(192, 168, 1, 42));

        HWND hk = CreateWindowExW(0, HOTKEY_CLASSW, NULL,
            WS_CHILD | WS_VISIBLE, 10, 110, 180, 26, hwnd, (HMENU)4, NULL, NULL);
        SendMessageW(hk, HKM_SETHOTKEY, MAKEWORD('K', HOTKEYF_CONTROL), 0);

        CreateWindowExW(0, L"Edit", L"supersecret",
            WS_CHILD | WS_VISIBLE | ES_PASSWORD, 10, 145, 180, 24, hwnd, (HMENU)5, NULL, NULL);

        CreateWindowExW(0, L"Edit", L"hello world",
            WS_CHILD | WS_VISIBLE, 10, 180, 180, 24, hwnd, (HMENU)6, NULL, NULL);
        return 0;
    }
    if (msg == WM_DESTROY) {
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE prev, LPWSTR cmd, int show) {
    (void)prev; (void)cmd;
    WNDCLASSW wc = {0};
    wc.lpfnWndProc = wnd_proc;
    wc.hInstance = hInst;
    wc.lpszClassName = L"ExpandedCtrlTestWnd";
    RegisterClassW(&wc);
    HWND hwnd = CreateWindowExW(0, wc.lpszClassName, L"ExpandedControls",
        WS_OVERLAPPEDWINDOW, 50, 50, 400, 300, NULL, NULL, hInst, NULL);
    ShowWindow(hwnd, show);
    UpdateWindow(hwnd);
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
	tmpdir = tempfile.mkdtemp(prefix="linda-expanded-")
	c_path = os.path.join(tmpdir, "app.c")
	exe_path = os.path.join(tmpdir, "app.exe")
	sock_path = os.path.join(tmpdir, "bridge.sock")
	with open(c_path, "w", encoding="utf-8") as f:
		f.write(TEST_APP_C)

	subprocess.run(
		["x86_64-w64-mingw32-gcc", "-O2", "-municode", "-mwindows", c_path, "-o", exe_path, "-lcomctl32", "-luser32", "-lgdi32"],
		check=True,
	)

	display = f":{(os.getpid() % 70) + 30}"
	xvfb = subprocess.Popen(["Xvfb", display, "-screen", "0", "1024x768x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	env = os.environ.copy()
	env["DISPLAY"] = display
	env["WINEPREFIX"] = os.path.expanduser("~/.cache/linda-wine-test-prefix")

	agent = None
	app = None
	client = None
	try:
		time.sleep(0.5)
		agent = subprocess.Popen([sock_bin, "--sock", sock_path, "--wine", "wine", "--agent", agent_exe], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		client = WineBridgeClient(sock_path=sock_path)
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
			if focus and focus.get("name") == "ExpandedControls":
				top_hwnd = focus["hwnd"]
				break
			time.sleep(0.15)
		assert top_hwnd, "ExpandedControls window never appeared"

		children = client.get_children(top_hwnd)
		by_cls = {}
		for ch in children:
			by_cls.setdefault(ch["className"], []).append(ch)

		# 1. ToolbarWindow32 + buttons + item rect
		tb = by_cls["ToolbarWindow32"][0]
		tb_btns = client.get_children(tb["hwnd"])
		assert len(tb_btns) == 2, f"Expected 2 toolbar buttons, got {tb_btns}"
		assert tb_btns[0]["name"] == "NewDoc" and tb_btns[1]["name"] == "SaveDoc"
		assert tb_btns[1]["states"] & 0x10, "Expected CHECKED state on SaveDoc"
		assert tb_btns[0]["rect"][2] > 0 and tb_btns[1]["rect"][0] > tb_btns[0]["rect"][0], f"Bad toolbar rects: {tb_btns}"

		# 2. SysDateTimePick32
		dtp = by_cls["SysDateTimePick32"][0]
		assert dtp["value"] and "-" in dtp["value"], f"Unexpected DateTime value: {dtp}"

		# 3. SysIPAddress32
		ip = by_cls["SysIPAddress32"][0]
		assert ip["value"] == "192.168.1.42", f"Unexpected IP value: {ip}"

		# 4. msctls_hotkey32
		hk = by_cls["msctls_hotkey32"][0]
		assert "Ctrl+" in (hk["value"] or ""), f"Unexpected HotKey value: {hk}"

		# 5. Password Edit masking
		edits = by_cls["Edit"]
		pw_edit = edits[0]
		plain_edit = edits[1]
		assert pw_edit["value"] == "***********", f"Password not masked: {pw_edit['value']!r}"
		assert plain_edit["value"] == "hello world"

		# 6. setSel + setValue
		assert client.set_sel(plain_edit["hwnd"], 2, 5)
		node_sel = client.get_node(plain_edit["hwnd"])
		assert node_sel and node_sel["caret"] == [2, 5], f"Unexpected caret: {node_sel}"
		assert client.set_value(plain_edit["hwnd"], "updated text")
		node_val = client.get_node(plain_edit["hwnd"])
		assert node_val and node_val["value"] == "updated text", f"Unexpected updated value: {node_val}"

		print("ALL EXPANDED CONTROL CHECKS PASSED!")
		return 0
	finally:
		if client is not None:
			client.close()
		if app is not None and app.poll() is None:
			app.terminate()
		if agent is not None and agent.poll() is None:
			agent.terminate()
			try:
				agent.wait(timeout=3)
			except subprocess.TimeoutExpired:
				agent.kill()
		if xvfb.poll() is None:
			xvfb.terminate()
		shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
	raise SystemExit(main())
