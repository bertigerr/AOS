import {ReactNode} from 'react';
import {
  BookOpen, CheckSquare, Command, Globe, MessageSquare, Sliders, Terminal,
} from 'lucide-react';
import {HostResources, PanelSize} from '../bridge';
import {DesktopPerf} from '../telemetry';

function clampPct(v: number | null | undefined): number {
  if (typeof v !== 'number' || Number.isNaN(v)) return 0;
  return Math.max(0, Math.min(100, v));
}

/**
 * CyberArch-Shell signature SVG system gauges:
 * - Chamfered hex core/FPS badge (#55deff)
 * - Diagonal-cut CPU bar with subtle scanlines (#ff2a3a / #fc7173)
 * - Stepped notched RAM cells (CyberArch RAMP polygons in #55deff)
 * - Skewed parallelogram Disk headroom rail (#50f096 / amber / red)
 */
export function CyberSystemGauges({
  resources,
  perf,
  size,
  logPath,
}: {
  resources?: HostResources;
  perf: DesktopPerf;
  size: PanelSize;
  logPath?: string;
}) {
  const cpu = clampPct(resources?.cpu_pct);
  const mem = clampPct(resources?.mem_pct);
  const disk = clampPct(resources?.disk_pct);

  const barX = 64;
  const barW = 248;
  const cpuFillW = Math.max(0, (barW * cpu) / 100);
  const cpuEnd = barX + cpuFillW;
  const ch = 12;
  const cpuY = 18;
  const cpuH = 16;

  // Clip CPU fill polygon cleanly to the chamfered bottom-right corner
  const cpuFillPoints =
    cpuEnd <= barX + barW - ch
      ? `${barX},${cpuY} ${cpuEnd},${cpuY} ${cpuEnd},${cpuY + cpuH} ${barX},${cpuY + cpuH}`
      : `${barX},${cpuY} ${cpuEnd},${cpuY} ${cpuEnd},${cpuY + cpuH * 0.5 + (cpuH * 0.5 * (barX + barW - cpuEnd)) / ch} ${barX + barW - ch},${cpuY + cpuH} ${barX},${cpuY + cpuH}`;

  // CyberArch RAMP notched RAM teeth
  const ramSlots = 18;
  const litRam = Math.round((mem / 100) * ramSlots);
  const slotW = 8.4;
  const slotGap = 2.2;
  const ramY = 44;
  const ramH = 14;

  // Slanted Disk bar
  const diskX = 10;
  const diskW = 286;
  const diskY = 74;
  const diskH = 7;
  const diskSkew = 5;
  const diskEnd = diskX + (diskW * disk) / 100;
  const diskColor = disk >= 90 ? '#ff2a3a' : disk >= 75 ? '#ffb224' : '#50f096';

  const badgeVal = perf.fps !== null ? String(perf.fps) : String(resources?.cores ?? '--');
  const badgeSub = perf.fps !== null ? 'FPS' : 'CPU';

  return (
    <div className={`cyber-svg-gauges size-${size}`}>
      <svg
        viewBox="0 0 380 96"
        className="cyber-monitors-svg"
        role="img"
        aria-label={`CPU ${Math.round(cpu)}%, RAM ${Math.round(mem)}%, Disk ${Math.round(disk)}%`}
      >
        <defs>
          <pattern id="cyber-scan" width="4" height="3" patternUnits="userSpaceOnUse">
            <rect x="0" y="0" width="4" height="1" fill="rgba(255,255,255,0.09)"/>
          </pattern>
        </defs>

        {/* Chamfered Hex Badge (FPS / Cores) */}
        <polygon
          points="8,10 54,10 54,58 22,58 8,40"
          fill="rgba(4,14,20,0.68)"
          stroke="#55deff"
          strokeWidth="1.4"
        />
        <text x="31" y="36" textAnchor="middle" className="svg-badge-num">{badgeVal}</text>
        <text x="31" y="50" textAnchor="middle" className="svg-badge-sub">{badgeSub}</text>

        {/* Top hairline micro-bar: CPU Load */}
        <text x={barX} y="12" className="svg-kicker">CPU · {resources?.cores ?? '…'}C</text>
        <text x="372" y="12" textAnchor="end" className="svg-kicker-dim">
          {resources?.load_1m !== null && resources ? `LOAD ${resources.load_1m}` : 'HOST'}
        </text>

        {/* Chamfered CPU Track + Neon Fill */}
        <polygon
          points={`${barX},${cpuY} ${barX + barW},${cpuY} ${barX + barW},${cpuY + cpuH * 0.5} ${barX + barW - ch},${cpuY + cpuH} ${barX},${cpuY + cpuH}`}
          fill="rgba(120, 36, 40, 0.36)"
          stroke="rgba(255, 42, 58, 0.32)"
          strokeWidth="0.8"
        />
        {cpuFillW > 0.5 && (
          <>
            <polygon points={cpuFillPoints} fill={cpu >= 85 ? '#ff2a3a' : '#fc616c'}/>
            <polygon points={cpuFillPoints} fill="url(#cyber-scan)"/>
          </>
        )}
        <text x="372" y="34" textAnchor="end" className="svg-val-hot">
          {resources?.cpu_pct !== null && resources?.cpu_pct !== undefined ? `${Math.round(cpu)}%` : 'N/A'}
        </text>

        {/* Notched CyberArch RAM Cells */}
        {Array.from({length: ramSlots}, (_, i) => {
          const sx = barX + i * (slotW + slotGap);
          const pts = [
            [sx + slotW * 0.62, ramY],
            [sx + slotW, ramY],
            [sx + slotW, ramY + ramH * 0.86],
            [sx + slotW * 0.62, ramY + ramH],
            [sx + slotW * 0.25, ramY + ramH],
            [sx + slotW * 0.25, ramY + ramH * 0.5],
            [sx, ramY + ramH * 0.5],
            [sx, ramY],
          ]
            .map(([px, py]) => `${px.toFixed(1)},${py.toFixed(1)}`)
            .join(' ');
          return (
            <polygon
              key={i}
              points={pts}
              fill={i < litRam ? '#55deff' : 'rgba(85, 222, 255, 0.14)'}
            />
          );
        })}
        <text x="372" y="56" textAnchor="end" className="svg-val-cyan">
          {resources?.mem_used_gb !== null && resources?.mem_total_gb !== null && resources
            ? `${resources.mem_used_gb}/${resources.mem_total_gb}G`
            : 'RAM N/A'}
        </text>

        {/* Slanted Parallelogram Disk Rail */}
        <polygon
          points={`${diskX},${diskY} ${diskX + diskW},${diskY} ${diskX + diskW + diskSkew},${diskY + diskH} ${diskX + diskSkew},${diskY + diskH}`}
          fill="rgba(80, 240, 150, 0.12)"
          stroke="rgba(80, 240, 150, 0.36)"
          strokeWidth="0.9"
        />
        {disk > 0.5 && (
          <polygon
            points={`${diskX},${diskY} ${diskEnd},${diskY} ${diskEnd + diskSkew},${diskY + diskH} ${diskX + diskSkew},${diskY + diskH}`}
            fill={diskColor}
          />
        )}
        <text x="372" y="81" textAnchor="end" className="svg-val-muted">
          {resources?.disk_free_gb !== null && resources ? `${resources.disk_free_gb}G FREE` : 'DISK'}
        </text>
      </svg>

      {/* Whisper-thin hairline telemetry readout (no boxes) */}
      <div className="cyber-telem-line" aria-label="Телеметрия Desktop">
        <span><em>UI</em> {perf.renderer.toUpperCase()}</span>
        <span><em>IPC</em> {perf.lastIpcMs !== null ? `${perf.lastIpcMs}ms` : '…'}</span>
        {size !== 's' && <span><em>BOOT</em> {perf.bootMs !== null ? `${perf.bootMs}ms` : '…'}</span>}
        <span className="telem-ok" title={logPath || 'logs/desktop-telemetry.jsonl'}>● LOG</span>
      </div>
    </div>
  );
}

/**
 * CyberArch-Shell SVG Context Window & Epoch Gauge for the LLM & Core plugin.
 */
export function CyberContextGauge({
  epochId,
  ctxPct,
  kvHitPct,
  warn,
}: {
  epochId: number;
  ctxPct: number;
  kvHitPct: number | null;
  warn: boolean;
}) {
  const pct = clampPct(ctxPct);
  const kv = kvHitPct === null ? null : clampPct(kvHitPct);
  const barX = 56;
  const barW = 248;
  const ch = 10;
  const y = 14;
  const h = 14;
  const end = barX + (barW * pct) / 100;
  const fillPts =
    end <= barX + barW - ch
      ? `${barX},${y} ${end},${y} ${end},${y + h} ${barX},${y + h}`
      : `${barX},${y} ${end},${y} ${end},${y + h * 0.5 + (h * 0.5 * (barX + barW - end)) / ch} ${barX + barW - ch},${y + h} ${barX},${y + h}`;

  const kvSlots = 16;
  const kvLit = kv === null ? 0 : Math.round((kv / 100) * kvSlots);

  return (
    <svg
      viewBox="0 0 380 62"
      className="cyber-ctx-svg"
      role="img"
      aria-label={`Epoch ${epochId}, Context ${Math.round(pct)}%`}
    >
      {/* Chamfered Epoch Badge */}
      <polygon
        points="4,8 46,8 46,52 16,52 4,38"
        fill="rgba(4,14,20,0.65)"
        stroke={warn ? '#ff2a3a' : '#55deff'}
        strokeWidth="1.3"
      />
      <text x="25" y="31" textAnchor="middle" className="svg-badge-num">#{epochId}</text>
      <text x="25" y="45" textAnchor="middle" className="svg-badge-sub">EP</text>

      {/* Context label & chamfered bar */}
      <text x={barX} y="10" className="svg-kicker">CONTEXT WINDOW</text>
      <polygon
        points={`${barX},${y} ${barX + barW},${y} ${barX + barW},${y + h * 0.5} ${barX + barW - ch},${y + h} ${barX},${y + h}`}
        fill="rgba(255, 42, 58, 0.14)"
        stroke="rgba(255, 42, 58, 0.28)"
        strokeWidth="0.8"
      />
      {pct > 0.5 && (
        <polygon points={fillPts} fill={warn ? '#ff2a3a' : '#55deff'}/>
      )}
      <text x="374" y="27" textAnchor="end" className={warn ? 'svg-val-hot' : 'svg-val-cyan'}>
        {Math.round(pct)}%
      </text>

      {/* KV Hit notched rail */}
      <text x={barX} y="41" className="svg-kicker-dim">KV CACHE HIT</text>
      {Array.from({length: kvSlots}, (_, i) => {
        const sx = barX + i * 11;
        return (
          <polygon
            key={i}
            points={`${sx},46 ${sx + 8},46 ${sx + 6.5},52 ${sx - 1.5},52`}
            fill={kv !== null && i < kvLit ? '#50f096' : 'rgba(85, 222, 255, 0.14)'}
          />
        );
      })}
      <text x="374" y="53" textAnchor="end" className="svg-val-muted">
        {kv === null ? 'N/A' : `${Math.round(kv)}%`}
      </text>
    </svg>
  );
}

/**
 * Minimalist custom SVG thin progress hairline (replaces bulky segmented HTML divs).
 */
export function CyberMiniBar({pct, accent = 'cyan'}: {pct: number; accent?: 'cyan' | 'red' | 'green'}) {
  const clamped = clampPct(pct);
  const color = accent === 'red' ? '#ff2a3a' : accent === 'green' ? '#50f096' : '#55deff';
  const fillW = (240 * clamped) / 100;
  return (
    <svg viewBox="0 0 244 8" className="cyber-minibar-svg" aria-hidden="true">
      <polygon points="2,1 244,1 241,7 0,7" fill="rgba(255,255,255,0.08)"/>
      {fillW > 0.5 && (
        <polygon points={`2,1 ${fillW + 2},1 ${fillW},7 0,7`} fill={color}/>
      )}
    </svg>
  );
}

type DockTileProps = {
  icon: ReactNode;
  label: string;
  hotkey?: string;
  active?: boolean;
  badge?: string;
  accent?: 'cyan' | 'red';
  title: string;
  onClick: () => void;
};

/**
 * CyberArch-Shell notched bottom dock tile (derived from dock.ts horizSlotFrame).
 */
function CyberDockTile({icon, label, hotkey, active, badge, accent = 'cyan', title, onClick}: DockTileProps) {
  return (
    <button
      type="button"
      className={`cyber-dock-tile ${active ? 'active' : ''} accent-${accent}`}
      title={title}
      aria-label={title}
      aria-pressed={active}
      onClick={onClick}
    >
      <svg className="dock-frame-svg" viewBox="0 0 64 52" preserveAspectRatio="none" aria-hidden="true">
        {/* CyberArch horizSlotFrame geometry: top notch + right chamfer + bottom-left bevel */}
        <polygon
          className="dock-poly"
          points="1,1 20,1 23,3.5 41,3.5 44,1 63,1 63,38 59,42 59,51 6,51 1,46"
        />
      </svg>
      {hotkey && <span className="dock-key">{hotkey}</span>}
      {badge && <span className="dock-badge">{badge}</span>}
      <span className="dock-ico">{icon}</span>
      <span className="dock-lbl">{label}</span>
    </button>
  );
}

export function CyberDock({
  activeTab,
  openTasksCount,
  teamUnread,
  logCount,
  editHud,
  onSelectTab,
  onLaunchTool,
  onToggleEditHud,
  onOpenCommands,
}: {
  activeTab: 'chat' | 'tasks' | 'log';
  openTasksCount: number;
  teamUnread: number;
  logCount: number;
  editHud: boolean;
  onSelectTab: (tab: 'chat' | 'tasks' | 'log') => void;
  onLaunchTool: (tool: 'browser' | 'terminal') => void;
  onToggleEditHud: () => void;
  onOpenCommands: () => void;
}) {
  return (
    <nav className="cyber-dock" aria-label="Панель быстрого доступа">
      <CyberDockTile
        icon={<MessageSquare size={16}/>}
        label="CHAT"
        hotkey="1"
        active={activeTab === 'chat'}
        title="Диалог с Entity (Alt+1)"
        onClick={() => onSelectTab('chat')}
      />
      <CyberDockTile
        icon={<CheckSquare size={16}/>}
        label="TASKS"
        hotkey="2"
        active={activeTab === 'tasks'}
        badge={teamUnread > 0 ? `+${teamUnread}` : openTasksCount > 0 ? String(openTasksCount) : undefined}
        title="Задачи Solo и командного репо (Alt+2)"
        onClick={() => onSelectTab('tasks')}
      />
      <CyberDockTile
        icon={<BookOpen size={16}/>}
        label="LOG"
        hotkey="3"
        active={activeTab === 'log'}
        badge={logCount > 0 ? String(logCount) : undefined}
        title="PILOT LOG — журнал идей и проблем (Alt+3)"
        onClick={() => onSelectTab('log')}
      />
      <span className="dock-sep" aria-hidden="true"/>
      <CyberDockTile
        icon={<Globe size={16}/>}
        label="WEB"
        title="Открыть браузер"
        onClick={() => onLaunchTool('browser')}
      />
      <CyberDockTile
        icon={<Terminal size={16}/>}
        label="TERM"
        title="Открыть терминал"
        onClick={() => onLaunchTool('terminal')}
      />
      <span className="dock-sep" aria-hidden="true"/>
      <CyberDockTile
        icon={<Sliders size={16}/>}
        label="HUD"
        hotkey="E"
        active={editHud}
        accent="red"
        title="Режим редактирования HUD (Ctrl+E)"
        onClick={onToggleEditHud}
      />
      <CyberDockTile
        icon={<Command size={16}/>}
        label="CMD"
        hotkey="K"
        title="Палитра команд (Ctrl+K)"
        onClick={onOpenCommands}
      />
    </nav>
  );
}
