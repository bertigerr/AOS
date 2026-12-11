# AOS (AgentOS)

Minimalist Unix-style operating system for long-lived AI assistants (`Stateless LLM CPU` + `Deterministic OS Kernel` + `Pluggable Workbenches`).

- **License:** Apache-2.0
- **Runtime Stack:** Python 3.12+ (`stdlib-only`, **Zero Runtime Dependencies**, `< 3 000 LoC` kernel ceiling)
- **Specification:** See [ARCHITECTURE.md](ARCHITECTURE.md)

## Three-Contour Isolation
1. **Contour 1 (`AOS/` — this repository):** Vendor-neutral `Apache-2.0` kernel (`agentosd`, `agentos`, `agentos-ctl`), Zero-Build `Mission Control` web UI, and permissive `toolbox/` skills.
2. **Contour 2 (`~/.agentos/` or `$AGENTOS_HOME`):** Node configuration (`kernel.toml`), operator identity (`identity/SOUL.md`, `identity/USER.md`), `global/state.md`, `runtime/kernel.sqlite`, and append-only epoch logs.
3. **Contour 3 (External Workbenches):** Independent private Git repositories mounted via `workbench.toml` with isolated `.runtime/` state and out-of-process `.creds/` secret brokering.

## Development Quality Gates
```bash
uv run ruff check .
uv run mypy --strict src tests
uv run pytest -v
```
