import {RotateCcw, Sliders, X} from 'lucide-react';
import {DEFAULT_HUD, HudSettings, HudWidgetKey} from '../bridge';

const WIDGET_LABELS: [HudWidgetKey, string, string][] = [
  ['clock', 'Локальные часы и статус связи', 'Левый сектор'],
  ['search', 'Поиск и навигация по истории', 'Левый сектор'],
  ['note', 'PILOT LOG (быстрый журнал)', 'Левый сектор'],
  ['mounts', 'Смонтированные Workbenches', 'Левый сектор'],
  ['vitals', 'Телеметрия ядра (Epoch, Context, KV Hit)', 'Правый сектор'],
  ['workers', 'Активные воркеры (proc_table)', 'Правый сектор'],
  ['tasks', 'Задачи (Solo / Team) и Task Cards ядра', 'Правый сектор'],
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
        aria-label="Настройка HUD и камеры"
        onClick={e => e.stopPropagation()}
      >
        <div className="hud-modal-head">
          <h2><Sliders size={16}/> HUD // КАМЕРА И ВИДЖЕТЫ</h2>
          <button type="button" className="hud-btn icon" aria-label="Закрыть" onClick={onClose}><X size={16}/></button>
        </div>

        <div className="hud-modal-group">
          <small>КАМЕРА И КАНАЛЫ</small>
          <label className="hud-switch-row">
            <span>
              <b>Mirror to TG (дублировать диалог в Telegram)</b>
              <small>После каждого ответа на мониторе отправляет ваш вопрос и ответ Entity в ваш Telegram-чат (если Telegram включён в kernel.toml).</small>
            </span>
            <input
              type="checkbox"
              checked={settings.mirrorToTelegram}
              onChange={() => onChange({...settings, mirrorToTelegram: !settings.mirrorToTelegram})}
            />
          </label>
          <label className="hud-switch-row">
            <span>
              <b>Сдвиг камеры от краёв экрана</b>
              <small>При приближении курсора к левому или правому краю камера плавно сдвигается к крылу.</small>
            </span>
            <input
              type="checkbox"
              checked={settings.edgePan}
              onChange={() => onChange({...settings, edgePan: !settings.edgePan})}
            />
          </label>
          <label className="hud-switch-row">
            <span>
              <b>Парящий 3D-параллакс HUD</b>
              <small>Лёгкий наклон панелей вслед за курсором для ощущения парящего визора.</small>
            </span>
            <input
              type="checkbox"
              checked={settings.parallax}
              onChange={() => onChange({...settings, parallax: !settings.parallax})}
            />
          </label>
        </div>

        <div className="hud-modal-group">
          <small>ВИДЖЕТЫ НА ПАНЕЛЯХ</small>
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
            <RotateCcw size={13}/> Сбросить
          </button>
          <button type="button" className="hud-btn primary" onClick={onClose}>Готово</button>
        </div>
      </section>
    </div>
  );
}
