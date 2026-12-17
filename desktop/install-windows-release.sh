#!/bin/sh
# Install a downloaded esquadra.exe into Windows %LOCALAPPDATA%\Esquadra from WSL2.
# Run it from the cloned AOS checkout after `uv sync --frozen`:
#   sh install-windows-release.sh [path/to/esquadra.exe]
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    REPO_ROOT=$SCRIPT_DIR
elif [ -x "$SCRIPT_DIR/../.venv/bin/python" ]; then
    REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
else
    echo "Run this script inside the cloned AOS checkout (or its desktop/ folder) after 'uv sync --frozen'." >&2
    exit 1
fi

EXE=${1:-}
if [ -z "$EXE" ]; then
    if [ -f "$REPO_ROOT/esquadra.exe" ]; then
        EXE="$REPO_ROOT/esquadra.exe"
    elif [ -f "$SCRIPT_DIR/esquadra.exe" ]; then
        EXE="$SCRIPT_DIR/esquadra.exe"
    fi
fi

if [ -z "$EXE" ] || [ ! -f "$EXE" ]; then
    echo "esquadra.exe not found. Download it from the release page into the repository root," >&2
    echo "or pass its path as the first argument." >&2
    exit 1
fi

if [ ! -x "$REPO_ROOT/.venv/bin/python" ]; then
    echo "Missing $REPO_ROOT/.venv/bin/python; run 'uv sync --frozen' in $REPO_ROOT first." >&2
    exit 1
fi

if [ ! -e /mnt/c/Windows/System32/cmd.exe ]; then
    echo "This installer targets Windows 11 + WSL2: /mnt/c/Windows/System32/cmd.exe is not reachable." >&2
    echo "On a Linux desktop build the client from source instead: cd desktop && npm ci && npm run tauri build -- --debug --no-bundle" >&2
    exit 1
fi

WIN_LOCAL=$(/mnt/c/Windows/System32/cmd.exe /C "echo %LOCALAPPDATA%" 2>/dev/null | tr -d '\r')
if [ -z "$WIN_LOCAL" ]; then
    echo "Could not read %LOCALAPPDATA% from Windows." >&2
    exit 1
fi

WIN_DIR="$(wslpath -u "$WIN_LOCAL")/Esquadra"
DISTRO="${ESQUADRA_WSL_DISTRO:-${WSL_DISTRO_NAME:-Ubuntu}}"
PY_BIN="${ESQUADRA_PYTHON:-$REPO_ROOT/.venv/bin/python}"
HOME_DIR="${AGENTOS_HOME:-$HOME/.agentos}"

mkdir -p "$WIN_DIR"
cp "$EXE" "$WIN_DIR/esquadra.exe"

python3 - "$WIN_DIR/esquadra-bridge.json" "$DISTRO" "$PY_BIN" "$HOME_DIR" <<'PY'
import json, sys
from pathlib import Path

out, distro, py_bin, home_dir = sys.argv[1:5]
Path(out).write_text(
    json.dumps(
        {
            "wsl_distro": distro,
            "wsl_python": py_bin,
            "agentos_home": home_dir,
            # The desktop keeps a local runtime so provider setup can be reopened at any time.
            "autostart_service": False,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

echo "Installed Esquadra to: $WIN_DIR/esquadra.exe"
echo "Bridge config:         $WIN_DIR/esquadra-bridge.json"
echo "Launch it from Windows and finish the setup wizard (ChatGPT plan or API key)."
