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

The app starts `entity_adapters.desktop` over private pipes. It uses `AGENTOS_HOME` or `~/.agentos` and needs exclusive ownership. Stop any running service or terminal session first. A menu launch inherits the desktop environment, not shell-only API keys. No local chat server or browser is required.

Standard builds use Cyberpunk only. The theme picker and the unfinished `iris-light` and `iris-dark` themes remain available in private preview mode. Standard builds leave the saved preview preference unchanged.

Private previews can change the displayed theme family name with `VITE_THEME_FAMILY=example npm run build -- --mode private`. This only changes labels, not stored preferences. Do not distribute private previews.

Work, Personal and Focus are layouts of the same conversation. Work navigates recent CLI messages. Personal saves a local note in WebKit storage, separate from chat. Tasks are session-only. Ctrl+K switches layouts or opens Administration. Only appearance settings apply; other admin fields are local drafts, not provider configuration. Do not enter credentials there.
