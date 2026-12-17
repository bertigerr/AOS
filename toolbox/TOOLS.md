# Connecting Custom Tools, Agent Skills and MCP to AOS

Start with **where the code should execute**. A script that only needs task files requires neither MCP nor host access.

| Goal | How to connect | Where it runs |
| --- | --- | --- |
| Deterministic command over a project copy | `harnesses` + `profiles` in `kernel.toml` | Worker, `bwrap` without network by default |
| Instructions for a CLI agent (Agent Skill) | `skills/<name>/SKILL.md` and a pointer in workbench `AGENTS.md` | Read by a compatible CLI or the agent on request |
| Script needing host data, network or credentials | `broker_skills` grant + `entity-ctl run-skill` | Separate process **on the host** |
| Shared tool from `toolbox/` | Same + workbench `toolbox.allow` | Host broker, isolated state |
| Existing MCP server | Your worker's MCP client or a narrow adapter inside one skill | Wherever the client runs; [working example](#mcp) below |

**Boundary in 0.2.0rc1.** ROOT can directly invoke Pilot-approved workbench skills (`<workbench>/skills/<slug>/SKILL.md`, run offline inside `bwrap`) and `[security].broker_skills` entries (out-of-process with `.creds` and scrubbed output) via `skill_run(workbench, skill, args?)` at ~0 LLM tokens. ROOT does not automatically import third-party plugins or `mcpServers` schemas. New skills are compiled into quarantine and promoted via `entity skill distill | show | test | approve`. Operators can also delegate longer work via `proc_spawn` / `entity submit`. The `text_only` (`native_lite`) profile cannot run commands or see files.

**When should you actually modify the kernel?** Only when you need a new ROOT syscall rather than a project-specific tool. In `src/entity/daemon.py`, such a syscall needs a `ToolSpec` schema, availability checks in `KernelRuntime.active_tools()`, and a handler in `_execute_syscall()`. A schema never replaces runtime permission checks; add allow/deny tests and account for side effects and limits. For scripts, Skills and MCP below, you do not need to change AOS Python code.

## 1. Custom Tool and Skill: Offline Check Without a Model

Requires Linux with working user namespaces, `bwrap`, `/usr/bin/python3` 3.12+ and `entity` in `PATH`. Open a **new terminal**. Everything below runs inside a fresh disposable node — do not point at a live home. Run the blocks once in order.

```bash
umask 077
demo=$(mktemp -d)
export AGENTOS_HOME="$demo/node"
wb="$demo/bench"
entity init
mkdir -p "$wb/skills/word-count/scripts"
cat > "$wb/workbench.toml" <<'TOML'
[workbench]
id = "tools-demo"
default_profile = "count"
[security]
sandbox = "bwrap"
TOML
cat > "$wb/skills/word-count/scripts/run.py" <<'PY'
import sys

if len(sys.argv) != 2 or len(sys.argv[1]) > 4096:
    raise SystemExit("expected one short text argument")
print(f"words={len(sys.argv[1].split())}")
PY
cat > "$wb/skills/word-count/SKILL.md" <<'MD'
---
name: word-count
description: Count whitespace-separated words in one short, non-secret string.
---
Run `/usr/bin/python3 -I skills/word-count/scripts/run.py "hello pilot"`
from the project root. Expect `words=2`. A nonzero exit means failure.
MD
printf '%s\n' 'For word counts read skills/word-count/SKILL.md first.' > "$wb/AGENTS.md"
cat >> "$AGENTOS_HOME/kernel.toml" <<'TOML'

[harnesses.count]
enabled = true
cmd = ["/usr/bin/python3", "-I", "skills/word-count/scripts/run.py", "hello pilot"]
[profiles.count]
harness = "count"
timeout_sec = 30
TOML
entity workbench mount "$wb"
entity workbench list
printf 'Home for the client terminal: %s\n' "$AGENTOS_HOME"
entity up
```

In a **second terminal** with the same `entity`, export the printed `AGENTOS_HOME`. No model API key is needed for this check (`diagnose` will note the ROOT chat blocker, which does not affect offline workers).

```bash
entity submit tools-demo 'check direct worker'
entity ps
# Use the pid from submit; wait for DONE.
entity result task_0001
```

Expect `words=2`. Without `verifier_cmd` the result is **unverified**: AOS verified the exit code and non-empty text, not its meaning. `submit` confirms launch, not success. `result` reads the recorded output. The working copy lives in `$AGENTOS_HOME/runtime/tasks/<pid>/work/` and is never merged back into the source automatically.

**Replacing the example with your own tool:** define `cmd` as an explicit argv array. The working directory is the root of the task copy. The input here is hardcoded so all three invocation styles are comparable; `submit` text is not interpolated automatically. For real inputs, read a known file from the copy or pass `"{prompt}"` as a separate argument — note that `"{prompt}"` is the **entire** brief including instructions and metadata, not a raw user string. Never pass it to a shell. Print plain text or NDJSON containing a string `result` field; signal failure with a nonzero exit code. Raw JSON streams from third-party CLIs may require a normalizer. For repeatable checks, add a [verifier](../README.md#worker-configuration-and-approval).

**If you downloaded an Agent Skill:** audit its license, `SKILL.md`, all scripts and required binaries. Keep the directory intact with its `scripts/`, `references/` and `assets/`. Point to its relative path in `AGENTS.md` if your CLI searches elsewhere. A manifest with `name` and `description` is an [agent instruction](https://agentskills.io/specification), not an execution grant. Discovery rules depend on the client. Purely textual skills need neither scripts nor broker grants.

## 2. Invoking Through the Broker

Use this only when the code needs host access. In the first terminal, stop the **demo service** with Ctrl+C while keeping `demo`, `wb` and `AGENTOS_HOME`. This checks the same script with the same input without exposing real credentials.

```bash
python3 - "$AGENTOS_HOME/kernel.toml" <<'PY'
from pathlib import Path
import sys

p = Path(sys.argv[1])
text = p.read_text()
p.write_text(text.replace('[security]', '[security]\nbroker_skills = ["tools-demo/word-count"]', 1))
PY
cat >> "$AGENTOS_HOME/kernel.toml" <<'TOML'

[harnesses.broker_count]
cmd = ["entity-ctl", "run-skill", "word-count", "--", "hello pilot"]
[profiles.broker_count]
harness = "broker_count"
timeout_sec = 30
TOML
entity up
```

In the second terminal: `entity submit tools-demo 'check broker' --profile broker_count`, then `entity ps` and `entity result task_0002` with the actual ID. Expect `words=2` again. `entity-ctl` runs **inside a CLI worker**, not from a normal shell; AOS injects the broker socket and temporary token. The call goes straight to the broker, not to a model.

### Contract and Permissions

- In an existing `kernel.toml`, append to the `broker_skills` array inside `[security]`; do not create a duplicate table. Adding `"tools-demo/word-count"` authorizes **any CLI worker on that workbench**, not just one profile.
- Code runs from the original `<workbench>/skills/word-count/`, not the task copy. The broker searches in order: `scripts/word-count.py`, `scripts/word_count.py`, `scripts/run.py`, `run.py`, `scripts/run.sh`, `run.sh`, then a single `.py` or `.sh` inside `scripts/`. Keep a single entry point for predictability. `SKILL.md` is not required for script resolution. The working directory is the entry point's directory. Python scripts run under the AOS interpreter; `.sh` scripts run under Bash.
- For shared tools in a **source checkout**, place the directory under `toolbox/word-count/` at the repo root, and add `[toolbox]` with `allow = ["word-count"]` in `workbench.toml`. A same-named workbench-local directory **takes precedence**: remove any collision before testing a shared skill. Shared `toolbox/` is excluded from the compact wheel. Rebuilding the index gives ROOT only the list of skill **names** from `toolbox/*/SKILL.md`, never instructions or execution rights. Only Apache-2.0, MIT and BSD dependencies are permitted in the repository.
- On the host, `WORKBENCH_RUNTIME` points to `<workbench>/.runtime/` (inside a worker sandbox it is temporary `/scratch`). Never store credentials there. If needed, put `NAME=value` pairs in a private `<workbench>/.creds/` file outside Git. The broker injects **all** variables from that workbench's credential directory into the skill process — separate workbenches for separate trust domains. Never pass keys in briefs, argv or output. Scrubbing known values cannot contain malicious code.
- The broker accepts up to 64 arguments, defaults to a 60s timeout, and caps combined stdout/stderr at 16,000 characters plus a truncation marker. Return short results, validate inputs, and pin allowed operations and endpoints in code. Never let a model supply arbitrary URLs, shell commands or host file paths. Keep irreversible side effects out of retryable tasks.

## MCP

[Model Context Protocol](https://modelcontextprotocol.io/specification) defines client–server communication, not the `SKILL.md` format. Choose one approach:

1. **Your CLI already speaks MCP.** Register the server in that CLI's own configuration inside its runtime environment (program + argv array for stdio, URL + auth for Streamable HTTP). Confirm the method via `tools/list`, then invoke it with a known input via `tools/call`. Do not confuse MCP JSON-RPC with AOS worker NDJSON. `bwrap` does not inherit your home directory, `~/.local` binaries or host networking, so a local stdio server must be accessible **inside** the sandbox. For networked servers or credentials, use approach 2 instead of disabling isolation.
2. **One repeatable operation.** Wrap it as a broker skill: `worker → entity-ctl → audited host adapter → MCP server → short result`. The client, its SDK and config stay outside AOS, and neither the full method catalog nor secrets enter ROOT context.

### Example: Local Stdio MCP Server

Stop the demo service. This **optional** section installs the official Python SDK `mcp==2.0.0` in a separate environment (requires a local package cache or registry access; never install it into AOS's `.venv`). The call itself runs without network or model access. Uses `uv` (set `UV_OFFLINE=1` to install purely from a warm cache).

```bash
uv venv --no-project "$demo/sdk"
uv pip install --python "$demo/sdk/bin/python" 'mcp==2.0.0'
cat > "$demo/server.py" <<'PY'
from mcp.server import MCPServer

server = MCPServer("word-counter", log_level="WARNING")

@server.tool()
def count_words(text: str) -> str:
    return f"words={len(text.split())}"

server.run(transport="stdio")
PY
cat > "$demo/client.py" <<'PY'
import asyncio
import re
import sys
from pathlib import Path
from mcp import ClientSession, StdioServerParameters, stdio_client

async def count(text):
    server = StdioServerParameters(command=sys.executable,
                                   args=["-I", str(Path(__file__).with_name("server.py"))])
    async with stdio_client(server) as streams, ClientSession(*streams) as client:
        await client.initialize()
        if "count_words" not in {tool.name for tool in (await client.list_tools()).tools}:
            raise RuntimeError("count_words is not available")
        reply = await client.call_tool("count_words", {"text": text})
        if reply.is_error or len(reply.content) != 1 or reply.content[0].type != "text":
            raise RuntimeError("MCP tool failed or returned unexpected content")
        value = reply.content[0].text
        if not re.fullmatch(r"words=[0-9]+", value):
            raise RuntimeError("unexpected result format")
        return value

if len(sys.argv) != 2 or len(sys.argv[1]) > 4096:
    raise SystemExit("expected one short text argument")
print(asyncio.run(count(sys.argv[1])))
PY
"$demo/sdk/bin/python" -I "$demo/client.py" 'hello pilot'
```

First verify that `words=2` is printed, then wire this client into AOS. In this demo layout the skill directory is `$demo/bench/skills/mcp-count/`; in a real deployment use fixed paths to an audited interpreter and adapter outside the workbench.

```bash
mkdir -p "$wb/skills/mcp-count"
cat > "$wb/skills/mcp-count/run.sh" <<'SH'
exec ../../../sdk/bin/python -I ../../../client.py "$@"
SH
python3 - "$AGENTOS_HOME/kernel.toml" <<'PY'
from pathlib import Path
import sys

p = Path(sys.argv[1])
p.write_text(p.read_text().replace('["tools-demo/word-count"]',
                                   '["tools-demo/word-count", "tools-demo/mcp-count"]'))
PY
cat >> "$AGENTOS_HOME/kernel.toml" <<'TOML'

[harnesses.mcp_count]
cmd = ["entity-ctl", "run-skill", "mcp-count", "--", "hello pilot"]
[profiles.mcp_count]
harness = "mcp_count"
timeout_sec = 30
TOML
entity up
```

In the second terminal: `entity submit tools-demo 'check MCP' --profile mcp_count` → `entity ps` → `entity result task_0003` with the actual ID. Expect `words=2`. Stop the demo service and close the temporary terminals. For your own server, replace the fixed `StdioServerParameters` command, method name, argument schema and response validation (use the matching SDK transport for HTTP instead of `stdio_client`). Do not pass the entire broker environment to the server.

## Pre-Pilot Checklist

| Symptom | Check |
| --- | --- |
| ROOT does not know about a new workbench | Re-run `entity workbench mount <path>` to rebuild `index.md`, restart the owner after config changes, and run `/rotate` in chat. Restarting alone does not rewrite a frozen prefix. Private skills are not auto-listed — document the path and profile in `AGENTS.md` or the brief. |
| `missing or disabled` / `not found` | Check profile name, `enabled`, `cmd[0]` and the path **inside the sandbox**. `entity diagnose` only inspects the host. Having `bwrap` installed does not guarantee user namespaces are enabled. |
| `skill not authorized by node` / `not permitted by toolbox.allow` | Verify the `id/name` entry in node config, the shared grant in the manifest and local-directory precedence. Restart the owner after edits. |
| `No enforceable maximum` | Strict budget blocks external CLIs and broker calls without a guaranteed upper bound. Do not mark them free to bypass policy. |
| No useful output | Inspect `entity result <pid>`, exit code, string `result` field and contract validation. `runtime/tasks/<pid>/trace.jsonl` logs CLI metadata, not full stdout. `--verbose` traces ROOT turns, not MCP internals. |

**Revoking a tool:** stop new launches, wait for active tasks to finish, stop the owner, remove `id/name` from `broker_skills`, remove `allow` and disable the harness (`enabled = false`). Revoking a broker grant does not block reading or running normal code inside the task copy. Remove the directory and revoke external server access if needed, rebuild the index if the manifest changed, restart and verify denial on a safe input.

**Promoting a routine into a skill:** after 2–3 runs, save task IDs, secret-free inputs and expected outputs. Stage `SKILL.md` and the script under `$AGENTOS_HOME/runtime/staging/skills/<name>/`, test against those examples and review the diff. Moving to workbench `skills/` and granting permissions remains manual. On a new failure, save the case and hand it to a diagnostic worker rather than blindly retrying an external effect.
