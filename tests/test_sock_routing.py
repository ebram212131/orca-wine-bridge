"""Routing tests for wine-a11y-sock without Wine.

Runs the real supervisor binary against a fake wine launcher: the
supervisor spawns the "agents" itself as stdio pipe children (`wine
<agent>.exe --stdio` — the v0.9 transport), the moment the OrcaWineBridge
service's announcement flag appears. The fake wine runs a Python stdio
speaker instead of a PE binary, one child per --agent path (the 32-bit
path keyes the "32" role). Checked contract:

  * the agents are spawned only when the service flag appears (the
    service's message) — never from a socket link,
  * both agents receive every request over their stdin pipes,
  * exactly one response per request id reaches the client,
  * a held null-node answer is overtaken by the other agent's real node,
  * events from both agents stream through untouched,
  * all children dying (wineserver shut the prefix down) ends the
    supervisor, and so does the service flag disappearing (the service's
    idle watcher stopped it — prefix closing),
  * with no service flag the supervisor waits EVENT-DRIVEN with no
    deadline (the service may not have started when the supervisor comes
    up) — only a client leaving, a spawn, or a signal ends that wait.

Runs anywhere Python 3 runs — no Wine, no X11.
"""

import json
import os
import socket
import stat
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCK_BIN = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")

# The stdio speaker the fake wine execs: the exact newline-delimited JSON
# contract the real agent speaks over its stdin/stdout pipes.
FAKE_AGENT_STDIO = """
import json, sys, time

role = "32" if "bridge32" in (sys.argv[1] if len(sys.argv) > 1 else "") else "64"
inp = sys.stdin.buffer
out = sys.stdout.buffer
buf = b""

def send(obj):
    out.write((json.dumps(obj) + "\\n").encode())
    out.flush()

while True:
    chunk = inp.read1(4096)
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
            send({"id": rid, "ok": True, "version": "fake-" + role})
        elif cmd == "getFocus":
            if role == "32":
                time.sleep(0.4)
                send({"id": rid, "ok": True,
                      "node": {"name": "node-from-32"}})
            else:
                send({"id": rid, "ok": True, "node": None})
        elif cmd == "emit":
            send({"type": "event", "event": "focus", "src": role})
        elif cmd == "die":
            sys.exit(0)
"""

# The fake wine: whatever PE path the supervisor passes, run the stdio
# speaker — enough to prove the supervisor's spawn/piping/routing, which
# is the only part that runs outside Wine.
FAKE_WINE = """
#!/usr/bin/env python3
import os, sys
agent = os.environ["FAKE_AGENT_SCRIPT"]
os.execv(sys.executable, [sys.executable, agent, sys.argv[1] if len(sys.argv) > 1 else ""])
"""


def _write_script(path, body, executable=False):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body.lstrip("\n"))
    if executable:
        mode = os.stat(path).st_mode | stat.S_IEXEC
        os.chmod(path, mode)


class SockRoutingTests(unittest.TestCase):
    """Request routing between the Orca client and the spawned pipe children."""

    proc = None
    tmpdir = None
    sock_path = None
    log_path = None
    flag_path = None
    cli = None

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        cls.tmpdir = tempfile.mkdtemp(prefix="sock-routing-")
        cls.sock_path = os.path.join(cls.tmpdir, "test.sock")
        cls.log_path = os.path.join(cls.tmpdir, "sup.log")
        cls.flag_path = os.path.join(cls.tmpdir, "orca-bridge-svc.flag")
        agent_script = os.path.join(cls.tmpdir, "fake_agent_stdio.py")
        wine_script = os.path.join(cls.tmpdir, "fake_wine.py")
        _write_script(agent_script, FAKE_AGENT_STDIO)
        _write_script(wine_script, FAKE_WINE, executable=True)
        env = dict(os.environ, FAKE_AGENT_SCRIPT=agent_script)
        # The service flag is already there (the service auto-started at
        # wineserver boot long before this supervisor): the agents spawn on
        # the very first event-loop round.
        _write_script(cls.flag_path, "ORCA-WINE-BRIDGE-SERVICE\n")
        cls.proc = subprocess.Popen(
            [SOCK_BIN, "--sock", cls.sock_path, "--log", cls.log_path,
             "--svc-flag", cls.flag_path,
             "--wine", wine_script,
             "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe",
             "--agent32", "C:\\windows\\syswow64\\wine-a11y-bridge32.exe"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(cls.sock_path):
            time.sleep(0.05)
        assert os.path.exists(cls.sock_path), "supervisor did not create the socket"
        ready = cls.proc.stdout.readline()
        assert b"READY" in ready, f"no READY after the service flag spawn: {ready!r}"
        # READY marks the spawn. Requests fan out to the children alive at
        # send time, so every routing test needs BOTH children up: wait for
        # the supervisor log's two "child pid=" entries.
        cls._wait_for_children(2)
        cls.cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cls.cli.settimeout(3.0)
        cls.cli.connect(cls.sock_path)

    @classmethod
    def _wait_for_children(cls, count, within=5.0):
        end = time.time() + within
        while time.time() < end:
            try:
                with open(cls.log_path, "r", encoding="utf-8", errors="replace") as fh:
                    if fh.read().count("child pid=") >= count:
                        return
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError(f"only saw fewer than {count} children in the supervisor log")

    @classmethod
    def tearDownClass(cls):
        if cls.cli:
            try:
                cls.cli.close()
            except OSError:
                pass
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

    def test_ping_answered_once_for_both_children(self):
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
        # The 64-bit child answers null immediately; the 32-bit one delivers
        # the real node ~0.4s later, which must overtake the held null.
        lines = self.recv_lines(1, within=1.5)
        responses = [l for l in lines if l.get("id") == 2]
        self.assertEqual(len(responses), 1, f"expected one getFocus response, got {lines}")
        self.assertEqual(responses[0].get("node", {}).get("name"), "node-from-32")
        grace = self.recv_lines(1, within=0.4)
        self.assertTrue(all(l.get("id") != 2 for l in grace),
                        f"unexpected second answer: {grace}")

    def test_unknown_command_stays_silent(self):
        # Neither fake child answers "bogus": the supervisor must not invent
        # a response, and the client's own timeout stays authoritative.
        self.send(id=3, cmd="bogus")
        lines = self.recv_lines(1, within=1.0)
        self.assertEqual(lines, [], f"expected silence, got {lines}")

    def test_events_stream_from_both_children(self):
        self.send(id=4, cmd="emit")
        lines = self.recv_lines(2)
        events = [l for l in lines if l.get("type") == "event"]
        sources = {e.get("src") for e in events}
        self.assertEqual(sources, {"64", "32"}, f"expected events from both children, got {lines}")
        for e in events:
            self.assertNotIn("id", e)


class PrefixClosingTests(unittest.TestCase):
    """Both prefix-closing signals end the supervisor without a client
    disconnect: every child dying (wineserver shutdown) and the service
    flag disappearing (the service's idle watcher stopped the service)."""

    def _start_with_flag(self, tmpdir):
        sock_path = os.path.join(tmpdir, "test.sock")
        flag_path = os.path.join(tmpdir, "orca-bridge-svc.flag")
        agent_script = os.path.join(tmpdir, "fake_agent_stdio.py")
        wine_script = os.path.join(tmpdir, "fake_wine.py")
        _write_script(agent_script, FAKE_AGENT_STDIO)
        _write_script(wine_script, FAKE_WINE, executable=True)
        _write_script(flag_path, "ORCA-WINE-BRIDGE-SERVICE\n")
        env = dict(os.environ, FAKE_AGENT_SCRIPT=agent_script)
        proc = subprocess.Popen(
            [SOCK_BIN, "--sock", sock_path, "--log", os.path.join(tmpdir, "sup.log"),
             "--svc-flag", flag_path,
             "--wine", wine_script,
             "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(sock_path):
            time.sleep(0.05)
        ready = proc.stdout.readline()
        assert b"READY" in ready, f"no READY after the spawn: {ready!r}"
        return proc, sock_path, flag_path

    def test_all_children_dying_ends_the_supervisor(self):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        tmpdir = tempfile.mkdtemp(prefix="sock-leave-")
        try:
            proc, sock_path, flag_path = self._start_with_flag(tmpdir)
            # The child exits on the "die" command (wineserver killed the
            # prefix): with no children left, the supervisor must exit on
            # its own, without a client disconnect.
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            cli.connect(sock_path)
            cli.sendall(b'{"id":1,"cmd":"die"}\n')
            end = time.time() + 4
            while time.time() < end and proc.poll() is None:
                time.sleep(0.05)
            self.assertIsNotNone(proc.poll(),
                                 "supervisor did not exit after its children died")
            self.assertEqual(proc.returncode, 0)
            cli.close()
            if proc.stdout:
                proc.stdout.close()
        finally:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_service_flag_disappearing_ends_the_supervisor(self):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        tmpdir = tempfile.mkdtemp(prefix="sock-flaggone-")
        try:
            proc, sock_path, flag_path = self._start_with_flag(tmpdir)
            # The service's idle watcher stopped the service: the flag is
            # deleted — the prefix is closing even though a client (Orca)
            # may still be connected.
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            cli.connect(sock_path)
            os.remove(flag_path)
            end = time.time() + 4
            while time.time() < end and proc.poll() is None:
                time.sleep(0.05)
            self.assertIsNotNone(proc.poll(),
                                 "supervisor did not exit after the service flag vanished")
            self.assertEqual(proc.returncode, 0)
            self.assertFalse(os.path.exists(sock_path),
                             "socket file survived the supervisor exit")
            cli.close()
            if proc.stdout:
                proc.stdout.close()
        finally:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)


class NoFlagTests(unittest.TestCase):
    """No service flag is an event-driven wait, never a give-up."""

    def setUp(self):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        self.tmpdir = tempfile.mkdtemp(prefix="sock-noflag-")
        self.sock_path = os.path.join(self.tmpdir, "test.sock")
        self.flag_path = os.path.join(self.tmpdir, "orca-bridge-svc.flag")
        self.agent_script = os.path.join(self.tmpdir, "fake_agent_stdio.py")
        self.wine_script = os.path.join(self.tmpdir, "fake_wine.py")
        _write_script(self.agent_script, FAKE_AGENT_STDIO)
        _write_script(self.wine_script, FAKE_WINE, executable=True)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_service_flag_waits_event_driven(self):
        # No flag: the supervisor must NOT give up on a fixed deadline (the
        # service may not have started yet — the 15 s bug). It keeps
        # waiting event-driven: still alive after two seconds, socket
        # bound, nothing spawned, no READY emitted. Only a signal ends it
        # (rc 0, socket cleaned up).
        proc = subprocess.Popen(
            [SOCK_BIN, "--sock", self.sock_path, "--svc-flag", self.flag_path,
             "--wine", self.wine_script,
             "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ, FAKE_AGENT_SCRIPT=self.agent_script),
        )
        try:
            time.sleep(2.0)
            self.assertIsNone(proc.poll(),
                              "supervisor gave up while the service had not announced itself")
            self.assertTrue(os.path.exists(self.sock_path),
                            "socket file vanished while the supervisor waits")
            import select
            has_output = bool(select.select([proc.stdout], [], [], 0.3)[0])
            self.assertFalse(
                has_output and b"READY" in (proc.stdout.read1(16) or b""),
                "READY emitted without the service flag",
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

    def test_flag_appearing_late_triggers_the_spawn(self):
        # The service starts long after the supervisor (wineserver booted
        # before the extension ran): the flag appearing is the spawn
        # trigger, and READY follows immediately — no deadline anywhere.
        proc = subprocess.Popen(
            [SOCK_BIN, "--sock", self.sock_path, "--svc-flag", self.flag_path,
             "--wine", self.wine_script,
             "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(os.environ, FAKE_AGENT_SCRIPT=self.agent_script),
        )
        try:
            time.sleep(1.0)
            self.assertIsNone(proc.poll(), "supervisor gave up before the flag appeared")
            _write_script(self.flag_path, "ORCA-WINE-BRIDGE-SERVICE\n")
            ready = proc.stdout.readline()
            self.assertIn(b"READY", ready)
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            cli.connect(self.sock_path)
            cli.sendall(b'{"id":5,"cmd":"ping"}\n')
            end = time.time() + 3
            resp = b""
            while time.time() < end and b'"id":5' not in resp:
                try:
                    resp += cli.recv(4096)
                except OSError:
                    break
            self.assertIn(b'"ok"', resp, f"child never answered through the pipes: {resp!r}")
            cli.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.stdout:
                proc.stdout.close()

    def test_supervisor_refuses_to_run_without_sock(self):
        proc = subprocess.Popen(
            [SOCK_BIN], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        _out, err = proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"Usage", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
