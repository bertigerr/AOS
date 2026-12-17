import {FormEvent, useEffect, useMemo, useState} from 'react';
import {
  AlertTriangle,
  Check,
  CheckSquare,
  FolderGit2,
  GitBranch,
  Hand,
  Link2,
  MessageSquare,
  Plus,
  RefreshCw,
  Send,
  Share2,
  Sparkles,
  Square,
  Users,
  X,
} from 'lucide-react';
import {GlassButton, GlassTabs} from '@/components/liquid-glass';
import {
  HandoffDraft,
  RepoLink,
  SubtaskStatus,
  SyncReport,
  TaskPriority,
  TaskStatus,
  WorkspaceTask,
  addSubtask,
  addTaskComment,
  addTaskDecision,
  attachTaskRef,
  claimSubtask,
  connectTeamRepo,
  createWorkspaceTask,
  draftHandoff,
  markTaskSeen,
  postHandoff,
  setSubtaskStatus,
  setWorkspaceTaskStatus,
  shareTaskToRepo,
  syncTeamRepo,
} from '../bridge';

type Props = {
  tasks: WorkspaceTask[];
  repos: RepoLink[];
  focusTaskId?: string | null;
  onRefresh: () => Promise<void>;
  onDiscussInChat?: (prompt: string) => void;
  onNotify?: (msg: string) => void;
};

const STATUS_LABELS: Record<TaskStatus, string> = {
  inbox: 'Inbox',
  todo: 'To Do',
  in_progress: 'In Progress',
  blocked: 'Blocked',
  review: 'Review',
  done: 'Done',
  cancelled: 'Cancelled',
};

const PRIORITIES: TaskPriority[] = ['P0', 'P1', 'P2', 'P3'];

function shortTs(ts: string): string {
  return ts ? ts.replace('T', ' ').slice(0, 16) : '';
}

export function TasksPanel({tasks, repos, focusTaskId, onRefresh, onDiscussInChat, onNotify}: Props) {
  const [spaceFilter, setSpaceFilter] = useState<string>('all');
  const [viewMode, setViewMode] = useState<'all' | 'free'>('all');
  const [showClosed, setShowClosed] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [syncNote, setSyncNote] = useState<SyncReport | null>(null);

  const [showNew, setShowNew] = useState(false);
  const [newTitle, setNewTitle] = useState('');
  const [newDesc, setNewDesc] = useState('');
  const [newSpace, setNewSpace] = useState('solo');
  const [newPrio, setNewPrio] = useState<TaskPriority>('P2');
  const [newDue, setNewDue] = useState('');

  const [showConnect, setShowConnect] = useState(false);
  const [repoPath, setRepoPath] = useState('');
  const [repoIdInput, setRepoIdInput] = useState('');

  const [subTitle, setSubTitle] = useState('');
  const [subOwner, setSubOwner] = useState('');
  const [decisionText, setDecisionText] = useState('');
  const [commentText, setCommentText] = useState('');

  const [showRefForm, setShowRefForm] = useState(false);
  const [refPath, setRefPath] = useState('');
  const [refLines, setRefLines] = useState('');
  const [refNote, setRefNote] = useState('');

  const [handoffDraft, setHandoffDraft] = useState<HandoffDraft | null>(null);
  const [hoSummary, setHoSummary] = useState('');
  const [hoChanged, setHoChanged] = useState('');
  const [hoUnblocked, setHoUnblocked] = useState('');
  const [hoQuestion, setHoQuestion] = useState('');

  useEffect(() => {
    if (focusTaskId) setSelectedId(focusTaskId);
  }, [focusTaskId]);

  const filtered = useMemo(() => {
    return tasks.filter(t => {
      if (!showClosed && (t.status === 'done' || t.status === 'cancelled')) return false;
      if (spaceFilter !== 'all' && t.space !== spaceFilter) return false;
      if (viewMode === 'free') return t.subtasks.some(s => !s.owner && s.status !== 'done' && s.status !== 'cancelled');
      return true;
    });
  }, [tasks, spaceFilter, viewMode, showClosed]);

  const selected = useMemo(
    () => tasks.find(t => t.id === selectedId) ?? filtered[0] ?? null,
    [tasks, filtered, selectedId],
  );

  useEffect(() => {
    if (selected && selected.unread_count > 0) {
      void markTaskSeen(selected.id).then(() => onRefresh()).catch(() => {});
    }
  }, [selected?.id]);

  async function run(fn: () => Promise<void>, okMsg?: string) {
    setBusy(true);
    setErr(null);
    try {
      await fn();
      await onRefresh();
      if (okMsg) onNotify?.(okMsg);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  async function submitNew(e: FormEvent) {
    e.preventDefault();
    if (!newTitle.trim()) return;
    await run(async () => {
      const t = await createWorkspaceTask({
        title: newTitle.trim(),
        description: newDesc.trim(),
        space: newSpace,
        priority: newPrio,
        due: newDue.trim(),
      });
      setSelectedId(t.id);
      setNewTitle('');
      setNewDesc('');
      setNewDue('');
      setShowNew(false);
    }, 'Task created');
  }

  async function submitConnect(e: FormEvent) {
    e.preventDefault();
    if (!repoPath.trim()) return;
    await run(async () => {
      const link = await connectTeamRepo(repoPath.trim(), repoIdInput.trim());
      setRepoPath('');
      setRepoIdInput('');
      setShowConnect(false);
      setSpaceFilter(`repo:${link.repo_id}`);
    }, 'Team repository connected');
  }

  async function doSync(repoId: string) {
    await run(async () => {
      const report = await syncTeamRepo(repoId, true);
      setSyncNote(report);
    }, 'Repository synced');
  }

  async function openHandoff(task: WorkspaceTask) {
    setBusy(true);
    setErr(null);
    try {
      const d = await draftHandoff(task.id);
      setHandoffDraft(d);
      const commits = d.repo.recent_commits?.slice(0, 3).join('; ') ?? '';
      setHoSummary(d.my_subtasks.map(s => `${s.title} (${s.status})`).join(', ') || `Update on ${task.title}`);
      setHoChanged(commits);
      setHoUnblocked('');
      setHoQuestion('');
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  async function submitHandoff(e: FormEvent) {
    e.preventDefault();
    if (!selected || !hoSummary.trim()) return;
    await run(async () => {
      await postHandoff(selected.id, {
        summary: hoSummary.trim(),
        changed: hoChanged.trim(),
        unblocked: hoUnblocked.trim(),
        question: hoQuestion.trim(),
      });
      setHandoffDraft(null);
    }, 'Handoff posted');
  }

  const activeRepoId = spaceFilter.startsWith('repo:') ? spaceFilter.slice(5) : null;
  const spaceOptions = useMemo(() => [
    {value: 'all', label: 'All'},
    {value: 'solo', label: 'Solo'},
    ...repos.map(r => ({value: `repo:${r.repo_id}`, label: r.repo_id})),
  ], [repos]);

  return (
    <div className="ws-panel tasks-panel">
      <div className="ws-toolbar">
        <GlassTabs
          aria-label="Task space"
          size="sm"
          options={spaceOptions}
          value={spaceFilter}
          onValueChange={setSpaceFilter}
          highlightClassName="bg-slate-700/90"
        />
        <div className="ws-toolbar-right">
          {activeRepoId && (
            <GlassButton
              size="sm"
              material="clear"
              icon={<RefreshCw size={13} />}
              iconPosition="start"
              onClick={() => void doSync(activeRepoId)}
              disabled={busy}
            >
              Sync
            </GlassButton>
          )}
          <GlassButton
            size="sm"
            material="clear"
            icon={<FolderGit2 size={13} />}
            iconPosition="start"
            onClick={() => setShowConnect(v => !v)}
          >
            Repo
          </GlassButton>
          <GlassButton
            size="sm"
            material="tinted"
            className="bg-sky-500/85 text-white"
            icon={showNew ? <X size={13} /> : <Plus size={13} />}
            iconPosition="start"
            onClick={() => {
              setNewSpace(activeRepoId ? `repo:${activeRepoId}` : 'solo');
              setShowNew(v => !v);
            }}
          >
            {showNew ? 'Cancel' : 'New Task'}
          </GlassButton>
        </div>
      </div>

      <div className="ws-subbar">
        <div className="ws-pills">
          <button type="button" className={`ws-pill${viewMode === 'all' ? ' active' : ''}`} onClick={() => setViewMode('all')}>
            All ({filtered.length})
          </button>
          <button type="button" className={`ws-pill${viewMode === 'free' ? ' active' : ''}`} onClick={() => setViewMode('free')}>
            Open Slices
          </button>
        </div>
        <label className="ws-check">
          <input type="checkbox" checked={showClosed} onChange={e => setShowClosed(e.target.checked)} />
          Show closed
        </label>
      </div>

      {syncNote && (
        <div className="ws-banner">
          <span>
            <GitBranch size={13} /> <strong>{syncNote.repo_id}</strong> ({syncNote.branch}): {syncNote.message} · tasks: {syncNote.task_count}
            {syncNote.claim_conflicts > 0 ? ` · conflicts: ${syncNote.claim_conflicts}` : ''}
          </span>
          <button type="button" className="icon-mini" onClick={() => setSyncNote(null)} aria-label="Dismiss"><X size={12} /></button>
        </div>
      )}

      {err && <div className="ws-error">{err}</div>}

      {showConnect && (
        <form className="ws-form-card" onSubmit={submitConnect}>
          <div className="ws-form-title">Connect a shared Git repository (isolated <code>aos/tasks</code> branch)</div>
          <div className="ws-form-row">
            <input
              className="ws-input"
              value={repoPath}
              onChange={e => setRepoPath(e.target.value)}
              placeholder="/path/to/git/repo"
              autoFocus
            />
            <input
              className="ws-input"
              value={repoIdInput}
              onChange={e => setRepoIdInput(e.target.value)}
              placeholder="Alias (optional)"
            />
            <GlassButton size="sm" material="tinted" className="bg-sky-500/85 text-white" type="submit" disabled={busy || !repoPath.trim()}>
              Connect
            </GlassButton>
          </div>
          <p className="ws-hint">Task events are stored on an orphan Git branch and never touch your code branches.</p>
        </form>
      )}

      {showNew && (
        <form className="ws-form-card" onSubmit={submitNew}>
          <div className="ws-form-row">
            <select className="ws-select" value={newSpace} onChange={e => setNewSpace(e.target.value)} aria-label="Space">
              <option value="solo">Solo (local)</option>
              {repos.map(r => <option key={r.repo_id} value={`repo:${r.repo_id}`}>Team: {r.repo_id}</option>)}
            </select>
            <select className="ws-select" value={newPrio} onChange={e => setNewPrio(e.target.value as TaskPriority)} aria-label="Priority">
              {PRIORITIES.map(p => <option key={p} value={p}>{p}</option>)}
            </select>
            <input className="ws-input" value={newDue} onChange={e => setNewDue(e.target.value)} placeholder="Due YYYY-MM-DD" />
          </div>
          <input
            className="ws-input"
            value={newTitle}
            onChange={e => setNewTitle(e.target.value)}
            placeholder="Task title…"
            autoFocus
          />
          <textarea
            className="ws-textarea"
            rows={2}
            value={newDesc}
            onChange={e => setNewDesc(e.target.value)}
            placeholder="Goal, context, and acceptance criteria…"
          />
          <div className="ws-form-actions">
            <GlassButton size="sm" material="tinted" className="bg-sky-500/90 text-white" type="submit" disabled={busy || !newTitle.trim()}>
              Create Task
            </GlassButton>
          </div>
        </form>
      )}

      <div className="tasks-split">
        <div className="tasks-list">
          {filtered.length === 0 && (
            <div className="ws-empty">
              <CheckSquare size={20} />
              <p>No tasks here</p>
              <span>Create a Solo task or connect a Team repository to coordinate slices.</span>
            </div>
          )}
          {filtered.map(t => {
            const isSel = selected?.id === t.id;
            const doneSub = t.subtasks.filter(s => s.status === 'done').length;
            const hasConflict = t.subtasks.some(s => s.claim_conflict.length > 1);
            return (
              <button
                key={t.id}
                type="button"
                className={`task-row${isSel ? ' selected' : ''}`}
                onClick={() => setSelectedId(t.id)}
              >
                <div className="task-row-top">
                  <span className={`prio-tag ${t.priority.toLowerCase()}`}>{t.priority}</span>
                  <span className="task-space-tag">{t.space === 'solo' ? 'Solo' : t.space.replace(/^repo:/, '')}</span>
                  {t.unread_count > 0 && <span className="unread-dot">+{t.unread_count}</span>}
                  {hasConflict && <AlertTriangle size={12} className="warn-icon" />}
                </div>
                <div className="task-row-title">{t.title}</div>
                <div className="task-row-meta">
                  <span>{STATUS_LABELS[t.status]}</span>
                  {t.subtasks.length > 0 && <span>Slices {doneSub}/{t.subtasks.length}</span>}
                  {t.due && <span>Due {t.due}</span>}
                </div>
              </button>
            );
          })}
        </div>

        <div className="task-detail">
          {!selected ? (
            <div className="ws-empty">
              <Users size={22} />
              <p>Select a task</p>
              <span>Split work into slices, claim ownership, record decisions, and post clean handoffs.</span>
            </div>
          ) : (
            <div className="task-detail-inner">
              <div className="task-detail-head">
                <div className="task-detail-badges">
                  <span className={`prio-tag ${selected.priority.toLowerCase()}`}>{selected.priority}</span>
                  <span className="task-space-tag">{selected.space === 'solo' ? 'Solo' : selected.space.replace(/^repo:/, 'Repo: ')}</span>
                  <code className="task-id">{selected.id}</code>
                  {selected.participants.length > 0 && (
                    <span className="task-people"><Users size={12} /> {selected.participants.join(', ')}</span>
                  )}
                </div>
                <h3>{selected.title}</h3>
                {selected.description && <p className="task-desc">{selected.description}</p>}

                <div className="task-head-actions">
                  <select
                    className="ws-select"
                    value={selected.status}
                    onChange={e => void run(() => setWorkspaceTaskStatus(selected.id, e.target.value as TaskStatus).then(() => {}), 'Status updated')}
                    disabled={busy}
                    aria-label="Task status"
                  >
                    {(Object.keys(STATUS_LABELS) as TaskStatus[]).map(s => (
                      <option key={s} value={s}>{STATUS_LABELS[s]}</option>
                    ))}
                  </select>
                  {selected.space === 'solo' && repos.length > 0 && (
                    <select
                      className="ws-select"
                      defaultValue=""
                      onChange={e => {
                        const rid = e.target.value;
                        if (rid) void run(() => shareTaskToRepo(selected.id, rid).then(() => {}), `Shared to ${rid}`);
                      }}
                      disabled={busy}
                      aria-label="Share to team repository"
                    >
                      <option value="">Share to repo…</option>
                      {repos.map(r => <option key={r.repo_id} value={r.repo_id}>{r.repo_id}</option>)}
                    </select>
                  )}
                  {selected.space.startsWith('repo:') && (
                    <GlassButton size="sm" material="clear" icon={<Share2 size={13} />} iconPosition="start" onClick={() => void openHandoff(selected)} disabled={busy}>
                      Handoff
                    </GlassButton>
                  )}
                  {onDiscussInChat && (
                    <GlassButton
                      size="sm"
                      material="clear"
                      icon={<Sparkles size={13} />}
                      iconPosition="start"
                      onClick={() => onDiscussInChat(`Let's review task "${selected.title}" (${selected.id}): propose the next concrete step and how to split open slices.`)}
                    >
                      Ask Entity
                    </GlassButton>
                  )}
                </div>
              </div>

              {handoffDraft && (
                <form className="ws-form-card handoff-box" onSubmit={submitHandoff}>
                  <div className="ws-form-title">
                    <span>Handoff update · {handoffDraft.repo.code_branch || selected.space}</span>
                    <button type="button" className="icon-mini" onClick={() => setHandoffDraft(null)} aria-label="Close"><X size={13} /></button>
                  </div>
                  <input className="ws-input" value={hoSummary} onChange={e => setHoSummary(e.target.value)} placeholder="What was completed" />
                  <input className="ws-input" value={hoChanged} onChange={e => setHoChanged(e.target.value)} placeholder="Commits / files changed" />
                  <input className="ws-input" value={hoUnblocked} onChange={e => setHoUnblocked(e.target.value)} placeholder="What is now unblocked" />
                  <input className="ws-input" value={hoQuestion} onChange={e => setHoQuestion(e.target.value)} placeholder="Open question for teammates" />
                  <div className="ws-form-actions">
                    <GlassButton size="sm" material="tinted" className="bg-sky-500/85 text-white" type="submit" icon={<Send size={13} />} iconPosition="start" disabled={busy || !hoSummary.trim()}>
                      Post Handoff
                    </GlassButton>
                  </div>
                </form>
              )}

              <section className="task-section">
                <header>
                  <span>Work Slices ({selected.subtasks.filter(s => s.status === 'done').length}/{selected.subtasks.length})</span>
                </header>
                <div className="subtasks-list">
                  {selected.subtasks.map(sub => {
                    const isDone = sub.status === 'done';
                    return (
                      <div key={sub.id} className={`subtask-row${isDone ? ' done' : ''}${sub.claim_conflict.length > 1 ? ' conflict' : ''}`}>
                        <button
                          type="button"
                          className="sub-check"
                          onClick={() => void run(() => setSubtaskStatus(selected.id, sub.id, (isDone ? 'todo' : 'done') as SubtaskStatus).then(() => {}))}
                          aria-label={isDone ? 'Reopen slice' : 'Complete slice'}
                        >
                          {isDone ? <CheckSquare size={15} /> : <Square size={15} />}
                        </button>
                        <div className="sub-main">
                          <span className="sub-title">{sub.title}</span>
                          {sub.claim_conflict.length > 1 && (
                            <span className="conflict-pill">
                              <AlertTriangle size={11} /> Claim conflict: {sub.claim_conflict.join(' vs ')}
                            </span>
                          )}
                        </div>
                        <span className={`owner-chip${sub.owner ? '' : ' free'}`}>
                          {sub.owner || 'Unclaimed'}
                        </span>
                        <button
                          type="button"
                          className="ws-chip-btn"
                          onClick={() => void run(() => claimSubtask(selected.id, sub.id).then(() => {}), 'Slice claimed')}
                          title="Claim this slice"
                        >
                          <Hand size={11} /> Claim
                        </button>
                        <button
                          type="button"
                          className="ws-chip-btn"
                          onClick={() => {
                            const who = window.prompt('Assign slice to (handle or name):', sub.owner || '');
                            if (who !== null && who.trim()) {
                              void run(() => claimSubtask(selected.id, sub.id, who.trim()).then(() => {}), `Assigned to ${who.trim()}`);
                            }
                          }}
                        >
                          Assign
                        </button>
                      </div>
                    );
                  })}
                </div>
                <form
                  className="inline-add"
                  onSubmit={e => {
                    e.preventDefault();
                    if (!subTitle.trim()) return;
                    void run(async () => {
                      await addSubtask(selected.id, subTitle.trim(), subOwner.trim());
                      setSubTitle('');
                      setSubOwner('');
                    }, 'Slice added');
                  }}
                >
                  <input className="ws-input" value={subTitle} onChange={e => setSubTitle(e.target.value)} placeholder="Add a work slice…" />
                  <input className="ws-input narrow" value={subOwner} onChange={e => setSubOwner(e.target.value)} placeholder="Owner (optional)" />
                  <GlassButton size="sm" material="clear" type="submit" icon={<Plus size={13} />} disabled={busy || !subTitle.trim()} aria-label="Add slice" />
                </form>
              </section>

              <section className="task-section">
                <header>
                  <span>Decisions & Code Refs</span>
                  <button type="button" className="ws-chip-btn" onClick={() => setShowRefForm(v => !v)}>
                    <Link2 size={11} /> Add Code Ref
                  </button>
                </header>
                {showRefForm && (
                  <form
                    className="ws-form-card"
                    onSubmit={e => {
                      e.preventDefault();
                      if (!refPath.trim()) return;
                      void run(async () => {
                        await attachTaskRef(selected.id, {path: refPath.trim(), lines: refLines.trim(), note: refNote.trim()});
                        setRefPath('');
                        setRefLines('');
                        setRefNote('');
                        setShowRefForm(false);
                      }, 'Code reference attached');
                    }}
                  >
                    <div className="ws-form-row">
                      <input className="ws-input" value={refPath} onChange={e => setRefPath(e.target.value)} placeholder="src/module/file.py" />
                      <input className="ws-input narrow" value={refLines} onChange={e => setRefLines(e.target.value)} placeholder="42-88" />
                    </div>
                    <input className="ws-input" value={refNote} onChange={e => setRefNote(e.target.value)} placeholder="Why this code matters…" />
                    <div className="ws-form-actions">
                      <GlassButton size="sm" material="tinted" className="bg-sky-500/85 text-white" type="submit" disabled={busy || !refPath.trim()}>
                        Attach
                      </GlassButton>
                    </div>
                  </form>
                )}
                {selected.refs.map(r => (
                  <div key={r.id} className="mini-item ref">
                    <Link2 size={12} /> <code>{r.path}{r.lines ? `:${r.lines}` : ''}</code>
                    {r.commit && <span className="log-meta">@{r.commit.slice(0, 7)}</span>}
                    {r.note && <span>— {r.note}</span>}
                  </div>
                ))}
                {selected.decisions.map(d => (
                  <div key={d.id} className="mini-item decision">
                    <Check size={12} /> <strong>{d.actor}:</strong> {d.text}
                    <span className="log-time">{shortTs(d.ts)}</span>
                  </div>
                ))}
                <form
                  className="inline-add"
                  onSubmit={e => {
                    e.preventDefault();
                    if (!decisionText.trim()) return;
                    void run(async () => {
                      await addTaskDecision(selected.id, decisionText.trim());
                      setDecisionText('');
                    }, 'Decision recorded');
                  }}
                >
                  <input className="ws-input" value={decisionText} onChange={e => setDecisionText(e.target.value)} placeholder="Record a decision…" />
                  <GlassButton size="sm" material="clear" type="submit" icon={<Check size={13} />} disabled={busy || !decisionText.trim()} aria-label="Save decision" />
                </form>
              </section>

              {selected.handoffs.length > 0 && (
                <section className="task-section">
                  <header><span>Handoffs ({selected.handoffs.length})</span></header>
                  {selected.handoffs.slice().reverse().map(h => (
                    <div key={h.id} className="handoff-card">
                      <div className="log-card-top">
                        <strong>{h.actor}</strong>
                        <span className="log-time">{shortTs(h.ts)}</span>
                      </div>
                      <p>{h.summary}</p>
                      {h.changed && <div className="ho-line"><span>Changed:</span> {h.changed}</div>}
                      {h.unblocked && <div className="ho-line"><span>Unblocked:</span> {h.unblocked}</div>}
                      {h.question && <div className="ho-line"><span>Question:</span> {h.question}</div>}
                    </div>
                  ))}
                </section>
              )}

              <section className="task-section">
                <header><span>Comments ({selected.comments.length})</span></header>
                {selected.comments.map(c => (
                  <div key={c.id} className="mini-item">
                    <MessageSquare size={12} /> <strong>{c.actor}:</strong> {c.body}
                    <span className="log-time">{shortTs(c.ts)}</span>
                  </div>
                ))}
                <form
                  className="inline-add"
                  onSubmit={e => {
                    e.preventDefault();
                    if (!commentText.trim()) return;
                    void run(async () => {
                      await addTaskComment(selected.id, commentText.trim());
                      setCommentText('');
                    });
                  }}
                >
                  <input className="ws-input" value={commentText} onChange={e => setCommentText(e.target.value)} placeholder="Add a comment…" />
                  <GlassButton size="sm" material="clear" type="submit" icon={<Send size={13} />} disabled={busy || !commentText.trim()} aria-label="Post comment" />
                </form>
              </section>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
