import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  ArrowUp, ChevronLeft, ChevronRight, Circle, Compass, Focus, Layers, Lock, Plus, Radio, RefreshCw, Unlock,
} from 'lucide-react';
import './style.css';
import Admin, {readConfig} from './Admin';
import {ThemePicker} from './ThemePicker';
import {
  CockpitSettings, ERRORS, Message, PanelSize, PluginId, SessionTask, Telemetry, WingSide,
  emitTelemetry, fetchHistory, launchTool, probeLlm, readCockpitSettings, readTasks,
  rotateEpoch, saveCockpitSettings, saveTasks, sendMessage,
} from './bridge';
import {CameraZone, useHudCamera} from './camera';
import {useDesktopTelemetry} from './telemetry';
import {HoloWing} from './plugins/HoloWing';
import {PluginCatalog} from './plugins/PluginCatalog';
import {CockpitContext, PLUGIN_MAP} from './plugins/registry';
import './desktop.css';
import './iris.css';

const MODES = {Work: Layers, Personal: Circle, Focus};
const ZONES: [CameraZone, string][] = [[-1, '01 NAV'], [0, '02 CHAT'], [1, '03 OPS']];

function shortTime(ts?: string): string {
  if (!ts) return '';
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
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
  const [catalogOpen, setCatalogOpen] = useState(false);
  const [catalogSide, setCatalogSide] = useState<WingSide>('right');
  const [paletteOpen, setPaletteOpen] = useState(false);
  const commands = useRef<HTMLDialogElement>(null);

  const [tasks, setTasks] = useState<SessionTask[]>(readTasks);
  const [name, setName] = useState('Entity');
  const [messages, setMessages] = useState<Message[]>([]);
  const [telemetry, setTelemetry] = useState<Telemetry | undefined>(undefined);
  const [draft, setDraft] = useState('');
  const [note, setNote] = useState(() => {
    try { return localStorage.getItem('evi-note') || ''; } catch { return ''; }
  });
  const [noteSaved, setNoteSaved] = useState(true);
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

  const updateCockpit = useCallback((updater: CockpitSettings | ((prev: CockpitSettings) => CockpitSettings)) => {
    setCockpit(prev => {
      const next = typeof updater === 'function' ? updater(prev) : updater;
      saveCockpitSettings(next);
      return next;
    });
  }, []);

  const updateTasks = useCallback((updater: (prev: SessionTask[]) => SessionTask[]) => {
    setTasks(prev => {
      const next = updater(prev);
      saveTasks(next);
      return next;
    });
  }, []);

  const panLogRef = useRef<(from: CameraZone, to: CameraZone, trigger: string) => void>(() => {});
  const {zone, edgeCue, panTo, step} = useHudCamera({
    enabled: mode !== 'Focus' && !admin,
    edgePan: cockpit.edgePan && !quiet,
    blocked: catalogOpen || paletteOpen || admin,
    onPan: (from, to, trigger) => panLogRef.current(from, to, trigger),
  });

  const {perf, recordIpc, recordPan, recordError} = useDesktopTelemetry({
    ready: phase === 'ready' && telemetry !== undefined,
    zone,
    mode,
    active: !admin,
  });
  panLogRef.current = recordPan;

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
      } else if (e.key === 'Escape' && catalogOpen) {
        setCatalogOpen(false);
      }
    };
    window.addEventListener('keydown', shortcuts);
    window.addEventListener('hashchange', syncHash);
    return () => {
      window.removeEventListener('keydown', shortcuts);
      window.removeEventListener('hashchange', syncHash);
    };
  }, [catalogOpen, openCommands]);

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

  useEffect(() => { void load(); }, [load]);

  // Background live sync (Telegram messages, host resources, workers & telemetry)
  useEffect(() => {
    if (phase !== 'ready' || admin || !telemetry) return;
    let alive = true;
    let inflight = false;
    const intervalMs = telemetry.connection === 'service' ? 4000 : 10000;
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
        }
      } catch { /* keep current view until next poll or manual refresh */ }
      finally { inflight = false; }
    }, intervalMs);
    return () => { alive = false; window.clearInterval(id); };
  }, [telemetry?.connection, phase, admin, recordIpc, telemetry]);

  useEffect(() => {
    if (highlightIdx !== null) return;
    if (log.current && stickBottomRef.current) {
      log.current.scrollTop = log.current.scrollHeight;
    }
    if (phase === 'ready' && zone === 0 && !catalogOpen && !paletteOpen) {
      input.current?.focus();
    }
  }, [messages, phase, admin, zone, catalogOpen, paletteOpen, highlightIdx]);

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
    setLaunchStatus(ok
      ? (tool === 'browser' ? 'Браузер запущен.' : 'Терминал запущен.')
      : 'Не удалось найти системное приложение для запуска.');
    window.setTimeout(() => setLaunchStatus(''), 3200);
  }, []);

  const handleJump = useCallback((index: number) => {
    panTo(0, 'search');
    setHighlightIdx(index);
    window.setTimeout(() => {
      const node = log.current?.children[index] as HTMLElement | undefined;
      node?.scrollIntoView({block: 'center', behavior: quiet ? 'instant' : 'smooth'});
    }, 80);
    window.setTimeout(() => setHighlightIdx(null), 1600);
  }, [panTo, quiet]);

  const handleNoteChange = useCallback((val: string) => {
    setNote(val);
    try { localStorage.setItem('evi-note', val); setNoteSaved(true); }
    catch { setNoteSaved(false); }
  }, []);

  // Cockpit panel management: add, remove, resize, reorder & drag across wings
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
    tasks,
    note,
    noteSaved,
    busy: phase === 'loading' || phase === 'sending',
    probing,
    launchStatus,
    onNoteChange: handleNoteChange,
    onJumpToMessage: handleJump,
    onAddTask: text => updateTasks(prev => [...prev, {id: `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, text, done: false}]),
    onToggleTask: id => updateTasks(prev => prev.map(t => t.id === id ? {...t, done: !t.done} : t)),
    onDeleteTask: id => updateTasks(prev => prev.filter(t => t.id !== id)),
    onRotate: () => void handleRotate(),
    onProbeLlm: () => void handleProbeLlm(),
    onRefresh: () => void load(),
    onToggleMirror: () => {
      setMirrorWarn(false);
      updateCockpit(prev => ({...prev, mirrorToTelegram: !prev.mirrorToTelegram}));
    },
    onLaunchTool: tool => void handleLaunchTool(tool),
    onFocusMode: () => setMode('Focus'),
    onOpenAdmin: () => { location.hash = 'admin'; },
  }), [
    cockpit, messages, telemetry, perf, tasks, note, noteSaved, phase, probing, launchStatus,
    handleNoteChange, handleJump, updateTasks, handleRotate, handleProbeLlm, load, updateCockpit, handleLaunchTool,
  ]);

  if (admin) {
    return <Admin onClose={() => { location.hash = ''; }} onApply={(m, q) => { setMode(m); setQuiet(q); }}/>;
  }

  const focusMode = mode === 'Focus';
  const showLeftCue = !focusMode && zone > -1;
  const showRightCue = !focusMode && zone < 1;

  return (
    <main className={`app studio ${quiet ? 'quiet' : ''} ${!cockpit.tiltWings ? 'flat-hud' : ''} ${focusMode ? 'focus-mode' : ''}`} data-zone={zone}>
      <div className="holo-space" aria-hidden="true"/>

      <header className="studio-bar">
        <strong className="brand-mark" onClick={() => panTo(0)}>
          ESQUADRA <span>// COCKPIT</span>
        </strong>

        <nav className="mode-switch" aria-label="Режим отображения">
          {Object.entries(MODES).map(([m, Icon]) => (
            <button key={m} className={mode === m ? 'active' : ''} aria-pressed={mode === m} onClick={() => setMode(m)}>
              <Icon size={14}/>{m}
            </button>
          ))}
        </nav>

        {!focusMode && (
          <div className="camera-compass" role="group" aria-label="Камера HUD">
            <button type="button" className="compass-arrow" aria-label="Камера влево" disabled={zone === -1} onClick={() => step(-1)}>
              <ChevronLeft size={14}/>
            </button>
            {ZONES.map(([z, label]) => (
              <button
                type="button"
                key={z}
                className={zone === z ? 'active' : ''}
                aria-pressed={zone === z}
                onClick={() => panTo(z)}
              >
                {label}
              </button>
            ))}
            <button type="button" className="compass-arrow" aria-label="Камера вправо" disabled={zone === 1} onClick={() => step(1)}>
              <ChevronRight size={14}/>
            </button>
            <button
              type="button"
              className={`compass-lock ${cockpit.edgePan ? 'auto' : 'locked'}`}
              title={cockpit.edgePan ? 'Авто-сдвиг камеры от краёв включён' : 'Камера зафиксирована (ручное управление)'}
              aria-label={cockpit.edgePan ? 'Зафиксировать камеру' : 'Включить авто-сдвиг камеры'}
              aria-pressed={!cockpit.edgePan}
              onClick={() => updateCockpit(prev => ({...prev, edgePan: !prev.edgePan}))}
            >
              {cockpit.edgePan ? <Unlock size={13}/> : <Lock size={13}/>}
              <span>{cockpit.edgePan ? 'AUTO' : 'LOCK'}</span>
            </button>
          </div>
        )}

        <div className="header-actions">
          <ThemePicker/>
          <button
            type="button"
            onClick={() => { setCatalogSide(zone === -1 ? 'left' : 'right'); setCatalogOpen(true); }}
            title="Добавить HUD-панель или настроить кокпит"
          >
            <Plus size={13}/> Панель
          </button>
          <button type="button" onClick={openCommands}>Ctrl K</button>
          <a className="admin-entry" href="#admin">ADMIN</a>
        </div>
      </header>

      <dialog ref={commands} aria-label="Быстрые команды" onClose={() => setPaletteOpen(false)}>
        <h2><Compass size={16}/> // COMMANDS</h2>
        <form method="dialog">
          {!focusMode && <>
            <button onClick={() => panTo(-1, 'palette')}>Камера: 01 Левое крыло · Ctrl+1</button>
            <button onClick={() => panTo(0, 'palette')}>Камера: 02 Чат Entity · Ctrl+2</button>
            <button onClick={() => panTo(1, 'palette')}>Камера: 03 Правое крыло · Ctrl+3</button>
          </>}
          <button onClick={() => setCatalogOpen(true)}>Кокпит: добавить / убрать HUD-панели</button>
          <button onClick={() => void handleLaunchTool('browser')}>Открыть браузер</button>
          <button onClick={() => void handleLaunchTool('terminal')}>Открыть терминал</button>
          <button onClick={() => void handleProbeLlm()}>Проверить подключение к LLM</button>
          {telemetry?.telegram && (
            <button onClick={() => updateCockpit(prev => ({...prev, mirrorToTelegram: !prev.mirrorToTelegram}))}>
              {cockpit.mirrorToTelegram ? 'Telegram: выключить Mirror to TG' : 'Telegram: включить Mirror to TG'}
            </button>
          )}
          {Object.keys(MODES).map(m => <button key={m} onClick={() => setMode(m)}>Режим: {m}</button>)}
          <button onClick={() => void load()}>Обновить историю и телеметрию</button>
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
        {showLeftCue && (
          <button
            type="button"
            className={`edge-sensor edge-left ${edgeCue === 'left' ? 'charging' : ''}`}
            aria-label="Сдвинуть камеру влево"
            onClick={() => step(-1)}
          >
            <span className="edge-bar"/>
            <ChevronLeft size={18}/>
          </button>
        )}

        {showRightCue && (
          <button
            type="button"
            className={`edge-sensor edge-right ${edgeCue === 'right' ? 'charging' : ''}`}
            aria-label="Сдвинуть камеру вправо"
            onClick={() => step(1)}
          >
            <ChevronRight size={18}/>
            <span className="edge-bar"/>
          </button>
        )}

        <div className="hud-stage" data-zone={zone}>
          {!focusMode && (
            <HoloWing
              side="left"
              title="SECTOR 01 // LEFT WING"
              peekHint="КРАЙ ◀"
              panels={leftPanels}
              ctx={cockpitCtx}
              active={zone === -1}
              onFocusWing={() => panTo(-1)}
              onResize={resizePlugin}
              onMove={movePlugin}
              onSwapSide={swapPluginSide}
              onRemove={removePlugin}
              onOpenCatalog={s => { setCatalogSide(s); setCatalogOpen(true); }}
            />
          )}

          <section
            className={`workspace panel ${zone === 0 || focusMode ? 'wing-active' : 'wing-peek'}`}
            onClick={() => { if (!focusMode && zone !== 0) panTo(0); }}
          >
            <div className="workspace-top">
              <b><span>✳</span> {name}</b>
              <div className="chat-pills">
                {telemetry && <>
                  <span className={`pill-link ${telemetry.connection}`}>
                    <i/>{telemetry.connection === 'service' ? 'SERVICE' : 'LOCAL'}
                  </span>
                  {telemetry.telegram && (
                    <button
                      type="button"
                      className={`pill-mirror ${cockpit.mirrorToTelegram ? 'on' : ''}`}
                      aria-pressed={cockpit.mirrorToTelegram}
                      title={cockpit.mirrorToTelegram
                        ? 'Mirror to TG включён: ответы из Desktop дублируются в Telegram'
                        : 'Включить Mirror to TG: дублировать диалог Desktop в Telegram'}
                      onClick={e => {
                        e.stopPropagation();
                        setMirrorWarn(false);
                        updateCockpit(prev => ({...prev, mirrorToTelegram: !prev.mirrorToTelegram}));
                      }}
                    >
                      <Radio size={12}/> TG {cockpit.mirrorToTelegram ? 'ON' : 'OFF'}
                    </button>
                  )}
                  <span className="pill-stat">EP #{telemetry.epoch_id}</span>
                  <span className={`pill-stat ${telemetry.ctx_pct >= 75 ? 'hot' : ''}`}>
                    CTX {telemetry.ctx_pct.toFixed(0)}%
                  </span>
                </>}
                <button
                  type="button"
                  aria-label="Обновить историю"
                  title="Обновить историю и телеметрию"
                  onClick={e => { e.stopPropagation(); void load(); }}
                  disabled={phase === 'loading' || phase === 'sending'}
                >
                  <RefreshCw size={15}/>
                </button>
              </div>
            </div>

            <div className="messages" role="log" ref={log}>
              {messages.map((m, i) => (
                <article key={m.id ?? i} className={`${m.role}-message ${highlightIdx === i ? 'flash' : ''}`}>
                  <div className="msg-head">
                    <b>{m.role === 'user' ? 'Вы' : name}</b>
                    {m.channel === 'telegram' && <span className="chan-tg">TG</span>}
                    {m.ts && <span className="msg-time">{shortTime(m.ts)}</span>}
                  </div>
                  <div className="msg-body">{m.text}</div>
                </article>
              ))}
              {phase === 'ready' && !messages.length && (
                <div className="empty">
                  <span>✳</span>
                  <strong>С чего начнём?</strong>
                  <small>Подведите мышь к краю экрана для панорамы HUD или нажмите «+ Панель», чтобы собрать свой кокпит.</small>
                </div>
              )}
              {phase === 'loading' && <p className="status-line">Открываю историю и телеметрию…</p>}
              {phase === 'sending' && <p className="status-line pulse">Entity думает…</p>}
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
                placeholder="Напишите сообщение…"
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
                <ArrowUp/>
              </button>
            </div>
            <small className="composer-foot">
              <span>{size > 65536 ? 'Сообщение больше 64 КБ' : 'Enter — отправить · Shift + Enter — новая строка'}</span>
              {!focusMode && <span className="hint-cam">Края / Alt+←→ — камера · ⠿ — перетащить панель</span>}
            </small>
          </section>

          {!focusMode && (
            <HoloWing
              side="right"
              title="SECTOR 03 // RIGHT WING"
              peekHint="КРАЙ ▶"
              panels={rightPanels}
              ctx={cockpitCtx}
              active={zone === 1}
              onFocusWing={() => panTo(1)}
              onResize={resizePlugin}
              onMove={movePlugin}
              onSwapSide={swapPluginSide}
              onRemove={removePlugin}
              onOpenCatalog={s => { setCatalogSide(s); setCatalogOpen(true); }}
            />
          )}
        </div>
      </div>
    </main>
  );
}

createRoot(document.getElementById('root')!).render(<App/>);
