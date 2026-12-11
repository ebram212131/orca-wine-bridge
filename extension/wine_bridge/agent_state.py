"""Snapshot of running bridge agents, written for the Agent Manager subprocess.

The Orca extension runs in the Orca process; the Agent Manager (``agent_manager.py``)
runs as a separate GTK subprocess so it can show its own window. To bridge the
two without inventing a new IPC channel, the extension writes the list of
currently running agents to ``~/.config/orca-wine-bridge/agents.json`` whenever
an agent connects or disconnects, and the manager reads it on launch.

Each entry carries the prefix, the friendly name from ``window_db``, the
supervisor socket path (so the manager can send ``quit`` directly to kill a
specific agent), the supervisor PID, the detected launcher, and whether the
Orca side currently considers the client connected.

The file is also the basis for the ``listAgents`` socket command: the
extension can answer "which agents are running" from this snapshot without
the manager having to probe every socket itself.
"""

from __future__ import annotations

import json
import os
import threading
import time

try:
    from . import window_db  # package context (extension import)
except ImportError:  # pragma: no cover - subprocess top-level import
    import window_db  # type: ignore


def agents_path() -> str:
    return os.path.join(window_db.config_dir(), "agents.json")

_lock = threading.Lock()


def write_agents(entries: list[dict]) -> None:
    """Atomically write the running-agents snapshot."""
    payload = {
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "agents": entries,
    }
    with _lock:
        try:
            os.makedirs(window_db.config_dir(), exist_ok=True)
            tmp = agents_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, agents_path())
        except OSError:
            pass


def read_agents() -> list[dict]:
    """Read the running-agents snapshot; returns [] on any error."""
    with _lock:
        try:
            with open(agents_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return []
    if isinstance(data, dict):
        agents = data.get("agents")
        if isinstance(agents, list):
            return agents
    return []


def clear() -> None:
    """Remove the snapshot (called when bridging stops)."""
    with _lock:
        try:
            if os.path.exists(agents_path()):
                os.unlink(agents_path())
        except OSError:
            pass
