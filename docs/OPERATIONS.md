# Operations & Diagnostics

Back to [README](../README.md). This guide covers optional and advanced operational flows: offline wheel installation, ChatGPT plan sign-in, bug/crash reports, `--verbose` pilot diagnostics, file watches, context authorization/budget ledger, and Telegram.

AgentOS is designed for **one trusted user**. It requires SQLite 3.35+ with FTS5 and a local filesystem with `flock` and WAL. Isolated CLI workers require Linux `bubblewrap`.

## Install from a built wheel

**Alternative: install from a built wheel.** Skip this if you followed the [quick start](../README.md#quick-start-2-minutes).

The `agentos` distribution provides the `entity` kernel (`src/entity/`), the `entity_adapters` operator layer (`python -m entity_adapters`), the `entity` CLI and the `entity-ctl` worker bridge. When upgrading, update service commands and workbench scripts that use `agentos` or `agentos-ctl`. The home directory and `AGENTOS_HOME` are unchanged.

From the directory containing the release files, verify the checksums, then install into a dedicated environment.

```bash
sha256sum -c SHA256SUMS
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --no-index --no-deps ./agentos-1.1.1-py3-none-any.whl
entity --version
entity init
```

On a new home, choose **one** way to connect ROOT: an [API key](../README.md#api-key-setup) or [Continue with ChatGPT](#continue-with-chatgpt-preview). `entity init` shows the key pages and checks `PATH` for optional clients. It does not launch them or import Pi, Codex, Claude Code or Google credentials. An unconfigured `diagnose` reports a blocker; connect a provider before starting chat or the service.

`entity diagnose` checks the local configuration, key availability, running owner, context binding, worker profiles and pending approvals without starting the service or calling a provider. It exits nonzero for blockers such as an unset API key. Run it in the service environment; it cannot verify remote access or sandbox availability.

The default home is `~/.agentos`. Set `AGENTOS_HOME` in every terminal to use a different node. Run `init` again to create missing files without replacing your identity or config. Keep separate homes for separate trust domains. Every client of a home shares its conversation and mounted workbenches.

## Continue with ChatGPT (preview)

For eligible accounts on a local Linux/WSL2 node, use the [official ChatGPT plan flow](https://developers.openai.com/siwc/token-sharing-open-source). This optional path requires the system OpenSSL 3 CLI for ID-token verification. Stop the node owner before login or logout. For an independent trial, use a **new** home:

```bash
export AGENTOS_HOME="$HOME/.agentos-chatgpt"
entity init
entity chatgpt login
entity diagnose
entity chat
```

Open the single-use `127.0.0.1` link in a browser on the same host, check the app name **AgentOS**, approve plan usage, then choose a model number in the terminal. `--model SLUG` selects a listing without prompting. Login requests the account catalog, not inference. Only a completed response confirms model access. Sign-in requires eligibility and consent; it does not import ChatGPT history. Your first chat sends the node's identity, index and state to OpenAI.

- **Using ChatGPT plan**: [manage usage and credits](https://chatgpt.com/settings/usage). The selected model, plan and workspace determine limits. AgentOS never falls back to paid API keys or replays an interrupted stream. `max_output_tokens` is a local context reserve, not a server-enforced cap on this route. Plan usage is for ROOT and explicit probes, not `native_lite` workers.
- `entity chatgpt status` lists local registrations without contacting OpenAI. Re-run `login` for the same account, `login --account new` for another or `login --account PREFIX` for a saved registration. `entity chatgpt logout` clears the selected session without switching billing. If revocation cannot be confirmed, disconnect AgentOS in ChatGPT settings.
- Keep `runtime/chatgpt/` private and **exclude it from transfers**. It contains renewable credentials and a host-specific ID. Sign in independently on a new computer. Switching a configured model, account or provider requires [context review](#recipient-ledger-and-stopped-turns) and a fresh epoch without the old dialogue. A routine token refresh does not change the recipient.

## Bug reports

Type `/bug Chat freezes after /rotate` on **one line** in the interactive terminal chat or run `entity bug "Chat freezes after /rotate"`. This sends your description and basic diagnostics through Cloudflare to the project's private GitHub inbox by default and prints the issue number. No GitHub account required. Omit secrets. Use `/bug --local description` to skip delivery. A copy remains in `$AGENTOS_HOME/reports/` even if delivery is unconfirmed; there are no automatic retries.

Set `AGENTOS_BUG_URL` to your own endpoint or to an **empty string** to disable delivery. Unsetting it restores the project inbox. The optional GitHub link shown with `--local` contains the draft in the URL and targets a public issue form. Review before opening.

**Optional logs:** `/bug --logs Chat freezes` or `entity bug --logs "Chat freezes"`. Only times, IDs and statuses of up to 10 recent runs are added; conversation history and `verbose.jsonl` are never attached.

### Crash reports

Off by default. Opt in during first-run setup or in standalone `/settings → Crash reports`. This is separate from `/bug`. Only unexpected programming errors escaping a CLI command are eligible. Entity sends the exception class, Entity module/function/line, version, OS family and Python version. No exception message, traceback, file path, chat, logs or stable user ID. Network services still see connection metadata. Changing the inbox requires fresh consent for that destination. Failed reports are not retried. Repeated failures are grouped by version and code location in open private issues; simultaneous requests can race, so counts are approximate.

### Operator: serverless inbox (Cloudflare Workers → private GitHub Issues)

[Deployment guide](../deploy/bug-inbox/README.md). No VPS or custom domain required. The Worker returns the private issue number, not a public link. The GitHub token belongs only in Worker secrets, never in the client.

### Alternative: run a local bug inbox

```bash
# Receiver host, from the checkout (Python 3.12+)
python3 scripts/bug_inbox.py "$HOME/bug-inbox" --port 8765
# Local trial, in a second terminal
export AGENTOS_BUG_URL=http://127.0.0.1:8765/bugs
entity bug "Test report"
```

The receiver listens only on loopback. For remote clients, put a TLS reverse proxy in front, forward only `POST /bugs`, limit request sizes to 64 KiB and rate-limit uploads. Configure `AGENTOS_BUG_URL=https://your-host.example/bugs` in the client environment **before** launching Entity. This endpoint accepts anonymous writes, not reads. Keep the inbox outside the web root, restrict access, monitor storage and delete old reports. Treat `<receipt>.txt` as untrusted text. No automatic GitHub publication.

## Pilot diagnostics

The `[kernel: …]` footer shows the configured ROOT `provider`, `model` and `auth` (`api_key` or `chatgpt_plan`). `effort=provider_default` means AgentOS did not request a reasoning level. When available, `reasoning_tokens` is a count, not the reasoning itself. ROOT sees the previous model call's statistics on the next turn; `/status` shows the latest call in this epoch.

`kv_hit` is the share of input tokens reported as cached, not a local cache test. `N/A` means there is no measurement (including before the first call); `0%` is a measured zero. Missing cache counts are `null` in new verbose responses and `NULL` in SQLite, independent of total token usage. Old logs and receipts cannot distinguish an omitted count from zero, so an ambiguous zero in a legacy epoch snapshot displays as `N/A`.

New ChatGPT epochs use the [Pi v1.10.0 Responses layout](https://github.com/earendil-works/pi/tree/v1.10.0/packages/ai/src/api) adapted to Python: leading developer text, typed history, implicit caching and one random routing ID shared by `prompt_cache_key`, `session-id` and `x-client-request-id`. The ID survives restarts and changes on rotation. This is the direct Sign in with ChatGPT route, not the Codex backend. No Pi installation or Pi credentials are required. The server decides cache reuse. Direct Claude Messages requests cache the growing history as well as both system blocks; custom gateways keep the system markers only. Gemini uses implicit caching. Existing epochs keep their original layout until rotation. `/rotate` archives the current conversation and starts a fresh epoch with a bounded history, not a full replay.

To check reuse without extra probes, compare two nearby ordinary turns with the same model, tools and epoch. In verbose response `usage`, `cache_write_tokens` reports writes when available; **only positive `cached_tokens` confirm reuse**. Neither should be added to normalized `input_tokens`. A hit does not imply a particular reduction in subscription usage or bypass rate limits. See [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) and [Claude prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).

Start the owner with `entity up --verbose` to trace all ROOT turns, or use `entity chat --verbose` for just that client, including when attached to a running service. `entity telegram --verbose` requires an already configured Telegram channel. **`up` also starts Telegram if enabled.** Check the configuration before starting a local-only pilot.

`chat --verbose` prints `[event_id=N]` on stderr, even if the model fails. For service chat the same number appears in `entity inbox`. This is the input event ID, not a `ui_log` line, a task ID or a delivery receipt. With `AGENTOS_HOME` explicitly set to your private node, inspect one event and record a manual case, replacing the example values:

```bash
event=42
grep -hE "^[^,]+, \"event_id\": $event," "$AGENTOS_HOME"/logs/verbose.jsonl*
(umask 077; printf '%s | expected: read state.md → actual: guessed the status\n' "$event" >> "$AGENTOS_HOME/eval-inbox.md")
```

The first `request` per turn records the actual assembled A/B prefix, messages and tool schemas before provider conversion. `request_delta` appends `messages` at `offset`; a new `request` replaces the snapshot after compaction or a tool set change. `fits=false` means the request did not pass the local size check. Follow `response`, `tool`, then `finish` or `error` for the same `run_id`. A request is **not proof** of dispatch, billing or delivery. Direct `submit` jobs do not invoke ROOT; use `ps` and `result` instead.

The log is off by default. It is local, **private plaintext**, including history, identity and possibly private recall. Known secrets are scrubbed; never rely on that for arbitrary sensitive text. The trace and `eval-inbox.md` are not model input. Once `logs/verbose.jsonl` reaches 128 MiB, the next traced turn moves it to `verbose.jsonl.1`, replacing the older copy. Preserve important cases privately before rotation. Stop the owner and restart without the flag to end service-wide tracing.

## Return to a decision

With the demo workbench mounted (see [Workers](WORKERS.md#first-task)), the following works without an API key. Only the local service needs to be running.

```bash
entity watch add demo decision.txt --every 15 \
  --reason "release owner response" --decision "keep rollout on hold" \
  --next-step "review the new decision before rollout"
entity watch list
```

Edit `decision.txt` in the demo workbench. The next check returns a diff with the source, reason, decision and next step. A watch closes after the first observed change. Use `entity watch cancel 1` to stop an active watch. Use `--telegram` on creation only if the diff may go to the configured owner.

Watches compare scrubbed UTF-8 files of at most 16,000 bytes. They report unavailable sources and retry at the chosen interval. They can miss changes that revert between checks. After downtime they compare the current content against the saved baseline. The model can retrieve recent watch decisions with `watch_list(workbench)`. It cannot create watches or change their recipients.

## Recipient, ledger and stopped turns

A new node pins its first configured provider, endpoint, model and credential. Local tool or mount changes no longer
invalidate the conversation. Older bindings need a one-time review when upgrading. After a destination change,
stop the owner, inspect `entity context` and review the endpoint, identity,
index and global state before `entity context --authorize EPOCH:DIGEST`. This authorizes those inputs in a **new**
epoch, not the previous conversation or private recall. A restored node or an older unbound snapshot requires review.
A stopped or paused turn is not completion. Inspect the last confirmed action before retrying. For partial file
reads keep the same range and pass the returned cursor; it expires on process restart or source change.

`entity budget` shows separate usage units, price status, confirmed USD millionths, outstanding calls and remaining
daily allowance. No rate means unknown, **not free**. Set `[budget]` in the node configuration before work (see
template). A strict model call needs explicit free service, or a genuine enforceable fixed charge per request and a
daily cap. Estimates, unbounded CLI/host calls and credentialed skills cannot authorize strict paid dispatch.
Do not declare token pricing as fixed. Profile and assignment limits apply in addition to the daily/executor limits.
A disconnected request can still be billed: reconcile it against an independent receipt using
`entity budget --op ID --actual-micros N --receipt ID` (non-secret identifier only). A receipt resolves cost, not
delivery. The original calendar window remains attached to a hold; no TTL releases it.

## Telegram

Configure `[channels.telegram]` with `enabled = true`, the owner's positive `allowed_user_id` and a private `bot_token_ref`. Launch `entity up` or its Telegram-required variant `entity telegram`. Use a dedicated bot and private chat. Only updates with matching sender and chat IDs are accepted. A node pins its first Telegram owner. Create a separate home for a different owner.

Telegram jobs return to their owner. CLI jobs stay local. The outbox remembers sent chunks. If an acknowledgement is lost, only that delivery is held. Polling can advance past its recorded input without repeating the job. Inspect `entity reconcile` locally, even while the service is running. Select any held item with `--owner USER --event EVENT --proof PROOF`. Add `--decision confirm` only with independent evidence, or `--decision cancel` to abandon it. An explicit `--decision retry --accept-duplicate-risk` can duplicate an unknown delivery but does not rerun the model or job. Review holds before reconnecting a restored channel.
