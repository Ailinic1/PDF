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
