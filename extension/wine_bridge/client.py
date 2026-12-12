"""Thread-safe newline-delimited JSON AF_UNIX (.sock) client for wine-a11y-bridge."""

from __future__ import annotations

import json
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any


class WineBridgeClient:
        """Connects to wine-a11y-sock over a Linux AF_UNIX socket file."""

        def __init__(
                self,
                sock_path: str,
                on_event: Callable[[dict[str, Any]], None] | None = None,
        ) -> None:
                self.sock_path = sock_path
                self.on_event = on_event
                self._sock: socket.socket | None = None
                self._send_lock = threading.Lock()
                self._pending_lock = threading.Lock()
                self._pending: dict[int, tuple[threading.Event, dict[str, Any] | None]] = {}
                self._next_id = 1
                self._reader_thread: threading.Thread | None = None
                self._closed = False

        @property
        def connected(self) -> bool:
                return self._sock is not None and not self._closed

        def peer_pid(self) -> int | None:
                """Return the Linux PID of the AF_UNIX server peer via SO_PEERCRED."""
                sock = self._sock
                if sock is None:
                        return None
                try:
                        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                        pid, _uid, _gid = struct.unpack("3i", creds)
                        return int(pid) if pid > 0 else None
                except OSError:
                        return None

        def connect(self, timeout: float = 2.0) -> None:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                try:
                        sock.connect(self.sock_path)
                except OSError:
                        sock.close()
                        raise
                sock.settimeout(None)
                self._sock = sock
                self._closed = False
                self._reader_thread = threading.Thread(
                        target=self._reader_loop,
                        name=f"WineBridgeReader-{self.sock_path}",
                        daemon=True,
                )
                self._reader_thread.start()

        def close(self) -> None:
                self._closed = True
                sock = self._sock
                self._sock = None
                if sock is not None:
                        try:
                                sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                                pass
                        try:
                                sock.close()
                        except OSError:
                                pass
                with self._pending_lock:
                        for ev, _ in self._pending.values():
                                ev.set()
                        self._pending.clear()

        def _reader_loop(self) -> None:
                sock = self._sock
                if sock is None:
                        return
                buf = b""
                while not self._closed:
                        try:
                                chunk = sock.recv(4096)
                        except OSError:
                                break
                        if not chunk:
                                break
                        buf += chunk
                        while b"\n" in buf:
                                line, buf = buf.split(b"\n", 1)
                                line = line.strip()
                                if not line:
                                        continue
                                try:
                                        msg = json.loads(line.decode("utf-8", "replace"))
                                except json.JSONDecodeError:
                                        continue
                                self._dispatch(msg)
                self._closed = True

        def _dispatch(self, msg: dict[str, Any]) -> None:
                if "id" in msg:
                        req_id = msg["id"]
                        with self._pending_lock:
                                entry = self._pending.get(req_id)
                                if entry is not None:
                                        ev, _ = entry
                                        self._pending[req_id] = (ev, msg)
                                        ev.set()
                        return
                if msg.get("type") == "event" and self.on_event is not None:
                        try:
                                self.on_event(msg)
                        except Exception:
                                pass

        def request(self, cmd: str, timeout: float = 1.5, **kwargs: Any) -> dict[str, Any] | None:
                if not self.connected or self._sock is None:
                        return None
                ev = threading.Event()
                with self._pending_lock:
                        req_id = self._next_id
                        self._next_id += 1
                        self._pending[req_id] = (ev, None)

                payload = json.dumps({"id": req_id, "cmd": cmd, **kwargs}, separators=(",", ":")).encode("utf-8") + b"\n"
                try:
                        with self._send_lock:
                                if self._sock is None:
                                        return None
                                self._sock.sendall(payload)
                except OSError:
                        with self._pending_lock:
                                self._pending.pop(req_id, None)
                        return None

                if not ev.wait(timeout):
                        with self._pending_lock:
                                self._pending.pop(req_id, None)
                        return None

                with self._pending_lock:
                        _, resp = self._pending.pop(req_id, (ev, None))
                return resp

        def ping_info(self, timeout: float = 1.0) -> dict[str, Any] | None:
                return self.request("ping", timeout=timeout)

        def ping(self) -> bool:
                resp = self.ping_info(timeout=1.0)
                return bool(resp and resp.get("ok"))

        def quit(self, timeout: float = 0.5) -> bool:
                resp = self.request("quit", timeout=timeout)
                return bool(resp and resp.get("ok"))

        def list_agents(self, timeout: float = 1.0) -> list[dict[str, Any]]:
                """Ask the supervisor which agents (64-bit / 32-bit) are alive.

                The supervisor answers from its own child table — it spawned
                every agent itself, so the inventory is exact even when an
                agent is wedged and cannot answer for itself. Used by the
                Agent Manager tooling and the ``listAgents`` status path so
                Orca can report exactly which agents are running without
                relying on bookkeeping alone.
                """
                resp = self.request("listAgents", timeout=timeout)
                if resp and resp.get("ok"):
                        agents = resp.get("agents", [])
                        return agents if isinstance(agents, list) else []
                return []

        def get_focus(self) -> dict[str, Any] | None:
                resp = self.request("getFocus")
                return resp.get("node") if resp and resp.get("ok") else None

        def get_node(self, hwnd: str, id_child: int = 0, item_handle: str = "0x0") -> dict[str, Any] | None:
                resp = self.request("getNode", hwnd=hwnd, idChild=id_child, itemHandle=item_handle)
                return resp.get("node") if resp and resp.get("ok") else None

        def get_parent(self, hwnd: str, id_child: int = 0, item_handle: str = "0x0") -> dict[str, Any] | None:
                resp = self.request("getParent", hwnd=hwnd, idChild=id_child, itemHandle=item_handle)
                return resp.get("node") if resp and resp.get("ok") else None

        def get_children(self, hwnd: str, id_child: int = 0) -> list[dict[str, Any]]:
                resp = self.request("getChildren", hwnd=hwnd, idChild=id_child)
                return resp.get("nodes", []) if resp and resp.get("ok") else []

        def do_action(self, hwnd: str, id_child: int = 0, item_handle: str = "0x0") -> bool:
                resp = self.request("doAction", hwnd=hwnd, idChild=id_child, itemHandle=item_handle)
                return bool(resp and resp.get("ok"))

        def set_sel(self, hwnd: str, start: int, end: int) -> bool:
                resp = self.request("setSel", hwnd=hwnd, start=start, end=end)
                return bool(resp and resp.get("ok"))

        def set_value(self, hwnd: str, value: str, id_child: int = 0) -> bool:
                resp = self.request("setValue", hwnd=hwnd, idChild=id_child, value=value)
                return bool(resp and resp.get("ok"))
