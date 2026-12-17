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
  llm_link?: LlmLink;
};

export type StudioSnapshot = {
  name: string;
  messages: Message[];
  telemetry?: Telemetry;
};

const MIRROR_KEY = 'esquadra-mirror-tg';
const LEGACY_COCKPIT_KEY = 'esquadra-cockpit-v2';

export function readMirrorPreference(): boolean {
  try {
    const stored = localStorage.getItem(MIRROR_KEY);
    if (stored === '1' || stored === 'true') return true;
    if (stored === '0' || stored === 'false') return false;
    const legacy = JSON.parse(localStorage.getItem(LEGACY_COCKPIT_KEY) || 'null');
    if (legacy && typeof legacy === 'object' && typeof legacy.mirrorToTelegram === 'boolean') {
      return legacy.mirrorToTelegram;
    }
  } catch {
    /* fallback to default */
  }
  return false;
}

export function saveMirrorPreference(enabled: boolean): void {
  try {
    localStorage.setItem(MIRROR_KEY, enabled ? '1' : '0');
  } catch {
    /* ignore storage errors */
  }
}

export const ERRORS: Record<string, string> = {
  busy: 'Entity is in use by another terminal. Start the background service (entity up) or close the other session, then refresh.',
  setup: 'Could not open profile. Complete Entity setup and refresh history.',
  context: 'Context is locked. Close the app and inspect access rules with entity context.',
  runtime: 'Cannot connect to Entity. Verify the installation and refresh history.',
  stopped: 'Run stopped. Refresh history before sending again.',
  request: 'Could not receive a reply. Refresh history before retrying.',
  invalid: 'Message could not be sent. Check the input length and try again.',
};

async function call<T>(op: string, args?: Record<string, unknown>): Promise<T> {
  const data = await invoke<T & {error?: string}>(op, args);
  if (data.error) throw data.error;
  return data;
}

export function fetchHistory(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('history');
}

export function sendMessage(
  text: string,
  mirror = false,
): Promise<{reply: string; telemetry?: Telemetry; mirrored?: boolean}> {
  return call<{reply: string; telemetry?: Telemetry; mirrored?: boolean}>('send_message', {text, mirror});
}

export function rotateEpoch(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('rotate_epoch');
}

export function probeLlm(): Promise<StudioSnapshot> {
  return call<StudioSnapshot>('probe_llm');
}
