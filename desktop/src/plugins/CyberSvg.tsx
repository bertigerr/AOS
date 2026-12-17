import {
  BookOpen,
  CheckSquare,
  Command,
  Globe,
  MessageSquare,
  SlidersHorizontal,
  Terminal,
} from 'lucide-react';
import {
  GlassButtonGroup,
  GlassButtonGroupItem,
  GlassButtonGroupSeparator,
} from '@/components/liquid-glass';
import type {HostResources} from '../bridge';
import type {DesktopPerf} from '../telemetry';

function clampPct(v: number | null | undefined): number {
  if (v === null || v === undefined || Number.isNaN(v)) return 0;
  return Math.max(0, Math.min(100, Math.round(v)));
}

/**
 * Spatial telemetry instrument SVG: radial FPS/core ring + smooth luminous bars
 * for CPU, RAM, and Disk, plus a compact renderer/IPC status line.
 */
export function CyberSystemGauges({
  res,
  perf,
  logActive,
}: {
  res?: HostResources;
  perf: DesktopPerf;
  logActive: boolean;
}) {
  const cpu = clampPct(res?.cpu_pct);
  const ram = clampPct(res?.mem_pct);
  const disk = clampPct(res?.disk_pct);
  const fpsVal = perf.fps !== null ? `${perf.fps}` : String(res?.cores ?? '—');
  const fpsSub = perf.fps !== null ? 'FPS' : 'CPU';

  const ringR = 23;
  const ringC = 2 * Math.PI * ringR;
  const fpsNorm = perf.fps !== null ? Math.min(1, perf.fps / 165) : 0.7;
  const ringOffset = ringC * (1 - fpsNorm);
  const ramSegs = 16;
  const ramLit = Math.round((ram / 100) * ramSegs);

  return (
    <div className="lg-gauges" aria-label="Host telemetry">
      <svg className="lg-gauge-svg" viewBox="0 0 320 96" role="img" aria-label="CPU, RAM, and Disk usage">
        <defs>
          <linearGradient id="lg-cpu-fill" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#38bdf8" />
            <stop offset="100%" stopColor="#818cf8" />
          </linearGradient>
          <linearGradient id="lg-ram-fill" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#22d3ee" />
            <stop offset="100%" stopColor="#38bdf8" />
          </linearGradient>
          <linearGradient id="lg-disk-fill" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="#34d399" />
            <stop offset="100%" stopColor="#2dd4bf" />
          </linearGradient>
        </defs>

        {/* Luminous circular FPS / core ring */}
        <g transform="translate(36, 46)">
          <circle r={ringR} fill="rgba(255,255,255,0.04)" stroke="rgba(255,255,255,0.10)" strokeWidth="3.5" />
          <circle
            r={ringR}
            fill="none"
            stroke="url(#lg-cpu-fill)"
            strokeWidth="3.5"
            strokeLinecap="round"
            strokeDasharray={ringC.toFixed(1)}
            strokeDashoffset={ringOffset.toFixed(1)}
            transform="rotate(-90)"
          />
          <text y="-1" textAnchor="middle" fill="#f8fafc" fontSize="14" fontWeight="600" fontFamily="Inter, system-ui, sans-serif">
            {fpsVal}
          </text>
          <text y="12" textAnchor="middle" fill="#94a3b8" fontSize="8" fontWeight="500" letterSpacing="1" fontFamily="Inter, system-ui, sans-serif">
            {fpsSub}
          </text>
        </g>

        {/* CPU pill bar */}
        <g transform="translate(76, 8)">
          <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
            CPU{res?.cores ? ` · ${res.cores} cores` : ''}
          </text>
          <text x="236" y="9" textAnchor="end" fill="#e2e8f0" fontSize="10.5" fontWeight="600" fontFamily="ui-monospace, monospace">
            {res?.cpu_pct != null ? `${cpu}%` : '—'}
          </text>
          <rect x="0" y="15" width="236" height="7" rx="3.5" fill="rgba(255,255,255,0.08)" />
          <rect
            x="0"
            y="15"
            width={Math.max(4, (236 * cpu) / 100)}
            height="7"
            rx="3.5"
            fill="url(#lg-cpu-fill)"
          />
        </g>

        {/* RAM segmented pills */}
        <g transform="translate(76, 40)">
          <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
            Memory
          </text>
          <text x="236" y="9" textAnchor="end" fill="#cbd5e1" fontSize="9.5" fontFamily="ui-monospace, monospace">
            {res?.mem_used_gb != null && res?.mem_total_gb != null
              ? `${res.mem_used_gb}/${res.mem_total_gb} GB`
              : `${ram}%`}
          </text>
          {Array.from({length: ramSegs}).map((_, i) => (
            <rect
              key={i}
              x={i * 15}
              y="15"
              width="11"
              height="7"
              rx="3"
              fill={i < ramLit ? 'url(#lg-ram-fill)' : 'rgba(255,255,255,0.08)'}
              opacity={i < ramLit ? 0.95 : 1}
            />
          ))}
        </g>

        {/* Disk bar */}
        <g transform="translate(76, 72)">
          <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
            Storage
          </text>
          <text x="236" y="9" textAnchor="end" fill="#94a3b8" fontSize="9.5" fontFamily="ui-monospace, monospace">
            {res?.disk_free_gb != null ? `${res.disk_free_gb} GB free` : `${disk}%`}
          </text>
          <rect x="0" y="14" width="236" height="5" rx="2.5" fill="rgba(255,255,255,0.08)" />
          <rect
            x="0"
            y="14"
            width={Math.max(4, (236 * disk) / 100)}
            height="5"
            rx="2.5"
            fill="url(#lg-disk-fill)"
          />
        </g>
      </svg>

      <div className="lg-tele-strip">
        <span>{perf.renderer.toUpperCase()}</span>
        <span>IPC {perf.lastIpcMs !== null ? `${perf.lastIpcMs}ms` : '—'}</span>
        <span>Boot {perf.bootMs !== null ? `${perf.bootMs}ms` : '—'}</span>
        {res?.load_1m != null && <span>Load {res.load_1m}</span>}
        <span className={logActive ? 'on' : ''}>{logActive ? '● Log' : '○ Log'}</span>
      </div>
    </div>
  );
}

/** Spatial Epoch / Context Window / KV Cache gauge SVG */
export function CyberContextGauge({
  epochId,
  ctxPct,
  kvHitPct,
  warn,
  danger,
}: {
  epochId: number;
  ctxPct: number;
  kvHitPct: number | null;
  warn?: boolean;
  danger?: boolean;
}) {
  const ctx = clampPct(ctxPct);
  const kv = kvHitPct !== null ? clampPct(kvHitPct) : null;
  const ctxColor = danger ? '#fb7185' : warn ? '#fbbf24' : '#38bdf8';
  const kvSegs = 16;
  const kvLit = kv !== null ? Math.round((kv / 100) * kvSegs) : 0;

  return (
    <svg className="lg-ctx-svg" viewBox="0 0 320 62" role="img" aria-label={`Epoch ${epochId}, context ${ctx}%`}>
      {/* Epoch pill badge */}
      <g transform="translate(2, 6)">
        <rect
          width="54"
          height="48"
          rx="14"
          fill="rgba(255,255,255,0.05)"
          stroke="rgba(255,255,255,0.12)"
          strokeWidth="1"
        />
        <text x="27" y="25" textAnchor="middle" fill="#f8fafc" fontSize="14" fontWeight="600" fontFamily="Inter, system-ui, sans-serif">
          #{epochId}
        </text>
        <text x="27" y="39" textAnchor="middle" fill="#94a3b8" fontSize="8" fontWeight="500" letterSpacing="0.8" fontFamily="Inter, system-ui, sans-serif">
          EPOCH
        </text>
      </g>

      {/* Context bar */}
      <g transform="translate(68, 8)">
        <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
          Context window
        </text>
        <text x="246" y="9" textAnchor="end" fill={ctxColor} fontSize="10.5" fontWeight="600" fontFamily="ui-monospace, monospace">
          {ctx}%
        </text>
        <rect x="0" y="15" width="246" height="6" rx="3" fill="rgba(255,255,255,0.08)" />
        <rect x="0" y="15" width={Math.max(4, (246 * ctx) / 100)} height="6" rx="3" fill={ctxColor} />
      </g>

      {/* KV Cache bar */}
      <g transform="translate(68, 37)">
        <text x="0" y="9" fill="#94a3b8" fontSize="9.5" fontWeight="500" fontFamily="Inter, system-ui, sans-serif">
          KV cache hit
        </text>
        <text x="246" y="9" textAnchor="end" fill="#cbd5e1" fontSize="9.5" fontFamily="ui-monospace, monospace">
          {kv !== null ? `${kv}%` : 'N/A'}
        </text>
        {Array.from({length: kvSegs}).map((_, i) => (
          <rect
            key={i}
            x={i * 15.6}
            y="14"
            width="11.5"
            height="5"
            rx="2.5"
            fill={i < kvLit ? '#a78bfa' : 'rgba(255,255,255,0.08)'}
          />
        ))}
      </g>
    </svg>
  );
}

/** Compact luminous progress bar */
export function CyberMiniBar({pct, tone = 'cyan'}: {pct: number; tone?: 'cyan' | 'red' | 'ok'}) {
  const w = clampPct(pct);
  const fill = tone === 'red' ? '#fb7185' : tone === 'ok' ? '#34d399' : '#38bdf8';
  return (
    <svg className="lg-mini-bar" viewBox="0 0 120 6" preserveAspectRatio="none" aria-hidden="true">
      <rect width="120" height="6" rx="3" fill="rgba(255,255,255,0.08)" />
      <rect width={Math.max(3, (120 * w) / 100)} height="6" rx="3" fill={fill} />
    </svg>
  );
}

/**
 * Floating bottom Spatial Liquid Glass dock built with real WebGL2 GlassButtonGroup.
 * Icons reveal their English label on hover/focus as the shared glass lens swells.
 */
export function CyberDock({
  tab,
  onTab,
  editHud,
  onEditHud,
  onPalette,
  onLaunch,
  tasksCount,
  logCount,
}: {
  tab: 'chat' | 'tasks' | 'log';
  onTab: (next: 'chat' | 'tasks' | 'log') => void;
  editHud: boolean;
  onEditHud: () => void;
  onPalette: () => void;
  onLaunch: (tool: 'browser' | 'terminal') => void;
  tasksCount: number;
  logCount: number;
}) {
  return (
    <nav className="lg-dock-wrap" aria-label="Quick dock">
      <GlassButtonGroup
        size="md"
        material="clear"
        tint={0.34}
        tempo="quick"
        aria-label="Workspace dock"
      >
        <GlassButtonGroupItem
          reveal="Chat"
          aria-label="Chat (Alt+1)"
          aria-pressed={tab === 'chat'}
          className={tab === 'chat' ? 'text-sky-300' : ''}
          onClick={() => onTab('chat')}
        >
          <MessageSquare size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>

        <GlassButtonGroupItem
          reveal={tasksCount > 0 ? `Tasks (${tasksCount})` : 'Tasks'}
          aria-label="Tasks (Alt+2)"
          aria-pressed={tab === 'tasks'}
          className={tab === 'tasks' ? 'text-sky-300' : ''}
          onClick={() => onTab('tasks')}
        >
          <CheckSquare size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>

        <GlassButtonGroupItem
          reveal={logCount > 0 ? `Pilot Log (${logCount})` : 'Pilot Log'}
          aria-label="Pilot Log (Alt+3)"
          aria-pressed={tab === 'log'}
          className={tab === 'log' ? 'text-sky-300' : ''}
          onClick={() => onTab('log')}
        >
          <BookOpen size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>

        <GlassButtonGroupSeparator />

        <GlassButtonGroupItem
          reveal="Browser"
          aria-label="Open browser"
          onClick={() => onLaunch('browser')}
        >
          <Globe size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>

        <GlassButtonGroupItem
          reveal="Terminal"
          aria-label="Open terminal"
          onClick={() => onLaunch('terminal')}
        >
          <Terminal size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>

        <GlassButtonGroupSeparator />

        <GlassButtonGroupItem
          reveal={editHud ? 'Done' : 'Edit HUD'}
          aria-label="Edit HUD layout (Ctrl+E)"
          aria-pressed={editHud}
          className={editHud ? 'text-amber-300' : ''}
          onClick={onEditHud}
        >
          <SlidersHorizontal size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>

        <GlassButtonGroupItem
          reveal="Commands"
          aria-label="Command palette (Ctrl+K)"
          onClick={onPalette}
        >
          <Command size={16} strokeWidth={1.9} />
        </GlassButtonGroupItem>
      </GlassButtonGroup>
    </nav>
  );
}
