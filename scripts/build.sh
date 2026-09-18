#!/usr/bin/env bash
# Build a single-file Emberleaf executable with PyInstaller.
#
#   ./scripts/build.sh
#
# Produces dist/emberleaf. Uses ./.venv if present, otherwise the active python3.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -x ".venv/bin/python" ]]; then
    PY=".venv/bin/python"
else
    PY="$(command -v python3)"
fi
echo "==> python: $PY"

if ! "$PY" -c "import PyInstaller" >/dev/null 2>&1; then
    echo "==> installing build dependencies"
    "$PY" -m pip install -r requirements-dev.txt
fi

# Qt 6.5+ will not load its X11 platform plugin without libxcb-cursor.so.0, and a
# binary that cannot start on X11 is not much of a binary. If the system does not have
# it, fetch the package (no root needed - apt-get download unpacks nothing) and bundle
# the one library out of it. The build carries on regardless if that is not possible.
VENDOR="$ROOT/build/vendor"
if ldconfig -p 2>/dev/null | grep -q 'libxcb-cursor\.so\.0'; then
    echo "==> libxcb-cursor is installed system-wide; nothing to vendor"
elif [[ -f "$VENDOR/libxcb-cursor.so.0" ]]; then
    echo "==> using the vendored libxcb-cursor.so.0"
else
    echo "==> libxcb-cursor is missing; fetching it to bundle"
    mkdir -p "$VENDOR"
    SCRATCH="$(mktemp -d)"
    if (cd "$SCRATCH" && apt-get download libxcb-cursor0 >/dev/null 2>&1) \
        && dpkg-deb -x "$SCRATCH"/libxcb-cursor0_*.deb "$SCRATCH/root" 2>/dev/null; then
        FOUND="$(find "$SCRATCH/root" -name 'libxcb-cursor.so.0*' -type f | head -1)"
        if [[ -n "$FOUND" ]]; then
            install -m 644 "$FOUND" "$VENDOR/libxcb-cursor.so.0"
            echo "    bundling $(basename "$FOUND") as libxcb-cursor.so.0"
        fi
    else
        echo "!! could not fetch libxcb-cursor0; the build will need"
        echo "   'sudo apt install libxcb-cursor0' to run on X11"
    fi
    rm -rf "$SCRATCH"
fi

echo "==> generating icons from resources/icon.svg"
"$PY" scripts/gen_icons.py

echo "==> building with PyInstaller"
"$PY" -m PyInstaller packaging/emberleaf.spec --noconfirm --clean --log-level WARN

BINARY="$ROOT/dist/emberleaf"
if [[ ! -x "$BINARY" ]]; then
    echo "build failed: $BINARY not found" >&2
    exit 1
fi
echo "==> built $BINARY ($(du -h "$BINARY" | cut -f1))"
echo "    install it with: ./scripts/install.sh"
