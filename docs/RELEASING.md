# Updating and Releasing AgentOS (`entity`)

This guide defines the branching model, 3-layer versioning rules, and release checklist for keeping `main`, `entity update`, external UIs, and private workbenches aligned without drift.

---

## 1. Branching Model (Trunk-Based on `main`)

- **`main` is the single source of truth.** It must remain clean-room, green, and installable at all times because `entity update --channel dev` installs directly from `main`.
- **Short-lived feature worktrees:** start every task from the latest `origin/main` in a dedicated Git worktree:
  ```bash
  git fetch origin main
  git worktree add -b feature/<topic> ../AOS-<topic> main
  ```
- **Integrate cleanly:** run scoped checks (`pytest`, `ruff`, `mypy --strict`, `tests/test_clean_room.py`), merge or fast-forward into `main`, push `main`, and remove the temporary worktree and branch. Never force-push `main`.
- **No long-lived `dev` drift:** avoid maintaining separate long-lived integration branches alongside `main`.

---

## 2. 3-Layer Versioning (`MAJOR.MINOR.PATCH`)

| Component | Bump when... | Examples |
| --- | --- | --- |
| **`MAJOR` (`X.0.0`)** | Breaking change in the deterministic kernel (`src/entity/`) | Non-backwards-compatible SQLite or `active_epoch.json` format change, removed syscall, breaking `workbench.toml` schema change |
| **`MINOR` (`1.Y.0`)** | Change to UI or operator surfaces (`src/entity_adapters/`) | New endpoints or SSE events in `ui_http.py` (`docs/UI_API.md`), new CLI subcommands, Telegram or Desktop adapter features |
| **`PATCH` (`1.1.Z`)** | Backwards-compatible fixes, hardening, and tools | LLM retry/backoff, MMU rotation tuning, `bwrap`/`reflect`/`skill` fixes, `toolbox/` skills, workbench helpers, documentation |

- Unreleased commits on `main` are available immediately to opt-in testers via `entity update --channel dev`.
- Standard users on `entity update` only receive updates published as a signed-hash **GitHub Release** tagged `vX.Y.Z`.

---

## 3. Stable Release Checklist (`vX.Y.Z`)

### Step 1 — Synchronize version references
Update the version string `X.Y.Z` in all canonical locations (verified by `tests/test_release.py` and `scripts/verify_release.py`):
1. `pyproject.toml` (`version = "X.Y.Z"`)
2. `src/entity/__init__.py` (`__version__ = "X.Y.Z"`)
3. `uv.lock` — run `uv lock --offline` (then verify with `uv lock --check --offline`)
4. `README.md` line 1 (`# AgentOS (\`entity\`) — X.Y.Z`)
5. Update inline version examples in `docs/OPERATIONS.md`, `templates/workbench.example.toml`, and `toolbox/TOOLS.md` when relevant.

### Step 2 — Run full release verification
Run locally (or via manual GitHub Actions `workflow_dispatch` on `Test and package`):
```bash
uv sync --frozen --python 3.12
.venv/bin/ruff check .
.venv/bin/mypy --strict src tests scripts
.venv/bin/pytest -v -rs
rm -rf dist && uv build --out-dir dist
.venv/bin/python scripts/verify_release.py dist
```
- `scripts/verify_release.py dist` validates wheel/sdist contents, runs offline install & startup smoke checks, and generates `dist/SHA256SUMS`.
- Run the Linux namespace tests on a host with `bubblewrap` and unprivileged user namespaces enabled before declaring a kernel release ready.

### Step 3 — Commit, push, and tag
```bash
git commit -m "Release AgentOS (entity) vX.Y.Z"
git push origin main
git tag -a vX.Y.Z -m "AgentOS (entity) vX.Y.Z"
git push origin vX.Y.Z
```

### Step 4 — Publish GitHub Release with wheel + `SHA256SUMS`
`entity update` verifies both the wheel and its SHA-256 checksum from the GitHub Release assets:
```bash
gh release create vX.Y.Z \
  dist/agentos-X.Y.Z-py3-none-any.whl \
  dist/SHA256SUMS \
  --title "AgentOS vX.Y.Z" \
  --notes-file <release-notes.md>
```
Never publish a `vX.Y.Z` release without both `agentos-X.Y.Z-py3-none-any.whl` and `SHA256SUMS`, or `entity update` will reject it.

### Step 5 — Post-release smoke check & rollback readiness
On a test installation:
```bash
entity update --check
entity update
entity --version
entity diagnose
```
If an update introduces a regression, operators can recover immediately with `entity update --rollback` (or `entity update --rollback --restore-db` if a schema migration occurred).

---

## 4. Independent Updates Across 3 Contours

AgentOS decouples the runtime from external frontends and private workbenches so each layer updates on its own cadence:

1. **Core Runtime (`AOS` / `entity`):** updated via `entity update` (GitHub Release `vX.Y.Z`) or `entity update --channel dev` (`main`). Automatic backup of the previous tool and active SQLite DB is stored in `~/.local/share/entity/previous`.
2. **External Web UI (separate repository):** coupled only to `docs/UI_API.md` (`api_version` / `MINOR` compatibility). Ship UI updates independently without reinstalling `entity`.
3. **Private / Organization Workbenches:** live in separate private Git repositories (`workbench.toml`, `skills/`, local `.creds/` excluded from Git). Employees update tools via `git pull`; re-approval is only required when new `[toolbox].broker_skills` are added (`entity workbench mount <path> --approve-brokers`).
