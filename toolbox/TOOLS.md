# Как подключить инструмент к AOS

Начните с того, **где должен исполняться код**. Для скрипта, которому достаточно файлов задачи, не нужны ни MCP, ни доступ к хосту.

| Задача | Как подключить | Где выполняется |
| --- | --- | --- |
| Детерминированная команда над копией проекта | `harnesses` + `profiles` в `kernel.toml` | Воркер, по умолчанию `bwrap` без сети |
| Инструкция для CLI-агента (Agent Skill) | `skills/<имя>/SKILL.md` и указатель в `AGENTS.md` верстака | Читает совместимый CLI или сам агент по указанию |
| Скрипт с доступом к данным хоста, сети или ключам | Разрешение `broker_skills` + `agentos-ctl run-skill` | Отдельный процесс **на хосте** |
| Общий инструмент из `toolbox/` | То же + `toolbox.allow` верстака | Брокер на хосте, состояние раздельно |
| Уже есть MCP-сервер | MCP-клиент вашего воркера либо узкий адаптер в одном skill | Там, где запущен клиент; [рабочий пример](#mcp) ниже |

**Граница версии 0.2.0rc1.** ROOT не импортирует плагины, `SKILL.md` или схемы MCP автоматически. У него нет `run_skill` и реестра `mcpServers`. ROOT может прочитать инструкцию через `fs_read` и при работающем `agentos up` выбрать профиль через `proc_spawn`. Оператор может обойтись без модели: `agentos submit`. Профиль `text_only` (`native_lite`) не запускает команды и не видит файлов.

**Когда действительно менять ядро?** Только если нужен новый системный вызов ROOT, а не инструмент конкретного проекта. В `src/agentos/daemon.py` у такого вызова есть схема `ToolSpec`, условия доступности в `KernelRuntime.active_tools()` и обработчик `_execute_syscall()`. Схема не заменяет проверку разрешений при исполнении. Потребуются тесты разрешения и отказа, учёт возможных эффектов и лимитов. Для скриптов, Skills и MCP ниже менять Python-код AOS не нужно.

## 1. Самописный инструмент и Skill: проверка без модели

Нужны Linux с работающими user namespaces, `bwrap`, `/usr/bin/python3` 3.12+ и установленный `agentos` в `PATH`. Откройте **новый терминал**. Все изменения ниже — в новой временной ноде. Блоки выполняются один раз и по порядку. Не подставляйте рабочую ноду.

```bash
umask 077
demo=$(mktemp -d)
export AGENTOS_HOME="$demo/node"
wb="$demo/bench"
agentos init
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
agentos workbench mount "$wb"
agentos workbench list
printf 'Home for the client terminal: %s\n' "$AGENTOS_HOME"
agentos up
```

Во **втором терминале** с тем же `agentos` задайте `export AGENTOS_HOME=...` с напечатанным путём. Для этой проверки не нужен ключ модели. `diagnose` без ключа сообщит о блокировке ROOT-чата, что не мешает офлайн-воркеру.

```bash
agentos submit tools-demo 'check direct worker'
agentos ps
# Подставьте pid из submit; дождитесь DONE.
agentos result task_0001
```

Ожидается `words=2`. Без `verifier_cmd` это **unverified**: AOS проверила код выхода и наличие текста, а не его смысл. `submit` подтверждает запуск, не успех. `result` читает сохранённый результат. Рабочая копия — `$AGENTOS_HOME/runtime/tasks/<pid>/work/`, она не сливается в исходник.

**Как заменить пример своим инструментом:** задайте собственный `cmd` как массив argv. Рабочий каталог — корень копии проекта. В примере вход фиксирован для сравнения трёх способов вызова. Текст `submit` не подставляется автоматически. Для реальных данных читайте известный файл из копии или передавайте отдельным аргументом `"{prompt}"` — это **весь** бриф с инструкциями и служебными полями, а не чистая строка пользователя. Не подставляйте его в shell. Печатайте текст или NDJSON с полем `result` (строка); ошибки — ненулевым кодом. Сырые JSON-события стороннего CLI могут требовать нормализатора. Для повторяемой проверки добавьте [верификатор](../README.md#worker-configuration-and-approval).

**Если вы скачали Agent Skill:** проверьте лицензию, `SKILL.md`, все скрипты и требуемые программы. Сохраните каталог с его `scripts/`, `references/` и `assets/`. Укажите относительный путь в `AGENTS.md`, если клиент ищет навыки в другом месте. Манифест с `name` и `description` — [инструкция для клиента](https://agentskills.io/specification), не разрешение на выполнение. Правила автопоиска зависят от клиента. Для чисто текстового навыка ни скрипт, ни брокер не нужны.

## 2. Вызов через брокер

Только если коду нужен хост. В первом терминале остановите **демон примера** через Ctrl+C. Сохраните переменные `demo`, `wb` и `AGENTOS_HOME`. В примере проверим тот же скрипт с тем же входом, не выдавая настоящих ключей.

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
cmd = ["agentos-ctl", "run-skill", "word-count", "--", "hello pilot"]
[profiles.broker_count]
harness = "broker_count"
timeout_sec = 30
TOML
agentos up
```

Во втором терминале: `agentos submit tools-demo 'check broker' --profile broker_count`, затем `agentos ps` и `agentos result task_0002` с фактическим ID. Результат снова `words=2`. `agentos-ctl` работает **внутри CLI-воркера**, не из обычной консоли. Сокет и временную авторизацию передаёт AOS. Вызов идёт в брокер, а не в модель.

### Контракт и разрешения

- В существующем `kernel.toml` дополняйте массив `broker_skills` в секции `[security]`, не создавайте дубликат таблицы. Запись `"tools-demo/word-count"` разрешает вызов **любому CLI-воркеру этого верстака**, а не одному профилю.
- Источник кода — оригинал `<верстак>/skills/word-count/`, не копия задачи. Брокер ищет по порядку `scripts/word-count.py`, `scripts/word_count.py`, `scripts/run.py`, `run.py`, `scripts/run.sh`, `run.sh`, затем единственный `.py` или `.sh` в `scripts/`. Для предсказуемости оставьте одну точку входа. `SKILL.md` не требуется для поиска скрипта. Рабочий каталог — каталог точки входа. Python запускается интерпретатором AOS, `.sh` — Bash.
- Для общего кода в **исходной установке** положите каталог в `toolbox/word-count/` в корне checkout. В `workbench.toml` дополнительно нужны `[toolbox]` и `allow = ["word-count"]`. Одноимённый локальный каталог **имеет приоритет**: уберите совпадение перед проверкой общего навыка. В wheel общий `toolbox/` не входит. При пересборке индекса `toolbox/*/SKILL.md` даёт ROOT список **имён**, а не инструкции или право запуска. В репозитории допустимы только Apache-2.0, MIT и BSD зависимости.
- У скрипта на хосте `WORKBENCH_RUNTIME` указывает на `<верстак>/.runtime/`. В песочнице воркера это временный `/scratch`. Не храните ключи в этих каталогах. Если нужно, положите `NAME=value` в приватный файл `<верстак>/.creds/` вне Git. Брокер передаёт скрипту переменные **всего** каталога учётных данных верстака. Для разных уровней доверия разделяйте верстаки. Не передавайте ключи в брифе, argv или ответе. Очистка известных значений не защищает от вредоносного кода.
- Брокер принимает до 64 аргументов, по умолчанию ждёт до 60 с и ограничивает объединённый stdout/stderr до 16 000 символов плюс отметка об обрезке. Возвращайте короткий результат. Проверяйте вход, фиксируйте допустимые операции и адреса в коде. Не давайте модели произвольный URL, команду или путь к файлу хоста. Не помещайте необратимые действия в автоматически повторяемую задачу.

## MCP

[Model Context Protocol](https://modelcontextprotocol.io/specification) описывает общение клиента и сервера, а не формат `SKILL.md`. Выберите один путь:

1. **CLI уже умеет MCP.** Зарегистрируйте сервер в конфигурации именно этого клиента, доступной в его среде запуска. Для stdio укажите программу и массив аргументов, для Streamable HTTP — URL и способ авторизации. Убедитесь, что клиент видит нужный метод через `tools/list`, затем вызовите его на известном входе через `tools/call`. Не путайте MCP JSON-RPC с NDJSON результата AOS. `bwrap` не наследует домашний каталог с настройками, бинарники из `~/.local` или сеть хоста. Локальный stdio-сервер должен быть доступен **внутри** песочницы. Для сетевого сервера или ключей используйте следующий путь, а не отключение изоляции.
2. **Одна повторяемая операция.** Превратите её в брокерный skill: `воркер → agentos-ctl → проверенный адаптер на хосте → MCP-сервер → короткий результат`. Клиент, его SDK и конфигурация живут отдельно от AOS. Ни весь каталог методов, ни секреты в контекст ROOT не добавляются.

### Пример: реальный локальный MCP по stdio

Остановите демон примера. Этот **необязательный** блок использует официальный Python SDK `mcp==2.0.0` в отдельном окружении. Установка SDK требует локального кэша пакетов или доступа к реестру. Не устанавливайте SDK в `.venv` AOS. Сам вызов работает без сети и модели. Здесь нужен `uv`; для полностью локальной установки из прогретого кэша задайте `UV_OFFLINE=1` в окружении.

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

Сначала убедитесь, что напечатано `words=2`. Теперь свяжите этот клиент с AOS. В демонстрационной структуре каталог скрипта — `$demo/bench/skills/mcp-count/`. В реальной установке используйте фиксированные пути к проверенному интерпретатору и адаптеру вне верстака.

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
cmd = ["agentos-ctl", "run-skill", "mcp-count", "--", "hello pilot"]
[profiles.mcp_count]
harness = "mcp_count"
timeout_sec = 30
TOML
agentos up
```

Во втором терминале: `agentos submit tools-demo 'check MCP' --profile mcp_count` → `agentos ps` → `agentos result task_0003` с фактическим ID. Ожидается `words=2`. Остановите демон примера и закройте временные терминалы. Для своего сервера замените фиксированный запуск в `StdioServerParameters`, имя метода, схему аргументов и проверку ответа. Для HTTP нужен соответствующий транспорт SDK вместо `stdio_client`. Не передавайте серверу всё окружение брокера.

## Что проверить перед пилотом

| Симптом | Проверка |
| --- | --- |
| ROOT не знает о новом верстаке | Повторите `agentos workbench mount <путь>` для пересборки `index.md`, перезапустите владельца после изменения конфигурации и выполните `/rotate` в чате. Сам перезапуск не меняет замороженный префикс. Приватные навыки не перечисляются автоматически — укажите путь и профиль в `AGENTS.md` или брифе. |
| `missing or disabled` / `not found` | Проверьте имя профиля, `enabled`, `cmd[0]` и путь **в песочнице**. `agentos diagnose` видит только хост. Наличие `bwrap` ещё не означает, что разрешены user namespaces. |
| `skill not authorized by node` / `not permitted by toolbox.allow` | Проверьте пару `id/имя` в настройках ноды, разрешение общего навыка в манифесте и приоритет локального каталога. Перезапустите владельца после правок. |
| `No enforceable maximum` | Строгий бюджет блокирует внешние CLI и брокерные вызовы без гарантированной верхней границы. Не объявляйте их бесплатными для обхода политики. |
| Нет полезного ответа | Посмотрите `agentos result <pid>`, код выхода, текстовый `result` и проверку контракта. `runtime/tasks/<pid>/trace.jsonl` хранит метаданные CLI, а не полный stdout. `--verbose` описывает ход ROOT, не внутренности MCP. |

**Отключение:** остановите новые запуски, дождитесь завершения активных задач, остановите владельца, отзовите `id/имя` в `broker_skills`, уберите `allow` и отключите соответствующий harness (`enabled = false`). Отзыв брокера не запрещает чтение и запуск обычного кода в рабочей копии. При необходимости уберите сам каталог и отзовите доступ у внешнего сервера. Обновите индекс при изменении манифеста, затем перезапустите и проверьте отказ на безопасном входе.

**Из реальной рутины в skill:** после 2–3 повторов сохраните ID задач, входы без секретов и ожидаемые результаты. Подготовьте `SKILL.md` и скрипт в `$AGENTOS_HOME/runtime/staging/skills/<имя>/`, проверьте на этих примерах и просмотрите diff. Перенос в `skills/` верстака и выдача разрешений пока ручные. При новом сбое сохраните кейс и передайте его диагностическому воркеру, а не повторяйте внешний эффект вслепую.
