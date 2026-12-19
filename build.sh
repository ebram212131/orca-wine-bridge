#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

EXT_SRC="extension/wine_bridge"
AGENT_SRCS=(
        "wine-agent/wine_a11y_bridge.c"
        "wine-agent/bridge_controls.c"
        "wine-agent/bridge_uia_msaa.c"
        "wine-agent/bridge_snapshot.c"
        "wine-agent/bridge_nvda_rpc.c"
)
# The 32-bit (WoW64) agent links everything above EXCEPT bridge_nvda_rpc.c
# (it is compiled with -DAGENT_NO_RPC): only the 64-bit agent hosts the NVDA
# Controller RPC server — exactly like real NVDA, where the controller
# interfaces live in nvda.exe and 32-bit clients reach them through
# bitness-agnostic ncalrpc. The 32-bit agent keeps every other duty (WoW64
# hooks, control reads, UIA/MSAA, SAPI fallback).
AGENT32_SRCS=(
        "wine-agent/wine_a11y_bridge.c"
        "wine-agent/bridge_controls.c"
        "wine-agent/bridge_uia_msaa.c"
        "wine-agent/bridge_snapshot.c"
)
# widl-generated NVDA Controller server stubs, one file per bitness (the NDR
# format strings differ between Win32 and Win64). Compiled from
# wine-agent/idl/nvdaController.idl — NVDA's own interface definitions (see
# the widl recipe at the bottom of this file). Only the 64-bit stub is
# linked; ./build.sh widl keeps the 32-bit stub in sync in case the server
# ever needs to move.
AGENT_RPC_S64="wine-agent/nvdaController_s.c"
AGENT_RPC_S32="wine-agent/nvdaController_s_x86.c"
AGENT_RPC_IDL="wine-agent/idl/nvdaController.idl"
AGENT_RPC_ACF="wine-agent/idl/nvdaController.acf"
AGENT_RPC_HDR="wine-agent/nvdaController.h"
AGENT_HDR="wine-agent/bridge.h"
AGENT_BIN="$EXT_SRC/wine-a11y-bridge.exe"
AGENT32_BIN="$EXT_SRC/wine-a11y-bridge32.exe"
HOOK_SRC="wine-agent/wine_a11y_hook.c"
HOOK_BIN="$EXT_SRC/wine-a11y-hook.dll"
HOOK32_BIN="$EXT_SRC/wine-a11y-hook32.dll"
# nvda_controller_client.c (the nvdaControllerClient32/64.dll shim) is NOT
# built and NOT deployed: nothing needs it. Controller clients reach the
# agent's RPC server directly over ncalrpc, which is exactly how the proven
# BlindGameTalk reference works — it ships build/x64/nvda.exe and no client
# DLLs at all. The source stays in the tree for reference only.
SAPI_SRC="wine-agent/wine_sapi_tts.c"
# The 64-bit agent is additionally deployed as nvda.exe — the process name
# real NVDA runs, and the ONLY one the proven BlindGameTalk reference ships
# (its build/ has no nvda_slave.exe anywhere) — so games that scan the
# process list (WMI Win32_Process, Toolhelp32 snapshots) instead of probing
# windows/RPC also detect the stand-in. Real NVDA's nvda_slave.exe is an
# on-demand helper for NVDA-internal tasks (it drives NvdaControllerInternal,
# the in-process control interface this bridge deliberately never serves),
# not a detection signal, so the 32-bit agent keeps running under its own
# name.
NVDA_EXE="$EXT_SRC/nvda.exe"
SAPI_SRC="wine-agent/wine_sapi_tts.c"
SAPI64_BIN="$EXT_SRC/wine-sapi-tts64.dll"
SAPI32_BIN="$EXT_SRC/wine-sapi-tts32.dll"
SOCK_SRC="wine-agent/wine_a11y_sock.c"
SOCK_BIN="$EXT_SRC/wine-a11y-sock"
UIA_SRC="wine-agent/wine_uia_proxy.c"
UIA_DEF="wine-agent/wine_uia_proxy.def"
UIA64_BIN="$EXT_SRC/wine-uia-proxy64.dll"
UIA32_BIN="$EXT_SRC/wine-uia-proxy32.dll"
VER_PY="$EXT_SRC/bridge_version.py"
EXT_PKG="orca-wine-bridge.zip"
EXT_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/orca/extensions/wine_bridge"

cmd="${1:-build}"

GCC_BIN="$(command -v gcc || true)"
if [[ -z "$GCC_BIN" ]]; then
        GCC_BIN="$(ls /nix/store/*-gcc-*/bin/gcc 2>/dev/null | head -n 1 || true)"
fi

# Optional sysroot overrides for relocated/portable mingw-w64 toolchains
# (e.g. extracted from .deb packages without root). Leave unset for a
# normal distro install — the compilers then find their own headers.
SYSROOT_64_FLAGS=()
[[ -n "${MINGW_SYSROOT_64:-}" ]] && SYSROOT_64_FLAGS=(--sysroot="$MINGW_SYSROOT_64")
SYSROOT_32_FLAGS=()
[[ -n "${MINGW_SYSROOT_32:-}" ]] && SYSROOT_32_FLAGS=(--sysroot="$MINGW_SYSROOT_32")

require_tools() {
        local missing=0
        for tool in x86_64-w64-mingw32-gcc i686-w64-mingw32-gcc; do
                if ! command -v "$tool" >/dev/null 2>&1; then
                        echo "Error: required compiler '$tool' not found in PATH." >&2
                        missing=1
                fi
        done
        if [[ -z "$GCC_BIN" && ! -x "$SOCK_BIN" ]]; then
                echo "Error: 'gcc' not found in PATH or /nix/store and '$SOCK_BIN' does not exist." >&2
                missing=1
        fi
        if [[ "$missing" -ne 0 ]]; then
                echo "Install mingw-w64 (both x86_64 and i686) and gcc to build 64-bit, 32-bit, and Linux binaries." >&2
                exit 1
        fi
}

build_agent() {
        require_tools
        mkdir -p "$EXT_SRC"

        local ver
        ver="$(sha256sum "${AGENT_SRCS[@]}" "$AGENT_HDR" "wine-agent/bridge_ipc.h" "$HOOK_SRC" "$SAPI_SRC" "$SOCK_SRC" "$UIA_SRC" "$UIA_DEF" "$AGENT_RPC_IDL" "$AGENT_RPC_ACF" "$AGENT_RPC_HDR" "$AGENT_RPC_S64" | sha256sum | cut -c1-12)"
        cat > "$VER_PY" <<EOF
# Auto-generated by build.sh — do not edit manually.
BRIDGE_VERSION = "$ver"
EOF

        # 64-bit Windows binaries (x86_64)
        # The hook DLL now also patches UIA notification exports in-process
        # (no DllOverride) and mends the Prism RPC stubs, so it links the
        # same COM/RPC libs the UIA proxy did.
        x86_64-w64-mingw32-gcc "${SYSROOT_64_FLAGS[@]}" -O2 -Wall -Wextra -DUNICODE -D_UNICODE \
                "$HOOK_SRC" -shared -o "$HOOK_BIN" -lole32 -loleaut32 -luuid -lrpcrt4
        x86_64-w64-mingw32-gcc "${SYSROOT_64_FLAGS[@]}" -O2 -Wall -Wextra -DUNICODE -D_UNICODE \
                "$SAPI_SRC" -shared -o "$SAPI64_BIN" -lole32 -luuid
        x86_64-w64-mingw32-gcc "${SYSROOT_64_FLAGS[@]}" -O2 -Wall -Wextra -DUNICODE -D_UNICODE \
                "$UIA_SRC" -shared -o "$UIA64_BIN" "$UIA_DEF" -lole32 -loleaut32 -luuid -lrpcrt4
        # -I.: the widl-generated stub includes its header as
        # "wine-agent/nvdaController.h" (mirroring the -H path used to
        # generate it), which only resolves from the repo root.
        x86_64-w64-mingw32-gcc "${SYSROOT_64_FLAGS[@]}" -O2 -Wall -Wextra -mwindows -DUNICODE -D_UNICODE \
                -DBRIDGE_VERSION="\"$ver\"" -I. \
                "${AGENT_SRCS[@]}" "$AGENT_RPC_S64" -o "$AGENT_BIN" \
                -lole32 -loleaut32 -loleacc -luuid -luiautomationcore -lrpcrt4 -lws2_32 -ladvapi32 \
                -Wl,--allow-multiple-definition
        # --allow-multiple-definition: mingw-w64 ships IID_IAccessible in both
        # libuuid.a and liboleacc.a; the values are identical, so either wins.
        # The 64-bit agent is additionally deployed as nvda.exe — the process
        # name real NVDA runs — so process-list scans detect the stand-in.
        cp -f "$AGENT_BIN" "$NVDA_EXE"

        # 32-bit Windows binaries (i686 / WoW64). The 32-bit agent is the
        # WoW64 half of the pair: it hooks and reads 32-bit processes that a
        # 64-bit agent can never reach.
        i686-w64-mingw32-gcc "${SYSROOT_32_FLAGS[@]}" -O2 -Wall -Wextra -DUNICODE -D_UNICODE \
                "$HOOK_SRC" -shared -Wl,--kill-at -o "$HOOK32_BIN" -lole32 -loleaut32 -luuid -lrpcrt4
        i686-w64-mingw32-gcc "${SYSROOT_32_FLAGS[@]}" -O2 -Wall -Wextra -DUNICODE -D_UNICODE \
                "$SAPI_SRC" -shared -Wl,--kill-at -o "$SAPI32_BIN" -lole32 -luuid
        i686-w64-mingw32-gcc "${SYSROOT_32_FLAGS[@]}" -O2 -Wall -Wextra -DUNICODE -D_UNICODE \
                "$UIA_SRC" -shared -Wl,--kill-at -o "$UIA32_BIN" "$UIA_DEF" -lole32 -loleaut32 -luuid -lrpcrt4
        # -DAGENT_NO_RPC: the 32-bit agent does not host the Controller RPC
        # server (see AGENT32_SRCS above) — only the 64-bit agent does.
        i686-w64-mingw32-gcc "${SYSROOT_32_FLAGS[@]}" -O2 -Wall -Wextra -mwindows -DUNICODE -D_UNICODE \
                -DBRIDGE_VERSION="\"$ver\"" -DAGENT_NO_RPC -I. \
                "${AGENT32_SRCS[@]}" -o "$AGENT32_BIN" \
                -lole32 -loleaut32 -loleacc -luuid -luiautomationcore -lrpcrt4 -lws2_32 -ladvapi32 \
                -Wl,--allow-multiple-definition

        # Linux AF_UNIX socket supervisor (host gcc: keep any GCC_EXEC_PREFIX
        # meant for the mingw cross compilers out of its way)
        if [[ -n "$GCC_BIN" ]]; then
                env -u GCC_EXEC_PREFIX "$GCC_BIN" -O2 -Wall -Wextra -D_GNU_SOURCE "$SOCK_SRC" -o "$SOCK_BIN"
        else
                echo "Warning: 'gcc' not found; keeping existing $SOCK_BIN" >&2
        fi

        echo "Built 64-bit agent (hosts the Controller RPC server), 32-bit agent (no RPC), and Linux supervisor (version=$ver)"
}

check_python() {
        python3 -m py_compile "$EXT_SRC/__init__.py" "$EXT_SRC/client.py" \
                "$EXT_SRC/presentation.py" "$EXT_SRC/wine_env.py" "$EXT_SRC/bridge_version.py"
        python3 tests/test_extension_unit.py
        python3 tests/test_proton_env.py
        python3 tests/test_launcher_env.py
        python3 tests/test_service_layer.py
        if [[ -x "$SOCK_BIN" ]]; then
                python3 tests/test_sock_routing.py
        fi
}

clean_build() {
        # Literal names for the retired artifacts (nvda_slave.exe, the
        # nvdaControllerClient shims) so `clean` also wipes leftovers from
        # older builds.
        rm -f \
                "$AGENT_BIN" \
                "$AGENT32_BIN" \
                "$NVDA_EXE" \
                "$EXT_SRC/nvda_slave.exe" \
                "$HOOK_BIN" \
                "$HOOK32_BIN" \
                "$EXT_SRC/nvdaControllerClient64.dll" \
                "$EXT_SRC/nvdaControllerClient32.dll" \
                "$SAPI64_BIN" \
                "$SAPI32_BIN" \
                "$UIA64_BIN" \
                "$UIA32_BIN" \
                "$SOCK_BIN" \
                "$VER_PY" \
                "$EXT_PKG"
        find "$EXT_SRC" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
        echo "Cleaned build artifacts"
}

regen_widl() {
        # Regenerate the committed NVDA Controller server stubs from NVDA's
        # own IDL (wine-agent/idl/nvdaController.idl, copied verbatim from the
        # NVDA source tree — see the idl/ directory). Needs mingw-w64-tools
        # (widl). The generated files are committed, so the regular build
        # does not depend on the host widl version; run this only after
        # changing the IDL:
        #
        #   ./build.sh widl
        command -v x86_64-w64-mingw32-widl >/dev/null 2>&1 || {
                echo "Error: x86_64-w64-mingw32-widl not found (install mingw-w64-tools)." >&2
                exit 1
        }
        x86_64-w64-mingw32-widl -m64 -h -s --prefix-server=nvdaController_ \
                -S "$AGENT_RPC_S64" -H "$AGENT_RPC_HDR" "$AGENT_RPC_IDL"
        x86_64-w64-mingw32-widl -m32 -h -s --prefix-server=nvdaController_ \
                -S "$AGENT_RPC_S32" -H "$AGENT_RPC_HDR" "$AGENT_RPC_IDL"
        echo "Regenerated $AGENT_RPC_HDR, $AGENT_RPC_S64, $AGENT_RPC_S32"
}

case "$cmd" in
        build)
                build_agent
                ;;
        widl)
                regen_widl
                ;;
        install)
                if [[ ! -s "$SOCK_BIN" || ( ! -s "$AGENT_BIN" && ! -s "$AGENT32_BIN" ) ]]; then
                        build_agent
                fi
                check_python
                rm -rf "$EXT_DIR"
                mkdir -p "$(dirname "$EXT_DIR")"
                cp -r "$EXT_SRC" "$EXT_DIR"
                chmod +x "$EXT_DIR/wine-a11y-sock" "$EXT_DIR/wine-a11y-bridge.exe" \
                        "$EXT_DIR/wine-a11y-bridge32.exe" 2>/dev/null || true
                echo "Installed Orca extension to $EXT_DIR"
                if command -v orca >/dev/null 2>&1; then
                        echo "Approving extension (Orca 51+):"
                        orca --approve-extension wine_bridge || true
                        echo "Restart Orca to load the extension."
                else
                        echo "Orca not found in PATH. After installing Orca 51+, run:"
                        echo "  orca --approve-extension wine_bridge"
                fi
                ;;
        test)
                check_python
                if command -v wine >/dev/null 2>&1 && command -v xvfb-run >/dev/null 2>&1; then
                        python3 tests/test_bridge_e2e.py
                else
                        echo "Skipping Wine end-to-end tests (wine and/or xvfb-run not found)."
                fi
                ;;
        package)
                build_agent
                check_python
                rm -f "$EXT_PKG"
                (cd extension && zip -r "../$EXT_PKG" wine_bridge -x "*/__pycache__/*" "*.pyc")
                echo "Packaged $EXT_PKG — unzip into ~/.local/share/orca/extensions/"
                ;;
        clean)
                clean_build
                ;;
        *)
                echo "Usage: $0 {build|widl|install|test|package|clean}" >&2
                exit 1
                ;;
esac
