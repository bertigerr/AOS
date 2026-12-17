# Esquadra desktop (Tauri 2)

Native Windows (WebView2 + DirectX GPU) and Linux/WSLg desktop cockpit for Entity. Requires a configured Entity home, Node 22+, and stable Rust. The desktop is separate from the Python wheel.

## Native Windows build (recommended on WSL2 hosts for 60–165 FPS GPU rendering)

WSLg software RDP caps animated Linux WebKitGTK around 1–28 FPS. Building the native Windows `esquadra.exe` gives WebView2 DirectX GPU acceleration while keeping Entity, SQLite, Telegram, and Userland stores inside WSL2 over a shell-free `wsl.exe --exec` stdio pipe:

```sh
cd desktop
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

The app opens two narrow, independent stdio JSON-lines pipes (no network listener):
- **`entity_adapters.desktop`**: chat history, message turns, epoch rotation, non-billable TCP LLM reachability probe, host CPU/RAM/Disk telemetry, and automatic `logs/desktop-telemetry.jsonl` (`0600`, no message bodies or secrets).
- **`entity_adapters.workspace_bridge`**: non-blocking Userland `TASKS` (Solo + shared-repo `aos/tasks` co-working) and `PILOT LOG` (`~/.agentos/pilot-log/`) so task and journal operations never block on LLM turns.

If the background `entity up` (or `entity telegram`) service is already running, Desktop attaches to it automatically — sharing live history, real-time Telegram sync, and opt-in `Mirror to TG` (with secret scrubbing). With `ESQUADRA_AUTOSTART_SERVICE=1` (enabled by default in both launchers), Desktop starts detached `entity up` in the background if no runtime is active; closing the window leaves Entity and Telegram running.

## Cockpit HUD & Controls

- **Dark Liquid Glass Spatial HUD**: built with verbatim WebGL2 [Liquid Glass UI](https://liquidglass.onemorethink.dev/) (MIT, React 19 + Tailwind CSS v4) following the *"glass on controls, plain translucent panels"* layout model over a deep luminous aurora backdrop — real refractive lenses on `GlassTabs`, `GlassButton`, `GlassButtonGroup` (top bar + floating bottom dock), `GlassActionButton` (gooey droplet `Rotate Epoch`), `GlassCard`, `GlassDialog`, and `GlassToaster`, with clean spatial SVG gauges (`CPU`, `Memory`, `Storage`, `FPS`, `Epoch`, `Context`, `KV Hit`).
- **English-First UI**: all navigation, labels, dialogs, and controls default to concise English while keeping user chat, tasks, and Pilot Log fully multilingual.
- **Unified Workspace Tabs**: `Chat`, `Tasks`, and `Pilot Log` (`Alt+1/2/3`), plus hover quick-actions (`Log`, `Task`) on messages.
- **Edit HUD (`Ctrl+E`)**: all layout controls (drag grips, `S/M/L` sizing, wing swap, remove, `+ Add` widget catalog) stay hidden in operational mode and appear only while `Edit HUD` is active.
- **Continuous Spring Camera**: critically damped flat spring pan (`translate3d` + `scale`/`opacity`, no `rotateY` for crisp WebGL2 refraction) with a 56% center deadzone and smooth proportional glide toward outer edges; click a wing/reticle or press `Ctrl+1/2/3` / `Alt+←/→` to focus smoothly, or toggle `Lock` in the top reticle.
- **Command Palette**: `Ctrl+K` opens the Liquid Glass command palette.
