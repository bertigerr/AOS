#!/bin/sh
# Build native Windows Tauri 2 binary (esquadra.exe, WebView2 + DirectX GPU)
# from Linux/WSL2 targeting x86_64-pc-windows-msvc using LLVM + xwin SDK.
# Optionally pass --install [WIN_DIR] to copy esquadra.exe and generate a local
# esquadra-bridge.json sidecar pointing back to this WSL2 checkout and Entity home.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
SDK="${XWIN_SDK_DIR:-$HOME/.local/opt/xwin-sdk}"
LLVM_BIN="${LLVM_CROSS_BIN:-$HOME/.local/opt/llvm19/bin}"

if [ -d "$HOME/.cargo/bin" ]; then
  PATH="$HOME/.cargo/bin:$PATH"
fi
if [ -d "$LLVM_BIN" ]; then
  PATH="$LLVM_BIN:$PATH"
fi
export PATH

for tool in cargo npm lld-link clang-cl llvm-lib llvm-rc; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "Missing required tool: $tool" >&2
    exit 1
  fi
done

if [ ! -d "$SDK/crt/lib/x86_64" ] || [ ! -d "$SDK/sdk/lib/um/x86_64" ]; then
  echo "Missing Windows CRT/SDK at $SDK (set XWIN_SDK_DIR or run xwin splat)." >&2
  exit 1
fi

echo "[1/2] Building frontend bundle..."
(cd "$SCRIPT_DIR" && npm run build)

echo "[2/2] Building native Windows x86_64-pc-windows-msvc release binary..."
export CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER="lld-link"
export CC_x86_64_pc_windows_msvc="clang-cl"
export CXX_x86_64_pc_windows_msvc="clang-cl"
export AR_x86_64_pc_windows_msvc="llvm-lib"
export RC_x86_64_pc_windows_msvc="llvm-rc"
export CFLAGS_x86_64_pc_windows_msvc="-Wno-unused-command-line-argument -fuse-ld=lld-link /imsvc$SDK/crt/include /imsvc$SDK/sdk/include/ucrt /imsvc$SDK/sdk/include/um /imsvc$SDK/sdk/include/shared"
export CXXFLAGS_x86_64_pc_windows_msvc="$CFLAGS_x86_64_pc_windows_msvc"
export RUSTFLAGS="-Lnative=$SDK/crt/lib/x86_64 -Lnative=$SDK/sdk/lib/um/x86_64 -Lnative=$SDK/sdk/lib/ucrt/x86_64"

(cd "$SCRIPT_DIR/src-tauri" && cargo build --release --target x86_64-pc-windows-msvc)

EXE="$SCRIPT_DIR/src-tauri/target/x86_64-pc-windows-msvc/release/esquadra.exe"
ls -lh "$EXE"

if [ "${1:-}" = "--install" ]; then
  if [ -n "${2:-}" ]; then
    WIN_DIR="$2"
  else
    WIN_LOCAL=$(/mnt/c/Windows/System32/cmd.exe /C "echo %LOCALAPPDATA%" 2>/dev/null | tr -d '\r')
    WIN_DIR=$(wslpath -u "$WIN_LOCAL")/Esquadra
  fi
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
            "autostart_service": True,
        },
        indent=2,
    ) + "\n",
    encoding="utf-8",
)
PY
  echo "Installed native Windows Esquadra to: $WIN_DIR/esquadra.exe"
fi
