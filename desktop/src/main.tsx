import './ThemePicker';
import {FormEvent, KeyboardEvent as ReactKeyboardEvent, useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  ArrowUp,
  BookOpen,
  CheckSquare,
  Layers,
  Lock,
  MessageSquare,
  Plus,
  Radio,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  Sparkles,
  Unlock,
} from 'lucide-react';
import {
  GlassButton,
  GlassButtonGroup,
  GlassButtonGroupItem,
  GlassButtonGroupSeparator,
  GlassTabs,
  setGlassTempo,
} from '@/components/liquid-glass';
import {
  GlassDialog,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogTitle,
} from '@/components/liquid-glass/glass-dialog';
import {GlassToaster, toast} from '@/components/liquid-glass/glass-toast';
import {
  CockpitSettings,
  DEFAULT_PANELS,
  ERRORS,
  Message,
  PanelSize,
  PilotLogEntry,
  PilotLogKind,
  PluginId,
  RepoLink,
  StudioSnapshot,
  Telemetry,
  WingSide,
  WorkspaceTask,
  appendPilotLog,
  createWorkspaceTask,
  emitTelemetry,
  fetchHistory,
  fetchPilotLog,
  fetchWorkspaceTasks,
  launchTool,
  migrateLegacyLocalStorage,
  probeLlm,
  readCockpitSettings,
  rotateEpoch,
  saveCockpitSettings,
  sendMessage,
  setWorkspaceTaskStatus,
} from './bridge';
import {CameraZone, useHudCamera} from './camera';
import {HoloWing} from './plugins/HoloWing';
import {PluginCatalog} from './plugins/PluginCatalog';
import {CyberDock} from './plugins/CyberSvg';
import {PLUGINS, PLUGIN_MAP, PluginCtx} from './plugins/registry';
import {PilotLogPanel} from './widgets/PilotLogPanel';
import {TasksPanel} from './widgets/TasksPanel';
import {useDesktopTelemetry} from './telemetry';
import './desktop.css';

setGlassTempo('quick');

const MODES = ['Work', 'Focus'] as const;
type StudioMode = (typeof MODES)[number];
type CenterTab = 'chat' | 'tasks' | 'log';

function errorText(error: unknown): string {
  return typeof error === 'string' && ERRORS[error] ? ERRORS[error] : ERRORS.runtime;
}

function fmtTime(iso?: string): string {
  if (!iso) return '';
  try {
    return new Date(iso).toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit', hour12: false});
  } catch {
    return '';
  }
}

export function App() {
  const [name, setName] = useState('Entity');
  const [messages, setMessages] = useState<Message[]>([]);
  const [telemetry, setTelemetry] = useState<Telemetry | undefined>();
  const [pilotLog, setPilotLog] = useState<PilotLogEntry[]>([]);
  const [workspaceTasks, setWorkspaceTasks] = useState<WorkspaceTask[]>([]);
  const [repos, setRepos] = useState<RepoLink[]>([]);

  const [tab, setTab] = useState<CenterTab>('chat');
  const [focusTaskId, setFocusTaskId] = useState<string | null>(null);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [mode, setMode] = useState<StudioMode>('Work');
  const [editHud, setEditHud] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [catalogSide, setCatalogSide] = useState<WingSide | null>(null);
  const [settings, setSettings] = useState<CockpitSettings>(readCockpitSettings);

  const stageRef = useRef<HTMLDivElement>(null);
  const reticleRef = useRef<HTMLDivElement>(null);
  const feedRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const busyRef = useRef(true);
  busyRef.current = busy;
  const tabRef = useRef<CenterTab>('chat');
  tabRef.current = tab;

  const [ready, setReady] = useState(false);
  const [zone, setZone] = useState<CameraZone>(0);
  const {perf, recordIpc, recordPan} = useDesktopTelemetry({
    ready,
    zone,
    mode,
    active: true,
  });

  const persistSettings = useCallback((updater: (prev: CockpitSettings) => CockpitSettings) => {
    setSettings(prev => {
      const next = updater(prev);
      saveCockpitSettings(next);
      return next;
    });
  }, []);

  const applySnapshot = useCallback((snap: StudioSnapshot) => {
    setName(snap.name || 'Entity');
    setMessages(snap.messages);
    if (snap.telemetry) setTelemetry(snap.telemetry);
  }, []);

  const syncWorkspace = useCallback(async () => {
    try {
      const [entries, taskData] = await Promise.all([
        fetchPilotLog({limit: 200}),
        fetchWorkspaceTasks({include_closed: true}),
      ]);
      setPilotLog(entries);
      setWorkspaceTasks(taskData.tasks);
      setRepos(taskData.repos);
    } catch {
      /* Non-fatal if workspace pipe is still warming up */
    }
  }, []);

  const load = useCallback(async (silent = false) => {
    if (!silent) {
      setBusy(true);
      setError('');
    }
    const t0 = performance.now();
    try {
      const snap = await fetchHistory();
      applySnapshot(snap);
      setReady(true);
      recordIpc(performance.now() - t0);
    } catch (caught) {
      if (!silent) setError(errorText(caught));
    } finally {
      if (!silent) setBusy(false);
    }
  }, [applySnapshot, recordIpc]);

  useEffect(() => {
    void (async () => {
      await load(false);
      await migrateLegacyLocalStorage();
      await syncWorkspace();
    })();
  }, [load, syncWorkspace]);

  // Background polling for live Telegram sync, host telemetry, and Userland stores
  useEffect(() => {
    const id = window.setInterval(() => {
      if (busyRef.current || document.hidden) return;
      void load(true);
      void syncWorkspace();
    }, 3500);
    return () => window.clearInterval(id);
  }, [load, syncWorkspace]);

  useEffect(() => {
    if (tab === 'chat' && feedRef.current) {
      feedRef.current.scrollTop = feedRef.current.scrollHeight;
    }
  }, [messages.length, tab]);

  const {zone: camZone, panTo} = useHudCamera({
    stageRef,
    reticleRef,
    enabled: mode === 'Work',
    edgePan: settings.edgePan && !editHud,
    tiltWings: settings.tiltWings,
    quiet: false,
    blocked: paletteOpen || catalogSide !== null,
    onPan: (from, to, camX, trigger) => {
      setZone(to);
      recordPan(from, to, camX, trigger);
    },
  });
  useEffect(() => { setZone(camZone); }, [camZone]);

  // Global shortcuts: Ctrl+K, Ctrl+E, Alt+1/2/3, Escape
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen(v => !v);
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'e') {
        e.preventDefault();
        setEditHud(v => !v);
      } else if (e.altKey && !e.ctrlKey && !e.metaKey) {
        if (e.key === '1') { e.preventDefault(); setTab('chat'); }
        else if (e.key === '2') { e.preventDefault(); setTab('tasks'); }
        else if (e.key === '3') { e.preventDefault(); setTab('log'); }
      } else if (e.key === 'Escape') {
        if (catalogSide !== null) setCatalogSide(null);
        else if (paletteOpen) setPaletteOpen(false);
        else if (editHud) setEditHud(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [catalogSide, paletteOpen, editHud]);

  const send = useCallback(async (event?: FormEvent) => {
    event?.preventDefault();
    const text = input.trim();
    if (!text || busy) return;
    setBusy(true);
    setError('');
    setInput('');
    setTab('chat');
    setMessages(prev => [...prev, {role: 'user', text, ts: new Date().toISOString()}]);
    const t0 = performance.now();
    try {
      const res = await sendMessage(text, settings.mirrorToTelegram);
      recordIpc(performance.now() - t0);
      if (res.telemetry) setTelemetry(res.telemetry);
      await load(true);
      await syncWorkspace();
    } catch (caught) {
      setError(errorText(caught));
      await load(true);
    } finally {
      setBusy(false);
      inputRef.current?.focus();
    }
  }, [input, busy, settings.mirrorToTelegram, recordIpc, load, syncWorkspace]);

  const onComposerKey = (e: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      void send();
    }
  };

  const onRotateEpoch = useCallback(async () => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const snap = await rotateEpoch();
      applySnapshot(snap);
      void emitTelemetry({kind: 'action', action: 'rotate_epoch', mode});
      toast.success('New epoch started');
    } catch (caught) {
      setError(errorText(caught));
      toast.error('Epoch rotation failed');
    } finally {
      setBusy(false);
    }
  }, [busy, applySnapshot, mode]);

  const onProbeLlm = useCallback(async () => {
    if (busy) return;
    setBusy(true);
    const t0 = performance.now();
    try {
      const snap = await probeLlm();
      applySnapshot(snap);
      recordIpc(performance.now() - t0);
      const link = snap.telemetry?.llm_link;
      if (link?.reachable) {
        toast.success(`LLM reachable (${link.latency_ms ?? 0}ms)`);
      } else {
        toast.warning('LLM endpoint unreachable');
      }
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusy(false);
    }
  }, [busy, applySnapshot, recordIpc]);

  const onLaunchTool = useCallback((tool: 'browser' | 'terminal') => {
    void launchTool(tool);
    void emitTelemetry({kind: 'action', action: `launch_${tool}`, mode});
    toast(`Launching ${tool === 'browser' ? 'Browser' : 'Terminal'}`);
  }, [mode]);

  const onQuickLog = useCallback(async (kind: PilotLogKind, title: string) => {
    await appendPilotLog({kind, title, body: '', scope: 'personal'});
    await syncWorkspace();
    toast.success('Saved to Pilot Log');
  }, [syncWorkspace]);

  const onQuickTask = useCallback(async (title: string) => {
    await createWorkspaceTask({title, space: 'solo', priority: 'P2'});
    await syncWorkspace();
    toast.success('Task added');
  }, [syncWorkspace]);

  const onToggleTaskDone = useCallback(async (task: WorkspaceTask) => {
    const next = task.status === 'done' ? 'todo' : 'done';
    await setWorkspaceTaskStatus(task.id, next);
    await syncWorkspace();
    toast.success(next === 'done' ? 'Task completed' : 'Task reopened');
  }, [syncWorkspace]);

  const saveMessageToLog = useCallback(async (m: Message) => {
    const firstLine = m.text.split('\n')[0].trim().slice(0, 80) || 'Chat note';
    await appendPilotLog({
      kind: 'note',
      title: firstLine,
      body: m.text.slice(0, 4000),
      scope: 'chat',
      event_id: m.id ?? null,
    });
    await syncWorkspace();
    toast.success('Saved to Pilot Log');
  }, [syncWorkspace]);

  const saveMessageToTask = useCallback(async (m: Message) => {
    const firstLine = m.text.split('\n')[0].trim().slice(0, 96) || 'Task from chat';
    const task = await createWorkspaceTask({
      title: firstLine,
      description: m.text.slice(0, 2000),
      space: 'solo',
      priority: 'P2',
    });
    await syncWorkspace();
    setFocusTaskId(task.id);
    setTab('tasks');
    toast.success('Task created from message');
  }, [syncWorkspace]);

  const discussInChat = useCallback((prompt: string) => {
    setTab('chat');
    setInput(prompt);
    window.setTimeout(() => inputRef.current?.focus(), 60);
  }, []);

  // Plugin layout operations (Edit HUD mode)
  const resizePanel = useCallback((id: PluginId, size: PanelSize) => {
    persistSettings(prev => ({
      ...prev,
      panels: prev.panels.map(p => (p.id === id ? {...p, size} : p)),
    }));
  }, [persistSettings]);

  const moveSide = useCallback((id: PluginId) => {
    persistSettings(prev => ({
      ...prev,
      panels: prev.panels.map(p => (p.id === id ? {...p, side: p.side === 'left' ? 'right' : 'left'} : p)),
    }));
  }, [persistSettings]);

  const removePanel = useCallback((id: PluginId) => {
    persistSettings(prev => ({
      ...prev,
      panels: prev.panels.filter(p => p.id !== id),
    }));
  }, [persistSettings]);

  const addPanel = useCallback((id: PluginId, side: WingSide) => {
    const def = PLUGIN_MAP.get(id);
    if (!def) return;
    persistSettings(prev => {
      if (prev.panels.some(p => p.id === id)) return prev;
      return {...prev, panels: [...prev.panels, {id, side, size: def.defaultSize}]};
    });
    toast.success(`${def.title} added`);
  }, [persistSettings]);

  const reorderPanel = useCallback((dragId: PluginId, targetSide: WingSide, beforeId?: PluginId) => {
    persistSettings(prev => {
      const moving = prev.panels.find(p => p.id === dragId);
      if (!moving) return prev;
      const rest = prev.panels.filter(p => p.id !== dragId);
      const updated = {...moving, side: targetSide};
      if (!beforeId) return {...prev, panels: [...rest, updated]};
      const idx = rest.findIndex(p => p.id === beforeId);
      if (idx === -1) return {...prev, panels: [...rest, updated]};
      const next = rest.slice();
      next.splice(idx, 0, updated);
      return {...prev, panels: next};
    });
  }, [persistSettings]);

  const resetLayout = useCallback(() => {
    persistSettings(prev => ({...prev, panels: structuredClone(DEFAULT_PANELS)}));
    toast('Layout reset to default');
  }, [persistSettings]);

  const toggleMirror = useCallback(() => {
    persistSettings(prev => {
      const next = !prev.mirrorToTelegram;
      toast(next ? 'Telegram Mirror enabled' : 'Telegram Mirror disabled');
      return {...prev, mirrorToTelegram: next};
    });
  }, [persistSettings]);

  const leftPanels = useMemo(() => settings.panels.filter(p => p.side === 'left'), [settings.panels]);
  const rightPanels = useMemo(() => settings.panels.filter(p => p.side === 'right'), [settings.panels]);
  const openTasksCount = useMemo(
    () => workspaceTasks.filter(t => t.status !== 'done' && t.status !== 'cancelled').length,
    [workspaceTasks],
  );
  const unreadTasks = useMemo(
    () => workspaceTasks.reduce((sum, t) => sum + (t.unread_count || 0), 0),
    [workspaceTasks],
  );

  const pluginCtx: PluginCtx = useMemo(() => ({
    telemetry,
    messages,
    pilotLog,
    workspaceTasks,
    perf,
    busy,
    mirrorToTelegram: settings.mirrorToTelegram,
    onToggleMirror: toggleMirror,
    onRotateEpoch,
    onProbeLlm,
    onLaunchTool,
    onOpenTab: setTab,
    onQuickLog,
    onQuickTask,
    onToggleTaskDone,
  }), [
    telemetry, messages, pilotLog, workspaceTasks, perf, busy,
    settings.mirrorToTelegram, toggleMirror, onRotateEpoch, onProbeLlm,
    onLaunchTool, onQuickLog, onQuickTask, onToggleTaskDone,
  ]);

  const centerTabOptions = useMemo(() => [
    {value: 'chat' as const, label: 'Chat', icon: <MessageSquare size={14} />},
    {
      value: 'tasks' as const,
      label: openTasksCount > 0 ? `Tasks · ${openTasksCount}` : 'Tasks',
      icon: <CheckSquare size={14} />,
    },
    {
      value: 'log' as const,
      label: pilotLog.length > 0 ? `Pilot Log · ${pilotLog.length}` : 'Pilot Log',
      icon: <BookOpen size={14} />,
    },
  ], [openTasksCount, pilotLog.length]);

  const connLabel = telemetry?.connection === 'service' ? 'Service' : 'Local';

  return (
    <div className={`lg-shell mode-${mode.toLowerCase()}${editHud ? ' editing-hud' : ''}`}>
      {/* Rich luminous dark aurora canvas behind all glass surfaces for real WebGL2 refraction */}
      <div className="lg-backdrop" aria-hidden="true">
        <svg className="lg-backdrop-svg" viewBox="0 0 1600 900" preserveAspectRatio="xMidYMid slice">
          <defs>
            <radialGradient id="lg-orb-sky" cx="22%" cy="22%" r="42%">
              <stop offset="0%" stopColor="#38bdf8" stopOpacity="0.34" />
              <stop offset="55%" stopColor="#2563eb" stopOpacity="0.14" />
              <stop offset="100%" stopColor="#07090f" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="lg-orb-indigo" cx="78%" cy="26%" r="44%">
              <stop offset="0%" stopColor="#818cf8" stopOpacity="0.30" />
              <stop offset="55%" stopColor="#6d28d9" stopOpacity="0.14" />
              <stop offset="100%" stopColor="#07090f" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="lg-orb-rose" cx="52%" cy="86%" r="46%">
              <stop offset="0%" stopColor="#0ea5e9" stopOpacity="0.26" />
              <stop offset="48%" stopColor="#7c3aed" stopOpacity="0.14" />
              <stop offset="100%" stopColor="#07090f" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="lg-orb-teal" cx="14%" cy="82%" r="36%">
              <stop offset="0%" stopColor="#2dd4bf" stopOpacity="0.20" />
              <stop offset="100%" stopColor="#07090f" stopOpacity="0" />
            </radialGradient>
          </defs>
          <rect width="1600" height="900" fill="#060811" />
          <rect width="1600" height="900" fill="url(#lg-orb-sky)" />
          <rect width="1600" height="900" fill="url(#lg-orb-indigo)" />
          <rect width="1600" height="900" fill="url(#lg-orb-rose)" />
          <rect width="1600" height="900" fill="url(#lg-orb-teal)" />
          <circle cx="800" cy="450" r="340" fill="none" stroke="rgba(148,163,184,0.06)" strokeWidth="1" />
          <circle cx="800" cy="450" r="540" fill="none" stroke="rgba(56,189,248,0.05)" strokeWidth="1" />
        </svg>
      </div>

      {/* Minimalist Spatial Header */}
      <header className="lg-topbar">
        <div className="lg-brand">
          <span className="lg-brand-dot" aria-hidden="true" />
          <span className="lg-brand-name">Esquadra</span>
          <span className={`lg-status-pill ${telemetry?.connection === 'service' ? 'live' : ''}`}>
            <i />
            {connLabel}
          </span>
          {telemetry && (
            <span className="lg-ep-pill">
              EP #{telemetry.epoch_id} · {telemetry.ctx_pct}%
            </span>
          )}
        </div>

        {/* Continuous Spring Camera Reticle */}
        {mode === 'Work' && (
          <div className="lg-reticle" ref={reticleRef} aria-label="Spatial camera">
            <button
              type="button"
              className={zone === -1 ? 'on' : ''}
              onClick={() => panTo(-1, 'click')}
              title="Left wing (Ctrl+1)"
            >
              Left
            </button>
            <div
              className="lg-reticle-track"
              onClick={e => {
                const r = e.currentTarget.getBoundingClientRect();
                const ratio = (e.clientX - r.left) / r.width;
                panTo(ratio < 0.34 ? -1 : ratio > 0.66 ? 1 : 0, 'click');
              }}
              title="Click to focus Left / Center / Right"
            >
              <span className="lg-reticle-deadzone" />
              <span className="lg-reticle-needle" />
            </div>
            <button
              type="button"
              className={zone === 1 ? 'on' : ''}
              onClick={() => panTo(1, 'click')}
              title="Right wing (Ctrl+3)"
            >
              Right
            </button>
            <button
              type="button"
              className={`lg-lock-btn${!settings.edgePan ? ' on' : ''}`}
              title={settings.edgePan ? 'Lock camera (disable edge glide)' : 'Unlock edge glide'}
              aria-label={settings.edgePan ? 'Lock camera' : 'Unlock camera'}
              onClick={() => persistSettings(p => ({...p, edgePan: !p.edgePan}))}
            >
              {settings.edgePan ? <Unlock size={12} /> : <Lock size={12} />}
            </button>
          </div>
        )}

        {/* Right Liquid Glass Control Group */}
        <div className="lg-top-actions">
          <GlassButtonGroup size="sm" material="clear" tint={0.34} tempo="quick" aria-label="Cockpit controls">
            <GlassButtonGroupItem
              aria-label="Toggle Telegram Mirror"
              aria-pressed={settings.mirrorToTelegram}
              className={settings.mirrorToTelegram ? 'text-sky-300' : ''}
              onClick={toggleMirror}
            >
              <Radio size={13} />
              <span>{settings.mirrorToTelegram ? 'TG On' : 'TG Off'}</span>
            </GlassButtonGroupItem>

            <GlassButtonGroupSeparator />

            <GlassButtonGroupItem
              aria-label="Switch Work or Focus mode"
              onClick={() => setMode(m => (m === 'Work' ? 'Focus' : 'Work'))}
            >
              <Layers size={13} />
              <span>{mode}</span>
            </GlassButtonGroupItem>

            <GlassButtonGroupSeparator />

            <GlassButtonGroupItem
              aria-label="Toggle Edit HUD mode (Ctrl+E)"
              aria-pressed={editHud}
              className={editHud ? 'text-amber-300' : ''}
              onClick={() => setEditHud(v => !v)}
            >
              <SlidersHorizontal size={13} />
              <span>{editHud ? 'Done' : 'Edit HUD'}</span>
            </GlassButtonGroupItem>
          </GlassButtonGroup>
        </div>
      </header>

      {/* Edit HUD Floating Ribbon (only visible when Edit HUD is toggled on) */}
      {editHud && (
        <div className="lg-edit-bar">
          <span className="lg-edit-hint">
            <SlidersHorizontal size={13} /> Edit HUD · Drag modules across wings, resize S/M/L, or add widgets
          </span>
          <div className="flex items-center gap-2">
            <GlassButton
              size="sm"
              material="clear"
              icon={<Plus size={13} />}
              iconPosition="start"
              onClick={() => setCatalogSide('left')}
            >
              Widgets ({settings.panels.length}/{PLUGINS.length})
            </GlassButton>
            <GlassButton
              size="sm"
              material="clear"
              icon={<RotateCcw size={13} />}
              iconPosition="start"
              onClick={resetLayout}
            >
              Reset
            </GlassButton>
            <GlassButton
              size="sm"
              material="tinted"
              className="bg-sky-500/85 text-white"
              onClick={() => setEditHud(false)}
            >
              Done
            </GlassButton>
          </div>
        </div>
      )}

      {/* Panoramic Spatial Stage */}
      <div className="lg-stage" ref={stageRef}>
        <div className="lg-world">
          {mode === 'Work' && (
            <HoloWing
              side="left"
              title="Navigation & Log"
              panels={leftPanels}
              active={zone === -1}
              editMode={editHud}
              ctx={pluginCtx}
              onFocus={() => panTo(-1, 'wing')}
              onResize={resizePanel}
              onMoveSide={moveSide}
              onRemove={removePanel}
              onReorder={reorderPanel}
              onOpenCatalog={setCatalogSide}
            />
          )}

          {/* Center Spatial Workspace (Plain translucent surface; Liquid Glass on controls) */}
          <main className={`lg-workspace${zone === 0 ? ' center-focus' : ''}`} onClick={() => panTo(0, 'center')}>
            <div className="lg-ws-head">
              <div className="lg-ws-title">
                <Sparkles size={15} className="text-sky-400" />
                <span>{name}</span>
                {unreadTasks > 0 && tab !== 'tasks' && (
                  <span className="lg-unread-badge">+{unreadTasks}</span>
                )}
              </div>

              <GlassTabs
                aria-label="Workspace view"
                size="sm"
                options={centerTabOptions}
                value={tab}
                onValueChange={setTab}
                highlightClassName="bg-slate-700/90"
              />

              <GlassButton
                size="sm"
                material="clear"
                icon={<RefreshCw size={13} />}
                className="w-8 !px-0"
                onClick={e => {
                  e.stopPropagation();
                  void load(false);
                  void syncWorkspace();
                  toast('Workspace synced');
                }}
                disabled={busy}
                aria-label="Sync workspace"
                title="Sync conversation, tasks, and Pilot Log"
              />
            </div>

            {error && <div className="lg-error-banner">{error}</div>}

            {tab === 'chat' && (
              <>
                <div className="lg-messages" ref={feedRef} aria-live="polite">
                  {messages.length === 0 && !busy && (
                    <div className="lg-empty-chat">
                      <Sparkles size={22} className="text-sky-400/80" />
                      <p>Start a conversation with {name}</p>
                      <span>Ask anything, draft a task, or capture an idea straight to Pilot Log.</span>
                    </div>
                  )}
                  {messages.map((m, i) => (
                    <article key={m.id ?? i} className={`lg-msg ${m.role === 'user' ? 'is-user' : 'is-entity'}`}>
                      <div className="lg-msg-meta">
                        <strong className={m.role === 'user' ? 'user' : 'entity'}>
                          {m.role === 'user' ? 'You' : name}
                        </strong>
                        {m.channel === 'telegram' && <span className="lg-tg-tag">Telegram</span>}
                        {m.ts && <span className="lg-msg-time">{fmtTime(m.ts)}</span>}
                        <span className="lg-msg-actions">
                          <button type="button" onClick={() => void saveMessageToLog(m)} title="Save to Pilot Log">
                            <BookOpen size={11} /> Log
                          </button>
                          <button type="button" onClick={() => void saveMessageToTask(m)} title="Turn into Task">
                            <CheckSquare size={11} /> Task
                          </button>
                        </span>
                      </div>
                      <div className="lg-msg-body">{m.text}</div>
                    </article>
                  ))}
                  {busy && (
                    <div className="lg-thinking">
                      <span className="lg-pulse-dot" /> {name} is thinking…
                    </div>
                  )}
                </div>

                <form className="lg-composer" onSubmit={send}>
                  <textarea
                    ref={inputRef}
                    rows={1}
                    value={input}
                    onChange={e => setInput(e.target.value)}
                    onKeyDown={onComposerKey}
                    placeholder={`Message ${name}… (e.g. "Log an idea to Pilot Log: …")`}
                    disabled={busy}
                  />
                  <GlassButton
                    type="submit"
                    size="md"
                    material="tinted"
                    className="bg-sky-500 text-white w-10 !px-0 shrink-0"
                    icon={<ArrowUp size={16} />}
                    disabled={busy || !input.trim()}
                    aria-label="Send message"
                  />
                </form>
                <div className="lg-composer-foot">
                  <span>Enter to send · Shift+Enter for new line</span>
                  <span>Alt+1/2/3 · Ctrl+E Edit HUD · Ctrl+K Commands</span>
                </div>
              </>
            )}

            {tab === 'tasks' && (
              <TasksPanel
                tasks={workspaceTasks}
                repos={repos}
                focusTaskId={focusTaskId}
                onRefresh={syncWorkspace}
                onDiscussInChat={discussInChat}
                onNotify={msg => toast.success(msg)}
              />
            )}

            {tab === 'log' && (
              <PilotLogPanel
                entries={pilotLog}
                onRefresh={syncWorkspace}
                onOpenTask={tid => {
                  setFocusTaskId(tid);
                  setTab('tasks');
                }}
                onDiscussInChat={discussInChat}
                onNotify={msg => toast.success(msg)}
              />
            )}
          </main>

          {mode === 'Work' && (
            <HoloWing
              side="right"
              title="Telemetry & Core"
              panels={rightPanels}
              active={zone === 1}
              editMode={editHud}
              ctx={pluginCtx}
              onFocus={() => panTo(1, 'wing')}
              onResize={resizePanel}
              onMoveSide={moveSide}
              onRemove={removePanel}
              onReorder={reorderPanel}
              onOpenCatalog={setCatalogSide}
            />
          )}
        </div>
      </div>

      {/* Floating Bottom Liquid Glass Dock */}
      <CyberDock
        tab={tab}
        onTab={setTab}
        editHud={editHud}
        onEditHud={() => setEditHud(v => !v)}
        onPalette={() => setPaletteOpen(v => !v)}
        onLaunch={onLaunchTool}
        tasksCount={openTasksCount}
        logCount={pilotLog.length}
      />

      {/* Liquid Glass Widget Catalog Dialog */}
      <PluginCatalog
        open={catalogSide !== null}
        targetSide={catalogSide ?? 'left'}
        activePanels={settings.panels}
        onAdd={addPanel}
        onClose={() => setCatalogSide(null)}
      />

      {/* Liquid Glass Command Palette Dialog (Ctrl+K) */}
      <GlassDialog open={paletteOpen} onOpenChange={setPaletteOpen}>
        <GlassDialogContent
          dim={0.62}
          tint={0.93}
          blur={24}
          optics={{frostMix: 1, dark: {tintColor: '#090e1c', tint: 0.93, borderAlpha: 0.34}}}
          className="lg-modal-dialog w-[min(440px,92vw)]"
        >
          <div className="lg-modal-fill" aria-hidden="true" />
          <div className="lg-modal-body">
            <GlassDialogTitle>Command Palette</GlassDialogTitle>
            <GlassDialogDescription>Quick cockpit actions & keyboard navigation</GlassDialogDescription>
            <div className="lg-cmd-list">
              <button type="button" onClick={() => { setTab('chat'); setPaletteOpen(false); }}>
                <span>Switch to Chat</span><kbd>Alt+1</kbd>
              </button>
              <button type="button" onClick={() => { setTab('tasks'); setPaletteOpen(false); }}>
                <span>Switch to Tasks</span><kbd>Alt+2</kbd>
              </button>
              <button type="button" onClick={() => { setTab('log'); setPaletteOpen(false); }}>
                <span>Switch to Pilot Log</span><kbd>Alt+3</kbd>
              </button>
              <button type="button" onClick={() => { setEditHud(v => !v); setPaletteOpen(false); }}>
                <span>{editHud ? 'Exit Edit HUD' : 'Enter Edit HUD'}</span><kbd>Ctrl+E</kbd>
              </button>
              <button type="button" onClick={() => { setCatalogSide('left'); setPaletteOpen(false); }}>
                <span>Open Widget Catalog</span><kbd>+</kbd>
              </button>
              <button type="button" onClick={() => { toggleMirror(); setPaletteOpen(false); }}>
                <span>{settings.mirrorToTelegram ? 'Disable Telegram Mirror' : 'Enable Telegram Mirror'}</span><kbd>TG</kbd>
              </button>
              <button type="button" onClick={() => { void onRotateEpoch(); setPaletteOpen(false); }}>
                <span>Rotate Epoch</span><kbd>EP</kbd>
              </button>
              <button type="button" onClick={() => { panTo(-1, 'click'); setPaletteOpen(false); }}>
                <span>Focus Left Wing</span><kbd>Ctrl+1</kbd>
              </button>
              <button type="button" onClick={() => { panTo(0, 'click'); setPaletteOpen(false); }}>
                <span>Focus Center Workspace</span><kbd>Ctrl+2</kbd>
              </button>
              <button type="button" onClick={() => { panTo(1, 'click'); setPaletteOpen(false); }}>
                <span>Focus Right Wing</span><kbd>Ctrl+3</kbd>
              </button>
              <button type="button" onClick={() => { resetLayout(); setPaletteOpen(false); }}>
                <span>Reset HUD Layout</span><kbd>Reset</kbd>
              </button>
            </div>
          </div>
        </GlassDialogContent>
      </GlassDialog>

      {/* Liquid Glass Toasts */}
      <GlassToaster gather={false} title="Esquadra" />
    </div>
  );
}

const mount = document.getElementById('root');
if (mount) createRoot(mount).render(<App />);
