import './ThemePicker';
import {FormEvent, KeyboardEvent as ReactKeyboardEvent, useCallback, useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  ArrowUp,
  FolderOpen,
  KeyRound,
  PanelRight,
  Radio,
  RefreshCw,
  Sparkles,
  Wifi,
  X,
} from 'lucide-react';
import {setGlassTempo} from '@/components/liquid-glass/engine';
import {GlassActionButton} from '@/components/liquid-glass/glass-action-button';
import {GlassButton} from '@/components/liquid-glass/glass-button';
import {GlassToaster, toast} from '@/components/liquid-glass/glass-toast';
import {
  ERRORS,
  Message,
  StudioSnapshot,
  Telemetry,
  fetchHistory,
  probeLlm,
  readMirrorPreference,
  rotateEpoch,
  saveMirrorPreference,
  sendMessage,
  setupState,
} from './bridge';
import {Onboarding} from './Onboarding';
import './desktop.css';

setGlassTempo('quick');

function clampPct(v: number | null | undefined): number {
  if (v === null || v === undefined || Number.isNaN(v)) return 0;
  return Math.max(0, Math.min(100, Math.round(v)));
}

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

function workerStateTone(state: string): string {
  const upper = state.toUpperCase();
  if (upper === 'RUNNING') return 'running';
  if (upper === 'BLOCKED') return 'blocked';
  return 'idle';
}

function ContextGauge({
  epochId,
  ctxPct,
  kvHitPct,
  warn,
  danger,
}: {
  epochId: number;
  ctxPct: number;
  kvHitPct: number | null;
  warn?: boolean;
  danger?: boolean;
}) {
  const ctx = clampPct(ctxPct);
  const kv = kvHitPct !== null ? clampPct(kvHitPct) : null;
  const ctxColor = danger ? '#fb7185' : warn ? '#fbbf24' : '#38bdf8';
  const kvSegs = 14;
  const kvLit = kv !== null ? Math.round((kv / 100) * kvSegs) : 0;

  return (
    <svg
      className="lg-ctx-svg"
      viewBox="0 0 264 62"
      role="img"
      aria-label={`Epoch ${epochId}, context ${ctx}%, KV hit ${kv !== null ? `${kv}%` : 'N/A'}`}
    >
      <g transform="translate(1, 6)">
        <rect
          width="52"
          height="50"
          rx="13"
          fill="rgba(255,255,255,0.05)"
          stroke={danger ? 'rgba(251,113,133,0.45)' : warn ? 'rgba(251,191,36,0.40)' : 'rgba(255,255,255,0.12)'}
          strokeWidth="1"
        />
        <text
          x="26"
          y="26"
          textAnchor="middle"
          fill="#f8fafc"
          fontSize="14"
          fontWeight="600"
          fontFamily="Inter, system-ui, sans-serif"
        >
          #{epochId}
        </text>
        <text
          x="26"
          y="40"
          textAnchor="middle"
          fill="#94a3b8"
          fontSize="7.5"
          fontWeight="500"
          letterSpacing="0.8"
          fontFamily="Inter, system-ui, sans-serif"
        >
          EPOCH
        </text>
      </g>

      <g transform="translate(64, 8)">
        <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
          Context
        </text>
        <text
          x="198"
          y="9"
          textAnchor="end"
          fill={ctxColor}
          fontSize="10.5"
          fontWeight="600"
          fontFamily="ui-monospace, monospace"
        >
          {ctx}%
        </text>
        <rect x="0" y="15" width="198" height="6" rx="3" fill="rgba(255,255,255,0.08)" />
        <rect x="0" y="15" width={Math.max(4, (198 * ctx) / 100)} height="6" rx="3" fill={ctxColor} />
      </g>

      <g transform="translate(64, 38)">
        <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
          KV Hit
        </text>
        <text
          x="198"
          y="9"
          textAnchor="end"
          fill="#cbd5e1"
          fontSize="9.5"
          fontFamily="ui-monospace, monospace"
        >
          {kv !== null ? `${kv}%` : 'N/A'}
        </text>
        {Array.from({length: kvSegs}).map((_, i) => (
          <rect
            key={i}
            x={i * 14.3}
            y="14"
            width="10.5"
            height="5"
            rx="2.5"
            fill={i < kvLit ? '#a78bfa' : 'rgba(255,255,255,0.08)'}
          />
        ))}
      </g>
    </svg>
  );
}

function Backdrop() {
  return (
    <div className="lg-backdrop" aria-hidden="true">
      <svg className="lg-backdrop-svg" viewBox="0 0 1600 900" preserveAspectRatio="xMidYMid slice">
        <defs>
          <radialGradient id="lg-orb-sky" cx="22%" cy="22%" r="42%">
            <stop offset="0%" stopColor="#38bdf8" stopOpacity="0.30" />
            <stop offset="55%" stopColor="#2563eb" stopOpacity="0.12" />
            <stop offset="100%" stopColor="#060811" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="lg-orb-indigo" cx="78%" cy="26%" r="44%">
            <stop offset="0%" stopColor="#818cf8" stopOpacity="0.28" />
            <stop offset="55%" stopColor="#6d28d9" stopOpacity="0.12" />
            <stop offset="100%" stopColor="#060811" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="lg-orb-rose" cx="52%" cy="86%" r="46%">
            <stop offset="0%" stopColor="#0ea5e9" stopOpacity="0.22" />
            <stop offset="48%" stopColor="#7c3aed" stopOpacity="0.12" />
            <stop offset="100%" stopColor="#060811" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="lg-orb-teal" cx="14%" cy="82%" r="36%">
            <stop offset="0%" stopColor="#2dd4bf" stopOpacity="0.18" />
            <stop offset="100%" stopColor="#060811" stopOpacity="0" />
          </radialGradient>
        </defs>
        <rect width="1600" height="900" fill="#060811" />
        <rect width="1600" height="900" fill="url(#lg-orb-sky)" />
        <rect width="1600" height="900" fill="url(#lg-orb-indigo)" />
        <rect width="1600" height="900" fill="url(#lg-orb-rose)" />
        <rect width="1600" height="900" fill="url(#lg-orb-teal)" />
        <circle cx="800" cy="450" r="340" fill="none" stroke="rgba(148,163,184,0.05)" strokeWidth="1" />
        <circle cx="800" cy="450" r="540" fill="none" stroke="rgba(56,189,248,0.04)" strokeWidth="1" />
      </svg>
    </div>
  );
}

export function App() {
  const [name, setName] = useState('Entity');
  const [messages, setMessages] = useState<Message[]>([]);
  const [telemetry, setTelemetry] = useState<Telemetry | undefined>();
  const [input, setInput] = useState('');
  const [error, setError] = useState('');
  const [ready, setReady] = useState(false);
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [probing, setProbing] = useState(false);
  const [rotating, setRotating] = useState(false);
  const [mirrorToTelegram, setMirrorToTelegram] = useState<boolean>(readMirrorPreference);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [setupChecked, setSetupChecked] = useState(false);
  const [needsSetup, setNeedsSetup] = useState(false);
  const [needsIntro, setNeedsIntro] = useState(false);
  const [setupSkipped, setSetupSkipped] = useState(false);
  const [forceSetup, setForceSetup] = useState(false);

  const feedRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  const sessionBusy = loading || sending || probing || rotating;
  const sessionBusyRef = useRef(true);
  sessionBusyRef.current = sessionBusy;

  const applySnapshot = useCallback((snap: StudioSnapshot) => {
    setName(snap.name || 'Entity');
    setMessages(snap.messages);
    if (snap.telemetry) setTelemetry(snap.telemetry);
  }, []);

  const load = useCallback(
    async (silent = false) => {
      if (!silent) {
        setLoading(true);
        setError('');
      }
      try {
        const snap = await fetchHistory();
        applySnapshot(snap);
        setReady(true);
      } catch (caught) {
        if (!silent) setError(errorText(caught));
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [applySnapshot],
  );

  // A node without a provider credential opens on the setup wizard; a connected node without an
  // Entity identity opens on the acquaintance steps instead of an empty chat.
  const refreshSetup = useCallback(async () => {
    try {
      const state = await setupState();
      setNeedsSetup(!state.connected);
      setNeedsIntro(Boolean(state.intro_needed) && state.connected);
    } catch {
      setNeedsSetup(false);
      setNeedsIntro(false);
    } finally {
      setSetupChecked(true);
    }
  }, []);

  useEffect(() => {
    void refreshSetup();
  }, [refreshSetup]);

  const setupWizard = needsSetup || forceSetup;
  const onboardingOpen = setupChecked && (setupWizard || needsIntro) && !setupSkipped;

  // Opening the history holds the node lock, so it waits for the setup decision.
  useEffect(() => {
    if (!setupChecked || onboardingOpen) return;
    void load(false);
  }, [setupChecked, onboardingOpen, load]);

  const finishSetup = useCallback(() => {
    setSetupSkipped(false);
    setForceSetup(false);
    void refreshSetup();
  }, [refreshSetup]);

  // Background polling for live Telegram sync and status updates
  useEffect(() => {
    if (!setupChecked || onboardingOpen) return;
    const id = window.setInterval(() => {
      if (sessionBusyRef.current || document.hidden) return;
      void load(true);
    }, 3500);
    return () => window.clearInterval(id);
  }, [load, setupChecked, onboardingOpen]);

  // Scroll chat feed to the latest message
  useEffect(() => {
    if (feedRef.current) {
      feedRef.current.scrollTop = feedRef.current.scrollHeight;
    }
  }, [messages.length, sending]);

  // Auto-resize composer textarea
  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 132)}px`;
  }, [input]);

  // Close narrow-window sidebar overlay on Escape
  useEffect(() => {
    if (!sidebarOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setSidebarOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [sidebarOpen]);

  const send = useCallback(
    async (event?: FormEvent) => {
      event?.preventDefault();
      const text = input.trim();
      if (!text || sessionBusy) return;
      setSending(true);
      setError('');
      setInput('');
      setMessages(prev => [...prev, {role: 'user', text, ts: new Date().toISOString()}]);
      try {
        const res = await sendMessage(text, mirrorToTelegram);
        if (res.telemetry) setTelemetry(res.telemetry);
        await load(true);
      } catch (caught) {
        setError(errorText(caught));
        if (caught === 'busy' || caught === 'runtime' || caught === 'setup' || caught === 'invalid') {
          setInput(prev => prev || text);
        }
        await load(true);
      } finally {
        setSending(false);
        inputRef.current?.focus();
      }
    },
    [input, sessionBusy, mirrorToTelegram, load],
  );

  const onComposerKey = (e: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      void send();
    }
  };

  const onRotateEpoch = useCallback(async () => {
    if (sessionBusy) return;
    setRotating(true);
    setError('');
    try {
      const snap = await rotateEpoch();
      applySnapshot(snap);
      toast.success(`Epoch #${snap.telemetry?.epoch_id ?? ''} started`.trim());
    } catch (caught) {
      setError(errorText(caught));
      toast.error('Epoch rotation failed');
      throw caught;
    } finally {
      setRotating(false);
    }
  }, [sessionBusy, applySnapshot]);

  const onProbeLlm = useCallback(async () => {
    if (sessionBusy) return;
    setProbing(true);
    setError('');
    try {
      const snap = await probeLlm();
      applySnapshot(snap);
      const link = snap.telemetry?.llm_link;
      if (link?.reachable) {
        toast.success(`LLM reachable (${link.latency_ms ?? 0}ms)`);
      } else if (link?.configured) {
        toast.warning('LLM endpoint unreachable');
      } else {
        toast.warning('LLM provider not configured');
      }
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setProbing(false);
    }
  }, [sessionBusy, applySnapshot]);

  const toggleMirror = useCallback(() => {
    setMirrorToTelegram(prev => {
      const next = !prev;
      saveMirrorPreference(next);
      toast(next ? 'Telegram Mirror enabled' : 'Telegram Mirror disabled');
      return next;
    });
  }, []);

  const connLabel = telemetry?.connection === 'service' ? 'Service' : 'Local';
  const ctxPct = telemetry ? clampPct(telemetry.ctx_pct) : null;
  const kvPct = telemetry && telemetry.kv_hit_pct !== null ? clampPct(telemetry.kv_hit_pct) : null;
  const link = telemetry?.llm_link;
  const llmStatusLabel = !link?.configured
    ? 'Not configured'
    : link.reachable === true
      ? `Online${link.latency_ms != null ? ` · ${link.latency_ms}ms` : ''}`
      : link.reachable === false
        ? 'Unreachable'
        : 'Configured';
  const llmStatusTone = !link?.configured
    ? 'off'
    : link.reachable === true
      ? 'ok'
      : link.reachable === false
        ? 'err'
        : 'ready';
  const providerModel = telemetry ? `${telemetry.provider} / ${telemetry.model}` : '—';
  const mounts = telemetry?.mounts ?? [];
  const workers = telemetry?.workers ?? [];
  const tgSynced = Boolean(telemetry?.telegram);
  const epTone = telemetry?.hard_oom ? 'danger' : telemetry?.soft_rotate_due ? 'warn' : '';

  if (onboardingOpen) {
    return (
      <div className="lg-shell">
        <Backdrop />
        <Onboarding
          key={setupWizard ? 'setup' : 'intro'}
          initialStep={setupWizard ? 'method' : 'intro-identity'}
          onDone={finishSetup}
          onSkip={() => setSetupSkipped(true)}
        />
        <GlassToaster gather={false} title="Esquadra" />
      </div>
    );
  }

  return (
    <div className="lg-shell">
      {/* Dark aurora canvas behind translucent panels and Liquid Glass controls */}
      <Backdrop />

      {/* Compact Top Header */}
      <header className="lg-topbar">
        <div className="lg-brand">
          <span className="lg-brand-dot" aria-hidden="true" />
          <span className="lg-brand-name">Esquadra</span>
          <span className="lg-brand-sep" aria-hidden="true">/</span>
          <span className="lg-entity-name">
            <Sparkles size={13} className="text-sky-400 shrink-0" />
            <span>{name}</span>
          </span>
          <span className={`lg-status-pill ${telemetry?.connection === 'service' ? 'live' : ''}`}>
            <i />
            {connLabel}
          </span>
        </div>

        <div className="lg-top-meta">
          {telemetry && (
            <span className={`lg-ep-pill ${epTone}`}>
              EP #{telemetry.epoch_id} · Context {ctxPct}% · KV {kvPct !== null ? `${kvPct}%` : 'N/A'}
            </span>
          )}
          <GlassButton
            size="sm"
            material="clear"
            icon={<KeyRound size={13} />}
            className="w-8 !px-0"
            onClick={() => {
              setSetupSkipped(false);
              setForceSetup(true);
            }}
            disabled={sessionBusy}
            aria-label="Open provider setup"
            title="Provider setup"
          />
          <GlassButton
            size="sm"
            material="clear"
            icon={<RefreshCw size={13} className={loading ? 'animate-spin' : ''} />}
            className="w-8 !px-0"
            onClick={() => void load(false)}
            disabled={sessionBusy}
            aria-label="Refresh session"
            title="Refresh conversation and status"
          />
          <GlassButton
            size="sm"
            material="clear"
            icon={<PanelRight size={14} />}
            className="lg-sidebar-toggle w-8 !px-0"
            onClick={() => setSidebarOpen(v => !v)}
            aria-label={sidebarOpen ? 'Hide status panel' : 'Show status panel'}
            aria-expanded={sidebarOpen}
            title="Toggle status panel"
          />
        </div>
      </header>

      {/* Main Two-Column Layout: Chat + Fixed Compact Status Sidebar */}
      <div className="lg-body">
        <main className="lg-chat" aria-label={`Conversation with ${name}`}>
          {error && (
            <div className="lg-error-banner" role="alert">
              <span>{error}</span>
              <button
                type="button"
                className="lg-error-close"
                onClick={() => setError('')}
                aria-label="Dismiss error"
              >
                <X size={13} />
              </button>
            </div>
          )}

          <div className="lg-messages" ref={feedRef} aria-live="polite">
            {messages.length === 0 && !loading && !sending && (
              <div className="lg-empty-chat">
                <Sparkles size={22} className="text-sky-400/80" />
                <p>Start a conversation with {name}</p>
                <span>Messages sync with your active Entity session and Telegram.</span>
              </div>
            )}

            {messages.map((m, i) => (
              <article
                key={m.id ?? `${m.role}-${m.ts ?? i}`}
                className={`lg-msg ${m.role === 'user' ? 'is-user' : 'is-entity'}`}
              >
                <div className="lg-msg-meta">
                  <strong className={m.role === 'user' ? 'user' : 'entity'}>
                    {m.role === 'user' ? 'You' : name}
                  </strong>
                  {m.channel === 'telegram' && <span className="lg-tg-tag">TG</span>}
                  {m.ts && <span className="lg-msg-time">{fmtTime(m.ts)}</span>}
                </div>
                <div className="lg-msg-body">{m.text}</div>
              </article>
            ))}

            {sending && (
              <div className="lg-thinking" role="status">
                <span className="lg-pulse-dot" />
                <span>{name} is thinking…</span>
              </div>
            )}

            {!sending && loading && !ready && (
              <div className="lg-thinking" role="status">
                <span className="lg-pulse-dot" />
                <span>Connecting to {name}…</span>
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
              placeholder={`Message ${name}…`}
              disabled={sending}
              aria-label={`Message ${name}`}
            />
            <GlassButton
              type="submit"
              size="md"
              material="tinted"
              className="bg-sky-500 text-white w-10 !px-0 shrink-0"
              icon={<ArrowUp size={16} />}
              disabled={sessionBusy || !input.trim()}
              aria-label="Send message"
            />
          </form>

          <div className="lg-composer-foot">
            <span>Enter to send · Shift+Enter for new line</span>
            {mirrorToTelegram && <span className="lg-mirror-hint">TG Mirror On</span>}
          </div>
        </main>

        {sidebarOpen && (
          <div
            className="lg-sidebar-scrim"
            aria-hidden="true"
            onClick={() => setSidebarOpen(false)}
          />
        )}

        <aside
          className={`lg-sidebar${sidebarOpen ? ' is-open' : ''}`}
          aria-label="Entity status"
        >
          {/* 1. Core & Epoch */}
          <section className="lg-card">
            <div className="lg-card-head">
              <h2>Core &amp; Epoch</h2>
              {telemetry?.hard_oom ? (
                <span className="lg-alert-pill danger">Hard OOM</span>
              ) : telemetry?.soft_rotate_due ? (
                <span className="lg-alert-pill warn">Rotate due</span>
              ) : null}
            </div>

            <div className="lg-kv-rows">
              <div>
                <span>Model</span>
                <strong title={providerModel}>{providerModel}</strong>
              </div>
              {link?.endpoint && (
                <div>
                  <span>Endpoint</span>
                  <strong title={link.endpoint}>{link.endpoint}</strong>
                </div>
              )}
            </div>

            <div className="lg-llm-row">
              <span className={`lg-llm-status ${llmStatusTone}`}>
                <Wifi size={12} />
                <span>{llmStatusLabel}</span>
              </span>
              <GlassButton
                size="sm"
                material="clear"
                icon={<RefreshCw size={12} className={probing ? 'animate-spin' : ''} />}
                iconPosition="start"
                onClick={() => void onProbeLlm()}
                disabled={sessionBusy}
                aria-label="Probe LLM endpoint"
              >
                Probe
              </GlassButton>
            </div>

            {telemetry && (
              <ContextGauge
                epochId={telemetry.epoch_id}
                ctxPct={telemetry.ctx_pct}
                kvHitPct={telemetry.kv_hit_pct}
                warn={telemetry.soft_rotate_due}
                danger={telemetry.hard_oom}
              />
            )}

            <div className="lg-card-action">
              <GlassActionButton
                size="sm"
                material="tinted"
                className="bg-indigo-500/80 text-white"
                pendingLabel="Rotating…"
                successLabel="Rotated"
                errorLabel="Rotate Epoch"
                resetAfter={1800}
                disabled={sessionBusy}
                onAction={onRotateEpoch}
              >
                Rotate Epoch
              </GlassActionButton>
            </div>
          </section>

          {/* 2. Telegram / Channels */}
          <section className="lg-card">
            <div className="lg-card-head">
              <h2>Channels</h2>
            </div>

            <div className="lg-kv-rows">
              <div>
                <span>Desktop</span>
                <strong className="text-emerald-400">Active</strong>
              </div>
              <div>
                <span>Telegram</span>
                <strong className={tgSynced ? 'text-sky-300' : 'text-slate-400'}>
                  {tgSynced ? 'Synced' : 'Offline'}
                </strong>
              </div>
            </div>

            <div className="lg-card-action">
              <GlassButton
                size="sm"
                material={mirrorToTelegram ? 'tinted' : 'clear'}
                className={mirrorToTelegram ? 'bg-sky-500/80 text-white' : ''}
                icon={<Radio size={13} />}
                iconPosition="start"
                aria-pressed={mirrorToTelegram}
                onClick={toggleMirror}
              >
                {mirrorToTelegram ? 'TG Mirror: On' : 'TG Mirror: Off'}
              </GlassButton>
            </div>
          </section>

          {/* 3. Mounted Workbenches */}
          <section className="lg-card">
            <div className="lg-card-head">
              <h2>Mounts</h2>
              {mounts.length > 0 && <span className="lg-count-pill">{mounts.length}</span>}
            </div>

            {mounts.length > 0 ? (
              <div className="lg-chips">
                {mounts.map(m => (
                  <span key={m} className="lg-chip" title={m}>
                    <FolderOpen size={11} className="shrink-0" />
                    <span>{m}</span>
                  </span>
                ))}
              </div>
            ) : (
              <p className="lg-empty">No mounted workbenches</p>
            )}
          </section>

          {/* 4. Active Workers */}
          <section className="lg-card">
            <div className="lg-card-head">
              <h2>Workers</h2>
              {workers.length > 0 && <span className="lg-count-pill">{workers.length}</span>}
            </div>

            {workers.length > 0 ? (
              <div className="lg-worker-list">
                {workers.map(w => (
                  <div key={w.pid} className="lg-worker-row">
                    <div className="lg-worker-main">
                      <strong>{w.harness}</strong>
                      <small title={w.workbench || w.pid}>{w.workbench || w.pid}</small>
                    </div>
                    <span className={`lg-worker-state ${workerStateTone(w.state)}`}>
                      {w.state}
                    </span>
                  </div>
                ))}
              </div>
            ) : (
              <p className="lg-empty">No active workers</p>
            )}
          </section>
        </aside>
      </div>

      <GlassToaster gather={false} title="Esquadra" />
    </div>
  );
}

const mount = document.getElementById('root');
if (mount) createRoot(mount).render(<App />);
