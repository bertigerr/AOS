# AgentOS Local UI API Contract (`v1`, HTTP + SSE)

This contract decouples browser / PWA UI clients (which live in a separate repository) from the AgentOS Python runtime.

Start the local service with the UI API enabled:

```bash
entity up --ui                      # binds strictly to 127.0.0.1:7700
entity up --ui --ui-port 7701       # custom loopback port
entity up --ui --ui-origin https://my-node.tail1234.ts.net
```

On startup, `entity up --ui` prints the base URL and token path (never the token value itself):

```text
UI API http://127.0.0.1:7700/api/v1 (token: ~/.agentos/runtime/ui.token)
```

---

## Security & Transport Rules

1. **Loopback only:** The server binds exclusively to `127.0.0.1` (never `0.0.0.0`). On Windows + WSL2, WSL2 automatically forwards `127.0.0.1:<port>` to Windows `localhost:<port>`. For remote / mobile access, place `tailscale serve` (HTTPS) in front of `127.0.0.1:7700` and pass `--ui-origin https://<your-tailnet-host>`.
2. **Bearer token in header only:** Every request (including `GET /api/v1/events`) MUST send `Authorization: Bearer <token>` where `<token>` is read from `$AGENTOS_HOME/runtime/ui.token` (`0600`, regenerated per session and deleted on shutdown). Passing `?token=...` or `?access_token=...` in the URL returns `400`.
3. **Browser token storage:** Keep the session token in client memory only (never `localStorage` or `sessionStorage`).
4. **Strict Origin / CORS:** Loopback HTTP origins (`http://127.0.0.1:*`, `http://localhost:*`) and explicit `--ui-origin` values are allowed; all other `Origin` headers return `403`. Wildcard `*` is never sent.
5. **Default headers:** Every response sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Cache-Control: no-store`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`, and `Permissions-Policy: camera=(), microphone=(), geolocation=()`.
6. **Method allowlist & bounds:** Only `GET`, `POST`, and `OPTIONS` are accepted (`405` otherwise). JSON request bodies are capped at 256 KiB (`413`). Per-client rate limits apply (`429`).

---

## Endpoints (`/api/v1/`)

### Status & Chat

| Method & Path | Body / Query | Response | Purpose |
| --- | --- | --- | --- |
| `GET /api/v1/state` | — | `200` state object | Thin status bar (`provider`, `model`, `epoch_id`, `ctx_pct`, `kv_hit_pct`, `soft_rotate_due`, `hard_oom_active`, `mounts`, `telegram_enabled`, `busy`) |
| `GET /api/v1/messages` | `?limit=50` (1..200) | `200 {messages: [...]}` | Chronological scrubbed chat history (`id, ts, role, channel, epoch_id, event_id, text`) |
| `POST /api/v1/chat` | `{"text": "..."}` | `202 {event_id, queued}` | Enqueue user message (non-blocking; stream tokens from `/api/v1/events`) |
| `POST /api/v1/chat/cancel` | `{}` | `200 {cancelled: bool}` | Cooperatively abort an in-flight streaming LLM turn |
| `POST /api/v1/rotate` | `{"note": "..."}` | `202 {event_id, queued}` | Trigger clean epoch rotation (`hot_rotate`) |
| `GET /api/v1/events` | — | `200 text/event-stream` | Live SSE stream (`snapshot`, `turn_start`, `text_delta`, `tool_start`, `tool_end`, `epoch_rotated`, `turn_done`, `turn_error`, `: ping`) |
| `GET /api/v1/setup` | — | `200` setup snapshot | Read-only provider/auth readiness and onboarding state |
| `GET /api/v1/models` | `?refresh=1` (optional) | `200 {active, models, catalog_error, profiles, harnesses}` | Active ROOT LLM config, live provider/LiteLLM model catalog (60s cache), and worker profile/harness roster |
| `POST /api/v1/models/probe` | `{"provider"?, "base_url"?, "api_key"?}` | `200 {ok, protocol, base_url, models, error?}` | Probe a provider or Custom API gateway (`/models`, or auto-detect when `provider="custom"`) without mutating `kernel.toml` |
| `POST /api/v1/models/select` | `{"model", "confirm": true, "provider"?, "base_url"?, "api_key"?}` | `202 {event_id, provider, model, base_url, queued}` | Hot-switch the active ROOT model (and optionally provider/base_url/API key stored in `0600` `runtime/*.key`), re-authorize `recipient()`, and cleanly rotate the epoch |

### Action Cards (Reflection Diffs & Skills)

| Method & Path | Body | Response | Purpose |
| --- | --- | --- | --- |
| `GET /api/v1/diffs` | — | `200 {diffs: [...]}` | List pending cold-reflection diffs |
| `GET /api/v1/diffs/<id>` | — | `200` diff detail | Full unified patch and metadata for one pending diff |
| `POST /api/v1/diffs/<id>/approve` | `{}` | `200` apply receipt | Base-hash verified atomic diff apply |
| `POST /api/v1/diffs/<id>/reject` | `{}` | `200` reject receipt | Discard pending diff |
| `GET /api/v1/skills` | — | `200 {installed, staged}` | Installed workbench skills (`broker` flag) and quarantined staged skills |
| `POST /api/v1/skills/run` | `{"workbench", "skill", "args"?, "timeout_sec"?}` | `200 {workbench, skill, broker, exit_code, ok, duration_ms, output, json?}` | Execute an installed deterministic workbench skill directly (`~0` LLM tokens; brokered `.creds/` or offline `bwrap` with scrubbed output) |

### Sidebar Tabs (Tasks, Pilot Log, Memory)

| Method & Path | Body / Query | Response | Purpose |
| --- | --- | --- | --- |
| `GET /api/v1/tasks` | — | `200 {cards, workers}` | Open task cards and recent/live worker PCBs (`pid, workbench, harness, state, blocked_reason, result_preview`) |
| `POST /api/v1/workers/<pid>/action` | `{"action": "approve"\|"kill"\|"resume", "answer"?: "..."}` | `202 {event_id, pid, action, queued}` | Operator control over a running/blocked worker |
| `GET /api/v1/pilot-log` | `?query=&kind=&scope=&limit=30` | `200 {entries: [...]}` | List or search personal `PILOT LOG` entries |
| `POST /api/v1/pilot-log` | `{"kind", "title", "body", "scope"?, "tags"?}` | `201 {entry}` | Append a scrubbed `PILOT LOG` entry |
| `GET /api/v1/memory` | `?query=&workbench=global` | `200 {global_state, user_profile, soul, results?}` | Read-only scrubbed `state.md` / profile / soul preview + optional local FTS5 search |

---

## SSE Event Shapes (`GET /api/v1/events`)

Because native `EventSource` cannot send custom `Authorization` headers, connect using `fetch()` + `ReadableStream`:

```ts
const res = await fetch('http://127.0.0.1:7700/api/v1/events', {
  headers: { Authorization: `Bearer ${sessionToken}` },
  signal: abortController.signal,
});
const reader = res.body!.pipeThrough(new TextDecoderStream()).getReader();
```

Each frame follows standard SSE (`event: <name>\ndata: <json>\n\n`), with `: ping\n\n` every 15s:

- `snapshot`: initial `GET /api/v1/state` payload immediately upon connect.
- `turn_start`: `{"event_id": 12, "epoch_id": 3, "channel": "cli"}`
- `text_delta`: `{"text": "chunk..."}` *(scrubbed preview delta; never triggers tool calls)*
- `tool_start`: `{"event_id": 12, "call_id": "c1", "name": "fs_read"}`
- `tool_end`: `{"event_id": 12, "call_id": "c1", "name": "fs_read", "is_error": false, "output_preview": "..."}`
- `epoch_rotated`: `{"closed_epoch_id": 3, "new_epoch_id": 4}` *(followed by an updated `snapshot`)*
- `model_switched`: `{"provider": "anthropic", "model": "claude-opus-4-5", "epoch_id": 4}` *(followed by an updated `snapshot`)*
- `turn_done`: `{"event_id": 12, "epoch_id": 3, "status": "completed", "reply_text": "...", "ctx_pct": 14.2, "kv_hit_pct": 88.5, "rotated_to_epoch": null}`
- `turn_error`: `{"event_id": 12, "error": "cancelled" | "<ExceptionClass>"}`

Error responses use a uniform schema without stack traces or SQL internals:

```json
{"error": "unauthorized", "message": "Valid Bearer token required"}
```

---

## Structured Tool Cards (`aos.workstation.v1`)

External workbenches (such as [AOS-workstation](https://github.com/bertigerr/AOS-workstation)) may return a canonical JSON envelope in `skill_run` / `tool_end` outputs:

```json
{
  "schema": "aos.workstation.v1",
  "ok": true,
  "domain": "tracker | wiki | chat | mail | code | workstation",
  "action": "search | get | history | unread | draft | status | ping",
  "account": "corp_jira | all",
  "count": 1,
  "truncated": false,
  "items": [
    {
      "id": "ENG-42",
      "domain": "tracker",
      "account": "corp_jira",
      "provider": "jira_dc",
      "title": "Add corp CA bundle",
      "subtitle": "ENG-42 · In Progress",
      "author": "Alice",
      "ts": "2026-12-18T00:00:00Z",
      "url": "https://jira.corp.internal/browse/ENG-42",
      "snippet": "...",
      "badges": ["In Progress", "High"],
      "extra": {"draft": false, "sent": false}
    }
  ]
}
```

Recommended UI rendering rules (provider-agnostic):

- **Card list:** render `title` as a link to `url` (when non-empty and `https://`), `subtitle` / `author` / `ts` as metadata, and `snippet` as a collapsible preview.
- **Status & health badges:** style `ok` / `ready` as positive, `draft` / `needs_approval` as warning/attention, and `missing_creds` / `tls_error` / `auth_error` / `network_error` as error pills.
- **Draft preview cards:** when `extra.draft === true` and `extra.sent === false`, render a dedicated **Draft Preview** card with Copy / Open Link controls (never treat it as sent).
