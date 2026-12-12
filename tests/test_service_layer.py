"""No-service layer tests: the supervisor spawns the agents, nothing else.

Two layers are covered without Wine:

* Extension logic (``_legacy_service_registered`` / ``_remove_legacy_service`` /
  ``_launch_supervisor``) — registry-file parsing for the LEGACY
  OrcaWineBridge service registration (deleted once per prefix so
  services.exe can never start stray agents from it), and the supervisor
  launch (which passes the wine command and the staged agent paths so the
  supervisor can spawn the agents as stdio pipe children immediately),
  all against stub Orca/gi modules. There is NO service install, NO
  prefix shutdown and NO net start anywhere.
* The Linux supervisor's immediate-spawn mode: it spawns the agents over
  stdio pipes (the v0.9 transport, exercised here through a fake wine
  launcher) the moment its socket is bound — no flag, no service,
  nothing to wait for — so the bridge is up BEFORE the game. The AF_UNIX
  socket stays Linux-side only. The only exits are real events: all
  children dying (wineserver shut the prefix down) or a signal — a
  client connecting or leaving never ends it.

Runs anywhere Python 3 runs — no Wine, no X11, no desktop.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "stubs"))
sys.path.insert(0, os.path.join(ROOT, "extension"))

import orca  # noqa: E402,F401  (stub, must be imported before wine_bridge)
import gi  # noqa: E402,F401  (stub)

import wine_bridge  # noqa: E402
from wine_bridge.wine_env import WineProcessInfo, sock_for_prefix  # noqa: E402

SOCK_BIN = os.path.join(ROOT, "extension", "wine_bridge", "wine-a11y-sock")

# Wine escapes key separators in .reg files: a section header for
# HKLM\System\CurrentControlSet\Services\OrcaWineBridge is written with
# literal double backslashes. These constants build both shapes.
_BS = chr(92)
_REG_DOUBLE = _BS + _BS


def _make_info(prefix: str, env: dict[str, str] | None = None,
               wine_bin: str = "/bin/sh") -> WineProcessInfo:
    return WineProcessInfo(
        pid=0,
        wine_prefix=prefix,
        display=None,
        wayland_display=None,
        wine_bin=wine_bin,
        sock_path=sock_for_prefix(prefix),
        env=env if env is not None else {},
        launcher="Proton (Steam)",
    )


def _make_ext() -> wine_bridge.WineBridge:
    # The stub Orca module provides the controller; the constructor reads
    # settings from the stub, so an instance is cheap and side-effect free.
    return wine_bridge.WineBridge()


def _write_service_header_body() -> str:
    return (
        "[System" + _REG_DOUBLE + "CurrentControlSet" + _REG_DOUBLE
        + "Services" + _REG_DOUBLE + "OrcaWineBridge] 1700000000\n"
        + "#time=1d2c3\n"
        + '"Start"=dword:00000002\n'
        + '"ImagePath"=str(2):"C:' + _REG_DOUBLE + 'windows'
        + _REG_DOUBLE + 'system32' + _REG_DOUBLE + 'wine-a11y-bridge.exe"\n'
        + "\n"
        + "[Software" + _REG_DOUBLE + "Wine" + _REG_DOUBLE
        + "DllOverrides] 1700000001\n"
        + '"uiautomationcore"="native,builtin"\n'
    )


class LegacyServiceDetectionTests(unittest.TestCase):
    """The system.reg parser that finds the LEGACY service registration."""

    def setUp(self):
        wine_bridge._LEGACY_SERVICE_CACHE.clear()
        self.tmp = tempfile.mkdtemp(prefix="svc-reg-")

    def tearDown(self):
        wine_bridge._LEGACY_SERVICE_CACHE.clear()
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_reg(self, body: str) -> str:
        prefix = os.path.join(self.tmp, "prefix")
        os.makedirs(prefix, exist_ok=True)
        path = os.path.join(prefix, "system.reg")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        return prefix

    def test_legacy_key_is_detected(self):
        prefix = self._write_reg(_write_service_header_body())
        self.assertTrue(wine_bridge._legacy_service_registered(prefix))
        # Cached: a second call must not re-read (and survives file removal).
        os.remove(os.path.join(prefix, "system.reg"))
        self.assertTrue(wine_bridge._legacy_service_registered(prefix))

    def test_missing_legacy_key_is_not_detected(self):
        prefix = self._write_reg(
            "[System" + _REG_DOUBLE + "CurrentControlSet" + _REG_DOUBLE
            + "Services" + _REG_DOUBLE + "WineBoot] 1700000000\n"
            + '"Start"=dword:00000002\n'
        )
        self.assertFalse(wine_bridge._legacy_service_registered(prefix))

    def test_missing_hive_is_not_detected(self):
        prefix = os.path.join(self.tmp, "empty")
        os.makedirs(prefix, exist_ok=True)
        self.assertFalse(wine_bridge._legacy_service_registered(prefix))


class _FakeProc:
    def __init__(self):
        self.pid = 4242
        self.stdout = None
        self.returncode = 0

    def poll(self):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class RemoveLegacyServiceTests(unittest.TestCase):
    """_remove_legacy_service deletes the legacy registration once per prefix."""

    def setUp(self):
        wine_bridge._LEGACY_SERVICE_CACHE.clear()
        wine_bridge._LEGACY_REMOVAL_DONE.clear()
        self.tmp = tempfile.mkdtemp(prefix="svc-legacy-")
        self.prefix = os.path.join(self.tmp, "prefix")
        os.makedirs(os.path.join(self.prefix, "drive_c", "windows"), exist_ok=True)
        self.wine_cmd = os.path.join(self.tmp, "wine")
        with open(self.wine_cmd, "wb") as fh:
            fh.write(b"#!/bin/sh\n")
        self.ext = _make_ext()
        self.runs: list[list[str]] = []
        self._orig_run = wine_bridge.subprocess.run
        wine_bridge.subprocess.run = self._record_run
        self._run_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"", stderr=b""
        )
        self.info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        self.env = {"WINEPREFIX": self.prefix, "PATH": os.environ["PATH"]}

    def tearDown(self):
        wine_bridge.subprocess.run = self._orig_run
        wine_bridge._LEGACY_SERVICE_CACHE.clear()
        wine_bridge._LEGACY_REMOVAL_DONE.clear()
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _record_run(self, cmd, *args, **kwargs):
        self.runs.append(list(cmd))
        return self._run_result

    def _write_legacy_reg(self):
        with open(os.path.join(self.prefix, "system.reg"), "w",
                  encoding="utf-8") as fh:
            fh.write(_write_service_header_body())

    def test_no_legacy_key_never_runs_anything(self):
        self.ext._remove_legacy_service(self.info, self.wine_cmd, self.env)
        self.assertEqual(self.runs, [])

    def test_legacy_key_is_deleted_once_through_live_registry(self):
        self._write_legacy_reg()
        self.ext._remove_legacy_service(self.info, self.wine_cmd, self.env)
        self.assertEqual(len(self.runs), 1, f"runs: {self.runs}")
        cmd = self.runs[0]
        self.assertEqual(cmd[0], self.wine_cmd)
        self.assertEqual(cmd[1], "reg")
        self.assertEqual(cmd[2], "delete")
        self.assertIn("HKLM" + _BS + "System" + _BS + "CurrentControlSet"
                      + _BS + "Services" + _BS + "OrcaWineBridge", cmd)
        self.assertIn("/f", cmd)
        # Cached: a second call must not run anything.
        self.ext._remove_legacy_service(self.info, self.wine_cmd, self.env)
        self.assertEqual(len(self.runs), 1, f"second pass re-ran: {self.runs}")

    def test_stale_service_flag_is_removed_with_the_key(self):
        self._write_legacy_reg()
        stale = os.path.join(self.prefix, "drive_c", "windows",
                             "orca-bridge-svc.flag")
        with open(stale, "w", encoding="utf-8") as fh:
            fh.write("ORCA-WINE-BRIDGE-SERVICE\n")
        self.ext._remove_legacy_service(self.info, self.wine_cmd, self.env)
        self.assertFalse(os.path.exists(stale),
                         "stale service flag survived the cleanup")

    def test_failed_delete_is_retried_on_the_next_call(self):
        self._write_legacy_reg()
        self._run_result = subprocess.CompletedProcess(
            args=[], returncode=3, stdout=b"", stderr=b"reg delete failed"
        )
        self.ext._remove_legacy_service(self.info, self.wine_cmd, self.env)
        self.ext._remove_legacy_service(self.info, self.wine_cmd, self.env)
        self.assertEqual(len(self.runs), 2,
                         "a failed delete must be retried, not cached")


class EnsureClientLaunchFlowTests(unittest.TestCase):
    """_ensure_client launches the supervisor directly — no service layer."""

    _ASSET_NAMES = (
        "_AGENT_EXE", "_AGENT32_EXE", "_NVDA_EXE", "_SOCK_BIN",
        "_SAPI64_DLL", "_SAPI32_DLL", "_HOOK64_DLL", "_HOOK32_DLL",
        "_UIA64_DLL", "_UIA32_DLL",
    )

    def setUp(self):
        wine_bridge._LEGACY_SERVICE_CACHE.clear()
        wine_bridge._LEGACY_REMOVAL_DONE.clear()
        self.tmp = tempfile.mkdtemp(prefix="svc-launch-")
        self.prefix = os.path.join(self.tmp, "prefix")
        sys32 = os.path.join(self.prefix, "drive_c", "windows", "system32")
        os.makedirs(sys32, exist_ok=True)
        self.staged_agent = os.path.join(sys32, "wine-a11y-bridge.exe")
        with open(self.staged_agent, "wb") as fh:
            fh.write(b"MZ")
        self.wine_cmd = os.path.join(self.tmp, "wine")
        with open(self.wine_cmd, "wb") as fh:
            fh.write(b"#!/bin/sh\n")
        self.ext = _make_ext()
        self.runs: list[list[str]] = []
        self.popens: list[list[str]] = []
        self.popen_kwargs: list[dict] = []
        self._orig_run = wine_bridge.subprocess.run
        self._orig_popen = wine_bridge.subprocess.Popen
        wine_bridge.subprocess.run = self._record_run
        wine_bridge.subprocess.Popen = self._record_popen
        self._run_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"", stderr=b""
        )
        self._orig_binaries = {
            name: getattr(wine_bridge, name) for name in self._ASSET_NAMES
        }
        for name in self._ASSET_NAMES:
            path = os.path.join(self.tmp, name + ".bin")
            with open(path, "wb") as fh:
                fh.write(b"payload-" + name.encode())
            setattr(wine_bridge, name, path)

    def tearDown(self):
        for name, path in self._orig_binaries.items():
            setattr(wine_bridge, name, path)
        wine_bridge.subprocess.run = self._orig_run
        wine_bridge.subprocess.Popen = self._orig_popen
        wine_bridge._LEGACY_SERVICE_CACHE.clear()
        wine_bridge._LEGACY_REMOVAL_DONE.clear()
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _record_run(self, cmd, *args, **kwargs):
        self.runs.append(list(cmd))
        return self._run_result

    def _record_popen(self, cmd, *args, **kwargs):
        self.popens.append(list(cmd))
        self.popen_kwargs.append(dict(kwargs))
        return _FakeProc()

    def _supervisor_popens(self):
        return [c for c in self.popens if "--sock" in c]

    def _runs_with(self, needle):
        return [r for r in self.runs if any(needle in a for a in r)]

    def test_first_focus_launches_supervisor_with_no_service_layer(self):
        # First focus on a FRESH prefix (no legacy key): the supervisor is
        # launched immediately — no service install, no one-time prefix
        # shutdown, no relaunch dance. The bridge is up before the game on
        # the very first launch.
        info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        orig_reader = wine_bridge.WineBridge._supervisor_reader
        wine_bridge.WineBridge._supervisor_reader = lambda self_, info_, proc_: None
        try:
            result = self.ext._ensure_client(info, launch=True)
            self.assertIsNone(result)
            sup = self._supervisor_popens()
            self.assertEqual(len(sup), 1, f"popens: {self.popens}")
            self.assertIn("--sock", sup[0])
            self.assertIn(info.sock_path, sup[0])
            self.assertIn("--wine", sup[0])
            self.assertEqual(sup[0][sup[0].index("--wine") + 1], info.wine_bin)
            self.assertIn("--agent", sup[0])
            self.assertIn("C:\\windows\\system32\\wine-a11y-bridge.exe", sup[0])
            # Only the 64-bit agent is staged in this rig — no --agent32.
            self.assertNotIn("--agent32", sup[0])
            # NO service layer anywhere: no svc flag, no diag mirror, no
            # install, no net start, no wineboot shutdown, no wineserver -k.
            self.assertNotIn("--svc-flag", sup[0])
            self.assertNotIn("--diag", sup[0])
            self.assertEqual(self.runs, [], f"unexpected wine runs: {self.runs}")
            self.assertEqual(self._runs_with("--service-install"), [])
            self.assertEqual(self._runs_with("net"), [])
            self.assertEqual(self._runs_with("--shutdown"), [])
            self.assertEqual(self._runs_with("-k"), [])
            # The supervisor's own stdin must be an explicit /dev/null: an
            # inherited fd 0 could be closed in some sessions, and a closed
            # fd 0 corrupts the spawn bookkeeping inside the supervisor (the
            # spawned agent then execs without its stdin pipe).
            sup_kw = [k for c, k in zip(self.popens, self.popen_kwargs)
                      if "--sock" in c]
            self.assertEqual(len(sup_kw), 1)
            self.assertIs(sup_kw[0].get("stdin"), subprocess.DEVNULL)
        finally:
            wine_bridge.WineBridge._supervisor_reader = orig_reader

    def test_legacy_prefix_is_cleaned_and_still_launches(self):
        # A prefix that carries the OLD service registration: the launch
        # still happens immediately, and the legacy key is deleted through
        # the live registry — once — so services.exe cannot start strays.
        with open(os.path.join(self.prefix, "system.reg"), "w",
                  encoding="utf-8") as fh:
            fh.write(_write_service_header_body())
        info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        orig_reader = wine_bridge.WineBridge._supervisor_reader
        wine_bridge.WineBridge._supervisor_reader = lambda self_, info_, proc_: None
        try:
            self.ext._ensure_client(info, launch=True)
        finally:
            wine_bridge.WineBridge._supervisor_reader = orig_reader
        deletes = [r for r in self.runs
                   if len(r) > 2 and r[1] == "reg" and r[2] == "delete"]
        self.assertEqual(len(deletes), 1, f"runs: {self.runs}")
        sup = self._supervisor_popens()
        self.assertEqual(len(sup), 1, f"popens: {self.popens}")


class SockE2ETests(unittest.TestCase):
    """The supervisor's immediate-spawn mode, against a fake wine launcher.

    The supervisor spawns the agents itself as stdio pipe children
    (``wine <agent>.exe --stdio`` — the v0.9 transport) the moment its
    socket is bound — no service, no flag, nothing to wait for; the
    AF_UNIX socket only ever carries Orca extension clients.
    """

    proc = None
    tmpdir = None
    sock_path = None
    log_path = None
    wine_cmd = None

    FAKE_AGENT_STDIO = """
import json, os, sys, stat as _stat

role = "32" if "bridge32" in (sys.argv[1] if len(sys.argv) > 1 else "") else "64"

# Report the fd kinds the agent actually got on 0/1/2 — the e2e rig's
# stand-in for wine's fd->handle mapping (FAKE_AGENT_REPORT unset: silent).
_rep = os.environ.get("FAKE_AGENT_REPORT")
if _rep:
    kinds = []
    for _fd in (0, 1, 2):
        try:
            _m = os.fstat(_fd).st_mode
            kinds.append("fifo" if _stat.S_ISFIFO(_m)
                         else "char" if _stat.S_ISCHR(_m)
                         else "other")
        except OSError:
            kinds.append("closed")
    with open(_rep, "a") as fh:
        fh.write("role=%s fds=%s\\n" % (role, ",".join(kinds)))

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
        if msg.get("cmd") == "hello":
            # The supervisor's spawn handshake — verify it and report it,
            # never reply (the real agent stays silent too).
            if _rep:
                with open(_rep, "a") as fh:
                    fh.write("hello=%s role=%s\\n" % (msg.get("bitness"), role))
        elif msg.get("cmd") == "ping":
            send({"id": msg["id"], "ok": True, "version": "fake-" + role})
        elif msg.get("cmd") == "die":
            sys.exit(0)
        else:
            send({"type": "event", "event": "focus", "src": role})
"""

    FAKE_WINE = """
#!/usr/bin/env python3
import os, sys
agent = os.environ["FAKE_AGENT_SCRIPT"]
os.execv(sys.executable, [sys.executable, agent, sys.argv[1] if len(sys.argv) > 1 else ""])
"""

    def _write(self, path, body, executable=False):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body.lstrip("\n"))
        if executable:
            import stat as _stat
            os.chmod(path, os.stat(path).st_mode | _stat.S_IEXEC)

    def _start(self):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")

        self.tmpdir = tempfile.mkdtemp(prefix="svc-e2e-")
        agent_script = os.path.join(self.tmpdir, "fake_agent_stdio.py")
        self.wine_cmd = os.path.join(self.tmpdir, "fake_wine.py")
        self._write(agent_script, self.FAKE_AGENT_STDIO)
        self._write(self.wine_cmd, self.FAKE_WINE, executable=True)
        self.sock_path = os.path.join(self.tmpdir, "test.sock")
        self.log_path = os.path.join(self.tmpdir, "sup.log")
        cmd = [SOCK_BIN, "--sock", self.sock_path, "--log", self.log_path,
               "--wine", self.wine_cmd,
               "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"]
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(os.environ, FAKE_AGENT_SCRIPT=agent_script),
        )
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(self.sock_path):
            time.sleep(0.05)
        assert os.path.exists(self.sock_path), "supervisor did not create the socket"

    def tearDown(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            if self.proc.stdout:
                self.proc.stdout.close()
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _wait_proc_exit(self, within=4.0):
        end = time.time() + within
        while time.time() < end:
            if self.proc.poll() is not None:
                return self.proc.returncode
            time.sleep(0.05)
        return None

    def test_spawn_is_immediate_ready_and_routing_work(self):
        import socket as _socket

        self._start()
        # No flag, no service: the agents spawn the moment the socket is
        # bound, and READY follows immediately — the bridge is up before
        # the game, every single time.
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
            log = fh.read()
        self.assertIn("spawning agents over stdio pipes", log)
        self.assertIn("spawn wine=", log)
        # The Orca client connects afterwards and gets its requests routed
        # to the spawned child over the stdio pipes, whose answers come back.
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        cli.sendall(b'{"id":7,"cmd":"ping"}\n')
        end = time.time() + 3
        resp = b""
        while time.time() < end and b'"id":7' not in resp:
            try:
                resp += cli.recv(4096)
            except OSError:
                break
        self.assertIn(b'"ok"', resp, f"child never answered: {resp!r}")
        # The child dying ("die" cmd = wineserver killed the prefix) ends
        # the supervisor without any client disconnect.
        cli.sendall(b'{"id":8,"cmd":"die"}\n')
        rc = self._wait_proc_exit()
        self.assertIsNotNone(rc, "supervisor did not exit after its child died")
        self.assertEqual(rc, 0)
        cli.close()

    def test_client_ping_and_leaving_never_ends_the_supervisor(self):
        import socket as _socket

        self._start()
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)
        # A client links, pings and leaves — the supervisor must stay up
        # (Orca may reconnect or probe; the extension terminates the
        # supervisor it owns explicitly when it needs to).
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        cli.sendall(b'{"id":1,"cmd":"ping"}\n')
        end = time.time() + 3
        resp = b""
        while time.time() < end and b'"id":1' not in resp:
            try:
                resp += cli.recv(4096)
            except OSError:
                break
        self.assertIn(b'"ok"', resp)
        cli.close()
        time.sleep(1.0)
        self.assertIsNone(self.proc.poll(),
                          "supervisor exited when its client left")
        # A fresh client can connect and be served right away.
        cli2 = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli2.settimeout(3.0)
        cli2.connect(self.sock_path)
        cli2.sendall(b'{"id":2,"cmd":"ping"}\n')
        end = time.time() + 3
        resp = b""
        while time.time() < end and b'"id":2' not in resp:
            try:
                resp += cli2.recv(4096)
            except OSError:
                break
        self.assertIn(b'"ok"', resp, f"reconnected client never answered: {resp!r}")
        cli2.close()

    def test_second_supervisor_is_refused_on_same_socket(self):
        import socket as _socket

        self._start()
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)
        # The flock arbitration: a second supervisor for the same socket
        # loses the lock and exits at once (rc=2) — while the first one
        # keeps serving. This is the single-instance guarantee that makes
        # a duplicate start harmless (race-free by construction).
        b_cmd = [SOCK_BIN, "--sock", self.sock_path,
                 "--wine", self.wine_cmd,
                 "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"]
        b_proc = subprocess.Popen(
            b_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=dict(os.environ, FAKE_AGENT_SCRIPT="/bin/true"),
        )
        try:
            b_rc = None
            end = time.time() + 5
            while time.time() < end:
                b_rc = b_proc.poll()
                if b_rc is not None:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(b_rc, "second supervisor did not exit")
            self.assertEqual(b_rc, 2, "second supervisor should lose the lock with rc=2")
        finally:
            if b_proc.poll() is None:
                b_proc.kill()
            b_proc.stdout and b_proc.stdout.close()
        # The first supervisor is unaffected.
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        cli.sendall(b'{"id":3,"cmd":"ping"}\n')
        end = time.time() + 3
        resp = b""
        while time.time() < end and b'"id":3' not in resp:
            try:
                resp += cli.recv(4096)
            except OSError:
                break
        self.assertIn(b'"ok"', resp)
        cli.close()

    def test_agent_gets_real_pipes_and_hello_even_with_supervisor_stdin_closed(self):
        # The production "stdin type=2" release blocker: a session that
        # starts the supervisor with fd 0 CLOSED must still hand every
        # spawned agent a real stdin/stdout pipe, and the supervisor must
        # say hello to each child so the agent can verify its starter by
        # protocol (the v0.15 contract) instead of by a handle-type guess.
        import socket as _socket

        self.tmpdir = tempfile.mkdtemp(prefix="svc-e2e-")
        agent_script = os.path.join(self.tmpdir, "fake_agent_stdio.py")
        self.wine_cmd = os.path.join(self.tmpdir, "fake_wine.py")
        self._write(agent_script, self.FAKE_AGENT_STDIO)
        self._write(self.wine_cmd, self.FAKE_WINE, executable=True)
        self.sock_path = os.path.join(self.tmpdir, "closed-stdin.sock")
        self.log_path = os.path.join(self.tmpdir, "sup.log")
        report = os.path.join(self.tmpdir, "agent-fds.txt")
        cmd = [SOCK_BIN, "--sock", self.sock_path, "--log", self.log_path,
               "--wine", self.wine_cmd,
               "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"]

        def _close_stdin():
            try:
                os.close(0)
            except OSError:
                pass

        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(os.environ, FAKE_AGENT_SCRIPT=agent_script,
                     FAKE_AGENT_REPORT=report),
            preexec_fn=_close_stdin,
        )
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(self.sock_path):
            time.sleep(0.05)
        assert os.path.exists(self.sock_path), "supervisor did not create the socket"
        self.assertIn(b"READY", self.proc.stdout.readline())
        deadline = time.time() + 5
        while time.time() < deadline and not os.path.exists(report):
            time.sleep(0.05)
        with open(report, "r", encoding="utf-8") as fh:
            body = fh.read()
        # The agent's fd 0/1 are real fifos even though the supervisor was
        # started with stdin closed, and the hello reached the child.
        self.assertIn("fds=fifo,fifo", body,
                      f"agent stdin/stdout are not pipes: {body!r}")
        self.assertIn("hello=64 role=64", body,
                      f"supervisor hello never reached the child: {body!r}")
        # And the transport still answers end to end.
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        cli.sendall(b'{"id":9,"cmd":"ping"}\n')
        end = time.time() + 3
        resp = b""
        while time.time() < end and b'"id":9' not in resp:
            try:
                resp += cli.recv(4096)
            except OSError:
                break
        self.assertIn(b'"ok"', resp, f"child never answered: {resp!r}")
        cli.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
