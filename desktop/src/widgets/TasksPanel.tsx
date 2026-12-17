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
  todo: 'К работе',
  in_progress: 'В работе',
  blocked: 'Блок',
  review: 'Ревью',
  done: 'Готово',
  cancelled: 'Отмена',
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
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString('ru-RU', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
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
    }, 'Задача создана.');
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
    }, 'Общее репо подключено (ветка aos/tasks, кодовые ветки не затронуты).');
  }

  async function handleSync(repoId: string) {
    await runAction(async () => {
      const rep = await syncTeamRepo(repoId, true);
      const conflictNote = rep.claim_conflicts ? ` · ⚠ конфликтов захвата: ${rep.claim_conflicts}` : '';
      setNotice(`Синк ${rep.repo_id} (${rep.branch}): ${rep.message} · задач: ${rep.task_count}${conflictNote}`);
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
          `Помоги собрать короткий, чистый Handoff для коллеги по задаче "${task.title}" (${task.id}).\n` +
          `Мои закрытые куски:\n${doneMine || '(нет)'}\n` +
          `Мои куски в работе:\n${openMine || '(нет)'}\n` +
          `Ветка/коммиты: ${d.repo.code_branch || '—'} ${commits ? `(${commits})` : ''}\n` +
          `Связанные записи PILOT LOG:\n${logs || '(нет)'}\n\n` +
          `Сделай структуру: 1) Что готово, 2) Что изменилось на стыке, 3) Что разблокировано, 4) Открытые вопросы (без секретов и личных путей).`
        );
      } else {
        setHoSummary(doneMine ? `Закрыты куски:\n${doneMine}` : `Обновление по задаче ${task.title}`);
        setHoChanged(commits ? `Ветка ${d.repo.code_branch || ''}: ${commits}` : '');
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
    }, 'Эстафета (Handoff) опубликована в задачу.');
  }

  return (
    <div className="ws-panel tasks-panel">
      <div className="ws-toolbar">
        <div className="ws-chips" role="tablist" aria-label="Пространства задач">
          <button type="button" className={spaceFilter === 'all' ? 'active' : ''} onClick={() => setSpaceFilter('all')}>
            Все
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
              <RefreshCw size={13}/> Синк {activeRepoId}
            </button>
          )}
          <button type="button" className="ws-btn" onClick={() => setShowConnectRepo(v => !v)}>
            <FolderGit2 size={13}/> Репо
          </button>
          <button type="button" className="ws-btn primary" onClick={() => setShowNewTask(v => !v)}>
            <Plus size={14}/> Задача
          </button>
        </div>
      </div>

      {err && <div className="ws-banner error" role="alert">{err}</div>}
      {notice && !err && <div className="ws-banner ok" role="status">{notice}</div>}

      {showConnectRepo && (
        <form className="ws-form-card" onSubmit={e => void handleConnectRepo(e)}>
          <div className="ws-form-title"><GitBranch size={13}/> Подключить общее Git-репо команды (ветка <code>aos/tasks</code>)</div>
          <div className="ws-form-row">
            <input
              aria-label="Путь к локальному Git-репозиторию"
              placeholder="/путь/к/общему-репо"
              value={repoPath}
              onChange={e => setRepoPath(e.target.value)}
              required
            />
            <input
              aria-label="Короткий ID проекта (опционально)"
              placeholder="ID проекта (например, evi)"
              value={repoIdInput}
              onChange={e => setRepoIdInput(e.target.value)}
            />
          </div>
          <small>Создаётся изолированный worktree на служебной ветке <code>aos/tasks</code>; ваши ветки кода не затрагиваются.</small>
          <div className="ws-form-actions">
            <button type="button" className="ws-btn" onClick={() => setShowConnectRepo(false)}>Отмена</button>
            <button type="submit" className="ws-btn primary" disabled={busy || !repoPath.trim()}>Подключить</button>
          </div>
        </form>
      )}

      {showNewTask && (
        <form className="ws-form-card" onSubmit={e => void handleCreateTask(e)}>
          <div className="ws-form-row">
            <select aria-label="Пространство задачи" value={newSpace} onChange={e => setNewSpace(e.target.value)}>
              <option value="solo">Solo (личная)</option>
              {repos.map(r => <option key={r.repo_id} value={`team:${r.repo_id}`}>Team: {r.repo_id}</option>)}
            </select>
            <select aria-label="Приоритет" value={newPrio} onChange={e => setNewPrio(e.target.value as TaskPriority)}>
              {(['P0', 'P1', 'P2', 'P3'] as TaskPriority[]).map(p => <option key={p} value={p}>{p}</option>)}
            </select>
            <input
              aria-label="Название задачи"
              placeholder="Общая цель / название задачи…"
              value={newTitle}
              onChange={e => setNewTitle(e.target.value)}
              required
            />
          </div>
          <textarea
            aria-label="Описание задачи"
            placeholder="Контекст, критерий готовности (опционально)…"
            value={newDesc}
            onChange={e => setNewDesc(e.target.value)}
            rows={2}
          />
          <textarea
            aria-label="Куски работы (подзадачи)"
            placeholder={"Сразу поделить на куски (по строке на кусок, можно указать @владелец):\nБэкенд API @alice\nВерстка экрана @bob\nПроверка сборки"}
            value={newSlices}
            onChange={e => setNewSlices(e.target.value)}
            rows={3}
          />
          <div className="ws-form-actions">
            <button type="button" className="ws-btn" onClick={() => setShowNewTask(false)}>Отмена</button>
            <button type="submit" className="ws-btn primary" disabled={busy || !newTitle.trim()}>Создать задачу</button>
          </div>
        </form>
      )}

      <div className="tasks-split">
        <div className="tasks-rail">
          <div className="tasks-rail-filters">
            <button type="button" className={sliceFilter === 'all' ? 'active' : ''} onClick={() => setSliceFilter('all')}>
              Все ({visibleTasks.length})
            </button>
            <button type="button" className={sliceFilter === 'unassigned' ? 'active' : ''} onClick={() => setSliceFilter('unassigned')}>
              Есть свободные куски
            </button>
            <label className="closed-toggle">
              <input type="checkbox" checked={showClosed} onChange={e => setShowClosed(e.target.checked)}/>
              <span>Закрытые</span>
            </label>
          </div>

          <div className="tasks-rail-list">
            {!visibleTasks.length && (
              <div className="ws-empty compact">
                <CheckSquare size={22}/>
                <strong>Нет задач</strong>
                <small>Создайте личную (Solo) или общую командную задачу в вашем репо.</small>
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
                    {hasConflict && <span className="conflict-tag"><AlertTriangle size={11}/> СПОР</span>}
                    {t.unread_count > 0 && <span className="unread-dot">+{t.unread_count}</span>}
                  </div>
                  <strong>{t.title}</strong>
                  <div className="task-row-meta">
                    <span>{STATUS_LABELS[t.status]}</span>
                    {t.subtasks.length > 0 && <span>Куски {doneSub}/{t.subtasks.length}</span>}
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
              <strong>Выберите задачу или создайте новую</strong>
              <small>В командном режиме общую задачу можно поделить на куски с коллегой и синхронизировать через ветку <code>aos/tasks</code>.</small>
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
                    aria-label="Статус задачи"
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
                    title="Попросить Entity разбить или обсудить задачу"
                    onClick={() => onSendToChat(
                      `Давай поработаем над задачей "${activeTask.title}" (${activeTask.id}, ${activeTask.space}).\n` +
                      (activeTask.description ? `Описание: ${activeTask.description}\n` : '') +
                      (activeTask.subtasks.length
                        ? `Текущие куски:\n${activeTask.subtasks.map(s => `- [${s.status}] ${s.title} (${s.owner || 'свободно'})`).join('\n')}\n`
                        : 'Пока без разбиения на куски.\n') +
                      `\nПомоги определить следующие шаги или разделить работу на независимые куски.`
                    )}
                  >
                    <Sparkles size={13}/> С Entity
                  </button>
                </div>
              </div>

              {activeTask.space === 'solo' && repos.length > 0 && (
                <div className="share-strip">
                  <Share2 size={13}/>
                  <span>Поделиться с коллегой в репо:</span>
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
                    }, 'Задача перенесена в общее репо (секреты проверены).')}
                  >
                    В общее репо
                  </button>
                </div>
              )}

              {/* Subtask slices */}
              <section className="wb-section">
                <div className="wb-sec-head">
                  <h4>КУСКИ РАБОТЫ / ДЕЛЕНИЕ ({activeTask.subtasks.filter(s => s.status === 'done').length}/{activeTask.subtasks.length})</h4>
                </div>
                <div className="slice-list">
                  {activeTask.subtasks.map(st => (
                    <div className={`slice-row status-${st.status} ${st.claim_conflict.length ? 'conflict' : ''}`} key={st.id}>
                      <button
                        type="button"
                        className={`slice-check ${st.status}`}
                        title={`Статус: ${st.status} (нажмите для смены)`}
                        onClick={() => void runAction(() => setSubtaskStatus(activeTask.id, st.id, SUB_NEXT[st.status]).then(() => {}))}
                      >
                        {st.status === 'done' ? <Check size={12}/> : st.status === 'in_progress' ? '▶' : ''}
                      </button>
                      <div className="slice-body">
                        <div className="slice-title">
                          <span>{st.title}</span>
                          {st.blocked_by.length > 0 && <small className="dep-tag">ждёт: {st.blocked_by.join(', ')}</small>}
                        </div>
                        {st.claim_conflict.length > 0 && (
                          <div className="slice-conflict">
                            <AlertTriangle size={12}/> Одновременный захват: {st.claim_conflict.join(' и ')} — выберите одного владельца.
                          </div>
                        )}
                      </div>
                      <div className="slice-owner-box">
                        <span className={`owner-pill ${st.owner ? 'owned' : 'free'}`}>
                          {st.owner || 'СВОБОДНО'}
                        </span>
                        <button
                          type="button"
                          className="mini-action"
                          onClick={() => void runAction(() => claimSubtask(activeTask.id, st.id).then(() => {}))}
                        >
                          Взять
                        </button>
                        <button
                          type="button"
                          className="mini-action"
                          onClick={() => { setReassignFor(reassignFor === st.id ? null : st.id); setReassignOwner(st.owner); }}
                        >
                          Передать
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
                            placeholder="имя коллеги (или пусто = освободить)"
                            value={reassignOwner}
                            onChange={e => setReassignOwner(e.target.value)}
                          />
                          <button type="submit" className="ws-btn primary">ОК</button>
                        </form>
                      )}
                    </div>
                  ))}
                  {!activeTask.subtasks.length && <small className="wb-muted">Пока нет кусков — добавьте ниже или попросите Entity разбить задачу.</small>}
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
                    aria-label="Новый кусок работы"
                    placeholder="Добавить кусок работы…"
                    value={sliceTitle}
                    onChange={e => setSliceTitle(e.target.value)}
                  />
                  <input
                    className="owner-input"
                    aria-label="Владелец куска"
                    placeholder="кто (пусто=свободно)"
                    value={sliceOwner}
                    onChange={e => setSliceOwner(e.target.value)}
                  />
                  <button type="submit" className="ws-btn primary" disabled={busy || !sliceTitle.trim()}><Plus size={13}/></button>
                </form>
              </section>

              {/* Decisions & Code Refs */}
              <section className="wb-section">
                <div className="wb-sec-head">
                  <h4>РЕШЕНИЯ И ССЫЛКИ НА КОД</h4>
                  <button type="button" className="mini-action" onClick={() => setShowRefForm(v => !v)}>
                    <GitBranch size={12}/> + Ссылка на код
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
                      <input placeholder="ветка (feature/...)" value={refBranch} onChange={e => setRefBranch(e.target.value)}/>
                      <input placeholder="относительный путь к файлу" value={refPath} onChange={e => setRefPath(e.target.value)}/>
                      <input placeholder="пояснение" value={refNote} onChange={e => setRefNote(e.target.value)}/>
                    </div>
                    <div className="ws-form-actions">
                      <button type="button" className="ws-btn" onClick={() => setShowRefForm(false)}>Отмена</button>
                      <button type="submit" className="ws-btn primary" disabled={busy}>Прикрепить</button>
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
                    aria-label="Зафиксировать решение"
                    placeholder="Зафиксировать общее решение по задаче…"
                    value={decisionText}
                    onChange={e => setDecisionText(e.target.value)}
                  />
                  <button type="submit" className="ws-btn" disabled={busy || !decisionText.trim()}>Зафиксировать</button>
                </form>
              </section>

              {/* Handoffs & Team Comments */}
              <section className="wb-section">
                <div className="wb-sec-head">
                  <h4>ЭСТАФЕТА (HANDOFF) И КОММЕНТАРИИ</h4>
                  <div className="wb-sec-actions">
                    <button type="button" className="mini-action accent" disabled={busy} onClick={() => void handleDraftHandoff(activeTask, true)}>
                      <Sparkles size={12}/> Черновик через Entity
                    </button>
                    <button type="button" className="mini-action" disabled={busy} onClick={() => void handleDraftHandoff(activeTask, false)}>
                      <Send size={12}/> Опубликовать Handoff
                    </button>
                  </div>
                </div>

                {showHandoff && (
                  <form className="ws-form-card inline" onSubmit={e => void handlePostHandoff(e)}>
                    <textarea placeholder="Что сделано (итог для коллеги)…" value={hoSummary} onChange={e => setHoSummary(e.target.value)} rows={2} required/>
                    <div className="ws-form-row">
                      <input placeholder="Что изменилось на стыке" value={hoChanged} onChange={e => setHoChanged(e.target.value)}/>
                      <input placeholder="Что разблокировано" value={hoUnblocked} onChange={e => setHoUnblocked(e.target.value)}/>
                    </div>
                    <input placeholder="Открытый вопрос коллеге (опционально)" value={hoQuestion} onChange={e => setHoQuestion(e.target.value)}/>
                    <div className="ws-form-actions">
                      <button type="button" className="ws-btn" onClick={() => setShowHandoff(false)}>Отмена</button>
                      <button type="submit" className="ws-btn primary" disabled={busy || !hoSummary.trim()}>Опубликовать</button>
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
                          `Подхвати Handoff от ${h.actor} по задаче "${activeTask.title}" (${activeTask.id}):\n` +
                          `Итог: ${h.summary}\n` +
                          (h.changed ? `Изменения: ${h.changed}\n` : '') +
                          (h.unblocked ? `Разблокировано: ${h.unblocked}\n` : '') +
                          (h.question ? `Вопрос: ${h.question}\n` : '') +
                          `\nЧто мне проверить или сделать дальше по моему куску?`
                        )}
                      >
                        <MessageSquare size={11}/> В чат Entity
                      </button>
                    </div>
                    <p>{h.summary}</p>
                    {h.changed && <small><b>Стык:</b> {h.changed}</small>}
                    {h.unblocked && <small><b>Разблокировано:</b> {h.unblocked}</small>}
                    {h.question && <small><b>Вопрос:</b> {h.question}</small>}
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
                    aria-label="Комментарий к задаче"
                    placeholder="Короткий комментарий коллеге…"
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
