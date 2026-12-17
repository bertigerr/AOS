# Esquadra Desktop (Tauri 2)

Minimalist native Windows (WebView2 + DirectX GPU) and Linux/WSLg desktop client for the 1 Pilot <-> 1 Entity workflow on `dev.mark2`. Requires a configured Entity home, Node 22+, and stable Rust. The desktop is separate from the Python wheel.

## Native Windows build (recommended on WSL2 hosts)

Building the native Windows `esquadra.exe` gives WebView2 DirectX GPU acceleration while keeping Entity, SQLite, and Telegram inside WSL2 over a shell-free `wsl.exe --exec` stdio pipe.

One-time cross-compilation setup inside WSL2 (requires `cargo`, `npm`, and LLVM `clang-cl` / `lld-link` / `llvm-lib` / `llvm-rc`):

```sh
if ! command -v xwin >/dev/null 2>&1; then
  mkdir -p ~/.local/bin
  curl -fsSL https://github.com/Jake-Shadle/xwin/releases/download/0.10.0/xwin-0.10.0-x86_64-unknown-linux-musl.tar.gz \
    | tar -xz -C ~/.local/bin --strip-components=1 xwin-0.10.0-x86_64-unknown-linux-musl/xwin
fi
~/.local/bin/xwin --accept-license --temp --arch x86_64 splat --output ~/.local/opt/xwin-sdk
rustup target add x86_64-pc-windows-msvc
```

Build the frontend and native Windows executable, and install `esquadra.exe` + its bridge config into `%LOCALAPPDATA%\Esquadra\`:

```sh
cd desktop
npm ci
sh build-windows.sh --install
```

The installer copies `esquadra.exe` to `%LOCALAPPDATA%\Esquadra\` and writes a local `esquadra-bridge.json` sidecar (never exposed to the webview) specifying `wsl_distro`, `wsl_python`, `agentos_home`, and `autostart_service`. All fields can also be overridden via `ESQUADRA_WSL_DISTRO`, `ESQUADRA_WSL_PYTHON`, `ESQUADRA_AGENTOS_HOME`, and `ESQUADRA_AUTOSTART_SERVICE`.

## Linux build

Requires the [Tauri Linux prerequisites](https://v2.tauri.app/start/prerequisites/#linux) including WebKitGTK 4.1. From the repository root:

```sh
uv sync --frozen
cd desktop
npm ci
npm run tauri build -- --debug --no-bundle
ESQUADRA_PYTHON="$PWD/../.venv/bin/python" ./src-tauri/target/debug/esquadra
```

To add a Linux menu entry after building, run `sh install-launcher.sh` from this directory.

## Runtime & Architecture

The Tauri shell opens a single narrow stdio JSON-lines pipe (`entity_adapters.desktop`, no network listener) exposing four IPC commands:
- `history`: fetch recent Desktop + Telegram conversation history and live Entity telemetry.
- `send_message`: run a turn with optional Telegram mirroring (`mirror: true/false`, secret-scrubbed).
- `rotate_epoch`: trigger a clean epoch rotation and return the updated snapshot.
- `probe_llm`: run a non-billable TCP reachability probe against the configured LLM endpoint.

If the background `entity up` (or `entity telegram`) service is already running, Desktop attaches to it automatically (`Service` badge) — sharing live history, real-time Telegram sync, and opt-in `TG Mirror`. With `ESQUADRA_AUTOSTART_SERVICE=1` (enabled by default in both launchers), Desktop starts detached `entity up` in the background if no runtime is active; closing the window leaves Entity and Telegram running.

## Minimal Pilot Layout (`dev.mark2`)

Built in the dark Liquid Glass style (React 19 + Tailwind CSS v4, Liquid Glass controls on buttons over calm translucent panels) with no idle `requestAnimationFrame` loops, spatial camera, HUD editor, or secondary workspace pipes:

- **Compact Header**: `Esquadra / <Entity>`, connection badge (`Service` / `Local`), live summary (`EP #N · Context X% · KV Y%`), and refresh button.
- **Primary Chat Pane**: chronological `You` / `<Entity>` feed with timestamps and `TG` badges for Telegram messages, clear error banner, response indicator, and multi-line composer (`Enter` to send, `Shift+Enter` for a new line).
- **Fixed Right Status Sidebar** (`296px`, collapses into a toggleable drawer below `860px`):
  1. **Core & Epoch**: active `provider / model`, LLM reachability (`Probe`), visual `Epoch / Context / KV Hit` gauge with `soft_rotate_due` / `hard_oom` warnings, and `Rotate Epoch`.
  2. **Channels**: `Desktop` (`Active`), `Telegram` (`Synced` / `Offline`), and persisted `TG Mirror: On / Off` toggle.
  3. **Mounts**: mounted workbenches list from `telemetry.mounts`.
  4. **Workers**: active background workers (`harness`, `workbench` / `pid`, `state`).
