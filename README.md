# AgentOS (`entity`) — 0.2.0rc1

**[По-русски: старт за 2 минуты](#первый-запуск)** · [Quick start](#quick-start) · [Desktop Studio](desktop/README.md) · [Mission Control](toolbox/README.md) · [Telegram (optional)](#telegram)

**Your personal AI assistant, running locally on your computer — Desktop Studio + Terminal, your local files, personal `PILOT LOG`, and Solo/Team tasks in one shared workspace.**

Keep your conversation, notes, tasks and workbenches on your own machine (`~/.agentos`) while connecting to your **ChatGPT plan** (no API key required) or OpenAI, Anthropic and Gemini APIs.

### Why AgentOS instead of a browser chat?

- **Terminal + native Desktop Studio:** chat right in the terminal (`entity`) or open **[Esquadra Desktop Studio](desktop/README.md)** — a native Tauri 2 panoramic HUD with live `CHAT`, `TASKS` and `PILOT LOG` panels synced through one local runtime (`entity up`). Optional [Telegram](#telegram) bridge included if you ever want mobile access.
- **Built-in personal journal & task flow:** ask Entity to capture ideas, problems and decisions in your local Markdown + FTS5 **`PILOT LOG`** (`entity log`), and turn them into Solo or conflict-free Git team tasks (`entity tasks`).
- **Works directly with your local folders & in the background:** read-only workbench inspection without copy-pasting files, opt-in web search, **[file watchers](#return-to-a-decision)** that alert you when a decision file changes, and **isolated Linux `bwrap` workers** with verifiers.
- **Fast KV-cache epochs & zero lock-in:** Python 3.12 stdlib-only kernel (`dependencies = []`), prompt-cache-first epochs (`/rotate`), local SQLite WAL history and encrypted offline recovery capsules.

```text
  Terminal (entity)  ──┐
  Desktop HUD (Tauri) ─┼──▶  Local Entity Runtime (~/.agentos, SQLite WAL)  ──▶  ChatGPT / Claude / OpenAI / Gemini
  (optional Telegram) ─┘        ├── Local Workbenches (read-only fs + bwrap workers)
                                ├── PILOT LOG (personal Markdown + FTS5)
                                ├── aos/tasks (Solo + Git team co-working)
                                └── File Watchers & Cron Triggers
```

> **Note:** Your data lives locally on your computer, while messages and assistant context are sent to your chosen AI provider (this is not an offline model). Experimental pre-MVP — start with non-sensitive data. Do not run `pip install agentos` or `pip install entity` (unrelated PyPI packages).

## Quick start (2 minutes)

**1. Install once** in a Linux terminal or Ubuntu on Windows via [WSL2](https://learn.microsoft.com/windows/wsl/install) (not PowerShell):

```bash
curl -fsSL https://raw.githubusercontent.com/bertigerr/AOS/main/install.sh | sh
```

The [installer](install.sh) sets up [uv](https://docs.astral.sh/uv/) and Python 3.12 if needed and installs the `entity` CLI for your user. No Git, checkout or `sudo` required.

**2. Open a new terminal** and launch Entity:

```bash
entity
```

**3. Connect a model & personalize Entity:**

- **1 — Continue with ChatGPT (no API key):** open the local link in your browser, confirm **AgentOS**, and press Enter for the default model (or pick a number). Requires OpenSSL 3 and an eligible account; uses your [ChatGPT plan limits](https://chatgpt.com/settings/usage), not your ChatGPT history.
- **2–4 — OpenAI, Anthropic or Gemini API:** press Enter to pick the recommended default model (or choose a number / enter any custom model ID) and paste your API key at the hidden prompt. Keys are saved locally in a `0600` file. Prefer an environment variable? See [manual API setup](#api-key-setup).
- **1-minute onboarding wizard:** choose EN/RU, gender, a name (e.g. `Eva-Lyn`, or leave blank for a suggestion), and an optional 5-question brief. Confirm **Save and greet me** — Entity immediately introduces itself tailored to your goals. Change anytime with `/settings`.

**4. Try your first 3 “aha” workflows right away:**

1. **Personal memory in `PILOT LOG`:** *“Log an idea in my PILOT LOG: automate weekly project summaries with a local file watcher.”* — then inspect it locally with `entity log list` or ask Entity to search your log later.
2. **Turn thoughts into tasks:** run `entity tasks create "..."` or `entity tasks from-log <id>` to manage Solo or shared Git (`aos/tasks`) tasks.
3. **Mount a local folder & open Desktop Studio:** connect a folder via `entity workbench mount <dir>` so Entity can inspect your files directly, run `entity up` for background watchers/workers, or launch **[Esquadra Desktop Studio](desktop/README.md)** for the floating HUD with `CHAT`, `TASKS` and `PILOT LOG` tabs.

Type `/quit` to exit. Run `entity setup` to switch providers or `entity diagnose` to troubleshoot.

**Update:** run `entity update --check`, stop Entity, then `entity update`. See [updates and rollback](#updates-and-rollback). **Uninstall the CLI** without deleting `~/.agentos`:

```bash
UV_TOOL_DIR="$HOME/.local/share/entity/tools" uv tool uninstall agentos
```

## Первый запуск

<details>
<summary><strong>Открыть инструкцию на русском: установка, первый вау-сценарий и Desktop Studio</strong></summary>

**AgentOS (`entity`)** — персональный ИИ-ассистент, который живёт на вашем компьютере: единый диалог и память в **терминале** и **[Desktop Studio (Esquadra)](desktop/README.md)**, работа с **локальными папками**, личный журнал **`PILOT LOG`**, задачи **`aos/tasks`**, отслеживание файлов и фоновые воркеры (при желании можно дополнительно подключить [Telegram](#telegram)). Для старта не нужны сервер или аккаунт GitHub.

**Где вводить команды:** в терминале Linux. На Windows сначала [установите WSL2 с Ubuntu](https://learn.microsoft.com/ru-ru/windows/wsl/install), затем откройте **Ubuntu** через меню «Пуск» (не PowerShell).

**1. Установите `entity` одной командой:**

```bash
curl -fsSL https://raw.githubusercontent.com/bertigerr/AOS/main/install.sh | sh
```

[Установщик](install.sh) при необходимости сам поставит `uv` и Python 3.12. Если Ubuntu пишет `curl: command not found`, выполните `sudo apt update && sudo apt install curl openssl` и повторите команду.

**2. Откройте новый терминал** и запустите:

```bash
entity
```

**3. Подключите модель (на русском, без ручного поиска Model ID):**

- **1 — Войти через ChatGPT (без API-ключа):** откройте ссылку из терминала в браузере, подтвердите **AgentOS** и нажмите Enter (выберется модель по умолчанию) или введите номер. Нужны OpenSSL 3 и подходящий тариф ChatGPT.
- **2, 3 или 4 — API OpenAI, Anthropic (Claude) или Google Gemini:** выберите готовую модель нажатием Enter (или введите номер / свой ID) и вставьте ключ в скрытое поле — ссылка на страницу создания ключа сразу покажется в терминале. Ключ сохранится локально в приватном файле (`0600`).

**4. Знакомство за минуту:** выберите язык и пол стрелками ←/→, имя латиницей до 8 символов (например `Eva-Lyn`, или оставьте пустым) и при желании ответьте на 5 коротких вопросов. Нажмите **«Сохранить и начать знакомство»** — Entity сразу представится с учётом вашего профиля. Поменять настройки можно в любой момент командой `/settings`.

**5. Что попробовать сразу (то, чего нет в обычном браузерном чате):**

- **Личный `PILOT LOG`:** напишите *«Запиши идею в PILOT LOG: раз в неделю собирать итоги по проекту и отслеживать изменения в файле решений»* — запись сразу ляжет в ваш локальный Markdown-журнал (`entity log list`), и Entity сможет искать по нему в следующих сессиях.
- **Задачи и командная работа:** `entity tasks create "..."` или превращение записи из журнала в задачу через `entity tasks from-log <id>`.
- **Локальные папки и Desktop HUD:** подключите рабочую папку через `entity workbench mount <путь>`, чтобы Entity читал ваши файлы без копипасты, запустите `entity up` для фоновых вотчеров/воркеров или откройте **[Desktop Studio](desktop/README.md)** — панорамный интерфейс с вкладками `CHAT`, `TASKS` и `PILOT LOG`.

Для выхода введите `/quit`. **Завтра просто введите `entity`** из любой папки. Повторная настройка — `entity setup`.

История и настройки хранятся локально в `~/.agentos`, сообщения передаются выбранному ИИ-провайдеру. Версия экспериментальная — начните без критичных личных документов и паролей.

</details>

## Updates and rollback

For `install.sh` installations, interactive chat/setup checks GitHub for a new stable version in the background at most once a day. Set `ENTITY_NO_UPDATE_CHECK=1` to disable this. It never installs automatically. Older installations without `entity update` need one more run of `install.sh` first.

```bash
entity update --check           # check only, no installation
entity update                   # latest stable GitHub Release, never downgrade automatically
entity update --version 0.2.3   # example: a specific published release
entity update --channel dev     # explicitly install the current main commit
entity update --rollback        # previous installation, keep current history
```

Stop all Entity processes first and restart them afterwards. The installation is shared by your profiles. Only the selected home (`--home` or `AGENTOS_HOME`) is locked, backed up and migrated. Entity keeps one private copy of the previous tool and that home's SQLite database in `~/.local/share/entity/previous`. Failed installation or migration triggers recovery. Settings, secrets and workbenches stay in place. If the previous version cannot read the new schema, `entity update --rollback --restore-db` **replaces the database with its pre-update snapshot**, discarding newer history from the active profile. It cannot undo external actions. Keep independent backups.

**Обновление:** `entity update --check` только проверяет версию. Закройте все процессы Entity, выполните `entity update` и запустите Entity снова. Если стабильного релиза ещё нет, переход на `main` возможен только явно: `entity update --channel dev`. Команда `entity update --rollback` сохраняет текущую историю. Флаг `--restore-db` дополнительно возвращает БД к снимку до обновления — более поздние записи исчезнут из активного профиля.

## API key setup

To avoid storing a key on disk, run `entity init` instead of the wizard. Open `~/.agentos/kernel.toml`. Under `[root]`, set `provider` to `anthropic`, `openai_compat` or `gemini` and `model` to a model available to your account. Keep `api_key_ref = "env://AGENTOS_ROOT_API_KEY"`. In Bash, enter the key at the hidden prompt, not in the file or chat:

```bash
read -rsp 'API key: ' AGENTOS_ROOT_API_KEY; echo
export AGENTOS_ROOT_API_KEY
```

Repeat this in each new terminal that needs the key. AgentOS does not load dotenv files. A `file://` reference to a private file is also supported. Use HTTPS for remote providers. Run `entity chat` to start.

## Advanced setup

The rest of this guide is optional for basic chat. AgentOS is designed for **one trusted user**. It requires SQLite 3.35+ with FTS5 and a local filesystem with flock and WAL. Isolated CLI workers require Linux bubblewrap.

### Web dashboard and developer tools (source checkout)

For Mission Control, use a checkout instead of the standalone CLI:

```bash
git clone https://github.com/bertigerr/AOS.git
cd AOS
uv sync --frozen
.venv/bin/entity
```

Once connected, exit chat with `/quit`, then
start **`.venv/bin/entity up --mission`** instead of a separate service. Open
`http://127.0.0.1:7700` with the session token in the home's `runtime/mission.token`.
See [Mission Control, Continuity, memory and P3 setup](toolbox/README.md) for
enrollment, first recovery, opt-in schedules and scope grants. No upload or
model call is needed to open the dashboard. The compact wheel alone does not
include operator Userland.

[Forge](scripts/forge/README.md) is development tooling, not a kernel task
or a release dependency. Exercise its two-round offline recovery pilot with
`.venv/bin/python -m scripts.forge demo "$(mktemp -d)/repo" --continuity`.
Synthetic review results are not live-model approval or permission to merge.

## Install

**Alternative: install from a built wheel.** Skip this if you followed the quick start.

The `agentos` distribution provides the `entity` Python module (`python -m entity`), the `entity` CLI and the `entity-ctl` worker bridge. When upgrading, update service commands and workbench scripts that use `agentos` or `agentos-ctl`. The home directory and `AGENTOS_HOME` are unchanged.

From the directory containing the release files, verify the checksums, then install into a dedicated environment.

```bash
sha256sum -c SHA256SUMS
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --no-index --no-deps ./agentos-0.2.0rc1-py3-none-any.whl
entity --version
entity init
```

On a new home, choose **one** way to connect ROOT: an [API key](#api-key-setup) or [Continue with ChatGPT](#continue-with-chatgpt-preview). `entity init` shows the key pages and checks `PATH` for optional clients. It does not launch them or import Pi, Codex, Claude Code or Google credentials. An unconfigured `diagnose` reports a blocker; connect a provider before starting chat or the service.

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

## First task

Create a private workbench outside the node home. This example uses a text-only model worker. It sends its brief to the configured provider and cannot read workbench files or invoke skills.

```bash
demo="$(mktemp -d)"
printf '%s\n' '[workbench]' 'id = "demo"' 'default_profile = "text_only"' > "$demo/workbench.toml"
printf '%s\n' 'Waiting for a decision' > "$demo/decision.txt"
entity workbench mount "$demo"
```

This text-only worker requires an [API key](#api-key-setup); ChatGPT plan sign-in alone does not cover it. Start the service in the terminal where you set the key:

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

## Bug reports / Сообщить об ошибке

Type `/bug Chat freezes after /rotate` on **one line** in the interactive terminal chat or run `entity bug "Chat freezes after /rotate"`. This sends your description and basic diagnostics through Cloudflare to the project's private GitHub inbox by default and prints the issue number. No GitHub account required. Omit secrets. Use `/bug --local description` to skip delivery. A copy remains in `$AGENTOS_HOME/reports/` even if delivery is unconfirmed; there are no automatic retries.

В чате терминала напишите одной строкой `/bug Чат завис после /rotate`. Описание и базовая диагностика сразу отправятся через Cloudflare в приватный репозиторий проекта на GitHub. В ответ получите номер отчёта. Не указывайте секреты. Для черновика без отправки: `/bug --local описание`.

Set `AGENTOS_BUG_URL` to your own endpoint or to an **empty string** to disable delivery. Unsetting it restores the project inbox. The optional GitHub link shown with `--local` contains the draft in the URL and targets a public issue form. Review before opening. Для отключения отправки задайте `export AGENTOS_BUG_URL=''`. Ссылка в режиме `--local` содержит текст отчёта и ведёт на публичную форму GitHub.

**Optional logs / Если попросили логи:** `/bug --logs Чат завис` или `entity bug --logs "Чат завис"`. Only times, IDs and statuses of up to 10 recent runs are added. Добавятся только время, идентификаторы и статусы последних 10 запусков. Переписка и `verbose.jsonl` не прикладываются.

### Crash reports / Отчёты о сбоях

Off by default. Opt in during first-run setup or in standalone `/settings → Crash reports`. This is separate from `/bug`. Only unexpected programming errors escaping a CLI command are eligible. Entity sends the exception class, Entity module/function/line, version, OS family and Python version. No exception message, traceback, file path, chat, logs or stable user ID. Network services still see connection metadata. Changing the inbox requires fresh consent for that destination. Failed reports are not retried. Repeated failures are grouped by version and code location in open private issues; simultaneous requests can race, so counts are approximate.

Автоотчёты по умолчанию выключены. Включение и отключение — при первом запуске или в локальном чате через `/settings → Отчёты о сбоях`. Отправляются только тип необработанной ошибки, модуль, функция, номер строки, версии Entity и Python и тип ОС. Переписка, файлы, пути, логи и текст ошибки не отправляются. Обычные ошибки доступа, сети и конфигурации не считаются сбоями. После смены адреса нужно отдельно разрешить отправку на новый адрес.

### Operator: serverless inbox (Cloudflare Workers → private GitHub Issues)

[Deployment guide / Инструкция по запуску](deploy/bug-inbox/README.md). No VPS or custom domain required. The Worker returns the private issue number, not a public link. The GitHub token belongs only in Worker secrets, never in the client.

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

With the demo mounted, the following works without an API key. Only the local service needs to be running.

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

## Worker configuration and approval

See the [hands-on guide to custom tools, Agent Skills and MCP (Russian)](toolbox/TOOLS.md) for a disposable workbench, broker permissions, a local MCP stdio example and removal steps. MCP clients run outside the kernel; there is no automatic MCP or Skill registration in ROOT.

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
- **Data.** Keep secrets in the configured credential directory. Review data before mounting it. Model prompts, tool results and approved notification text may leave the machine. Logs, task copies, SQLite and snapshots are local plaintext. Restrict service output and backups, monitor disk usage and archive old tasks deliberately.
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

## Offline recovery drill (source checkout)

Use the matching checkout and Python environment. Stop **all writers**, including `entity up`, clients and workbench editors. This cold-only utility requires a node that has started at least once (`runtime/kernel.lock` and `active_epoch.json`). For a legacy node without a lock, or a lost JSONL suffix, first independently stop all writers and duplicate the complete home including SQLite sidecars. Run `scripts/continuity.py prepare-copy --stopped-copy DUPLICATE` via the matching Python environment **only on that disposable duplicate**. This creates a lock there, migrates schema and repairs only an exact prefix against SQLite, retaining the old mirror. It produces no restore receipt. Never infer quiescence from a missing lock. The snapshot command takes the owner lock without editing the node. A live owner, changing inputs, a partial rotation or a mismatch between SQLite and the JSONL history aborts the snapshot.

```bash
# Choose a private directory on a trusted local filesystem outside nodes, mounts and Git.
private_dir="$(mktemp -d)"
.venv/bin/python scripts/continuity.py snapshot "$AGENTOS_HOME" "$private_dir/copy" --workbench demo
.venv/bin/python scripts/continuity.py verify "$private_dir/copy"
.venv/bin/python scripts/continuity.py restore "$private_dir/copy" "$private_dir/drill"
```

Set `AGENTOS_HOME` explicitly for this example. Repeat `--workbench ID` for each reviewed mount, or omit it to include no external trees. Both destinations must be new or empty. `written` means a snapshot was published; `verified` checks its exact file set, SHA-256 hashes, engine version, SQLite integrity and history. Only `restored` means the MMU also rebuilt the frozen context in `drill/home/` without starting a service. Compare the `snapshot_id` on each receipt. `drill/recovery.json` records that drill, not a result for future snapshots.

This is **private plaintext**, not an authenticated export or a full machine backup. Use only your own trusted snapshots. Keep credentials and recovery keys separately; never embed them in documents, source or logs. The copy retains identity and its revisions, state, history, epoch archives, memory files, task briefs, inboxes, results, traces and staged skills. It omits Git internals, task work and scratch directories, credential directories, dotenv files, referenced key files, prior capsules and runtime caches. Review other files before opting in a workbench.

For legacy, operator-curated attachments only (not verified worker results), inspect for sensitive data and explicitly copy only that file into the node's `runtime/staging/artifacts/<task_id>/` before capture. The folder is included in backups but is neither executed nor mounted into workers. Do not copy entire working directories. Preserve separate Git history independently.

Recovery uses an inert configuration without channel credentials, endpoints, harnesses, mounts or grants. Selected workbenches stay detached under `drill/workbenches/`. Worker tokens and resumable sessions are removed. Unfinished tasks are interrupted; pending events, deliveries and watches are held, not replayed. Inspect uncertain operations before configuring a new owner. Never point a running service at the snapshot or replace the live home with a drill.

### Portable encrypted capsule

The optional operator script `scripts/capsule.py` uses **OpenSSL 3** (CMS, AES-256-GCM and RSA-OAEP with SHA-256); it adds no Python dependencies. Use a separate RSA recovery key per node and a verified public X.509 certificate in PEM format. Keep two protected copies of the private key off the node and out of the backup store. Only the certificate is needed to pack. No upload is performed.

```bash
# Use the snapshot_id printed by the trusted snapshot or verify command, not one supplied by storage.
python3 scripts/capsule.py pack "$private_dir/copy" "$private_dir/node.cms" \
  --cert "$RECOVERY_CERT" --snapshot-id "$SNAPSHOT_ID"

# On an offline recovery machine, use a trusted copy of this one script and an owner-only PEM key.
python3 -I -S scripts/capsule.py unpack node.cms recovered \
  --key "$RECOVERY_KEY" --sha256 "$TRUSTED_SHA256"
```

Keep the `sha256` printed by `pack` **independently** of the encrypted file. The certificate is public: encryption does not prove who created the capsule. The reader requires the trusted digest and a successful OpenSSL authentication check before extraction. It refuses to overwrite an existing destination. No installed AOS, provider or original checkout is needed to read the documents. Opening a capsule is not a successful context drill.

Inside are `RECOVERY.md`, `manifest.json`, `checksums.sha256`, the detached `snapshot/` and matching `engine/` sources. Snapshot format 2 pins the actual Python modules; a changed checkout fails packaging. Original format 1 snapshots still support verification and drills but require a new capture for packaging. Capsule format 1 is a gzip-compressed tar archive inside binary CMS. If the reader is unavailable, compare the encrypted file with the trusted digest, then run `openssl cms -decrypt -binary -inform DER -in node.cms -inkey "$RECOVERY_KEY" -out private.tar.gz` in a private directory. **Discard any output on failure.** Only on success extract to an empty directory and run `sha256sum -c checksums.sha256` there. Review the enclosed source before using it for a drill.

## Development and release verification

Documentation-only changes need no tests. Otherwise run only the affected checks locally, for example `.venv/bin/pytest tests/test_init_and_db.py` for initialization changes. Pushes and pull requests with non-documentation changes run the repository clean-room check.

The full verification below is **only for an explicit request from the project owner**. It can also be started manually in GitHub Actions → Test and package → Run workflow.

Keep the kernel small and stdlib-only. Clean-room checks cover the Git index, tracked edits and the release wheel.

```bash
uv sync --frozen --python 3.12
.venv/bin/ruff check .
.venv/bin/mypy --strict src tests scripts toolbox
.venv/bin/pytest -v -rs
uv build --out-dir dist
.venv/bin/python scripts/verify_release.py dist
```

For stable updates, publish the verified `agentos-X.Y.Z-py3-none-any.whl` and `SHA256SUMS` together on the GitHub Release tagged `vX.Y.Z`. The updater checks the wheel against this manifest; dev builds use a pinned GitHub commit instead.

The release check installs the wheel offline in a temporary environment, compares the seeded templates, runs a deterministic worker and verifier through the installed service and emits `SHA256SUMS`. Run the namespace test on a Linux host with bubblewrap and user namespaces enabled. A skipped isolation test leaves that host unverified.

Apache-2.0. See [LICENSE](LICENSE).
