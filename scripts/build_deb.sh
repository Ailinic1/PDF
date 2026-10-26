#!/usr/bin/env bash
# Build a Debian package for Linux Mint (and Ubuntu, which Mint is built on).
#
#   ./scripts/build_deb.sh
#
# Produces dist/emberleaf_<version>_amd64.deb. Double-click it to install with the
# package installer, or:   sudo apt install ./dist/emberleaf_<version>_amd64.deb
#
# The package puts the application in /opt/emberleaf with a command in /usr/bin, a menu
# entry and icons under /usr/share, and registers it for application/pdf. It ships the
# one-directory PyInstaller bundle rather than the single-file binary: nothing has to
# be unpacked on each launch, so it starts faster - which matters for the second and
# later launches that only hand a file to the window already open.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -x ".venv/bin/python" ]]; then
    PY=".venv/bin/python"
else
    PY="$(command -v python3)"
fi

VERSION="$(PYTHONPATH=src "$PY" -c 'from emberleaf import APP_VERSION; print(APP_VERSION)')"
ARCH="$(dpkg --print-architecture)"
PACKAGE="emberleaf_${VERSION}_${ARCH}"
STAGE="$ROOT/build/deb/$PACKAGE"
OUTPUT="$ROOT/dist/$PACKAGE.deb"

EMBERLEAF_BUNDLE=onedir "$ROOT/scripts/build.sh"
BUNDLE="$ROOT/dist/emberleaf-bundle"

echo "==> staging the package in $STAGE"
rm -rf "$STAGE"
mkdir -p "$STAGE/DEBIAN" "$STAGE/opt" "$STAGE/usr/bin" \
         "$STAGE/usr/share/applications" "$STAGE/usr/share/doc/emberleaf"
cp -a "$BUNDLE" "$STAGE/opt/emberleaf"
ln -s /opt/emberleaf/emberleaf "$STAGE/usr/bin/emberleaf"

install -m 644 packaging/emberleaf.desktop "$STAGE/usr/share/applications/emberleaf.desktop"
for size in 16 32 48 64 128 256 512; do
    src="resources/icons/${size}.png"
    [[ -f "$src" ]] || continue
    install -D -m 644 "$src" "$STAGE/usr/share/icons/hicolor/${size}x${size}/apps/emberleaf.png"
done
install -D -m 644 resources/icon.svg "$STAGE/usr/share/icons/hicolor/scalable/apps/emberleaf.svg"

cat > "$STAGE/usr/share/doc/emberleaf/copyright" <<EOF
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: Emberleaf
Source: https://github.com/Ailinic1/PDF

Files: *
Copyright: Emberleaf contributors
License: MIT
EOF
gzip -9n -c README.md > "$STAGE/usr/share/doc/emberleaf/README.md.gz"

# Directories 755, files 644, executables and shared objects keep their exec bit.
find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f ! -perm -u+x -exec chmod 644 {} +
find "$STAGE" -type f -perm -u+x -exec chmod 755 {} +

# The bundle carries its own Qt, Python and MuPDF; what it takes from the system is
# glibc (no older than the one it was built against) and the graphics/font stack
# every desktop install already has. The recommended fonts are the metric-compatible
# twins of Arial, Times New Roman, Calibri and Cambria: with them installed, a word
# typed into a paragraph of an Office document is set in a face of the same widths.
GLIBC="$(ldd --version | head -1 | grep -oE '[0-9]+\.[0-9]+$')"
INSTALLED_KB="$(du -sk --exclude=DEBIAN "$STAGE" | cut -f1)"

cat > "$STAGE/DEBIAN/control" <<EOF
Package: emberleaf
Version: $VERSION
Section: graphics
Priority: optional
Architecture: $ARCH
Installed-Size: $INSTALLED_KB
Depends: libc6 (>= $GLIBC), libx11-6, libgl1, libegl1, libfontconfig1, libxkbcommon0, libxkbcommon-x11-0, libdbus-1-3
Recommends: fontconfig, fonts-liberation, fonts-crosextra-carlito, fonts-crosextra-caladea
Maintainer: Emberleaf contributors <emberleaf@users.noreply.github.com>
Homepage: https://github.com/Ailinic1/PDF
Description: fast, gray-toned PDF reader and annotation editor
 Emberleaf is a lightweight PDF viewer and editor for the Linux desktop. Open
 several documents as tabs in one window, find text with Ctrl+F, highlight,
 add text boxes and edit the PDF's own text. Annotations are saved as real
 PDF annotations that any other viewer can read.
EOF

echo "==> building $OUTPUT"
mkdir -p "$ROOT/dist"
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$OUTPUT" >/dev/null
echo "==> built $OUTPUT ($(du -h "$OUTPUT" | cut -f1))"
echo "    install it with:  sudo apt install $OUTPUT"
echo "    (or double-click it in the file manager)"

# A copy installed by scripts/install.sh lives in ~/.local, which comes first on the
# PATH and in the menu, and would keep running instead of the package.
if [[ -e "$HOME/.local/bin/emberleaf" || -e "$HOME/.local/share/applications/emberleaf.desktop" ]]; then
    echo
    echo "!! an earlier per-user install exists in ~/.local and would shadow the package."
    echo "   remove it first with:  ./scripts/uninstall.sh"
fi
