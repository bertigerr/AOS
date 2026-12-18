# Workers, Sandboxing & Task Contracts

Back to [README](../README.md). This guide covers mounting workbenches, running isolated workers, configuring verifiers and approvals, operating boundaries, and local task/output contracts.

## First task

Create a private workbench outside the node home. This example uses a text-only model worker. It sends its brief to the configured provider and cannot read workbench files or invoke skills.

```bash
demo="$(mktemp -d)"
printf '%s\n' '[workbench]' 'id = "demo"' 'default_profile = "text_only"' > "$demo/workbench.toml"
printf '%s\n' 'Waiting for a decision' > "$demo/decision.txt"
entity workbench mount "$demo"
```

This text-only worker requires an [API key](../README.md#api-key-setup); ChatGPT plan sign-in alone does not cover it. Start the service in the terminal where you set the key:

```bash
entity up
```

Run the following commands in another terminal. Keep the service running when the client exits.

```bash
entity chat "Which workbenches are mounted?"
entity submit demo "Draft a two-line checklist for reviewing a release note."
entity ps
entity inbox
entity result task_0001
```

Use the actual task ID returned by `submit`. The service prints background notices to its terminal. `inbox` retains the last 50 local reports for inspection. `result` reads the recorded output by ID, even if a file in the task directory has since changed. A failed task returns a nonzero exit code. Generated files remain under `runtime/tasks/<id>/work/` for review. The supervisor never merges them into the source.

Without a running service, `entity chat` supports standalone messages, piped input and an interactive REPL. Worker launches and resumptions require a long-lived owner. Standalone REPL commands include `/status`, `/rotate [note]` and `/quit`. With GNU Readline and a terminal supporting bracketed paste, review a multiline paste before pressing Enter; embedded slash commands are message text. Otherwise pipe multiline text to `entity chat` to send it as one turn. Restart the service after changing mounts or configuration. Rotate the epoch to refresh its identity and index. Local workbench state is read on demand.

## Worker configuration and approval

See the [hands-on guide to custom tools, Agent Skills and MCP](../toolbox/TOOLS.md) for a disposable workbench, broker permissions, a local MCP stdio example and removal steps. MCP clients run outside the kernel; there is no automatic MCP or Skill registration in ROOT.

External CLI examples in the generated config are disabled. Enable a harness only after testing its installed version, authentication and JSON output. A minimal offline worker profile in `kernel.toml` looks like this.

```toml
[harnesses.report]
enabled = true
cmd = ["/usr/bin/python3", "-I", "report.py", "{prompt}"]

[profiles.report]
harness = "report"
max_cost_usd = 1.0
timeout_sec = 120
```

Place your reviewed scripts in a workbench with the following manifest.

```toml
[workbench]
id = "reports"
default_profile = "report"

[verification]
verifier_cmd = "/usr/bin/python3 -I verifiers/check.py"

[security]
sandbox = "bwrap"
```

Print the result as text or one JSON object per line, for example `{"result":"Reviewed 12 rows","usage":{"input_tokens":60,"output_tokens":9},"cost_usd":0.002}`. Usage limits depend on accurate incremental reports. They cannot guarantee a billing cap. The verifier runs in the task copy. Only a passing verifier gives the result a verified label. Without a verifier, success is explicitly unverified. Put checks in `verifiers/` so isolated workers see them read-only. A verifier is only as good as the contract it checks.

For idempotent work, an explicit `resume_cmd` may use `{sid}` and `{prompt}`. Failed verification permits at most two retries. A command requiring a missing session ID fails closed. Keep effects such as publication outside retryable workers.

| Situation | Operator action |
| --- | --- |
| Worker asks a question | `entity resume task_0001 "Use the signed specification"` |
| Worker asks for approval | Inspect `entity review task_0001` and the task files, then use `entity approve task_0001` to resume once. |
| Reject or cancel a worker | `entity kill task_0001` |
| ROOT asks for approval | The current batch stops. Nothing is queued for approval. Give a fresh instruction; other tasks remain available. |
| Interrupted or uncertain | Inspect `entity ps`, `entity inbox`, the task copy and any external system before submitting new work. |

Approval resumes the currently blocked worker, not a frozen revision of its files. It does not enforce the semantics of arbitrary external actions. It cannot undo work already performed. Keep external effects behind independently controlled tools.

## Operating boundaries

- **ROOT tools.** Set `bash_mode = "bwrap"` under `[security]` in `kernel.toml` for offline `bash`. For personal web search, add `"web-search"` to `[toolbox].allow` in the relevant `workbench.toml` and restart Entity. `web_search(workbench, query)` sends the public query to `www.bing.com` (Bing RSS, no key) and returns up to five titles, URLs and snippets without opening links. A nonempty egress allowlist must also include that hostname. Only enable this for public work: the grant checks the named workbench, not the origin of text in ROOT context.
- **Default isolation.** ROOT shell access is disabled. Read-only inspection excludes private paths. `bash_mode = "bwrap"` uses a filtered read-only copy. CLI workers default to a writable filtered copy inside a Linux namespace without host networking. The runtime exposes system binaries, the task copy and a task-specific broker socket. Missing bubblewrap, Docker requests and nonempty network allowlists do not fall back to host execution.
- **Trusted exceptions.** `bash_mode = "host_unsandboxed"` grants the host user's permissions. A worker with `sandbox = "local"` also requires the workbench ID in `[security].trusted_local_workers` on the node. It can access host files and the network. A filtered copy and sanitized environment alone cannot contain an untrusted program.
- **Broker.** `[security].broker_skills = ["reports/read-report"]` explicitly allows that workbench skill. Shared tools also require the workbench's `[toolbox].allow`. Broker scripts run on the host with workbench credentials. Only authorize reviewed, narrowly scoped code. Untrusted skill arguments, transformed secrets and arbitrary side effects require controls in the skill itself.
- **Data.** Keep secrets in the configured credential directory. Review data before mounting it. Model prompts, tool results and approved notification text may leave the machine. Logs, task copies and SQLite files are local plaintext. Restrict service output and backups, monitor disk usage and archive old tasks deliberately.
- **Availability.** Run `entity up` under a foreground process manager with restart on failure and a private log destination. Allow time for outstanding HTTP calls on shutdown. The single owner processes model turns serially. A slow provider can delay notifications and cancellation. The CLI may time out while a request is still queued.
- **Recovery.** Stop all writers and back up the entire node home and workbenches before upgrading. Run `entity init` with the new version to create missing schema and templates. Existing config files retain their old values. Compare worker and skill permissions against the new defaults. On rollback restore the matching data backup and package together. Never run old and new owners against the same live home.

## Local task records and output contract

Use `entity task --id input-<event>` or `entity task --id task_0001` with the owner stopped. Calls, attempts,
verification, delivery and operator acceptance are distinct. List open cards with `entity task`. Record a local
assignment or a source observation by piping one JSON object into `entity task --id ID --record`:

```json
{"kind":"card","scope":"demo","goal":"Compare revisions","criterion":"Verified lines","status":"blocked","question":"Which reviewer?","blocker":"Second document missing","resume_when":"File supplied","next_step":"Compare locally"}
```

```json
{"kind":"observation","source":"before.txt","first":1,"last":2}
```

The observation is the exact excerpt and digest of the bounded, scrubbed UTF-8 source. A later observation may
specify `replaces` (the previous evidence ID). A decision, hypothesis, proposal, promise or external claim requires
`source`, `version` and `body`. Imported claims cannot supersede decisions. A card update can set `status` to
`review`; only the operator can record `{"kind":"accept","hash":"..."}` for the latest eligible result. No card
grants transmission rights, modifies identity or injects historical content into a model.

Declare outputs in the **node** configuration, not the prompt or worker manifest:

```toml
[outputs.demo]
portable = ["draft.md"]
local = ["notes.txt"]
```

Only listed, non-executable single-link text files directly under the working directory are eligible (16 files,
1 MiB per file; md/txt/csv/json). Completion pins the attempt, report and data hashes. Data is retained under
`runtime/tasks/<pid>/artifacts/<run>/` for the lifetime of the task. Local-only content stays behind; the restored
card shows a recovery instruction. A digest proves byte identity, not correctness or permission to run code.
