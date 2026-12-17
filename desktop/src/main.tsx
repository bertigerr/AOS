import {useCallback, useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  ArrowUp, ChevronLeft, ChevronRight, Circle, Compass, Focus, Layers, Lock, Radio, RefreshCw, Sliders, Unlock,
} from 'lucide-react';
import './style.css';
import Admin, {readConfig} from './Admin';
import {ThemePicker} from './ThemePicker';
import {
  ERRORS, HudSettings, Message, SessionTask, Telemetry,
  fetchHistory, readHudSettings, readTasks, rotateEpoch, saveHudSettings, saveTasks, sendMessage,
} from './bridge';
import {CameraZone, useHudCamera} from './camera';
import {CustomizeHud} from './widgets/CustomizeHud';
import {LeftWing, RightWing} from './widgets/HudPanels';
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
    t?.workers.map(w => `${w.pid}:${w.state}`) ?? [],
    t?.cards.map(c => `${c.task}:${c.status}`) ?? [],
  ]);
}

function App() {
  const [config] = useState(readConfig);
  const [mode, setMode] = useState(config.mode);
  const [quiet, setQuiet] = useState(config.quiet);
  const [admin, setAdmin] = useState(location.hash === '#admin');
  const [hud, setHud] = useState<HudSettings>(readHudSettings);
  const [hudModalOpen, setHudModalOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const commands = useRef<HTMLDialogElement>(null);
  const stageRef = useRef<HTMLDivElement>(null);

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
  const [error, setError] = useState('');
  const [mirrorWarn, setMirrorWarn] = useState(false);
  const [highlightIdx, setHighlightIdx] = useState<number | null>(null);

  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const sigRef = useRef<string>('');
  const stickBottomRef = useRef<boolean>(true);
  const size = new TextEncoder().encode(draft).length;
  const canSend = phase === 'ready' && draft.trim().length > 0 && size <= 65536;

  const updateHud = useCallback((next: HudSettings) => {
    setHud(next);
    saveHudSettings(next);
  }, []);

  const updateTasks = useCallback((updater: (prev: SessionTask[]) => SessionTask[]) => {
    setTasks(prev => {
      const next = updater(prev);
      saveTasks(next);
      return next;
    });
  }, []);

  const {zone, edgeCue, panTo, step} = useHudCamera({
    stageRef,
    enabled: mode !== 'Focus' && !admin,
    edgePan: hud.edgePan && !quiet,
    parallax: hud.parallax && !quiet,
    blocked: hudModalOpen || paletteOpen || admin,
  });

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
  }, [hudModalOpen, openCommands]);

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

  useEffect(() => { void load(); }, [load]);

  // Live background sync when attached to the shared Entity service (pulls Telegram turns & worker updates)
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
        }
      } catch { /* transient poll failure — keep current view until next tick or manual action */ }
      finally { inflight = false; }
    }, 2500);
    return () => { alive = false; window.clearInterval(id); };
  }, [telemetry?.connection, phase, admin]);

  useEffect(() => {
    if (highlightIdx !== null) return;
    if (log.current && stickBottomRef.current) {
      log.current.scrollTop = log.current.scrollHeight;
    }
    if (phase === 'ready' && zone === 0 && !hudModalOpen && !paletteOpen) {
      input.current?.focus();
    }
  }, [messages, phase, admin, zone, hudModalOpen, paletteOpen, highlightIdx]);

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
    panTo(0);
    setHighlightIdx(index);
    window.setTimeout(() => {
      const node = log.current?.children[index] as HTMLElement | undefined;
      node?.scrollIntoView({block: 'center', behavior: quiet ? 'instant' : 'smooth'});
    }, 80);
    window.setTimeout(() => setHighlightIdx(null), 1600);
  }

  function handleNoteChange(val: string) {
    setNote(val);
    try { localStorage.setItem('evi-note', val); setNoteSaved(true); }
    catch { setNoteSaved(false); }
  }

  if (admin) {
    return <Admin onClose={() => { location.hash = ''; }} onApply={(m, q) => { setMode(m); setQuiet(q); }}/>;
  }

  const focusMode = mode === 'Focus';
  const showLeftCue = !focusMode && zone > -1;
  const showRightCue = !focusMode && zone < 1;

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
          {!focusMode && <>
            <button onClick={() => panTo(-1)}>Камера: 01 Левая панель (Поиск и Заметка) · Ctrl+1</button>
            <button onClick={() => panTo(0)}>Камера: 02 Центр (Чат Entity) · Ctrl+2</button>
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
          <button onClick={() => void load()}>Обновить историю и телеметрию</button>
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
            <ChevronRight size={18}/>
            <span className="edge-bar"/>
          </button>
        )}

        <div className="hud-stage" ref={stageRef} data-zone={zone}>
          {!focusMode && (
            <LeftWing
              hud={hud}
              mode={mode}
              messages={messages}
              telemetry={telemetry}
              note={note}
              noteSaved={noteSaved}
              onNoteChange={handleNoteChange}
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
                  aria-label="Обновить историю"
                  title="Обновить историю и телеметрию"
                  onClick={e => { e.stopPropagation(); void load(); }}
                  disabled={phase === 'loading' || phase === 'sending'}
                >
                  <RefreshCw size={16}/>
                </button>
              </div>
            </div>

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
                  </div>
                  <div className="msg-body">{m.text}</div>
                </article>
              ))}
              {phase === 'ready' && !messages.length && (
                <div className="empty">
                  <span>✳</span>
                  <strong>С чего начнём?</strong>
                  <small>Подведите мышь к левому или правому краю экрана, чтобы сместить камеру к HUD-панелям.</small>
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
              {!focusMode && <span className="hint-cam">Края экрана / Alt+←→ — камера HUD</span>}
            </small>
          </section>

          {!focusMode && (
            <RightWing
              hud={hud}
              telemetry={telemetry}
              tasks={tasks}
              onAddTask={text => updateTasks(prev => [...prev, {id: `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, text, done: false}])}
              onToggleTask={id => updateTasks(prev => prev.map(t => t.id === id ? {...t, done: !t.done} : t))}
              onDeleteTask={id => updateTasks(prev => prev.filter(t => t.id !== id))}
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
