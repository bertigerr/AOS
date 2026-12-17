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

The app starts `entity_adapters.desktop` over private pipes and a second non-blocking `entity_adapters.workspace_bridge` pipe for `TASKS` (Solo + shared-repo `aos/tasks` co-working) and personal `PILOT LOG` (`~/.agentos/pilot-log/`). It uses `AGENTOS_HOME` or `~/.agentos`. If the background `entity up` (or `entity telegram`) service is already running, Desktop attaches to it automatically — sharing live history, real-time Telegram sync and epoch controls. Set `ESQUADRA_AUTOSTART_SERVICE=1` (enabled by `install-launcher.sh`) to automatically start the detached `entity up` service if no runtime is active, so both Desktop and Telegram stay available even after closing the window. Otherwise Desktop opens the home in local single-owner mode. Stop any conflicting interactive terminal chat first. A menu launch inherits the desktop environment, not shell-only API keys. No local chat server or browser is required.

Standard builds use Cyberpunk only. The theme picker and the unfinished `iris-light` and `iris-dark` themes remain available in private preview mode. Standard builds leave the saved preview preference unchanged.

Private previews can change the displayed theme family name with `VITE_THEME_FAMILY=example npm run build -- --mode private`. This only changes labels, not stored preferences. Do not distribute private previews.

The studio is a single panoramic floating HUD with three camera sectors: `01 NAV` (local clock, live history search with jump-to-message, local scratchpad note, mounted workbench names), `02 CHAT` (Entity dialogue with channel/time tags and live kernel status pills) and `03 OPS` (real kernel epoch/context/KV-hit telemetry, epoch rotation, `proc_table` workers, kernel task cards and local persistent tasks). Move the pointer near the left or right edge to pan the camera smoothly, click a peeking panel or compass button, or use `Alt+Left`/`Alt+Right` and `Ctrl+1`/`2`/`3`. Lock edge panning, toggle individual widgets or enable `Mirror to TG` (which forwards Desktop turns to the authorized Telegram owner after secret scrubbing) from the chat header or `HUD` menu. `Work`, `Personal` and `Focus` adjust layout emphasis on the same conversation. `Ctrl+K` opens the command palette. Only appearance settings in Administration apply; other admin fields remain local drafts. Do not enter credentials there.
