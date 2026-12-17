import {useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {ArrowUp, Circle, Focus, Layers, RefreshCw} from 'lucide-react';
import {invoke} from '@tauri-apps/api/core';
import './style.css';
import Admin, {readConfig} from './Admin';
import {ThemePicker} from './ThemePicker';
import './desktop.css';
import './iris.css';

const modes = {Work: Layers, Personal: Circle, Focus};
type Message = {role: 'user' | 'assistant', text: string};
type History = {name: string, messages: Message[]};
const errors: Record<string, string> = {
  busy: 'Entity уже запущена. Остановите другой сеанс или сервис и обновите историю.',
  setup: 'Не удалось открыть профиль. Завершите настройку Entity и обновите историю.',
  context: 'Контекст заблокирован. Закройте приложение и проверьте настройки доступа через entity context.' ,
  runtime: 'Нет связи с Entity. Проверьте установку и обновите историю.',
  stopped: 'Выполнение остановлено. Обновите историю перед повторной отправкой.',
  request: 'Не удалось получить ответ. Обновите историю перед повторной отправкой.',
};

async function call<T>(op: string, args?: Record<string, string>): Promise<T> {
  const data = await invoke<T & {error?: string}>(op, args);
  if (data.error) throw data.error;
  return data;
}

function Clock() {
  const [now, setNow] = useState(new Date());
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(timer);
  }, []);
  return <div className="local-time"><time>{now.toLocaleTimeString('en-GB')}</time>
    <small>{now.toLocaleDateString('ru-RU')} // LOCAL</small></div>;
}

function App() {
  const [config] = useState(readConfig);
  const [mode, setMode] = useState(config.mode);
  const [quiet, setQuiet] = useState(config.quiet);
  const [admin, setAdmin] = useState(location.hash === '#admin');
  const commands = useRef<HTMLDialogElement>(null);
  const [tasks, setTasks] = useState<{text:string, done:boolean}[]>([]);
  const [task, setTask] = useState('');
  const done = tasks.filter(t => t.done).length;
  useEffect(() => {
    const sync = () => setAdmin(location.hash === '#admin');
    const shortcuts = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.code === 'KeyK' && commands.current) {
        e.preventDefault(); commands.current.showModal();
      }
    };
    window.addEventListener('keydown', shortcuts);
    window.addEventListener('hashchange', sync);
    return () => {
      window.removeEventListener('keydown', shortcuts);
      window.removeEventListener('hashchange', sync);
    };
  }, []);
  const [name, setName] = useState('Entity');
  const [messages, setMessages] = useState<Message[]>([]);
  const [draft, setDraft] = useState('');
  const [note, setNote] = useState(() => {
    try {return localStorage.getItem('evi-note') || '';} catch {return '';}
  });
  const [saved, setSaved] = useState(true);
  const [phase, setPhase] = useState<'loading'|'ready'|'sending'|'error'>('loading');
  const [error, setError] = useState('');
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const size = new TextEncoder().encode(draft).length;
  const canSend = phase === 'ready' && draft.trim() && size <= 65536;

  function fail(code: unknown) {
    setError(errors[String(code)] || errors.runtime);
    setPhase('error');
  }
  async function load() {
    setPhase('loading');
    try {
      const history = await call<History>('history');
      setMessages(history.messages);
      setName(history.name);
      setPhase('ready');
    } catch (e) { fail(e); }
  }
  useEffect(() => { void load(); }, []);
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
    if (phase === 'ready') input.current?.focus();
  }, [messages, phase, admin]);

  async function send() {
    if (!canSend) return;
    const text = draft.trim();
    setMessages(prev => [...prev, {role: 'user', text}]);
    setPhase('sending');
    setDraft('');
    try {
      const {reply} = await call<{reply: string}>('send_message', {text});
      setMessages(prev => [...prev, {role: 'assistant', text: reply}]);
      setPhase('ready');
    } catch (e) {
      setDraft(text);
      setMessages(prev => prev.slice(0, -1));
      fail(e);
    }
  }

  if (admin) return <Admin onClose={() => {location.hash = '';}}
    onApply={(m,q) => {setMode(m); setQuiet(q);}}/>;
  return <main className={`app studio ${quiet ? 'quiet' : ''} ${mode === 'Focus' ? 'focus-mode' : ''}`}>
    <div className="hud-backdrop" aria-hidden="true"><div className="horizon-grid"/><div className="backdrop-word">EVI</div></div>
    <header><strong>ESQUADRA <span>// STUDIO</span></strong>
      <nav className="mode-switch" aria-label="Режим отображения">
        {Object.entries(modes).map(([m, Icon]) => <button key={m} className={mode === m ? 'active' : ''} aria-pressed={mode === m}
          onClick={() => setMode(m)}><Icon size={15}/>{m}</button>)}
      </nav>
      <ThemePicker/>
      <button onClick={() => commands.current?.showModal()}>Ctrl K</button>
      <a className="admin-entry" href="#admin">ADMIN</a>
    </header>
    <dialog ref={commands} aria-label="Быстрые команды"><h2>// COMMANDS</h2><form method="dialog">
      {Object.keys(modes).map(m => <button key={m} onClick={() => setMode(m)}>{m}</button>)}
      <button onClick={() => {location.hash = 'admin';}}>Administration</button>
      <button>Закрыть · Esc</button>
    </form></dialog>
    <div className="dashboard">
      {mode !== 'Focus' && <aside className="left-column">
        <Clock/>
        {mode === 'Work' ? <><h2><i>01</i> Вопросы</h2>
          {!messages.some(m => m.role === 'user') && <small>Здесь появятся ваши сообщения.</small>}
          {messages.map((m,i) => m.role === 'user' && <button className="jump" key={i}
            onClick={() => log.current?.children[i].scrollIntoView({block:'start'})}>{m.text}</button>)}
        </> : <><h2><i>02</i> Заметка</h2><textarea aria-label="Личная заметка" value={note}
          onChange={e => {
            setNote(e.target.value);
            try {localStorage.setItem('evi-note', e.target.value); setSaved(true);}
            catch {setSaved(false);}
          }} placeholder="Записать мысль…"/>
          <small>{saved ? 'Локальная заметка. Не отправляется Entity.' : 'Не удалось сохранить заметку.'}</small></>}
        <small className="shared">Один чат для всех режимов</small>
      </aside>}
      <section className="workspace panel">
        <div className="workspace-top"><b><span>✳</span> {name}</b> CHAT
          <button aria-label="Обновить историю" title="Обновить историю" onClick={load}
            disabled={phase === 'loading' || phase === 'sending'}><RefreshCw size={17}/></button>
        </div>
        <div className="messages" role="log" ref={log}>
          {messages.map((m,i) => <article key={i} className={m.role + '-message'}>
            <b>{m.role === 'user' ? 'Вы' : name}</b>{m.text}
          </article>)}
          {phase === 'ready' && !messages.length && <div className="empty"><span>✳</span>С чего начнём?</div>}
          {phase === 'loading' && <p>Открываю историю…</p>}
          {phase === 'sending' && <p>Жду ответа…</p>}
        </div>
        {phase === 'error' && <div role="alert">{error} <button onClick={load}>Обновить историю</button></div>}
        <div className="composer">
          <textarea ref={input} aria-label="Сообщение" placeholder="Напишите сообщение…" value={draft}
            readOnly={phase === 'sending'} onChange={e => setDraft(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault(); void send();
              }
            }}/>
          <button aria-label="Отправить" disabled={!canSend} onClick={send}><ArrowUp/></button>
        </div>
        <small>{size > 65536 ? 'Сообщение больше 64 КБ' : 'Enter — отправить   ·   Shift + Enter — новая строка'}</small>
      </section>
      {mode !== 'Focus' && <aside className="right-column">
        <div className="meter"><b>{done} / {tasks.length}</b><small> TASKS // DONE</small>
          <div>{Array.from({length:18}, (_, i) => <i key={i} className={i * tasks.length < 18 * done ? 'filled' : ''}/>)}</div>
        </div>
        <h2><i>03</i> Задачи</h2>
        <form onSubmit={e => {
          e.preventDefault();
          if (task.trim()) {setTasks([...tasks, {text:task.trim(), done:false}]); setTask('');}
        }}><input aria-label="Новая задача" placeholder="Новая задача" value={task} onChange={e => setTask(e.target.value)}/>
          <button disabled={!task.trim()} aria-label="Добавить задачу">+</button></form>
        {tasks.map((t,i) => <label key={i}><input type="checkbox" checked={t.done}
          onChange={() => setTasks(tasks.map((v,j) => i === j ? {...v, done:!v.done} : v))}/>{t.text}</label>)}
        <small>Список на этот сеанс</small>
      </aside>}
    </div>
  </main>;
}
createRoot(document.getElementById('root')!).render(<App/>);
