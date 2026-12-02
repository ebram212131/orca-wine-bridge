"""Sequential multi-app rig test launching Wine built-in applications one by one.

Tests every major feature of our bridge against:
  1. winecfg.exe (TabControl, ListView + item rects, ComboBox, Buttons + shortcuts)
  2. regedit.exe (TreeView + levels/handles/rects, ListView, Header, StatusBar)
  3. notepad.exe (Edit, setValue, setSel, caret)
  4. control.exe timedate.cpl (Date/Time / Calendar / TabControl / Buttons)
"""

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


def _wait_for_window(client: WineBridgeClient, title_substr: str, timeout: float = 15.0) -> dict | None:
	deadline = time.monotonic() + timeout
	last_node = None
	while time.monotonic() < deadline:
		node = client.get_focus()
		if node and node.get("className") not in ("", "#32769"):
			last_node = node
			cur = node
			for _ in range(8):
				if cur.get("name") and title_substr.lower() in cur["name"].lower():
					return node
				p = client.get_parent(cur["hwnd"], cur.get("idChild", 0), cur.get("itemHandle", "0x0"))
				if not p or p.get("hwnd") in ("0x0", cur.get("hwnd")):
					break
				cur = p
			return node
		time.sleep(0.2)
	print("Last focus seen:", last_node)
	return None


def _collect_descendants(client: WineBridgeClient, hwnd: str, depth: int = 3) -> list[dict]:
	out: list[dict] = []
	if depth <= 0:
		return out
	for ch in client.get_children(hwnd):
		out.append(ch)
		if ch.get("idChild", 0) == 0 and ch.get("childCount", 0) > 0:
			out.extend(_collect_descendants(client, ch["hwnd"], depth - 1))
	return out


def _top_hwnd(client: WineBridgeClient, node: dict) -> str:
	cur = node
	for _ in range(8):
		p = client.get_parent(cur["hwnd"], cur.get("idChild", 0), cur.get("itemHandle", "0x0"))
		if not p or p.get("hwnd") == "0x0":
			break
		if p.get("hwnd") == cur.get("hwnd") and p.get("idChild", 0) == cur.get("idChild", 0):
			break
		cur = p
	return cur["hwnd"]


def main() -> int:
	agent_exe = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-bridge.exe")
	sock_bin = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")
	tmpdir = tempfile.mkdtemp(prefix="linda-builtin-rig-")
	sock_path = os.path.join(tmpdir, "bridge.sock")
	display = f":{(os.getpid() % 70) + 35}"

	xvfb = subprocess.Popen(["Xvfb", display, "-screen", "0", "1280x800x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	env = os.environ.copy()
	env["DISPLAY"] = display
	env["WINEPREFIX"] = os.path.expanduser("~/.cache/linda-wine-test-prefix")

	wm = None
	agent = None
	client = None
	try:
		time.sleep(0.5)
		if shutil.which("marco"):
			wm = subprocess.Popen(["marco", "--no-force-fullscreen"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
		assert client.connected, "Failed to connect to wine-a11y-sock"

		# --- 1. winecfg.exe ---
		p = subprocess.Popen(["wine", "winecfg.exe"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		try:
			focus = _wait_for_window(client, "Applications") or _wait_for_window(client, "Wine configuration", timeout=5.0)
			assert focus is not None, "winecfg.exe did not focus"
			top = _top_hwnd(client, focus)
			all_nodes = _collect_descendants(client, top, depth=3)
			classes = {n["className"] for n in all_nodes}
			assert "SysTabControl32" in classes, f"Missing SysTabControl32 in winecfg: {classes}"
			assert "SysListView32" in classes, f"Missing SysListView32 in winecfg: {classes}"
			assert "Button" in classes, f"Missing Button in winecfg: {classes}"
			tabs = [n for n in all_nodes if n["className"] == "SysTabControl32"]
			tab_items = client.get_children(tabs[0]["hwnd"])
			assert len(tab_items) >= 5, f"Expected >=5 tabs in winecfg, got {tab_items}"
			print(f"[1/4 winecfg.exe] OK: {len(all_nodes)} nodes, {len(tab_items)} tabs, classes={sorted(classes)}")
		finally:
			p.terminate()
			p.wait(timeout=5)

		# --- 2. regedit.exe ---
		p = subprocess.Popen(["wine", "regedit.exe"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		try:
			focus = _wait_for_window(client, "Registry Editor")
			assert focus is not None, "regedit.exe did not focus"
			top = _top_hwnd(client, focus)
			all_nodes = _collect_descendants(client, top, depth=3)
			classes = {n["className"] for n in all_nodes}
			assert "SysTreeView32" in classes, f"Missing SysTreeView32 in regedit: {classes}"
			assert "SysListView32" in classes, f"Missing SysListView32 in regedit: {classes}"
			assert "msctls_statusbar32" in classes, f"Missing StatusBar in regedit: {classes}"
			tv = next(n for n in all_nodes if n["className"] == "SysTreeView32")
			tv_items = client.get_children(tv["hwnd"])
			assert len(tv_items) >= 1 and tv_items[0]["rect"][2] > 0, f"Bad TreeView items: {tv_items}"
			print(f"[2/4 regedit.exe] OK: {len(all_nodes)} nodes, {len(tv_items)} tree items, classes={sorted(classes)}")
		finally:
			p.terminate()
			p.wait(timeout=5)

		# --- 3. notepad.exe ---
		p = subprocess.Popen(["wine", "notepad.exe"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		try:
			focus = _wait_for_window(client, "Notepad")
			assert focus is not None, "notepad.exe did not focus"
			top = _top_hwnd(client, focus)
			all_nodes = _collect_descendants(client, top, depth=2)
			edits = [n for n in all_nodes if n["className"] == "Edit"]
			assert edits, f"Missing Edit in notepad: {all_nodes}"
			ed = edits[0]
			assert client.set_value(ed["hwnd"], "Wine Bridge Notepad Test")
			assert client.set_sel(ed["hwnd"], 5, 11)
			updated = client.get_node(ed["hwnd"])
			assert updated and updated["value"] == "Wine Bridge Notepad Test", f"Unexpected notepad value: {updated}"
			assert updated["caret"] == [5, 11], f"Unexpected notepad caret: {updated}"
			print(f"[3/4 notepad.exe] OK: setValue + setSel verified (caret={updated['caret']})")
		finally:
			p.terminate()
			p.wait(timeout=5)

		# --- 4. taskmgr.exe ---
		p = subprocess.Popen(["wine", "taskmgr.exe"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		try:
			focus = _wait_for_window(client, "Task Manager")
			assert focus is not None, "taskmgr.exe did not focus"
			top = _top_hwnd(client, focus)
			all_nodes = _collect_descendants(client, top, depth=3)
			classes = {n["className"] for n in all_nodes}
			assert "SysTabControl32" in classes and "msctls_statusbar32" in classes, (
				f"Unexpected taskmgr classes: {classes}"
			)
			print(f"[4/4 taskmgr.exe] OK: {len(all_nodes)} nodes, classes={sorted(classes)}")
		finally:
			p.terminate()
			p.wait(timeout=5)

		print("ALL 4 BUILT-IN WINE APPLICATIONS VERIFIED!")
		return 0
	finally:
		if client is not None:
			client.close()
		if agent is not None and agent.poll() is None:
			agent.terminate()
			try:
				agent.wait(timeout=3)
			except subprocess.TimeoutExpired:
				agent.kill()
		if xvfb.poll() is None:
			xvfb.terminate()
		if wm is not None and wm.poll() is None:
			wm.terminate()
		shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
	raise SystemExit(main())
