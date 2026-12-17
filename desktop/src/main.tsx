import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  ArrowUp, BookOpen, Check, CheckSquare, Compass, Focus, Layers, Lock, MessageSquare,
  Plus, Radio, RefreshCw, Sliders, Unlock,
} from 'lucide-react';
import './style.css';
import Admin, {readConfig} from './Admin';
import {ThemePicker} from './ThemePicker';
import {
  CockpitSettings, ERRORS, Message, PanelSize, PilotLogEntry, PilotLogKind, PluginId,
  RepoLink, Telemetry, WingSide, WorkspaceTask,
  appendPilotLog, createWorkspaceTask, emitTelemetry, fetchHistory, fetchPilotLog,
  fetchWorkspaceTasks, launchTool, migrateLegacyLocalStorage, probeLlm,
  readCockpitSettings, rotateEpoch, saveCockpitSettings, sendMessage,
  setWorkspaceTaskStatus,
} from './bridge';
import {CameraZone, useHudCamera} from './camera';
import {useDesktopTelemetry} from './telemetry';
import {CyberDock} from './plugins/CyberSvg';
import {HoloWing} from './plugins/HoloWing';
import {PluginCatalog} from './plugins/PluginCatalog';
import {CockpitContext, PLUGIN_MAP} from './plugins/registry';
import {PilotLogPanel} from './widgets/PilotLogPanel';
import {TasksPanel} from './widgets/TasksPanel';
import './desktop.css';
import './iris.css';

type CenterTab = 'chat' | 'tasks' | 'log';

const MODE_ORDER = ['Work', 'Personal', 'Focus'] as const;

function shortTime(ts?: string): string {
  if (!ts) return '';
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
}

function firstLineTitle(text: string): string {
  const first = text.trim().split(/\r?\n/)[0]?.trim() || 'Запись из чата';
  return first.length > 100 ? `${first.slice(0, 97)}…` : first;
}

function snapshotSig(snap: {name: string; messages: Message[]; telemetry?: Telemetry}): string {
  const last = snap.messages[snap.messages.length - 1];
  const t = snap.telemetry;
  return JSON.stringify([
    snap.name,
    snap.messages.length,
    last?.id ?? '',
    last?.text.length ?? 0,
    t?.connection ?? '',
    t?.epoch_id ?? 0,
    t?.ctx_pct ?? 0,
    t?.kv_hit_pct ?? null,
    t?.llm_link?.reachable ?? null,
    t?.llm_link?.latency_ms ?? null,
    t?.resources?.cpu_pct ?? null,
    t?.resources?.mem_pct ?? null,
    t?.workers.map(w => `${w.pid}:${w.state}`) ?? [],
    t?.cards.map(c => `${c.task}:${c.status}`) ?? [],
  ]);
}

function App() {
  const [config] = useState(readConfig);
  const [mode, setMode] = useState(config.mode);
  const [quiet, setQuiet] = useState(config.quiet);
  const [admin, setAdmin] = useState(location.hash === '#admin');
  const [cockpit, setCockpit] = useState<CockpitSettings>(readCockpitSettings);
  const [editHud, setEditHud] = useState(false);
  const [catalogOpen, setCatalogOpen] = useState(false);
  const [catalogSide, setCatalogSide] = useState<WingSide>('right');
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [centerTab, setCenterTab] = useState<CenterTab>('chat');
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const commands = useRef<HTMLDialogElement>(null);
  const stageRef = useRef<HTMLDivElement>(null);
  const reticleRef = useRef<HTMLDivElement>(null);

  const [wsTasks, setWsTasks] = useState<WorkspaceTask[]>([]);
  const [repos, setRepos] = useState<RepoLink[]>([]);
  const [logEntries, setLogEntries] = useState<PilotLogEntry[]>([]);
  const [toast, setToast] = useState('');

  const [name, setName] = useState('Entity');
  const [messages, setMessages] = useState<Message[]>([]);
  const [telemetry, setTelemetry] = useState<Telemetry | undefined>(undefined);
  const [draft, setDraft] = useState('');
  const [phase, setPhase] = useState<'loading' | 'ready' | 'sending' | 'error'>('loading');
  const [probing, setProbing] = useState(false);
  const [launchStatus, setLaunchStatus] = useState('');
  const [error, setError] = useState('');
  const [mirrorWarn, setMirrorWarn] = useState(false);
  const [highlightIdx, setHighlightIdx] = useState<number | null>(null);

  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const sigRef = useRef<string>('');
  const stickBottomRef = useRef<boolean>(true);
  const size = new TextEncoder().encode(draft).length;
  const canSend = phase === 'ready' && draft.trim().length > 0 && size <= 65536;

  const flashToast = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(prev => (prev === msg ? '' : prev)), 2600);
  }, []);

  const updateCockpit = useCallback((updater: CockpitSettings | ((prev: CockpitSettings) => CockpitSettings)) => {
    setCockpit(prev => {
      const next = typeof updater === 'function' ? updater(prev) : updater;
      saveCockpitSettings(next);
      return next;
    });
  }, []);

  const panLogRef = useRef<(from: CameraZone, to: CameraZone, camX: number, trigger: string) => void>(() => {});
  const {zone, panTo} = useHudCamera({
    stageRef,
    reticleRef,
    enabled: mode !== 'Focus' && !admin,
    edgePan: cockpit.edgePan && !quiet && !editHud,
    tiltWings: cockpit.tiltWings,
    quiet,
    blocked: catalogOpen || paletteOpen || admin,
    onPan: (from, to, camX, trigger) => panLogRef.current(from, to, camX, trigger),
  });

  const {perf, recordIpc, recordPan, recordError} = useDesktopTelemetry({
    ready: phase === 'ready' && telemetry !== undefined,
    zone,
    mode,
    active: !admin,
  });
  panLogRef.current = recordPan;

  const refreshWorkspace = useCallback(async () => {
    try {
      const [taskRes, logs] = await Promise.all([
        fetchWorkspaceTasks({include_closed: true}),
        fetchPilotLog({limit: 100}),
      ]);
      setWsTasks(taskRes.tasks);
      setRepos(taskRes.repos);
      setLogEntries(logs);
    } catch {
      /* keep current workspace snapshot if bridge is temporarily unavailable */
    }
  }, []);

  const openCommands = useCallback(() => {
    if (commands.current && !commands.current.open) {
      setPaletteOpen(true);
      commands.current.showModal();
    }
  }, []);

  useEffect(() => {
    const syncHash = () => setAdmin(location.hash === '#admin');
    const shortcuts = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.code === 'KeyK') {
        e.preventDefault();
        openCommands();
      } else if ((e.ctrlKey || e.metaKey) && e.code === 'KeyE') {
        e.preventDefault();
        setEditHud(prev => !prev);
      } else if (e.altKey && !e.ctrlKey && !e.metaKey) {
        if (e.key === '1') { e.preventDefault(); setCenterTab('chat'); panTo(0, 'tab'); }
        else if (e.key === '2') { e.preventDefault(); setCenterTab('tasks'); panTo(0, 'tab'); }
        else if (e.key === '3') { e.preventDefault(); setCenterTab('log'); panTo(0, 'tab'); }
      } else if (e.key === 'Escape') {
        if (catalogOpen) setCatalogOpen(false);
        else if (editHud) setEditHud(false);
      }
    };
    window.addEventListener('keydown', shortcuts);
    window.addEventListener('hashchange', syncHash);
    return () => {
      window.removeEventListener('keydown', shortcuts);
      window.removeEventListener('hashchange', syncHash);
    };
  }, [catalogOpen, editHud, openCommands, panTo]);

  const fail = useCallback((code: unknown) => {
    const key = String(code);
    recordError(key);
    setError(ERRORS[key] || ERRORS.runtime);
    setPhase('error');
  }, [recordError]);

  const load = useCallback(async () => {
    setPhase('loading');
    const t0 = performance.now();
    try {
      const snap = await fetchHistory();
      recordIpc(performance.now() - t0);
      sigRef.current = snapshotSig(snap);
      stickBottomRef.current = true;
      setMessages(snap.messages);
      setName(snap.name);
      if (snap.telemetry) setTelemetry(snap.telemetry);
      setPhase('ready');
    } catch (e) { fail(e); }
  }, [fail, recordIpc]);

  useEffect(() => {
    void load();
    void migrateLegacyLocalStorage().finally(() => { void refreshWorkspace(); });
  }, [load, refreshWorkspace]);

  // Background live sync (Telegram turns, PILOT LOG, host resources, workers & telemetry)
  useEffect(() => {
    if (phase !== 'ready' || admin || !telemetry) return;
    let alive = true;
    let inflight = false;
    const intervalMs = telemetry.connection === 'service' ? 3500 : 10000;
    const id = window.setInterval(async () => {
      if (!alive || inflight || document.visibilityState !== 'visible') return;
      inflight = true;
      const t0 = performance.now();
      try {
        const snap = await fetchHistory();
        recordIpc(performance.now() - t0);
        if (!alive) return;
        const sig = snapshotSig(snap);
        if (sig !== sigRef.current) {
          const el = log.current;
          stickBottomRef.current = !el || (el.scrollHeight - el.scrollTop - el.clientHeight < 120);
          sigRef.current = sig;
          setMessages(snap.messages);
          setName(snap.name);
          if (snap.telemetry) setTelemetry(snap.telemetry);
          void refreshWorkspace();
        }
      } catch { /* keep current view until next poll or manual refresh */ }
      finally { inflight = false; }
    }, intervalMs);
    return () => { alive = false; window.clearInterval(id); };
  }, [telemetry?.connection, phase, admin, recordIpc, telemetry, refreshWorkspace]);

  useEffect(() => {
    if (centerTab !== 'chat' || highlightIdx !== null) return;
    if (log.current && stickBottomRef.current) {
      log.current.scrollTop = log.current.scrollHeight;
    }
    if (phase === 'ready' && zone === 0 && !catalogOpen && !paletteOpen) {
      input.current?.focus();
    }
  }, [messages, phase, admin, zone, centerTab, catalogOpen, paletteOpen, highlightIdx]);

  async function send() {
    if (!canSend) return;
    const text = draft.trim();
    const nowIso = new Date().toISOString();
    stickBottomRef.current = true;
    setMessages(prev => [...prev, {role: 'user', text, ts: nowIso, channel: 'cli'}]);
    setPhase('sending');
    setDraft('');
    const t0 = performance.now();
    try {
      const res = await sendMessage(text, Boolean(telemetry?.telegram && cockpit.mirrorToTelegram));
      recordIpc(performance.now() - t0);
      stickBottomRef.current = true;
      setMirrorWarn(res.mirrored === false);
      setMessages(prev => {
        const next: Message[] = [...prev, {role: 'assistant', text: res.reply, ts: new Date().toISOString(), channel: 'cli'}];
        sigRef.current = snapshotSig({name, messages: next, telemetry: res.telemetry ?? telemetry});
        return next;
      });
      if (res.telemetry) setTelemetry(res.telemetry);
      setPhase('ready');
      void refreshWorkspace();
    } catch (e) {
      setDraft(text);
      setMessages(prev => prev.slice(0, -1));
      fail(e);
    }
  }

  const handleRotate = useCallback(async () => {
    setPhase('loading');
    const t0 = performance.now();
    try {
      const snap = await rotateEpoch();
      recordIpc(performance.now() - t0);
      sigRef.current = snapshotSig(snap);
      stickBottomRef.current = true;
      setMessages(snap.messages);
      setName(snap.name);
      if (snap.telemetry) setTelemetry(snap.telemetry);
      setPhase('ready');
    } catch (e) { fail(e); }
  }, [fail, recordIpc]);

  const handleProbeLlm = useCallback(async () => {
    setProbing(true);
    const t0 = performance.now();
    try {
      const snap = await probeLlm();
      recordIpc(performance.now() - t0);
      if (snap.telemetry) setTelemetry(snap.telemetry);
    } catch { /* ignore transient probe errors */ }
    finally { setProbing(false); }
  }, [recordIpc]);

  const handleLaunchTool = useCallback(async (tool: 'browser' | 'terminal') => {
    void emitTelemetry({kind: 'action', name: `launch_${tool}`});
    const ok = await launchTool(tool);
    const msg = ok
      ? (tool === 'browser' ? 'Браузер запущен' : 'Терминал запущен')
      : 'Приложение для запуска не найдено';
    setLaunchStatus(msg);
    flashToast(msg);
    window.setTimeout(() => setLaunchStatus(''), 3200);
  }, [flashToast]);

  const handleJump = useCallback((index: number) => {
    setCenterTab('chat');
    panTo(0, 'search');
    setHighlightIdx(index);
    window.setTimeout(() => {
      const node = log.current?.children[index] as HTMLElement | undefined;
      node?.scrollIntoView({block: 'center', behavior: quiet ? 'instant' : 'smooth'});
    }, 80);
    window.setTimeout(() => setHighlightIdx(null), 1600);
  }, [panTo, quiet]);

  const openTaskTab = useCallback((taskId?: string) => {
    if (taskId) setSelectedTaskId(taskId);
    setCenterTab('tasks');
    panTo(0, 'tab');
  }, [panTo]);

  const openPilotLogTab = useCallback(() => {
    setCenterTab('log');
    panTo(0, 'tab');
  }, [panTo]);

  const sendToChat = useCallback((prompt: string) => {
    setDraft(prompt);
    setCenterTab('chat');
    panTo(0, 'tab');
    window.setTimeout(() => input.current?.focus(), 60);
  }, [panTo]);

  const handleQuickLog = useCallback(async (kind: PilotLogKind, text: string) => {
    await appendPilotLog({
      kind,
      title: firstLineTitle(text),
      body: text,
      scope: mode === 'Personal' ? 'personal' : (telemetry?.mounts[0] || 'personal'),
    });
    await refreshWorkspace();
    flashToast('Записано в PILOT LOG');
  }, [mode, telemetry?.mounts, refreshWorkspace, flashToast]);

  const handleQuickAddTask = useCallback(async (title: string) => {
    await createWorkspaceTask({title, space: 'solo', priority: 'P2'});
    await refreshWorkspace();
  }, [refreshWorkspace]);

  const handleToggleTaskDone = useCallback(async (task: WorkspaceTask) => {
    await setWorkspaceTaskStatus(task.id, task.status === 'done' ? 'todo' : 'done');
    await refreshWorkspace();
  }, [refreshWorkspace]);

  async function handleMessageToLog(m: Message) {
    try {
      await appendPilotLog({
        kind: 'note',
        title: firstLineTitle(m.text),
        body: m.text.slice(0, 4000),
        scope: mode === 'Personal' ? 'personal' : (telemetry?.mounts[0] || 'personal'),
        event_id: m.id ?? null,
      });
      await refreshWorkspace();
      flashToast('Сохранено в PILOT LOG');
    } catch (e) {
      flashToast(String(e));
    }
  }

  async function handleMessageToTask(m: Message) {
    try {
      const created = await createWorkspaceTask({
        title: firstLineTitle(m.text),
        description: m.text.slice(0, 4000),
        space: 'solo',
        priority: 'P2',
      });
      await refreshWorkspace();
      openTaskTab(created.id);
    } catch (e) {
      flashToast(String(e));
    }
  }

  // Cockpit panel management (used inside Edit HUD mode & Plugin Catalog)
  const addPlugin = useCallback((id: PluginId, side: WingSide) => {
    updateCockpit(prev => {
      if (prev.panels.some(p => p.id === id)) return prev;
      const spec = PLUGIN_MAP[id];
      return {...prev, panels: [...prev.panels, {id, side, size: spec.defaultSize}]};
    });
    void emitTelemetry({kind: 'action', name: `add_${id}`});
  }, [updateCockpit]);

  const removePlugin = useCallback((id: PluginId) => {
    updateCockpit(prev => ({...prev, panels: prev.panels.filter(p => p.id !== id)}));
    void emitTelemetry({kind: 'action', name: `remove_${id}`});
  }, [updateCockpit]);

  const resizePlugin = useCallback((id: PluginId, nextSize: PanelSize) => {
    updateCockpit(prev => ({
      ...prev,
      panels: prev.panels.map(p => p.id === id ? {...p, size: nextSize} : p),
    }));
  }, [updateCockpit]);

  const swapPluginSide = useCallback((id: PluginId) => {
    updateCockpit(prev => ({
      ...prev,
      panels: prev.panels.map(p => p.id === id ? {...p, side: p.side === 'left' ? 'right' : 'left'} : p),
    }));
  }, [updateCockpit]);

  const movePlugin = useCallback((dragId: PluginId, targetSide: WingSide, beforeId?: PluginId) => {
    updateCockpit(prev => {
      const moving = prev.panels.find(p => p.id === dragId);
      if (!moving) return prev;
      const rest = prev.panels.filter(p => p.id !== dragId);
      const updated = {...moving, side: targetSide};
      if (beforeId) {
        const idx = rest.findIndex(p => p.id === beforeId);
        if (idx >= 0) {
          rest.splice(idx, 0, updated);
          return {...prev, panels: rest};
        }
      }
      return {...prev, panels: [...rest, updated]};
    });
  }, [updateCockpit]);

  const leftPanels = useMemo(() => {
    const list = cockpit.panels.filter(p => p.side === 'left');
    if (mode === 'Personal') {
      return [...list].sort((a, b) => (a.id === 'note' ? -1 : b.id === 'note' ? 1 : 0));
    }
    return list;
  }, [cockpit.panels, mode]);

  const rightPanels = useMemo(() => cockpit.panels.filter(p => p.side === 'right'), [cockpit.panels]);

  const cockpitCtx: CockpitContext = useMemo(() => ({
    cockpit,
    messages,
    telemetry,
    perf,
    tasks: wsTasks,
    logEntries,
    busy: phase === 'loading' || phase === 'sending',
    probing,
    launchStatus,
    onQuickLog: handleQuickLog,
    onOpenPilotLog: openPilotLogTab,
    onJumpToMessage: handleJump,
    onQuickAddTask: handleQuickAddTask,
    onToggleTaskDone: handleToggleTaskDone,
    onOpenTask: openTaskTab,
    onRotate: () => void handleRotate(),
    onProbeLlm: () => void handleProbeLlm(),
    onRefresh: () => { void load(); void refreshWorkspace(); },
    onToggleMirror: () => {
      setMirrorWarn(false);
      updateCockpit(prev => ({...prev, mirrorToTelegram: !prev.mirrorToTelegram}));
    },
    onLaunchTool: tool => void handleLaunchTool(tool),
    onFocusMode: () => setMode('Focus'),
    onOpenAdmin: () => { location.hash = 'admin'; },
  }), [
    cockpit, messages, telemetry, perf, wsTasks, logEntries, phase, probing, launchStatus,
    handleQuickLog, openPilotLogTab, handleJump, handleQuickAddTask, handleToggleTaskDone,
    openTaskTab, handleRotate, handleProbeLlm, load, refreshWorkspace, updateCockpit, handleLaunchTool,
  ]);

  if (admin) {
    return <Admin onClose={() => { location.hash = ''; }} onApply={(m, q) => { setMode(m); setQuiet(q); }}/>;
  }

  const focusMode = mode === 'Focus';
  const openTasksCount = wsTasks.filter(t => t.status !== 'done' && t.status !== 'cancelled').length;
  const teamUnread = wsTasks.reduce((acc, t) => acc + t.unread_count, 0);

  const cycleMode = () => {
    const idx = MODE_ORDER.indexOf(mode as typeof MODE_ORDER[number]);
    setMode(MODE_ORDER[(idx + 1) % MODE_ORDER.length]);
  };

  return (
    <main
      className={`app studio ${quiet ? 'quiet' : ''} ${!cockpit.tiltWings ? 'flat-hud' : ''} ${focusMode ? 'focus-mode' : ''} ${editHud ? 'edit-hud-active' : ''}`}
      data-zone={zone}
    >
      {/* Atmospheric CyberArch deep backdrop & horizon grid */}
      <div className="holo-space" aria-hidden="true">
        <div className="holo-horizon"/>
      </div>

      {/* Ultra-slim frameless top telemetry ribbon (de-cluttered!) */}
      <header className="studio-ribbon">
        <div className="ribbon-left">
          <strong className="brand-mark" onClick={() => panTo(0, 'brand')}>
            ESQUADRA
          </strong>
          {telemetry && (
            <span className={`ribbon-status ${telemetry.connection}`}>
              <i/>{telemetry.connection === 'service' ? 'SERVICE' : 'LOCAL'}
            </span>
          )}
          {telemetry && (
            <span className={`ribbon-stat ${telemetry.ctx_pct >= 75 ? 'hot' : ''}`}>
              EP#{telemetry.epoch_id} · CTX {telemetry.ctx_pct.toFixed(0)}%
            </span>
          )}
          {toast && <span className="ribbon-toast" role="status">{toast}</span>}
        </div>

        {!focusMode && (
          <div className="cam-reticle-wrap" role="group" aria-label="Камера HUD">
            <button type="button" className={zone === -1 ? 'active' : ''} onClick={() => panTo(-1, 'reticle')}>NAV</button>
            <div className="cam-reticle" ref={reticleRef} onClick={() => panTo(0, 'reticle')} title="Центрировать камеру (Ctrl+2)">
              <span className="reticle-track"/>
              <span className="reticle-needle"/>
            </div>
            <button type="button" className={zone === 1 ? 'active' : ''} onClick={() => panTo(1, 'reticle')}>OPS</button>
            <button
              type="button"
              className={`reticle-lock ${cockpit.edgePan ? 'auto' : 'locked'}`}
              title={cockpit.edgePan ? 'Плавная камера включена (нажмите чтобы зафиксировать)' : 'Камера зафиксирована (ручное управление)'}
              aria-label={cockpit.edgePan ? 'Зафиксировать камеру' : 'Включить плавную камеру'}
              aria-pressed={!cockpit.edgePan}
              onClick={() => updateCockpit(prev => ({...prev, edgePan: !prev.edgePan}))}
            >
              {cockpit.edgePan ? <Unlock size={11}/> : <Lock size={11}/>}
            </button>
          </div>
        )}

        <div className="ribbon-right">
          <ThemePicker/>
          {telemetry?.telegram && (
            <button
              type="button"
              className={`ribbon-btn ${cockpit.mirrorToTelegram ? 'on' : ''}`}
              aria-pressed={cockpit.mirrorToTelegram}
              title={cockpit.mirrorToTelegram
                ? 'Mirror to TG включён: диалог Desktop дублируется в Telegram'
                : 'Включить Mirror to TG'}
              onClick={() => {
                setMirrorWarn(false);
                updateCockpit(prev => ({...prev, mirrorToTelegram: !prev.mirrorToTelegram}));
              }}
            >
              <Radio size={11}/> TG {cockpit.mirrorToTelegram ? 'ON' : 'OFF'}
            </button>
          )}
          <button
            type="button"
            className={`ribbon-btn ${focusMode ? 'hot' : ''}`}
            title="Переключить режим Work / Personal / Focus"
            onClick={cycleMode}
          >
            {focusMode ? <Focus size={11}/> : <Layers size={11}/>} {mode.toUpperCase()}
          </button>
          <button
            type="button"
            className={`ribbon-btn ${editHud ? 'hot' : ''}`}
            aria-pressed={editHud}
            title="Режим редактирования HUD (Ctrl+E)"
            onClick={() => setEditHud(prev => !prev)}
          >
            {editHud ? <Check size={11}/> : <Sliders size={11}/>} {editHud ? 'DONE' : 'EDIT HUD'}
          </button>
        </div>
      </header>

      {/* Contextual Edit HUD bar — visible ONLY while editing */}
      {editHud && (
        <div className="edit-hud-strip" role="region" aria-label="Режим редактирования HUD">
          <span>EDIT HUD // Перетаскивайте панели за ⠿, меняйте S/M/L или переносите между крыльями</span>
          <div className="edit-hud-actions">
            <button
              type="button"
              className="hairline-btn active"
              onClick={() => { setCatalogSide(zone === -1 ? 'left' : 'right'); setCatalogOpen(true); }}
            >
              <Plus size={12}/> Каталог плагинов
            </button>
            <button type="button" className="hairline-btn" onClick={() => setEditHud(false)}>
              <Check size={12}/> Готово
            </button>
          </div>
        </div>
      )}

      <dialog ref={commands} aria-label="Быстрые команды" onClose={() => setPaletteOpen(false)}>
        <h2><Compass size={15}/> // COMMANDS</h2>
        <form method="dialog">
          <button onClick={() => { setCenterTab('chat'); panTo(0, 'palette'); }}>Открыть CHAT (диалог с Entity) · Alt+1</button>
          <button onClick={() => openTaskTab()}>Открыть TASKS (Solo и командное репо) · Alt+2</button>
          <button onClick={() => openPilotLogTab()}>Открыть PILOT LOG (журнал идей и проблем) · Alt+3</button>
          {!focusMode && <>
            <button onClick={() => panTo(-1, 'palette')}>Камера: 01 Левое крыло · Ctrl+1</button>
            <button onClick={() => panTo(0, 'palette')}>Камера: 02 Центр · Ctrl+2</button>
            <button onClick={() => panTo(1, 'palette')}>Камера: 03 Правое крыло · Ctrl+3</button>
          </>}
          <button onClick={() => setEditHud(prev => !prev)}>{editHud ? 'Выйти из Edit HUD · Ctrl+E' : 'Включить Edit HUD · Ctrl+E'}</button>
          <button onClick={() => setCatalogOpen(true)}>Каталог HUD-плагинов и настройки камеры</button>
          <button onClick={() => void handleLaunchTool('browser')}>Открыть браузер</button>
          <button onClick={() => void handleLaunchTool('terminal')}>Открыть терминал</button>
          <button onClick={() => void handleProbeLlm()}>Проверить подключение к LLM</button>
          {telemetry?.telegram && (
            <button onClick={() => updateCockpit(prev => ({...prev, mirrorToTelegram: !prev.mirrorToTelegram}))}>
              {cockpit.mirrorToTelegram ? 'Telegram: выключить Mirror to TG' : 'Telegram: включить Mirror to TG'}
            </button>
          )}
          {MODE_ORDER.map(m => <button key={m} onClick={() => setMode(m)}>Режим: {m}</button>)}
          <button onClick={() => { void load(); void refreshWorkspace(); }}>Обновить историю, задачи и PILOT LOG</button>
          <button onClick={() => { location.hash = 'admin'; }}>Administration</button>
          <button>Закрыть · Esc</button>
        </form>
      </dialog>

      <PluginCatalog
        open={catalogOpen}
        defaultTargetSide={catalogSide}
        cockpit={cockpit}
        onChange={next => updateCockpit(next)}
        onAddPlugin={addPlugin}
        onRemovePlugin={removePlugin}
        onClose={() => setCatalogOpen(false)}
      />

      <div className="hud-viewport">
        <div className="hud-stage" ref={stageRef} data-zone={zone}>
          {!focusMode && (
            <HoloWing
              side="left"
              title="01 // NAV & LOG"
              panels={leftPanels}
              ctx={cockpitCtx}
              active={zone === -1}
              editMode={editHud}
              onFocusWing={() => panTo(-1, 'wing')}
              onResize={resizePlugin}
              onMove={movePlugin}
              onSwapSide={swapPluginSide}
              onRemove={removePlugin}
              onOpenCatalog={s => { setCatalogSide(s); setCatalogOpen(true); }}
            />
          )}

          <section
            className={`workspace ${zone === 0 || focusMode ? 'wing-active' : 'wing-peek'}`}
            onClick={() => { if (!focusMode && zone !== 0) panTo(0, 'wing'); }}
          >
            <div className="workspace-top">
              <div className="ws-identity">
                <b><span>✳</span> {name}</b>
              </div>

              <nav className="center-tabs" role="tablist" aria-label="Разделы кокпита">
                <button
                  type="button"
                  role="tab"
                  aria-selected={centerTab === 'chat'}
                  className={centerTab === 'chat' ? 'active' : ''}
                  onClick={e => { e.stopPropagation(); setCenterTab('chat'); }}
                >
                  <MessageSquare size={12}/> CHAT
                  {phase === 'sending' && <em className="tab-pulse">…</em>}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={centerTab === 'tasks'}
                  className={centerTab === 'tasks' ? 'active' : ''}
                  onClick={e => { e.stopPropagation(); setCenterTab('tasks'); }}
                >
                  <CheckSquare size={12}/> TASKS
                  <span className="tab-count">{openTasksCount}</span>
                  {teamUnread > 0 && <em className="unread-dot">+{teamUnread}</em>}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={centerTab === 'log'}
                  className={centerTab === 'log' ? 'active' : ''}
                  onClick={e => { e.stopPropagation(); setCenterTab('log'); }}
                >
                  <BookOpen size={12}/> PILOT LOG
                  <span className="tab-count">{logEntries.length}</span>
                </button>
              </nav>

              <button
                type="button"
                className="ws-refresh-btn"
                aria-label="Обновить всё"
                title="Обновить историю, задачи и PILOT LOG"
                onClick={e => { e.stopPropagation(); void load(); void refreshWorkspace(); }}
                disabled={phase === 'loading' || phase === 'sending'}
              >
                <RefreshCw size={14} className={phase === 'loading' ? 'spin' : ''}/>
              </button>
            </div>

            {centerTab === 'chat' && (
              <>
                <div className="messages" role="log" ref={log}>
                  {messages.map((m, i) => (
                    <article key={m.id ?? i} className={`${m.role}-message ${highlightIdx === i ? 'flash' : ''}`}>
                      <div className="msg-head">
                        <b>{m.role === 'user' ? 'Вы' : name}</b>
                        {m.channel === 'telegram' && <span className="chan-tg">TG</span>}
                        {m.ts && <span className="msg-time">{shortTime(m.ts)}</span>}
                        <span className="msg-actions">
                          <button type="button" title="Сохранить в PILOT LOG" onClick={() => void handleMessageToLog(m)}>
                            <BookOpen size={11}/> В лог
                          </button>
                          <button type="button" title="Создать задачу из сообщения" onClick={() => void handleMessageToTask(m)}>
                            <Plus size={11}/> В задачу
                          </button>
                        </span>
                      </div>
                      <div className="msg-body">{m.text}</div>
                    </article>
                  ))}
                  {phase === 'ready' && !messages.length && (
                    <div className="empty">
                      <span>✳</span>
                      <strong>С чего начнём?</strong>
                      <small>Ведите мышь к краям экрана для плавного панорамирования HUD или переключитесь на TASKS и PILOT LOG.</small>
                    </div>
                  )}
                  {phase === 'loading' && <p className="status-line">Синхронизация истории и телеметрии…</p>}
                  {phase === 'sending' && <p className="status-line pulse">Entity думает… (TASKS и PILOT LOG работают без задержек)</p>}
                </div>

                {phase === 'error' && (
                  <div role="alert">
                    {error}{' '}
                    <button type="button" onClick={() => void load()}>Обновить историю</button>
                  </div>
                )}
                {mirrorWarn && phase === 'ready' && (
                  <div className="mirror-warn" role="status">
                    Ответ получен, но не удалось продублировать в Telegram (проверьте сеть/токен).
                  </div>
                )}

                <div className="composer">
                  <textarea
                    ref={input}
                    aria-label="Сообщение"
                    placeholder="Напишите сообщение… (например: «Запиши в pilot log идею: …»)"
                    value={draft}
                    readOnly={phase === 'sending'}
                    onChange={e => setDraft(e.target.value)}
                    onKeyDown={e => {
                      if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        void send();
                      }
                    }}
                  />
                  <button type="button" aria-label="Отправить" disabled={!canSend} onClick={() => void send()}>
                    <ArrowUp size={16}/>
                  </button>
                </div>
                <small className="composer-foot">
                  <span>{size > 65536 ? 'Сообщение больше 64 КБ' : 'Enter — отправить · Shift+Enter — новая строка'}</span>
                  <span className="hint-cam">Alt+1/2/3 · Ctrl+E — Edit HUD · Ctrl+K</span>
                </small>
              </>
            )}

            {centerTab === 'tasks' && (
              <TasksPanel
                tasks={wsTasks}
                repos={repos}
                selectedTaskId={selectedTaskId}
                onSelectTask={setSelectedTaskId}
                onRefresh={refreshWorkspace}
                onSendToChat={sendToChat}
              />
            )}

            {centerTab === 'log' && (
              <PilotLogPanel
                entries={logEntries}
                repos={repos}
                mounts={telemetry?.mounts ?? []}
                onRefresh={refreshWorkspace}
                onOpenTask={openTaskTab}
                onSendToChat={sendToChat}
              />
            )}
          </section>

          {!focusMode && (
            <HoloWing
              side="right"
              title="03 // OPS & CORE"
              panels={rightPanels}
              ctx={cockpitCtx}
              active={zone === 1}
              editMode={editHud}
              onFocusWing={() => panTo(1, 'wing')}
              onResize={resizePlugin}
              onMove={movePlugin}
              onSwapSide={swapPluginSide}
              onRemove={removePlugin}
              onOpenCatalog={s => { setCatalogSide(s); setCatalogOpen(true); }}
            />
          )}
        </div>
      </div>

      {/* Minimalist CyberArch notched bottom dock */}
      <CyberDock
        activeTab={centerTab}
        openTasksCount={openTasksCount}
        teamUnread={teamUnread}
        logCount={logEntries.length}
        editHud={editHud}
        onSelectTab={tab => { setCenterTab(tab); panTo(0, 'dock'); }}
        onLaunchTool={tool => void handleLaunchTool(tool)}
        onToggleEditHud={() => setEditHud(prev => !prev)}
        onOpenCommands={openCommands}
      />
    </main>
  );
}

createRoot(document.getElementById('root')!).render(<App/>);
