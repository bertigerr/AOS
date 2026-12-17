# Esquadra desktop (Tauri 2)

Linux / WSLg, configured Entity home, Node 22+, stable Rust and the [Tauri Linux prerequisites](https://v2.tauri.app/start/prerequisites/#linux) including WebKitGTK 4.1. The desktop is separate from the Python wheel. From the repository root:

```sh
uv sync --frozen
cd desktop
npm ci
npm run tauri build -- --debug --no-bundle
ESQUADRA_PYTHON="$PWD/../.venv/bin/python" ./src-tauri/target/debug/esquadra
```

To add a menu entry after building, run `sh install-launcher.sh` from this directory. Keep the checkout and virtual environment in place. Remove the `esquadra.desktop` entry from the user applications directory to uninstall the shortcut.

The app starts `entity_adapters.desktop` over private pipes. It uses `AGENTOS_HOME` or `~/.agentos`. If the background `entity up` (or `entity telegram`) service is already running, Desktop attaches to it automatically — sharing live history, real-time Telegram sync and epoch controls. Set `ESQUADRA_AUTOSTART_SERVICE=1` (enabled by `install-launcher.sh`) to automatically start the detached `entity up` service if no runtime is active, so both Desktop and Telegram stay available even after closing the window. Otherwise Desktop opens the home in local single-owner mode. Stop any conflicting interactive terminal chat first. A menu launch inherits the desktop environment, not shell-only API keys. No local chat server or browser is required.

Standard builds use Cyberpunk only. The theme picker and the unfinished `iris-light` and `iris-dark` themes remain available in private preview mode. Standard builds leave the saved preview preference unchanged.

Private previews can change the displayed theme family name with `VITE_THEME_FAMILY=example npm run build -- --mode private`. This only changes labels, not stored preferences. Do not distribute private previews.

The studio is a configurable pilot cockpit with translucent floating holographic HUD panels and three camera sectors: `01 NAV` (left wing), `02 CHAT` (center Entity dialogue) and `03 OPS` (right wing). The window opens maximized by default and uses lightweight GPU-composited transitions without software backdrop blurs for smooth WSLg rendering.

HUD panels are modular plugins registered in `desktop/src/plugins/registry.tsx` (Clock, Memory & Search, Pilot Note, Workbenches, LLM & Kernel, Host Resources & UI FPS, Quick Launcher for allowlisted Browser/Terminal, Kernel Workers, Tasks & Task Cards, Channels & Telegram). Drag any panel by its grip handle to reorder or move between wings, toggle its size (`S / M / L`), swap wings (`⇄`), remove it, or open `+ Панель` to add plugins from the catalog. Every desktop run records non-sensitive operational metrics (`bridge_start`, `ipc` timings, UI `session_start` boot latency, periodic `perf` FPS/IPC bursts, `camera_pan`, `action`) to `logs/desktop-telemetry.jsonl` (`0600`, no message bodies or secrets).

Move the pointer near the left or right edge to pan the camera smoothly, click a peeking panel or compass button, or use `Alt+Left`/`Alt+Right` and `Ctrl+1`/`2`/`3`. Lock edge panning or enable `Mirror to TG` (which forwards Desktop turns to the authorized Telegram owner after secret scrubbing) from the chat header or plugin catalog. `Work`, `Personal` and `Focus` adjust layout emphasis on the same conversation. `Ctrl+K` opens the command palette. Only appearance settings in Administration apply; other admin fields remain local drafts. Do not enter credentials there.
