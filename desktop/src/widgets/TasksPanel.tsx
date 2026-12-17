import {FormEvent, useEffect, useMemo, useState} from 'react';
import {
  AlertTriangle, Check, CheckSquare, FolderGit2, GitBranch, MessageSquare, Plus, RefreshCw,
  Send, Share2, Sparkles, Users,
} from 'lucide-react';
import {
  RepoLink, SubtaskStatus, TaskPriority, TaskStatus, WorkspaceTask,
  addSubtask, addTaskComment, addTaskDecision, attachTaskRef, claimSubtask, connectTeamRepo,
  createWorkspaceTask, draftHandoff, markTaskSeen, postHandoff, setSubtaskStatus,
  setWorkspaceTaskStatus, shareTaskToRepo, syncTeamRepo,
} from '../bridge';

const STATUS_LABELS: Record<TaskStatus, string> = {
  inbox: 'Inbox',
  todo: 'To Do',
  in_progress: 'In Progress',
  blocked: 'Blocked',
  review: 'Review',
  done: 'Done',
  cancelled: 'Cancelled',
};

const SUB_NEXT: Record<SubtaskStatus, SubtaskStatus> = {
  todo: 'in_progress',
  in_progress: 'done',
  blocked: 'in_progress',
  review: 'done',
  done: 'todo',
  cancelled: 'todo',
};

function shortTime(ts: string): string {
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString('en-GB', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
}

type Props = {
  tasks: WorkspaceTask[];
  repos: RepoLink[];
  selectedTaskId: string | null;
  onSelectTask: (id: string | null) => void;
  onRefresh: () => Promise<void>;
  onSendToChat: (prompt: string) => void;
};

export function TasksPanel({tasks, repos, selectedTaskId, onSelectTask, onRefresh, onSendToChat}: Props) {
  const [spaceFilter, setSpaceFilter] = useState<string>('all');
  const [sliceFilter, setSliceFilter] = useState<'all' | 'unassigned'>('all');
  const [showClosed, setShowClosed] = useState(false);
  const [showNewTask, setShowNewTask] = useState(false);
  const [showConnectRepo, setShowConnectRepo] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [err, setErr] = useState('');

  // New task draft
  const [newTitle, setNewTitle] = useState('');
  const [newDesc, setNewDesc] = useState('');
  const [newSpace, setNewSpace] = useState('solo');
  const [newPrio, setNewPrio] = useState<TaskPriority>('P2');
  const [newSlices, setNewSlices] = useState('');

  // Connect repo draft
  const [repoPath, setRepoPath] = useState('');
  const [repoIdInput, setRepoIdInput] = useState('');

  // Active task controls
  const [sliceTitle, setSliceTitle] = useState('');
  const [sliceOwner, setSliceOwner] = useState('');
  const [reassignFor, setReassignFor] = useState<string | null>(null);
  const [reassignOwner, setReassignOwner] = useState('');
  const [decisionText, setDecisionText] = useState('');
  const [refBranch, setRefBranch] = useState('');
  const [refPath, setRefPath] = useState('');
  const [refNote, setRefNote] = useState('');
  const [showRefForm, setShowRefForm] = useState(false);

  // Handoff composer
  const [showHandoff, setShowHandoff] = useState(false);
  const [hoSummary, setHoSummary] = useState('');
  const [hoChanged, setHoChanged] = useState('');
  const [hoUnblocked, setHoUnblocked] = useState('');
  const [hoQuestion, setHoQuestion] = useState('');
  const [commentBody, setCommentBody] = useState('');

  // Share solo task to repo
  const [shareTarget, setShareTarget] = useState('');

  const visibleTasks = useMemo(() => {
    return tasks.filter(t => {
      if (!showClosed && (t.status === 'done' || t.status === 'cancelled')) return false;
      if (spaceFilter !== 'all' && t.space !== spaceFilter) return false;
      if (sliceFilter === 'unassigned' && !t.subtasks.some(s => !s.owner)) return false;
      return true;
    });
  }, [tasks, spaceFilter, sliceFilter, showClosed]);

  const activeTask = useMemo(() => {
    if (selectedTaskId) {
      const exact = tasks.find(t => t.id === selectedTaskId);
      if (exact) return exact;
    }
    return visibleTasks[0] ?? null;
  }, [tasks, visibleTasks, selectedTaskId]);

  useEffect(() => {
    if (activeTask && activeTask.unread_count > 0) {
      void markTaskSeen(activeTask.id).then(() => onRefresh()).catch(() => {});
    }
  }, [activeTask?.id, activeTask?.unread_count]); // eslint-disable-line react-hooks/exhaustive-deps

  const activeRepoId = spaceFilter.startsWith('team:') ? spaceFilter.slice(5) : (repos[0]?.repo_id ?? '');

  async function runAction(fn: () => Promise<void>, okMsg?: string) {
    setBusy(true);
    setErr('');
    try {
      await fn();
      if (okMsg) setNotice(okMsg);
      await onRefresh();
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateTask(e: FormEvent) {
    e.preventDefault();
    if (!newTitle.trim()) return;
    const subtasks = newSlices
      .split('\n')
      .map(line => line.trim())
      .filter(Boolean)
      .map(line => {
        const parts = line.split('@');
        if (parts.length === 2 && parts[0].trim() && parts[1].trim()) {
          return {title: parts[0].trim(), owner: parts[1].trim()};
        }
        return {title: line, owner: ''};
      });
    await runAction(async () => {
      const created = await createWorkspaceTask({
        title: newTitle.trim(),
        description: newDesc.trim(),
        space: newSpace,
        priority: newPrio,
        subtasks,
      });
      setNewTitle('');
      setNewDesc('');
      setNewSlices('');
      setShowNewTask(false);
      onSelectTask(created.id);
    }, 'Task created.');
  }

  async function handleConnectRepo(e: FormEvent) {
    e.preventDefault();
    if (!repoPath.trim()) return;
    await runAction(async () => {
      const link = await connectTeamRepo(repoPath.trim(), repoIdInput.trim());
      setRepoPath('');
      setRepoIdInput('');
      setShowConnectRepo(false);
      setSpaceFilter(`team:${link.repo_id}`);
      setNewSpace(`team:${link.repo_id}`);
    }, 'Shared repo connected (aos/tasks branch; code branches untouched).');
  }

  async function handleSync(repoId: string) {
    await runAction(async () => {
      const rep = await syncTeamRepo(repoId, true);
      const conflictNote = rep.claim_conflicts ? ` · ⚠ claim conflicts: ${rep.claim_conflicts}` : '';
      setNotice(`Synced ${rep.repo_id} (${rep.branch}): ${rep.message} · tasks: ${rep.task_count}${conflictNote}`);
    });
  }

  async function handleDraftHandoff(task: WorkspaceTask, sendToEntity: boolean) {
    setBusy(true);
    setErr('');
    try {
      const d = await draftHandoff(task.id);
      const doneMine = d.my_subtasks.filter(s => s.status === 'done').map(s => `- ${s.title}`).join('\n');
      const openMine = d.my_subtasks.filter(s => s.status !== 'done').map(s => `- [${s.status}] ${s.title}`).join('\n');
      const commits = (d.repo.recent_commits ?? []).slice(0, 3).join('; ');
      const logs = d.linked_pilot_log.map(l => `- [${l.kind}] ${l.title}: ${l.body}`).join('\n');
      if (sendToEntity) {
        onSendToChat(
          `Help me draft a concise, clean Handoff for a teammate on task "${task.title}" (${task.id}).\n` +
          `My completed slices:\n${doneMine || '(none)'}\n` +
          `My open slices:\n${openMine || '(none)'}\n` +
          `Branch/commits: ${d.repo.code_branch || '—'} ${commits ? `(${commits})` : ''}\n` +
          `Linked PILOT LOG entries:\n${logs || '(none)'}\n\n` +
          `Structure it as: 1) What is done, 2) Interface/integration changes, 3) What is unblocked, 4) Open questions (no secrets or private paths).`
        );
      } else {
        setHoSummary(doneMine ? `Completed slices:\n${doneMine}` : `Update on ${task.title}`);
        setHoChanged(commits ? `Branch ${d.repo.code_branch || ''}: ${commits}` : '');
        setHoUnblocked('');
        setHoQuestion('');
        setShowHandoff(true);
      }
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setBusy(false);
    }
  }

  async function handlePostHandoff(e: FormEvent) {
    e.preventDefault();
    if (!activeTask || !hoSummary.trim()) return;
    await runAction(async () => {
      await postHandoff(activeTask.id, {
        summary: hoSummary.trim(),
        changed: hoChanged.trim(),
        unblocked: hoUnblocked.trim(),
        question: hoQuestion.trim(),
      });
      setHoSummary('');
      setHoChanged('');
      setHoUnblocked('');
      setHoQuestion('');
      setShowHandoff(false);
    }, 'Handoff posted to task.');
  }

  return (
    <div className="ws-panel tasks-panel">
      <div className="ws-toolbar">
        <div className="ws-chips" role="tablist" aria-label="Task spaces">
          <button type="button" className={spaceFilter === 'all' ? 'active' : ''} onClick={() => setSpaceFilter('all')}>
            All
          </button>
          <button type="button" className={spaceFilter === 'solo' ? 'active' : ''} onClick={() => { setSpaceFilter('solo'); setNewSpace('solo'); }}>
            Solo
          </button>
          {repos.map(r => {
            const sp = `team:${r.repo_id}`;
            const unread = tasks.filter(t => t.space === sp).reduce((acc, t) => acc + t.unread_count, 0);
            return (
              <button
                type="button"
                key={r.repo_id}
                className={spaceFilter === sp ? 'active' : ''}
                onClick={() => { setSpaceFilter(sp); setNewSpace(sp); }}
              >
                <Users size={12}/> {r.repo_id}
                {unread > 0 && <em className="unread-dot">{unread}</em>}
              </button>
            );
          })}
        </div>
        <div className="ws-toolbar-right">
          {activeRepoId && (
            <button type="button" className="ws-btn" disabled={busy} onClick={() => void handleSync(activeRepoId)}>
              <RefreshCw size={13}/> Sync {activeRepoId}
            </button>
          )}
          <button type="button" className="ws-btn" onClick={() => setShowConnectRepo(v => !v)}>
            <FolderGit2 size={13}/> Repo
          </button>
          <button type="button" className="ws-btn primary" onClick={() => setShowNewTask(v => !v)}>
            <Plus size={14}/> Task
          </button>
        </div>
      </div>

      {err && <div className="ws-banner error" role="alert">{err}</div>}
      {notice && !err && <div className="ws-banner ok" role="status">{notice}</div>}

      {showConnectRepo && (
        <form className="ws-form-card" onSubmit={e => void handleConnectRepo(e)}>
          <div className="ws-form-title"><GitBranch size={13}/> Connect a shared team Git repo (<code>aos/tasks</code> branch)</div>
          <div className="ws-form-row">
            <input
              aria-label="Path to local Git repository"
              placeholder="/path/to/shared-repo"
              value={repoPath}
              onChange={e => setRepoPath(e.target.value)}
              required
            />
            <input
              aria-label="Short project ID (optional)"
              placeholder="Project ID (e.g. aos)"
              value={repoIdInput}
              onChange={e => setRepoIdInput(e.target.value)}
            />
          </div>
          <small>Creates an isolated worktree on the orphan <code>aos/tasks</code> branch; your code branches are never touched.</small>
          <div className="ws-form-actions">
            <button type="button" className="ws-btn" onClick={() => setShowConnectRepo(false)}>Cancel</button>
            <button type="submit" className="ws-btn primary" disabled={busy || !repoPath.trim()}>Connect</button>
          </div>
        </form>
      )}

      {showNewTask && (
        <form className="ws-form-card" onSubmit={e => void handleCreateTask(e)}>
          <div className="ws-form-row">
            <select aria-label="Task space" value={newSpace} onChange={e => setNewSpace(e.target.value)}>
              <option value="solo">Solo (personal)</option>
              {repos.map(r => <option key={r.repo_id} value={`team:${r.repo_id}`}>Team: {r.repo_id}</option>)}
            </select>
            <select aria-label="Priority" value={newPrio} onChange={e => setNewPrio(e.target.value as TaskPriority)}>
              {(['P0', 'P1', 'P2', 'P3'] as TaskPriority[]).map(p => <option key={p} value={p}>{p}</option>)}
            </select>
            <input
              aria-label="Task title"
              placeholder="Goal / task title…"
              value={newTitle}
              onChange={e => setNewTitle(e.target.value)}
              required
            />
          </div>
          <textarea
            aria-label="Task description"
            placeholder="Context and acceptance criteria (optional)…"
            value={newDesc}
            onChange={e => setNewDesc(e.target.value)}
            rows={2}
          />
          <textarea
            aria-label="Work slices (subtasks)"
            placeholder={"Split into slices right away (one per line, optional @owner):\nBackend API @alice\nScreen layout @bob\nBuild verification"}
            value={newSlices}
            onChange={e => setNewSlices(e.target.value)}
            rows={3}
          />
          <div className="ws-form-actions">
            <button type="button" className="ws-btn" onClick={() => setShowNewTask(false)}>Cancel</button>
            <button type="submit" className="ws-btn primary" disabled={busy || !newTitle.trim()}>Create task</button>
          </div>
        </form>
      )}

      <div className="tasks-split">
        <div className="tasks-rail">
          <div className="tasks-rail-filters">
            <button type="button" className={sliceFilter === 'all' ? 'active' : ''} onClick={() => setSliceFilter('all')}>
              All ({visibleTasks.length})
            </button>
            <button type="button" className={sliceFilter === 'unassigned' ? 'active' : ''} onClick={() => setSliceFilter('unassigned')}>
              Unassigned slices
            </button>
            <label className="closed-toggle">
              <input type="checkbox" checked={showClosed} onChange={e => setShowClosed(e.target.checked)}/>
              <span>Closed</span>
            </label>
          </div>

          <div className="tasks-rail-list">
            {!visibleTasks.length && (
              <div className="ws-empty compact">
                <CheckSquare size={22}/>
                <strong>No tasks</strong>
                <small>Create a personal (Solo) task or a shared team task in a connected repo.</small>
              </div>
            )}
            {visibleTasks.map(t => {
              const doneSub = t.subtasks.filter(s => s.status === 'done').length;
              const hasConflict = t.subtasks.some(s => s.claim_conflict.length > 0);
              return (
                <button
                  type="button"
                  key={t.id}
                  className={`task-row-card ${activeTask?.id === t.id ? 'selected' : ''} status-${t.status}`}
                  onClick={() => onSelectTask(t.id)}
                >
                  <div className="task-row-top">
                    <span className={`prio-tag ${t.priority.toLowerCase()}`}>{t.priority}</span>
                    <span className={`space-tag ${t.space.startsWith('team:') ? 'team' : 'solo'}`}>
                      {t.space === 'solo' ? 'SOLO' : t.space.replace('team:', 'TEAM:')}
                    </span>
                    {hasConflict && <span className="conflict-tag"><AlertTriangle size={11}/> CONFLICT</span>}
                    {t.unread_count > 0 && <span className="unread-dot">+{t.unread_count}</span>}
                  </div>
                  <strong>{t.title}</strong>
                  <div className="task-row-meta">
                    <span>{STATUS_LABELS[t.status]}</span>
                    {t.subtasks.length > 0 && <span>Slices {doneSub}/{t.subtasks.length}</span>}
                    {t.participants.length > 1 && <span><Users size={11}/> {t.participants.join(', ')}</span>}
                  </div>
                </button>
              );
            })}
          </div>
        </div>

        <div className="task-workbench">
          {!activeTask ? (
            <div className="ws-empty">
              <Users size={26}/>
              <strong>Select a task or create a new one</strong>
              <small>In team mode, split shared tasks into slices and sync cleanly through the <code>aos/tasks</code> branch.</small>
            </div>
          ) : (
            <>
              <div className="workbench-head">
                <div>
                  <div className="workbench-kicker">
                    <span className={`prio-tag ${activeTask.priority.toLowerCase()}`}>{activeTask.priority}</span>
                    <span className={`space-tag ${activeTask.space.startsWith('team:') ? 'team' : 'solo'}`}>
                      {activeTask.space === 'solo' ? 'SOLO' : activeTask.space.toUpperCase()}
                    </span>
                    <code>{activeTask.id}</code>
                    {activeTask.participants.length > 0 && (
                      <span className="part-list"><Users size={11}/> {activeTask.participants.join(' · ')}</span>
                    )}
                  </div>
                  <h3>{activeTask.title}</h3>
                  {activeTask.description && <p className="workbench-desc">{activeTask.description}</p>}
                </div>
                <div className="workbench-controls">
                  <select
                    aria-label="Task status"
                    value={activeTask.status}
                    onChange={e => void runAction(() => setWorkspaceTaskStatus(activeTask.id, e.target.value as TaskStatus).then(() => {}))}
                  >
                    {(Object.keys(STATUS_LABELS) as TaskStatus[]).map(st => (
                      <option key={st} value={st}>{STATUS_LABELS[st]}</option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="ws-btn"
                    title="Ask Entity to split or discuss this task"
                    onClick={() => onSendToChat(
                      `Let’s work on task "${activeTask.title}" (${activeTask.id}, ${activeTask.space}).\n` +
                      (activeTask.description ? `Description: ${activeTask.description}\n` : '') +
                      (activeTask.subtasks.length
                        ? `Current slices:\n${activeTask.subtasks.map(s => `- [${s.status}] ${s.title} (${s.owner || 'unassigned'})`).join('\n')}\n`
                        : 'No slices yet.\n') +
                      `\nHelp me define the next steps or split this work into independent slices.`
                    )}
                  >
                    <Sparkles size={13}/> With Entity
                  </button>
                </div>
              </div>

              {activeTask.space === 'solo' && repos.length > 0 && (
                <div className="share-strip">
                  <Share2 size={13}/>
                  <span>Share with teammates in repo:</span>
                  <select value={shareTarget || repos[0].repo_id} onChange={e => setShareTarget(e.target.value)}>
                    {repos.map(r => <option key={r.repo_id} value={r.repo_id}>{r.repo_id} ({r.branch})</option>)}
                  </select>
                  <button
                    type="button"
                    className="ws-btn primary"
                    disabled={busy}
                    onClick={() => void runAction(async () => {
                      const target = shareTarget || repos[0].repo_id;
                      await shareTaskToRepo(activeTask.id, target);
                    }, 'Task moved to shared repo (scrubbed for secrets).')}
                  >
                    Share to repo
                  </button>
                </div>
              )}

              {/* Subtask slices */}
              <section className="wb-section">
                <div className="wb-sec-head">
                  <h4>WORK SLICES ({activeTask.subtasks.filter(s => s.status === 'done').length}/{activeTask.subtasks.length})</h4>
                </div>
                <div className="slice-list">
                  {activeTask.subtasks.map(st => (
                    <div className={`slice-row status-${st.status} ${st.claim_conflict.length ? 'conflict' : ''}`} key={st.id}>
                      <button
                        type="button"
                        className={`slice-check ${st.status}`}
                        title={`Status: ${st.status} (click to cycle)`}
                        onClick={() => void runAction(() => setSubtaskStatus(activeTask.id, st.id, SUB_NEXT[st.status]).then(() => {}))}
                      >
                        {st.status === 'done' ? <Check size={12}/> : st.status === 'in_progress' ? '▶' : ''}
                      </button>
                      <div className="slice-body">
                        <div className="slice-title">
                          <span>{st.title}</span>
                          {st.blocked_by.length > 0 && <small className="dep-tag">blocked by: {st.blocked_by.join(', ')}</small>}
                        </div>
                        {st.claim_conflict.length > 0 && (
                          <div className="slice-conflict">
                            <AlertTriangle size={12}/> Concurrent claim: {st.claim_conflict.join(' and ')} — choose one owner.
                          </div>
                        )}
                      </div>
                      <div className="slice-owner-box">
                        <span className={`owner-pill ${st.owner ? 'owned' : 'free'}`}>
                          {st.owner || 'UNASSIGNED'}
                        </span>
                        <button
                          type="button"
                          className="mini-action"
                          onClick={() => void runAction(() => claimSubtask(activeTask.id, st.id).then(() => {}))}
                        >
                          Claim
                        </button>
                        <button
                          type="button"
                          className="mini-action"
                          onClick={() => { setReassignFor(reassignFor === st.id ? null : st.id); setReassignOwner(st.owner); }}
                        >
                          Assign
                        </button>
                      </div>
                      {reassignFor === st.id && (
                        <form
                          className="reassign-inline"
                          onSubmit={e => {
                            e.preventDefault();
                            void runAction(async () => {
                              await claimSubtask(activeTask.id, st.id, reassignOwner.trim());
                              setReassignFor(null);
                            });
                          }}
                        >
                          <input
                            placeholder="teammate name (blank = unassign)"
                            value={reassignOwner}
                            onChange={e => setReassignOwner(e.target.value)}
                          />
                          <button type="submit" className="ws-btn primary">OK</button>
                        </form>
                      )}
                    </div>
                  ))}
                  {!activeTask.subtasks.length && <small className="wb-muted">No slices yet — add one below or ask Entity to split this task.</small>}
                </div>

                <form
                  className="inline-add-row"
                  onSubmit={e => {
                    e.preventDefault();
                    if (!sliceTitle.trim()) return;
                    void runAction(async () => {
                      await addSubtask(activeTask.id, sliceTitle.trim(), sliceOwner.trim());
                      setSliceTitle('');
                      setSliceOwner('');
                    });
                  }}
                >
                  <input
                    aria-label="New work slice"
                    placeholder="Add a work slice…"
                    value={sliceTitle}
                    onChange={e => setSliceTitle(e.target.value)}
                  />
                  <input
                    className="owner-input"
                    aria-label="Slice owner"
                    placeholder="owner (blank = open)"
                    value={sliceOwner}
                    onChange={e => setSliceOwner(e.target.value)}
                  />
                  <button type="submit" className="ws-btn primary" disabled={busy || !sliceTitle.trim()}><Plus size={13}/></button>
                </form>
              </section>

              {/* Decisions & Code Refs */}
              <section className="wb-section">
                <div className="wb-sec-head">
                  <h4>DECISIONS &amp; CODE REFS</h4>
                  <button type="button" className="mini-action" onClick={() => setShowRefForm(v => !v)}>
                    <GitBranch size={12}/> + Code ref
                  </button>
                </div>
                {activeTask.decisions.map(d => (
                  <div className="wb-note-line decision" key={d.id}>
                    <b>{d.actor}</b><span>{d.text}</span><time>{shortTime(d.ts)}</time>
                  </div>
                ))}
                {activeTask.refs.map(r => (
                  <div className="wb-note-line coderef" key={r.id}>
                    <GitBranch size={12}/>
                    <code>{[r.branch, r.path ? `${r.path}${r.lines ? `:${r.lines}` : ''}` : '', r.commit].filter(Boolean).join(' · ')}</code>
                    {r.note && <span>{r.note}</span>}
                  </div>
                ))}
                {showRefForm && (
                  <form
                    className="ws-form-card inline"
                    onSubmit={e => {
                      e.preventDefault();
                      void runAction(async () => {
                        await attachTaskRef(activeTask.id, {branch: refBranch, path: refPath, note: refNote});
                        setRefBranch(''); setRefPath(''); setRefNote(''); setShowRefForm(false);
                      });
                    }}
                  >
                    <div className="ws-form-row">
                      <input placeholder="branch (feature/...)" value={refBranch} onChange={e => setRefBranch(e.target.value)}/>
                      <input placeholder="relative file path" value={refPath} onChange={e => setRefPath(e.target.value)}/>
                      <input placeholder="note" value={refNote} onChange={e => setRefNote(e.target.value)}/>
                    </div>
                    <div className="ws-form-actions">
                      <button type="button" className="ws-btn" onClick={() => setShowRefForm(false)}>Cancel</button>
                      <button type="submit" className="ws-btn primary" disabled={busy}>Attach</button>
                    </div>
                  </form>
                )}
                <form
                  className="inline-add-row"
                  onSubmit={e => {
                    e.preventDefault();
                    if (!decisionText.trim()) return;
                    void runAction(async () => {
                      await addTaskDecision(activeTask.id, decisionText.trim());
                      setDecisionText('');
                    });
                  }}
                >
                  <input
                    aria-label="Record decision"
                    placeholder="Record a shared decision for this task…"
                    value={decisionText}
                    onChange={e => setDecisionText(e.target.value)}
                  />
                  <button type="submit" className="ws-btn" disabled={busy || !decisionText.trim()}>Record</button>
                </form>
              </section>

              {/* Handoffs & Team Comments */}
              <section className="wb-section">
                <div className="wb-sec-head">
                  <h4>HANDOFFS &amp; COMMENTS</h4>
                  <div className="wb-sec-actions">
                    <button type="button" className="mini-action accent" disabled={busy} onClick={() => void handleDraftHandoff(activeTask, true)}>
                      <Sparkles size={12}/> Draft with Entity
                    </button>
                    <button type="button" className="mini-action" disabled={busy} onClick={() => void handleDraftHandoff(activeTask, false)}>
                      <Send size={12}/> Post Handoff
                    </button>
                  </div>
                </div>

                {showHandoff && (
                  <form className="ws-form-card inline" onSubmit={e => void handlePostHandoff(e)}>
                    <textarea placeholder="Summary for your teammate…" value={hoSummary} onChange={e => setHoSummary(e.target.value)} rows={2} required/>
                    <div className="ws-form-row">
                      <input placeholder="Interface / integration changes" value={hoChanged} onChange={e => setHoChanged(e.target.value)}/>
                      <input placeholder="What is now unblocked" value={hoUnblocked} onChange={e => setHoUnblocked(e.target.value)}/>
                    </div>
                    <input placeholder="Open question for teammate (optional)" value={hoQuestion} onChange={e => setHoQuestion(e.target.value)}/>
                    <div className="ws-form-actions">
                      <button type="button" className="ws-btn" onClick={() => setShowHandoff(false)}>Cancel</button>
                      <button type="submit" className="ws-btn primary" disabled={busy || !hoSummary.trim()}>Post</button>
                    </div>
                  </form>
                )}

                {activeTask.handoffs.slice().reverse().map(h => (
                  <div className="handoff-card" key={h.id}>
                    <div className="handoff-head">
                      <b>HANDOFF · {h.actor}</b>
                      <time>{shortTime(h.ts)}</time>
                      <button
                        type="button"
                        className="mini-action"
                        onClick={() => onSendToChat(
                          `Pick up this Handoff from ${h.actor} on task "${activeTask.title}" (${activeTask.id}):\n` +
                          `Summary: ${h.summary}\n` +
                          (h.changed ? `Changes: ${h.changed}\n` : '') +
                          (h.unblocked ? `Unblocked: ${h.unblocked}\n` : '') +
                          (h.question ? `Question: ${h.question}\n` : '') +
                          `\nWhat should I check or do next on my slice?`
                        )}
                      >
                        <MessageSquare size={11}/> To Entity chat
                      </button>
                    </div>
                    <p>{h.summary}</p>
                    {h.changed && <small><b>Changed:</b> {h.changed}</small>}
                    {h.unblocked && <small><b>Unblocked:</b> {h.unblocked}</small>}
                    {h.question && <small><b>Question:</b> {h.question}</small>}
                  </div>
                ))}

                {activeTask.comments.map(c => (
                  <div className="wb-note-line" key={c.id}>
                    <b>{c.actor}</b><span>{c.body}</span><time>{shortTime(c.ts)}</time>
                  </div>
                ))}

                <form
                  className="inline-add-row"
                  onSubmit={e => {
                    e.preventDefault();
                    if (!commentBody.trim()) return;
                    void runAction(async () => {
                      await addTaskComment(activeTask.id, commentBody.trim());
                      setCommentBody('');
                    });
                  }}
                >
                  <input
                    aria-label="Task comment"
                    placeholder="Short comment for your teammate…"
                    value={commentBody}
                    onChange={e => setCommentBody(e.target.value)}
                  />
                  <button type="submit" className="ws-btn" disabled={busy || !commentBody.trim()}><Send size={13}/></button>
                </form>
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
