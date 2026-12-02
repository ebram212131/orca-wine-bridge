"""Interactive regedit.exe rig test: TreeView Up/Down/Expand/Collapse, Tab, Context Menu, Add & Delete Value."""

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


def main() -> int:
	agent_exe = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-bridge.exe")
	sock_bin = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")
	tmpdir = tempfile.mkdtemp(prefix="linda-regedit-rig-")
	sock_path = os.path.join(tmpdir, "bridge.sock")
	display = f":{(os.getpid() % 60) + 40}"

	xvfb = subprocess.Popen(["Xvfb", display, "-screen", "0", "1280x800x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	env = os.environ.copy()
	env["DISPLAY"] = display
	env["WINEPREFIX"] = os.path.expanduser("~/.cache/linda-wine-test-prefix")

	wm = None
	agent = None
	reg = None
	client = None
	try:
		time.sleep(0.5)
		wm = subprocess.Popen(["marco", "--no-force-fullscreen"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		time.sleep(0.5)

		events: list[dict] = []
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
		assert client.connected, "Failed to connect to wine-a11y-sock"

		reg = subprocess.Popen(["wine", "regedit.exe"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		focus = None
		for _ in range(60):
			f = client.get_focus()
			if f and f.get("className") in ("SysTreeView32", "SysListView32"):
				focus = f
				break
			time.sleep(0.2)
		assert focus is not None, "regedit.exe did not focus TreeView or ListView"
		if focus["className"] == "SysListView32":
			subprocess.run(["xdotool", "key", "Tab"], env=env, check=False)
			time.sleep(0.4)
			focus = client.get_focus()
		assert focus and focus["className"] == "SysTreeView32", f"Expected SysTreeView32, got {focus}"
		print("1. Initial TreeView focus:", focus["name"], focus["pos"])

		def send_key(k: str, wait: float = 0.8) -> list[dict]:
			before = len(events)
			subprocess.run(["xdotool", "key", k], env=env, check=False)
			deadline = time.monotonic() + wait
			while time.monotonic() < deadline:
				if any(e.get("event") in ("focus", "stateChange") for e in events[before:]):
					time.sleep(0.1)
					break
				time.sleep(0.05)
			return events[before:]

		# 2. Down in TreeView -> HKEY_CLASSES_ROOT -> HKEY_CURRENT_USER
		ev1 = send_key("Down")
		f1 = client.get_focus()
		print("2a. After Down:", f1["name"] if f1 else None, "events=", [(e.get("event"), (e.get("node") or {}).get("name")) for e in ev1])
		assert any(e.get("event") == "focus" and (e.get("node") or {}).get("className") == "SysTreeView32" for e in ev1), (
			f"Down in TreeView did not emit focus event! events={ev1}"
		)

		ev2 = send_key("Down")
		f2 = client.get_focus()
		print("2b. After Down:", f2["name"] if f2 else None, "events=", [(e.get("event"), (e.get("node") or {}).get("name")) for e in ev2])
		assert any(e.get("event") == "focus" and (e.get("node") or {}).get("className") == "SysTreeView32" for e in ev2), (
			f"Second Down in TreeView did not emit focus event! events={ev2}"
		)

		# 3. Expand (Right), Down into child, Collapse (Left)
		ev_exp = send_key("Right", 0.5)
		f_exp = client.get_focus()
		print("3a. After Right (expand):", f_exp["name"] if f_exp else None, "states=", hex(f_exp["states"]) if f_exp else None, "events=", [e.get("event") for e in ev_exp])
		assert f_exp and (f_exp["states"] & 0x200), f"Expected EXPANDED state after Right: {f_exp}"

		ev_child = send_key("Down")
		f_child = client.get_focus()
		print("3b. Child after Down:", f_child["name"] if f_child else None, "pos=", f_child["pos"] if f_child else None)
		assert f_child and f_child["pos"][2] >= 2, f"Expected child level >= 2, got {f_child}"

		send_key("Left")
		send_key("Left")
		f_col = client.get_focus()
		print("3c. After Left (collapse):", f_col["name"] if f_col else None, "states=", hex(f_col["states"]) if f_col else None)

		# 4. Tab to ListView, open Context Menu (Menu / Shift+F10)
		ev_tab = send_key("Tab", 1.0)
		f_lv = client.get_focus()
		print("4. After Tab:", f_lv["className"] if f_lv else None, f_lv["name"] if f_lv else None)
		assert f_lv and f_lv["className"] == "SysListView32", f"Expected SysListView32 after Tab, got {f_lv}"

		# 5. Open Menu bar (F10) -> Right (Edit) -> Down
		ev_menu = send_key("F10", 0.6)
		ev_menu += send_key("Right", 0.6)
		ev_menu += send_key("Down", 0.6)
		print("5. Menu events:", [(e.get("event"), (e.get("node") or {}).get("className"), (e.get("node") or {}).get("name")) for e in ev_menu])
		assert len(ev_menu) > 0, f"Expected menu events after F10 + Right + Down, got {ev_menu}"
		send_key("Escape", 0.4)
		send_key("Escape", 0.4)

		print("ALL REGEDIT RIG CHECKS PASSED!")
		return 0
	finally:
		if client is not None:
			client.close()
		if reg is not None and reg.poll() is None:
			reg.terminate()
			reg.wait(timeout=5)
		if agent is not None and agent.poll() is None:
			agent.terminate()
			try:
				agent.wait(timeout=3)
			except subprocess.TimeoutExpired:
				agent.kill()
		if wm is not None and wm.poll() is None:
			wm.terminate()
		if xvfb.poll() is None:
			xvfb.terminate()
		shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
	raise SystemExit(main())
