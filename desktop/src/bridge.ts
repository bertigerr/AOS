import {invoke} from '@tauri-apps/api/core';

export type Message = {
  id?: number;
  role: 'user' | 'assistant';
  text: string;
  ts?: string;
  channel?: string;
  epoch?: number;
};

export type WorkerInfo = {
  pid: string;
  harness: string;
  workbench: string;
  state: string;
  started_at: string;
};

export type TaskCard = {
  task: string;
  status: string;
  goal: string;
  next_step: string;
  due: string;
};

export type Telemetry = {
  connection: 'local' | 'service';
  provider: string;
  model: string;
  epoch_id: number;
  ctx_pct: number;
  kv_hit_pct: number | null;
  telegram: boolean;
  soft_rotate_due: boolean;
  hard_oom: boolean;
  mounts: string[];
  workers: WorkerInfo[];
  cards: TaskCard[];
};

export type StudioSnapshot = {
  name: string;
  messages: Message[];
  telemetry?: Telemetry;
};

export type PilotLogKind = 'idea' | 'problem' | 'decision' | 'note' | 'summary';

export type PilotLogEntry = {
  id: string;
  day: string;
  ts: string;
  kind: PilotLogKind;
  scope: string;
  title: string;
  body: string;
  tags: string[];
  by: 'pilot' | 'entity' | string;
  event_id: number | null;
  task_id: string;
};

export type TaskStatus = 'inbox' | 'todo' | 'in_progress' | 'blocked' | 'review' | 'done' | 'cancelled';
export type SubtaskStatus = 'todo' | 'in_progress' | 'blocked' | 'review' | 'done' | 'cancelled';
export type TaskPriority = 'P0' | 'P1' | 'P2' | 'P3';

export type RepoLink = {
  repo_id: string;
  repo_path: string;
  branch: string;
  remote: string;
};

export type Subtask = {
  id: string;
  title: string;
  owner: string;
  status: SubtaskStatus;
  blocked_by: string[];
  claim_conflict: string[];
  updated_at: string;
};

export type TaskDecision = {
  id: string;
  ts: string;
  actor: string;
  text: string;
};

export type TaskRef = {
  id: string;
  ts: string;
  actor: string;
  branch: string;
  commit: string;
  path: string;
  lines: string;
  note: string;
  subtask_id: string;
};

export type TaskHandoff = {
  id: string;
  ts: string;
  actor: string;
  summary: string;
  changed: string;
  unblocked: string;
  question: string;
  refs: string[];
};

export type TaskComment = {
  id: string;
  ts: string;
  actor: string;
  body: string;
};

export type WorkspaceTask = {
  id: string;
  space: string;
  title: string;
  description: string;
  status: TaskStatus;
  priority: TaskPriority;
  due: string;
  tags: string[];
  created_at: string;
  created_by: string;
  lead: string;
  updated_at: string;
  participants: string[];
  subtasks: Subtask[];
  decisions: TaskDecision[];
  handoffs: TaskHandoff[];
  refs: TaskRef[];
  comments: TaskComment[];
  event_count: number;
  latest_eid: string;
  unread_count: number;
  local_worker_pid: string;
  linked_card_id: string;
  linked_event_ids: number[];
  linked_log_ids: string[];
};

export type SyncReport = {
  repo_id: string;
  branch: string;
  committed: boolean;
  pulled: boolean;
  pushed: boolean;
  offline: boolean;
  task_count: number;
  claim_conflicts: number;
  message: string;
};

export type HandoffDraft = {
  task_id: string;
  title: string;
  actor: string;
  my_subtasks: Subtask[];
  colleague_subtasks: Subtask[];
  recent_decisions: TaskDecision[];
  linked_pilot_log: PilotLogEntry[];
  repo: {
    repo_id?: string;
    code_branch?: string;
    recent_commits?: string[];
  };
};

export type HudWidgetKey = 'clock' | 'search' | 'note' | 'mounts' | 'vitals' | 'workers' | 'tasks';

export type HudSettings = {
  edgePan: boolean;
  parallax: boolean;
  mirrorToTelegram: boolean;
  widgets: Record<HudWidgetKey, boolean>;
};

export const DEFAULT_HUD: HudSettings = {
  edgePan: true,
  parallax: true,
  mirrorToTelegram: false,
  widgets: {
    clock: true,
    search: true,
    note: true,
    mounts: true,
    vitals: true,
    workers: true,
    tasks: true,
  },
};

const HUD_KEY = 'esquadra-hud-v1';
const LEGACY_TASKS_KEY = 'esquadra-tasks-v1';
const LEGACY_NOTE_KEY = 'evi-note';
const MIGRATED_KEY = 'esquadra-workspace-migrated-v1';

export function readHudSettings(): HudSettings {
  try {
    const raw = JSON.parse(localStorage.getItem(HUD_KEY) || 'null');
    if (raw && typeof raw === 'object') {
      return {
        edgePan: typeof raw.edgePan === 'boolean' ? raw.edgePan : DEFAULT_HUD.edgePan,
        parallax: typeof raw.parallax === 'boolean' ? raw.parallax : DEFAULT_HUD.parallax,
        mirrorToTelegram: typeof raw.mirrorToTelegram === 'boolean' ? raw.mirrorToTelegram : DEFAULT_HUD.mirrorToTelegram,
        widgets: {...DEFAULT_HUD.widgets, ...(raw.widgets && typeof raw.widgets === 'object' ? raw.widgets : {})},
      };
    }
  } catch { /* fallback to defaults */ }
  return structuredClone(DEFAULT_HUD);
}

export function saveHudSettings(next: HudSettings): void {
  try { localStorage.setItem(HUD_KEY, JSON.stringify(next)); } catch { /* ignore storage errors */ }
}

export const ERRORS: Record<string, string> = {
  busy: 'Entity занята другим терминалом. Запустите фоновый сервис (entity up) или закройте другой сеанс, затем обновите.',
  setup: 'Не удалось открыть профиль. Завершите настройку Entity и обновите историю.',
  context: 'Контекст заблокирован. Закройте приложение и проверьте настройки доступа через entity context.',
  runtime: 'Нет связи с Entity. Проверьте установку и обновите историю.',
  stopped: 'Выполнение остановлено. Обновите историю перед повторной отправкой.',
  request: 'Не удалось получить ответ. Обновите историю перед повторной отправкой.',
};

async function call<T>(op: string, args?: Record<string, unknown>): Promise<T> {
  const data = await invoke<T & {error?: string}>(op, args);
  if (data.error) throw data.error;
  return data;
}

async function wsCall<T>(payload: Record<string, unknown>): Promise<T> {
  const data = await invoke<T & {error?: string}>('workspace_op', {payload});
  if (data.error) throw data.error;
  return data;
}

// Kernel session pipe
export function fetchHistory(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('history');
}

export function sendMessage(text: string, mirror = false): Promise<{reply: string; telemetry?: Telemetry; mirrored?: boolean}> {
  return call<{reply: string; telemetry?: Telemetry; mirrored?: boolean}>('send_message', {text, mirror});
}

export function rotateEpoch(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('rotate_epoch');
}

// Non-blocking Userland PILOT LOG pipe
export async function fetchPilotLog(opts?: {kind?: string; scope?: string; limit?: number}): Promise<PilotLogEntry[]> {
  const res = await wsCall<{entries: PilotLogEntry[]}>({op: 'log_list', ...opts});
  return res.entries;
}

export async function searchPilotLog(query: string, opts?: {kind?: string; scope?: string; limit?: number}): Promise<PilotLogEntry[]> {
  const res = await wsCall<{entries: PilotLogEntry[]}>({op: 'log_search', query, ...opts});
  return res.entries;
}

export async function appendPilotLog(input: {
  kind: PilotLogKind;
  title: string;
  body: string;
  scope?: string;
  tags?: string[] | string;
  event_id?: number | null;
  task_id?: string;
}): Promise<PilotLogEntry> {
  const res = await wsCall<{entry: PilotLogEntry}>({op: 'log_append', ...input});
  return res.entry;
}

export async function updatePilotLog(input: {
  id: string;
  kind?: PilotLogKind;
  title?: string;
  body?: string;
  scope?: string;
  tags?: string[] | string;
  task_id?: string;
}): Promise<PilotLogEntry> {
  const res = await wsCall<{entry: PilotLogEntry}>({op: 'log_update', ...input});
  return res.entry;
}

export async function deletePilotLog(id: string): Promise<boolean> {
  const res = await wsCall<{deleted: boolean}>({op: 'log_delete', id});
  return res.deleted;
}

// Non-blocking Userland Workspace Tasks & Shared Repo pipe
export async function fetchWorkspaceTasks(opts?: {
  space?: string;
  status?: string;
  owner?: string;
  include_closed?: boolean;
}): Promise<{tasks: WorkspaceTask[]; repos: RepoLink[]}> {
  return wsCall<{tasks: WorkspaceTask[]; repos: RepoLink[]}>({op: 'tasks_list', ...opts});
}

export async function createWorkspaceTask(input: {
  title: string;
  description?: string;
  space?: string;
  priority?: TaskPriority;
  status?: TaskStatus;
  due?: string;
  tags?: string[] | string;
  subtasks?: Array<{title: string; owner?: string}>;
}): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'tasks_create', ...input});
  return res.task;
}

export async function setWorkspaceTaskStatus(id: string, status: TaskStatus, reason = ''): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'tasks_status', id, status, reason});
  return res.task;
}

export async function addSubtask(id: string, title: string, owner = '', blocked_by: string[] = []): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'subtask_add', id, title, owner, blocked_by});
  return res.task;
}

export async function claimSubtask(id: string, subtask_id: string, owner?: string): Promise<WorkspaceTask> {
  const payload: Record<string, unknown> = {op: 'subtask_claim', id, subtask_id};
  if (owner !== undefined) payload.owner = owner;
  const res = await wsCall<{task: WorkspaceTask}>(payload);
  return res.task;
}

export async function setSubtaskStatus(id: string, subtask_id: string, status: SubtaskStatus): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'subtask_status', id, subtask_id, status});
  return res.task;
}

export async function addTaskDecision(id: string, text: string): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'decision_add', id, text});
  return res.task;
}

export async function attachTaskRef(id: string, input: {
  branch?: string;
  commit?: string;
  path?: string;
  lines?: string;
  note?: string;
  subtask_id?: string;
}): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'ref_attach', id, ...input});
  return res.task;
}

export async function draftHandoff(id: string): Promise<HandoffDraft> {
  const res = await wsCall<{draft: HandoffDraft}>({op: 'handoff_draft', id});
  return res.draft;
}

export async function postHandoff(id: string, input: {
  summary: string;
  changed?: string;
  unblocked?: string;
  question?: string;
  refs?: string[];
}): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'handoff_post', id, ...input});
  return res.task;
}

export async function addTaskComment(id: string, body: string): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'comment_add', id, body});
  return res.task;
}

export async function markTaskSeen(id: string): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'task_seen', id});
  return res.task;
}

export async function shareTaskToRepo(id: string, repo_id: string): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'task_share', id, repo_id});
  return res.task;
}

export async function createTaskFromLog(entry_id: string, space = 'solo', priority: TaskPriority = 'P2'): Promise<WorkspaceTask> {
  const res = await wsCall<{task: WorkspaceTask}>({op: 'task_from_log', entry_id, space, priority});
  return res.task;
}

export async function connectTeamRepo(repo_path: string, repo_id = '', branch = 'aos/tasks'): Promise<RepoLink> {
  const res = await wsCall<{repo: RepoLink}>({op: 'repo_connect', repo_path, repo_id, branch});
  return res.repo;
}

export async function syncTeamRepo(repo_id: string, push = true): Promise<SyncReport> {
  const res = await wsCall<{report: SyncReport}>({op: 'tasks_sync', repo_id, push});
  return res.report;
}

/** One-time silent migration of legacy browser-local tasks & note into Userland stores. */
export async function migrateLegacyLocalStorage(): Promise<boolean> {
  try {
    if (localStorage.getItem(MIGRATED_KEY) === '1') return false;
    let migrated = false;
    const rawTasks = JSON.parse(localStorage.getItem(LEGACY_TASKS_KEY) || '[]');
    if (Array.isArray(rawTasks)) {
      for (const item of rawTasks) {
        if (item && typeof item.text === 'string' && item.text.trim()) {
          await createWorkspaceTask({
            title: item.text.trim().slice(0, 160),
            space: 'solo',
            status: item.done ? 'done' : 'todo',
          });
          migrated = true;
        }
      }
    }
    const rawNote = (localStorage.getItem(LEGACY_NOTE_KEY) || '').trim();
    if (rawNote) {
      await appendPilotLog({
        kind: 'note',
        title: 'Перенесённая локальная заметка',
        body: rawNote.slice(0, 4000),
        scope: 'personal',
      });
      migrated = true;
    }
    localStorage.setItem(MIGRATED_KEY, '1');
    return migrated;
  } catch {
    return false;
  }
}
