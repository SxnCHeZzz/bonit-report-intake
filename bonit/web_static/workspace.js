'use strict';

const tabs = [];
const tablist = document.querySelector('#work-tabs');
const frames = document.querySelector('#work-frames');
const menu = document.querySelector('#work-new');
const confirmation = document.querySelector('#work-confirm');
const pages = { '/': 'Письма', '/completeness': 'Наполняемость', '/scans': 'Сканирование БД' };
const letterId = /^[a-f0-9]{32}$/;
let active;
let nextId = 0;
let discarded = false;
let confirmAction;

function route(href) {
  if (!URL.canParse(href, location.origin)) return null;
  const url = new URL(href, location.origin);
  return url.origin === location.origin && Object.hasOwn(pages, url.pathname) ? url : null;
}

function defaultTitle(url) {
  if (letterId.test(url.searchParams.get('letter') || '')) return 'Письмо';
  return url.searchParams.get('tab') === 'register' && url.pathname === '/scans' ? 'Племрегистр' : pages[url.pathname];
}

function updateTab(tab) {
  const { button, closer, title, dirty, saving } = tab;
  button.querySelector('.work-title').textContent = title;
  button.querySelector('.work-dirty').hidden = !dirty && !saving;
  button.title = [title, saving ? 'Сохранение' : dirty && 'Несохранённые изменения'].filter(Boolean).join(' · ');
  button.setAttribute('aria-label', button.title);
  closer.setAttribute('aria-label', 'Закрыть вкладку «' + title + '»');
  closer.disabled = saving;
}

function activate(tab, focus = false) {
  active = tab;
  for (const item of tabs) {
    const current = item === tab;
    item.frame.hidden = !current;
    item.button.tabIndex = current ? 0 : -1;
    item.closer.tabIndex = current ? 0 : -1;
    item.button.setAttribute('aria-selected', String(current));
  }
  updateTab(tab);
  if (focus) tab.button.focus();
  tab.item.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}

function open(href, title, { focus = true, reuse = true } = {}) {
  const url = route(href);
  if (!url) return;
  const existing = reuse && tabs.find(tab => tab.url.href === url.href);
  if (existing) return activate(existing, focus);
  const id = ++nextId;
  const frame = document.createElement('iframe');
  frame.id = 'work-panel-' + id;
  frame.title = defaultTitle(url);
  frame.src = url.href;
  frame.setAttribute('role', 'tabpanel');
  frame.setAttribute('aria-labelledby', 'work-tab-' + id);
  const button = document.createElement('button');
  button.id = 'work-tab-' + id;
  button.type = 'button';
  button.setAttribute('role', 'tab');
  button.setAttribute('aria-controls', frame.id);
  const label = document.createElement('span');
  label.className = 'work-title';
  const dirtyDot = document.createElement('span');
  dirtyDot.className = 'work-dirty';
  dirtyDot.setAttribute('aria-hidden', 'true');
  button.append(label, dirtyDot);
  const item = document.createElement('div');
  item.className = 'work-tab';
  item.setAttribute('role', 'presentation');
  const closer = document.createElement('button');
  closer.className = 'work-tab-close';
  closer.type = 'button';
  closer.textContent = '×';
  item.append(button, closer);
  const tab = { frame, item, button, closer, url, title: title || defaultTitle(url), dirty: false, saving: false };
  tabs.push(tab);
  button.onclick = () => activate(tab, true);
  closer.onclick = () => close(tab);
  item.addEventListener('auxclick', event => {
    if (event.button !== 1) return;
    event.preventDefault();
    close(tab);
  });
  tablist.append(item);
  frames.append(frame);
  activate(tab, focus);
}

function remove(tab) {
  const index = tabs.indexOf(tab);
  tabs.splice(index, 1);
  tab.frame.remove();
  tab.item.remove();
  if (tab !== active) {
    active.button.focus();
    return;
  }
  if (tabs.length) activate(tabs[Math.min(index, tabs.length - 1)], true);
  else open('/');
}

function confirmClose(message, save, action) {
  if (confirmation.open) return;
  confirmAction = action;
  confirmation.returnValue = 'cancel';
  document.querySelector('#work-confirm-text').textContent = message;
  document.querySelector('#work-save').hidden = !save;
  confirmation.showModal();
  confirmation.querySelector('[value=cancel]').focus();
}

confirmation.addEventListener('close', () => {
  const action = confirmAction;
  confirmAction = null;
  if (confirmation.returnValue !== 'cancel') action?.(confirmation.returnValue);
});

function close(tab) {
  if (tab.saving) return;
  if (!tab.dirty) return remove(tab);
  if (tab !== active) activate(tab, true);
  confirmClose(tab.title + '. Сохранить изменения перед закрытием?', true, choice => {
    if (choice === 'discard') return remove(tab);
    tab.closeAfterSave = true;
    const form = tab.frame.contentDocument.querySelector('#dialog[open] form');
    form?.requestSubmit();
    if (!tab.saving) tab.closeAfterSave = false;
  });
}

function find(source) {
  return tabs.find(tab => tab.frame.contentWindow === source);
}

function dirtyWork() {
  return tabs.some(tab => tab.dirty || tab.saving);
}

window.bonitWorkbench = {
  open,
  visible(source) {
    return active?.frame.contentWindow === source;
  },
  title(source, title) {
    const tab = find(source);
    if (!tab) return;
    tab.title = title;
    tab.frame.title = title;
    updateTab(tab);
  },
  draft(source, dirty, saving, saved = false) {
    const tab = find(source);
    if (!tab) return;
    tab.dirty = dirty;
    tab.saving = saving;
    updateTab(tab);
    if (tab.closeAfterSave && saved) return remove(tab);
    if (!saving) tab.closeAfterSave = false;
  },
  canLogout() {
    return !tabs.some(tab => tab.saving) && (!dirtyWork() || confirm('Выйти и сбросить несохранённые изменения во всех вкладках?'));
  },
  logout() {
    discarded = true;
    location.replace('/');
  },
};

menu.addEventListener('click', event => {
  const href = event.target.closest('[data-open]')?.dataset.open;
  if (!href) return;
  menu.open = false;
  open(href, undefined, { reuse: false });
});
menu.addEventListener('toggle', () => {
  if (!menu.open) return;
  menu.classList.toggle('align-end', menu.getBoundingClientRect().left + 188 > document.documentElement.clientWidth);
});
document.addEventListener('click', event => {
  if (!menu.contains(event.target)) menu.open = false;
});
menu.addEventListener('keydown', event => {
  if (event.key === 'Escape' && menu.open) {
    menu.open = false;
    menu.querySelector('summary').focus();
  }
});
tablist.addEventListener('keydown', event => {
  const index = tabs.findIndex(tab => tab.button === event.target);
  if (index < 0) return;
  const target = { ArrowLeft: (index + tabs.length - 1) % tabs.length, ArrowRight: (index + 1) % tabs.length,
    Home: 0, End: tabs.length - 1 }[event.key];
  if (target === undefined && event.key !== 'Delete') return;
  event.preventDefault();
  const tab = tabs[target ?? index];
  if (event.key === 'Delete') close(tab);
  else activate(tab, true);
});
document.querySelector('#work-exit').onclick = event => {
  if (!dirtyWork()) return;
  event.preventDefault();
  if (tabs.some(tab => tab.saving)) return;
  const href = event.currentTarget.href;
  confirmClose('При выходе будут закрыты все рабочие вкладки.', false, choice => {
    if (choice === 'discard') {
      discarded = true;
      location.assign(href);
    }
  });
};
window.addEventListener('beforeunload', event => {
  if (!discarded && dirtyWork()) {
    event.preventDefault();
    event.returnValue = true;
  }
});

const requested = new URLSearchParams(location.search).get('open');
open('/', undefined, { focus: false });
if (requested && route(requested)) open(requested, undefined, { focus: false });
