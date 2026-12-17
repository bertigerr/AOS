import {ReactNode, useEffect, useMemo, useState} from 'react';
import {
  Activity, ArrowRight, BookOpen, CheckSquare, Clock, Cpu, Folder, Gauge, Globe, Plus, Radio,
  RefreshCw, Rocket, RotateCcw, Search, Settings2, Terminal, Users, Wifi, WifiOff, X,
} from 'lucide-react';
import {
  CockpitSettings, Message, PanelSize, PilotLogEntry, PilotLogKind, PluginId, Telemetry,
  WingSide, WorkspaceTask,
} from '../bridge';
import {DesktopPerf} from '../telemetry';
import {CyberContextGauge, CyberMiniBar, CyberSystemGauges} from './CyberSvg';

export type CockpitContext = {
  cockpit: CockpitSettings;
  messages: Message[];
  telemetry?: Telemetry;
  perf: DesktopPerf;
  tasks: WorkspaceTask[];
  logEntries: PilotLogEntry[];
  busy: boolean;
  probing: boolean;
  launchStatus: string;
  onQuickLog: (kind: PilotLogKind, text: string) => Promise<void>;
  onOpenPilotLog: () => void;
  onJumpToMessage: (index: number) => void;
  onQuickAddTask: (title: string) => Promise<void>;
  onToggleTaskDone: (task: WorkspaceTask) => Promise<void>;
  onOpenTask: (taskId?: string) => void;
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
        <span className={`link-dot ${conn || 'offline'}`}>
          <i/>{conn === 'service' ? 'SERVICE' : conn === 'local' ? 'LOCAL' : 'SYNC'}
        </span>
      </div>
      {size !== 's' && (
        <small className="clock-date">
          {now.toLocaleDateString('ru-RU', {weekday: 'short', day: '2-digit', month: 'short', year: 'numeric'})}
        </small>
      )}
    </div>
  );
}

function SearchPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [query, setQuery] = useState('');
  const limit = size === 's' ? 4 : size === 'm' ? 8 : 20;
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
          placeholder="Фильтр диалога…"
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
          <button type="button" className="jump-row" key={`${m.id ?? index}`} onClick={() => ctx.onJumpToMessage(index)}>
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

function PilotLogWidget({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [draftKind, setDraftKind] = useState<PilotLogKind>('idea');
  const [draftLog, setDraftLog] = useState('');
  const [saving, setSaving] = useState(false);
  const limit = size === 's' ? 2 : size === 'm' ? 4 : 8;

  return (
    <div className={`plug-pilot-log size-${size}`}>
      <div className="plug-subhead">
        <span>USERLAND JOURNAL</span>
        <button type="button" className="wing-open-btn" onClick={e => { e.stopPropagation(); ctx.onOpenPilotLog(); }}>
          {ctx.logEntries.length} <ArrowRight size={11}/>
        </button>
      </div>
      <form
        className="quick-log-form"
        onSubmit={async e => {
          e.preventDefault();
          const text = draftLog.trim();
          if (!text || saving) return;
          setSaving(true);
          try {
            await ctx.onQuickLog(draftKind, text);
            setDraftLog('');
          } finally {
            setSaving(false);
          }
        }}
      >
        <select aria-label="Тип записи PILOT LOG" value={draftKind} onChange={e => setDraftKind(e.target.value as PilotLogKind)}>
          <option value="idea">IDEA</option>
          <option value="problem">PROB</option>
          <option value="decision">DEC</option>
          <option value="note">NOTE</option>
          <option value="summary">SUM</option>
        </select>
        <input
          aria-label="Быстрая запись в PILOT LOG"
          placeholder="Идея, проблема или решение…"
          value={draftLog}
          onChange={e => setDraftLog(e.target.value)}
        />
        <button type="submit" disabled={saving || !draftLog.trim()} aria-label="Записать в PILOT LOG">
          <Plus size={13}/>
        </button>
      </form>
      <div className="mini-log-list">
        {ctx.logEntries.slice(0, limit).map(item => (
          <button
            type="button"
            className="mini-log-row"
            key={item.id}
            onClick={e => { e.stopPropagation(); ctx.onOpenPilotLog(); }}
          >
            <span className={`kind-badge ${item.kind}`}>{item.kind.toUpperCase()}</span>
            <span className="mini-log-title">{item.title}</span>
          </button>
        ))}
        {!ctx.logEntries.length && (
          <small>Скажите Entity «Запиши в pilot log…» или добавьте строку выше.</small>
        )}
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
        <span className={`llm-state ${online ? 'ok' : 'down'}`}>
          {online ? <Wifi size={12}/> : <WifiOff size={12}/>}
          {link ? (
            !link.configured ? 'NO AUTH'
              : link.reachable === true ? `ONLINE${link.latency_ms ? ` · ${link.latency_ms}ms` : ''}`
              : link.reachable === false ? 'UNREACHABLE'
              : 'CONFIGURED'
          ) : 'READY'}
        </span>
        <button
          type="button"
          className="hairline-btn"
          disabled={ctx.busy || ctx.probing}
          onClick={e => { e.stopPropagation(); ctx.onProbeLlm(); }}
          title="Проверить доступность LLM-сервера (без траты токенов)"
        >
          <RefreshCw size={11} className={ctx.probing ? 'spin' : ''}/> Тест
        </button>
      </div>

      <CyberContextGauge
        epochId={t.epoch_id}
        ctxPct={ctxPct}
        kvHitPct={t.kv_hit_pct}
        warn={ctxWarn}
      />

      <div className="meta-pairs">
        <span><em>MODEL</em> {t.provider} / {t.model}</span>
        {size !== 's' && link && <span><em>HOST</em> {link.endpoint} ({link.auth})</span>}
      </div>

      {size !== 's' && (
        <div className="vitals-actions">
          {!confirmRotate ? (
            <button
              type="button"
              className="hairline-btn"
              disabled={ctx.busy}
              onClick={e => { e.stopPropagation(); setConfirmRotate(true); }}
            >
              <RotateCcw size={11}/> Rotate Epoch
            </button>
          ) : (
            <div className="confirm-row">
              <button
                type="button"
                className="hairline-btn danger"
                disabled={ctx.busy}
                onClick={e => { e.stopPropagation(); setConfirmRotate(false); ctx.onRotate(); }}
              >
                Подтвердить
              </button>
              <button type="button" className="hairline-btn" onClick={e => { e.stopPropagation(); setConfirmRotate(false); }}>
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
  return (
    <CyberSystemGauges
      resources={ctx.telemetry?.resources}
      perf={ctx.perf}
      size={size}
      logPath={ctx.telemetry?.telemetry_log}
    />
  );
}

function LauncherPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  return (
    <div className={`plug-launcher size-${size}`}>
      <div className="launcher-grid">
        <button type="button" className="hairline-btn launch-tile" onClick={() => ctx.onLaunchTool('browser')}>
          <Globe size={14}/><span>Браузер</span>
        </button>
        <button type="button" className="hairline-btn launch-tile" onClick={() => ctx.onLaunchTool('terminal')}>
          <Terminal size={14}/><span>Терминал</span>
        </button>
        {size !== 's' && <>
          <button type="button" className="hairline-btn launch-tile" onClick={ctx.onRefresh} disabled={ctx.busy}>
            <RefreshCw size={13}/><span>Синхр.</span>
          </button>
          <button type="button" className="hairline-btn launch-tile" onClick={ctx.onOpenAdmin}>
            <Settings2 size={13}/><span>Admin</span>
          </button>
        </>}
      </div>
      {ctx.launchStatus && <small className="launch-note">{ctx.launchStatus}</small>}
    </div>
  );
}

function TasksPlugin({ctx, size}: {ctx: CockpitContext; size: PanelSize}) {
  const [draftTask, setDraftTask] = useState('');
  const [adding, setAdding] = useState(false);
  const openTasks = useMemo(
    () => ctx.tasks.filter(t => t.status !== 'done' && t.status !== 'cancelled'),
    [ctx.tasks],
  );
  const doneCount = ctx.tasks.filter(t => t.status === 'done').length;
  const pct = ctx.tasks.length ? (doneCount / ctx.tasks.length) * 100 : 0;
  const limit = size === 's' ? 3 : size === 'm' ? 6 : 12;

  return (
    <div className={`plug-tasks size-${size}`}>
      <div className="plug-subhead">
        <span>ВЫПОЛНЕНО {doneCount}/{ctx.tasks.length}</span>
        <button type="button" className="wing-open-btn" onClick={e => { e.stopPropagation(); ctx.onOpenTask(); }}>
          TASKS <ArrowRight size={11}/>
        </button>
      </div>
      <CyberMiniBar pct={pct} accent="cyan"/>

      {ctx.telemetry?.cards.length ? (
        <div className="kernel-cards">
          <small>KERNEL CARDS</small>
          {ctx.telemetry.cards.map(c => (
            <div className="kcard" key={c.task}>
              <b>{c.task} <em>{c.status}</em></b>
              {size !== 's' && <small>{c.next_step || c.goal}</small>}
            </div>
          ))}
        </div>
      ) : null}

      <form
        className="task-form"
        onSubmit={async e => {
          e.preventDefault();
          if (!draftTask.trim() || adding) return;
          setAdding(true);
          try {
            await ctx.onQuickAddTask(draftTask.trim());
            setDraftTask('');
          } finally {
            setAdding(false);
          }
        }}
      >
        <input
          aria-label="Новая задача"
          placeholder="Быстрая задача (Solo)…"
          value={draftTask}
          onChange={e => setDraftTask(e.target.value)}
        />
        <button type="submit" disabled={adding || !draftTask.trim()} aria-label="Добавить задачу">
          <Plus size={14}/>
        </button>
      </form>

      <div className="task-list">
        {openTasks.slice(0, limit).map(t => {
          const subDone = t.subtasks.filter(s => s.status === 'done').length;
          return (
            <div className="task-item ws-mini-task" key={t.id}>
              <input
                type="checkbox"
                aria-label={`Отметить ${t.title}`}
                checked={t.status === 'done'}
                onChange={() => void ctx.onToggleTaskDone(t)}
              />
              <button
                type="button"
                className="ws-mini-task-btn"
                onClick={e => { e.stopPropagation(); ctx.onOpenTask(t.id); }}
              >
                <span>{t.title}</span>
                <small>
                  {t.space.startsWith('team:') && <><Users size={10}/> {t.space.slice(5)} · </>}
                  {t.subtasks.length ? `куски ${subDone}/${t.subtasks.length}` : t.priority}
                  {t.unread_count > 0 ? ` · +${t.unread_count}` : ''}
                </small>
              </button>
            </div>
          );
        })}
        {!openTasks.length && <small>Нет открытых задач. Откройте TASKS для командного репо.</small>}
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
        <span><em>RUNTIME</em> {t ? (t.connection === 'service' ? 'BG SERVICE (LIVE)' : 'LOCAL OWNER') : 'OFFLINE'}</span>
        <span><em>TELEGRAM</em> <Radio size={11}/> {t?.telegram ? 'ENABLED' : 'OFF'}</span>
        {size !== 's' && <span><em>HISTORY</em> Desktop {cliCount} · TG {tgCount}</span>}
      </div>
      {t?.telegram && (
        <button
          type="button"
          className={`hairline-btn ${ctx.cockpit.mirrorToTelegram ? 'active' : ''}`}
          onClick={ctx.onToggleMirror}
        >
          <Radio size={12}/> Mirror to TG: {ctx.cockpit.mirrorToTelegram ? 'ON' : 'OFF'}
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
    icon: <Clock size={13}/>,
    render: (ctx, size) => <ClockPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'note',
    code: '02',
    title: 'PILOT LOG',
    category: 'Навигация',
    description: 'Быстрая запись и последние заметки из Userland PILOT LOG (общего с Entity).',
    defaultSide: 'left',
    defaultSize: 'm',
    icon: <BookOpen size={13}/>,
    render: (ctx, size) => <PilotLogWidget ctx={ctx} size={size}/>,
  },
  {
    id: 'search',
    code: '03',
    title: 'Память и поиск',
    category: 'Навигация',
    description: 'Живой поиск по истории диалога (Desktop + Telegram) с прыжком к сообщению.',
    defaultSide: 'left',
    defaultSize: 'm',
    icon: <Search size={13}/>,
    render: (ctx, size) => <SearchPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'mounts',
    code: '04',
    title: 'Workbenches',
    category: 'Навигация',
    description: 'Реальные смонтированные рабочие папки из kernel.toml.',
    defaultSide: 'left',
    defaultSize: 's',
    icon: <Folder size={13}/>,
    render: (ctx) => ctx.telemetry?.mounts.length ? (
      <div className="chip-grid">
        {ctx.telemetry.mounts.map(m => <span className="hud-chip" key={m}>{m}</span>)}
      </div>
    ) : <small>Нет смонтированных workbenches.</small>,
  },
  {
    id: 'resources',
    code: '05',
    title: 'Системные шкалы',
    category: 'Система',
    description: 'Кастомные SVG-шкалы CPU, RAM, Disk хоста и живая телеметрия Desktop (FPS, IPC ms, Boot).',
    defaultSide: 'right',
    defaultSize: 'm',
    icon: <Gauge size={13}/>,
    render: (ctx, size) => <ResourcesPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'llm_link',
    code: '06',
    title: 'LLM и Ядро',
    category: 'Ядро и LLM',
    description: 'SVG-шкала Epoch/Context/KV Hit, TCP-тест LLM без траты токенов и ротация эпохи.',
    defaultSide: 'right',
    defaultSize: 'm',
    icon: <Cpu size={13}/>,
    render: (ctx, size) => <LlmLinkPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'tasks',
    code: '07',
    title: 'Задачи пилота',
    category: 'Действия',
    description: 'Userland Solo и командные задачи (aos/tasks) + task_cards из ядра.',
    defaultSide: 'right',
    defaultSize: 'm',
    icon: <CheckSquare size={13}/>,
    render: (ctx, size) => <TasksPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'workers',
    code: '08',
    title: 'Воркеры ядра',
    category: 'Ядро и LLM',
    description: 'Живой список фоновых процессов из proc_table.',
    defaultSide: 'right',
    defaultSize: 's',
    icon: <Activity size={13}/>,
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
    id: 'launcher',
    code: '09',
    title: 'Пульт запуска',
    category: 'Действия',
    description: 'Безопасный allowlist-запуск браузера, терминала, синхронизации и Admin.',
    defaultSide: 'left',
    defaultSize: 's',
    icon: <Rocket size={13}/>,
    render: (ctx, size) => <LauncherPlugin ctx={ctx} size={size}/>,
  },
  {
    id: 'channels',
    code: '10',
    title: 'Каналы и Telegram',
    category: 'Система',
    description: 'Состояние сервиса, счётчик сообщений CLI/TG и переключатель Mirror to TG.',
    defaultSide: 'right',
    defaultSize: 's',
    icon: <Radio size={13}/>,
    render: (ctx, size) => <ChannelsPlugin ctx={ctx} size={size}/>,
  },
];

export const PLUGIN_MAP = Object.fromEntries(PLUGINS.map(p => [p.id, p])) as Record<PluginId, PluginSpec>;
