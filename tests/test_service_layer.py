"""Service-layer tests: OrcaWineBridge as a Windows service in every prefix.

Two layers are covered without Wine:

* Extension logic (``_service_registered`` / ``_ensure_service`` /
  ``_close_prefix`` / ``_launch_supervisor``) — registry-file parsing,
  install command construction, the one-time prefix shutdown, and the
  supervisor launch (which passes the service flag path, the wine command
  and the staged agent paths so the supervisor can spawn the agents as
  stdio pipe children), all against stub Orca/gi modules.
* The Linux supervisor's service-flag mode: the OrcaWineBridge service
  announces itself by creating its flag file inside the prefix — that flag
  IS the service's message; the supervisor spawns the agents itself over
  stdio pipes (the v0.9 transport, exercised here through a fake wine
  launcher), the AF_UNIX socket stays Linux-side only, and the supervisor
  dies with the service flag. When no flag has appeared yet the supervisor
  waits EVENT-DRIVEN with no deadline — only a client leaving, all
  children dying, the flag disappearing, or a signal ends it.

Runs anywhere Python 3 runs — no Wine, no X11, no desktop.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import textwrap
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


class ServiceRegisteredTests(unittest.TestCase):
    def setUp(self):
        wine_bridge._SERVICE_CACHE.clear()
        self.tmp = tempfile.mkdtemp(prefix="svc-reg-")

    def tearDown(self):
        wine_bridge._SERVICE_CACHE.clear()
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_reg(self, body: str) -> str:
        prefix = os.path.join(self.tmp, "prefix")
        os.makedirs(prefix, exist_ok=True)
        path = os.path.join(prefix, "system.reg")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        return prefix

    def _service_header(self) -> str:
        return (
            "[System" + _REG_DOUBLE + "CurrentControlSet" + _REG_DOUBLE
            + "Services" + _REG_DOUBLE + "OrcaWineBridge] 1700000000\n"
        )

    def test_service_key_is_detected(self):
        body = (
            self._service_header()
            + "#time=1d2c3\n"
            + '"Start"=dword:00000002\n'
            + '"ImagePath"=str(2):"C:' + _REG_DOUBLE + 'windows'
            + _REG_DOUBLE + 'system32' + _REG_DOUBLE + 'wine-a11y-bridge.exe"\n'
            + "\n"
            + "[Software" + _REG_DOUBLE + "Wine" + _REG_DOUBLE
            + "DllOverrides] 1700000001\n"
            + '"uiautomationcore"="native,builtin"\n'
        )
        prefix = self._write_reg(body)
        self.assertTrue(wine_bridge._service_registered(prefix))
        # Cached: a second call must not re-read (and survives file removal).
        os.remove(os.path.join(prefix, "system.reg"))
        self.assertTrue(wine_bridge._service_registered(prefix))

    def test_missing_service_key_is_not_detected(self):
        prefix = self._write_reg(
            "[System" + _REG_DOUBLE + "CurrentControlSet" + _REG_DOUBLE
            + "Services" + _REG_DOUBLE + "WineBoot] 1700000000\n"
            + '"Start"=dword:00000002\n'
        )
        self.assertFalse(wine_bridge._service_registered(prefix))

    def test_missing_hive_is_not_detected(self):
        prefix = os.path.join(self.tmp, "empty")
        os.makedirs(prefix, exist_ok=True)
        self.assertFalse(wine_bridge._service_registered(prefix))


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


class EnsureServiceTests(unittest.TestCase):
    def setUp(self):
        wine_bridge._SERVICE_CACHE.clear()
        self.tmp = tempfile.mkdtemp(prefix="svc-install-")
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
        self._orig_run = wine_bridge.subprocess.run
        self._orig_popen = wine_bridge.subprocess.Popen
        wine_bridge.subprocess.run = self._record_run
        wine_bridge.subprocess.Popen = self._record_popen
        self._run_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"", stderr=b""
        )

    def tearDown(self):
        wine_bridge.subprocess.run = self._orig_run
        wine_bridge.subprocess.Popen = self._orig_popen
        wine_bridge._SERVICE_CACHE.clear()
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _record_run(self, cmd, *args, **kwargs):
        self.runs.append(list(cmd))
        return self._run_result

    def _record_popen(self, cmd, *args, **kwargs):
        self.popens.append(list(cmd))
        return _FakeProc()


class EnsureServiceBehaviour(EnsureServiceTests):
    def test_install_fires_service_install(self):
        info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        env = {"WINEPREFIX": self.prefix, "PATH": os.environ["PATH"]}
        state = self.ext._ensure_service(info, self.wine_cmd, env)
        self.assertEqual(state, "installed")
        self.assertEqual(len(self.runs), 1, f"expected only the install run, got {self.runs}")
        cmd = self.runs[0]
        self.assertEqual(cmd[0], self.wine_cmd)
        self.assertIn("C:" + _BS + "windows" + _BS + "system32"
                      + _BS + "wine-a11y-bridge.exe", cmd)
        self.assertIn("--service-install", cmd)
        self.assertIn("--sock", cmd)
        self.assertIn(info.sock_path, cmd)
        # Cached after success.
        self.assertTrue(wine_bridge._service_registered(self.prefix))

    def test_registered_prefix_skips_the_install_run(self):
        wine_bridge._SERVICE_CACHE[os.path.realpath(self.prefix)] = True
        info = _make_info(self.prefix)
        state = self.ext._ensure_service(info, self.wine_cmd, {"WINEPREFIX": self.prefix})
        self.assertEqual(state, "registered")
        self.assertEqual(self.runs, [])

    def test_missing_staged_agent_fails(self):
        os.remove(self.staged_agent)
        info = _make_info(self.prefix)
        state = self.ext._ensure_service(info, self.wine_cmd, {"WINEPREFIX": self.prefix})
        self.assertEqual(state, "failed")
        self.assertEqual(self.runs, [])

    def test_install_failure_returns_failed(self):
        self._run_result = subprocess.CompletedProcess(
            args=[], returncode=3, stdout=b"", stderr=b"CreateService failed"
        )
        info = _make_info(self.prefix)
        state = self.ext._ensure_service(info, self.wine_cmd, {"WINEPREFIX": self.prefix})
        self.assertEqual(state, "failed")

    def test_wineserver_sibling_preferred_over_path(self):
        sibling = os.path.join(self.tmp, "wineserver")
        with open(sibling, "wb") as fh:
            fh.write(b"#!")
        self.assertEqual(self.ext._wineserver_for(self.wine_cmd), sibling)
        # No sibling next to the loader: whatever PATH resolves (a literal
        # "wineserver" or an absolute path on machines with wine installed).
        fallback = self.ext._wineserver_for("/nonexistent-dir/wine")
        self.assertTrue(fallback == "wineserver" or fallback.endswith("/wineserver"),
                        f"unexpected wineserver fallback: {fallback!r}")


class EnsureClientServiceFlowTests(EnsureServiceTests):
    """_ensure_client wires the service layer before the legacy spawn loop."""

    _ASSET_NAMES = (
        "_AGENT_EXE", "_AGENT32_EXE", "_NVDA_EXE", "_SOCK_BIN",
        "_SAPI64_DLL", "_SAPI32_DLL", "_HOOK64_DLL", "_HOOK32_DLL",
        "_UIA64_DLL", "_UIA32_DLL",
    )

    def setUp(self):
        super().setUp()
        self._orig_binaries = {
            name: getattr(wine_bridge, name) for name in self._ASSET_NAMES
        }

    def tearDown(self):
        for name, path in self._orig_binaries.items():
            setattr(wine_bridge, name, path)
        super().tearDown()

    def _prime(self):
        """Stage every module-level asset the deploy steps expect.

        Priming ALL of them (not only the agents) makes the deploy behave
        identically whether or not built binaries happen to exist — CI runs
        this suite after build.sh built the real ones into the source tree.
        """
        for name in self._ASSET_NAMES:
            path = os.path.join(self.tmp, name + ".bin")
            with open(path, "wb") as fh:
                fh.write(b"payload-" + name.encode())
            setattr(wine_bridge, name, path)

    def _supervisor_popens(self):
        return [c for c in self.popens if "--sock" in c]

    def _runs_with(self, needle):
        return [r for r in self.runs if any(needle in a for a in r)]

    def test_install_path_closes_prefix_and_returns_none(self):
        self._prime()
        info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        result = self.ext._ensure_client(info, launch=True)
        self.assertIsNone(result)
        # install + wineboot shutdown + wineserver -k, in that order
        installs = self._runs_with("--service-install")
        boots = self._runs_with("--shutdown")
        kills = self._runs_with("-k")
        self.assertEqual(len(installs), 1, f"runs: {self.runs}")
        self.assertEqual(len(boots), 1, f"runs: {self.runs}")
        self.assertEqual(len(kills), 1, f"runs: {self.runs}")
        self.assertIn("C:\\windows\\system32\\wine-a11y-bridge.exe", installs[0])
        self.assertIn(info.sock_path, installs[0])
        # The supervisor must not be spawned on this pass.
        self.assertEqual(self._supervisor_popens(), [])

    def test_registered_path_launches_service_supervisor_once(self):
        self._prime()
        wine_bridge._SERVICE_CACHE[os.path.realpath(self.prefix)] = True
        info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        orig_reader = wine_bridge.WineBridge._supervisor_reader
        wine_bridge.WineBridge._supervisor_reader = lambda self_, info_, proc_: None
        try:
            result = self.ext._ensure_client(info, launch=True)
            self.assertIsNone(result)
            # The service is the one and only starter: exactly ONE
            # supervisor launch — no spawn fallback, no per-candidate
            # retries. The launch carries the service's flag path, the wine
            # command and the staged agent path so the supervisor can spawn
            # the stdio pipe children the moment the flag appears.
            sup = self._supervisor_popens()
            self.assertEqual(len(sup), 1, f"popens: {self.popens}")
            self.assertIn("--sock", sup[0])
            self.assertIn(info.sock_path, sup[0])
            self.assertIn("C:\\windows\\system32\\wine-a11y-bridge.exe", sup[0])
            self.assertIn("--svc-flag", sup[0])
            self.assertIn(wine_bridge._svc_flag_path(self.prefix), sup[0])
            self.assertIn("--wine", sup[0])
            # The launch uses the first candidate — the recovered wine_bin.
            self.assertEqual(sup[0][sup[0].index("--wine") + 1], info.wine_bin)
            self.assertIn("--agent", sup[0])
            # Only the 64-bit agent is staged in this rig — no --agent32.
            self.assertNotIn("--agent32", sup[0])
            # No manual start anywhere: services.exe auto-starts the service
            # at wineserver boot (Start=2), and the event-driven wait absorbs
            # whatever boot timing it chooses. The launch still carries the
            # diag mirror path so the wait is diagnosable from one log.
            self.assertEqual(self._runs_with("--service-start"), [],
                             f"runs: {self.runs}")
            self.assertEqual(self._runs_with("wineboot"), [])
            self.assertIn("--diag", sup[0])
        finally:
            wine_bridge.WineBridge._supervisor_reader = orig_reader

    def test_failed_service_keeps_bridge_down(self):
        self._prime()
        # The deploy re-stages the agent, so force the failure through the
        # install command's exit code instead.
        self._run_result = subprocess.CompletedProcess(
            args=[], returncode=3, stdout=b"", stderr=b"CreateService failed"
        )
        info = _make_info(self.prefix, env={"STEAM_COMPAT_DATA_PATH": self.tmp})
        result = self.ext._ensure_client(info, launch=True)
        self.assertIsNone(result)
        # No spawn fallback: a failed service keeps the bridge down until the
        # next window focus retries the install — nothing may be launched.
        self.assertEqual(self._supervisor_popens(), [],
                         f"spawn fallback still exists: {self.popens}")
        # No service install ran (the wine command fails with rc=3), so
        # the prefix must NOT be shut down either.
        self.assertEqual(self._runs_with("wineboot"), [])


class ServiceSockE2ETests(unittest.TestCase):
    """The supervisor's service-flag mode, against a fake wine launcher.

    The supervisor spawns the agents itself as stdio pipe children
    (``wine <agent>.exe --stdio`` — the v0.9 transport) the moment the
    OrcaWineBridge service's announcement flag appears inside the prefix;
    the AF_UNIX socket only ever carries Orca extension clients.
    """

    proc = None
    tmpdir = None
    sock_path = None
    log_path = None
    flag_path = None
    wine_cmd = None

    FAKE_AGENT_STDIO = """
import json, sys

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
        if msg.get("cmd") == "ping":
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

    def _start(self, with_flag=False):
        if not os.path.exists(SOCK_BIN):
            raise unittest.SkipTest("wine-a11y-sock not built")
        import stat as _stat

        self.tmpdir = tempfile.mkdtemp(prefix="svc-e2e-")
        agent_script = os.path.join(self.tmpdir, "fake_agent_stdio.py")
        self.wine_cmd = os.path.join(self.tmpdir, "fake_wine.py")
        self._write(agent_script, self.FAKE_AGENT_STDIO)
        self._write(self.wine_cmd, self.FAKE_WINE, executable=True)
        self.sock_path = os.path.join(self.tmpdir, "test.sock")
        self.log_path = os.path.join(self.tmpdir, "sup.log")
        self.flag_path = os.path.join(self.tmpdir, "orca-bridge-svc.flag")
        if with_flag:
            self._write(self.flag_path, "ORCA-WINE-BRIDGE-SERVICE\n")
        cmd = [SOCK_BIN, "--sock", self.sock_path, "--log", self.log_path,
               "--svc-flag", self.flag_path, "--wine", self.wine_cmd,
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

    def test_flag_present_spawns_children_and_routes(self):
        import socket as _socket

        self._start(with_flag=True)
        # The service flag is already there (services.exe auto-started the
        # service long before): the agents spawn on the first loop round and
        # READY follows immediately.
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
            log = fh.read()
        self.assertIn("service flag seen", log)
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

    def test_no_service_flag_is_an_event_driven_wait_never_a_deadline(self):
        import socket as _socket
        import select

        self._start()
        # No service flag: the supervisor waits INDEFINITELY (the service
        # may not have started at all when the supervisor comes up — the
        # 15 s bug). It must still be alive after two seconds, with the
        # wait logged; no READY, nothing spawned.
        time.sleep(2.0)
        self.assertIsNone(self.proc.poll(),
                          "supervisor gave up while the service had not announced itself")
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
            log = fh.read()
        self.assertIn("waiting for the OrcaWineBridge service flag (no timeout)", log)
        self.assertNotIn("spawn wine=", log)
        has_output = bool(select.select([self.proc.stdout], [], [], 0.3)[0])
        out = (self.proc.stdout.read1(16) or b"") if has_output else b""
        self.assertNotIn(b"READY", out, f"READY without the service flag: {out!r}")
        # The only event-driven exit before any spawn: its client leaving
        # (the extension reader that owned the wait is gone).
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        cli.sendall(b'{"id":1,"cmd":"ping"}\n')
        cli.close()
        rc = self._wait_proc_exit()
        self.assertIsNotNone(rc, "supervisor did not exit after its client left")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.sock_path), "socket left behind on exit")

    def test_client_may_connect_before_the_service_announces(self):
        import socket as _socket

        self._start()
        # The extension connects first and waits for READY; the service
        # starts afterwards and its flag appears — the real boot order.
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        self._write(self.flag_path, "ORCA-WINE-BRIDGE-SERVICE\n")
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)
        # Now routing works both ways through the spawned child.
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

    def test_service_flag_disappearing_ends_the_supervisor(self):
        import socket as _socket

        self._start(with_flag=True)
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)
        cli = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        # The service's idle watcher stopped the service: the flag is
        # deleted — the prefix is closing even though the client stays.
        os.remove(self.flag_path)
        rc = self._wait_proc_exit()
        self.assertIsNotNone(rc, "supervisor did not exit after the flag vanished")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.sock_path),
                         "socket file survived the supervisor exit")
        cli.close()

    def test_second_supervisor_is_refused_on_same_socket(self):
        import socket as _socket

        self._start(with_flag=True)
        # The flock arbitration: a second supervisor for the same socket
        # loses the lock and exits at once (rc=2) — while the first one
        # keeps serving.
        b_cmd = [SOCK_BIN, "--sock", self.sock_path, "--svc-flag", self.flag_path,
                 "--wine", self.wine_cmd,
                 "--agent", "C:\\windows\\system32\\wine-a11y-bridge.exe"]
        b_proc = subprocess.Popen(b_cmd, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,
                                  env=dict(os.environ, FAKE_AGENT_SCRIPT="/bin/true"))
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
        # The first supervisor is unaffected: it saw the flag and spawned.
        ready = self.proc.stdout.readline()
        self.assertIn(b"READY", ready)


if __name__ == "__main__":
    unittest.main(verbosity=2)
