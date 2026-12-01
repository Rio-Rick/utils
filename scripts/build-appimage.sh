#!/bin/sh
set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
APPIMAGETOOL="${APPIMAGETOOL:-appimagetool}"
OUTPUT="${OUTPUT:-$ROOT/build/LinuxMediaUtilityToolkit-$(uname -m).AppImage}"

if [ ! -x "$PYTHON" ]; then
    echo "Python environment not found at $PYTHON; create .venv and install the packaging extra." >&2
    exit 1
fi
if ! command -v "$APPIMAGETOOL" >/dev/null 2>&1; then
    echo "appimagetool is required to create an AppImage (AppImageKit)." >&2
    exit 1
fi
"$PYTHON" -m PyInstaller --version >/dev/null 2>&1 || {
    echo "PyInstaller is missing; install with: $PYTHON -m pip install -e '.[packaging]'" >&2
    exit 1
}

mkdir -p "$(dirname -- "$OUTPUT")"
WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/lmt-appimage.XXXXXX")"
trap 'rm -rf "$WORKDIR"' EXIT HUP INT TERM
APPDIR="$WORKDIR/AppDir"
mkdir -p "$APPDIR/usr/lib/linux-media-toolkit" "$APPDIR/usr/share/icons/hicolor/scalable/apps"

"$PYTHON" -m PyInstaller \
    --noconfirm \
    --clean \
    --distpath "$WORKDIR/dist" \
    --workpath "$WORKDIR/work" \
    "$ROOT/packaging/appimage/linux-media-toolkit.spec"
cp -a "$WORKDIR/dist/linux-media-toolkit/." "$APPDIR/usr/lib/linux-media-toolkit/"
install -m 0755 "$ROOT/packaging/appimage/AppRun" "$APPDIR/AppRun"
install -m 0644 "$ROOT/packaging/appimage/linux-media-toolkit.desktop" "$APPDIR/linux-media-toolkit.desktop"
install -m 0644 "$ROOT/app/resources/linux-media-toolkit.svg" "$APPDIR/linux-media-toolkit.svg"
install -m 0644 "$ROOT/app/resources/linux-media-toolkit.svg" "$APPDIR/usr/share/icons/hicolor/scalable/apps/linux-media-toolkit.svg"
"$APPIMAGETOOL" "$APPDIR" "$OUTPUT"
echo "Created $OUTPUT"
