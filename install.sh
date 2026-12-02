#!/usr/bin/env bash
# Quick installer: copies the wine_bridge Orca extension into
# ~/.local/share/orca/extensions/ and approves it for Orca 51+.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXT_SRC="$ROOT/extension/wine_bridge"
EXT_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/orca/extensions"
EXT_DIR="$EXT_ROOT/wine_bridge"

if [[ ! -f "$EXT_SRC/__init__.py" ]]; then
        echo "Error: $EXT_SRC/__init__.py not found. Run from the repository root." >&2
        exit 1
fi

mkdir -p "$EXT_ROOT"
rm -rf "$EXT_DIR"
cp -r "$EXT_SRC" "$EXT_DIR"
chmod +x "$EXT_DIR/wine-a11y-sock" "$EXT_DIR/wine-a11y-bridge.exe" \
        "$EXT_DIR/nvda.exe" "$EXT_DIR/wine-a11y-bridge32.exe" 2>/dev/null || true
echo "Installed extension to $EXT_DIR"

if command -v orca >/dev/null 2>&1; then
        echo "Approving extension:"
        orca --approve-extension wine_bridge
        echo "Done. Restart Orca; it will announce 'Wine accessibility bridge active.' when ready."
else
        echo "Orca was not found in PATH. Once Orca 51+ is installed, run:"
        echo "  orca --approve-extension wine_bridge"
        echo "Then restart Orca."
fi
