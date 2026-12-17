/// <reference types="vite/client" />
const themes = ['cyberpunk', 'iris-light', 'iris-dark'] as const;
const family = import.meta.env.MODE === 'private' && import.meta.env.VITE_THEME_FAMILY || 'iris';
const key = 'esquadra-theme';
const root = document.documentElement;

function restoreTheme() {
  try {
    const saved = localStorage.getItem(key);
    return themes.find(theme => theme === saved) ?? themes[0];
  } catch {
    return themes[0];
  }
}

root.dataset.theme = restoreTheme();

export function ThemePicker() {
  return <label className="theme-picker">
    <span>Тема интерфейса</span>
    <select defaultValue={root.dataset.theme} onChange={event => {
      const theme = event.currentTarget.value;
      root.dataset.theme = theme;
      try { localStorage.setItem(key, theme); } catch { /* Session-only if storage is unavailable. */ }
    }}>
      {themes.map(theme => <option key={theme} value={theme}>{theme.replace(/^iris-/, `${family}-`)}</option>)}
    </select>
  </label>;
}
