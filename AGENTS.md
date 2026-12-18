# AGENTS.md — AOS Kernel Engineering Constitution

## 1. Architectural Source of Truth
This document and [README.md](README.md) define the architectural direction and core invariants. Keep the deterministic kernel (`src/entity/`) self-contained with zero imports from `entity_adapters`, `toolbox`, or `scripts`, and do not invent cognitive orchestration inside the kernel.

## 2. Non-Negotiable Kernel Guardrails (Enforced in CI / `tests/test_clean_room.py`)
1. **Zero Runtime Dependencies (`dependencies = []`):**
   - `src/entity/` MUST use **Python 3.12+ standard library only** (`asyncio`, `sqlite3`, `tomllib`, `urllib`, `http.client`, `http.server`, `subprocess`, `socket`, `array`, `dataclasses`, `pathlib`).
   - Third-party packages (`ruff`, `mypy`, `pytest`) are permitted strictly inside `[dependency-groups] dev`.
2. **Keep the deterministic kernel small:**
   - Prefer straightforward code and keep domain logic in Userland. No line quotas or growth approvals.
3. **Clean-Room Vendor Neutrality & Three-Contour Separation:**
   - Never commit employer/client names, internal corporate domains, secrets/tokens, hardcoded OS user home paths (`/home/<user>`, `/Users/<user>`), `WORKLOG.md`, `raw-docs/`, or `.creds/` into this repository.
   - `toolbox/` skills may only rely on permissive licenses (`Apache-2.0`, `MIT`, `BSD`); `GPL`/`AGPL` dependencies are prohibited.
4. **Systems & Security Invariants:**
   - **KV-Cache First:** Zones A and B of an active `ROOT` epoch are immutable byte-for-byte until `session_rotate`.
   - **SQLite WAL Discipline:** Parameterized SQL (`?`) only; release SQLite write transactions (`conn.commit()`) before any network HTTP call or child subprocess wait.
   - **Subprocess Safety & Out-of-Process Secrets:** Always spawn worker CLIs and tools as explicit `argv` lists (`shell=False` for harness templates); never expose `.creds/` files or secret env vars inside worker sandboxes.
5. **Zero Overengineering & Zero Slop:**
   - Never swallow exceptions silently (`except Exception: pass`) or add speculative abstractions without a concrete requirement or failing test.
6. **Current Threat Model & Hardening Scope (`0.2.x`):**
   - **Target:** Single trusted operator on a local Linux/WSL2 node (`127.0.0.1` / Tailscale / private Telegram bot).
   - **Enforce:** The 4 security invariants above (stdlib, parameterized SQL, `shell=False` / `argv`, out-of-process secrets, `bwrap` for CLI workers).
   - **Strict Kernel Boundary:** `src/entity/` MUST NOT import `entity_adapters`, `toolbox`, or `scripts` (enforced by `tests/test_clean_room.py::test_kernel_boundary_has_zero_adapter_imports`). Adapters wire provider transports, UI bridges, and userland tools into `KernelRuntime` via `KernelExtensions`.
   - **Out of Scope (Do Not Add Unprompted):** Multi-tenant auth/RBAC, new stateful infra (Redis/Vault/KMS), custom crypto/capsules, compliance/audit pipelines, or re-introducing archived pre-cleanup tooling (see tag `archive/pre-cleanup-0.2.0rc1`).

## 3. Issue Tracking (`beads` / `bd`)
This repository uses **bd (`beads` v1.4+)** for dependency-aware issue tracking (`.beads/`).
- Run `bd prime` at session start for AI workflow context, and `bd ready` to inspect unblocked work.
- Claim active work with `bd update <id> --claim` and add discovered subtasks with `bd create`.
- Close implementation tasks only after verification and integration into `dev`. Record the commit and checks in `bd close <id> --reason "..."`. Track releases/deployment separately. For non-code work, record evidence of completion. Export with `bd export -o .beads/issues.jsonl` and review the diff.
- Keep `--actor bertigerr` (configured in `.beads/config.yaml`) so `.beads/issues.jsonl` remains 100% Clean-Room.

### Branching & Parallel sessions
- **`main` is for stable releases only.** Never merge routine feature work directly into `main`. Promote `dev` into `main` only when cutting a verified release (tagged `vX.Y.Z` + GitHub Release).
- **`dev` is the integration branch.** Reserve the primary checkout (`AOS` on `dev`) for the integration session. Use one Git worktree and one `feature/<topic>` branch per active session. Before editing, check `git worktree list` and `git status -sb`; stop if the directory or branch belongs to another session.
- Start new work from updated `dev`: `git worktree add -b feature/<topic> ../AOS-<topic> dev`. Open the session **in that directory** and run `uv sync --frozen` there. Do not copy `.env`, credentials or another worktree's virtual environment.
- Stage only the task's files or hunks. Worktrees share refs, stashes and the beads database, not the index. Never switch, clean, reset or stash another session's work. Coordinate changes to shared files and review the beads export before staging it.
- Hand off the branch, commit and scoped test results. Only the integration session merges into `dev` and pushes it after fetching `origin/dev`. Do not force-push. Remove a worktree only after its owner confirms handoff and it is clean and merged.

## 4. Verification policy (including commits, pushes and releases)
- Documentation-only edits: no tests.
- Other changes: run only checks affected by the change. Select specific pytest cases or modules and scope lint, type and build checks to the affected code. Do not run `make test` by default.
- Run the full suite only on the owner's explicit request for that run. Permission to commit, push or publish is not permission to run it. This includes manual CI dispatch and Forge operations that invoke the full suite.
- On non-documentation pushes and pull requests, CI checks the changed repository's clean-room boundary. Run the affected feature tests locally.

## 5. Engineering handoff: Git + Beads
- On startup or after compaction, check `git status -sb`, `git worktree list`, `git log -5 --format=medium`, `bd list --status in_progress` and `bd show <id>` for the relevant task. Reconcile notes with the actual branch and diff before resuming.
- For unfinished work, checkpoint at milestones and before handoff or planned compaction: `bd update <id> --append-notes "..."`. Include branch/worktree, progress, checks, blockers and next action. No per-turn log. A note does not save uncommitted files.
- For completed changes, include the issue ID in the commit subject and explain why, what changed and verification in the body. Link follow-up issues. Keep private pilot data and secrets out of Git and Beads.
- `STATE.md` is a private historical archive, not a startup checklist. Do not update it.
- After each review of a real pilot run, append a dated entry to the private `JOURNAL.MD`. Include event IDs, observed behavior, evidence, open questions and the next check. Append rather than replace; omit personal details, secrets and raw conversations. Keep both files out of Git.

## 6. Engineering & Stage-Proportional Hardening.

- **Velocity Over Defense-in-Depth by Default:** Unless the domain (payments, health, regulated PII, auth infra) or user explicitly requires enterprise hardening, keep zero-overhead hygiene (framework defaults, parameterized queries, secrets out of code, basic authn/authz at external boundaries) and skip heavy controls (granular RBAC, KMS/Vault, mTLS, audit trails, custom crypto, compliance scaffolding) until requested.
- **Execution Verification:** Follow Section 4 after edits; never alter tests or stub out failing paths merely to mask broken behavior.
