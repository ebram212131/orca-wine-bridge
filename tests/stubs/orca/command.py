"""Stub of orca.command mirroring KeyboardCommand construction."""

from __future__ import annotations

from typing import Any, Callable


class Command:
    def __init__(self, name: str, function: Callable, group_label: str, description: str) -> None:
        self._name = name
        self._function = function
        self._group_label = group_label
        self._description = description

    def get_name(self) -> str:
        return self._name

    def get_function(self) -> Callable:
        return self._function

    def get_group_label(self) -> str:
        return self._group_label

    def get_description(self) -> str:
        return self._description


class KeyboardCommand(Command):
    def __init__(
        self,
        name: str,
        function: Callable,
        group_label: str,
        description: str,
        desktop_keybinding: Any = None,
        laptop_keybinding: Any = None,
    ) -> None:
        super().__init__(name, function, group_label, description)
        self._desktop_keybinding = desktop_keybinding
        self._laptop_keybinding = laptop_keybinding
