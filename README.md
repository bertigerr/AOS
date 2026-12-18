# AgentOS (`entity`) — 1.2.0

[Quick start](#quick-start-2-minutes) · [Architecture](#architecture) · [Desktop App](desktop/README.md) · [UI API](docs/UI_API.md) · [Tools & Skills](toolbox/TOOLS.md) · [Operations](docs/OPERATIONS.md) · [Workers](docs/WORKERS.md) · [Releasing](docs/RELEASING.md)

**A self-contained, zero-dependency local runtime for a long-lived AI assistant (`entity`) — built on SQLite WAL, immutable KV-cache epochs, Linux `bwrap` sandboxing, and mountable workbenches.**

Install once and use immediately via Terminal, native Desktop app, local HTTP+SSE UI API, or Telegram — connected to your **ChatGPT plan** (no API key required) or OpenAI, Anthropic, and Gemini APIs. Conversation history, memory, identity, and credentials stay local (`~/.agentos`), while personal or private company folders attach cleanly as isolated **workbenches**.

### Why AgentOS instead of a browser chat or framework stack?

- **Self-contained kernel, zero runtime dependencies (`dependencies = []`):** Python 3.12+ stdlib-only deterministic kernel (`src/entity/`, strictly isolated from `src/entity_adapters/` and enforced by CI AST checks), SQLite WAL + FTS5 + `flock`, and single-owner crash safety — no Docker, Redis, or vector-DB stack.
- **Prompt-cache-first epochs & local cross-epoch memory:** active prefix (`Zone A/B`) stays frozen byte-for-byte until explicit `/rotate` to preserve provider KV cache. Closed epochs, state, workbench docs, and your personal journal (`PILOT LOG`) are auto-indexed locally in FTS5 (`mem_search`), with automatic egress blocking (`web_search` disabled after private recall until rotation) and cold trace reflection (`entity reflect` → `entity diff approve`).
- **Mountable workbenches & deterministic skills (~0 tokens):** mount personal or private organization directories via `workbench.toml`. Distill recurring routines into local Python skills (`entity skill distill` → `test` → `approve`) that run directly via `skill_run` at ~0 LLM tokens, or delegate longer jobs to Linux `bwrap` workers with out-of-process `.creds/` brokering (`entity-ctl`) and independent verifiers.
- **Terminal, native Desktop, local UI API & Telegram on one local runtime:** chat in the terminal (`entity`), attach the minimalist Tauri 2 [Desktop App](desktop/README.md) (`stdio` pipe — no open ports) or the local `127.0.0.1` HTTP+SSE [UI API](docs/UI_API.md) (`entity up --ui`), or enable the optional [Telegram](docs/OPERATIONS.md#telegram) bridge on the same `entity up` service.

### Architecture

```text
  Terminal (entity) ────┐
  Desktop App (Tauri) ──┼──▶  Adapters (src/entity_adapters/)     ──▶  ChatGPT / Anthropic / OpenAI / Gemini
  HTTP+SSE UI / TG ─────┘        │  CLI, stdio/HTTP+SSE bridge, OAuth,
                                 │  skills, cold reflection, PILOT LOG
                                 ▼
                              Deterministic Kernel (src/entity/, stdlib-only, 0 adapter imports)
                                 ├── SQLite WAL + FTS5 + flock (single-owner crash safety)
                                 ├── Immutable KV-Cache Epochs (Zone A/B frozen until /rotate)
                                 └── Process Manager + bwrap Sandbox + entity-ctl Secret Broker
                                           │
                                           ▼  mounted at runtime via workbench.toml
                              External Workbenches (personal or private org folders, .creds/, skills/)
```

> **Note:** Storage and execution stay local on your machine, while prompts and active context are sent to your chosen AI provider (this is not an offline local-model runtime). Experimental pre-MVP — start with non-sensitive data. Do not run `pip install agentos` or `pip install entity` (unrelated PyPI packages).

## Quick start (2 minutes)

**1. Install once** in a Linux terminal or Ubuntu on Windows via [WSL2](https://learn.microsoft.com/windows/wsl/install) (not PowerShell):

```bash
curl -fsSL https://raw.githubusercontent.com/bertigerr/AOS/main/install.sh | sh
```

The [installer](install.sh) sets up [uv](https://docs.astral.sh/uv/) and Python 3.12 if needed and installs the `entity` CLI for your user. No Git, checkout or `sudo` required.

**2. Open a new terminal** and launch Entity:

```bash
entity
```

**3. Connect a model & personalize Entity:**

- **1 — Continue with ChatGPT (no API key):** open the local link in your browser, confirm **AgentOS**, and press Enter for the default model (or pick a number). Requires OpenSSL 3 and an eligible account; uses your [ChatGPT plan limits](https://chatgpt.com/settings/usage), not your ChatGPT history.
- **2–4 — OpenAI, Anthropic or Gemini API:** press Enter to pick the recommended default model (or choose a number / enter any custom model ID) and paste your API key at the hidden prompt. Keys are saved locally in a `0600` file. Prefer an environment variable? See [manual API setup](#api-key-setup).
- **1-minute onboarding wizard:** choose gender, a name (e.g. `Eva-Lyn`, or leave blank for a suggestion), and an optional 5-question brief. Confirm **Save and greet me** — Entity immediately introduces itself tailored to your goals. Change anytime with `/settings`.

**4. Try your first 3 core workflows right away:**

1. **Continuous memory across epochs:** ask Entity to record decisions in your **`PILOT LOG`** (`entity log list`), rotate epochs with `/rotate`, and search prior epochs and state locally via `entity memory search <query>` (or let Entity call `mem_search` while keeping local tools active).
2. **Cold reflection over `--verbose` traces:** run your session with `entity up --verbose`, then execute `entity reflect` to inspect forgotten state updates, recurring patterns and proposed profile/rule diffs via `entity diff list` / `show` / `approve`.
3. **Compile recurring routines into deterministic skills:** mount a folder with `entity workbench mount <dir>`, distill a repeated workflow via `entity skill distill`, verify it offline with `entity skill test`, approve it with `entity skill approve`, and let Entity invoke it directly via `skill_run` (~0 tokens). Launch the **[Desktop App](desktop/README.md)** anytime alongside the CLI.

Type `/quit` to exit. Run `entity setup` to switch providers or `entity diagnose` to troubleshoot.

**Update:** run `entity update --check`, stop Entity, then `entity update`. See [updates and rollback](#updates-and-rollback). **Uninstall the CLI** without deleting `~/.agentos`:

```bash
UV_TOOL_DIR="$HOME/.local/share/entity/tools" uv tool uninstall agentos
```

## Updates and rollback

For `install.sh` installations, interactive chat/setup checks GitHub for a new stable version in the background at most once a day. Set `ENTITY_NO_UPDATE_CHECK=1` to disable this. It never installs automatically. Older installations without `entity update` need one more run of `install.sh` first.

```bash
entity update --check           # check only, no installation
entity update                   # latest stable GitHub Release, never downgrade automatically
entity update --version 1.2.0   # example: a specific published release
entity update --channel dev     # explicitly install the current main commit
entity update --rollback        # previous installation, keep current history
```

Stop all Entity processes first and restart them afterwards. The installation is shared by your profiles. Only the selected home (`--home` or `AGENTOS_HOME`) is locked, backed up and migrated. Entity keeps one private copy of the previous tool and that home's SQLite database in `~/.local/share/entity/previous`. Failed installation or migration triggers recovery. Settings, secrets and workbenches stay in place. If the previous version cannot read the new schema, `entity update --rollback --restore-db` **replaces the database with its pre-update snapshot**, discarding newer history from the active profile. It cannot undo external actions. Keep independent backups.

## API key setup

To avoid storing a key on disk, run `entity init` instead of the wizard. Open `~/.agentos/kernel.toml`. Under `[root]`, set `provider` to `anthropic`, `openai_compat` or `gemini` and `model` to a model available to your account. Keep `api_key_ref = "env://AGENTOS_ROOT_API_KEY"`. In Bash, enter the key at the hidden prompt, not in the file or chat:

```bash
read -rsp 'API key: ' AGENTOS_ROOT_API_KEY; echo
export AGENTOS_ROOT_API_KEY
```

Repeat this in each new terminal that needs the key. AgentOS does not load dotenv files. A `file://` reference to a private file is also supported. Use HTTPS for remote providers. Run `entity chat` to start.

## Documentation

AgentOS is designed for **one trusted user**. It requires SQLite 3.35+ with FTS5 and a local filesystem with `flock` and WAL; isolated CLI workers require Linux `bubblewrap`.

- **[Operations & Diagnostics](docs/OPERATIONS.md)** — offline wheel install, ChatGPT plan auth, Telegram bridge, bug/crash reports, `--verbose` pilot diagnostics, watches, context authorization and budget ledger.
- **[Workers, Sandboxing & Contracts](docs/WORKERS.md)** — first workbench task, worker profiles, `bwrap` isolation & operating boundaries, approval table, and local task/output contracts.
- **[Local HTTP+SSE UI API](docs/UI_API.md)** — `entity up --ui` streaming API on `127.0.0.1` for custom UIs and clients.
- **[Tools, Skills & MCP](toolbox/TOOLS.md)** — custom tools, Agent Skills, broker permissions and local MCP stdio examples.
- **[Corporate Workstation Workbench (`AOS-workstation`)](https://github.com/bertigerr/AOS-workstation)** — official open-source, multi-account, self-hosted-ready workbench for email, messengers, issue trackers, wikis, and source code hosting.
- **[Vector Holo-HUD Web UI (`AOS-ui`)](https://github.com/bertigerr/AOS-ui)** — zero-build, offline-first FUI browser/PWA cockpit over `entity up --ui` (`COMMS`, `MMU Optical Dial`, `External Links / Workstation`, `Tasks`, `Sortie Monitor`, and `LLM Roster`).
- **[Desktop App](desktop/README.md)** — minimalist Tauri 2 native desktop client for Linux and Windows/WSL2.
- **[Updating & Releasing](docs/RELEASING.md)** — trunk-based workflow on `main`, 3-layer versioning rules, stable release checklist, and 3-contour update boundaries.

## Versioning

AgentOS uses 3-layer `MAJOR.MINOR.PATCH` versioning aligned with subsystem stability:

- **`MAJOR` (`1.x.x`) — Kernel (`src/entity/`):** the most stable layer; bumped only on breaking kernel, protocol, or storage-invariant changes.
- **`MINOR` (`x.1.x`) — UI & operator surfaces:** Desktop app, local HTTP+SSE UI API, CLI and channel adapters.
- **`PATCH` (`x.x.0`) — Extensions, tools & fixes:** fast-moving Userland tools, skills, workbench helpers, and bug fixes.

## Development and release verification

Keep the kernel (`src/entity/`) small, stdlib-only, and strictly isolated from `src/entity_adapters/`. Clean-room checks cover the Git index, kernel boundary, tracked edits and the release wheel.

For day-to-day changes, run targeted checks locally (for example `.venv/bin/pytest tests/test_init_and_db.py`). Full local and release verification:

```bash
uv sync --frozen --python 3.12
.venv/bin/ruff check .
.venv/bin/mypy --strict src tests scripts
.venv/bin/pytest -v -rs
uv build --out-dir dist
.venv/bin/python scripts/verify_release.py dist
```

Pushes and pull requests run the repository clean-room check automatically; full release verification runs on manual GitHub Actions dispatch (`Test and package`). For stable updates, publish the verified `agentos-X.Y.Z-py3-none-any.whl` and `SHA256SUMS` together on the GitHub Release tagged `vX.Y.Z`. Run the namespace test on a Linux host with `bubblewrap` and user namespaces enabled.

Apache-2.0. See [LICENSE](LICENSE).
