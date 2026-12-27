#!/usr/bin/env bash
# Build a single-file Emberleaf executable with PyInstaller.
#
#   ./scripts/build.sh
#
# Produces dist/emberleaf. Uses ./.venv if present, otherwise the active python3.
# With EMBERLEAF_BUNDLE=onedir it produces the dist/emberleaf-bundle/ directory instead,
# which is what scripts/build_deb.sh packages.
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
# binary that cannot start on X11 is not much of a binary. Fetch the package (no root
# needed - apt-get download unpacks nothing) and bundle the one library out of it. This
# happens whether or not the build host has the library: what matters is the machine the
# binary is carried to, not this one. The build carries on regardless if it is not
# possible.
VENDOR="$ROOT/build/vendor"
if [[ -f "$VENDOR/libxcb-cursor.so.0" ]]; then
    echo "==> using the vendored libxcb-cursor.so.0"
else
    echo "==> fetching libxcb-cursor to bundle"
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
        echo "!! could not fetch libxcb-cursor0; the binary will only start on X11"
        echo "   where it is already installed: sudo apt install libxcb-cursor0"
    fi
    rm -rf "$SCRATCH"
fi

echo "==> generating icons from resources/icon.svg"
"$PY" scripts/gen_icons.py

BUNDLE_MODE="onefile"
if [[ "${EMBERLEAF_BUNDLE:-}" == "onedir" ]]; then
    BUNDLE_MODE="onedir"
fi
echo "==> writing build metadata ($BUNDLE_MODE)"
PYTHONPATH="$ROOT/src" "$PY" -m emberleaf.updater \
    --write-build-info "$ROOT/build/build_info.json" \
    --repo "$ROOT" \
    --bundle-mode "$BUNDLE_MODE"

DISTPATH="${EMBERLEAF_DISTPATH:-$ROOT/dist}"
echo "==> building with PyInstaller"
"$PY" -m PyInstaller packaging/emberleaf.spec \
    --noconfirm --clean --log-level WARN --distpath "$DISTPATH"

if [[ "$BUNDLE_MODE" == "onedir" ]]; then
    BINARY="$DISTPATH/emberleaf-bundle/emberleaf"
    SIZE_OF="$DISTPATH/emberleaf-bundle"
else
    BINARY="$DISTPATH/emberleaf"
    SIZE_OF="$BINARY"
fi
if [[ ! -x "$BINARY" ]]; then
    echo "build failed: $BINARY not found" >&2
    exit 1
fi
echo "==> built $BINARY ($(du -sh "$SIZE_OF" | cut -f1))"
if [[ "$BUNDLE_MODE" != "onedir" && "$DISTPATH" == "$ROOT/dist" ]]; then
    echo "    install it with: ./scripts/install.sh"
fi
