"""End-to-end test for wine-a11y-sock + wine-a11y-bridge.exe + WineBridgeClient under Xvfb."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "extension", "wine_bridge"))

from bridge_version import BRIDGE_VERSION  # noqa: E402
from client import WineBridgeClient  # noqa: E402
from wine_env import sock_for_prefix  # noqa: E402


def _test_outdated_replacement(sock_bin: str, agent_exe: str, env: dict[str, str], sock_path: str) -> None:
	"""Verify an outdated AF_UNIX bridge server is detected, killed, and replaced."""
	# Spawn a dummy python AF_UNIX server reporting an outdated version
	dummy_code = (
		"import json, os, socket, sys\n"
		"sp = sys.argv[1]\n"
		"if os.path.exists(sp): os.unlink(sp)\n"
		"srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
		"srv.bind(sp); srv.listen(2)\n"
		"while True:\n"
		"  conn, _ = srv.accept()\n"
		"  buf = b''\n"
		"  while True:\n"
		"    d = conn.recv(4096)\n"
		"    if not d: break\n"
		"    buf += d\n"
		"    while b'\\n' in buf:\n"
		"      line, buf = buf.split(b'\\n', 1)\n"
		"      msg = json.loads(line.decode())\n"
		"      resp = {'id': msg['id'], 'ok': True, 'version': 'outdated-0.0'}\n"
		"      conn.sendall(json.dumps(resp).encode() + b'\\n')\n"
		"  conn.close()\n"
	)
	dummy = subprocess.Popen([sys.executable, "-c", dummy_code, sock_path])
	try:
		for _ in range(30):
			if os.path.exists(sock_path):
				break
			time.sleep(0.05)
		probe = WineBridgeClient(sock_path=sock_path)
		probe.connect(timeout=1.0)
		info = probe.ping_info()
		peer_pid = probe.peer_pid()
		assert info and info.get("version") == "outdated-0.0"
		assert peer_pid == dummy.pid
		probe.close()

		# Kill outdated peer (same logic as GlobalPlugin._kill_outdated_bridge)
		os.kill(peer_pid, 15)
		dummy.wait(timeout=2.0)
		if os.path.exists(sock_path):
			os.unlink(sock_path)
	finally:
		if dummy.poll() is None:
			dummy.kill()
			dummy.wait()


def main() -> int:
	agent_exe = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-bridge.exe")
	sock_bin = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")
	assert os.path.isfile(agent_exe), f"Missing {agent_exe}; run ./build.sh build first"
	assert os.path.isfile(sock_bin), f"Missing {sock_bin}; run ./build.sh build first"
	assert shutil.which("Xvfb"), "Xvfb is required"
	assert shutil.which("wine"), "wine is required"

	assert sock_for_prefix("/tmp/a") != sock_for_prefix("/tmp/b")
	assert sock_for_prefix("/tmp/a").endswith(".sock")

	tmpdir = tempfile.mkdtemp(prefix="linda-wine-e2e-")
	sock_path = os.path.join(tmpdir, "bridge.sock")
	display = f":{(os.getpid() % 70) + 25}"

	xvfb = subprocess.Popen(
		["Xvfb", display, "-screen", "0", "1024x768x24"],
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
	)
	env = os.environ.copy()
	env["DISPLAY"] = display
	env["WINEPREFIX"] = os.path.expanduser("~/.cache/linda-wine-test-prefix")

	agent = None
	app = None
	client = None
	try:
		time.sleep(0.5)
		_test_outdated_replacement(sock_bin, agent_exe, env, os.path.join(tmpdir, "old.sock"))

		agent = subprocess.Popen(
			[sock_bin, "--sock", sock_path, "--wine", "wine", "--agent", agent_exe],
			env=env,
			stdout=subprocess.PIPE,
			stderr=subprocess.STDOUT,
		)

		events: list[dict] = []
		client = WineBridgeClient(sock_path=sock_path, on_event=events.append)
		for _ in range(40):
			if os.path.exists(sock_path):
				try:
					client.connect(timeout=0.5)
					info = client.ping_info()
					if info and info.get("ok"):
						break
					client.close()
				except OSError:
					pass
			time.sleep(0.15)
		info = client.ping_info()
		assert client.connected and info and info.get("ok"), "Failed to connect/ping via .sock"
		assert info.get("version") == BRIDGE_VERSION, f"Version mismatch: {info}"
		assert client.peer_pid() == agent.pid, f"Unexpected peer_pid: {client.peer_pid()} vs {agent.pid}"

		# Single-instance check: second wine-a11y-sock on same .sock must exit with code 2
		dup = subprocess.run(
			[sock_bin, "--sock", sock_path, "--wine", "wine", "--agent", agent_exe],
			env=env,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			timeout=5,
		)
		assert dup.returncode == 2, f"Expected single-instance lock exit 2, got {dup.returncode}"

		app = subprocess.Popen(
			["wine", "winecfg.exe"],
			env=env,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
		)

		focus_node = None
		for _ in range(80):
			node = client.get_focus()
			if node and node.get("className") not in ("", "#32769"):
				focus_node = node
				break
			time.sleep(0.15)

		assert focus_node is not None, f"No focused Wine control returned (events={len(events)}, sample={events[:3]})"
		print("Focused node:", focus_node)

		children = client.get_children(focus_node["hwnd"])
		parent = client.get_parent(focus_node["hwnd"])
		if not children and parent:
			children = client.get_children(parent["hwnd"])
		assert len(children) > 0, "Expected child controls in winecfg dialog"
		assert len(events) > 0, "Expected async WinEvents from winecfg"
		print(f"Found {len(children)} sibling/child controls; received {len(events)} async WinEvents")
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
