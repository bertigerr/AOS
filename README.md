# AOS (AgentOS)

Minimalist Unix-style operating system for long-lived AI assistants (`Stateless LLM CPU` + `Deterministic OS Kernel` + `Pluggable Workbenches`).

- **License:** Apache-2.0
- **Runtime Stack:** Python 3.12+ (`stdlib-only`, **Zero Runtime Dependencies**, `< 3 000 LoC` kernel ceiling)
- **Specification:** See [ARCHITECTURE.md](ARCHITECTURE.md)

## Quickstart (Stage 1 Pilot)
```bash
agentos init
# Configure [root] provider/model/api_key_ref and optional [mounts] in ~/.agentos/kernel.toml
agentos chat "Inspect mounted workbench and summarize next action"
agentos chat   # Interactive REPL (/status, /rotate [note], /quit)
```

## Runtime Ownership & Shell Permissions (`[security]`)
- **Single-Owner Epoch Lock:** Each `$AGENTOS_HOME` holds an exclusive OS `flock` (`runtime/kernel.lock`) for the lifetime of an active `KernelRuntime` (`agentos chat` or `agentos telegram`). Concurrent runtimes fail closed with a clear message instead of overwriting `runtime/active_epoch.json`.
- **Default-Safe Filesystem Inspection (`bash_mode = "disabled"`):** Out of the box, arbitrary shell execution is disabled. `ROOT` uses stdlib realpath-bounded, read-only `fs_list` and `fs_read` syscalls that hide and block `.creds/` and `$AGENTOS_HOME`.
- **OS Namespace Shell (`bash_mode = "bwrap"`):** Runs diagnostic commands inside Linux `bubblewrap` (`--ro-bind / /`, empty `--tmpfs` over `$AGENTOS_HOME` and every workbench `.creds/`, `--unshare-all` network/PID/user isolation). Fails closed if `bwrap` or Linux namespaces are unavailable.
- **Trusted Operator Opt-In (`bash_mode = "host_unsandboxed"`):** Explicit opt-in only; runs host `bash` with the operator's filesystem permissions (with sanitized child environment and output secret scrubbing, without claiming OS isolation).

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
