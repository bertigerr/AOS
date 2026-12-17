import {ReactNode, useEffect, useMemo, useState} from 'react';
import {
  Activity, CheckSquare, Clock, Cpu, Folder, Gauge, Globe, Plus, Radio, RefreshCw,
  Rocket, RotateCcw, Search, Settings2, StickyNote, Terminal, Trash2, Wifi, WifiOff, X,
} from 'lucide-react';
import {
  CockpitSettings, Message, PanelSize, PluginId, SessionTask, Telemetry, WingSide,
} from '../bridge';
import {DesktopPerf} from '../telemetry';

export type CockpitContext = {
  cockpit: CockpitSettings;
  messages: Message[];
  telemetry?: Telemetry;
  perf: DesktopPerf;
  tasks: SessionTask[];
  note: string;
  noteSaved: boolean;
  busy: boolean;
  probing: boolean;
  launchStatus: string;
  onNoteChange: (val: string) => void;
  onJumpToMessage: (index: number) => void;
  onAddTask: (text: string) => void;
  onToggleTask: (id: string) => void;
  onDeleteTask: (id: string) => void;
  onRotate: () => void;
  onProbeLlm: () => void;
  onRefresh: () => void;
  onToggleMirror: () => void;
  onLaunchTool: (tool: 'browser' | 'terminal') => void;
  onFocusMode: () => void;
  onOpenAdmin: () => void;
};

export type PluginSpec = {
  id: PluginId;
  code: string;
  title: string;
  category: 'Навигация' | 'Ядро и LLM' | 'Система' | 'Действия';
  description: string;
  defaultSide: WingSide;
  defaultSize: PanelSize;
  icon: ReactNode;
  render: (ctx: CockpitContext, size: PanelSize) => ReactNode;
};

function shortTime(ts?: string): string {
  if (!ts) return '';
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
}

function SegBar({pct, segments = 16, warn = false}: {pct: number; segments?: number; warn?: boolean}) {
  const clamped = Math.max(0, Math.min(100, pct));
  return (
    <div className="seg-bar" aria-label={`${Math.round(clamped)}%`}>
      {Array.from({length: segments}, (_, i) => (
        <i key={i} className={i * 100 < segments * clamped ? (warn ? 'filled hot' : 'filled') : ''}/>
      ))}
    </div>
  );
}

function ClockPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const conn = ctx.telemetry?.connection;
  return (
    <div className={`plug-clock size-${size}`}>
      <div className="clock-top">
        <time>{now.toLocaleTimeString('en-GB', size === 's' ? {hour: '2-digit', minute: '2-digit'} : undefined)}</time>
        <span className={`link-pill ${conn || 'offline'}`}>
          <i/>{conn === 'service' ? 'SERVICE' : conn === 'local' ? 'LOCAL' : 'SYNC'}
        </span>
      </div>
      {size !== 's' && (
        <small>{now.toLocaleDateString('ru-RU', {weekday: 'short', day: '2-digit', month: 'short', year: 'numeric'})}</small>
      )}
    </div>
  );
}

function SearchPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [query, setQuery] = useState('');
  const limit = size === 's' ? 4 : size === 'm' ? 10 : 24;
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    const indexed = ctx.messages.map((m, index) => ({m, index}));
    const list = q
      ? indexed.filter(({m}) => m.text.toLowerCase().includes(q))
      : indexed.filter(({m}) => m.role === 'user');
    return list.slice(-limit).reverse();
  }, [ctx.messages, query, limit]);

  return (
    <div className={`plug-search size-${size}`}>
      <div className="hud-search-box">
        <Search size={13}/>
        <input
          aria-label="Поиск по истории"
          placeholder="Фильтр сообщений…"
          value={query}
          onChange={e => setQuery(e.target.value)}
        />
        {query && (
          <button type="button" className="mini-clear" aria-label="Очистить поиск" onClick={() => setQuery('')}>
            <X size={13}/>
          </button>
        )}
      </div>
      <div className="jump-list">
        {matches.length === 0 && <small>{query ? 'Совпадений нет.' : 'Здесь появятся сообщения диалога.'}</small>}
        {matches.map(({m, index}) => (
          <button type="button" className="jump" key={`${m.id ?? index}`} onClick={() => ctx.onJumpToMessage(index)}>
            <span className="jump-meta">
              <em>{m.role === 'user' ? 'ВЫ' : 'ENTITY'}</em>
              {m.channel === 'telegram' && <b className="chan-tg">TG</b>}
              {m.ts && <span>{shortTime(m.ts)}</span>}
            </span>
            <span className="jump-text">{m.text}</span>
          </button>
        ))}
      </div>
    </div>
  );
}

function LlmLinkPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [confirmRotate, setConfirmRotate] = useState(false);
  const t = ctx.telemetry;
  if (!t) return <small>Ожидание данных ядра…</small>;

  const link = t.llm_link;
  const online = Boolean(link?.configured && link?.reachable !== false);
  const ctxPct = Math.max(0, Math.min(100, t.ctx_pct));
  const ctxWarn = Boolean(t.hard_oom || t.soft_rotate_due || ctxPct >= 75);

  return (
    <div className={`plug-llm size-${size}`}>
      <div className="llm-status-row">
        <span className={`llm-badge ${online ? 'ok' : 'down'}`}>
          {online ? <Wifi size={12}/> : <WifiOff size={12}/>}
          {link ? (
            !link.configured ? 'NO KEY / AUTH'
              : link.reachable === true ? `ONLINE${link.latency_ms ? ` · ${link.latency_ms}ms` : ''}`
              : link.reachable === false ? 'UNREACHABLE'
              : 'CONFIGURED'
          ) : 'READY'}
        </span>
        <button
          type="button"
          className="mini-action"
          disabled={ctx.busy || ctx.probing}
          onClick={e => { e.stopPropagation(); ctx.onProbeLlm(); }}
          title="Проверить доступность LLM-сервера (без траты токенов)"
        >
          <RefreshCw size={11} className={ctx.probing ? 'spin' : ''}/> Тест
        </button>
      </div>

      <div className="meta-pairs">
        <span><em>MODEL</em> {t.provider} / {t.model}</span>
        {size !== 's' && link && <span><em>HOST</em> {link.endpoint} ({link.auth})</span>}
      </div>

      <div className="vitals-row">
        <div><small>EPOCH</small><b>#{t.epoch_id}</b></div>
        <div><small>CONTEXT</small><b>{ctxPct.toFixed(0)}%</b></div>
        <div><small>KV HIT</small><b>{t.kv_hit_pct === null ? 'N/A' : `${t.kv_hit_pct}%`}</b></div>
      </div>
      <SegBar pct={ctxPct} segments={18} warn={ctxWarn}/>

      {size !== 's' && (
        <div className="vitals-actions">
          {!confirmRotate ? (
            <button
              type="button"
              className="hud-btn"
              disabled={ctx.busy}
              onClick={e => { e.stopPropagation(); setConfirmRotate(true); }}
            >
              <RotateCcw size={12}/> Rotate Epoch
            </button>
          ) : (
            <div className="confirm-row">
              <button
                type="button"
                className="hud-btn danger"
                disabled={ctx.busy}
                onClick={e => { e.stopPropagation(); setConfirmRotate(false); ctx.onRotate(); }}
              >
                Подтвердить
              </button>
              <button type="button" className="hud-btn" onClick={e => { e.stopPropagation(); setConfirmRotate(false); }}>
                Отмена
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ResourcesPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const r = ctx.telemetry?.resources;
  const p = ctx.perf;
  const cpu = r?.cpu_pct ?? 0;
  const mem = r?.mem_pct ?? 0;
  const disk = r?.disk_pct ?? 0;

  return (
    <div className={`plug-res size-${size}`}>
      <div className="res-metric">
        <div className="res-head">
          <span>CPU ({r?.cores ?? '…'} cores)</span>
          <b>{r?.cpu_pct !== null && r?.cpu_pct !== undefined ? `${r.cpu_pct}%` : 'N/A'}</b>
        </div>
        <SegBar pct={cpu} segments={16} warn={cpu >= 85}/>
      </div>

      <div className="res-metric">
        <div className="res-head">
          <span>RAM {r?.mem_used_gb !== null && r?.mem_total_gb !== null && r ? `(${r.mem_used_gb}/${r.mem_total_gb} GB)` : ''}</span>
          <b>{r?.mem_pct !== null && r?.mem_pct !== undefined ? `${r.mem_pct}%` : 'N/A'}</b>
        </div>
        <SegBar pct={mem} segments={16} warn={mem >= 85}/>
      </div>

      {size !== 's' && (
        <div className="res-metric">
          <div className="res-head">
            <span>DISK {r?.disk_free_gb !== null && r ? `(свободно ${r.disk_free_gb} GB)` : ''}</span>
            <b>{r?.disk_pct !== null && r?.disk_pct !== undefined ? `${r.disk_pct}%` : 'N/A'}</b>
          </div>
          <SegBar pct={disk} segments={16} warn={disk >= 90}/>
        </div>
      )}

      <div className="desktop-perf-strip" aria-label="Телеметрия Desktop">
        <span className="perf-tag"><Gauge size={11}/> UI</span>
        <span><em>FPS</em> {p.fps ?? '…'}</span>
        <span><em>IPC</em> {p.lastIpcMs !== null ? `${p.lastIpcMs}ms` : '…'}</span>
        {size !== 's' && <span><em>BOOT</em> {p.bootMs !== null ? `${p.bootMs}ms` : '…'}</span>}
        {size === 'l' && r?.load_1m !== null && r && <span><em>LOAD</em> {r.load_1m}</span>}
        <span className="perf-log" title={ctx.telemetry?.telemetry_log || 'logs/desktop-telemetry.jsonl'}>LOG ON</span>
      </div>
    </div>
  );
}

function LauncherPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  return (
    <div className={`plug-launcher size-${size}`}>
      <div className="launcher-grid">
        <button type="button" className="hud-btn launch-tile" onClick={() => ctx.onLaunchTool('browser')}>
          <Globe size={15}/>
          <span>Браузер</span>
        </button>
        <button type="button" className="hud-btn launch-tile" onClick={() => ctx.onLaunchTool('terminal')}>
          <Terminal size={15}/>
          <span>Терминал</span>
        </button>
        {size !== 's' && <>
          <button type="button" className="hud-btn launch-tile" onClick={ctx.onRefresh} disabled={ctx.busy}>
            <RefreshCw size={14}/>
            <span>Синхр.</span>
          </button>
          <button type="button" className="hud-btn launch-tile" onClick={ctx.onOpenAdmin}>
            <Settings2 size={14}/>
            <span>Admin</span>
          </button>
        </>}
      </div>
      {ctx.launchStatus && <small className="launch-note">{ctx.launchStatus}</small>}
      {size === 'l' && <small>Allowlist-запуск через Rust Tauri (без shell-инъекций из UI).</small>}
    </div>
  );
}

function TasksPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [draftTask, setDraftTask] = useState('');
  const done = ctx.tasks.filter(t => t.done).length;
  const pct = ctx.tasks.length ? (done / ctx.tasks.length) * 100 : 0;

  return (
    <div className={`plug-tasks size-${size}`}>
      <div className="res-head">
        <span>ВЫПОЛНЕНО</span>
        <b>{done} / {ctx.tasks.length}</b>
      </div>
      <SegBar pct={pct} segments={14}/>
      {ctx.telemetry?.cards.length ? (
        <div className="kernel-cards">
          <small>KERNEL TASK CARDS</small>
          {ctx.telemetry.cards.map(c => (
            <div className="kcard" key={c.task}>
              <b>{c.task} <em>{c.status}</em></b>
              {size !== 's' && <small>{c.next_step || c.goal}</small>}
            </div>
          ))}
        </div>
      ) : null}
      <form className="task-form" onSubmit={e => {
        e.preventDefault();
        if (draftTask.trim()) { ctx.onAddTask(draftTask.trim()); setDraftTask(''); }
      }}>
        <input
          aria-label="Новая задача"
          placeholder="Добавить задачу…"
          value={draftTask}
          onChange={e => setDraftTask(e.target.value)}
        />
        <button type="submit" disabled={!draftTask.trim()} aria-label="Добавить задачу"><Plus size={14}/></button>
      </form>
      <div className="task-list">
        {ctx.tasks.map(t => (
          <div className="task-item" key={t.id}>
            <label>
              <input type="checkbox" checked={t.done} onChange={() => ctx.onToggleTask(t.id)}/>
              <span>{t.text}</span>
            </label>
            <button type="button" className="task-del" aria-label={`Удалить ${t.text}`} onClick={() => ctx.onDeleteTask(t.id)}>
              <Trash2 size={12}/>
            </button>
          </div>
        ))}
        {!ctx.tasks.length && <small>Список задач пилота (сохраняется локально).</small>}
      </div>
    </div>
  );
}

function ChannelsPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const t = ctx.telemetry;
  const tgCount = ctx.messages.filter(m => m.channel === 'telegram').length;
  const cliCount = ctx.messages.length - tgCount;
  return (
    <div className={`plug-channels size-${size}`}>
      <div className="meta-pairs">
        <span><em>RUNTIME</em> {t ? (t.connection === 'service' ? 'BG SERVICE (LIVE SYNC)' : 'LOCAL OWNER') : 'OFFLINE'}</span>
        <span><em>TELEGRAM</em> <Radio size={12}/> {t?.telegram ? 'ENABLED' : 'OFF'}</span>
        {size !== 's' && <span><em>HISTORY</em> Desktop {cliCount} · TG {tgCount}</span>}
      </div>
      {t?.telegram && (
        <button
          type="button"
          className={`hud-btn ${ctx.cockpit.mirrorToTelegram ? 'primary' : ''}`}
          onClick={ctx.onToggleMirror}
        >
          <Radio size={13}/> Mirror to TG: {ctx.cockpit.mirrorToTelegram ? 'ON' : 'OFF'}
        </button>
      )}
    </div>
  );
}

export const PLUGINS: PluginSpec[] = [
  {
    id: 'clock',
    code: '01',
    title: 'Часы и связь',
    category: 'Навигация',
    description: 'Локальное время, дата и статус подключения к сервису Entity.',
    defaultSide: 'left',
    defaultSize: 's',
    icon: <Clock size={14}/>,
    render: (ctx, size) => <ClockPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'search',
    code: '02',
    title: 'Память и поиск',
    category: 'Навигация',
    description: 'Живой поиск по истории диалога (Desktop + Telegram) с прыжком к сообщению.',
    defaultSide: 'left',
    defaultSize: 'm',
    icon: <Search size={14}/>,
    render: (ctx, size) => <SearchPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'note',
    code: '03',
    title: 'Заметка пилота',
    category: 'Навигация',
    description: 'Локальный черновик в окне. Хранится в браузере и не передаётся Entity.',
    defaultSide: 'left',
    defaultSize: 'm',
    icon: <StickyNote size={14}/>,
    render: (ctx, size) => (
      <div className={`plug-note size-${size}`}>
        <textarea
          aria-label="Личная заметка"
          value={ctx.note}
          onChange={e => ctx.onNoteChange(e.target.value)}
          placeholder="Мысли, планы, черновики…"
        />
        <small>{ctx.noteSaved ? 'Сохранено локально · не отправляется Entity' : 'Ошибка сохранения.'}</small>
      </div>
    ),
  },
  {
    id: 'mounts',
    code: '04',
    title: 'Workbenches',
    category: 'Навигация',
    description: 'Реальные смонтированные рабочие папки из kernel.toml.',
    defaultSide: 'left',
    defaultSize: 's',
    icon: <Folder size={14}/>,
    render: (ctx) => ctx.telemetry?.mounts.length ? (
      <div className="chip-grid">
        {ctx.telemetry.mounts.map(m => <span className="hud-chip" key={m}>{m}</span>)}
      </div>
    ) : <small>Нет смонтированных workbenches.</small>,
  },
  {
    id: 'llm_link',
    code: '05',
    title: 'LLM и Ядро',
    category: 'Ядро и LLM',
    description: 'Подключение к LLM, тест доступности без траты токенов, Epoch, Context %, KV Hit и ротация.',
    defaultSide: 'right',
    defaultSize: 'm',
    icon: <Cpu size={14}/>,
    render: (ctx, size) => <LlmLinkPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'resources',
    code: '06',
    title: 'Ресурсы и FPS',
    category: 'Система',
    description: 'Реальные CPU, RAM, Disk хоста и живая телеметрия Desktop (FPS, IPC ms, Boot, лог).',
    defaultSide: 'right',
    defaultSize: 'm',
    icon: <Gauge size={14}/>,
    render: (ctx, size) => <ResourcesPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'launcher',
    code: '07',
    title: 'Пульт запуска',
    category: 'Действия',
    description: 'Быстрый безопасный запуск браузера, терминала, синхронизации и Admin.',
    defaultSide: 'left',
    defaultSize: 'm',
    icon: <Rocket size={14}/>,
    render: (ctx, size) => <LauncherPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'workers',
    code: '08',
    title: 'Воркеры ядра',
    category: 'Ядро и LLM',
    description: 'Живой список фоновых процессов из proc_table.',
    defaultSide: 'right',
    defaultSize: 's',
    icon: <Activity size={14}/>,
    render: (ctx) => ctx.telemetry?.workers.length ? (
      <div className="worker-list">
        {ctx.telemetry.workers.map(w => (
          <div className={`worker-row state-${w.state.toLowerCase()}`} key={w.pid}>
            <b>{w.pid}</b>
            <span>{w.harness} · {w.workbench}</span>
            <em>{w.state}</em>
          </div>
        ))}
      </div>
    ) : <small>STANDBY // Нет активных воркеров.</small>,
  },
  {
    id: 'tasks',
    code: '09',
    title: 'Задачи пилота',
    category: 'Действия',
    description: 'Реальные task_cards из ядра + локальный список задач с прогрессом.',
    defaultSide: 'right',
    defaultSize: 'm',
    icon: <CheckSquare size={14}/>,
    render: (ctx, size) => <TasksPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'channels',
    code: '10',
    title: 'Каналы и Telegram',
    category: 'Система',
    description: 'Состояние сервиса, счётчик сообщений CLI/TG и переключатель Mirror to TG.',
    defaultSide: 'right',
    defaultSize: 's',
    icon: <Radio size={14}/>,
    render: (ctx, size) => <ChannelsPlugin ctx={ctx} size={size}/>,
  },
];

export const PLUGIN_MAP = Object.fromEntries(PLUGINS.map(p => [p.id, p])) as Record<PluginId, PluginSpec>;
