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

export type HostResources = {
  cpu_pct: number | null;
  cores: number;
  load_1m: number | null;
  mem_used_gb: number | null;
  mem_total_gb: number | null;
  mem_pct: number | null;
  disk_pct: number | null;
  disk_free_gb: number | null;
};

export type LlmLink = {
  configured: boolean;
  reachable: boolean | null;
  latency_ms: number | null;
  endpoint: string;
  auth: string;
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
  telemetry_log?: string;
  resources?: HostResources;
  llm_link?: LlmLink;
};

export type StudioSnapshot = {
  name: string;
  messages: Message[];
  telemetry?: Telemetry;
};

export type SessionTask = {id: string; text: string; done: boolean};

export type WingSide = 'left' | 'right';
export type PanelSize = 's' | 'm' | 'l';

export type PluginId =
  | 'clock'
  | 'search'
  | 'note'
  | 'mounts'
  | 'llm_link'
  | 'resources'
  | 'launcher'
  | 'workers'
  | 'tasks'
  | 'channels';

export type PanelInstance = {
  id: PluginId;
  side: WingSide;
  size: PanelSize;
};

export type CockpitSettings = {
  edgePan: boolean;
  tiltWings: boolean;
  mirrorToTelegram: boolean;
  panels: PanelInstance[];
};

const VALID_IDS = new Set<PluginId>([
  'clock', 'search', 'note', 'mounts', 'llm_link',
  'resources', 'launcher', 'workers', 'tasks', 'channels',
]);

export const DEFAULT_PANELS: PanelInstance[] = [
  {id: 'clock', side: 'left', size: 's'},
  {id: 'search', side: 'left', size: 'm'},
  {id: 'launcher', side: 'left', size: 'm'},
  {id: 'note', side: 'left', size: 'm'},
  {id: 'llm_link', side: 'right', size: 'm'},
  {id: 'resources', side: 'right', size: 'm'},
  {id: 'tasks', side: 'right', size: 'm'},
  {id: 'workers', side: 'right', size: 's'},
];

export const DEFAULT_COCKPIT: CockpitSettings = {
  edgePan: true,
  tiltWings: true,
  mirrorToTelegram: false,
  panels: DEFAULT_PANELS,
};

const COCKPIT_KEY = 'esquadra-cockpit-v1';
const TASKS_KEY = 'esquadra-tasks-v1';

export function readCockpitSettings(): CockpitSettings {
  try {
    const raw = JSON.parse(localStorage.getItem(COCKPIT_KEY) || 'null');
    if (raw && typeof raw === 'object') {
      const seen = new Set<PluginId>();
      const panels: PanelInstance[] = Array.isArray(raw.panels)
        ? raw.panels.filter((p: unknown): p is PanelInstance => {
            if (!p || typeof p !== 'object') return false;
            const item = p as Record<string, unknown>;
            if (typeof item.id !== 'string' || !VALID_IDS.has(item.id as PluginId)) return false;
            if (seen.has(item.id as PluginId)) return false;
            if (item.side !== 'left' && item.side !== 'right') return false;
            if (item.size !== 's' && item.size !== 'm' && item.size !== 'l') return false;
            seen.add(item.id as PluginId);
            return true;
          })
        : structuredClone(DEFAULT_PANELS);
      return {
        edgePan: typeof raw.edgePan === 'boolean' ? raw.edgePan : DEFAULT_COCKPIT.edgePan,
        tiltWings: typeof raw.tiltWings === 'boolean' ? raw.tiltWings : DEFAULT_COCKPIT.tiltWings,
        mirrorToTelegram: typeof raw.mirrorToTelegram === 'boolean' ? raw.mirrorToTelegram : DEFAULT_COCKPIT.mirrorToTelegram,
        panels,
      };
    }
  } catch { /* fallback to defaults */ }
  return structuredClone(DEFAULT_COCKPIT);
}

export function saveCockpitSettings(next: CockpitSettings): void {
  try { localStorage.setItem(COCKPIT_KEY, JSON.stringify(next)); } catch { /* ignore */ }
}

export function readTasks(): SessionTask[] {
  try {
    const raw = JSON.parse(localStorage.getItem(TASKS_KEY) || '[]');
    if (Array.isArray(raw)) {
      return raw
        .filter((x): x is SessionTask => x && typeof x.text === 'string' && typeof x.done === 'boolean')
        .map((x, idx) => ({id: typeof x.id === 'string' ? x.id : `t-${idx}`, text: x.text, done: x.done}));
    }
  } catch { /* fallback */ }
  return [];
}

export function saveTasks(tasks: SessionTask[]): void {
  try { localStorage.setItem(TASKS_KEY, JSON.stringify(tasks)); } catch { /* ignore */ }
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

export function fetchHistory(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('history');
}

export function sendMessage(text: string, mirror = false): Promise<{reply: string; telemetry?: Telemetry; mirrored?: boolean}> {
  return call<{reply: string; telemetry?: Telemetry; mirrored?: boolean}>('send_message', {text, mirror});
}

export function rotateEpoch(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('rotate_epoch');
}

export function probeLlm(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('probe_llm');
}

export async function launchTool(tool: 'browser' | 'terminal'): Promise<boolean> {
  try {
    await invoke('launch_tool', {tool});
    return true;
  } catch {
    return false;
  }
}

export async function emitTelemetry(event: Record<string, unknown>): Promise<void> {
  try {
    await invoke('log_telemetry', {event});
  } catch {
    /* Non-blocking telemetry drop */
  }
}
