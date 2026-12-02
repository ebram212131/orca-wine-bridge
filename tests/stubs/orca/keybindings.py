"""Stub of orca.keybindings mirroring the mask constants and KeyBinding."""

from __future__ import annotations

NO_MODIFIER_MASK = 0
ORCA_MODIFIER_MASK = 1 << 0
SHIFT_MODIFIER_MASK = 1 << 1
CTRL_MODIFIER_MASK = 1 << 2
ALT_MODIFIER_MASK = 1 << 3
ORCA_SHIFT_MODIFIER_MASK = ORCA_MODIFIER_MASK | SHIFT_MODIFIER_MASK
ORCA_CTRL_MODIFIER_MASK = ORCA_MODIFIER_MASK | CTRL_MODIFIER_MASK


class KeyBinding:
    def __init__(self, key: str, modifiers: int, click_count: int = 1) -> None:
        self.key = key
        self.modifiers = modifiers
        self.click_count = click_count
