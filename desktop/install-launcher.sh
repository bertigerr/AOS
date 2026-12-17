#!/bin/sh
set -eu
cd "$(dirname "$0")"
app="$PWD/src-tauri/target/debug/esquadra"
python="$PWD/../.venv/bin/python"
if [ ! -x "$app" ] || [ ! -x "$python" ]; then
  echo 'Build the desktop and sync the Python environment first.' >&2
  exit 1
fi
dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$dir"
cat > "$dir/esquadra.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Esquadra
Exec=env "ESQUADRA_PYTHON=$python" "ESQUADRA_AUTOSTART_SERVICE=1" "$app"
Icon=$PWD/src-tauri/icons/icon.png
Terminal=false
Categories=Utility;
EOF
