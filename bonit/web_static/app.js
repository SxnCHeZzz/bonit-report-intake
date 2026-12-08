'use strict';

const $ = (selector) => document.querySelector(selector);
const letterPanel = $('#letter');
const queue = $('#letters');
const workspace = $('.workspace');
const dialog = $('#dialog');
const picker = $('#picker');
const state = { inbox: [], letter: null, target: null, catalog: {}, mailStatus: '' };
const statusOptions = [['all', 'Все письма'], ['action', 'К обработке'], ['cloud', 'Ожидают файлы'], ['done', 'Обработаны']];
const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => entities[char]);
const option = (value, label, current) => `<option value="${esc(value)}" ${current === value ? 'selected' : ''}>${esc(label)}</option>`;
const button = (label, action, style = 'quiet', id = '') => `<button type="button" class="button ${style}" data-action="${action}" data-id="${esc(id)}">${esc(label)}</button>`;
const pill = (text, type = '') => `<span class="pill ${type}">${esc(text)}</span>`;
const field = (label, name, value = '', type = 'text') => `<label class="field">${esc(label)}<input name="${name}" type="${type}" value="${esc(value)}"></label>`;
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', day: 'numeric', month: 'short' });
const fullDateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', dateStyle: 'medium', timeStyle: 'short' });

function displayDate(row, formatter, label = false) {
  const candidates = [
    [row.received, 'Получено'],
    [row.sent, 'Отправлено'],
    [row.registered.replace(' ', 'T') + 'Z', 'Зарегистрировано'],
  ];
  for (const [value, fieldName] of candidates) {
    const date = new Date(value.replace(/^(\d+)-([A-Za-z]+)-(\d+) /, '$1 $2 $3 '));
    if (!Number.isNaN(date.getTime())) return label ? `${fieldName} ${formatter.format(date)} МСК` : formatter.format(date);
  }
  return '';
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

let inboxRequest;
function loadInbox() {
  if (!inboxRequest) inboxRequest = fetchInbox().finally(() => { inboxRequest = null; });
  return inboxRequest;
}

async function fetchInbox() {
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
    workspace.classList.remove('show-letter');
    state.letter = null;
    const emptyMessage = state.catalog.admin ? 'Импортируйте письмо EML или подключите почту в настройках.' : 'Здесь появятся письма по вашим регионам.';
    letterPanel.innerHTML = `<div class="empty"><h2>${state.inbox.length ? 'Выберите письмо' : 'Пока нет писем'}</h2><p>${state.inbox.length ? 'Откройте письмо в очереди, чтобы увидеть файлы и ссылки.' : emptyMessage}</p>${!state.inbox.length && state.catalog.admin ? button('Импортировать письмо', 'import', 'secondary') : ''}</div>`;
    letterPanel.setAttribute('aria-busy', 'false');
    return;
  }
  if (changed) {
    state.letter = null;
    letterPanel.innerHTML = '<p class="empty">Открываем письмо…</p>';
  }
  try {
    const row = await request(`/api/letters/${id}`);
    if (sequence !== letterRequest) return;
    state.letter = row;
    renderLetter(preserve);
    if (reveal && matchMedia('(max-width: 730px)').matches) $('#letter-title')?.focus();
  } catch (error) {
    if (sequence !== letterRequest) return;
    if (changed || error.status === 404) {
      state.letter = null;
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
  const summary = isDone ? (link.confirmed ? `Загрузка подтверждена · файлов: ${attached.length}` : ['Ссылка недоступна', link.unavailable_reason].filter(Boolean).join(' — '))
    : attached.length ? `Добавлено файлов: ${attached.length}. Подтвердите, когда добавите все.` : 'Скачайте файлы и добавьте их к письму';
  return `<div class="cloud-row" ${link.status === 'ignored' ? '' : `data-drop="${link.id}"`}>
    <div class="object"><span class="object-mark" aria-hidden="true">↗</span><div class="object-copy"><strong>${esc(link.name || link.domain)}</strong><small>${link.name && link.name !== link.domain ? `${esc(link.domain)} · ` : ''}${esc(summary)}</small></div></div>
    <div class="inline-actions">
      ${link.url ? `<a class="button quiet" target="_blank" rel="noopener noreferrer" href="${esc(link.url)}">Открыть ссылку ↗</a>` : ''}
      ${link.status !== 'ignored' ? button(link.confirmed ? 'Добавить ещё' : 'Добавить скачанные файлы', 'upload', 'secondary', link.id) : ''}
      ${link.status !== 'ignored' ? button('Добавить папку', 'upload-folder', 'quiet', link.id) : ''}
      ${!isDone && files.some((file) => file.source === 'manual' && file.state === 'stored' && file.link_id == null) ? button('Связать добавленный файл', 'link-attach', 'quiet', link.id) : ''}
      ${!isDone ? button('Ссылка недоступна', 'link-unavailable', 'quiet', link.id) : ''}
      ${!isDone && attached.some((file) => file.state === 'stored') ? button('Подтвердить загрузку', 'link', 'primary', link.id) : ''}
    </div></div>`;
}

const sourceLabels = { attachments: 'Вложение', extracted: 'Из архива', manual: 'Добавлено вручную', original: 'Оригинал письма' };
const fileHasStorageIssue = (file) => file.state !== 'stored' || ['pending', 'issues'].includes(file.archive_state);

function fileRow(file, attention = false, inArchive = false) {
  const pending = file.document && file.review === 'pending';
  const stored = file.state === 'stored';
  const label = file.kind || (file.document ? 'Тип не определён' : sourceLabels[file.source]);
  const problem = file.issue || (fileHasStorageIssue(file) ? 'Файл ещё не готов к учёту' : attention ? file.classification_problem : '');
  const metadata = [label, file.form_code !== file.kind ? file.form_code : '', file.direction,
    file.document ? sourceLabels[file.source] : '',
    { accepted: 'Принят', duplicate: 'Повтор', previous: 'Предыдущая редакция' }[file.review], fileSize(file.size)];
  return `<div class="file-row${attention ? ' needs-attention' : ''}">
    <div class="object"><div class="object-copy">
      <strong>${esc(file.name)}</strong><small>${esc(metadata.filter(Boolean).join(' · '))}</small>
      ${file.relative_name?.includes('/') ? `<small>${esc(file.relative_name)}</small>` : ''}
      ${problem ? `<small class="file-issue">${esc(problem)}</small>` : ''}
    </div></div>
    <div class="inline-actions">
      ${attention && file.document && stored && !inArchive ? button('Уточнить', 'file-edit', 'secondary', file.id) : ''}
      ${fileHasStorageIssue(file) && file.state !== 'hold' ? button('Повторить', 'file-retry', 'secondary', file.id) : ''}
      ${stored || file.document ? `<details class="file-actions"><summary>Действия</summary><div class="inline-actions">
        ${stored && file.file_format === '.pdf' && file.size <= 80 * 1048576 ? `<a class="button quiet" target="_blank" rel="noopener" href="/api/files/${file.id}">Открыть PDF ↗</a>` : ''}
        ${stored ? `<a class="button quiet" href="/api/files/${file.id}/source" download>Скачать исходник ↓</a>` : ''}
        ${file.document && !(attention && stored && !inArchive) ? button('Изменить тип', 'file-edit', 'quiet', file.id) : ''}
        ${pending && stored && !file.review_problem ? button('Принять отдельно', 'file-accept', 'quiet', file.id) : ''}
      </div></details>` : ''}
    </div></div>`;
}

function archiveTree(items, expanded) {
  const map = new Map();
  for (const file of items) {
    const siblings = map.get(file.parent_id) || [];
    siblings.push(file);
    map.set(file.parent_id, siblings);
  }
  function branch(file) {
    if (!file.archive_state) return fileRow(file, false, true);
    return `<details class="file-group" data-archive="${file.id}" ${expanded.has(file.id) ? 'open' : ''}>
      <summary>${esc(file.name)} · ${fileSize(file.size)}</summary>
      ${fileRow(file, false, true)}${(map.get(file.id) || []).map(branch).join('')}</details>`;
  }
  return (map.get(null) || []).filter((file) => file.archive_state || (!file.document && file.source !== 'original')).map(branch).join('');
}

function documentGroup(title, files, attention = false) {
  if (!files.length) return '';
  return `<section class="document-group${attention ? ' attention-group' : ''}">
    <h4>${title} <span>${files.length}</span></h4>
    ${files.map((file) => fileRow(file, attention)).join('')}
  </section>`;
}

function renderLetter(preserve = false) {
  const row = state.letter;
  const status = state.inbox.find((item) => item.id === row.id) || {};
  const bodyOpen = preserve && $('.mail-body')?.open;
  const archiveOpen = preserve && $('.letter-archives')?.open;
  const expanded = new Set(preserve ? [...letterPanel.querySelectorAll('details[data-archive][open]')].map((node) => node.dataset.archive) : []);
  const attention = [];
  const ready = [];
  const reviewed = [];
  const blockers = [];
  const needsRegion = !row.region || !row.period || row.region_conflict;
  if (needsRegion) blockers.push(row.region_conflict ? 'Есть разные варианты региона. Уточните регион и год.' : 'Укажите регион и отчётный год.');
  if (row.layout_pending) blockers.push(row.layout_issue || 'Файлы ожидают раскладки по папкам.');
  if (!row.parsed) blockers.push(row.import_issue || 'Письмо ещё обрабатывается.');
  if (row.links.some((link) => !link.confirmed && link.status !== 'ignored')) {
    blockers.push('Завершите загрузку файлов по открытым ссылкам.');
  }
  for (const file of row.files) {
    if (fileHasStorageIssue(file) || (!row.informational && file.document && file.review === 'pending' && file.classification_problem)) {
      attention.push(file);
    } else if (file.document) {
      (file.review === 'pending' ? ready : reviewed).push(file);
    }
  }
  if (attention.some(fileHasStorageIssue)) blockers.push('Устраните ошибки хранения и распаковки в списке файлов.');
  if (!row.informational && attention.some((file) => file.document && file.review === 'pending' && file.classification_problem)) {
    blockers.push('Уточните типы или направления документов, отмеченных в списке.');
  }
  const archives = archiveTree(row.files, expanded);
  letterPanel.innerHTML = `<header class="card-header">
    <div class="card-top"><button class="button quiet back" type="button" data-action="back">‹ К письмам</button>${pill(status.status_name || 'Письмо', status.status || '')}</div>
    <h2 tabindex="-1" id="letter-title">${esc(row.subject || 'Без темы')}</h2>
    <p class="metadata"><span>${esc(row.sender || 'Отправитель неизвестен')}</span><span>${esc(displayDate(row, fullDateFormatter, true))}</span></p>
    <div class="region-strip"><div><small>Регион и отчётный год</small><strong>${esc(row.region_name || 'Регион не определён')}${row.period ? ` · ${esc(row.period)}` : ' · год не указан'}</strong></div>${button(needsRegion ? 'Уточнить регион и год' : 'Изменить', 'region', needsRegion ? 'secondary' : 'quiet')}</div>
    <details class="mail-body" ${bodyOpen ? 'open' : ''}><summary>Исходное письмо</summary><p class="body-text">${esc(row.body || 'В письме нет текста.')}</p>
      ${row.files.filter((file) => file.source === 'original' && file.state === 'stored').map((file) => `<a class="button quiet" href="/api/files/${file.id}/source" download>Скачать EML ↓</a>`).join('')}</details>
  </header><div class="sections">
    ${row.links.length ? `<section class="card-section"><div class="section-heading"><h3>Файлы по ссылкам</h3></div>${row.links.map((link) => linkRow(link, row.files)).join('')}</section>` : ''}
    <section class="card-section"><div class="section-heading"><h3>Документы</h3><div class="inline-actions">${button('Добавить файлы', 'upload', 'secondary')}${button('Добавить папку', 'upload-folder', 'secondary')}</div></div>
      <div class="upload-zone" data-drop="">Перетащите файлы или папки сюда</div>
      ${documentGroup('Требуют внимания', attention, true)}
      ${documentGroup(row.informational ? 'Документы письма' : 'Готовы к подтверждению', ready)}
      ${reviewed.length ? `<details class="document-history"><summary>Уже проверены · ${reviewed.length}</summary>${reviewed.map((file) => fileRow(file)).join('')}</details>` : ''}
      ${archives ? `<details class="letter-archives" ${archiveOpen ? 'open' : ''}><summary>Архивы и исходные материалы</summary>${archives}</details>` : ''}
      ${!attention.length && !ready.length && !reviewed.length && !row.links.length ? '<p class="hint">В письме нет документов.</p>' : ''}
    </section>
    <div class="footer"><label class="check-label"><input id="informational" type="checkbox" ${row.informational ? 'checked' : ''}> Информационное письмо</label>
      <div>${row.completed ? '' : `<button class="button primary" type="button" data-action="complete" ${blockers.length || completing === row.id ? 'disabled' : ''}>Подтвердить и завершить обработку</button>`}
      ${blockers.length && !row.completed ? `<ul class="completion-blockers">${blockers.map((item) => `<li>${esc(item)}</li>`).join('')}</ul>` : ''}</div>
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
    (data) => request('/api/mail-history', data), async () => {
      $('#history-progress').open = true;
      await pollWorkspace();
    });
  form.querySelector('[type=submit]').textContent = 'Загрузить письма';
}

const minuteForm = new Intl.PluralRules('ru');

function frequencyLabel(value) {
  if (!value) return 'Только вручную';
  if (value === 1) return 'Каждую минуту';
  const words = { one: 'минуту', few: 'минуты', many: 'минут', other: 'минуты' };
  return `Каждые ${value} ${words[minuteForm.select(value)]}`;
}

async function settings(showMailFolders = false, category = 'storage') {
  const mail = showMailFolders || category === 'mail';
  const config = await request('/api/settings');
  const slots = [...new Set([0, 5, 10, 15, 30, 60, Number(config.minutes)])].sort((a, b) => a - b);
  const form = formDialog(mail ? 'Параметры почты' : 'Хранилище и база данных', `<input type="hidden" name="native_folder_picker" value="${config.native_folder_picker ? 'yes' : ''}">${mail ? '' : `
    <div class="storage-field">${field('Папка документов', 'storage', config.storage)}${button('Выбрать папку…', 'folder-open', 'secondary', 'storage')}</div>
    <div class="storage-field">${field('Локальная папка базы данных', 'database', config.database_default ? '' : config.database)}${button('Выбрать папку базы…', 'folder-open', 'secondary', 'database')}</div>
    <p class="hint">Документы могут храниться на сетевом диске. Папку базы укажите на локальном диске сервера или оставьте поле пустым.</p>
    <div id="storage-picker" class="storage-picker" aria-label="Выбор папки на сервере" hidden></div>
    ${config.storage_error ? `<p class="file-issue">${esc(config.storage_error)}</p>` : ''}
    ${(config.region_choices || []).map((item) => `<div class="storage-field">
      <label class="field">${esc(item.name)}<select name="region_folder_${esc(item.region)}">
      ${item.folders.map((folder) => option(folder, folder, '')).join('')}</select></label>
      ${button('Закрепить папку', 'region-folder-save', 'secondary', item.region)}</div>`).join('')}
    ${button('Проверить папку документов', 'storage-probe', 'secondary')}`}
    ${mail ? `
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
    <label class="check-label"><input type="checkbox" name="descendants" ${config.descendants ? 'checked' : ''}> Проверять вложенные папки</label>` : ''}`, async (data) => {
    if (mail) data.descendants = Boolean(data.descendants);
    const response = await request('/api/settings', data);
    notice(response.storage_error || 'Настройки сохранены', Boolean(response.storage_error));
  });
  if (form.elements.database) form.elements.database.placeholder = 'Локальная папка профиля';
  const slider = form.querySelector('#mail-frequency');
  if (!slider) return;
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

let completing = null;
async function completeLetter() {
  const { id } = state.letter;
  if (completing) return;
  completing = id;
  const before = visibleLetters().map((row) => row.id);
  const position = before.indexOf(id);
  $('[data-action="complete"]').disabled = true;
  try {
    await mutate('complete', {}, 'Письмо обработано');
    if (state.target === id) {
      const remaining = visibleLetters().filter((row) => row.id !== id && row.status !== 'done');
      const available = new Set(remaining.map((row) => row.id));
      const next = before.slice(position + 1).find((candidate) => available.has(candidate));
      await openLetter(next || remaining[0]?.id, true);
      $('#letter-title')?.focus();
    }
  } finally {
    completing = null;
    const button = $('[data-action="complete"]');
    if (state.target === id && state.letter?.id === id && button && !$('.completion-blockers')) button.disabled = false;
  }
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
  if (action !== 'complete' && state.target === id) await openLetter(id, false, true);
  if (message) notice(message);
  return result;
}

const folderPicker = $('#folder-picker');
const MAX_UPLOAD_FILES = 5000;
const MAX_UPLOAD_DEPTH = 20;
const MAX_UPLOAD_FILE_BYTES = 3 * 1024 ** 3;

function uploadOne({file, path}, endpoint, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', endpoint);
    xhr.setRequestHeader('X-Bonit-Request', 'workspace');
    xhr.setRequestHeader('X-File-Name', encodeURIComponent(file.name));
    if (path) xhr.setRequestHeader('X-Relative-Path', encodeURIComponent(path));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => onProgress(event.loaded);
    xhr.onload = () => xhr.status < 300 && xhr.status >= 200 ? resolve(xhr.response) : reject(new Error(xhr.response?.error || 'Загрузка не удалась'));
    xhr.onerror = () => reject(new Error('Связь с сервером прервалась'));
    xhr.onabort = xhr.onerror;
    xhr.send(file);
  });
}

function uploadItem(files, file, path = '') {
  if (!file) return;
  if (files.length >= MAX_UPLOAD_FILES) throw new Error('В одной загрузке допускается до 5000 файлов.');
  if (path && path.split('/').length > MAX_UPLOAD_DEPTH) throw new Error('Слишком много уровней вложенных папок.');
  files.push({file, path});
}

async function droppedFiles(entries, fallback) {
  const files = [];
  if (!entries.some((item) => item.entry)) {
    for (const file of fallback) uploadItem(files, file);
    return files;
  }
  async function visit(entry, parents) {
    if (entry.isFile) {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
      uploadItem(files, file, parents.length ? [...parents, file.name].join('/') : '');
      return;
    }
    if (!entry.isDirectory) return;
    if (parents.length + 1 >= MAX_UPLOAD_DEPTH) throw new Error('Слишком много уровней вложенных папок.');
    const reader = entry.createReader();
    const directory = [...parents, entry.name];
    for (;;) {
      const children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!children.length) return;
      for (const child of children) await visit(child, directory);
    }
  }
  for (const {entry, file} of entries) {
    if (entry) await visit(entry, []);
    else uploadItem(files, file);
  }
  return files;
}

let uploading = false;
async function uploadFiles(files, target, link = '', eml = false) {
  if (!files.length) { notice('В выбранных папках нет файлов.'); return; }
  if (uploading) { notice('Дождитесь окончания текущей загрузки', true); return; }
  uploading = true;
  const endpoint = eml ? '/api/eml' : `/api/letters/${target}/upload${link ? `/${link}` : ''}`;
  const total = files.reduce((bytes, item) => bytes + item.file.size, 0);
  let processedBytes = 0;
  let received = 0;
  let issueCount = 0;
  const errors = [];
  let imported = '';
  try {
    for (const [index, item] of files.entries()) {
      const label = `${index + 1} из ${files.length} · ${item.path || item.file.name}`;
      const progress = (bytes = 0) => {
        const percent = total ? Math.floor(100 * (processedBytes + bytes) / total) : Math.floor(100 * index / files.length);
        notice(bytes >= item.file.size && bytes > 0 ? `Сохраняем: ${label}` : label, false, percent);
      };
      progress();
      try {
        if (item.file.size > MAX_UPLOAD_FILE_BYTES) throw new Error('Файл превышает лимит 3 ГиБ');
        const result = await uploadOne(item, endpoint, progress);
        received++;
        imported = result.id;
        if (result.issue) throw new Error(result.issue);
      } catch (error) {
        issueCount++;
        if (errors.length < 5) errors.push(`${item.path || item.file.name} — ${error.message}`);
      } finally {
        processedBytes += item.file.size;
      }
    }
    await loadInbox();
    if (eml && imported) await openLetter(imported, true);
    if (!eml && state.target === target) await openLetter(target, false, true);
    const summary = `Получено файлов: ${received} из ${files.length}${issueCount ? ` · С ошибками: ${issueCount}` : ''}`;
    notice([summary, ...errors].join('\n'), Boolean(issueCount));
  } finally {
    uploading = false;
  }
}

function pick(eml, link = '', directory = false) {
  const id = state.letter?.id;
  const input = directory ? folderPicker : picker;
  input.accept = eml ? '.eml,message/rfc822' : '';
  input.multiple = true;
  input.value = '';
  input.onchange = () => {
    try {
      const files = [];
      for (const file of input.files) uploadItem(files, file, directory ? file.webkitRelativePath : '');
      uploadFiles(files, id, link, eml).catch((error) => notice(error.message, true));
    } catch (error) {
      notice(error.message, true);
    }
  };
  input.click();
}


async function updateMailStatus(show = false) {
  const info = await request('/api/mail-status');
  const indicator = $('#mail-indicator');
  indicator.dataset.state = info.state;
  indicator.querySelector('span').textContent = { idle: state.catalog.admin ? 'Подключить почту' : 'Локальный реестр',
    'choose-folder': 'Почта подключена',
    running: 'Проверяем почту', done: 'Почта проверена', error: 'Ошибка почты' }[info.state];
  indicator.title = [info.message, info.storage_issue, ...(info.issues || [])].filter(Boolean).join('\n');
  $('#check').disabled = info.state === 'running' || (!state.catalog.admin && ['idle', 'choose-folder'].includes(info.state));
  if ((show || info.state !== state.mailStatus) && ['done', 'error'].includes(info.state)) await loadInbox();
  if (indicator.title && (show || (state.mailStatus === 'running' && info.state !== 'running'))) notice(indicator.title, info.state === 'error');
  state.mailStatus = info.state;
}

function adminMenu(title = 'Администрирование', entries = [
  ['Почта', 'admin-mail'], ['Хранилище и база данных', 'admin-storage'],
  ['Совместная работа', 'admin-network'], ['Пользователи', 'admin-users'],
  ['Резервное копирование', 'registry-backup'], ['Технические ошибки', 'admin-diagnostics'],
]) {
  $('#dialog-content').innerHTML = `<div class="dialog-head"><h2>${esc(title)}</h2>${button('Закрыть', 'close')}</div>
    <div class="admin-list">${entries.map(([label, action, id]) => button(label, action, 'secondary', id)).join('')}</div>`;
  if (!dialog.open) dialog.showModal();
}

async function networkSettings() {
  const {active, pending, address, error, can_restart, native_picker} = await request('/api/admin/network');
  const current = pending.port ? pending : active;
  const form = formDialog('Совместная работа', `
    <label class="check-label"><input type="checkbox" name="enabled" ${current.bind === '0.0.0.0' ? 'checked' : ''}> Разрешить подключение по HTTPS</label>
    ${field('Имя или IPv4-адрес сервера', 'host', current.hosts?.[0] || '')}
    ${field('Порт', 'port', current.port || 8765, 'number')}
    ${field('Путь на сервере к сертификату PEM', 'cert', current.tls_cert || '')}
    ${native_picker ? button('Выбрать сертификат', 'network-file', 'secondary', 'cert') : ''}
    ${field('Путь на сервере к закрытому ключу PEM', 'key', current.tls_key || '')}
    ${native_picker ? button('Выбрать ключ', 'network-file', 'secondary', 'key') : ''}
    <p class="hint">Для корпоративной сети запросите сертификат и ключ у системного администратора. Браузеры операторов должны доверять сертификату.</p>
    <label class="check-label"><input type="checkbox" name="confirm_network"> Подтверждаю открытие сетевого доступа</label>
    <label class="field">Адрес подключения<input id="connection-address" value="${esc(address)}" readonly></label>
    <div class="inline-actions">${button('Копировать адрес', 'network-copy')}
    ${pending.port && can_restart ? button('Применить и перезапустить', 'network-restart', 'secondary') : ''}</div>
    ${pending.port ? '<p class="hint">Настройки подготовлены к применению после перезапуска.</p>' : ''}
    ${error ? `<p class="file-issue">${esc(error)}</p>` : ''}`,
    (data) => request('/api/admin/network', {...data, enabled: Boolean(data.enabled), confirm_network: Boolean(data.confirm_network)}),
    async () => { await networkSettings(); notice('Настройки проверены и сохранены. Для применения перезапустите сервер.'); });
  form.elements.port.min = 1;
  form.elements.port.max = 65535;
  form.elements.port.required = true;
}

async function userList() {
  const users = await request('/api/admin/users');
  state.users = users;
  adminMenu('Пользователи', [['Создать пользователя', 'admin-user-edit'],
    ...users.map((user) => [`${user.login} · ${user.admin ? 'Администратор' : 'Оператор'}${user.enabled ? '' : ' · отключён'}`,
                             'admin-user-edit', user.login])]);
}

function userForm(login) {
  const user = state.users.find((item) => item.login === login);
  const form = formDialog(user ? 'Права пользователя' : 'Новый пользователь', `
    <label class="field">Логин<input name="login" value="${esc(login)}" required ${user ? 'readonly' : ''}></label>
    <label class="field">Роль<select name="role">${option('operator', 'Оператор', user?.admin ? 'admin' : 'operator')}
      ${option('admin', 'Администратор', user?.admin ? 'admin' : 'operator')}</select></label>
    <label class="check-label"><input type="checkbox" name="enabled" ${user?.enabled !== false ? 'checked' : ''}> Доступ разрешён</label>
    <label class="check-label"><input type="checkbox" name="all_regions" ${user?.all_regions ? 'checked' : ''}> Все регионы</label>
    <label class="field">Регионы<select name="regions" multiple size="7">
      ${Object.entries(state.catalog.regions).map(([code, name]) => option(code, `${code} — ${name}`,
        user?.regions.includes(code) ? code : '')).join('')}</select></label>
    <label class="field">${user ? 'Новый пароль для сброса' : 'Пароль'}<input name="password" type="password" autocomplete="new-password" minlength="6" maxlength="256" ${user ? '' : 'required'}></label>`,
    (data) => request('/api/admin/users', {...data, admin: data.role === 'admin', enabled: Boolean(data.enabled),
      all_regions: Boolean(data.all_regions), regions: [...form.elements.regions.selectedOptions].map((item) => item.value)}),
    userList);
}

function changePassword() {
  formDialog('Сменить пароль', `<label class="field">Текущий пароль<input name="current" type="password" autocomplete="current-password" maxlength="256" required></label>
    <label class="field">Новый пароль<input name="password" type="password" autocomplete="new-password" minlength="6" maxlength="256" required></label>`,
    (data) => request('/api/account/password', data), async () => location.reload());
}

function renderHistory(progress) {
  const panel = $('#history-progress');
  panel.hidden = !progress;
  if (!progress) return;
  const active = ['search', 'run'].includes(progress.state);
  const percent = progress.found === null ? null : progress.found ? Math.floor(100 * (progress.found - progress.remaining) / progress.found) : 100;
  const title = active ? 'Загрузка писем за период' : progress.state === 'cancelled' ? 'Загрузка остановлена' : 'Загрузка за период завершена';
  $('#history-summary').textContent = `${title} · ${progress.first} — ${progress.last}${percent === null ? '' : ` · ${percent}%`}`;
  $('#history-counts').textContent = progress.found === null ? 'Поиск писем…' :
    `Найдено: ${progress.found} · Импортировано: ${progress.imported} · Уже существуют: ${progress.skipped} · Ошибки: ${progress.errors} · Осталось: ${progress.remaining}`;
  if (percent === null) $('#history-meter').removeAttribute('value');
  else $('#history-meter').value = percent;
  $('#history-stage').textContent = `${progress.stage} · ${Math.floor(progress.elapsed / 60)} мин ${progress.elapsed % 60} с`;
  $('#history-cancel').hidden = !active || !state.catalog.admin;
  $('#mail-history').disabled = active;
}


const actions = {
  'setup-mode': (mode) => {
    sessionStorage.setItem('bonit-setup-mode', mode);
    $('#setup-panel').hidden = true;
    $('#auth-panel').hidden = false;
    $('#auth-email').focus();
  },
  'admin-mail': () => adminMenu('Почта', [['Подключить или сменить почту', 'admin-mail-connect'], ['Папки и расписание', 'admin-mail-settings']]),
  'admin-mail-connect': mailConnection,
  'admin-mail-settings': () => settings(false, 'mail'),
  'admin-storage': () => settings(),
  'admin-network': networkSettings,
  'admin-users': userList,
  'admin-user-edit': userForm,
  'admin-diagnostics': async () => {
    const data = await request('/api/admin/diagnostics');
    $('#dialog-content').innerHTML = `<div class="dialog-head"><h2>Технические ошибки</h2>${button('Закрыть', 'close')}</div>
      <p class="hint">${esc([data.mail.message, data.storage, ...(data.mail.issues || [])].filter(Boolean).join(' · ') || 'Нет текущих ошибок')}</p>`;
    if (!dialog.open) dialog.showModal();
  },
  'network-copy': async () => {
    const input = $('#connection-address');
    input.select();
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(input.value);
      notice('Адрес скопирован');
    }
  },
  'network-file': async (name) => {
    const form = $('#dialog form');
    const {selected} = await request('/api/admin/network-file', {});
    if (selected && form.isConnected) form.elements[name].value = selected;
  },
  'network-restart': async () => {
    await request('/api/admin/restart', {});
    dialog.close();
    notice('Сервер перезапускается. Подключитесь по сохранённому адресу.');
  },
  'storage-probe': async () => {
    const {free, marker} = await request('/api/admin/storage-check', {path: $('#dialog form').elements.storage.value});
    const message = {same: 'Метка соответствует реестру', different: 'Метка принадлежит другому реестру', missing: 'Служебной метки пока нет'}[marker];
    notice(`Запись и чтение доступны. ${message}.${free === null ? '' : ` Свободно: ${(free / 1073741824).toFixed(1)} ГиБ.`}`, marker === 'different');
  },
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
  'upload-folder': (id) => pick(false, id, true),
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
  complete: completeLetter,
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

};

document.addEventListener('click', (event) => {
  const trigger = event.target.closest('button[data-action]');
  if (trigger && actions[trigger.dataset.action]) Promise.resolve().then(() => actions[trigger.dataset.action](trigger.dataset.id)).catch((error) => notice(error.message, true));
});
$('#search').addEventListener('input', renderQueue);
$('#status').addEventListener('change', renderQueue);
$('#region-filter').addEventListener('change', renderQueue);
$('#import').addEventListener('click', () => pick(true));
$('#settings').addEventListener('click', () => adminMenu());
$('#account-password').addEventListener('click', changePassword);
$('#setup-connect').addEventListener('submit', (event) => {
  event.preventDefault();
  try {
    const address = new URL(event.target.elements.address.value);
    if (address.protocol !== 'https:' || address.username || address.password) throw new Error('Укажите HTTPS-адрес без логина и пароля');
    location.assign(address.href);
  } catch (error) {
    notice(error.message, true);
  }
});
$('#history-cancel').addEventListener('click', async () => {
  try {
    await request('/api/admin/history-cancel', {});
    await pollWorkspace();
  } catch (error) { notice(error.message, true); }
});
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
    if (state.mailStatus === 'idle' && state.catalog.admin) { await mailConnection(); return; }
    if (state.mailStatus === 'choose-folder' && state.catalog.admin) { await settings(true); return; }
    await request('/api/mail-check', {});
    setTimeout(() => updateMailStatus(true).catch((error) => notice(error.message, true)), 350);
  } catch (error) { notice(error.message, true); }
});
$('#mail-history').addEventListener('click', async () => {
  try {
    if (state.mailStatus === 'idle' && state.catalog.admin) { await mailConnection(); return; }
    if (state.mailStatus === 'choose-folder' && state.catalog.admin) { await settings(true); return; }
    mailHistory();
  } catch (error) { notice(error.message, true); }
});
letterPanel.addEventListener('change', (event) => {
  const input = event.target;
  if (input.id === 'informational') {
    mutate('information', { enabled: input.checked }, 'Отметка сохранена').catch((error) => { input.checked = !input.checked; notice(error.message, true); });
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
  if (!event.dataTransfer.types.includes('Files')) return;
  event.preventDefault();
  const zone = event.target.closest('[data-drop]');
  if (!zone) return;
  zone.classList.remove('dragging');
  const target = state.letter?.id;
  if (!target) return;
  const fallback = [...event.dataTransfer.files];
  const entries = [...event.dataTransfer.items].filter((item) => item.kind === 'file').map((item) => ({
    entry: item.webkitGetAsEntry?.(), file: item.getAsFile(),
  }));
  droppedFiles(entries, fallback).then((files) => uploadFiles(files, target, zone.dataset.drop))
    .catch((error) => notice(error.message, true));
});

let pollRunning = false;
let pollTimer;
async function pollWorkspace() {
  if (pollRunning) return;
  clearTimeout(pollTimer);
  pollRunning = true;
  try {
    const [progress, ...other] = await Promise.allSettled([request('/api/mail-progress'), updateMailStatus(), loadInbox()]);
    if (progress.status === 'fulfilled') renderHistory(progress.value);
    if ([progress, ...other].some((entry) => entry.status === 'rejected')) throw new Error('Сервер недоступен');
    const listed = state.inbox.find((row) => row.id === state.letter?.id);
    if (listed && listed.revision !== state.letter.revision) await openLetter(listed.id, false, true);
  } catch {
    $('#mail-indicator').title = 'Сервер недоступен';
  } finally {
    pollRunning = false;
    pollTimer = setTimeout(pollWorkspace, 3000);
  }
}

async function start() {
  const session = await request('/api/session');
  $('#app-version').textContent = session.version || '';
  if (!session.user) {
    const form = $('#auth-form');
    const minimumPasswordLength = 6;
    if (session.setup) {
      $('#auth-title').textContent = 'Создайте вход в реестр';
      $('#auth-description').textContent = `Введите рабочую почту и придумайте пароль администратора длиной от ${minimumPasswordLength} символов.`;
      $('#auth-email').type = 'email';
      $('#auth-password').autocomplete = 'new-password';
      $('#auth-password').minLength = minimumPasswordLength;
      $('#auth-submit').textContent = 'Создать аккаунт';
    }
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      const errorBox = $('#auth-error');
      errorBox.hidden = true;
      $('#auth-submit').disabled = true;
      try {
        if (session.setup && [...data.password].length < minimumPasswordLength) {
          throw new Error(`Укажите пароль длиной от ${minimumPasswordLength} символов.`);
        }
        await request('/api/login', { ...data, remember: Boolean(data.remember), setup: session.setup });
        location.reload();
      } catch (error) {
        errorBox.hidden = false;
        errorBox.textContent = error.message;
      } finally {
        $('#auth-submit').disabled = false;
      }
    });
    if (session.setup) $('#setup-panel').hidden = false;
    else {
      $('#auth-panel').hidden = false;
      $('#auth-email').focus();
    }
    return;
  }
  $('#account-name').textContent = session.user;
  state.user = session.user;
  $('#account-name').title = session.user;
  $('#account-actions').hidden = false;
  $('#application').hidden = false;
  [state.catalog] = await Promise.all([request('/api/catalog'), loadInbox()]);
  $('#mail-indicator').disabled = !state.catalog.admin;
  for (const selector of ['#settings', '#import', '#mail-history']) $(selector).hidden = !state.catalog.admin;
  $('#check').hidden = false;
  const setupMode = sessionStorage.getItem('bonit-setup-mode');
  sessionStorage.removeItem('bonit-setup-mode');
  if (state.catalog.admin && setupMode === 'server') await networkSettings();
  if (state.catalog.admin && setupMode === 'local') await settings();
  await openLetter(visibleLetters()[0]?.id);
  await pollWorkspace();
}
start().catch((error) => { letterPanel.setAttribute('aria-busy', 'false'); notice(error.message, true); });
