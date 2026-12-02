"""Routing tests for wine-a11y-sock without Wine.

Spawns the real supervisor binary against two fake "agents" (Python scripts
launched through a fake wine wrapper) and checks the dual-agent contract:

  * both agents receive every request,
  * exactly one response per request id reaches the client,
  * a held null-node answer is overtaken by the other agent's real node,
  * events from both agents stream through untouched.

Runs anywhere Python 3 runs — no Wine, no X11.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCK_BIN = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")

FAKE_AGENT = textwrap.dedent(
    """
    import json, sys, time

    role = sys.argv[1]
    focus_delay = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        cmd = msg.get("cmd")
        rid = msg.get("id")
        if cmd == "ping":
            print(json.dumps({"id": rid, "ok": True, "version": "fake-" + role}), flush=True)
        elif cmd == "getFocus":
            if role == "32":
                time.sleep(focus_delay)
                print(json.dumps({"id": rid, "ok": True,
                                  "node": {"name": "node-from-32"}}), flush=True)
            else:
                print(json.dumps({"id": rid, "ok": True, "node": None}), flush=True)
        elif cmd == "emit":
            print(json.dumps({"type": "event", "event": "focus", "src": role}), flush=True)
        elif cmd == "die":
            sys.exit(0)
    """
)

FAKE_WINE = textwrap.dedent(
    """
    #!/bin/sh
    # Emulates `wine <agent.exe> --stdio`: dispatches on the agent path.
    agent="$1"
    shift
    here=$(dirname "$0")
    case "$agent" in
        *64*) exec python3 "$here/fake_agent.py" 64 "$FAKE_DELAY_64" ;;
        *32*) exec python3 "$here/fake_agent.py" 32 "$FAKE_DELAY_32" ;;
    esac
    exit 127
    """
)


class SockRoutingTests(unittest.TestCase):
    proc = None
    tmpdir = None
    sock_path = None
    cli = None

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        cls.tmpdir = tempfile.mkdtemp(prefix="sock-routing-")
        agent = os.path.join(cls.tmpdir, "fake_agent.py")
        wine = os.path.join(cls.tmpdir, "fake_wine.sh")
        with open(agent, "w") as fh:
            fh.write(FAKE_AGENT)
        with open(wine, "w") as fh:
            fh.write(FAKE_WINE)
        os.chmod(wine, os.stat(wine).st_mode | stat.S_IEXEC)
        cls.sock_path = os.path.join(cls.tmpdir, "test.sock")
        env = dict(os.environ)
        env["FAKE_DELAY_64"] = "0"
        # The 32-bit agent answers slowly: the null from the 64-bit one must
        # be held long enough for the real node to overtake it.
        env["FAKE_DELAY_32"] = "0.4"
        cls.proc = subprocess.Popen(
            [SOCK_BIN, "--sock", cls.sock_path, "--wine", wine,
             "--agent", os.path.join(cls.tmpdir, "agent64.py"),
             "--agent32", os.path.join(cls.tmpdir, "agent32.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(cls.sock_path):
            time.sleep(0.05)
        assert os.path.exists(cls.sock_path), "supervisor did not create the socket"
        cls.cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cls.cli.settimeout(3.0)
        cls.cli.connect(cls.sock_path)

    @classmethod
    def tearDownClass(cls):
        if cls.cli:
            try:
                cls.cli.close()
            except OSError:
                pass
        if cls.proc:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cls.proc.kill()

    def send(self, **msg):
        self.cli.sendall((json.dumps(msg) + "\n").encode())

    def recv_lines(self, count, within=3.0):
        """Read `count` newline-delimited JSON lines within `within` seconds."""
        lines = []
        buf = b""
        end = time.time() + within
        while len(lines) < count and time.time() < end:
            self.cli.settimeout(max(0.05, end - time.time()))
            try:
                chunk = self.cli.recv(4096)
            except (socket.timeout, OSError):
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf and len(lines) < count:
                raw, buf = buf.split(b"\n", 1)
                raw = raw.strip()
                if raw:
                    lines.append(json.loads(raw.decode("utf-8", "replace")))
        return lines

    def test_ping_answered_once_for_both_agents(self):
        self.send(id=1, cmd="ping")
        lines = self.recv_lines(1, within=1.5)
        responses = [l for l in lines if l.get("id") == 1]
        self.assertEqual(len(responses), 1, f"expected one ping response, got {lines}")
        self.assertTrue(responses[0].get("ok"))
        # No duplicate response may leak through for the same id.
        grace = self.recv_lines(1, within=0.4)
        self.assertTrue(all(l.get("id") != 1 for l in grace),
                        f"duplicate ping response: {grace}")

    def test_real_node_overtakes_held_null(self):
        self.send(id=2, cmd="getFocus")
        # The 64-bit agent answers null immediately; the 32-bit one delivers
        # the real node ~0.4s later, which must overtake the held null.
        lines = self.recv_lines(1, within=1.5)
        responses = [l for l in lines if l.get("id") == 2]
        self.assertEqual(len(responses), 1, f"expected one getFocus response, got {lines}")
        self.assertEqual(responses[0].get("node", {}).get("name"), "node-from-32")
        grace = self.recv_lines(1, within=0.4)
        self.assertTrue(all(l.get("id") != 2 for l in grace),
                        f"unexpected second answer: {grace}")

    def test_unknown_command_stays_silent(self):
        # Neither fake agent answers "bogus": the supervisor must not invent
        # a response, and the client's own timeout stays authoritative.
        self.send(id=3, cmd="bogus")
        lines = self.recv_lines(1, within=1.0)
        self.assertEqual(lines, [], f"expected silence, got {lines}")

    def test_events_stream_from_both_agents(self):
        self.send(id=4, cmd="emit")
        lines = self.recv_lines(2)
        events = [l for l in lines if l.get("type") == "event"]
        sources = {e.get("src") for e in events}
        self.assertEqual(sources, {"64", "32"}, f"expected events from both agents, got {lines}")
        for e in events:
            self.assertNotIn("id", e)


if __name__ == "__main__":
    unittest.main(verbosity=2)
