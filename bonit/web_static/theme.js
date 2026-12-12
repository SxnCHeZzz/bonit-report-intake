'use strict';

(() => {
  const key = 'bonit-theme';
  const themes = new Set(['light', 'graphite', 'midnight', 'pine', 'system']);
  const systemDark = matchMedia('(prefers-color-scheme: dark)');
  const systemTheme = () => systemDark.matches ? 'graphite' : 'light';
  const validTheme = (value) => themes.has(value) ? value : 'light';
  let choice = 'light';

  try { choice = validTheme(localStorage.getItem(key)); } catch {}

  function applyTheme() {
    document.documentElement.dataset.theme = choice === 'system' ? systemTheme() : choice;
    const swatch = document.getElementById('system-swatch');
    if (swatch) swatch.dataset.theme = systemTheme();
    const selected = document.querySelector(`#theme-dialog input[value="${choice}"]`);
    if (selected) selected.checked = true;
  }

  applyTheme();
  systemDark.addEventListener('change', applyTheme);
  window.addEventListener('storage', (event) => {
    if (event.key === key || event.key === null) {
      choice = validTheme(event.newValue);
      applyTheme();
    }
  });

  document.addEventListener('DOMContentLoaded', () => {
    const picker = document.getElementById('theme-dialog');
    const toggle = document.getElementById('theme-toggle');
    applyTheme();
    toggle.addEventListener('click', () => {
      picker.showModal();
      picker.querySelector('input:checked').focus();
    });
    picker.addEventListener('change', (event) => {
      choice = validTheme(event.target.value);
      applyTheme();
      try { localStorage.setItem(key, choice); } catch {}
    });
  }, { once: true });
})();
