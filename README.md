# AgentOS (`entity`) — 1.2.1

[Quick start](#quick-start-2-minutes) · [Architecture](#architecture) · [Desktop App](desktop/README.md) · [UI API](docs/UI_API.md) · [Tools & Skills](toolbox/TOOLS.md) · [Operations](docs/OPERATIONS.md) · [Workers](docs/WORKERS.md) · [Releasing](docs/RELEASING.md)

**AgentOS runs a personal AI assistant on Linux or WSL2. It keeps a searchable project history on your machine and turns recurring tasks into Python scripts you can review and reuse.**

- **Pick up where you left off.** Ask “Why did we choose CSV for the Atlas export?” Entity can search past conversations, project notes and your decision journal (`PILOT LOG`) across sessions.
- **Automate a routine.** Attach a project folder as a *workbench* and use `entity skill distill` to generate a Python *skill* from a goal or past task. Review and test it before approval. Running the skill directly through the [UI API](docs/UI_API.md#action-cards-reflection-diffs--skills) needs no model call. Invoking it through chat still uses model tokens.
- **Bring your tools.** The optional [AOS Workstation](https://github.com/bertigerr/AOS-workstation) connects issue trackers, wikis, chat, email and code hosting. For example, look up a ticket and find related documentation without copying both into chat.

Use the terminal, [desktop app](desktop/README.md), [web client](https://github.com/bertigerr/AOS-ui) or [Telegram](docs/OPERATIONS.md#telegram). Connect an eligible **ChatGPT plan** or use an OpenAI, Anthropic or Gemini API key.

> **Experimental, single-user software.** Start with non-sensitive data. AgentOS stores your history and profile locally in `~/.agentos`, but sends prompts and selected context to your model provider. Automatic reflection can also include excerpts from `state.md` and `AGENTS.md` across **all** mounted workbenches. To disable automatic reflection, set `auto_reflect_every_epochs = 0` under `[root]` in `kernel.toml`.

## Architecture

The Python 3.12+ runtime uses only the standard library. SQLite handles storage and full-text search. During each conversation period (an *epoch*), AgentOS keeps the prompt prefix stable to help the provider reuse its cache. `/rotate` or an automatic rollover starts a new epoch.

```text
  Terminal (entity) ────┐
  Desktop App (Tauri) ──┼──▶  Adapters (src/entity_adapters/)     ──▶  ChatGPT / Anthropic / OpenAI / Gemini
  HTTP+SSE UI / TG ─────┘        │  CLI, stdio/HTTP+SSE bridge, OAuth,
                                 │  skills, cold reflection, PILOT LOG
                                 ▼
                              Deterministic Kernel (src/entity/, stdlib-only, 0 adapter imports)
                                 ├── SQLite WAL + FTS5 + flock (single-owner crash safety)
                                 ├── Stable prompt prefix (Zones A/B) per epoch
                                 └── Process Manager + bwrap Sandbox + entity-ctl Secret Broker
                                           │
                                           ▼  mounted at runtime via workbench.toml
                              External Workbenches (personal or private org folders, .creds/, skills/)
```

## Quick start (2 minutes)

**1. Install the CLI** in a Linux terminal or Ubuntu on Windows via [WSL2](https://learn.microsoft.com/windows/wsl/install) (not PowerShell). The PyPI packages `agentos` and `entity` are unrelated.

```bash
curl -fsSL https://raw.githubusercontent.com/bertigerr/AOS/main/install.sh | sh
```

The [installer](install.sh) installs the current `main` branch for your user and sets up [uv](https://docs.astral.sh/uv/) and Python 3.12 if needed. No Git, checkout or `sudo` required. Prefer a specific release? [Install from a wheel](docs/OPERATIONS.md#install-from-a-built-wheel).

**2. Open a new terminal** and launch Entity:

```bash
entity
```

**3. Connect a model & personalize Entity:**

- **1 — Continue with ChatGPT (no API key):** open the local link in your browser, confirm **AgentOS**, and press Enter for the default model (or pick a number). Requires OpenSSL 3 and an eligible account; uses your [ChatGPT plan limits](https://chatgpt.com/settings/usage), not your ChatGPT history.
- **2–4 — OpenAI, Anthropic or Gemini API:** press Enter to pick the recommended default model (or choose a number / enter any custom model ID) and paste your API key at the hidden prompt. Keys are saved locally in a `0600` file. Prefer an environment variable? See [manual API setup](#api-key-setup).
- **5 — Custom API / Gateway (LiteLLM, OpenRouter, vLLM, self-hosted):** enter your gateway Base URL, pick the wire protocol (default `openai_compat`) and paste your API key to discover models from `/models` (or enter any model ID manually).
- **1-minute onboarding wizard:** choose gender, a name (e.g. `Eva-Lyn`, or leave blank for a suggestion), and an optional 5-question brief. Confirm **Save and greet me** — Entity immediately introduces itself tailored to your goals. Change anytime with `/settings`.

**4. Save a decision and find it later.** In chat, enter these three lines one at a time:

```text
Save this decision in my PILOT LOG: Atlas exports CSV because the warehouse imports CSV only.
/rotate
Search your memory for Atlas. Why did we choose CSV? Cite the source.
```

Type `/quit` to exit. To check the saved record independently of the model, run these commands in your terminal:

```bash
entity log search Atlas
entity memory search Atlas
```

The first command searches the journal. The second searches the broader index, refreshed on rotation. Run `entity memory reindex` to refresh it immediately after an edit or deletion.

### Next steps

- **Review suggested changes.** `entity reflect` asks the model to review closed epochs or `--verbose` traces. Inspect proposals with `entity diff list` and `entity diff show <id>` before applying one with `entity diff approve <id>`.
- **Run a skill.** Start with the [offline word-count example](toolbox/TOOLS.md#1-custom-tool-and-skill-offline-check-without-a-model). To generate your own script, see `entity skill distill --help`. Use `entity skill show`, `entity skill test` and `entity skill approve` with the returned `<workbench>/<skill>` reference. Offline skill tests require Linux `bubblewrap`.
- **Change providers or troubleshoot.** Run `entity setup` or `entity diagnose`.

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
- **[Web client (`AOS-ui`)](https://github.com/bertigerr/AOS-ui)** — browser/PWA client for chat, tasks, models and Workstation cards. Start the API with `entity up --ui`.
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
