'use strict';

const $ = (selector) => document.querySelector(selector);
const letterPanel = $('#letter');
const queue = $('#letters');
const workspace = $('.workspace');
const dialog = $('#dialog');
const picker = $('#picker');
const state = { inbox: [], letter: null, target: null, catalog: {}, selected: new Set(), mailStatus: '' };
const statusOptions = [['all', 'Все письма'], ['action', 'К обработке'], ['cloud', 'Ожидают файлы'], ['done', 'Обработаны']];
const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => entities[char]);
const option = (value, label, current) => `<option value="${esc(value)}" ${current === value ? 'selected' : ''}>${esc(label)}</option>`;
const button = (label, action, style = 'quiet', id = '') => `<button type="button" class="button ${style}" data-action="${action}" data-id="${esc(id)}">${esc(label)}</button>`;
const pill = (text, type = '') => `<span class="pill ${type}">${esc(text)}</span>`;
const field = (label, name, value = '', type = 'text') => `<label class="field">${esc(label)}<input name="${name}" type="${type}" value="${esc(value)}"></label>`;
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', day: 'numeric', month: 'short' });
const fullDateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', dateStyle: 'medium', timeStyle: 'short' });

function dateOf(row) {
  for (const value of [row.received, row.sent, row.registered.replace(' ', 'T') + 'Z']) {
    const date = new Date(value.replace(/^(\d+)-([A-Za-z]+)-(\d+) /, '$1 $2 $3 '));
    if (!Number.isNaN(date.getTime())) return date;
  }
  return null;
}

function displayDate(row, formatter) {
  const date = dateOf(row);
  return date ? formatter.format(date) : '';
}

function fileSize(size) {
  if (size >= 1048576) return `${(size / 1048576).toFixed(1)} МБ`;
  if (size >= 1024) return `${Math.round(size / 1024)} КБ`;
  return `${size} Б`;
}

async function request(path, data) {
  const config = data === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Bonit-Request': 'workspace' }, body: JSON.stringify(data),
  };
  const response = await fetch(path, config);
  const result = await response.json();
  if (response.status === 401 && path !== '/api/login' && !$('#application').hidden) location.reload();
  if (!response.ok) {
    const error = new Error(result.error);
    error.status = response.status;
    throw error;
  }
  return result;
}

let noticeTimer;
function notice(message, error = false, progress = null) {
  const element = $('#notice');
  clearTimeout(noticeTimer);
  element.hidden = false;
  element.classList.toggle('error', error);
  element.textContent = message;
  if (progress === null) {
    noticeTimer = setTimeout(() => { element.hidden = true; }, error ? 10000 : 4000);
  } else {
    const meter = document.createElement('progress');
    meter.max = 100;
    if (progress >= 0) meter.value = progress;
    element.append(meter);
  }
}

function matchesStatus(row, filter) {
  return filter === 'all' || (filter === 'action' ? row.status !== 'done' : row.status === filter);
}

function visibleLetters() {
  const query = $('#search').value.toLocaleLowerCase().trim().split(/\s+/);
  const filter = $('#status').value;
  const region = $('#region-filter').value;
  return state.inbox.filter((row) => matchesStatus(row, filter) && (region === 'all' || (row.region || 'unknown') === region)
    && query.every((term) => `${row.subject} ${row.sender} ${row.region_name}`.toLocaleLowerCase().includes(term)));
}

function renderQueue() {
  const previous = queue.scrollTop;
  const focusedLetter = document.activeElement?.dataset.action === 'letter' ? document.activeElement.dataset.id : '';
  const currentStatus = $('#status').value;
  $('#metrics').innerHTML = statusOptions.map(([filter, title]) => `<button type="button" class="metric" data-action="filter" data-id="${filter}" aria-pressed="${currentStatus === filter}"><span>${title}</span><strong>${state.inbox.filter((row) => matchesStatus(row, filter)).length}</strong></button>`).join('');
  const rows = visibleLetters();
  $('#queue-count').textContent = rows.length;
  queue.innerHTML = rows.length ? rows.map((row) => `
    <button class="letter-row" type="button" data-action="letter" data-id="${row.id}" aria-current="${state.target === row.id}">
      <span class="row-line"><strong class="subject">${esc(row.subject || 'Без темы')}</strong><span class="timestamp">${displayDate(row, dateFormatter)}</span></span>
      <span class="sender">${esc(row.sender || 'Отправитель неизвестен')}</span>
      <span class="row-line row-meta"><span>${esc(row.region_name || 'Регион не определён')}</span>${pill(row.status_name, row.status)}</span>
    </button>`).join('') : `<p class="empty">${state.inbox.length ? 'Писем по этим фильтрам нет' : 'Здесь появятся входящие письма'}</p>`;
  queue.scrollTop = previous;
  if (focusedLetter) queue.querySelector(`[data-id="${focusedLetter}"]`)?.focus({ preventScroll: true });
}

async function loadInbox() {
  const region = $('#region-filter').value;
  const inbox = await request('/api/inbox');
  if (state.inboxLoaded && JSON.stringify(state.inbox) === JSON.stringify(inbox)) return;
  state.inboxLoaded = true;
  state.inbox = inbox;
  const regions = new Map(state.inbox.map((row) => [row.region || 'unknown', row.region_name || 'Регион не определён']));
  $('#region-filter').innerHTML = option('all', 'Все регионы', region)
    + [...regions].sort((a, b) => a[1].localeCompare(b[1], 'ru')).map(([id, name]) => option(id, name, region)).join('');
  renderQueue();
}

let letterRequest = 0;
async function openLetter(id, reveal = false, preserve = false) {
  const sequence = ++letterRequest;
  const changed = state.letter?.id !== id;
  state.target = id;
  if (reveal) workspace.classList.add('show-letter');
  renderQueue();
  letterPanel.setAttribute('aria-busy', 'true');
  if (!id) {
    state.letter = null;
    const emptyMessage = state.catalog.admin ? 'Импортируйте письмо EML или подключите почту в настройках.' : 'Здесь появятся письма по вашим регионам.';
    letterPanel.innerHTML = `<div class="empty"><h2>${state.inbox.length ? 'Выберите письмо' : 'Пока нет писем'}</h2><p>${state.inbox.length ? 'Откройте письмо в очереди, чтобы увидеть файлы и ссылки.' : emptyMessage}</p>${!state.inbox.length && state.catalog.admin ? button('Импортировать письмо', 'import', 'secondary') : ''}</div>`;
    letterPanel.setAttribute('aria-busy', 'false');
    return;
  }
  if (changed) {
    state.letter = null;
    state.selected.clear();
    letterPanel.innerHTML = '<p class="empty">Открываем письмо…</p>';
  }
  try {
    const row = await request(`/api/letters/${id}`);
    if (sequence !== letterRequest) return;
    if (!preserve) state.selected.clear();
    state.letter = row;
    renderLetter(preserve);
    if (reveal && matchMedia('(max-width: 730px)').matches) $('#letter-title')?.focus();
  } catch (error) {
    if (sequence !== letterRequest) return;
    if (changed || error.status === 404) {
      state.letter = null;
      state.selected.clear();
      letterPanel.innerHTML = `<p class="empty">${esc(error.message)}</p>`;
    }
    throw error;
  } finally {
    if (sequence === letterRequest) letterPanel.setAttribute('aria-busy', 'false');
  }
}

function linkRow(link, files) {
  const attached = files.filter((file) => file.link_id === link.id);
  const isDone = link.confirmed || link.status === 'ignored';
  const summary = isDone ? (link.confirmed ? 'Загрузка подтверждена' : ['Ссылка недоступна', link.unavailable_reason].filter(Boolean).join(' — '))
    : attached.length ? `Добавлено: ${attached.length}. Подтвердите, когда загрузите всё.` : 'Скачайте файлы и добавьте их к письму';
  return `<div class="cloud-row" ${link.status === 'ignored' ? '' : `data-drop="${link.id}"`}>
    <div class="object"><span class="object-mark" aria-hidden="true">↗</span><div class="object-copy"><strong>${esc(link.name || link.domain)}</strong><small>${link.name && link.name !== link.domain ? `${esc(link.domain)} · ` : ''}${esc(summary)}</small></div></div>
    <div class="inline-actions">
      ${link.url ? `<a class="button quiet" target="_blank" rel="noopener noreferrer" href="${esc(link.url)}">Открыть ссылку ↗</a>` : ''}
      ${link.status !== 'ignored' ? button('Приложить скачанное', 'upload', 'secondary', link.id) : ''}
      ${!isDone && files.some((file) => file.source === 'manual' && file.state === 'stored' && file.link_id == null) ? button('Связать добавленный файл', 'link-attach', 'quiet', link.id) : ''}
      ${!isDone ? button('Ссылка недоступна', 'link-unavailable', 'quiet', link.id) : ''}
      ${!isDone && attached.some((file) => file.state === 'stored') ? button('Подтвердить загрузку', 'link', 'primary', link.id) : ''}
    </div></div>`;
}

function fileRow(file) {
  const needsReview = file.document && file.review === 'pending';
  const ready = file.state === 'stored';
  let status = file.document ? file.kind || 'Тип не определён' : 'Материал письма';
  if (file.form_code && file.form_code !== file.kind) status += ` · ${file.form_code}`;
  if (file.review === 'accepted') status += ' · Принят';
  if (file.review === 'duplicate') status += ' · Повтор';
  if (file.review === 'previous') status += ' · Предыдущая редакция';
  if (!ready) status += file.state === 'pending' ? ' · Ожидает записи' : ' · Ошибка хранения';
  return `<div class="file-row">
    ${needsReview && ready ? `<input type="checkbox" data-select="${file.id}" aria-label="Выбрать ${esc(file.name)}" ${state.selected.has(file.id) ? 'checked' : ''}>` : ''}
    <div class="object"><span class="object-mark" aria-hidden="true">▤</span><div class="object-copy">
      <strong>${esc(file.name)}</strong><small>${esc(status)} · ${fileSize(file.size)}</small>
      ${file.issue ? `<small class="file-issue">${esc(file.issue)}</small>` : ''}
      ${file.document && !file.kind && file.evidence ? `<small>${esc(file.evidence)}</small>` : ''}
    </div></div>
    <div class="inline-actions">
      ${ready && file.file_format === '.pdf' && file.size <= 80 * 1048576 ? `<a class="button quiet" target="_blank" rel="noopener" href="/api/files/${file.id}">Открыть PDF ↗</a>` : ''}
      ${ready && ['.xlsx', '.xlsm', '.xls', '.csv'].includes(file.file_format) && file.size <= 80 * 1048576 ? `<a class="button quiet" href="/api/files/${file.id}/source" download>Скачать исходник ↓</a>` : ''}
      ${file.document ? button(file.kind ? 'Изменить' : 'Уточнить тип', 'file-edit', file.kind ? 'quiet' : 'secondary', file.id) : ''}
      ${needsReview && ready && !file.review_problem ? button('Принять', 'file-accept', 'quiet', file.id) : ''}
      ${!ready && file.state !== 'hold' ? button('Повторить', 'file-retry', 'secondary', file.id) : ''}
    </div></div>`;
}

function fileTree(items, expanded) {
  const map = new Map();
  for (const file of items) {
    const siblings = map.get(file.parent_id) || [];
    siblings.push(file);
    map.set(file.parent_id, siblings);
  }
  function branch(parent) {
    return (map.get(parent) || []).map((file) => {
      if (!file.archive_state) return fileRow(file);
      return `<details class="file-group" data-archive="${file.id}" ${expanded.has(file.id) ? 'open' : ''}>
        <summary>${esc(file.name)} · ${fileSize(file.size)}</summary>
        ${file.issue || file.state !== 'stored' ? `<div class="file-row"><small class="file-issue">${esc(file.issue || 'Архив не сохранён')}</small>${button('Повторить', 'file-retry', 'secondary', file.id)}</div>` : ''}
        ${branch(file.id)}</details>`;
    }).join('');
  }
  return branch(null);
}

function renderLetter(preserve = false) {
  const row = state.letter;
  const status = state.inbox.find((item) => item.id === row.id) || {};
  const bodyOpen = preserve && $('.mail-body')?.open;
  const expanded = new Set(preserve ? [...letterPanel.querySelectorAll('details[data-archive][open]')].map((node) => node.dataset.archive) : []);
  const files = row.files.filter((file) => file.source !== 'original' || file.state !== 'stored');
  for (const id of state.selected) {
    if (!files.some((file) => file.id === id && file.review === 'pending' && file.state === 'stored')) state.selected.delete(id);
  }
  const needsRegion = !row.region || !row.region_confirmed;
  const blockers = [];
  if (!row.period) blockers.push('Выберите отчётный год');
  if (row.layout_pending) blockers.push(row.layout_issue || 'Письмо ожидает раскладки по папкам');
  if (!row.parsed) blockers.push('Письмо пока разобрано не полностью');
  if (needsRegion) blockers.push('Подтвердите регион письма');
  for (const link of row.links) {
    if (!link.confirmed && link.status !== 'ignored') blockers.push(`Подтвердите получение по ссылке «${link.name || link.domain}»`);
  }
  for (const file of row.files) {
    if (file.state !== 'stored' || ['pending', 'issues'].includes(file.archive_state)) {
      blockers.push(`${file.name} — ${file.issue || (file.state === 'stored' ? 'Архив не обработан' : 'Файл не сохранён')}`);
    } else if (!row.informational && file.document && file.review === 'pending') {
      blockers.push(`${file.name} — ${file.review_problem || 'Примите документ'}`);
    }
  }
  const batch = state.selected.size ? button(`Принять выбранные (${state.selected.size})`, 'batch', 'primary') : '';
  letterPanel.innerHTML = `<header class="card-header">
    <div class="card-top"><button class="button quiet back" type="button" data-action="back">‹ К письмам</button>${pill(status.status_name || 'Письмо', status.status || '')}</div>
    <h2 tabindex="-1" id="letter-title">${esc(row.subject || 'Без темы')}</h2>
    <p class="metadata"><span>${esc(row.sender || 'Отправитель неизвестен')}</span><span>${esc(displayDate(row, fullDateFormatter))} МСК</span></p>
    <div class="region-strip"><div><small>Регион</small><strong>${esc(row.region_name || 'Не определён')}</strong>${row.period ? ` <small>· ${esc(row.period)} год</small>` : ''}</div>${button(needsRegion ? 'Подтвердить регион' : 'Изменить', 'region', needsRegion ? 'primary' : 'quiet')}</div>
    <details class="mail-body" ${bodyOpen ? 'open' : ''}><summary>Текст письма</summary><p class="body-text">${esc(row.body || 'В письме нет текста.')}</p></details>
  </header><div class="sections">
    ${row.links.length ? `<section class="card-section"><div class="section-heading"><h3>Файлы по ссылкам</h3></div>${row.links.map((link) => linkRow(link, files)).join('')}</section>` : ''}
    <section class="card-section"><div class="section-heading"><h3>Документы</h3><div class="inline-actions" id="file-actions">${batch}${button('Добавить файлы', 'upload', 'secondary')}</div></div>
      <div class="upload-zone" data-drop="">Перетащите файлы сюда, чтобы приложить их к письму</div>
      ${files.length ? fileTree(files, expanded) : '<p class="hint">В письме пока нет файлов.</p>'}
    </section>
    <div class="footer"><label class="check-label"><input id="informational" type="checkbox" ${row.informational ? 'checked' : ''}> Информационное письмо</label>
      <div>${row.completed ? pill('Обработано', 'done') : `<button class="button primary" type="button" data-action="complete" ${blockers.length ? 'disabled' : ''}>Завершить обработку</button>`}${blockers.length && !row.completed ? `<ul class="hint">${blockers.map((item) => `<li>${esc(item)}</li>`).join('')}</ul>` : ''}</div>
    </div>
  </div>`;
}

function formDialog(title, content, submit, afterSave) {
  $('#dialog-content').innerHTML = `<form><div class="dialog-head"><h2>${esc(title)}</h2>${button('Закрыть', 'close')}</div>${content}<p class="file-issue" role="alert" id="form-error"></p><div class="dialog-actions">${button('Отмена', 'close')}<button class="button primary" type="submit">Сохранить</button></div></form>`;
  const form = $('#dialog-content form');
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const submitButton = form.querySelector('[type=submit]');
    submitButton.disabled = true;
    let result;
    try {
      result = await submit(Object.fromEntries(new FormData(form)));
      dialog.close();
    } catch (error) {
      form.querySelector('#form-error').textContent = error.message;
      return;
    } finally {
      submitButton.disabled = false;
    }
    if (afterSave) await afterSave(result).catch((error) => notice(error.message, true));
  });
  dialog.showModal();
  return form;
}

function yearField(saved, fallback) {
  const selected = String(saved || fallback);
  const years = new Set([selected, ...Array.from({ length: 11 }, (_, i) => String(Number(fallback) + 2 - i))]
    .filter((year) => /^20[0-9]{2}$/.test(year)));
  return `<label class="field">Отчётный год<select name="period">${[...years].sort((a, b) => Number(b) - Number(a))
    .map((year) => option(year, year, selected)).join('')}</select></label>`;
}

function mailHistory() {
  const end = new Date().toLocaleDateString('sv-SE', { timeZone: 'Europe/Moscow' });
  const firstDay = new Date(end + 'T00:00:00Z');
  firstDay.setUTCDate(firstDay.getUTCDate() - 29);
  const start = firstDay.toISOString().slice(0, 10);
  const form = formDialog('Загрузить письма за период', `
    <div class="form-grid">
      <label class="field">Дата начала<input name="start" type="date" value="${start}" required></label>
      <label class="field">Дата окончания включительно<input name="end" type="date" value="${end}" required></label>
    </div>
    <p class="hint">Письма будут загружены из папки, выбранной в настройках. Если включены подпапки, письма из них тоже попадут в загрузку.</p>`,
    (data) => request('/api/mail-history', data), () => updateMailStatus(true));
  form.querySelector('[type=submit]').textContent = 'Загрузить письма';
}

const minuteForm = new Intl.PluralRules('ru');

function frequencyLabel(value) {
  if (!value) return 'Только вручную';
  if (value === 1) return 'Каждую минуту';
  const words = { one: 'минуту', few: 'минуты', many: 'минут', other: 'минуты' };
  return `Каждые ${value} ${words[minuteForm.select(value)]}`;
}

async function settings(showMailFolders = false) {
  const config = await request('/api/settings');
  const slots = [...new Set([0, 5, 10, 15, 30, 60, Number(config.minutes)])].sort((a, b) => a - b);
  const form = formDialog('Настройки', `<input type="hidden" name="native_folder_picker" value="${config.native_folder_picker ? 'yes' : ''}"><h3>Хранилище</h3>
    <div class="storage-field">${field('Папка документов', 'storage', config.storage)}${button('Выбрать папку…', 'folder-open', 'secondary', 'storage')}</div>
    <div class="storage-field">${field('Локальная папка базы данных', 'database', config.database_default ? '' : config.database)}${button('Выбрать папку базы…', 'folder-open', 'secondary', 'database')}</div>
    <p class="hint">Документы могут храниться на сетевом диске. Папку базы укажите на локальном диске сервера или оставьте поле пустым.</p>
    <div id="storage-picker" class="storage-picker" aria-label="Выбор папки на сервере" hidden></div>
    ${config.storage_error ? `<p class="file-issue">${esc(config.storage_error)}</p>` : ''}
    ${(config.region_choices || []).map((item) => `<div class="storage-field">
      <label class="field">${esc(item.name)}<select name="region_folder_${esc(item.region)}">
      ${item.folders.map((folder) => option(folder, folder, '')).join('')}</select></label>
      ${button('Закрепить папку', 'region-folder-save', 'secondary', item.region)}</div>`).join('')}
    ${button('Сохранить резервную копию и CSV', 'registry-backup', 'secondary')}
    <h3>Приём почты</h3>
    <div class="mail-folder-row"><div><strong>Папка почты</strong><p id="chosen-mail-folder" class="hint">${esc(config.folder || 'Папка не выбрана')}</p></div>
      ${button('Выбрать папку почты…', 'mail-folders', 'secondary')}</div>
    <input type="hidden" name="folder" value="${esc(config.folder)}">
    <input type="hidden" name="folder_key" value="${esc(config.folder_key)}">
    <div id="mail-folder-picker" class="storage-picker" aria-label="Папки почты" hidden></div>
    <label class="field">Частота проверки почты
      <input id="mail-frequency" type="range" min="0" max="${slots.length - 1}" step="1" value="${slots.indexOf(Number(config.minutes))}" aria-valuetext="${frequencyLabel(Number(config.minutes))}">
    </label><output class="hint" for="mail-frequency">${frequencyLabel(Number(config.minutes))}</output>
    <input type="hidden" name="minutes" value="${config.minutes}">
    ${yearField(config.period, config.default_period)}
    <label class="check-label"><input type="checkbox" name="descendants" ${config.descendants ? 'checked' : ''}> Проверять вложенные папки</label>`, async (data) => {
    data.descendants = Boolean(data.descendants);
    const response = await request('/api/settings', data);
    notice(response.storage_error || 'Настройки сохранены', Boolean(response.storage_error));
  });
  form.elements.database.placeholder = 'Локальная папка профиля';
  const slider = form.querySelector('#mail-frequency');
  slider.addEventListener('input', () => {
    const minutes = slots[Number(slider.value)];
    const label = frequencyLabel(minutes);
    slider.setAttribute('aria-valuetext', label);
    form.querySelector('output').textContent = label;
    form.elements.minutes.value = minutes;
  });
  if (showMailFolders) await openMailFolders();
}

async function mailConnection() {
  const config = await request('/api/mail-connection');
  formDialog('Подключение почты', `
    ${field('Адрес почты', 'login', config.login || (state.user?.includes('@') ? state.user : ''))}
    ${field('Пароль приложения для IMAP', 'password', '', 'password')}
    <p class="hint">Подключение сохраняется в системном хранилище паролей до отключения почты.</p>
    ${config.login ? button('Отключить почту', 'mail-disconnect', 'secondary') : ''}
    <div class="form-grid">${field('Сервер IMAP', 'host', config.host)}${field('Порт', 'port', config.port, 'number')}</div>`,
    (data) => request('/api/mail-connection', data), async (result) => {
      notice(result.mail_saved ? 'Почта подключена' : 'Почта подключена до остановки приложения. Системное хранилище паролей недоступно.', !result.mail_saved);
      await updateMailStatus();
      if (result.needs_folder) await settings(true);
    });
  $('#dialog button[type=submit]').textContent = 'Подключить';
}

function mailFolderTree(folders, current, pickedKey) {
  const roots = new Map();
  for (const folder of folders) {
    let branch = roots;
    for (const [index, name] of folder.parts.entries()) {
      if (!branch.has(name)) branch.set(name, { name, children: new Map() });
      const node = branch.get(name);
      if (index === folder.parts.length - 1 && folder.selectable) node.key = folder.key;
      branch = node.children;
    }
  }
  function render(branch, parent = []) {
    return `<ul>${[...branch.values()].sort((a, b) => a.name.localeCompare(b.name, 'ru')).map((node) => {
      const path = [...parent, node.name];
      const opened = parent.length === 0 || path.every((name, i) => current[i] === name);
      const selected = node.key && (pickedKey === node.key || !pickedKey && current.join('/') === path.join('/'));
      const select = node.key ? `<button type="button" class="button quiet" data-action="mail-folder-select" data-id="${esc(node.key)}" ${selected ? 'aria-current="true"' : ''}>${esc(node.children.size ? `Выбрать «${node.name}»` : node.name)}</button>` : '';
      return node.children.size ? `<li><details ${opened ? 'open' : ''}><summary>${esc(node.name)}</summary>${select}${render(node.children, path)}</details></li>`
        : `<li>${select || `<span class="hint">${esc(node.name)}</span>`}</li>`;
    }).join('')}</ul>`;
  }
  return render(roots);
}

async function openMailFolders() {
  const picker = $('#mail-folder-picker');
  if (picker.getAttribute('aria-busy') === 'true') return;
  const form = picker.closest('form');
  picker.hidden = false;
  picker.setAttribute('aria-busy', 'true');
  picker.innerHTML = '<p class="hint">Загружаем папки почты…</p>';
  try {
    const folders = await request('/api/mail-folders');
    if (!picker.isConnected || !dialog.open) return;
    state.mailFolders = new Map(folders.filter((folder) => folder.selectable).map((folder) => [folder.key, folder.parts]));
    const key = form.elements.folder_key.value;
    const current = state.mailFolders.get(key) || form.elements.folder.value.split('/');
    picker.innerHTML = `<div class="folder-location"><strong>Папки почты</strong>${button('Закрыть список', 'mail-folders-close')}</div>
      <div class="mail-tree">${folders.length ? mailFolderTree(folders, current, key) : '<p class="hint">В ящике нет доступных папок.</p>'}</div>`;
    (picker.querySelector('[aria-current=true]') || picker.querySelector('.mail-tree summary, .mail-tree button'))?.focus();
  } catch (error) {
    picker.innerHTML = `<p class="file-issue">${esc(error.message)}</p>${button('Закрыть список', 'mail-folders-close')}`;
  } finally {
    picker.setAttribute('aria-busy', 'false');
  }
}

let folderRequest = 0;
async function openFolder(path, fieldName) {
  const picker = $('#storage-picker');
  if (!picker) return;
  if (fieldName) picker.dataset.field = fieldName;
  const sequence = ++folderRequest;
  picker.hidden = false;
  picker.setAttribute('aria-busy', 'true');
  picker.innerHTML = '<p class="hint">Открываем список папок…</p>';
  try {
    const data = await request('/api/storage-folders', { path });
    if (sequence !== folderRequest || !picker.isConnected) return;
    picker.innerHTML = `<div class="folder-location"><strong>Папки на сервере</strong>${button('Закрыть список', 'folder-close')}</div>
      <div class="inline-actions folder-roots">${data.roots.map((root) => button(root.name, 'folder-nav', 'quiet', root.path)).join('')}</div>
      <div class="folder-location"><span class="folder-path">${esc(data.path)}</span>${data.parent ? button('↑ На уровень выше', 'folder-nav', 'secondary', data.parent) : ''}</div>
      <div class="folder-list">${data.folders.map((folder) => button(folder.name, 'folder-nav', 'quiet', folder.path)).join('') ||
        `<p class="hint">${data.available ? 'Вложенных папок нет' : 'Папка недоступна с сервера'}</p>`}</div>
      ${data.limited ? '<p class="hint">Показаны первые 300 папок. Остальные пути можно ввести вручную.</p>' : ''}
      <div class="dialog-actions">${data.available ? button('Использовать эту папку', 'folder-use', 'primary', data.path) : ''}</div>`;
    picker.querySelector('.folder-location button')?.focus();
  } catch (error) {
    if (sequence === folderRequest) picker.innerHTML = `<p class="file-issue">${esc(error.message)}</p>${button('Закрыть список', 'folder-close')}`;
  } finally {
    if (sequence === folderRequest) picker.setAttribute('aria-busy', 'false');
  }
}

function closeFolder() {
  folderRequest += 1;
  const picker = $('#storage-picker');
  picker.hidden = true;
  picker.replaceChildren();
  $(`[data-action="folder-open"][data-id="${picker.dataset.field}"]`).focus();
}

async function mutate(action, data, message) {
  const id = state.letter.id;
  let result;
  try {
    result = await request(`/api/letters/${id}/${action}`, { ...data, revision: state.letter.revision });
  } catch (error) {
    if ((error.status === 409 || error.status === 404) && state.target === id) {
      await loadInbox().catch(() => {});
      if (state.target === id) await openLetter(id, false, true).catch(() => {});
    }
    throw error;
  }
  await loadInbox();
  if (state.target === id) await openLetter(id, false, true);
  if (message) notice(message);
  return result;
}

function uploadOne(file, endpoint, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', endpoint);
    xhr.setRequestHeader('X-Bonit-Request', 'workspace');
    xhr.setRequestHeader('X-File-Name', encodeURIComponent(file.name));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => onProgress(event.lengthComputable ? Math.round(event.loaded / event.total * 100) : -1);
    xhr.onload = () => xhr.status < 300 && xhr.status >= 200 ? resolve(xhr.response) : reject(new Error(xhr.response?.error || 'Загрузка не удалась'));
    xhr.onerror = () => reject(new Error('Связь с сервером прервалась'));
    xhr.send(file);
  });
}

let uploading = false;
async function uploadFiles(files, target, link = '', eml = false) {
  if (!files.length) return;
  if (uploading) { notice('Дождитесь окончания текущей загрузки', true); return; }
  uploading = true;
  const endpoint = eml ? '/api/eml' : `/api/letters/${target}/upload${link ? `/${link}` : ''}`;
  const errors = [];
  let imported = '';
  try {
    for (const [index, file] of files.entries()) {
      const label = `${index + 1} из ${files.length} · ${file.name}`;
      notice(label, false, 0);
      try {
        const result = await uploadOne(file, endpoint, (progress) => notice(progress === 100 ? `Обрабатываем ${file.name}` : label, false, progress === 100 ? -1 : progress));
        imported = result.id;
        if (result.issue) errors.push(`${file.name} — ${result.issue}`);
      } catch (error) {
        errors.push(`${file.name} — ${error.message}`);
      }
    }
    await loadInbox();
    if (eml && imported) await openLetter(imported, true);
    if (!eml && state.target === target) await openLetter(target, false, true);
    notice(errors.length ? errors.join('\n') : eml ? 'Письма добавлены' : 'Файлы добавлены', Boolean(errors.length));
  } finally {
    uploading = false;
  }
}

function pick(eml, link = '') {
  const id = state.letter?.id;
  picker.accept = eml ? '.eml,message/rfc822' : '';
  picker.multiple = true;
  picker.value = '';
  picker.onchange = () => uploadFiles([...picker.files], id, link, eml).catch((error) => notice(error.message, true));
  picker.click();
}

async function updateMailStatus(show = false) {
  const info = await request('/api/mail-status');
  const indicator = $('#mail-indicator');
  indicator.dataset.state = info.state;
  indicator.querySelector('span').textContent = { idle: state.catalog.admin ? 'Подключить почту' : 'Локальный реестр',
    'choose-folder': 'Почта подключена',
    running: 'Проверяем почту', done: 'Почта проверена', error: 'Ошибка почты' }[info.state];
  indicator.title = [info.message, info.storage_issue, ...(info.issues || [])].filter(Boolean).join('\n');
  $('#check').disabled = info.state === 'running';
  $('#mail-history').disabled = info.state === 'running';
  if ((show || info.state !== state.mailStatus) && ['done', 'error'].includes(info.state)) await loadInbox();
  if (show || (state.mailStatus === 'running' && info.state !== 'running')) notice(indicator.title, info.state === 'error');
  state.mailStatus = info.state;
}

const actions = {
  'region-folder-save': async (region) => {
    const folder = $('#dialog form').elements[`region_folder_${region}`].value;
    await request('/api/region-folder', { region, folder });
    notice('Папка закреплена. Приложение продолжит раскладку.');
  },
  'registry-backup': async () => {
    const result = await request('/api/registry-backup', {});
    notice(`Сохранено в папке «Реестр отчётности»: ${result.name}`);
  },
  'folder-open': async (name) => {
    const form = $('#dialog form');
    const path = form.elements[name].value.trim() || form.elements.storage.value.trim();
    if (form.elements.native_folder_picker.value) {
      try {
        const {selected} = await request('/api/storage-folders', {path, native: true});
        if (selected && form.isConnected) form.elements[name].value = selected;
        return;
      } catch (error) {
        notice(error.message, true);
      }
    }
    if (form.isConnected) await openFolder(path, name);
  },
  'folder-nav': (path) => openFolder(path),
  'folder-use': (path) => {
    $('#dialog form').elements[$('#storage-picker').dataset.field].value = path;
    closeFolder();
  },
  'folder-close': closeFolder,
  'mail-folders': openMailFolders,
  'mail-disconnect': async () => {
    await request('/api/mail-disconnect', {});
    dialog.close();
    await updateMailStatus();
    notice('Почта отключена');
  },
  'mail-folders-close': () => {
    $('#mail-folder-picker').hidden = true;
    $('[data-action="mail-folders"]').focus();
  },
  'mail-folder-select': (key) => {
    const form = $('#mail-folder-picker').closest('form');
    const path = state.mailFolders.get(key).join('/');
    form.elements.folder.value = path;
    form.elements.folder_key.value = key;
    $('#chosen-mail-folder').textContent = path;
    actions['mail-folders-close']();
  },
  letter: (id) => openLetter(id, true),
  back: () => { workspace.classList.remove('show-letter'); queue.querySelector('[aria-current=true]')?.focus(); },
  filter: (id) => { $('#status').value = id; renderQueue(); $(`.metric[data-id="${id}"]`)?.focus(); },
  close: () => dialog.close(),
  import: () => pick(true),
  upload: (id) => pick(false, id),
  region: () => {
    const row = state.letter;
    const entries = Object.entries(state.catalog.regions).sort((a, b) => a[1].localeCompare(b[1], 'ru'));
    if (row.region && !state.catalog.regions[row.region]) entries.push([row.region, row.region_name || row.region]);
    const regionFilter = (query) => {
      const terms = query.toLowerCase().replaceAll('ё', 'е').trim().split(/\s+/);
      return entries.filter(([code, name]) => terms.every((term) => `${code} ${name}`.toLowerCase().replaceAll('ё', 'е').includes(term)));
    };
    const regionOptions = (items, value) => option('', 'Выберите регион', value) +
      items.map(([code, name]) => option(code, `${code} — ${name}`, value)).join('');
    const form = formDialog('Регион и отчётный год', `${field('Поиск по названию или коду', 'region_query', '', 'search')}<label class="field">Регион<select name="region" required>${regionOptions(entries, row.region)}</select></label>${yearField(row.period, state.catalog.default_period)}`,
      (data) => mutate('region', { ...data, previous: [row.region, row.period] }, 'Регион подтверждён'));
    form.elements.region_query.addEventListener('input', (event) => {
      const select = form.elements.region;
      select.innerHTML = regionOptions(regionFilter(event.target.value), select.value);
    });
  },
  link: (id) => mutate('link', { id: Number(id) }, 'Загрузка по ссылке подтверждена'),
  'link-attach': (id) => {
    const files = state.letter.files.filter((file) => file.source === 'manual' && file.state === 'stored' && file.link_id == null);
    formDialog('Связать добавленный файл', `<label class="field">Файл<select name="file" required>${option('', 'Выберите файл', '')}${files.map((file) => option(file.id, file.name, '')).join('')}</select></label>`,
      (data) => mutate('link', { ...data, id: Number(id), operation: 'attach' }, 'Файл связан со ссылкой'));
  },
  'link-unavailable': (id) => {
    formDialog('Ссылка недоступна', '<label class="field">Причина<input name="reason" maxlength="500" required></label>',
      (data) => mutate('link', { ...data, id: Number(id), operation: 'unavailable' }, 'Причина сохранена'));
  },
  complete: () => mutate('complete', {}, 'Письмо обработано'),
  'file-edit': (id) => {
    const file = state.letter.files.find((row) => row.id === id);
    const reportForms = state.catalog.report_forms || [];
    const selectedKind = file.kind === 'Приложение' && reportForms.includes(file.form_code)
      ? `form:${file.form_code}` : file.kind;
    formDialog('Классификация документа', `<p class="hint">${esc(file.name)}</p>
      <label class="field">Тип документа<select name="kind" required>${option('', 'Выберите тип', selectedKind)}
      <optgroup label="Материалы отчёта">${state.catalog.kinds.map((kind) => option(kind, kind, selectedKind)).join('')}</optgroup>
      <optgroup label="Формы приложений">${reportForms.map((code) => option(`form:${code}`, code, selectedKind)).join('')}</optgroup></select></label>
      <label class="field">Направление<select name="direction">${['', 'молочный', 'мясной', 'прочее'].map((value) => option(value, value || 'Не указано', file.direction)).join('')}</select></label>
      ${file.review_problem ? `<p class="hint">${esc(file.review_problem)}</p>` : ''}`,
      (data) => mutate('file', { ...data, id, operation: 'edit', previous: [file.kind, file.direction, file.qualifier] }, 'Классификация сохранена'));
  },
  'file-accept': (id) => mutate('file', { id, operation: 'accept' }, 'Документ принят'),
  'file-retry': (id) => mutate('file', { id, operation: 'retry' }),
  batch: async () => {
    const response = await mutate('batch', { ids: [...state.selected] });
    const issues = [...new Set(Object.values(response.results).filter(Boolean))];
    notice(issues.length ? issues.join('\n') : 'Выбранные документы приняты', Boolean(issues.length));
  },
};

document.addEventListener('click', (event) => {
  const trigger = event.target.closest('button[data-action]');
  if (trigger && actions[trigger.dataset.action]) Promise.resolve().then(() => actions[trigger.dataset.action](trigger.dataset.id)).catch((error) => notice(error.message, true));
});
$('#search').addEventListener('input', renderQueue);
$('#status').addEventListener('change', renderQueue);
$('#region-filter').addEventListener('change', renderQueue);
$('#import').addEventListener('click', () => pick(true));
$('#settings').addEventListener('click', () => settings().catch((error) => notice(error.message, true)));
$('#mail-indicator').addEventListener('click', async () => {
  try { await mailConnection(); }
  catch (error) { notice(error.message, true); }
});
$('#logout').addEventListener('click', async () => {
  try { await request('/api/logout', {}); location.reload(); }
  catch (error) { notice(error.message, true); }
});
$('#check').addEventListener('click', async () => {
  try {
    if (state.mailStatus === 'idle') { await mailConnection(); return; }
    if (state.mailStatus === 'choose-folder') { await settings(true); return; }
    await request('/api/mail-check', {});
    setTimeout(() => updateMailStatus(true).catch((error) => notice(error.message, true)), 350);
  } catch (error) { notice(error.message, true); }
});
$('#mail-history').addEventListener('click', async () => {
  try {
    if (state.mailStatus === 'idle') { await mailConnection(); return; }
    if (state.mailStatus === 'choose-folder') { await settings(true); return; }
    mailHistory();
  } catch (error) { notice(error.message, true); }
});
letterPanel.addEventListener('change', (event) => {
  const input = event.target;
  if (input.id === 'informational') {
    mutate('information', { enabled: input.checked }, 'Отметка сохранена').catch((error) => { input.checked = !input.checked; notice(error.message, true); });
  }
  if (input.dataset.select) {
    if (input.checked) state.selected.add(input.dataset.select);
    else state.selected.delete(input.dataset.select);
    $('#file-actions').innerHTML = `${state.selected.size ? button(`Принять выбранные (${state.selected.size})`, 'batch', 'primary') : ''}${button('Добавить файлы', 'upload', 'secondary')}`;
  }
});
letterPanel.addEventListener('dragover', (event) => {
  if (!event.dataTransfer.types.includes('Files')) return;
  event.preventDefault();
  const zone = event.target.closest('[data-drop]');
  if (zone) zone.classList.add('dragging');
});
letterPanel.addEventListener('dragleave', (event) => {
  const zone = event.target.closest('[data-drop]');
  if (zone && !zone.contains(event.relatedTarget)) zone.classList.remove('dragging');
});
letterPanel.addEventListener('drop', (event) => {
  if (!event.dataTransfer.files.length) return;
  event.preventDefault();
  const zone = event.target.closest('[data-drop]');
  if (!zone) return;
  zone.classList.remove('dragging');
  uploadFiles([...event.dataTransfer.files], state.letter.id, zone.dataset.drop).catch((error) => notice(error.message, true));
});

async function start() {
  const session = await request('/api/session');
  if (!session.user) {
    const form = $('#auth-form');
    if (session.setup) {
      $('#auth-title').textContent = 'Создайте вход в реестр';
      $('#auth-description').textContent = 'Введите рабочую почту и придумайте пароль администратора от 12 символов.';
      $('#auth-email').type = 'email';
      $('#auth-password').autocomplete = 'new-password';
      $('#auth-password').minLength = 12;
      $('#auth-submit').textContent = 'Создать аккаунт';
    }
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      const errorBox = $('#auth-error');
      errorBox.hidden = true;
      $('#auth-submit').disabled = true;
      try {
        await request('/api/login', { ...data, remember: Boolean(data.remember), setup: session.setup });
        location.reload();
      } catch (error) {
        errorBox.hidden = false;
        errorBox.textContent = error.message;
      } finally {
        $('#auth-submit').disabled = false;
      }
    });
    $('#auth-panel').hidden = false;
    $('#auth-email').focus();
    return;
  }
  $('#account-name').textContent = session.user;
  state.user = session.user;
  $('#account-name').title = session.user;
  $('#account-actions').hidden = false;
  $('#application').hidden = false;
  [state.catalog] = await Promise.all([request('/api/catalog'), loadInbox()]);
  $('#mail-indicator').disabled = !state.catalog.admin;
  for (const selector of ['#settings', '#import', '#check', '#mail-history']) $(selector).hidden = !state.catalog.admin;
  await openLetter(visibleLetters()[0]?.id);
  await updateMailStatus();
  setInterval(() => updateMailStatus().catch(() => { $('#mail-indicator').title = 'Сервер недоступен'; }), 3000);
  setInterval(() => loadInbox().catch(() => { $('#mail-indicator').title = 'Сервер недоступен'; }), 20000);
}
start().catch((error) => { letterPanel.setAttribute('aria-busy', 'false'); notice(error.message, true); });
