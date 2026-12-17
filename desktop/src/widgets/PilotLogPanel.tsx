import {FormEvent, useMemo, useState} from 'react';
import {
  ArrowRightCircle, BookOpen, Check, Edit3, Lightbulb, MessageSquare, Plus, RefreshCw, Search, Trash2, X,
} from 'lucide-react';
import {
  PilotLogEntry, PilotLogKind, RepoLink,
  appendPilotLog, createTaskFromLog, deletePilotLog, searchPilotLog, updatePilotLog,
} from '../bridge';

const KIND_META: Record<PilotLogKind, {label: string; short: string}> = {
  idea: {label: 'Идеи', short: 'IDEA'},
  problem: {label: 'Проблемы', short: 'PROBLEM'},
  decision: {label: 'Решения', short: 'DECISION'},
  note: {label: 'Заметки', short: 'NOTE'},
  summary: {label: 'Итоги', short: 'SUMMARY'},
};

const ALL_KINDS: PilotLogKind[] = ['idea', 'problem', 'decision', 'note', 'summary'];

function shortTime(ts: string): string {
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? ts.slice(11, 16) : d.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
}

function formatDay(day: string): string {
  const d = new Date(`${day}T00:00:00`);
  if (Number.isNaN(d.getTime())) return day;
  return d.toLocaleDateString('ru-RU', {weekday: 'short', day: '2-digit', month: 'long', year: 'numeric'});
}

type Props = {
  entries: PilotLogEntry[];
  repos: RepoLink[];
  mounts: string[];
  onRefresh: () => Promise<void>;
  onOpenTask: (taskId: string) => void;
  onSendToChat: (prompt: string) => void;
};

export function PilotLogPanel({entries, repos, mounts, onRefresh, onOpenTask, onSendToChat}: Props) {
  const [kindFilter, setKindFilter] = useState<PilotLogKind | ''>('');
  const [query, setQuery] = useState('');
  const [searchResults, setSearchResults] = useState<PilotLogEntry[] | null>(null);
  const [showAdd, setShowAdd] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [err, setErr] = useState('');

  // Draft form state
  const [kind, setKind] = useState<PilotLogKind>('idea');
  const [scope, setScope] = useState('personal');
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [tags, setTags] = useState('');

  // Inline edit state
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState('');
  const [editBody, setEditBody] = useState('');
  const [editKind, setEditKind] = useState<PilotLogKind>('note');
  const [editScope, setEditScope] = useState('personal');
  const [editTags, setEditTags] = useState('');

  // Convert to task space selector
  const [convertId, setConvertId] = useState<string | null>(null);
  const [convertSpace, setConvertSpace] = useState('solo');

  const visibleEntries = useMemo(() => {
    const base = searchResults !== null ? searchResults : entries;
    return kindFilter ? base.filter(e => e.kind === kindFilter) : base;
  }, [entries, searchResults, kindFilter]);

  const grouped = useMemo(() => {
    const map = new Map<string, PilotLogEntry[]>();
    for (const item of visibleEntries) {
      const list = map.get(item.day) ?? [];
      list.push(item);
      map.set(item.day, list);
    }
    return Array.from(map.entries());
  }, [visibleEntries]);

  async function runSearch(nextQuery: string, nextKind = kindFilter) {
    setQuery(nextQuery);
    const trimmed = nextQuery.trim();
    if (!trimmed) {
      setSearchResults(null);
      return;
    }
    try {
      const found = await searchPilotLog(trimmed, {kind: nextKind || undefined, limit: 40});
      setSearchResults(found);
      setErr('');
    } catch (e) {
      setErr(String(e));
    }
  }

  async function handleCreate(e: FormEvent) {
    e.preventDefault();
    if (!title.trim() || !body.trim()) return;
    setBusy(true);
    setErr('');
    try {
      await appendPilotLog({kind, title: title.trim(), body: body.trim(), scope: scope.trim() || 'personal', tags});
      setTitle('');
      setBody('');
      setTags('');
      setShowAdd(false);
      setNotice('Записано в PILOT LOG.');
      await onRefresh();
      if (query.trim()) await runSearch(query);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  function startEdit(entry: PilotLogEntry) {
    setEditingId(entry.id);
    setEditTitle(entry.title);
    setEditBody(entry.body);
    setEditKind(entry.kind);
    setEditScope(entry.scope);
    setEditTags(entry.tags.join(', '));
    setErr('');
  }

  async function saveEdit(e: FormEvent) {
    e.preventDefault();
    if (!editingId) return;
    setBusy(true);
    setErr('');
    try {
      await updatePilotLog({
        id: editingId,
        kind: editKind,
        scope: editScope.trim() || 'personal',
        title: editTitle.trim(),
        body: editBody.trim(),
        tags: editTags,
      });
      setEditingId(null);
      setNotice('Запись обновлена.');
      await onRefresh();
      if (query.trim()) await runSearch(query);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(id: string) {
    setBusy(true);
    setErr('');
    try {
      await deletePilotLog(id);
      setNotice('Запись удалена.');
      await onRefresh();
      if (query.trim()) await runSearch(query);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  async function handleConvert(entryId: string, space: string) {
    setBusy(true);
    setErr('');
    try {
      const task = await createTaskFromLog(entryId, space, 'P2');
      setConvertId(null);
      await onRefresh();
      onOpenTask(task.id);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  const scopeSuggestions = Array.from(new Set(['personal', ...mounts, ...repos.map(r => r.repo_id)]));

  return (
    <div className="ws-panel pilot-log-panel">
      <div className="ws-toolbar">
        <div className="ws-search">
          <Search size={14}/>
          <input
            aria-label="Поиск по PILOT LOG"
            placeholder="Поиск идей, проблем, решений…"
            value={query}
            onChange={e => void runSearch(e.target.value)}
          />
          {query && (
            <button type="button" className="mini-clear" aria-label="Сбросить поиск" onClick={() => void runSearch('')}>
              <X size={13}/>
            </button>
          )}
        </div>
        <button type="button" className="ws-btn primary" onClick={() => setShowAdd(v => !v)}>
          <Plus size={14}/> Записать
        </button>
        <button type="button" className="ws-btn icon" title="Обновить PILOT LOG" aria-label="Обновить PILOT LOG" onClick={() => void onRefresh()}>
          <RefreshCw size={14}/>
        </button>
      </div>

      <div className="ws-chips" role="tablist" aria-label="Фильтр типа записи">
        <button
          type="button"
          className={kindFilter === '' ? 'active' : ''}
          onClick={() => { setKindFilter(''); if (query.trim()) void runSearch(query, ''); }}
        >
          Все ({entries.length})
        </button>
        {ALL_KINDS.map(k => (
          <button
            type="button"
            key={k}
            className={kindFilter === k ? 'active' : ''}
            onClick={() => { setKindFilter(k); if (query.trim()) void runSearch(query, k); }}
          >
            {KIND_META[k].label}
          </button>
        ))}
      </div>

      <div className="ws-hint-strip">
        <Lightbulb size={13}/>
        <span>
          Личный бортовой журнал (<code>~/.agentos/pilot-log/</code>). Можно просто сказать Entity в чате:
          <em> «Запиши в pilot log идею: …»</em> или <em>«Разобрали проблему … — зафиксируй»</em>.
        </span>
      </div>

      {err && <div className="ws-banner error" role="alert">{err}</div>}
      {notice && !err && <div className="ws-banner ok" role="status">{notice}</div>}

      {showAdd && (
        <form className="ws-form-card" onSubmit={e => void handleCreate(e)}>
          <div className="ws-form-row">
            <select aria-label="Тип записи" value={kind} onChange={e => setKind(e.target.value as PilotLogKind)}>
              {ALL_KINDS.map(k => <option key={k} value={k}>{KIND_META[k].short} · {KIND_META[k].label}</option>)}
            </select>
            <input
              aria-label="Контекст или проект"
              list="pilot-log-scopes"
              placeholder="personal / проект"
              value={scope}
              onChange={e => setScope(e.target.value)}
            />
            <datalist id="pilot-log-scopes">
              {scopeSuggestions.map(s => <option key={s} value={s}/>)}
            </datalist>
            <input
              aria-label="Теги через запятую"
              placeholder="теги (через запятую)"
              value={tags}
              onChange={e => setTags(e.target.value)}
            />
          </div>
          <input
            aria-label="Заголовок записи"
            placeholder="Короткий заголовок (идея, проблема, решение)…"
            value={title}
            onChange={e => setTitle(e.target.value)}
            required
          />
          <textarea
            aria-label="Текст записи"
            placeholder="Что рассмотрели, какая идея пришла или к какому решению пришли…"
            value={body}
            onChange={e => setBody(e.target.value)}
            rows={3}
            required
          />
          <div className="ws-form-actions">
            <button type="button" className="ws-btn" onClick={() => setShowAdd(false)}>Отмена</button>
            <button type="submit" className="ws-btn primary" disabled={busy || !title.trim() || !body.trim()}>
              <Check size={14}/> Сохранить запись
            </button>
          </div>
        </form>
      )}

      <div className="ws-scroll-body">
        {!grouped.length && (
          <div className="ws-empty">
            <BookOpen size={26}/>
            <strong>{query ? 'По запросу ничего не найдено' : 'PILOT LOG пока пуст'}</strong>
            <small>
              Попросите Entity в чате: «Запиши в pilot log: сегодня разобрали…» или нажмите «Записать» выше.
            </small>
          </div>
        )}

        {grouped.map(([day, list]) => (
          <section className="log-day-group" key={day}>
            <div className="log-day-head">
              <span>{formatDay(day)}</span>
              <small>{day}</small>
            </div>
            {list.map(entry => (
              <article className={`log-entry kind-${entry.kind}`} key={entry.id}>
                {editingId === entry.id ? (
                  <form className="ws-form-card inline" onSubmit={e => void saveEdit(e)}>
                    <div className="ws-form-row">
                      <select value={editKind} onChange={e => setEditKind(e.target.value as PilotLogKind)}>
                        {ALL_KINDS.map(k => <option key={k} value={k}>{KIND_META[k].short}</option>)}
                      </select>
                      <input value={editScope} onChange={e => setEditScope(e.target.value)} placeholder="scope"/>
                      <input value={editTags} onChange={e => setEditTags(e.target.value)} placeholder="теги"/>
                    </div>
                    <input value={editTitle} onChange={e => setEditTitle(e.target.value)} required/>
                    <textarea value={editBody} onChange={e => setEditBody(e.target.value)} rows={3} required/>
                    <div className="ws-form-actions">
                      <button type="button" className="ws-btn" onClick={() => setEditingId(null)}>Отмена</button>
                      <button type="submit" className="ws-btn primary" disabled={busy}>Сохранить</button>
                    </div>
                  </form>
                ) : (
                  <>
                    <div className="log-entry-head">
                      <span className={`kind-badge ${entry.kind}`}>{KIND_META[entry.kind].short}</span>
                      <span className="scope-pill">{entry.scope}</span>
                      <span className={`by-pill ${entry.by === 'entity' ? 'entity' : 'pilot'}`}>
                        {entry.by === 'entity' ? 'ENTITY' : 'PILOT'}
                      </span>
                      <time>{shortTime(entry.ts)}</time>
                      <div className="log-entry-actions">
                        {entry.task_id ? (
                          <button type="button" className="mini-action accent" onClick={() => onOpenTask(entry.task_id)}>
                            <ArrowRightCircle size={12}/> {entry.task_id}
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="mini-action"
                            onClick={() => { setConvertId(convertId === entry.id ? null : entry.id); setConvertSpace('solo'); }}
                          >
                            <Plus size={12}/> В задачу
                          </button>
                        )}
                        <button
                          type="button"
                          className="mini-action"
                          title="Продолжить обсуждение в чате"
                          onClick={() => onSendToChat(`Вернёмся к записи из PILOT LOG (${entry.day}, ${entry.title}):\n${entry.body}\n\n`)}
                        >
                          <MessageSquare size={12}/> В чат
                        </button>
                        <button type="button" className="mini-action" aria-label="Редактировать" onClick={() => startEdit(entry)}>
                          <Edit3 size={12}/>
                        </button>
                        <button type="button" className="mini-action danger" aria-label="Удалить" onClick={() => void handleDelete(entry.id)}>
                          <Trash2 size={12}/>
                        </button>
                      </div>
                    </div>
                    <h3>{entry.title}</h3>
                    <p>{entry.body}</p>
                    {entry.tags.length > 0 && (
                      <div className="tag-row">
                        {entry.tags.map(t => <span className="tag-chip" key={t}>#{t}</span>)}
                      </div>
                    )}
                    {convertId === entry.id && (
                      <div className="convert-bar">
                        <span>Создать задачу в:</span>
                        <select value={convertSpace} onChange={e => setConvertSpace(e.target.value)}>
                          <option value="solo">Solo (личная)</option>
                          {repos.map(r => (
                            <option key={r.repo_id} value={`team:${r.repo_id}`}>Team: {r.repo_id} (aos/tasks)</option>
                          ))}
                        </select>
                        <button type="button" className="ws-btn primary" disabled={busy} onClick={() => void handleConvert(entry.id, convertSpace)}>
                          Создать
                        </button>
                        <button type="button" className="ws-btn" onClick={() => setConvertId(null)}>Отмена</button>
                      </div>
                    )}
                  </>
                )}
              </article>
            ))}
          </section>
        ))}
      </div>
    </div>
  );
}
