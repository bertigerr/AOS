import {useEffect, useMemo, useState} from 'react';
import {
  Activity, Cpu, Folder, Plus, Radio, RotateCcw, Search, StickyNote, Trash2, X,
} from 'lucide-react';
import {HudSettings, Message, SessionTask, Telemetry} from '../bridge';

function formatShortTime(ts?: string): string {
  if (!ts) return '';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
}

function ClockCard({connection}: {connection?: 'local' | 'service'}) {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);
  return <section className="hud-card local-time">
    <div className="card-kicker">
      <span>LOCAL CLOCK</span>
      <span className={`link-pill ${connection || 'offline'}`}>
        <i/>{connection === 'service' ? 'SERVICE' : connection === 'local' ? 'LOCAL' : 'SYNC'}
      </span>
    </div>
    <time>{now.toLocaleTimeString('en-GB')}</time>
    <small>{now.toLocaleDateString('ru-RU', {weekday: 'short', day: '2-digit', month: 'short', year: 'numeric'})}</small>
  </section>;
}

type LeftWingProps = {
  hud: HudSettings;
  mode: string;
  messages: Message[];
  telemetry?: Telemetry;
  note: string;
  noteSaved: boolean;
  onNoteChange: (val: string) => void;
  onJumpToMessage: (index: number) => void;
  onFocusWing: () => void;
  active: boolean;
};

export function LeftWing({
  hud, mode, messages, telemetry, note, noteSaved, onNoteChange, onJumpToMessage, onFocusWing, active,
}: LeftWingProps) {
  const [query, setQuery] = useState('');
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    const indexed = messages.map((m, index) => ({m, index}));
    const list = q
      ? indexed.filter(({m}) => m.text.toLowerCase().includes(q))
      : indexed.filter(({m}) => m.role === 'user');
    return list.slice(-18).reverse();
  }, [messages, query]);

  const showNoteFirst = mode === 'Personal';
  const searchBlock = hud.widgets.search && (
    <section className="hud-card search-card" key="search">
      <div className="card-head">
        <h2><i>01</i> История и поиск</h2>
        <span className="count-tag">{matches.length}</span>
      </div>
      <div className="hud-search-box">
        <Search size={14}/>
        <input
          aria-label="Поиск по истории"
          placeholder="Фильтр сообщений…"
          value={query}
          onChange={e => setQuery(e.target.value)}
        />
        {query && <button type="button" className="mini-clear" aria-label="Очистить поиск" onClick={() => setQuery('')}><X size={13}/></button>}
      </div>
      <div className="jump-list">
        {matches.length === 0 && <small>{query ? 'Совпадений не найдено.' : 'Здесь появятся ваши сообщения и поиск по диалогу.'}</small>}
        {matches.map(({m, index}) => (
          <button type="button" className="jump" key={`${m.id ?? index}`} onClick={() => onJumpToMessage(index)}>
            <span className="jump-meta">
              <em>{m.role === 'user' ? 'ВЫ' : 'ENTITY'}</em>
              {m.channel === 'telegram' && <b className="chan-tg">TG</b>}
              {m.ts && <span>{formatShortTime(m.ts)}</span>}
            </span>
            <span className="jump-text">{m.text}</span>
          </button>
        ))}
      </div>
    </section>
  );

  const noteBlock = hud.widgets.note && (
    <section className="hud-card note-card" key="note">
      <div className="card-head">
        <h2><i>02</i> <StickyNote size={14}/> Заметка</h2>
        <span className="count-tag">{noteSaved ? 'SAVED' : 'LOCAL'}</span>
      </div>
      <textarea
        aria-label="Личная заметка"
        value={note}
        onChange={e => onNoteChange(e.target.value)}
        placeholder="Мысли, черновики, планы… Хранится локально и не отправляется Entity."
      />
      <small>{noteSaved ? 'Сохраняется локально в окне · не передаётся Entity' : 'Не удалось сохранить заметку.'}</small>
    </section>
  );

  const mountsBlock = hud.widgets.mounts && (
    <section className="hud-card mounts-card" key="mounts">
      <div className="card-head">
        <h2><i>03</i> <Folder size={14}/> Workbenches</h2>
        <span className="count-tag">{telemetry?.mounts.length ?? 0}</span>
      </div>
      {telemetry?.mounts.length ? (
        <div className="chip-grid">
          {telemetry.mounts.map(m => <span className="hud-chip" key={m}>{m}</span>)}
        </div>
      ) : (
        <small>Нет смонтированных рабочих папок в kernel.toml.</small>
      )}
    </section>
  );

  return (
    <aside
      className={`hud-wing wing-left ${active ? 'wing-active' : 'wing-peek'}`}
      aria-label="Левая панель: память и поиск"
      onClick={() => { if (!active) onFocusWing(); }}
    >
      <div className="wing-banner">
        <span>SECTOR 01 // MEMORY &amp; NAV</span>
        {!active && <small>НАЖМИТЕ ИЛИ КРАЙ ◀</small>}
      </div>
      {hud.widgets.clock && <ClockCard connection={telemetry?.connection}/>}
      {showNoteFirst ? [noteBlock, searchBlock, mountsBlock] : [searchBlock, noteBlock, mountsBlock]}
      <small className="shared">Общая история для Work, Personal, Focus и Telegram</small>
    </aside>
  );
}

type RightWingProps = {
  hud: HudSettings;
  telemetry?: Telemetry;
  tasks: SessionTask[];
  onAddTask: (text: string) => void;
  onToggleTask: (id: string) => void;
  onDeleteTask: (id: string) => void;
  onRotate: () => void;
  busy: boolean;
  onFocusWing: () => void;
  active: boolean;
};

export function RightWing({
  hud, telemetry, tasks, onAddTask, onToggleTask, onDeleteTask, onRotate, busy, onFocusWing, active,
}: RightWingProps) {
  const [draftTask, setDraftTask] = useState('');
  const [confirmRotate, setConfirmRotate] = useState(false);
  const done = tasks.filter(t => t.done).length;
  const ctxPct = Math.max(0, Math.min(100, telemetry?.ctx_pct ?? 0));
  const ctxWarn = Boolean(telemetry?.hard_oom || telemetry?.soft_rotate_due || ctxPct >= 75);

  return (
    <aside
      className={`hud-wing wing-right ${active ? 'wing-active' : 'wing-peek'}`}
      aria-label="Правая панель: ядро и задачи"
      onClick={() => { if (!active) onFocusWing(); }}
    >
      <div className="wing-banner">
        <span>SECTOR 03 // KERNEL &amp; OPS</span>
        {!active && <small>НАЖМИТЕ ИЛИ КРАЙ ▶</small>}
      </div>

      {hud.widgets.vitals && (
        <section className={`hud-card vitals-card ${ctxWarn ? 'warn' : ''}`}>
          <div className="card-kicker">
            <span><Cpu size={13}/> ENTITY KERNEL</span>
            <span className={`link-pill ${telemetry?.connection || 'offline'}`}>
              <i/>{telemetry ? (telemetry.connection === 'service' ? 'BG SERVICE' : 'LOCAL OWNER') : 'OFFLINE'}
            </span>
          </div>
          {telemetry ? <>
            <div className="vitals-row">
              <div><small>EPOCH</small><b>#{telemetry.epoch_id}</b></div>
              <div><small>CONTEXT</small><b>{ctxPct.toFixed(0)}%</b></div>
              <div><small>KV HIT</small><b>{telemetry.kv_hit_pct === null ? 'N/A' : `${telemetry.kv_hit_pct}%`}</b></div>
            </div>
            <div className="seg-bar" aria-label={`Контекст ${ctxPct}%`}>
              {Array.from({length: 18}, (_, i) => (
                <i key={i} className={i * 100 < 18 * ctxPct ? (ctxWarn ? 'filled hot' : 'filled') : ''}/>
              ))}
            </div>
            <div className="meta-pairs">
              <span><em>MODEL</em> {telemetry.provider} / {telemetry.model}</span>
              <span>
                <em>TELEGRAM</em> <Radio size={12}/>{' '}
                {telemetry.telegram ? (hud.mirrorToTelegram ? 'ENABLED · MIRROR ON' : 'ENABLED · SYNC ONLY') : 'OFF'}
              </span>
            </div>
            <div className="vitals-actions">
              {!confirmRotate ? (
                <button
                  type="button"
                  className="hud-btn"
                  disabled={busy}
                  onClick={e => { e.stopPropagation(); setConfirmRotate(true); }}
                >
                  <RotateCcw size={13}/> Rotate Epoch
                </button>
              ) : (
                <div className="confirm-row">
                  <button
                    type="button"
                    className="hud-btn danger"
                    disabled={busy}
                    onClick={e => { e.stopPropagation(); setConfirmRotate(false); onRotate(); }}
                  >
                    Подтвердить ротацию
                  </button>
                  <button
                    type="button"
                    className="hud-btn"
                    onClick={e => { e.stopPropagation(); setConfirmRotate(false); }}
                  >
                    Отмена
                  </button>
                </div>
              )}
            </div>
          </> : <small>Ожидание телеметрии ядра…</small>}
        </section>
      )}

      {hud.widgets.workers && (
        <section className="hud-card workers-card">
          <div className="card-head">
            <h2><i>04</i> <Activity size={14}/> Воркеры</h2>
            <span className="count-tag">{telemetry?.workers.length ?? 0}</span>
          </div>
          {telemetry?.workers.length ? (
            <div className="worker-list">
              {telemetry.workers.map(w => (
                <div className={`worker-row state-${w.state.toLowerCase()}`} key={w.pid}>
                  <b>{w.pid}</b>
                  <span>{w.harness} · {w.workbench}</span>
                  <em>{w.state}</em>
                </div>
              ))}
            </div>
          ) : (
            <small>STANDBY // Нет активных фоновых воркеров.</small>
          )}
        </section>
      )}

      {hud.widgets.tasks && (
        <section className="hud-card tasks-card">
          <div className="card-head">
            <h2><i>05</i> Задачи</h2>
            <span className="count-tag">{done}/{tasks.length}</span>
          </div>
          <div className="seg-bar compact">
            {Array.from({length: 14}, (_, i) => (
              <i key={i} className={tasks.length > 0 && i * tasks.length < 14 * done ? 'filled' : ''}/>
            ))}
          </div>
          {telemetry?.cards.length ? (
            <div className="kernel-cards">
              <small>KERNEL TASK CARDS</small>
              {telemetry.cards.map(c => (
                <div className="kcard" key={c.task}>
                  <b>{c.task} <em>{c.status}</em></b>
                  <small>{c.next_step || c.goal}</small>
                </div>
              ))}
            </div>
          ) : null}
          <form className="task-form" onSubmit={e => {
            e.preventDefault();
            if (draftTask.trim()) { onAddTask(draftTask.trim()); setDraftTask(''); }
          }}>
            <input
              aria-label="Новая задача"
              placeholder="Добавить задачу…"
              value={draftTask}
              onChange={e => setDraftTask(e.target.value)}
            />
            <button type="submit" disabled={!draftTask.trim()} aria-label="Добавить задачу"><Plus size={15}/></button>
          </form>
          <div className="task-list">
            {tasks.map(t => (
              <div className="task-item" key={t.id}>
                <label>
                  <input type="checkbox" checked={t.done} onChange={() => onToggleTask(t.id)}/>
                  <span>{t.text}</span>
                </label>
                <button type="button" className="task-del" aria-label={`Удалить ${t.text}`} onClick={() => onDeleteTask(t.id)}>
                  <Trash2 size={13}/>
                </button>
              </div>
            ))}
            {!tasks.length && <small>Личный список задач (сохраняется локально).</small>}
          </div>
        </section>
      )}
    </aside>
  );
}
