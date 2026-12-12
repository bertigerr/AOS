# AgentOS: Операционная система для долгоживущих ИИ-ассистентов

> **Файл:** `ARCHITECTURE.md`  
> **Версия спецификации:** 2.0 (Декабрь 2026)  
> **Лицензия ядра и базового тулбокса:** Apache-2.0  
> **Стек Ядра:** Python 3.12+ (`stdlib-only`, Zero Runtime Dependencies, `< 3 000 LoC`)  
> **Парадигма:** Unix-подход (`Stateless LLM CPU` + `Deterministic OS Kernel` + `Pluggable Workbenches`)

---

## Контракт выпуска 0.1.0

Для версии 0.1.0 этот раздел и [README](README.md) определяют фактическое поведение. Ниже сохранена целевая архитектура следующих этапов.

* Один владелец ноды держит flock. Сервис `agentos up` принимает локальные запросы через SQLite и обслуживает Telegram. Разовая консоль без сервиса не запускает воркеров.
* В `src/agentos/` остаются ядро, контракты и контроль полномочий. В `src/agentos_adapters/` живут интерфейсы оператора и HTTP-клиент провайдеров. Оба пакета поставляются в одном wheel. Тесты ограничивают ядро 2999 строками, весь Python-код поставки 4499 строками.
* Задача получает отфильтрованную копию. Ссылки на исходный Git-репозиторий отсутствуют. Команду проверки задаёт только манифест. Воркеры CLI по умолчанию используют изоляцию bubblewrap без сети. Локальное выполнение и каждый навык брокера требуют явной настройки владельца. Текстовый native_lite выполняет запрос к провайдеру ноды без инструментов.
* Переход состояния процесса и уведомление фиксируются одной транзакцией. Сервис обрабатывает события по отдельности. Поле target сохраняет исходного получателя, result_body хранит очищенный ответ. Модель читает его через proc_ctl с действием result. Доставка доступна при отказе модели. Таблица deliveries хранит прогресс отправки и время подтверждения.
* Состояние DISPATCHING обозначает границу возможного эффекта. После сбоя неопределённые операции требуют проверки оператора. Восстановление помечает потерянные процессы INTERRUPTED и не запускает их автоматически. Повтор возможен на границе приёма сообщения внешним транспортом и локальной записи подтверждения.
* Запрос ROOT о согласии останавливает всю группу вызовов. Оператор может сбросить запрос без выполнения. Для воркера решение связано с хешем ревизии и дедлайном. Оно разрешает только возобновление воркера. Публикация и управление полномочиями внешних систем остаются за пределами этого релиза.
* Из этапа 3 реализованы одноразовые наблюдения за небольшими локальными файлами. Таблица watches хранит исходный снимок, причину ожидания, решение, следующий шаг и время проверки независимо от эпохи. Веб-панель, гибридная память и внешние триггеры остаются в плане. Из этапа 4 реализована только часть изоляции.

## 0. Манифест и архитектурные инварианты

Большинство агентных фреймворков устаревают с каждым выходом новой модели, потому что зашивают в код **когнитивную оркестрацию** (жесткие графы переходов, роли «Агент-А → Агент-Б → Ревьюер», слепую автообрезку контекста). Согласно *Горькому уроку* (Sutton’s Bitter Lesson), то, что служит костылем для слабой модели, становится клеткой для сильной.

**AgentOS** строит не «оркестратор мыслей», а **минималистичную операционную систему вокруг модели**, опираясь на 8 жестких инвариантов:

1. **Код Ядра < 3 000 строк и Zero Runtime Dependencies.** Демон супервизора (`agentosd`), CLI (`agentos`) и мост песочницы (`agentos-ctl`) пишутся на чистом Python 3.12+ с использованием только стандартной библиотеки (`asyncio`, `sqlite3`, `tomllib`, `urllib`, `http.server`, `subprocess`). Система стартует на любой залоченной корпоративной WSL/Linux/macOS машине без `pip install`, компиляции `.so`-расширений и `node_modules`.
2. **Вечной LLM-сессии не существует.** Любой вызов модели — чистая stateless-функция. Непрерывность личности, памяти и фоновых задач живет на диске и в детерминированном процессе-супервизоре.
3. **Принцип «Консоль и Картриджи» (Apache-2.0 Engine vs. Private Workbenches).** Публичный репозиторий `agent-os` содержит только стерильный код Ядра, встроенную Zero-Build веб-админку и базовый `toolbox/`. Все данные оператора живут в `~/.agentos/`, а предметные домены (**Workbenches** — рабочий репозиторий компании, личные проекты, здоровье, хобби) монтируются из внешних папок со своими независимыми Git-репозиториями.
4. **Неизменяемость префикса (KV-Cache First).** Внутри одной рабочей эпохи начало контекста заморожено байт-в-байт. Никаких мутаций системного промпта на каждом шаге. Целевой `KV-cache hit rate` главной сессии > 90%.
5. **Прямой LLM API для `ROOT`, декларативные CLI-харнессы для Воркеров.** Главная сессия работает напрямую с LLM API (включая внутренние корпоративные LLM-шлюзы через `base_url`) ради 100%-го контроля над KV-кэшем и личностью (`SOUL` + `PILOT`). Фоновые воркеры запускаются как изолированные процессы ОС через декларативно настраиваемые CLI-агенты (`pi`, `claude`, `codex`, `agy` и любые другие), нативно читающие `AGENTS.md` и `SKILL.md`.
6. **Передача по ссылке и стерильность воркеров.** `ROOT` носит личность, но никогда не читает «грязную кухню» фоновых задач (стектрейсы, дампы, десятки попыток). Воркеры не получают `SOUL.md`, делают черновую работу в песочнице и возвращают в `ROOT` только 3 строки итога и путь к `result.md`.
7. **Обучение через компиляцию траекторий и Оракулы.** Дорогой поиск (`Explore`) дистиллируется либо в навыки (`SKILL.md` + скрипт), либо в факты среды (`AGENTS.md`) и детерминированные авто-верификаторы (`verifier_cmd`), физически не дающие воркеру сдать результат уровня «3 из 5».
8. **Out-of-Process изоляция секретов.** Секреты из папки `.creds/` верстака никогда не попадают в файловую систему, переменные окружения или память процесса воркера. Вызов приватных скиллов с кредами идет через Unix-сокет демона `agentosd`, возвращающего воркеру уже очищенный скраббером `stdout/stderr`.

---

## 1. Топология системы

### 1.1. Физически разделенные Ноды (Работа vs. Личный контур)

Сетевая физика соблюдается без компромиссов: рабочий и личный контуры **никогда не связываются общими туннелями**. Один и тот же open-source движок `agent-os` разворачивается как две полностью независимые ноды, каждая из которых сама раздает свой интерфейс (Same-Origin, ноль проблем с CORS / Mixed Content):

```text
  ЛИЧНЫЙ КОНТУР (Дом / Смартфон)                   РАБОЧИЙ КОНТУР (Корп. ноутбук / WSL)
┌─────────────────────────────────┐              ┌───────────────────────────────────────┐
│ Смартфон / Личный ноутбук       │              │ Локальный терминал и браузер          │
│ • Telegram-бот (пуши + апрувы)  │   ФИЗИЧЕСКАЯ │ • CLI: `agentos chat` / `agentos ps`  │
│ • Браузер по Tailscale (:7700)  │     СТЕНА    │ • Браузер: http://127.0.0.1:7700      │
└───────────────┬─────────────────┘   (НЕТ СЕТИ) └───────────────────┬───────────────────┘
                │                                                    │
                ▼                                                    ▼
┌─────────────────────────────────┐              ┌───────────────────────────────────────┐
│         PERSONAL NODE           │              │               WORK NODE               │
│  (Домашний мини-ПК / Ноутбук)   │              │     (Только 127.0.0.1 + Корп. VPN)    │
├─────────────────────────────────┤              ├───────────────────────────────────────┤
│ • ROOT API: Облако / OpenRouter │              │ • ROOT API: Корп. LLM-шлюз (base_url) │
│ • Харнессы: pi, claude, agy     │              │ • Харнессы: claude, codex, pi, agy    │
│ • Верстаки (Личный Git):        │              │ • Верстак (Внутренний корп. Git):     │
│   - personal, health, hobby     │              │   - acme-corp (+ скрытый .creds/)     │
└─────────────────────────────────┘              └───────────────────────────────────────┘
```

### 1.2. Внутренняя архитектура одной Ноды

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│ USERLAND («ОБВЕС» — текстовые файлы, скрипты и внешние верстаки)            │
│  • Идентичность ноды:       ~/.agentos/identity/{SOUL.md, USER.md (PILOT)}  │
│  • Общий Тулбокс (RO код):  agent-os/toolbox/{pdf-reader, browser, search}  │
│  • Внешние Верстаки:        <mount_path>/{workbench.toml, state.md, skills/}│
├─────────────────────────────────────────────────────────────────────────────┤
│ SYSCALLS & DECLARATIVE HARNESS RUNNERS                                      │
│  • Syscalls для ROOT:  bash | mem_search | proc_spawn | proc_ctl |          │
│                        state_update | session_rotate | escalate             │
│  • Шаблоны Воркеров:   pi | claude_code | codex | agy | custom_cli          │
├─────────────────────────────────────────────────────────────────────────────┤
│ KERNEL (`agentosd` — Python 3.12 stdlib asyncio daemon, < 3 000 LoC)        │
│  1. Gateway & Event Loop   (CLI/HTTP+SSE/Telegram входы, очередь P0..P3)    │
│  2. Epoch & Prefix MMU     (Сборка KV-префикса, телеметрия, OOM-ротация)    │
│  3. Process Manager        (PCB-таблица, квоты, git worktrees, verifiers)   │
│  4. Memory & Index Engine  (SQLite FTS5 + Pure-Python Vector / sqlite-vec)  │
│  5. Secret Broker & Sandbox(Out-of-process запуск скиллов с .creds, Egress) │
├─────────────────────────────────────────────────────────────────────────────┤
│ COMPUTE («ЖЕЛЕЗО»)                                                          │
│  • ROOT:    Прямой HTTP-клиент (`anthropic` | `openai_compat` | `gemini`)   │
│  • Workers: Изолированные подпроцессы ОС (подписки, корп-шлюз, local vLLM)  │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Трехконтурная файловая структура

```text
КОНТУР 1: ПУБЛИЧНЫЙ РЕПОЗИТОРИЙ ДВИЖКА — github.com/<org>/agent-os (Apache-2.0)
agent-os/
├── LICENSE                         # Apache-2.0
├── ARCHITECTURE.md                 # Данная спецификация (100% Clean-Room)
├── pyproject.toml                  # Python >= 3.12, dependencies = [] (Zero Runtime Deps!)
├── src/
│   └── agentos/
│       ├── __main__.py             # Точка входа `python -m agentos`
│       ├── cli.py                  # CLI: init, up, chat, workbench mount, ps, kill
│       ├── ctl.py                  # Sandbox-клиент `agentos-ctl` (run-skill, escalate)
│       ├── daemon.py               # Главный asyncio Event Loop + встроенный HTTP/SSE сервер
│       ├── telegram.py             # Опциональный Long-Polling адаптер на stdlib urllib
│       ├── llm.py                  # Stateless HTTP-клиент ROOT (base_url, anthropic, openai_compat)
│       ├── mmu.py                  # Сборщик префикса Эпохи, Cache Breakpoints, ротация
│       ├── procmgr.py              # Жизненный цикл воркеров, шаблоны CLI, verifier_cmd
│       ├── memory.py               # SQLite FTS5 + чистый Python dot-product (+ опц. sqlite-vec)
│       ├── sandbox.py              # Изоляция .creds, Out-of-Process брокер скиллов, скраббер
│       └── web/                    # Zero-Build Vanilla HTML/CSS/JS админка Mission Control
│           ├── index.html
│           ├── app.js
│           └── style.css
├── toolbox/                        # Стандартная библиотека общих скиллов (Apache-2.0 / MIT only!)
│   ├── pdf-reader/SKILL.md
│   ├── web-fetch/SKILL.md
│   ├── web-search/SKILL.md
│   └── browser/SKILL.md
└── templates/                      # Чистые шаблоны для `agentos init`
    ├── SOUL.example.md
    ├── PILOT.example.md
    ├── kernel.example.toml
    └── workbench.example.toml

──────────────────────────────────────────────────────────────────────────────

КОНТУР 2: ДОМАШНЯЯ ПАПКА НОДЫ — ~/.agentos/ (или $AGENTOS_HOME, строго вне репо!)
~/.agentos/
├── kernel.toml                     # Конфиг API, base_url, шаблоны CLI-харнессов, маунты
├── index.md                        # Автогенерируемая карта смонтированных верстаков
├── identity/                       # Под локальным Git (автокоммит при правке в Админке)
│   ├── SOUL.md                     # Поле SOUL: характер, голос, право на Pushback
│   └── USER.md                     # Поле PILOT: досье оператора, цели, контракты
├── global/
│   └── state.md                    # ЕДИНСТВЕННЫЙ state.md в префиксе ROOT (< 120 строк)
├── runtime/
│   ├── kernel.sqlite               # WAL БД: очереди, процессы, поисковый индекс
│   ├── sockets/                    # Unix-сокеты связи воркеров с демоном (<pid>.sock)
│   ├── staging/skills/             # Карантин новых скиллов до апрува человеком
│   └── tasks/task_0042/
│       ├── brief.md                # Чистое ТЗ + ссылка на строки ui_log.jsonl
│       ├── inbox.md                # Канал для живых корректировок (steering)
│       ├── result.md               # Итоговый артефакт воркера или крэш-дамп ядра
│       ├── trace.jsonl             # Сырой NDJSON-стрим шагов CLI-воркера
│       └── work/                   # Изолированная папка или git worktree задачи
└── logs/
    ├── ui_log.jsonl                # Вечная история диалога
    └── epochs/                     # Сырые архивы закрытых эпох (epoch_0014.jsonl)

──────────────────────────────────────────────────────────────────────────────

КОНТУР 3: ВНЕШНИЕ КАРТРИДЖИ-ВЕРСТАКИ (в любых папках диска, свои приватные Git!)
~/work/acme-workbench/              # Пример: клон из внутреннего корпоративного Git-сервера
├── workbench.toml                  # Манифест картриджа (права на toolbox, оракул, сеть)
├── state.md                        # Локальное состояние проекта (монтируется воркерам RO)
├── AGENTS.md                       # Карта приватной среды (стенды, флаги, сервисы)
├── verifiers/                      # Детерминированные скрипты приемки (verify_contract.sh)
├── skills/                         # Приватные навыки (например, trace-fetcher/)
├── workflows/                      # Регламенты и шаблоны команды
├── .creds/                         # Секреты верстака (СКРЫТЫ tmpfs от всех воркеров!)
└── .runtime/                       # Локальный стейт тулбокса (в .gitignore: browser-profile/)
```

---

## 3. Схема базы данных Ядра (`kernel.sqlite`)

Используется встроенный модуль Python `sqlite3` в режиме `PRAGMA journal_mode=WAL;`.

```sql
-- 1. Вечный журнал чата (независим от ротаций LLM-эпох)
CREATE TABLE ui_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    sender      TEXT NOT NULL,          -- 'user' | 'assistant' | 'system_notice'
    channel     TEXT NOT NULL,          -- 'cli' | 'web' | 'telegram'
    epoch_id    INTEGER NOT NULL,
    content     TEXT NOT NULL
);

-- 2. Приоритетная очередь событий перед Root-сессией (Event Multiplexer)
CREATE TABLE inbox_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    priority    INTEGER NOT NULL,       -- 0:Interrupt, 1:UserMsg, 2:WorkerIPC, 3:Cron/Webhook
    source      TEXT NOT NULL,          -- 'user' | 'task_0042' | 'cron:digest'
    event_type  TEXT NOT NULL,          -- 'message' | 'task_done' | 'task_blocked' | 'trigger'
    payload     TEXT NOT NULL,          -- Короткий JSON-конверт (артефакты передаются по ссылке)
    status      TEXT DEFAULT 'PENDING', -- 'PENDING' | 'PROCESSING' | 'DONE'
    created_at  TEXT NOT NULL
);

-- 3. Таблица процессов (Process Control Blocks — PCB)
CREATE TABLE proc_table (
    pid             TEXT PRIMARY KEY,   -- 'task_0042'
    auth_token      TEXT NOT NULL,      -- Одноразовый токен для авторизации в <pid>.sock
    parent_epoch    INTEGER NOT NULL,
    workbench       TEXT NOT NULL,      -- 'acme-corp' | 'personal' | 'health' | ...
    profile         TEXT NOT NULL,      -- 'heavy_arch' | 'surgical_code' | 'research' | 'lean'
    harness         TEXT NOT NULL,      -- 'claude_code' | 'codex' | 'pi' | 'agy' | 'native_lite'
    harness_sid     TEXT,               -- ID сессии CLI для продолжения (--resume / --continue)
    state           TEXT NOT NULL,      -- 'QUEUED'|'RUNNING'|'BLOCKED_QUESTION'|'BLOCKED_APPROVAL'|'VERIFYING'|'DONE'|'FAILED'|'KILLED'|'INTERRUPTED'
    sandbox_path    TEXT NOT NULL,
    brief_path      TEXT NOT NULL,
    result_path     TEXT,
    verifier_cmd    TEXT,
    depth           INTEGER DEFAULT 1,
    tokens_used     INTEGER DEFAULT 0,
    max_tokens      INTEGER NOT NULL,
    cost_usd        REAL DEFAULT 0.0,
    max_cost_usd    REAL NOT NULL,
    started_at      TEXT,
    deadline_at     TEXT NOT NULL,
    heartbeat_at    TEXT,
    blocked_reason  TEXT
);

-- 4. Перестраиваемый гибридный индекс памяти
-- По умолчанию работает на встроенном FTS5 (BM25) + чистом Python array('f') dot-product
-- по топ-кандидатам (0 бинарных зависимостей!). Расширение sqlite-vec подключается опционально.
CREATE TABLE memory_chunks (
    chunk_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    workbench   TEXT NOT NULL,          -- 'global' | 'acme-corp' | 'health' | ...
    source_path TEXT NOT NULL,
    line_start  INTEGER NOT NULL,
    line_end    INTEGER NOT NULL,
    content     TEXT NOT NULL,
    embedding   BLOB,                   -- Упакованный float32 массив (struct / array('f'))
    valid_from  TEXT NOT NULL,
    valid_until TEXT                    -- NULL, если факт актуален
);

CREATE VIRTUAL TABLE memory_fts USING fts5(
    content, workbench UNINDEXED, content='memory_chunks', content_rowid='chunk_id'
);
```

---

## 4. Механика Эпох, Двухуровневый `state.md` и KV-Cache MMU

### 4.1. Разделение `global/state.md` и `<workbench>/state.md` (Защита кэша)
Чтобы переключение разговора между разными доменами жизни и работы никогда не инвалидировало KV-кэш главной сессии, в системе действует строгое разделение двух типов файлов состояния:

1. **`~/.agentos/global/state.md` (Глобальная сводка Пилота, < 120 строк):**
   * **Единственный** `state.md`, который «запекается» в неизменяемую Зону Б префикса `ROOT` на старте эпохи. Хранит общую картину дня, список активных фоновых задач и короткие указатели на активные верстаки. Обновляется исключительно при смене эпохи (`session_rotate`).
2. **`<workbench_path>/state.md` (Локальное состояние конкретного верстака):**
   * Никогда не вставляется в префикс `ROOT` (Зоны А/Б).
   * Когда разговор заходит о конкретном проекте, `ROOT` подгружает `<workbench>/state.md` по требованию в растущий хвост (Зону В) и обновляет его атомарным системным вызовом `state_update(workbench, content)` (Single-Writer: воркерам запись в него запрещена).
   * При вызове `proc_spawn(workbench=...)` Ядро **автоматически** монтирует `<workbench>/state.md` (`Read-Only`) в контекст воркера рядом с `AGENTS.md`, чтобы исполнитель сразу видел актуальный контекст проекта.

### 4.2. Разметка контекстного буфера Эпохи `ROOT`

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ ЗОНА А: Статическое ядро (Токен 0 -> Cache Breakpoint #1) [IMMUTABLE]      │
│ • Системный промпт ядра (~250 слов: законы ОС, эпох и таблица syscalls)    │
│ • identity/SOUL.md + identity/USER.md (PILOT)                              │
│ • index.md (карта смонтированных верстаков + заголовки общего toolbox/)    │
├────────────────────────────────────────────────────────────────────────────┤
│ ЗОНА Б: Снимок старта эпохи (Cache Breakpoint #2) [IMMUTABLE]              │
│ • ~/.agentos/global/state.md (заморожен на момент старта Эпохи #N)         │
│ • Сырой хвост из последних 8 реплик ui_log.jsonl (бесшовность диалога)     │
├────────────────────────────────────────────────────────────────────────────┤
│ ЗОНА В: Динамический хвост эпохи [APPEND-ONLY]                             │
│ • Реплики, чтения <workbench>/state.md, вызовы syscalls, <inbox_events>    │
│ • Футер телеметрии ядра на каждом ходе:                                    │
│   [kernel: epoch=14 | ctx=61% | kv_hit=96% | running=task_0042(claude)]    │
└────────────────────────────────────────────────────────────────────────────┘
```

### 4.3. Три триггера Ротации Эпохи
1. **Штатная саморотация (`ctx >= 65%`):** на логической паузе модель вызывает `session_rotate(new_global_state_md)`.
2. **Истечение TTL кэша в простое (`idle > cache_ttl` при хвосте `> 30k токенов`):** перед новым утренним запросом ядро тихо сворачивает вчерашнюю эпоху, экономя на холодном prefill.
3. **Аварийный OOM-Killer (`ctx >= 90%`) или `Hot-Rotate` из Админки:** ядро временно оставляет доступным только инструмент `session_rotate`, форсирует сброс состояния и перезапускает эпоху.

---

## 5. Подсистема процессов и Декларативные Драйверы Воркеров

### 5.1. Поддержка любых CLI-агентов через шаблоны (`Pi`, `Claude Code`, `Codex`, `Agy`)
Ядро не хардкодит флаги конкретных вендоров в Python-коде. Любой установленный в системе CLI-агент описывается в `kernel.toml` декларативным шаблоном команды, возвращающим поток NDJSON / `stream-json` в `stdout`:

| Харнесс | Типовой шаблон запуска (Headless NDJSON) | Флаг продолжения | Типовая ниша в пуле |
| :--- | :--- | :--- | :--- |
| **`pi`** | `pi --print --json "{prompt}"` | `--continue` | Минимум накладных токенов (<1k), корп-шлюзы (`openai_compat`) и локальные модели (`Ollama`/`vLLM`). |
| **`claude_code`** | `claude -p "{prompt}" --output-format stream-json` | `--resume {sid}` | Тяжелая архитектура, глубокая навигация и рефакторинг больших репозиториев. |
| **`codex`** | `codex exec --json --full-auto "{prompt}"` | `exec resume {sid}` | Точечные хирургические патчи кода (`apply_patch`), быстрый Rust-рантайм. |
| **`agy`** | `agy -p "{prompt}" --output-format stream-json` | сессия / чекпоинт | Открытый веб-ресерч, мультимодальная аналитика, работа с большими документами (Antigravity CLI). |
| **`native_lite`** | Встроенный легкий цикл Ядра (через `llm.py`) | внутренний буфер | Быстрые бытовые задачи без поднятия внешнего CLI-процесса. |

### 5.2. Надзор Ядра над воркером
* **Сборка `brief.md` + защита от *Writer’s Ceiling*:** `ROOT` пишет сжатое ТЗ в `brief.md`, а Ядро дописывает ссылку `Source UI Log: logs/ui_log.jsonl (lines X..Y)`. В рабочую директорию (`git worktree`) монтируются `AGENTS.md` и `state.md` верстака (`Read-Only`), но **не** `SOUL.md`.
* **Контроль бюджета по NDJSON-потоку:** `procmgr.py` построчно читает `stdout` воркера, обновляет `tokens_used`, `cost_usd`, `harness_sid` и `heartbeat_at` в `proc_table` и пишет `trace.jsonl`. Пробой бюджета или дедлайна мгновенно гасит дерево процессов (`SIGTERM -> SIGKILL`).
* **Живой Steering (`inbox.md`) и Эскалация (`agentos-ctl`):** правки от `ROOT` дописываются в `inbox.md` (подхватываются хуками `PreToolUse` / расширениями или при следующем `--resume`). При неясности ТЗ воркер вызывает `agentos-ctl escalate --question "..."`, засыпая в статусе `BLOCKED_QUESTION` (`0 токенов/сек`).
* **Авто-возврат с Оракула (`VERIFYING`):** после выхода CLI-процесса с кодом `0` Ядро запускает `verifier_cmd` верстака. Если проверка упала (`exit != 0`), Ядро само перезапускает ту же сессию воркера (`resume_cmd` с подстановкой `{sid}`), передавая `stderr` тестов на доработку без участия `ROOT`.

---

## 6. Контракт Системных Вызовов (Syscalls для `ROOT`)

| Syscall | Доступ | Действие Ядра |
| :--- | :---: | :--- |
| `bash(cmd, workbench?, timeout?)` | Root / Native | Быстрые одношаговые команды чтения/проверки в песочнице без доступа к `.creds/`. |
| `mem_search(query, workbench?, from?, to?)` | Root / Worker | Гибридный поиск (FTS5 BM25 + Python dot-product / `sqlite-vec`) в рамках указанного верстака. |
| `proc_spawn(workbench, brief_path, profile?, verifier_cmd?)` | **Только Root** | Асинхронный старт изолированного воркера (`pi`/`claude`/`codex`/`agy`), возврат `pid` за 20 мс. |
| `proc_ctl(pid, action, payload?)` | **Только Root** | `status` | `steer` (дописать в `inbox.md`) | `resume` (ответ заблокированному воркеру) | `kill`. |
| `state_update(workbench, new_state_md)` | **Только Root** | Атомарное обновление локального `<workbench>/state.md` без трогания префикса текущей эпохи. |
| `session_rotate(new_global_state_md, note)` | **Только Root** | Атомарная запись `~/.agentos/global/state.md`, архивация эпохи и чистый перезапуск префикса. |
| `escalate(kind, message, diff_path?)` | Root / Worker | Пауза задачи: `question` → вопрос в Inbox `ROOT`; `approval` → запрос человеку в CLI / Web / Telegram. |

---

## 7. Общий `Toolbox` и Контракт Картриджа (`workbench.toml`)

### 7.1. Закон `/usr/bin` vs `/home` и Лицензионная гигиена
1. **Код — общий (`Read-Only`), Состояние — раздельное:** инструменты из `agent-os/toolbox/` получают переменную `WORKBENCH_RUNTIME=<workbench_path>/.runtime`. Например, `toolbox/browser` запускает Playwright строго с `--user-data-dir=$WORKBENCH_RUNTIME/browser-profile` — корпоративные SSO-куки из `acme-corp` и куки из личных верстаков физически изолированы.
2. **Белый список `toolbox.allow`:** верстак видит только явно разрешенные ему общие инструменты (исключает случайный слив внутренних имен сервисов в публичный `web-search`).
3. **Только Apache-2.0 / MIT / BSD зависимости в `toolbox/`:** запрещены любые `GPL / AGPL` пакеты (например, вместо AGPL `PyMuPDF` используются пермиссивные `pypdfium2`, `pypdf` или `markitdown`; для браузера — `Playwright` под Apache-2.0).

### 7.2. Пример манифеста верстака (`~/work/acme-workbench/workbench.toml`)
```toml
[workbench]
id = "acme-corp"
name = "ACME Platform Engineering"
default_profile = "heavy_arch"

[toolbox]
allow = ["pdf-reader", "browser"]           # Публичный web-search на рабочем верстаке отключен

[verification]
verifier_cmd = "./verifiers/run_checks.sh"  # Обязательный авто-оракул приемки перед DONE

[security]
sandbox = "bwrap"                           # 'docker' | 'bwrap' | 'local'
secrets_dir = ".creds"                      # Перекрывается tmpfs; доступ только через брокер ядра!
egress_allowlist = [
    "git.acme.internal",
    "traces.acme.internal",
    "tickets.acme.internal",
    "llm-gateway.acme.internal"
]
```

---

## 8. Контур самообучения (`Explore -> Distill -> Exploit`) и Личность (`SOUL` / `PILOT`)

### 8.1. Дистилляция траекторий без переобучения промптов
По итогам тяжелых задач воркер-постмортем разбирает `trace.jsonl` и компилирует опыт строго в три артефакта:
* **Повторяемый happy path → `SKILL.md` + скрипт** в карантин `~/.agentos/runtime/staging/skills/` (промоушен в `skills/` верстака только после `Approve Diff` человеком).
* **Локальные факты среды → `AGENTS.md`** верстака.
* **Причины недоработок («3 из 5») → исполняемые проверки в `verifiers/`**, блокирующие ранний выход следующих воркеров.

### 8.2. Идентичность (`SOUL` и `PILOT`)
* **`SOUL` (`~/.agentos/identity/SOUL.md`, < 35 строк):** голос ассистента, бан на RLHF-подхалимство, наличие собственного инженерного мнения и обязанность давать **Pushback**, если Пилот предлагает хрупкий костыль.
* **`PILOT` (`~/.agentos/identity/USER.md`):** профиль оператора, цели и рабочие контракты. Предложения агента по обновлению `PILOT` проходят через `Pending Diff` апрув.

---

## 9. Брокер секретов (Out-of-Process `.creds/`) и Сетевая защита

Внешние CLI-харнессы (`claude`, `codex`, `pi`, `agy`) сами исполняют свой внутренний `bash` и отправляют его вывод в облако LLM **до** того, как пишут лог в `stdout` демона `agentosd`. Поэтому фильтрация вывода самого CLI-харнесса бесполезна — секрет не должен попадать внутрь песочницы воркера вообще:

```text
┌─────────────────── Песочница Воркера (claude / codex / pi / agy) ───────────────────┐
│ • Папка .creds/ перекрыта пустым tmpfs; в переменных окружения (env) НОЛЬ секретов  │
│ • Воркер вызывает в шелле:                                                          │
│   $ agentos-ctl run-skill trace-fetcher --trace-id 98af12                           │
└──────────────────────────────────────────┬──────────────────────────────────────────┘
                                           │ RPC по Unix-сокету /runtime/sockets/<pid>.sock
                                           │ (+ проверка auth_token и прав верстака)
                                           ▼
┌─────────────────── Демон Ядра `agentosd` (ВНЕ памяти CLI-воркера!) ─────────────────┐
│ 1. Читает .creds/ верстака (при необходимости расшифровывая sops / git-crypt)       │
│ 2. Запускает scripts/fetch_trace.py в отдельном короткоживущем подпроцессе с кредами│
│ 3. Прогоняет весь stdout/stderr через детерминированный Secret Scrubber             │
│    (вырезает прямые, URL-encoded и base64 вхождения всех секретов -> ***REDACTED***)│
│ 4. Возвращает в Unix-сокет воркеру УЖЕ ОЧИЩЕННЫЙ результат                          │
└─────────────────────────────────────────────────────────────────────────────────────┘
```

Дополнительные рубежи защиты:
* **Сетевой `Default-Deny Egress`:** фильтрация по белому списку доменов (`egress_allowlist`) в сетевом неймспейсе песочницы (защита от эксфильтрации данных через `GET`-параметры URL).
* **Защита от `Stateful Delayed Prompt Injection`:** воркеры имеют `READ-ONLY` доступ к `state.md`, `AGENTS.md` и боевым `skills/`.

---

## 10. Интерфейсы оператора: CLI, Telegram-мост и Zero-Build `Mission Control`

Никаких тяжелых фронтенд-сборок (`npm`/`React`/`Vite`). Оператор взаимодействует с нодой тремя легкими способами:

1. **Консольный клиент `agentos chat` (доступен с первой минуты):**
   * Интерактивный терминальный REPL (`agentos chat`) и пакетный режим для пайпов (`git diff | agentos chat "Проверь миграцию"`).
2. **Встроенный Telegram-адаптер (для `Personal Node`):**
   * ~120 строк на стандартном `urllib.request` (Long Polling, 0 открытых портов наружу). Дает полноценный чат со смартфона, мгновенные пуш-уведомления о завершении фоновых воркеров и инлайн-кнопки `[Approve] / [Reject]` для карантина скиллов.
3. **Локальная веб-панель `Mission Control` (Zero-Build Vanilla HTML/CSS/JS на `:7700`):**
   * Раздается самим `agentosd` с того же origin (`http://127.0.0.1:7700` на рабочей ноде; `127.0.0.1` + IP Tailscale на личной ноде). Живые обновления идут через нативный браузерный **`EventSource` (Server-Sent Events)** + обычные `fetch POST` запросы (0 сторонних WebSocket-пакетов в Python).
   * **4 вкладки панели:**
     * `CHAT & INBOX` — лента `ui_log`, индикатор текущей эпохи (`ctx %`, `kv_hit %`) и карточки ожидающих апрувов.
     * `IDENTITY` — редакторы полей **`SOUL`** (`SOUL.md`) и **`PILOT`** (`USER.md`) со счетчиком токенов, просмотром `git log -p` и двумя режимами сохранения: **`Save (Next Epoch)`** (не сбрасывает текущий KV-кэш) и **`Save & Hot-Rotate`** (мгновенная пересборка эпохи).
     * `ENGINES` — настройка `ROOT` (`provider`, `base_url`, модель, ключ, тест попадания в кэш) и проверка статуса установленных бинарей воркеров (`pi`, `claude`, `codex`, `agy`).
     * `PROCESSES & QUARANTINE` — живая таблица `proc_table` (`[Steer]`, `[Pause]`, `[Kill]`), просмотр диффов новых скиллов из `/runtime/staging/skills/` и экономика кэша по верстакам.

---

## 11. Конфигурация Ноды (`~/.agentos/kernel.toml`) и CLI

### 11.1. Команды CLI
```bash
agentos init                                      # Создает ~/.agentos/ и проверяет бинари воркеров
agentos workbench mount ~/work/acme-workbench     # Монтирует внешний верстак по его workbench.toml
agentos up                                        # Запускает демон agentosd (REST/SSE :7700 + воркеры)
agentos chat                                      # Открывает консольный диалог с ROOT
agentos ps                                        # Таблица активных процессов и бюджетов
agentos kill task_0042                            # Мгновенное P0-убийство зависшего воркера
```

### 11.2. Пример `~/.agentos/kernel.toml` (с поддержкой корп-шлюзов `base_url` и `agy`)
```toml
[node]
name = "Workstation Node"
listen = "127.0.0.1:7700"               # На Personal Node можно указать IP интерфейса Tailscale
git_autocommit_identity = true

[channels.telegram]
enabled = false                         # Включается на Personal Node для доступа со смартфона
bot_token_ref = "env://AGENTOS_TG_TOKEN"
allowed_user_id = 123456789

[root]
# Поддерживаются: 'anthropic' | 'openai_compat' (корп-шлюзы, Qwen, DeepSeek, GLM, vLLM) | 'gemini'
provider = "anthropic"
base_url = "https://llm-gateway.acme.internal/anthropic"  # Пусто = дефолтный публичный эндпоинт
model = "claude-opus-5-5"
api_key_ref = "env://AGENTOS_ROOT_API_KEY"
cache_ttl_minutes = 60
rotate_soft_pct = 65
rotate_hard_oom_pct = 90
ui_tail_messages = 8

[supervisor]
max_concurrent_workers = 5
max_spawn_depth = 1

# Декларативные шаблоны CLI-харнессов (любой новый агент добавляется без правок кода Ядра)
[harnesses.pi]
enabled = true
cmd = ["pi", "--print", "--json", "{prompt}"]
resume_cmd = ["pi", "--continue", "--print", "--json", "{prompt}"]

[harnesses.claude_code]
enabled = true
cmd = ["claude", "-p", "{prompt}", "--output-format", "stream-json"]
resume_cmd = ["claude", "--resume", "{sid}", "-p", "{prompt}", "--output-format", "stream-json"]

[harnesses.codex]
enabled = true
cmd = ["codex", "exec", "--json", "--full-auto", "{prompt}"]
resume_cmd = ["codex", "exec", "resume", "{sid}", "--json", "{prompt}"]

[harnesses.agy]
enabled = true
cmd = ["agy", "-p", "{prompt}", "--output-format", "stream-json"]
resume_cmd = ["agy", "-p", "{prompt}", "--output-format", "stream-json"]

# Профили маршрутизации задач для proc_spawn
[profiles.heavy_arch]
harness = "claude_code"
max_cost_usd = 4.00
timeout_sec = 2400

[profiles.surgical_code]
harness = "codex"
max_cost_usd = 1.50
timeout_sec = 900

[profiles.research_docs]
harness = "agy"
max_cost_usd = 1.50
timeout_sec = 1800

[profiles.corp_gateway_lean]
harness = "pi"
base_url = "https://llm-gateway.acme.internal/v1"
model = "openai_compat/deepseek-v3-corp"
max_cost_usd = 0.50
timeout_sec = 1200

[mounts]
"acme-corp" = "~/work/acme-workbench"
```

---

## 12. Дорожная карта разработки (от Weekend MVP до Release v1.0)

* [x] **Этап 1: Чистое Ядро и Консольный / Telegram чат (Реальный Weekend MVP, ~800 строк Python)**
  * Реализовать `agentos init` (создание `~/.agentos/`, шаблонов `SOUL.md`, `USER.md`, `global/state.md` и `kernel.sqlite`).
  * Написать `llm.py` (поддержка `anthropic` и `openai_compat` с кастомным `base_url`) и `mmu.py` (сборка префикса Эпохи с Cache Breakpoints, телеметрия `ctx %` / `kv_hit %`, `session_rotate` и OOM на 90%).
  * Подключить первые вызовы `bash`, `state_update`, консольный `agentos chat` и опциональный `telegram.py` (stdlib Long Polling).
* [x] **Этап 2: Картриджи-Верстаки, CLI-Воркеры и Out-of-Process Брокер секретов**
  * Реализовать монтирование `workbench.toml`, таблицу `proc_table`, `proc_spawn` (с `git worktree` и подкладкой `<workbench>/state.md` + `AGENTS.md`) и `proc_ctl`.
  * Написать универсальный NDJSON-драйвер под шаблоны `[harnesses.*]` (`pi`, `claude_code`, `codex`, `agy`), автопроверку `verifier_cmd` через `resume_cmd` и утилиту `agentos-ctl` (`escalate` + безопасный запуск приватных скиллов `run-skill` с `.creds/` и скраббером на стороне `agentosd`).
* [ ] **Этап 3: Zero-Build `Mission Control` (:7700) и Гибридная Память**
  * Поднять встроенный HTTP + SSE сервер и статическую Vanilla HTML/JS админку (`CHAT`, `IDENTITY` [`SOUL` / `PILOT` + `Hot-Rotate`], `ENGINES`, `PROCESSES & QUARANTINE`).
  * Включить фоновый индексатор памяти (`sqlite3` FTS5 BM25 + чистый Python `array('f')` dot-product + опциональный `sqlite-vec`), syscall `mem_search` и локальный сокет внешних cron-триггеров.
* [ ] **Этап 4: Песочницы ОС и Базовый `Toolbox` (Публичный релиз v1.0 Apache-2.0)**
  * Обернуть воркеров в `bwrap` / `docker` с перекрытием `.creds/` через `tmpfs` и сетевым фильтром `egress_allowlist`; включить карантин `/runtime/staging/skills/` с UI/Telegram-апрувом диффов.
  * Укомплектовать `agent-os/toolbox/` пермиссивными базовыми скиллами (`pdf-reader`, `web-fetch`, `web-search`, `browser` с изоляцией `WORKBENCH_RUNTIME`) и открыть репозиторий под Apache-2.0.