/// <reference types="vite/client" />
const themes = ['dark', 'light'] as const;
const preview = import.meta.env.MODE === 'private';
const key = 'esquadra-theme';
const root = document.documentElement;

function restoreTheme() {
  try {
    const saved = localStorage.getItem(key);
    return themes.find(theme => theme === saved) ?? 'dark';
  } catch {
    return 'dark';
  }
}

root.dataset.theme = preview ? restoreTheme() : 'dark';

export function ThemePicker({settings = false}: {settings?: boolean}) {
  if (!preview) return null;
  return (
    <label className="theme-picker">
      {settings ? 'Theme · applies immediately' : <span>Interface theme</span>}
      <select
        defaultValue={root.dataset.theme}
        onChange={event => {
          const theme = event.currentTarget.value;
          root.dataset.theme = theme;
          try { localStorage.setItem(key, theme); } catch { /* ignore */ }
        }}
      >
        {themes.map(theme => (
          <option key={theme} value={theme}>
            {theme === 'dark' ? 'Dark Liquid Glass' : 'Light Liquid Glass'}
          </option>
        ))}
      </select>
    </label>
  );
}
