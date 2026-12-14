# AGENTS.md — AOS Kernel Engineering Constitution

## 1. Architectural Source of Truth
All design decisions, database tables, epoch KV-cache zones, worker harness contracts, and security boundaries are defined in [ARCHITECTURE.md](ARCHITECTURE.md). Do not deviate from the 8 core invariants or invent cognitive orchestration inside the kernel.

## 2. Non-Negotiable Kernel Guardrails (Enforced in CI / `tests/test_clean_room.py`)
1. **Zero Runtime Dependencies (`dependencies = []`):**
   - `src/agentos/` MUST use **Python 3.12+ standard library only** (`asyncio`, `sqlite3`, `tomllib`, `urllib`, `http.client`, `http.server`, `subprocess`, `socket`, `array`, `dataclasses`, `pathlib`).
   - Third-party packages (`ruff`, `mypy`, `pytest`) are permitted strictly inside `[dependency-groups] dev`.
2. **Account for privileged code (ADR-10):**
   - Keep the deterministic kernel small; 3,000 physical Python lines is a review reference, not a hard cap. Before growth beyond it, record the failure, enforcement point, simpler alternative ruled out, measured sizes and regression in ARCHITECTURE.md. No minification, privilege laundering or prompt-only guards.
   - Keep domain logic in Userland. All Python under `src/` has a separate 4,500-line review reference; apply the same measured-growth rule. CI prints both counts.
3. **Clean-Room Vendor Neutrality & Three-Contour Separation:**
   - Never commit employer/client names, internal corporate domains, secrets/tokens, hardcoded OS user home paths (`/home/<user>`, `/Users/<user>`), `WORKLOG.md`, `raw-docs/`, or `.creds/` into this repository.
   - `toolbox/` skills may only rely on permissive licenses (`Apache-2.0`, `MIT`, `BSD`); `GPL`/`AGPL` dependencies are prohibited.
4. **Systems & Security Invariants:**
   - **KV-Cache First:** Zones A and B of an active `ROOT` epoch are immutable byte-for-byte until `session_rotate`.
   - **SQLite WAL Discipline:** Parameterized SQL (`?`) only; release SQLite write transactions (`conn.commit()`) before any network HTTP call or child subprocess wait.
   - **Subprocess Safety & Out-of-Process Secrets:** Always spawn worker CLIs and tools as explicit `argv` lists (`shell=False` for harness templates); never expose `.creds/` files or secret env vars inside worker sandboxes.
5. **Zero Overengineering & Zero Slop:**
   - Build strictly along the 4-stage roadmap in `ARCHITECTURE.md` Section 12. Never swallow exceptions silently (`except Exception: pass`) or add speculative abstractions without a concrete requirement or failing test.

## 3. Issue Tracking (`beads` / `bd`)
This repository uses **bd (`beads` v1.4+)** for dependency-aware issue tracking (`.beads/`).
- Run `bd prime` at session start for AI workflow context, and `bd ready` to inspect unblocked work.
- Claim active work with `bd update <id> --claim`, add discovered subtasks with `bd create`, and close verified work with `bd close <id>` + `bd export -o .beads/issues.jsonl`.
- Keep `--actor bertigerr` (configured in `.beads/config.yaml`) so `.beads/issues.jsonl` remains 100% Clean-Room.

## 4. Mandatory Pre-Commit Quality Gates
Every commit MUST pass all three checks with zero errors or warnings:
```bash
.venv/bin/ruff check .
.venv/bin/mypy --strict src tests scripts toolbox
.venv/bin/pytest -v
```
