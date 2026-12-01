#!/bin/sh
set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
if [ "${DATA_HOME#/}" = "$DATA_HOME" ]; then
    echo "XDG_DATA_HOME must be an absolute path." >&2
    exit 1
fi
APPLICATIONS="$DATA_HOME/applications"
ICONS="$DATA_HOME/icons/hicolor/scalable/apps"
LAUNCHER="${EXECUTABLE:-}"

if [ -z "$LAUNCHER" ] && [ -x "$ROOT/.venv/bin/linux-media-toolkit" ]; then
    LAUNCHER="$ROOT/.venv/bin/linux-media-toolkit"
fi
if [ -z "$LAUNCHER" ] && command -v linux-media-toolkit >/dev/null 2>&1; then
    LAUNCHER="$(command -v linux-media-toolkit)"
fi
if [ -z "$LAUNCHER" ] || [ ! -x "$LAUNCHER" ]; then
    echo "Install the application first or set EXECUTABLE to its launcher path." >&2
    exit 1
fi

mkdir -p "$APPLICATIONS" "$ICONS"
DESKTOP="$APPLICATIONS/linux-media-toolkit.desktop"
install -m 0644 "$ROOT/packaging/linux-media-toolkit.desktop" "$DESKTOP"
install -m 0644 "$ROOT/app/resources/linux-media-toolkit.svg" "$ICONS/linux-media-toolkit.svg"
python3 - "$DESKTOP" "$LAUNCHER" <<'PY'
from pathlib import Path
import sys

desktop, executable = Path(sys.argv[1]), Path(sys.argv[2]).resolve(strict=True)
if not executable.is_file():
    raise SystemExit(f"Launcher is not a file: {executable}")
quoted = '"' + str(executable).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`") + '"'
lines = desktop.read_text(encoding="utf-8").splitlines()
desktop.write_text(
    "\n".join(f"Exec={quoted}" if line.startswith("Exec=") else line for line in lines) + "\n",
    encoding="utf-8",
)
PY
if command -v update-desktop-database >/dev/null 2>&1; then
    if ! update-desktop-database "$APPLICATIONS"; then
        echo "Warning: the desktop database could not be refreshed." >&2
    fi
fi
echo "Installed the desktop launcher for the current user."
