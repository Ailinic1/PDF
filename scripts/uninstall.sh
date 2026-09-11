#!/usr/bin/env bash
# Remove everything install.sh created. Leaves ~/.config/emberleaf alone unless --purge.
set -euo pipefail

BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_ROOT="${HOME}/.local/share/icons/hicolor"
PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

rm -f "$BIN_DIR/emberleaf" "$APP_DIR/emberleaf.desktop"
for size in 16 32 48 64 128 256 512; do
    rm -f "$ICON_ROOT/${size}x${size}/apps/emberleaf.png"
done
rm -f "$ICON_ROOT/scalable/apps/emberleaf.svg"

command -v update-desktop-database >/dev/null && update-desktop-database "$APP_DIR" || true
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -f -t "$ICON_ROOT" 2>/dev/null || true

if [[ "$PURGE" -eq 1 ]]; then
    rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/emberleaf"
    echo "==> removed saved state in ~/.config/emberleaf"
fi
echo "==> Emberleaf uninstalled"
