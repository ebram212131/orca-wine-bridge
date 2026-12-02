"""Stub of orca.extension mirroring the documented Extension API."""

from __future__ import annotations

from typing import Any


class _FakeSettings:
    def __init__(self) -> None:
        self._values: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def set(self, key: str, value: Any) -> bool:
        self._values[key] = value
        return True

    def reset(self, key: str) -> bool:
        self._values.pop(key, None)
        return True


class _FakeController:
    def __init__(self) -> None:
        self.log: list[tuple[str, tuple[Any, ...]]] = []

    def speak_message_internal(self, message: str) -> None:
        self.log.append(("speak", (message,)))

    def present_message_internal(self, message: str) -> None:
        self.log.append(("present", (message,)))

    def display_message_internal(self, message: str, persistent: bool = False) -> None:
        self.log.append(("braille", (message, persistent)))

    def execute_command_internal(self, module_name: str, command_name: str) -> None:
        self.log.append(("execute", (module_name, command_name)))

    def get_value_internal(self, module_name: str, property_name: str) -> Any:
        return None

    def set_value_internal(self, module_name: str, property_name: str, value: Any) -> None:
        return None

    def play_tone_internal(self, *args, **kwargs) -> None:
        return None

    def get_active_window_internal(self) -> Any:
        return None

    def get_current_object_internal(self) -> Any:
        return None

    def get_version_internal(self) -> str:
        return "51.0 (stub)"


class ExtensionPreference:
    def __init__(self, kind: str, key: str = "", label: str = "", default: Any = None, **kwargs: Any) -> None:
        self.kind = kind
        self.key = key
        self.label = label
        self.default = default
        self.kwargs = kwargs

    @classmethod
    def info(cls, message: str) -> "ExtensionPreference":
        return cls("info", label=message)

    @classmethod
    def boolean(cls, key: str, label: str, default: bool) -> "ExtensionPreference":
        return cls("boolean", key, label, default)

    @classmethod
    def string(cls, key: str, label: str, default: str) -> "ExtensionPreference":
        return cls("string", key, label, default)

    @classmethod
    def integer(cls, key: str, label: str, default: int, minimum: int, maximum: int) -> "ExtensionPreference":
        return cls("integer", key, label, default, minimum=minimum, maximum=maximum)

    @classmethod
    def floating(cls, key: str, label: str, default: float, minimum: float, maximum: float) -> "ExtensionPreference":
        return cls("float", key, label, default, minimum=minimum, maximum=maximum)

    @classmethod
    def enum(cls, key: str, label: str, choices: tuple, default: str) -> "ExtensionPreference":
        return cls("enum", key, label, default, choices=choices)

    @classmethod
    def path(cls, key: str, label: str, default: str, directory: bool = False) -> "ExtensionPreference":
        return cls("path", key, label, default, directory=directory)

    @classmethod
    def string_list(cls, key: str, label: str, default: list, **kwargs: Any) -> "ExtensionPreference":
        return cls("string_list", key, label, default, **kwargs)


class Extension:
    GROUP_LABEL = ""
    DESCRIPTION = ""
    VERSION = ""
    AUTHOR = ""
    ORGANIZATION = ""
    COPYRIGHT = ""
    WEBSITE = ""

    def __init__(self) -> None:
        self.settings = _FakeSettings()
        self.controller = _FakeController()

    def _get_commands(self) -> list:
        return []

    def get_preferences(self) -> list:
        return []

    def on_ready(self) -> None:
        return None

    def on_enabled(self) -> None:
        return None

    def on_disabled(self) -> None:
        return None

    def on_shutdown(self) -> None:
        return None
