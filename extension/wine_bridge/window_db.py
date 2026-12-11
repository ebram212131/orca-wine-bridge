"""Persistent window/prefix database for the Orca Wine Bridge.

Stores, in ``~/.config/orca-wine-bridge/window-db.json``:

- the default Wine prefix (``~/.wine`` unless overridden), so the bridge can
  fall back to it without re-detecting;
- per-prefix records keyed by the absolute WINEPREFIX path, each holding the
  window title that triggered the agent's first install in that prefix, a
  user-editable friendly name (set by the Agent Manager's Rename button), the
  detected launcher, and first/last-seen timestamps.

The Agent Manager (``Orca+Shift+W``) reads this db to label every running
agent and writes Rename changes back to it. The format is plain JSON so it is
human-editable and survives Orca restarts and sandbox recycles.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, asdict


def config_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "orca-wine-bridge")


def db_path() -> str:
    return os.path.join(config_dir(), "window-db.json")


@dataclass
class PrefixRecord:
    prefix: str
    window_name: str = ""
    friendly_name: str = ""
    launcher: str = ""
    first_seen: str = ""
    last_seen: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "PrefixRecord":
        return PrefixRecord(
            prefix=d.get("prefix", ""),
            window_name=d.get("window_name", ""),
            friendly_name=d.get("friendly_name", ""),
            launcher=d.get("launcher", ""),
            first_seen=d.get("first_seen", ""),
            last_seen=d.get("last_seen", ""),
        )


_lock = threading.Lock()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _load_raw() -> dict:
    try:
        with open(db_path(), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_raw(data: dict) -> None:
    try:
        os.makedirs(config_dir(), exist_ok=True)
        with open(db_path(), "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
    except OSError:
        pass


def load() -> dict:
    """Return the raw db dict: ``{"default_wine_prefix": ..., "prefixes": {...}}``."""
    with _lock:
        data = _load_raw()
    if not isinstance(data, dict):
        data = {}
    data.setdefault("default_wine_prefix", os.path.expanduser("~/.wine"))
    data.setdefault("prefixes", {})
    if not isinstance(data["prefixes"], dict):
        data["prefixes"] = {}
    return data


def save(data: dict) -> None:
    with _lock:
        _save_raw(data)


def get_default_wine_prefix() -> str:
    return load().get("default_wine_prefix", os.path.expanduser("~/.wine"))


def set_default_wine_prefix(prefix: str) -> None:
    data = load()
    data["default_wine_prefix"] = os.path.expanduser(prefix)
    save(data)


def get_record(prefix: str) -> PrefixRecord | None:
    data = load()
    entry = data["prefixes"].get(os.path.realpath(prefix))
    if not entry:
        return None
    return PrefixRecord.from_dict(entry)


def record_prefix(
    prefix: str,
    window_name: str = "",
    launcher: str = "",
    friendly_name: str | None = None,
) -> PrefixRecord:
    """Create or update a prefix record.

    Called the first time an agent is deployed in a prefix (capturing the
    focused window's title that triggered the install) and on every subsequent
    activation (refreshing ``last_seen``). A non-empty ``window_name`` on the
    first call is kept as the install trigger; later calls only refresh
    ``last_seen`` and ``launcher`` unless a friendly name is given. The
    friendly name is never overwritten by an empty value.
    """
    rp = os.path.realpath(prefix)
    with _lock:
        data = _load_raw()
        data.setdefault("default_wine_prefix", os.path.expanduser("~/.wine"))
        data.setdefault("prefixes", {})
        entry = data["prefixes"].get(rp)
        if entry:
            rec = PrefixRecord.from_dict(entry)
            if window_name and not rec.window_name:
                rec.window_name = window_name
            elif window_name:
                rec.window_name = window_name
            if launcher:
                rec.launcher = launcher
            if friendly_name:
                rec.friendly_name = friendly_name
            rec.last_seen = _now()
        else:
            rec = PrefixRecord(
                prefix=rp,
                window_name=window_name,
                launcher=launcher,
                friendly_name=friendly_name or "",
                first_seen=_now(),
                last_seen=_now(),
            )
        data["prefixes"][rp] = rec.to_dict()
        _save_raw(data)
    return rec


def rename_prefix(prefix: str, friendly_name: str) -> PrefixRecord | None:
    """Set the friendly name of a prefix (the Agent Manager Rename button)."""
    rp = os.path.realpath(prefix)
    with _lock:
        data = _load_raw()
        data.setdefault("prefixes", {})
        entry = data["prefixes"].get(rp)
        if not entry:
            return None
        rec = PrefixRecord.from_dict(entry)
        rec.friendly_name = friendly_name
        rec.last_seen = _now()
        data["prefixes"][rp] = rec.to_dict()
        _save_raw(data)
        return rec


def remove_prefix(prefix: str) -> None:
    rp = os.path.realpath(prefix)
    with _lock:
        data = _load_raw()
        data.setdefault("prefixes", {})
        if rp in data["prefixes"]:
            del data["prefixes"][rp]
            _save_raw(data)


def all_records() -> list[PrefixRecord]:
    data = load()
    return [PrefixRecord.from_dict(v) for v in data["prefixes"].values()]
