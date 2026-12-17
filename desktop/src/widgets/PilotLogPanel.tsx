import {FormEvent, useMemo, useState} from 'react';
import {
  ArrowUpRight,
  BookOpen,
  Check,
  Edit3,
  Lightbulb,
  MessageSquare,
  Plus,
  Search,
  Sparkles,
  Trash2,
  Wrench,
  X,
} from 'lucide-react';
import {GlassButton, GlassTabs} from '@/components/liquid-glass';
import {
  PilotLogEntry,
  PilotLogKind,
  appendPilotLog,
  createTaskFromLog,
  deletePilotLog,
  searchPilotLog,
  updatePilotLog,
} from '../bridge';

type Props = {
  entries: PilotLogEntry[];
  onRefresh: () => Promise<void>;
  onOpenTask?: (taskId: string) => void;
  onDiscussInChat?: (prompt: string) => void;
  onNotify?: (msg: string) => void;
};

const KIND_META: Record<PilotLogKind, {label: string; icon: typeof Lightbulb}> = {
  idea: {label: 'Idea', icon: Lightbulb},
  problem: {label: 'Issue', icon: Wrench},
  decision: {label: 'Decision', icon: Check},
  note: {label: 'Note', icon: BookOpen},
  summary: {label: 'Summary', icon: Sparkles},
};

const KIND_TABS = [
  {value: 'all', label: 'All'},
  {value: 'idea', label: 'Ideas'},
  {value: 'problem', label: 'Issues'},
  {value: 'decision', label: 'Decisions'},
  {value: 'note', label: 'Notes'},
  {value: 'summary', label: 'Summaries'},
] as const;

function shortTime(ts: string): string {
  const m = ts.match(/T(\d{2}:\d{2})/);
  return m ? m[1] : ts.slice(0, 16);
}

export function PilotLogPanel({entries, onRefresh, onOpenTask, onDiscussInChat, onNotify}: Props) {
  const [kindFilter, setKindFilter] = useState<'all' | PilotLogKind>('all');
  const [scopeFilter, setScopeFilter] = useState('all');
  const [query, setQuery] = useState('');
  const [searchResults, setSearchResults] = useState<PilotLogEntry[] | null>(null);
  const [searching, setSearching] = useState(false);

  const [showNew, setShowNew] = useState(false);
  const [kind, setKind] = useState<PilotLogKind>('idea');
  const [scope, setScope] = useState('personal');
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [tags, setTags] = useState('');
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editKind, setEditKind] = useState<PilotLogKind>('note');
  const [editScope, setEditScope] = useState('');
  const [editTitle, setEditTitle] = useState('');
  const [editBody, setEditBody] = useState('');
  const [editTags, setEditTags] = useState('');

  const scopes = useMemo(() => {
    const s = new Set<string>();
    entries.forEach(e => { if (e.scope) s.add(e.scope); });
    return ['all', ...Array.from(s).sort()];
  }, [entries]);

  const activeList = useMemo(() => {
    const base = searchResults ?? entries;
    return base.filter(e => {
      if (kindFilter !== 'all' && e.kind !== kindFilter) return false;
      if (scopeFilter !== 'all' && e.scope !== scopeFilter) return false;
      return true;
    });
  }, [entries, searchResults, kindFilter, scopeFilter]);

  const grouped = useMemo(() => {
    const map = new Map<string, PilotLogEntry[]>();
    for (const e of activeList) {
      const list = map.get(e.day) ?? [];
      list.push(e);
      map.set(e.day, list);
    }
    return Array.from(map.entries());
  }, [activeList]);

  async function runSearch(nextQuery: string) {
    setQuery(nextQuery);
    const trimmed = nextQuery.trim();
    if (!trimmed) {
      setSearchResults(null);
      return;
    }
    setSearching(true);
    try {
      const res = await searchPilotLog(trimmed, {limit: 80});
      setSearchResults(res);
    } catch {
      setSearchResults(null);
    } finally {
      setSearching(false);
    }
  }

  async function submitNew(e: FormEvent) {
    e.preventDefault();
    if (!title.trim() && !body.trim()) return;
    setSaving(true);
    setErr(null);
    try {
      await appendPilotLog({
        kind,
        scope: scope.trim() || 'personal',
        title: title.trim() || body.trim().slice(0, 72),
        body: body.trim(),
        tags: tags.trim(),
      });
      setTitle('');
      setBody('');
      setTags('');
      setShowNew(false);
      await onRefresh();
      onNotify?.('Saved to Pilot Log');
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setSaving(false);
    }
  }

  function startEdit(entry: PilotLogEntry) {
    setEditingId(entry.id);
    setEditKind(entry.kind);
    setEditScope(entry.scope);
    setEditTitle(entry.title);
    setEditBody(entry.body);
    setEditTags(entry.tags.join(', '));
  }

  async function saveEdit(id: string) {
    setSaving(true);
    setErr(null);
    try {
      await updatePilotLog({
        id,
        kind: editKind,
        scope: editScope.trim() || 'personal',
        title: editTitle.trim(),
        body: editBody.trim(),
        tags: editTags.trim(),
      });
      setEditingId(null);
      await onRefresh();
      onNotify?.('Entry updated');
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setSaving(false);
    }
  }

  async function removeEntry(id: string) {
    setSaving(true);
    try {
      await deletePilotLog(id);
      if (editingId === id) setEditingId(null);
      await onRefresh();
      onNotify?.('Entry removed');
    } finally {
      setSaving(false);
    }
  }

  async function makeTask(entry: PilotLogEntry) {
    setSaving(true);
    setErr(null);
    try {
      const task = await createTaskFromLog(entry.id);
      await onRefresh();
      onNotify?.(`Task created: ${task.title}`);
      onOpenTask?.(task.id);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="ws-panel pilot-log-panel">
      <div className="ws-toolbar">
        <div className="ws-search">
          <Search size={14} />
          <input
            value={query}
            onChange={e => void runSearch(e.target.value)}
            placeholder="Search ideas, issues, decisions…"
          />
          {query && (
            <button type="button" className="icon-mini" onClick={() => void runSearch('')} aria-label="Clear search">
              <X size={13} />
            </button>
          )}
        </div>
        <GlassButton
          size="sm"
          material={showNew ? 'clear' : 'tinted'}
          className={showNew ? '' : 'bg-sky-500/85 text-white'}
          icon={showNew ? <X size={14} /> : <Plus size={14} />}
          iconPosition="start"
          onClick={() => setShowNew(v => !v)}
        >
          {showNew ? 'Cancel' : 'New Entry'}
        </GlassButton>
      </div>

      <div className="ws-filter-bar">
        <GlassTabs
          aria-label="Filter Pilot Log by type"
          size="sm"
          options={KIND_TABS}
          value={kindFilter}
          onValueChange={v => setKindFilter(v as 'all' | PilotLogKind)}
          highlightClassName="bg-slate-700/90"
        />
        {scopes.length > 2 && (
          <select
            className="ws-select"
            value={scopeFilter}
            onChange={e => setScopeFilter(e.target.value)}
            aria-label="Scope filter"
          >
            {scopes.map(s => (
              <option key={s} value={s}>{s === 'all' ? 'All scopes' : s}</option>
            ))}
          </select>
        )}
      </div>

      {err && <div className="ws-error">{err}</div>}

      {showNew && (
        <form className="ws-form-card" onSubmit={submitNew}>
          <div className="ws-form-row">
            <select
              className="ws-select"
              value={kind}
              onChange={e => setKind(e.target.value as PilotLogKind)}
              aria-label="Entry type"
            >
              {(Object.keys(KIND_META) as PilotLogKind[]).map(k => (
                <option key={k} value={k}>{KIND_META[k].label}</option>
              ))}
            </select>
            <input
              className="ws-input"
              value={scope}
              onChange={e => setScope(e.target.value)}
              placeholder="personal / project"
              aria-label="Scope"
            />
            <input
              className="ws-input"
              value={tags}
              onChange={e => setTags(e.target.value)}
              placeholder="tags (comma separated)"
              aria-label="Tags"
            />
          </div>
          <input
            className="ws-input"
            value={title}
            onChange={e => setTitle(e.target.value)}
            placeholder="Short title (idea, issue, or decision)…"
            autoFocus
          />
          <textarea
            className="ws-textarea"
            rows={3}
            value={body}
            onChange={e => setBody(e.target.value)}
            placeholder="Context, findings, hypothesis, or decision…"
          />
          <div className="ws-form-actions">
            <GlassButton
              size="sm"
              material="tinted"
              className="bg-sky-500/90 text-white"
              type="submit"
              disabled={saving || (!title.trim() && !body.trim())}
            >
              Save to Pilot Log
            </GlassButton>
          </div>
        </form>
      )}

      <div className="ws-scroll">
        {searching && <div className="ws-empty">Searching…</div>}
        {!searching && grouped.length === 0 && (
          <div className="ws-empty">
            <BookOpen size={22} />
            <p>Pilot Log is empty</p>
            <span>Capture ideas, decisions, and observations here — or ask Entity in Chat to log them directly.</span>
          </div>
        )}
        {grouped.map(([day, list]) => (
          <section key={day} className="log-day-group">
            <header className="log-day-head">
              <span>{day}</span>
              <span>{list.length}</span>
            </header>
            {list.map(entry => {
              const meta = KIND_META[entry.kind] ?? KIND_META.note;
              const Icon = meta.icon;
              const isEdit = editingId === entry.id;
              return (
                <article key={entry.id} className={`log-card kind-${entry.kind}`}>
                  {isEdit ? (
                    <div className="log-edit">
                      <div className="ws-form-row">
                        <select className="ws-select" value={editKind} onChange={e => setEditKind(e.target.value as PilotLogKind)}>
                          {(Object.keys(KIND_META) as PilotLogKind[]).map(k => (
                            <option key={k} value={k}>{KIND_META[k].label}</option>
                          ))}
                        </select>
                        <input className="ws-input" value={editScope} onChange={e => setEditScope(e.target.value)} placeholder="scope" />
                        <input className="ws-input" value={editTags} onChange={e => setEditTags(e.target.value)} placeholder="tags" />
                      </div>
                      <input className="ws-input" value={editTitle} onChange={e => setEditTitle(e.target.value)} />
                      <textarea className="ws-textarea" rows={3} value={editBody} onChange={e => setEditBody(e.target.value)} />
                      <div className="ws-form-actions">
                        <GlassButton size="sm" material="tinted" className="bg-sky-500/85 text-white" onClick={() => void saveEdit(entry.id)} disabled={saving}>
                          Save
                        </GlassButton>
                        <GlassButton size="sm" material="clear" onClick={() => setEditingId(null)}>
                          Cancel
                        </GlassButton>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="log-card-top">
                        <span className={`log-badge kind-${entry.kind}`}>
                          <Icon size={12} /> {meta.label}
                        </span>
                        <span className="log-meta">{entry.scope}</span>
                        <span className="log-meta">{entry.by === 'entity' ? 'Entity' : 'Pilot'}</span>
                        <span className="log-time">{shortTime(entry.ts)}</span>
                      </div>
                      <h4 className="log-title">{entry.title}</h4>
                      {entry.body && <p className="log-body">{entry.body}</p>}
                      {entry.tags.length > 0 && (
                        <div className="log-tags">
                          {entry.tags.map(t => <span key={t}>#{t}</span>)}
                        </div>
                      )}
                      <div className="log-actions">
                        {entry.task_id ? (
                          <button type="button" className="ws-chip-btn accent" onClick={() => onOpenTask?.(entry.task_id)}>
                            <ArrowUpRight size={12} /> Task {entry.task_id}
                          </button>
                        ) : (
                          <button type="button" className="ws-chip-btn" onClick={() => void makeTask(entry)} disabled={saving}>
                            <Plus size={12} /> Turn into Task
                          </button>
                        )}
                        {onDiscussInChat && (
                          <button
                            type="button"
                            className="ws-chip-btn"
                            onClick={() => onDiscussInChat(`Let's discuss Pilot Log entry "${entry.title}" (${entry.id}): ${entry.body || 'what should we do next?'}`)}
                          >
                            <MessageSquare size={12} /> Discuss
                          </button>
                        )}
                        <button type="button" className="icon-mini" onClick={() => startEdit(entry)} title="Edit" aria-label="Edit entry">
                          <Edit3 size={13} />
                        </button>
                        <button type="button" className="icon-mini danger" onClick={() => void removeEntry(entry.id)} title="Delete" aria-label="Delete entry">
                          <Trash2 size={13} />
                        </button>
                      </div>
                    </>
                  )}
                </article>
              );
            })}
          </section>
        ))}
      </div>
    </div>
  );
}
