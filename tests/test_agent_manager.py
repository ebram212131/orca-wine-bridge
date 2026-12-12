"""Tests for window_db, agent_state, and the Agent Manager kill path.

Run anywhere (no Wine/desktop needed) — GTK is optional; the manager's
kill logic is exercised headlessly via _kill_agent against a real AF_UNIX
socket pair. The kill path is exercised against BOTH death patterns the
no-service supervisor produces after a quit: it forwards the agent's
``{"id":1,"ok":true}`` response and then exits once its spawned children
are gone (reply + immediate close), and it can vanish without replying
when a wedged agent is torn down by SIGTERM (silent close). Neither may
hang or crash the manager.

    python3 tests/test_agent_manager.py
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "stubs"))
sys.path.insert(0, os.path.join(ROOT, "extension"))
# agent_manager.py imports window_db/agent_state as top-level modules, so the
# wine_bridge package dir itself must be on sys.path (mirrors the PYTHONPATH the
# extension sets when launching the manager subprocess).
sys.path.insert(0, os.path.join(ROOT, "extension", "wine_bridge"))

import orca  # noqa: E402,F401  (stub)
import gi  # noqa: E402,F401  (stub)

import window_db  # noqa: E402
import agent_state  # noqa: E402
import agent_manager  # noqa: E402


class WindowDbTests(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.mkdtemp(prefix="owb-home-")
        self._cfg = os.path.join(self._home, ".config")
        self._patch = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": self._cfg,
            "HOME": self._home,
        })
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        import shutil
        shutil.rmtree(self._home, ignore_errors=True)

    def test_default_wine_prefix_seeded(self):
        self.assertEqual(window_db.get_default_wine_prefix(),
                         os.path.expanduser("~/.wine"))

    def test_set_default_wine_prefix_persists(self):
        window_db.set_default_wine_prefix("/custom/wine")
        self.assertEqual(window_db.get_default_wine_prefix(), "/custom/wine")
        # Survives a reload.
        self.assertEqual(window_db.load()["default_wine_prefix"], "/custom/wine")

    def test_record_prefix_captures_window_name(self):
        rec = window_db.record_prefix("/pfx/game", window_name="AudioWizards",
                                      launcher="Proton (Steam)")
        self.assertEqual(rec.window_name, "AudioWizards")
        self.assertEqual(rec.launcher, "Proton (Steam)")
        self.assertTrue(rec.first_seen)
        got = window_db.get_record("/pfx/game")
        self.assertIsNotNone(got)
        self.assertEqual(got.window_name, "AudioWizards")

    def test_record_prefix_updates_last_seen_not_first(self):
        window_db.record_prefix("/pfx/game", window_name="Game")
        first = window_db.get_record("/pfx/game")
        window_db.record_prefix("/pfx/game", window_name="Game")
        second = window_db.get_record("/pfx/game")
        self.assertEqual(first.first_seen, second.first_seen)

    def test_rename_prefix(self):
        window_db.record_prefix("/pfx/game", window_name="Game")
        rec = window_db.rename_prefix("/pfx/game", "My Game")
        self.assertEqual(rec.friendly_name, "My Game")
        self.assertEqual(window_db.get_record("/pfx/game").friendly_name, "My Game")

    def test_remove_prefix(self):
        window_db.record_prefix("/pfx/game", window_name="Game")
        window_db.remove_prefix("/pfx/game")
        self.assertIsNone(window_db.get_record("/pfx/game"))

    def test_all_records(self):
        window_db.record_prefix("/a", window_name="A")
        window_db.record_prefix("/b", window_name="B")
        names = {r.window_name for r in window_db.all_records()}
        self.assertEqual(names, {"A", "B"})


class AgentStateTests(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.mkdtemp(prefix="owb-state-")
        self._patch = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": os.path.join(self._home, ".config"),
            "HOME": self._home,
        })
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        import shutil
        shutil.rmtree(self._home, ignore_errors=True)

    def test_write_and_read_agents(self):
        agent_state.write_agents([
            {"prefix": "/pfx/a", "friendly_name": "A", "socket_path": "/tmp/a.sock",
             "supervisor_pid": 100, "launcher": "Wine", "connected": True},
            {"prefix": "/pfx/b", "friendly_name": "B", "socket_path": "/tmp/b.sock",
             "supervisor_pid": 200, "launcher": "Proton (Steam)", "connected": True},
        ])
        agents = agent_state.read_agents()
        self.assertEqual(len(agents), 2)
        self.assertEqual(agents[0]["friendly_name"], "A")
        self.assertEqual(agents[1]["launcher"], "Proton (Steam)")

    def test_read_agents_missing_file(self):
        self.assertEqual(agent_state.read_agents(), [])

    def test_clear(self):
        agent_state.write_agents([{"prefix": "/x", "socket_path": "/x.sock"}])
        agent_state.clear()
        self.assertEqual(agent_state.read_agents(), [])


class KillAgentTests(unittest.TestCase):
    """_kill_agent sends a quit command down a real AF_UNIX socket."""

    def test_kill_agent_delivers_quit(self):
        sock_path = tempfile.mktemp(prefix="owb-kill-")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        received = []

        def accept_one():
            srv.settimeout(2.0)
            conn, _ = srv.accept()
            data = conn.recv(128)
            received.append(data)
            conn.sendall(b'{"id":1,"ok":true}\n')
            conn.close()

        t = threading.Thread(target=accept_one)
        t.start()
        self.assertTrue(agent_manager._kill_agent(sock_path))
        t.join()
        self.assertIn(b'"cmd":"quit"', received[0])
        srv.close()
        os.unlink(sock_path)

    def test_kill_agent_missing_socket(self):
        self.assertFalse(agent_manager._kill_agent("/nonexistent/sock"))

    def test_kill_agent_survives_response_then_death(self):
        """Quit via the no-service supervisor: it forwards the agent's ok
        response and exits once its children are gone — reply then close,
        no hang, delivery still reported as True."""
        sock_path = tempfile.mktemp(prefix="owb-kill-repl-")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        received = []

        def accept_one():
            srv.settimeout(2.0)
            conn, _ = srv.accept()
            data = conn.recv(128)
            received.append(data)
            # The supervisor answers for the quitting agent, then dies.
            conn.sendall(b'{"id":1,"ok":true}\n')
            conn.close()

        t = threading.Thread(target=accept_one)
        t.start()
        self.assertTrue(agent_manager._kill_agent(sock_path))
        t.join()
        self.assertIn(b'"cmd":"quit"', received[0])
        srv.close()
        os.unlink(sock_path)

    def test_kill_agent_survives_silent_death(self):
        """A supervisor torn down without answering (wedged agent killed by
        SIGTERM) must not hang or crash the manager either."""
        sock_path = tempfile.mktemp(prefix="owb-kill-silent-")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)

        def accept_one():
            srv.settimeout(2.0)
            conn, _ = srv.accept()
            conn.recv(128)  # consume the quit, never answer
            conn.close()

        t = threading.Thread(target=accept_one)
        t.start()
        self.assertTrue(agent_manager._kill_agent(sock_path))
        t.join()
        srv.close()
        os.unlink(sock_path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
