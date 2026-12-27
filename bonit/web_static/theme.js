'use strict';

const appearance = (() => {
  const root = document.documentElement;
  const dark = matchMedia('(prefers-color-scheme: dark)');
  const system = () => dark.matches ? 'graphite' : 'light';
  const options = {
    mail: [['table','Таблица писем'],['list','Список писем'],['bottom','Письмо снизу']],
    coverage: [['matrix','Матрица'],['cards','Карточки'],['register','Реестр']],
  };
  const defaults = {mail:'table', coverage:'matrix', theme:'light'};
  let key = '', prefs = {...defaults};
  function validTheme(v) {
    return ['light','graphite','midnight','pine','system'].includes(v) ? v : 'light';
  }
  try { defaults.theme = prefs.theme = validTheme(localStorage.getItem('bonit-theme')); } catch {}
  function apply() {
    root.dataset.theme = prefs.theme === 'system' ? system() : prefs.theme;
    root.dataset.density = prefs.mail === 'bottom' ? 'compact' : 'regular';
    root.dataset.mail = prefs.mail;
    root.dataset.coverage = prefs.coverage;
    const swatch = document.getElementById('system-swatch');
    if (swatch) swatch.dataset.theme = system();
    for (const radio of document.querySelectorAll('#theme-dialog input[type=radio]')) {
      radio.checked = prefs[radio.name] === radio.value;
    }
  }
  function change(values) {
    if (values.mail) delete prefs.files;
    Object.assign(prefs,values);
    apply();
    try { localStorage.setItem(key,JSON.stringify(prefs)); } catch {}
    window.dispatchEvent(new Event('bonit-layout'));
  }
  function init(user) {
    key = 'bonit-display:'+user;
    const picker = document.getElementById('theme-dialog');
    for (const [name,items] of Object.entries(options)) {
      const field = picker.querySelector('[data-options="'+name+'"]');
      for (const [value,label] of items) {
        const sample =
          `<span aria-hidden="true" class="sample ${value}"><i></i><i></i><i></i></span>`;
        field.insertAdjacentHTML('beforeend',`<label class="layout-choice"><input type="radio" name="${name}" value="${value}">${sample}<span>${label}</span></label>`);
      }
    }
    function read() {
      let saved;
      try { saved = JSON.parse(localStorage.getItem(key)); } catch {}
      prefs={...defaults};
      for (const [name,items] of Object.entries(options)) {
        if (items.some(([v])=>v===saved?.[name])) prefs[name]=saved[name];
      }
      if (['list','table'].includes(saved?.files)) prefs.files=saved.files;
      if (saved?.theme) prefs.theme=validTheme(saved.theme);
      apply();
      window.dispatchEvent(new Event('bonit-layout'));
    }
    read();
    window.addEventListener('storage',e=>{ if(e.key===key || e.key===null) read(); });
    document.getElementById('theme-toggle').onclick=()=>picker.showModal();
    picker.onchange=e=>change({[e.target.name]:e.target.value});
    picker.querySelector('#display-reset').onclick=()=>change(defaults);
  }
  apply();
  dark.addEventListener('change',apply);
  return {init,change,get value(){return prefs;}};
})();
