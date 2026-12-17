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

export type SessionTask = {id: string; text: string; done: boolean};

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
const TASKS_KEY = 'esquadra-tasks-v1';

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
