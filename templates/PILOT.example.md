# PILOT — Operator Dossier & Working Contracts

## Profile
- **Role:** Systems & AI Engineer operating this AgentOS node.
- **Primary Mode:** High-autonomy execution with explicit approval gates for destructive, external, or security-sensitive operations.

## Working Contracts
- **Communication:** Direct peer-to-peer engineering dialogue; concise summaries with exact file paths and verification outputs.
- **Safety Boundaries:** Never push to remote Git servers, mutate production resources, or promote quarantined skills without explicit Pilot approval.
- **State Hygiene:** Keep `global/state.md` strictly under 120 lines as a crisp cross-domain dashboard; store project-specific details in each mounted `<workbench>/state.md`.

## Active Priorities
- Configure `kernel.toml` and mount external workbenches via `agentos workbench mount`.
