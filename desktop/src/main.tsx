import {useCallback, useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  ArrowUp, BookOpen, CheckSquare, ChevronLeft, ChevronRight, Circle, Compass, Focus, Layers,
  Lock, MessageSquare, Plus, Radio, RefreshCw, Sliders, Unlock,
} from 'lucide-react';
import './style.css';
import Admin, {readConfig} from './Admin';
import {ThemePicker} from './ThemePicker';
import {
  ERRORS, HudSettings, Message, PilotLogEntry, PilotLogKind, RepoLink, Telemetry, WorkspaceTask,
  appendPilotLog, createWorkspaceTask, fetchHistory, fetchPilotLog, fetchWorkspaceTasks,
  migrateLegacyLocalStorage, readHudSettings, rotateEpoch, saveHudSettings, sendMessage,
  setWorkspaceTaskStatus,
} from './bridge';
import {CameraZone, useHudCamera} from './camera';
import {CustomizeHud} from './widgets/CustomizeHud';
import {LeftWing, RightWing} from './widgets/HudPanels';
import {PilotLogPanel} from './widgets/PilotLogPanel';
import {TasksPanel} from './widgets/TasksPanel';
import './desktop.css';
import './iris.css';

type CenterTab = 'chat' | 'tasks' | 'log';

const MODES = {Work: Layers, Personal: Circle, Focus};
const ZONES: [CameraZone, string][] = [[-1, '01 NAV'], [0, '02 STUDIO'], [1, '03 OPS']];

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
    t?.workers.map(w => `${w.pid}:${w.state}`) ?? [],
    t?.cards.map(c => `${c.task}:${c.status}`) ?? [],
  ]);
}

function firstLineTitle(text: string): string {
  const first = text.trim().split(/\r?\n/)[0]?.trim() || 'Запись из чата';
  return first.length > 100 ? `${first.slice(0, 97)}…` : first;
}

function App() {
  const [config] = useState(readConfig);
  const [mode, setMode] = useState(config.mode);
  const [quiet, setQuiet] = useState(config.quiet);
  const [admin, setAdmin] = useState(location.hash === '#admin');
  const [hud, setHud] = useState<HudSettings>(readHudSettings);
  const [hudModalOpen, setHudModalOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [centerTab, setCenterTab] = useState<CenterTab>('chat');
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const commands = useRef<HTMLDialogElement>(null);
  const stageRef = useRef<HTMLDivElement>(null);

  const [wsTasks, setWsTasks] = useState<WorkspaceTask[]>([]);
  const [repos, setRepos] = useState<RepoLink[]>([]);
  const [logEntries, setLogEntries] = useState<PilotLogEntry[]>([]);
  const [toast, setToast] = useState('');

  const [name, setName] = useState('Entity');
  const [messages, setMessages] = useState<Message[]>([]);
  const [telemetry, setTelemetry] = useState<Telemetry | undefined>(undefined);
  const [draft, setDraft] = useState('');
  const [phase, setPhase] = useState<'loading' | 'ready' | 'sending' | 'error'>('loading');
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

  const updateHud = useCallback((next: HudSettings) => {
    setHud(next);
    saveHudSettings(next);
  }, []);

  const {zone, edgeCue, panTo, step} = useHudCamera({
    stageRef,
    enabled: mode !== 'Focus' && !admin,
    edgePan: hud.edgePan && !quiet,
    parallax: hud.parallax && !quiet,
    blocked: hudModalOpen || paletteOpen || admin,
  });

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
      } else if (e.altKey && !e.ctrlKey && !e.metaKey) {
        if (e.key === '1') { e.preventDefault(); setCenterTab('chat'); panTo(0); }
        else if (e.key === '2') { e.preventDefault(); setCenterTab('tasks'); panTo(0); }
        else if (e.key === '3') { e.preventDefault(); setCenterTab('log'); panTo(0); }
      } else if (e.key === 'Escape' && hudModalOpen) {
        setHudModalOpen(false);
      }
    };
    window.addEventListener('keydown', shortcuts);
    window.addEventListener('hashchange', syncHash);
    return () => {
      window.removeEventListener('keydown', shortcuts);
      window.removeEventListener('hashchange', syncHash);
    };
  }, [hudModalOpen, openCommands, panTo]);

  const fail = useCallback((code: unknown) => {
    setError(ERRORS[String(code)] || ERRORS.runtime);
    setPhase('error');
  }, []);

  const load = useCallback(async () => {
    setPhase('loading');
    try {
      const snap = await fetchHistory();
      sigRef.current = snapshotSig(snap);
      stickBottomRef.current = true;
      setMessages(snap.messages);
      setName(snap.name);
      if (snap.telemetry) setTelemetry(snap.telemetry);
      setPhase('ready');
    } catch (e) { fail(e); }
  }, [fail]);

  useEffect(() => {
    void load();
    void migrateLegacyLocalStorage().finally(() => { void refreshWorkspace(); });
  }, [load, refreshWorkspace]);

  // Live background sync when attached to the shared Entity service (pulls Telegram turns, PILOT LOG & worker updates)
  useEffect(() => {
    if (telemetry?.connection !== 'service' || phase !== 'ready' || admin) return;
    let alive = true;
    let inflight = false;
    const id = window.setInterval(async () => {
      if (!alive || inflight || document.visibilityState !== 'visible') return;
      inflight = true;
      try {
        const snap = await fetchHistory();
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
      } catch { /* transient poll failure — keep current view until next tick or manual action */ }
      finally { inflight = false; }
    }, 2500);
    return () => { alive = false; window.clearInterval(id); };
  }, [telemetry?.connection, phase, admin, refreshWorkspace]);

  useEffect(() => {
    if (centerTab !== 'chat' || highlightIdx !== null) return;
    if (log.current && stickBottomRef.current) {
      log.current.scrollTop = log.current.scrollHeight;
    }
    if (phase === 'ready' && zone === 0 && !hudModalOpen && !paletteOpen) {
      input.current?.focus();
    }
  }, [messages, phase, admin, zone, centerTab, hudModalOpen, paletteOpen, highlightIdx]);

  async function send() {
    if (!canSend) return;
    const text = draft.trim();
    const nowIso = new Date().toISOString();
    stickBottomRef.current = true;
    setMessages(prev => [...prev, {role: 'user', text, ts: nowIso, channel: 'cli'}]);
    setPhase('sending');
    setDraft('');
    try {
      const res = await sendMessage(text, Boolean(telemetry?.telegram && hud.mirrorToTelegram));
      stickBottomRef.current = true;
      setMirrorWarn(res.mirrored === false);
      setMessages(prev => {
        const next: Message[] = [...prev, {role: 'assistant', text: res.reply, ts: new Date().toISOString(), channel: 'cli'}];
        sigRef.current = snapshotSig({name, messages: next, telemetry: res.telemetry ?? telemetry});
        return next;
      });
      if (res.telemetry) setTelemetry(res.telemetry);
      setPhase('ready');
      // Entity may have called pilot_log_append during this turn — refresh Userland view non-blockingly
      void refreshWorkspace();
    } catch (e) {
      setDraft(text);
      setMessages(prev => prev.slice(0, -1));
      fail(e);
    }
  }

  async function handleRotate() {
    setPhase('loading');
    try {
      const snap = await rotateEpoch();
      sigRef.current = snapshotSig(snap);
      stickBottomRef.current = true;
      setMessages(snap.messages);
      setName(snap.name);
      if (snap.telemetry) setTelemetry(snap.telemetry);
      setPhase('ready');
    } catch (e) { fail(e); }
  }

  function handleJump(index: number) {
    setCenterTab('chat');
    panTo(0);
    setHighlightIdx(index);
    window.setTimeout(() => {
      const node = log.current?.children[index] as HTMLElement | undefined;
      node?.scrollIntoView({block: 'center', behavior: quiet ? 'instant' : 'smooth'});
    }, 80);
    window.setTimeout(() => setHighlightIdx(null), 1600);
  }

  const openTaskTab = useCallback((taskId?: string) => {
    if (taskId) setSelectedTaskId(taskId);
    setCenterTab('tasks');
    panTo(0);
  }, [panTo]);

  const openPilotLogTab = useCallback(() => {
    setCenterTab('log');
    panTo(0);
  }, [panTo]);

  const sendToChat = useCallback((prompt: string) => {
    setDraft(prompt);
    setCenterTab('chat');
    panTo(0);
    window.setTimeout(() => input.current?.focus(), 60);
  }, [panTo]);

  async function handleQuickLog(kind: PilotLogKind, text: string) {
    await appendPilotLog({
      kind,
      title: firstLineTitle(text),
      body: text,
      scope: mode === 'Personal' ? 'personal' : (telemetry?.mounts[0] || 'personal'),
    });
    await refreshWorkspace();
    flashToast('Записано в PILOT LOG');
  }

  async function handleQuickAddTask(title: string) {
    await createWorkspaceTask({title, space: 'solo', priority: 'P2'});
    await refreshWorkspace();
  }

  async function handleToggleTaskDone(task: WorkspaceTask) {
    await setWorkspaceTaskStatus(task.id, task.status === 'done' ? 'todo' : 'done');
    await refreshWorkspace();
  }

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

  if (admin) {
    return <Admin onClose={() => { location.hash = ''; }} onApply={(m, q) => { setMode(m); setQuiet(q); }}/>;
  }

  const focusMode = mode === 'Focus';
  const showLeftCue = !focusMode && zone > -1;
  const showRightCue = !focusMode && zone < 1;
  const openTasksCount = wsTasks.filter(t => t.status !== 'done' && t.status !== 'cancelled').length;
  const teamUnread = wsTasks.reduce((acc, t) => acc + t.unread_count, 0);

  return (
    <main className={`app studio ${quiet ? 'quiet' : ''} ${focusMode ? 'focus-mode' : ''}`} data-zone={zone}>
      <div className="hud-backdrop" aria-hidden="true">
        <div className="horizon-grid"/>
        <div className="backdrop-word">ESQUADRA</div>
      </div>

      <header className="studio-bar">
        <strong className="brand-mark" onClick={() => panTo(0)}>
          ESQUADRA <span>// STUDIO</span>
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
              className={`compass-lock ${hud.edgePan ? 'auto' : 'locked'}`}
              title={hud.edgePan ? 'Авто-сдвиг камеры от краёв включён' : 'Камера зафиксирована (ручное управление)'}
              aria-label={hud.edgePan ? 'Зафиксировать камеру' : 'Включить авто-сдвиг камеры'}
              aria-pressed={!hud.edgePan}
              onClick={() => updateHud({...hud, edgePan: !hud.edgePan})}
            >
              {hud.edgePan ? <Unlock size={13}/> : <Lock size={13}/>}
              <span>{hud.edgePan ? 'AUTO' : 'LOCK'}</span>
            </button>
          </div>
        )}

        <div className="header-actions">
          <ThemePicker/>
          <button type="button" onClick={() => setHudModalOpen(true)} title="Настроить HUD и виджеты">
            <Sliders size={13}/> HUD
          </button>
          <button type="button" onClick={openCommands}>Ctrl K</button>
          <a className="admin-entry" href="#admin">ADMIN</a>
        </div>
      </header>

      <dialog
        ref={commands}
        aria-label="Быстрые команды"
        onClose={() => setPaletteOpen(false)}
      >
        <h2><Compass size={16}/> // COMMANDS</h2>
        <form method="dialog">
          <button onClick={() => { setCenterTab('chat'); panTo(0); }}>Открыть CHAT (диалог с Entity) · Alt+1</button>
          <button onClick={() => openTaskTab()}>Открыть TASKS (Solo и командное репо) · Alt+2</button>
          <button onClick={() => openPilotLogTab()}>Открыть PILOT LOG (журнал идей и проблем) · Alt+3</button>
          {!focusMode && <>
            <button onClick={() => panTo(-1)}>Камера: 01 Левая панель (Поиск и PILOT LOG) · Ctrl+1</button>
            <button onClick={() => panTo(0)}>Камера: 02 Центр (Studio) · Ctrl+2</button>
            <button onClick={() => panTo(1)}>Камера: 03 Правая панель (Ядро и Задачи) · Ctrl+3</button>
            <button onClick={() => updateHud({...hud, edgePan: !hud.edgePan})}>
              {hud.edgePan ? 'Зафиксировать камеру (отключить авто-сдвиг)' : 'Включить авто-сдвиг камеры от краёв'}
            </button>
          </>}
          {Object.keys(MODES).map(m => <button key={m} onClick={() => setMode(m)}>Режим: {m}</button>)}
          {telemetry?.telegram && (
            <button onClick={() => updateHud({...hud, mirrorToTelegram: !hud.mirrorToTelegram})}>
              {hud.mirrorToTelegram ? 'Telegram: выключить Mirror to TG' : 'Telegram: включить Mirror to TG'}
            </button>
          )}
          <button onClick={() => setHudModalOpen(true)}>Настроить HUD и виджеты</button>
          <button onClick={() => { void load(); void refreshWorkspace(); }}>Обновить историю, задачи и PILOT LOG</button>
          <button onClick={() => { location.hash = 'admin'; }}>Administration</button>
          <button>Закрыть · Esc</button>
        </form>
      </dialog>

      <CustomizeHud
        open={hudModalOpen}
        settings={hud}
        onChange={updateHud}
        onClose={() => setHudModalOpen(false)}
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
            <span className="edge-bar"/>
            <ChevronRight size={18}/>
          </button>
        )}

        <div className="hud-stage" ref={stageRef} data-zone={zone}>
          {!focusMode && (
            <LeftWing
              hud={hud}
              mode={mode}
              messages={messages}
              telemetry={telemetry}
              logEntries={logEntries}
              onQuickLog={handleQuickLog}
              onOpenPilotLog={openPilotLogTab}
              onJumpToMessage={handleJump}
              onFocusWing={() => panTo(-1)}
              active={zone === -1}
            />
          )}

          <section
            className={`workspace panel ${zone === 0 || focusMode ? 'wing-active' : 'wing-peek'}`}
            onClick={() => { if (!focusMode && zone !== 0) panTo(0); }}
          >
            <div className="workspace-top">
              <b><span>✳</span> {name}</b>
              <div className="chat-pills">
                {toast && <span className="pill-toast" role="status">{toast}</span>}
                {telemetry && <>
                  <span className={`pill-link ${telemetry.connection}`}>
                    <i/>{telemetry.connection === 'service' ? 'SERVICE' : 'LOCAL'}
                  </span>
                  {telemetry.telegram && (
                    <button
                      type="button"
                      className={`pill-mirror ${hud.mirrorToTelegram ? 'on' : ''}`}
                      aria-pressed={hud.mirrorToTelegram}
                      title={hud.mirrorToTelegram
                        ? 'Mirror to TG включён: ответы из Desktop дублируются в Telegram'
                        : 'Включить Mirror to TG: дублировать диалог Desktop в Telegram'}
                      onClick={e => {
                        e.stopPropagation();
                        setMirrorWarn(false);
                        updateHud({...hud, mirrorToTelegram: !hud.mirrorToTelegram});
                      }}
                    >
                      <Radio size={12}/> TG {hud.mirrorToTelegram ? 'ON' : 'OFF'}
                    </button>
                  )}
                  <span className="pill-stat">EP #{telemetry.epoch_id}</span>
                  <span className={`pill-stat ${telemetry.ctx_pct >= 75 ? 'hot' : ''}`}>
                    CTX {telemetry.ctx_pct.toFixed(0)}%
                  </span>
                </>}
                <button
                  type="button"
                  aria-label="Обновить всё"
                  title="Обновить историю, задачи и PILOT LOG"
                  onClick={e => { e.stopPropagation(); void load(); void refreshWorkspace(); }}
                  disabled={phase === 'loading' || phase === 'sending'}
                >
                  <RefreshCw size={16}/>
                </button>
              </div>
            </div>

            <nav className="center-tabs" role="tablist" aria-label="Разделы студии">
              <button
                type="button"
                role="tab"
                aria-selected={centerTab === 'chat'}
                className={centerTab === 'chat' ? 'active' : ''}
                onClick={e => { e.stopPropagation(); setCenterTab('chat'); }}
              >
                <MessageSquare size={13}/> CHAT
                {phase === 'sending' && <em className="tab-pulse">…</em>}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={centerTab === 'tasks'}
                className={centerTab === 'tasks' ? 'active' : ''}
                onClick={e => { e.stopPropagation(); setCenterTab('tasks'); }}
              >
                <CheckSquare size={13}/> TASKS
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
                <BookOpen size={13}/> PILOT LOG
                <span className="tab-count">{logEntries.length}</span>
              </button>
              <span className="tabs-hotkey">Alt+1/2/3</span>
            </nav>

            {centerTab === 'chat' && (
              <>
                <div className="messages" role="log" ref={log}>
                  {messages.map((m, i) => (
                    <article
                      key={m.id ?? i}
                      className={`${m.role}-message ${highlightIdx === i ? 'flash' : ''}`}
                    >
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
                      <small>Скажите Entity «Запиши в pilot log…» или переключитесь на TASKS и PILOT LOG сверху.</small>
                    </div>
                  )}
                  {phase === 'loading' && <p className="status-line">Открываю историю и телеметрию…</p>}
                  {phase === 'sending' && <p className="status-line pulse">Entity думает… (TASKS и PILOT LOG доступны без задержек)</p>}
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
                    <ArrowUp/>
                  </button>
                </div>
                <small className="composer-foot">
                  <span>{size > 65536 ? 'Сообщение больше 64 КБ' : 'Enter — отправить · Shift + Enter — новая строка'}</span>
                  {!focusMode && <span className="hint-cam">Alt+1/2/3 — вкладки · Alt+←→ — камера HUD</span>}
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
            <RightWing
              hud={hud}
              telemetry={telemetry}
              tasks={wsTasks}
              onQuickAddTask={handleQuickAddTask}
              onToggleTaskDone={handleToggleTaskDone}
              onOpenTask={openTaskTab}
              onRotate={() => void handleRotate()}
              busy={phase === 'loading' || phase === 'sending'}
              onFocusWing={() => panTo(1)}
              active={zone === 1}
            />
          )}
        </div>
      </div>
    </main>
  );
}

createRoot(document.getElementById('root')!).render(<App/>);
