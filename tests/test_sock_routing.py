"""Routing tests for wine-a11y-sock without Wine.

Runs the real supervisor binary against two fake service agents (Python
processes that link in over the AF_UNIX socket with the AGENT handshake —
exactly what the OrcaWineBridge Windows service children do) and checks the
dual-agent contract:

  * both agents receive every request,
  * exactly one response per request id reaches the client,
  * a held null-node answer is overtaken by the other agent's real node,
  * events from both agents stream through untouched,
  * the supervisor exits when the agent links leave (the prefix is closing),
  * the supervisor NEVER spawns anything: with no agent link it exits
    cleanly after the grace window instead of spawning a fallback.

Runs anywhere Python 3 runs — no Wine, no X11.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCK_BIN = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")

FAKE_AGENT = """
import json, socket, sys, time

sock_path, role, focus_delay = sys.argv[1], sys.argv[2], float(sys.argv[3])
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(sock_path)
s.sendall(("AGENT %s fake-1.0\\n" % role).encode())
buf = b""
live = True
while live:
    chunk = s.recv(4096)
    if not chunk:
        break
    buf += chunk
    while b"\\n" in buf:
        line, buf = buf.split(b"\\n", 1)
        if not line.strip():
            continue
        msg = json.loads(line)
        cmd, rid = msg.get("cmd"), msg.get("id")
        if cmd == "ping":
            s.sendall((json.dumps({"id": rid, "ok": True, "version": "fake-" + role}) + "\\n").encode())
        elif cmd == "getFocus":
            if role == "32":
                time.sleep(focus_delay)
                s.sendall((json.dumps({"id": rid, "ok": True,
                                       "node": {"name": "node-from-32"}}) + "\\n").encode())
            else:
                s.sendall((json.dumps({"id": rid, "ok": True, "node": None}) + "\\n").encode())
        elif cmd == "emit":
            s.sendall((json.dumps({"type": "event", "event": "focus", "src": role}) + "\\n").encode())
        elif cmd == "die":
            s.close()
            live = False
            break
"""


class SockRoutingTests(unittest.TestCase):
    """Request routing between the Orca client and two linked service agents."""

    proc = None
    tmpdir = None
    sock_path = None
    log_path = None
    cli = None
    agents = None

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        cls.tmpdir = tempfile.mkdtemp(prefix="sock-routing-")
        cls.sock_path = os.path.join(cls.tmpdir, "test.sock")
        cls.log_path = os.path.join(cls.tmpdir, "sup.log")
        cls.proc = subprocess.Popen(
            [SOCK_BIN, "--sock", cls.sock_path, "--log", cls.log_path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(cls.sock_path):
            time.sleep(0.05)
        assert os.path.exists(cls.sock_path), "supervisor did not create the socket"
        # Both service agents link in (64 answers immediately, 32 slowly —
        # the null from the 64-bit one must be held long enough for the real
        # node to overtake it).
        cls.agents = []
        for role, delay in (("64", "0"), ("32", "0.4")):
            script = os.path.join(cls.tmpdir, "fake_agent_%s.py" % role)
            with open(script, "w") as fh:
                fh.write(FAKE_AGENT)
            p = subprocess.Popen(
                [sys.executable, script, cls.sock_path, role, delay],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            cls.agents.append(p)
        ready = cls.proc.stdout.readline()
        assert b"READY" in ready, f"no READY after agent links: {ready!r}"
        # READY only marks the FIRST link. Requests fan out to the agents
        # linked at send time, so every routing test needs BOTH links up:
        # wait for the supervisor log's two "agent link fd=" entries (the
        # startup banner also says "agent link", so match the entry prefix).
        cls._wait_for_agent_links(2)
        cls.cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cls.cli.settimeout(3.0)
        cls.cli.connect(cls.sock_path)

    @classmethod
    def _wait_for_agent_links(cls, count, within=5.0):
        end = time.time() + within
        while time.time() < end:
            try:
                with open(cls.log_path, "r", encoding="utf-8", errors="replace") as fh:
                    if fh.read().count("agent link fd=") >= count:
                        return
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError(f"only saw fewer than {count} agent links in the supervisor log")

    @classmethod
    def tearDownClass(cls):
        if cls.cli:
            try:
                cls.cli.close()
            except OSError:
                pass
        if cls.agents:
            for p in cls.agents:
                if p.poll() is None:
                    p.terminate()
        if cls.proc:
            if cls.proc.poll() is None:
                cls.proc.terminate()
                try:
                    cls.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    cls.proc.kill()
            if cls.proc.stdout:
                cls.proc.stdout.close()
        import shutil

        shutil.rmtree(cls.tmpdir, ignore_errors=True)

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


class ServiceAgentLeaveTests(unittest.TestCase):
    """The service agents leave (the prefix is closing): the supervisor must
    exit on its own, without a client disconnect. Own supervisor and agents
    so test ordering never breaks the shared-routing setup."""

    def test_supervisor_exits_when_service_agents_leave(self):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        tmpdir = tempfile.mkdtemp(prefix="sock-leave-")
        sock_path = os.path.join(tmpdir, "test.sock")
        try:
            proc = subprocess.Popen(
                [SOCK_BIN, "--sock", sock_path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + 5
            while time.time() < deadline and not os.path.exists(sock_path):
                time.sleep(0.05)
            agents = []
            for role in ("64", "32"):
                script = os.path.join(tmpdir, "fake_agent_%s.py" % role)
                with open(script, "w") as fh:
                    fh.write(FAKE_AGENT)
                agents.append(subprocess.Popen(
                    [sys.executable, script, sock_path, role, "0"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ))
            ready = proc.stdout.readline()
            assert b"READY" in ready, f"no READY after agent links: {ready!r}"
            # The service agents leave — the prefix is closing.
            for p in agents:
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=3)
            end = time.time() + 4
            while time.time() < end and proc.poll() is None:
                time.sleep(0.05)
            self.assertIsNotNone(proc.poll(),
                                 "supervisor did not exit after the service agents left")
            self.assertEqual(proc.returncode, 0)
            if proc.stdout:
                proc.stdout.close()
        finally:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)


class NoSpawnFallbackTests(unittest.TestCase):
    """The supervisor must NEVER spawn: no agent link is a clean give-up."""

    def setUp(self):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        self.tmpdir = tempfile.mkdtemp(prefix="sock-nofallback-")
        self.sock_path = os.path.join(self.tmpdir, "test.sock")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_agent_link_waits_event_driven(self):
        # No AGENT link: the supervisor must NOT give up on a fixed deadline
        # (the service may not have started yet — the 15 s bug). It keeps
        # waiting event-driven: still alive after two seconds, socket bound,
        # no READY emitted. Only a signal ends it (rc 0, socket cleaned up).
        proc = subprocess.Popen(
            [SOCK_BIN, "--sock", self.sock_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            time.sleep(2.0)
            self.assertIsNone(proc.poll(),
                              "supervisor gave up while no agent had linked yet")
            self.assertTrue(os.path.exists(self.sock_path),
                            "socket file vanished while the supervisor waits")
            import select
            has_output = bool(select.select([proc.stdout], [], [], 0.3)[0])
            self.assertFalse(
                has_output and b"READY" in (proc.stdout.read1(16) or b""),
                "READY emitted without any agent link",
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(os.path.exists(self.sock_path),
                         "socket file survived the supervisor exit")

    def test_supervisor_refuses_to_run_without_sock(self):
        proc = subprocess.Popen(
            [SOCK_BIN], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        _out, err = proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"Usage", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
