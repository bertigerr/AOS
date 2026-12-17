import {ReactNode, useEffect, useState} from 'react';
import {
  ArrowRight,
  Check,
  FolderOpen,
  Globe,
  Plus,
  RefreshCw,
  Search,
  Terminal,
  Wifi,
} from 'lucide-react';
import {GlassActionButton, GlassButton, GlassCard} from '@/components/liquid-glass';
import {
  Message,
  PanelSize,
  PilotLogEntry,
  PilotLogKind,
  PluginId,
  Telemetry,
  WingSide,
  WorkspaceTask,
} from '../bridge';
import {DesktopPerf} from '../telemetry';
import {CyberContextGauge, CyberSystemGauges} from './CyberSvg';

export type PluginCtx = {
  telemetry?: Telemetry;
  messages: Message[];
  pilotLog: PilotLogEntry[];
  workspaceTasks: WorkspaceTask[];
  perf: DesktopPerf;
  busy: boolean;
  mirrorToTelegram: boolean;
  onToggleMirror: () => void;
  onRotateEpoch: () => Promise<void> | void;
  onProbeLlm: () => Promise<void> | void;
  onLaunchTool: (tool: 'browser' | 'terminal') => void;
  onOpenTab: (tab: 'chat' | 'tasks' | 'log') => void;
  onQuickLog: (kind: PilotLogKind, title: string) => Promise<void>;
  onQuickTask: (title: string) => Promise<void>;
  onToggleTaskDone: (task: WorkspaceTask) => Promise<void>;
};

export type PluginDef = {
  id: PluginId;
  code: string;
  title: string;
  description: string;
  defaultSide: WingSide;
  defaultSize: PanelSize;
  render: (ctx: PluginCtx, size: PanelSize) => ReactNode;
};

function fmtTime(iso?: string): string {
  if (!iso) return '';
  try {
    return new Date(iso).toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit', hour12: false});
  } catch {
    return '';
  }
}

function ClockPlugin({ctx, size}: {ctx: PluginCtx; size: PanelSize}) {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const hhmm = now.toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit', hour12: false});
  const sec = now.toLocaleTimeString('en-US', {second: '2-digit'}).padStart(2, '0');
  const day = now.toLocaleDateString('en-US', {weekday: 'short', month: 'short', day: 'numeric'});
  const conn = ctx.telemetry?.connection === 'service' ? 'Service' : 'Local';

  return (
    <GlassCard material="clear" tint={0.44} blur={8} className="rounded-[20px] p-4">
      <div className="lg-clock">
        <div className="lg-clock-main">
          <div className="lg-clock-digits">
            <span>{hhmm}</span>
            {size !== 's' && <span className="lg-clock-sec">:{sec}</span>}
          </div>
          <span className={`lg-conn-pill ${conn === 'Service' ? 'live' : ''}`}>
            <i />
            {conn}
          </span>
        </div>
        <div className="lg-clock-meta">
          <span>{day}</span>
          {ctx.telemetry && (
            <span>
              EP #{ctx.telemetry.epoch_id} · {ctx.telemetry.ctx_pct}%
            </span>
          )}
        </div>
      </div>
    </GlassCard>
  );
}

function SearchPlugin({ctx, size}: {ctx: PluginCtx; size: PanelSize}) {
  const [query, setQuery] = useState('');
  const q = query.trim().toLowerCase();
  const limit = size === 's' ? 4 : size === 'm' ? 8 : 16;
  const items = q
    ? ctx.messages.filter(m => m.text.toLowerCase().includes(q)).slice(-limit).reverse()
    : ctx.messages.slice(-limit).reverse();

  return (
    <div className="plug-search">
      <label className="lg-search-box">
        <Search size={13} />
        <input
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="Search conversation…"
          aria-label="Search conversation"
        />
      </label>
      <div className="lg-search-list">
        {items.length ? items.map((m, i) => (
          <div key={m.id ?? i} className="lg-search-row">
            <div className="lg-search-meta">
              <strong className={m.role === 'user' ? 'user' : 'entity'}>
                {m.role === 'user' ? 'You' : 'Entity'}
              </strong>
              {m.channel === 'telegram' && <span className="lg-tg-tag">TG</span>}
              <span>{fmtTime(m.ts)}</span>
            </div>
            <p>{m.text.slice(0, size === 's' ? 62 : 110)}{m.text.length > (size === 's' ? 62 : 110) ? '…' : ''}</p>
          </div>
        )) : <p className="lg-empty">{q ? 'No matches found' : 'No messages yet'}</p>}
      </div>
    </div>
  );
}

function PilotLogPlugin({ctx, size}: {ctx: PluginCtx; size: PanelSize}) {
  const [kind, setKind] = useState<PilotLogKind>('idea');
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    const title = draft.trim();
    if (!title || saving) return;
    setSaving(true);
    try {
      await ctx.onQuickLog(kind, title);
      setDraft('');
    } finally {
      setSaving(false);
    }
  };

  const limit = size === 's' ? 2 : size === 'm' ? 4 : 7;
  const recent = ctx.pilotLog.slice(0, limit);

  return (
    <div className="plug-log">
      <div className="lg-subhead">
        <span>Journal</span>
        <button type="button" className="lg-link-btn" onClick={() => ctx.onOpenTab('log')}>
          {ctx.pilotLog.length} entries <ArrowRight size={11} />
        </button>
      </div>
      <form className="lg-quick-form" onSubmit={submit}>
        <select
          className="lg-mini-select"
          value={kind}
          onChange={e => setKind(e.target.value as PilotLogKind)}
          aria-label="Entry type"
        >
          <option value="idea">Idea</option>
          <option value="decision">Decision</option>
          <option value="problem">Issue</option>
          <option value="note">Note</option>
        </select>
        <input
          value={draft}
          onChange={e => setDraft(e.target.value)}
          placeholder="Quick capture…"
          maxLength={160}
          disabled={saving}
        />
        <button type="submit" className="lg-plus-btn" disabled={!draft.trim() || saving} aria-label="Save to Pilot Log">
          <Plus size={13} />
        </button>
      </form>
      <div className="lg-list">
        {recent.length ? recent.map(item => (
          <button
            key={item.id}
            type="button"
            className="lg-list-item"
            onClick={() => ctx.onOpenTab('log')}
          >
            <span className={`lg-kind-dot kind-${item.kind}`}>{item.kind}</span>
            <span className="lg-item-title">{item.title}</span>
          </button>
        )) : <p className="lg-empty">Capture ideas, issues, and decisions here.</p>}
      </div>
    </div>
  );
}

function TasksPlugin({ctx, size}: {ctx: PluginCtx; size: PanelSize}) {
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    const title = draft.trim();
    if (!title || saving) return;
    setSaving(true);
    try {
      await ctx.onQuickTask(title);
      setDraft('');
    } finally {
      setSaving(false);
    }
  };

  const openTasks = ctx.workspaceTasks.filter(t => t.status !== 'done' && t.status !== 'cancelled');
  const doneCount = ctx.workspaceTasks.filter(t => t.status === 'done').length;
  const limit = size === 's' ? 3 : size === 'm' ? 5 : 9;
  const visible = openTasks.slice(0, limit);
  const cards = ctx.telemetry?.cards ?? [];

  return (
    <div className="plug-tasks">
      <div className="lg-subhead">
        <span>{doneCount}/{ctx.workspaceTasks.length} completed</span>
        <button type="button" className="lg-link-btn" onClick={() => ctx.onOpenTab('tasks')}>
          Open board <ArrowRight size={11} />
        </button>
      </div>
      <form className="lg-quick-form" onSubmit={submit}>
        <input
          value={draft}
          onChange={e => setDraft(e.target.value)}
          placeholder="New solo task…"
          maxLength={160}
          disabled={saving}
        />
        <button type="submit" className="lg-plus-btn" disabled={!draft.trim() || saving} aria-label="Add task">
          <Plus size={13} />
        </button>
      </form>
      <div className="lg-list">
        {visible.length ? visible.map(t => {
          const subDone = t.subtasks.filter(s => s.status === 'done').length;
          return (
            <div key={t.id} className="lg-task-row">
              <button
                type="button"
                className="lg-check-btn"
                aria-label={`Mark "${t.title}" done`}
                onClick={() => void ctx.onToggleTaskDone(t)}
              >
                <Check size={11} />
              </button>
              <button type="button" className="lg-task-open" onClick={() => ctx.onOpenTab('tasks')}>
                <span className="lg-item-title">{t.title}</span>
                {t.subtasks.length > 0 && (
                  <small className="lg-item-meta">{subDone}/{t.subtasks.length} slices</small>
                )}
              </button>
            </div>
          );
        }) : <p className="lg-empty">All caught up — no open tasks.</p>}
      </div>
      {cards.length > 0 && size === 'l' && (
        <div className="lg-kernel-cards">
          <span className="lg-micro-label">Kernel task cards</span>
          {cards.slice(0, 3).map(c => (
            <div key={c.task} className="lg-kernel-card">
              <strong>{c.task}</strong>
              <span className="lg-badge">{c.status}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function ResourcesPlugin({ctx}: {ctx: PluginCtx}) {
  return (
    <CyberSystemGauges
      res={ctx.telemetry?.resources}
      perf={ctx.perf}
      logActive={Boolean(ctx.telemetry?.telemetry_log)}
    />
  );
}

function LlmLinkPlugin({ctx, size}: {ctx: PluginCtx; size: PanelSize}) {
  const link = ctx.telemetry?.llm_link;
  const t = ctx.telemetry;
  const statusLabel = !link?.configured
    ? 'Not configured'
    : link.reachable === true
      ? `Online${link.latency_ms != null ? ` · ${link.latency_ms}ms` : ''}`
      : link.reachable === false
        ? 'Unreachable'
        : 'Configured';
  const statusClass = !link?.configured
    ? 'off'
    : link.reachable === true
      ? 'ok'
      : link.reachable === false
        ? 'err'
        : 'ready';

  return (
    <div className="plug-llm">
      <div className="lg-llm-head">
        <span className={`lg-llm-status ${statusClass}`}>
          <Wifi size={12} /> {statusLabel}
        </span>
        <GlassButton
          size="sm"
          material="clear"
          icon={<RefreshCw size={12} />}
          iconPosition="start"
          onClick={() => void ctx.onProbeLlm()}
          disabled={ctx.busy}
          aria-label="Probe LLM endpoint"
        >
          Probe
        </GlassButton>
      </div>

      {t && (
        <CyberContextGauge
          epochId={t.epoch_id}
          ctxPct={t.ctx_pct}
          kvHitPct={t.kv_hit_pct}
          warn={t.soft_rotate_due}
          danger={t.hard_oom}
        />
      )}

      {size !== 's' && (
        <div className="lg-kv-rows">
          <div>
            <span>Model</span>
            <strong>{t ? `${t.provider} / ${t.model}` : '—'}</strong>
          </div>
          {link?.endpoint && (
            <div>
              <span>Endpoint</span>
              <strong>{link.endpoint}</strong>
            </div>
          )}
        </div>
      )}

      <div className="pt-1">
        <GlassActionButton
          size="sm"
          material="tinted"
          className="bg-indigo-500/80 text-white"
          pendingLabel="Rotating…"
          successLabel="Epoch rotated"
          resetAfter={1800}
          disabled={ctx.busy}
          onAction={async () => {
            await ctx.onRotateEpoch();
          }}
        >
          Rotate Epoch
        </GlassActionButton>
      </div>
    </div>
  );
}

function MountsPlugin({ctx, size}: {ctx: PluginCtx; size: PanelSize}) {
  const mounts = ctx.telemetry?.mounts ?? [];
  const visible = mounts.slice(0, size === 's' ? 3 : size === 'm' ? 6 : 12);
  return visible.length ? (
    <div className="lg-chips">
      {visible.map(m => (
        <span key={m} className="lg-chip">
          <FolderOpen size={11} /> {m}
        </span>
      ))}
    </div>
  ) : <p className="lg-empty">No mounted contexts.</p>;
}

function LauncherPlugin({ctx}: {ctx: PluginCtx}) {
  return (
    <div className="flex flex-wrap gap-2">
      <GlassButton
        size="sm"
        material="clear"
        icon={<Globe size={13} />}
        iconPosition="start"
        onClick={() => ctx.onLaunchTool('browser')}
      >
        Browser
      </GlassButton>
      <GlassButton
        size="sm"
        material="clear"
        icon={<Terminal size={13} />}
        iconPosition="start"
        onClick={() => ctx.onLaunchTool('terminal')}
      >
        Terminal
      </GlassButton>
    </div>
  );
}

function WorkersPlugin({ctx}: {ctx: PluginCtx}) {
  const workers = ctx.telemetry?.workers ?? [];
  return workers.length ? (
    <div className="lg-list">
      {workers.map(w => (
        <div key={w.pid} className="lg-worker-row">
          <strong>{w.harness}</strong>
          <span>{w.state}</span>
          <small>{w.workbench || w.pid}</small>
        </div>
      ))}
    </div>
  ) : <p className="lg-empty">No active background workers.</p>;
}

function ChannelsPlugin({ctx}: {ctx: PluginCtx}) {
  const tg = Boolean(ctx.telemetry?.telegram);
  return (
    <div className="plug-channels">
      <div className="lg-kv-rows">
        <div>
          <span>Desktop</span>
          <strong className="text-emerald-400">Active</strong>
        </div>
        <div>
          <span>Telegram</span>
          <strong className={tg ? 'text-sky-300' : 'text-slate-400'}>
            {tg ? 'Synced' : 'Offline'}
          </strong>
        </div>
      </div>
      <div className="pt-1">
        <GlassButton
          size="sm"
          material={ctx.mirrorToTelegram ? 'tinted' : 'clear'}
          className={ctx.mirrorToTelegram ? 'bg-sky-500/80 text-white' : ''}
          onClick={ctx.onToggleMirror}
        >
          {ctx.mirrorToTelegram ? 'Telegram Mirror: On' : 'Telegram Mirror: Off'}
        </GlassButton>
      </div>
    </div>
  );
}

export const PLUGINS: PluginDef[] = [
  {
    id: 'clock',
    code: '01',
    title: 'Clock & Link',
    description: 'Live local time, service connection status, and epoch summary inside Liquid Glass.',
    defaultSide: 'left',
    defaultSize: 's',
    render: (ctx, size) => <ClockPlugin ctx={ctx} size={size} />,
  },
  {
    id: 'note',
    code: '02',
    title: 'Pilot Log',
    description: 'Quick capture and recent ideas, issues, and decisions synced to Userland Pilot Log.',
    defaultSide: 'left',
    defaultSize: 'm',
    render: (ctx, size) => <PilotLogPlugin ctx={ctx} size={size} />,
  },
  {
    id: 'search',
    code: '03',
    title: 'Memory & Search',
    description: 'Instant local search across Desktop and Telegram conversation history.',
    defaultSide: 'left',
    defaultSize: 'm',
    render: (ctx, size) => <SearchPlugin ctx={ctx} size={size} />,
  },
  {
    id: 'mounts',
    code: '04',
    title: 'Context Mounts',
    description: 'Directories and projects mounted into the current Entity workspace.',
    defaultSide: 'left',
    defaultSize: 's',
    render: (ctx, size) => <MountsPlugin ctx={ctx} size={size} />,
  },
  {
    id: 'resources',
    code: '05',
    title: 'System Telemetry',
    description: 'Live FPS ring, host CPU, RAM, storage, IPC latency, and renderer diagnostics.',
    defaultSide: 'right',
    defaultSize: 'm',
    render: ctx => <ResourcesPlugin ctx={ctx} />,
  },
  {
    id: 'llm_link',
    code: '06',
    title: 'LLM & Core',
    description: 'Context window, KV cache hit rate, non-billable TCP endpoint probe, and epoch rotation.',
    defaultSide: 'right',
    defaultSize: 'm',
    render: (ctx, size) => <LlmLinkPlugin ctx={ctx} size={size} />,
  },
  {
    id: 'tasks',
    code: '07',
    title: 'Tasks',
    description: 'Live Solo & Team tasks with quick creation and one-click completion.',
    defaultSide: 'right',
    defaultSize: 'm',
    render: (ctx, size) => <TasksPlugin ctx={ctx} size={size} />,
  },
  {
    id: 'launcher',
    code: '08',
    title: 'Quick Launch',
    description: 'Safe allowlisted launch shortcuts for host Browser and Terminal.',
    defaultSide: 'right',
    defaultSize: 's',
    render: ctx => <LauncherPlugin ctx={ctx} />,
  },
  {
    id: 'workers',
    code: '09',
    title: 'Workers',
    description: 'Active background coding and automation workers attached to Entity.',
    defaultSide: 'right',
    defaultSize: 's',
    render: ctx => <WorkersPlugin ctx={ctx} />,
  },
  {
    id: 'channels',
    code: '10',
    title: 'Channels',
    description: 'Desktop and Telegram channel status plus opt-in Telegram Mirror control.',
    defaultSide: 'right',
    defaultSize: 's',
    render: ctx => <ChannelsPlugin ctx={ctx} />,
  },
];

export const PLUGIN_MAP = new Map<PluginId, PluginDef>(PLUGINS.map(p => [p.id, p]));
