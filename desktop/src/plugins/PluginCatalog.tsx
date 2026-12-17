import {Layers, Plus, RotateCcw, Sliders, Trash2, X} from 'lucide-react';
import {CockpitSettings, DEFAULT_COCKPIT, PluginId, WingSide} from '../bridge';
import {PLUGINS} from './registry';

type Props = {
  open: boolean;
  defaultTargetSide: WingSide;
  cockpit: CockpitSettings;
  onChange: (next: CockpitSettings) => void;
  onAddPlugin: (id: PluginId, side: WingSide) => void;
  onRemovePlugin: (id: PluginId) => void;
  onClose: () => void;
};

export function PluginCatalog({
  open, defaultTargetSide, cockpit, onChange, onAddPlugin, onRemovePlugin, onClose,
}: Props) {
  if (!open) return null;
  const activeMap = new Map(cockpit.panels.map(p => [p.id, p]));

  return (
    <div className="hud-modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="hud-modal catalog-modal"
        role="dialog"
        aria-modal="true"
        aria-label="Кокпит пилота: плагины и настройки HUD"
        onClick={e => e.stopPropagation()}
      >
        <div className="hud-modal-head">
          <h2><Layers size={15}/> COCKPIT // ПЛАГИНЫ И HUD</h2>
          <button type="button" className="hairline-btn icon" aria-label="Закрыть" onClick={onClose}><X size={15}/></button>
        </div>

        <div className="hud-modal-group">
          <small><Sliders size={11}/> КАМЕРА И КАНАЛЫ</small>
          <div className="settings-trio">
            <label className="hud-switch-row compact">
              <span><b>Плавная камера</b><small>Инерционное скольжение к краям</small></span>
              <input
                type="checkbox"
                checked={cockpit.edgePan}
                onChange={() => onChange({...cockpit, edgePan: !cockpit.edgePan})}
              />
            </label>
            <label className="hud-switch-row compact">
              <span><b>Перспектива крыльев</b><small>Лёгкий 3D-разворот боковых модулей</small></span>
              <input
                type="checkbox"
                checked={cockpit.tiltWings}
                onChange={() => onChange({...cockpit, tiltWings: !cockpit.tiltWings})}
              />
            </label>
            <label className="hud-switch-row compact">
              <span><b>Mirror to TG</b><small>Дублировать диалог Desktop в Telegram</small></span>
              <input
                type="checkbox"
                checked={cockpit.mirrorToTelegram}
                onChange={() => onChange({...cockpit, mirrorToTelegram: !cockpit.mirrorToTelegram})}
              />
            </label>
          </div>
        </div>

        <div className="hud-modal-group">
          <small>ДОСТУПНЫЕ HUD-МОДУЛИ ({cockpit.panels.length} / {PLUGINS.length} АКТИВНО) · В РЕЖИМЕ EDIT HUD ПЕРЕТАСКИВАЙТЕ И МЕНЯЙТЕ S/M/L</small>
          <div className="plugin-grid">
            {PLUGINS.map(spec => {
              const placed = activeMap.get(spec.id);
              return (
                <div className={`plugin-tile ${placed ? 'installed' : ''}`} key={spec.id}>
                  <div className="plugin-tile-head">
                    <b><i>{spec.code}</i> {spec.icon} {spec.title}</b>
                    <span className="plugin-cat">{spec.category}</span>
                  </div>
                  <p>{spec.description}</p>
                  <div className="plugin-tile-foot">
                    {placed ? (
                      <>
                        <span className="placed-badge">
                          {placed.side === 'left' ? '◀ ЛЕВОЕ КРЫЛО' : 'ПРАВОЕ КРЫЛО ▶'} · {placed.size.toUpperCase()}
                        </span>
                        <button
                          type="button"
                          className="mini-action danger"
                          onClick={() => onRemovePlugin(spec.id)}
                        >
                          <Trash2 size={11}/> Убрать
                        </button>
                      </>
                    ) : (
                      <div className="add-pair">
                        <button
                          type="button"
                          className={`mini-action ${defaultTargetSide === 'left' ? 'accent' : ''}`}
                          onClick={() => onAddPlugin(spec.id, 'left')}
                        >
                          <Plus size={11}/> Влево
                        </button>
                        <button
                          type="button"
                          className={`mini-action ${defaultTargetSide === 'right' ? 'accent' : ''}`}
                          onClick={() => onAddPlugin(spec.id, 'right')}
                        >
                          <Plus size={11}/> Вправо
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        <div className="hud-modal-foot">
          <button type="button" className="hairline-btn" onClick={() => onChange(structuredClone(DEFAULT_COCKPIT))}>
            <RotateCcw size={12}/> Сбросить кокпит
          </button>
          <button type="button" className="hairline-btn active" onClick={onClose}>Готово</button>
        </div>
      </section>
    </div>
  );
}
