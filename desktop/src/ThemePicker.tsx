/// <reference types="vite/client" />
const themes = ['cyberpunk', 'iris-light', 'iris-dark'] as const;
const preview = import.meta.env.MODE === 'private';
const family = import.meta.env.VITE_THEME_FAMILY || 'iris';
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

root.dataset.theme = preview ? restoreTheme() : 'cyberpunk';

export function ThemePicker({settings = false}: {settings?: boolean}) {
  if (!preview) return null;
  return <label className="theme-picker">
    {settings ? 'Theme · applies immediately' : <span>Тема интерфейса</span>}
    <select defaultValue={root.dataset.theme} onChange={event => {
      const theme = event.currentTarget.value;
      root.dataset.theme = theme;
      try { localStorage.setItem(key, theme); } catch { /* Session-only if storage is unavailable. */ }
    }}>
      {themes.map(theme => <option key={theme} value={theme}>{theme.replace(/^iris-/, `${family}-`)}</option>)}
    </select>
  </label>;
}
