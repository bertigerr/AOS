import {RotateCcw, Sliders, X} from 'lucide-react';
import {DEFAULT_HUD, HudSettings, HudWidgetKey} from '../bridge';

const WIDGET_LABELS: [HudWidgetKey, string, string][] = [
  ['clock', 'Local clock & link status', 'Left sector'],
  ['search', 'History search & navigation', 'Left sector'],
  ['note', 'PILOT LOG (quick journal)', 'Left sector'],
  ['mounts', 'Mounted Workbenches', 'Left sector'],
  ['vitals', 'Kernel telemetry (Epoch, Context, KV Hit)', 'Right sector'],
  ['workers', 'Active workers (proc_table)', 'Right sector'],
  ['tasks', 'Tasks (Solo / Team) & kernel Task Cards', 'Right sector'],
];

type Props = {
  open: boolean;
  settings: HudSettings;
  onChange: (next: HudSettings) => void;
  onClose: () => void;
};

export function CustomizeHud({open, settings, onChange, onClose}: Props) {
  if (!open) return null;
  const toggleWidget = (key: HudWidgetKey) =>
    onChange({...settings, widgets: {...settings.widgets, [key]: !settings.widgets[key]}});

  return (
    <div className="hud-modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="hud-modal"
        role="dialog"
        aria-modal="true"
        aria-label="HUD and camera settings"
        onClick={e => e.stopPropagation()}
      >
        <div className="hud-modal-head">
          <h2><Sliders size={16}/> HUD // CAMERA &amp; WIDGETS</h2>
          <button type="button" className="hud-btn icon" aria-label="Close" onClick={onClose}><X size={16}/></button>
        </div>

        <div className="hud-modal-group">
          <small>CAMERA &amp; CHANNELS</small>
          <label className="hud-switch-row">
            <span>
              <b>Mirror to TG (forward turns to Telegram)</b>
              <small>After each Desktop reply, sends your prompt and Entity reply to your authorized Telegram chat (if Telegram is enabled in kernel.toml).</small>
            </span>
            <input
              type="checkbox"
              checked={settings.mirrorToTelegram}
              onChange={() => onChange({...settings, mirrorToTelegram: !settings.mirrorToTelegram})}
            />
          </label>
          <label className="hud-switch-row">
            <span>
              <b>Edge camera panning</b>
              <small>Smoothly pans the HUD camera toward a side sector when the pointer nears the left or right edge.</small>
            </span>
            <input
              type="checkbox"
              checked={settings.edgePan}
              onChange={() => onChange({...settings, edgePan: !settings.edgePan})}
            />
          </label>
          <label className="hud-switch-row">
            <span>
              <b>Floating 3D HUD parallax</b>
              <small>Subtle visor-style panel tilt following the pointer.</small>
            </span>
            <input
              type="checkbox"
              checked={settings.parallax}
              onChange={() => onChange({...settings, parallax: !settings.parallax})}
            />
          </label>
        </div>

        <div className="hud-modal-group">
          <small>PANEL WIDGETS</small>
          {WIDGET_LABELS.map(([key, title, sector]) => (
            <label className="hud-switch-row compact" key={key}>
              <span><b>{title}</b><small>{sector}</small></span>
              <input
                type="checkbox"
                checked={settings.widgets[key]}
                onChange={() => toggleWidget(key)}
              />
            </label>
          ))}
        </div>

        <div className="hud-modal-foot">
          <button type="button" className="hud-btn" onClick={() => onChange(structuredClone(DEFAULT_HUD))}>
            <RotateCcw size={13}/> Reset
          </button>
          <button type="button" className="hud-btn primary" onClick={onClose}>Done</button>
        </div>
      </section>
    </div>
  );
}
