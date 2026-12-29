'use strict';

const $ = (selector) => document.querySelector(selector);
const letterPanel = $('#letter');
const queue = $('#letters');
const workspace = $('.workspace');
const letterSplitter = $('#letter-splitter');
const dialog = $('#dialog');
const picker = $('#picker');
const scansPage = location.pathname === '/scans';
const completenessPage = location.pathname === '/completeness';
const workbench = window.parent !== window ? window.parent.bonitWorkbench : null;
const state = { inbox: [], letter: null, target: null, catalog: {}, mailStatus: '' };
let draftForm;

if (workbench) {
  $('#workspace-nav').hidden = true;
  document.addEventListener('click', event => {
    const link = event.target.closest('a[href]');
    if (!link || link.target || link.hasAttribute('download') || event.defaultPrevented ||
        event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || link.dataset.scan) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || !['/', '/scans', '/completeness'].includes(url.pathname)) return;
    event.preventDefault();
    workbench.open(url.href);
  });
  dialog.addEventListener('cancel', event => {
    if (draftForm?.saving || draftForm?.dirty && !confirm('Закрыть форму без сохранения изменений?')) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    draftForm = null;
    workbench.draft(window, false, false);
  });
}
const updater = { status: null, revision: 0 };
const updateDialog = $('#update-dialog');
const updateInstallPhases = new Set(['downloading', 'draining', 'backup', 'installing', 'verifying', 'rolling_back']);
const updateOutcomePhases = new Set(['restarted', 'failed']);
const statusOptions = [['all', 'Все письма'], ['action', 'К обработке'], ['cloud', 'Ожидают файлы'], ['done', 'Обработаны'], ['verify', 'Уточнить регион или год'], ['ocr', 'Ошибки OCR']];
const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => entities[char]);
const option = (value, label, current) => `<option value="${esc(value)}" ${current === value ? 'selected' : ''}>${esc(label)}</option>`;
const button = (label, action, style = 'quiet', id = '') => `<button type="button" class="button ${style}" data-action="${action}" data-id="${esc(id)}">${esc(label)}</button>`;
const backToLetters = button('‹ К письмам', 'back', 'quiet back');
const pill = (text, type = '') => `<span class="pill ${type}">${esc(text)}</span>`;
const field = (label, name, value = '', type = 'text') => `<label class="field">${esc(label)}<input name="${name}" type="${type}" value="${esc(value)}"></label>`;
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', day: 'numeric', month: 'short' });
const fullDateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', dateStyle: 'medium', timeStyle: 'short' });
const regionSearchText = (value) => value.toLocaleLowerCase('ru').replaceAll('ё', 'е');
const regionMatches = (label, query) => regionSearchText(query).trim().split(/\s+/)
  .every((term) => regionSearchText(label).includes(term));

function formatMailDate(value, formatter) {
  const date = new Date(value?.replace(/^(\d+)-([A-Za-z]+)-(\d+) /, '$1 $2 $3 '));
  return Number.isNaN(date.getTime()) ? '' : formatter.format(date);
}

function approvalLabel(approval, action) {
  if (!approval) return '';
  const date = formatMailDate(approval.created?.replace(' ', 'T') + 'Z', fullDateFormatter);
  const actor = approval.full_name ? `${approval.full_name} (${approval.operator})` : approval.operator;
  return [action, actor || 'Исполнитель не указан', date].filter(Boolean).join(' · ');
}

function approvalBlock(approval, title, compact = false) {
  if (!approval) return '';
  const date = formatMailDate(approval.created?.replace(' ', 'T') + 'Z', fullDateFormatter);
  const actor = approval.full_name || approval.operator || 'Исполнитель не указан';
  return `<div class="approval-card${compact ? ' approval-card-compact' : ''}">
    <span class="approval-mark" aria-hidden="true">✓</span>
    <div class="approval-person">
      <span class="approval-label">${esc(title)}</span>
      <strong class="approval-name">${esc(actor)}</strong>
      ${approval.full_name && approval.operator ? `<span class="approval-login">${esc(approval.operator)}</span>` : ''}
    </div>
    ${date ? `<div class="approval-time"><span>Дата и время (МСК)</span><strong>${esc(date)}</strong></div>` : ''}
  </div>`;
}

function displayDate(row, formatter, label = false) {
  const candidates = [
    [row.received, 'Получено'],
    [row.sent, 'Отправлено'],
    [row.registered && row.registered.replace(' ', 'T') + 'Z', 'Зарегистрировано'],
  ];
  for (const [value, fieldName] of candidates) {
    const formatted = formatMailDate(value, formatter);
    if (formatted) return label ? `${fieldName} ${formatted} МСК` : formatted;
  }
  return '';
}

function fileSize(size) {
  if (size >= 1048576) return `${(size / 1048576).toFixed(1)} МБ`;
  if (size >= 1024) return `${Math.round(size / 1024)} КБ`;
  return `${size} Б`;
}

async function request(path, data, { keepPage = false, ...options } = {}) {
  const config = data === undefined ? options : {
    ...options,
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Bonit-Request': 'workspace' }, body: JSON.stringify(data),
  };
  const response = await fetch(path, config);
  if (response.status === 401 && path !== '/api/login' && !keepPage && !$('#application').hidden
      && !updater.awaitingRestart && !updater.reloading && !draftForm?.dirty && !draftForm?.saving) location.reload();
  const result = await response.json();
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
  if (filter === 'verify') return !row.informational && (!row.period ||
    ((!state.verifyYear || row.period===state.verifyYear) && (!row.region || !row.region_confirmed)));
  if (filter === 'ocr') return !!row.ocr_errors;
  return filter === 'all' || (filter === 'action' ? row.status !== 'done' : row.status === filter);
}

function visibleLetters() {
  const query = $('#search').value.toLocaleLowerCase().trim().split(/\s+/);
  const filter = $('#status').value;
  const region = $('#region-filter').value;
  return state.inbox.filter((row) => matchesStatus(row, filter) && (region === 'all' || (row.region || 'unknown') === region)
    && query.every((term) => `${row.subject} ${row.sender} ${row.region_name || 'Без региона'}`.toLocaleLowerCase().includes(term)));
}

function renderQueue() {
  const previous = queue.scrollTop;
  const focusedLetter = document.activeElement?.dataset.action === 'letter' ? document.activeElement.dataset.id : '';
  const currentStatus = $('#status').value;
  const triage = $('#show-unassigned');
  triage.hidden = !state.catalog.can_triage;
  triage.setAttribute('aria-pressed', $('#region-filter').value === 'unknown');
  triage.querySelector('.count').textContent = state.inbox.filter((row) => !row.region).length;
  $('#metrics').innerHTML = statusOptions.filter(([k]) => !['verify','ocr'].includes(k) || currentStatus===k || state.inbox.some(r => matchesStatus(r,k))).map(([filter, title]) => `<button type="button" class="metric" data-action="filter" data-id="${filter}" aria-pressed="${currentStatus === filter}"><span>${title}</span><strong>${state.inbox.filter((row) => matchesStatus(row, filter)).length}</strong></button>`).join('');
  const rows = visibleLetters();
  $('#queue-count').textContent = rows.length;
  if (!rows.length) {
    queue.innerHTML = `<p class="empty">${state.inbox.length ? 'Писем по этим фильтрам нет' : 'Здесь появятся входящие письма'}</p>`;
  } else if (workspace.dataset.view === 'table') {
    queue.innerHTML = `<table class="letters-table" aria-label="Входящие письма">
      <thead><tr><th scope="col">Отправитель</th><th scope="col">Тема</th><th scope="col">Регион</th><th scope="col">Дата</th><th scope="col">Пометки</th></tr></thead>
      <tbody>${rows.map((row) => `<tr data-letter="${esc(row.id)}" class="${state.target === row.id ? 'selected' : ''}">
        <td>${esc(row.sender || 'Отправитель неизвестен')}</td>
        <td><button type="button" class="letter-subject" data-action="letter" data-id="${esc(row.id)}" aria-current="${state.target === row.id}">${esc(row.subject || 'Без темы')}</button></td>
        <td>${esc(row.region_name || 'Без региона')}</td>
        <td><span class="timestamp">${displayDate(row, fullDateFormatter)}</span></td>
        <td><div class="table-statuses">${pill(row.status_name, row.status)}
          ${row.informational ? pill('Информационное письмо') : ''}</div></td>
      </tr>`).join('')}</tbody></table>`;
  } else {
    queue.innerHTML = rows.map((row) => `
    <button class="letter-row" type="button" data-action="letter" data-id="${row.id}" aria-current="${state.target === row.id}">
      <span class="row-line"><strong class="subject">${esc(row.subject || 'Без темы')}</strong><span class="timestamp">${displayDate(row, dateFormatter)}</span></span>
      <span class="sender">${esc(row.sender || 'Отправитель неизвестен')}</span>
      <span class="row-line row-meta"><span>${esc(row.region_name || 'Регион не определён')}</span>${pill(row.status_name, row.status)}</span>
    </button>`).join('');
  }
  queue.scrollTop = previous;
  if (focusedLetter) queue.querySelector(`[data-id="${focusedLetter}"]`)?.focus({ preventScroll: true });
}

let inboxRequest;
function loadInbox() {
  if (!inboxRequest) inboxRequest = fetchInbox().finally(() => { inboxRequest = null; });
  return inboxRequest;
}

async function fetchInbox() {
  const inbox = await request('/api/inbox');
  if (state.inboxLoaded && JSON.stringify(state.inbox) === JSON.stringify(inbox)) return;
  state.inboxLoaded = true;
  state.inbox = inbox;
  renderInboxRegions();
  renderQueue();
}

function renderInboxRegions() {
  const region = $('#region-filter').value;
  const regions = new Map(state.inbox.filter((row) => row.region).map((row) => [row.region, row.region_name]));
  $('#region-filter').innerHTML = option('all', 'Все регионы', region)
    + (state.catalog.can_triage ? option('unknown', 'Без региона', region) : '')
    + [...regions].sort((a, b) => a[1].localeCompare(b[1], 'ru')).map(([id, name]) => option(id, name, region)).join('');
}

function showFirstVisibleLetter() {
  workspace.classList.remove('show-letter');
  return openLetter(visibleLetters()[0]?.id);
}

let letterRequest = 0;
async function openLetter(id, reveal = false, preserve = false) {
  const sequence = ++letterRequest;
  const changed = state.letter?.id !== id;
  state.target = id;
  renderQueue();
  if (reveal) workspace.classList.add('show-letter');
  letterPanel.setAttribute('aria-busy', 'true');
  if (!id) {
    workspace.classList.remove('show-letter');
    state.letter = null;
    const emptyMessage = state.catalog.admin ? 'Импортируйте письмо EML или подключите почту в настройках.' : 'Здесь появятся письма по вашим регионам.';
    letterPanel.innerHTML = `<div class="empty"><h2>${state.inbox.length ? 'Выберите письмо' : 'Пока нет писем'}</h2><p>${state.inbox.length ? 'Откройте письмо в очереди, чтобы увидеть файлы и ссылки.' : emptyMessage}</p></div>`;
    letterPanel.setAttribute('aria-busy', 'false');
    return;
  }
  if (changed) {
    state.letter = null;
    letterPanel.innerHTML = `<div class="card-header">${backToLetters}</div><p class="empty">Открываем письмо…</p>`;
  }
  try {
    const row = await request(`/api/letters/${id}`);
    if (sequence !== letterRequest) return;
    state.letter = row;
    if (new URLSearchParams(location.search).get('letter') === id) workbench?.title(window, row.subject || 'Письмо');
    renderLetter(preserve);
    if (reveal && workspace.classList.contains('show-letter') && !letterSplitter.offsetWidth &&
        (workspace.dataset.view === 'table' || matchMedia('(max-width: 730px)').matches)) $('#letter-title')?.focus();
  } catch (error) {
    if (sequence !== letterRequest) return;
    if (changed || error.status === 404) {
      state.letter = null;
      letterPanel.innerHTML = `<div class="card-header">${backToLetters}</div><p class="empty">${esc(error.message)}</p>`;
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
const archiveLabels = { done: 'Распакован', pending: 'Ожидает распаковки', issues: 'Ошибка распаковки' };
const fileHasStorageIssue = (file) => file.state !== 'stored' || ['pending', 'issues'].includes(file.archive_state);

function fileRow(file, attention = false) {
  const pending = file.document && file.review === 'pending';
  const stored = file.state === 'stored';
  const label = file.kind || (file.document ? 'Тип не определён' : sourceLabels[file.source]);
  const problem = file.issue || (fileHasStorageIssue(file) ? 'Файл ещё не готов к учёту' : attention ? file.classification_problem : '');
  const review = pending && !file.review_problem && stored ? 'Готов к подтверждению' :
    { accepted: 'Принят', duplicate: 'Повтор', previous: 'Предыдущая редакция' }[file.review];
  const error=file.ocr_error;
  const retry=error?.retry_at ? 'Повтор в '+new Date(error.retry_at*1000).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'}) : 'Нужна проверка';
  const metadata = [label, file.form_code !== file.kind ? file.form_code : '', file.direction,
    file.document ? sourceLabels[file.source] : '', file.ocr || '', file.farm_reason ? (file.farm_proposed?'Предложено · ':'')+file.assigned_farm+' ('+file.farm_reason.toLowerCase()+')' : file.assigned_farm,
    review, fileSize(file.size)];
  return `<div class="file-row${attention ? ' needs-attention' : ''}">
    <div class="object"><div class="object-copy">
      <strong>${esc(file.name)}</strong><small>${esc(metadata.filter(Boolean).join(' · '))}</small>
      ${file.stale_farms ? `<small class="file-issue">Проверьте привязки после обновления племрегистра · ${file.stale_farms}</small>` : ''}
      ${file.owner_pages?.length?farmPageLinks(file):''}
      ${(file.farm_pages||[]).map(f=>farmPageLinks({...file,owner_pages:f.pages,farm_sections:f.sections},'',false,f.name)).join('')}
      ${error ? `<small class="file-issue">${esc(error.reason)} · Попыток ${error.attempts} · ${esc(retry)}</small>` : ''}
      ${stored && file.scan ? `<a href="/scans?file=${esc(file.id)}">ScanFDB · ${esc(file.scan)} →</a>` : ''}
      ${approvalBlock(file.approval, 'Подтвердил файл', true)}
      ${file.last_change ? `<small>${esc(approvalLabel(file.last_change, file.last_change.event))}</small>` : ''}
      ${file.relative_name?.includes('/') ? `<small>${esc(file.relative_name)}</small>` : ''}
      ${problem ? `<small class="file-issue">${esc(problem)}</small>` : ''}
    </div></div>
    <div class="inline-actions">
      ${attention && file.document && stored ? button('Уточнить', 'file-edit', 'secondary', file.id) : ''}
      ${error && stored && ['pending','accepted'].includes(file.review) ? button('Повторить OCR','ocr-retry','secondary',file.id) : ''}
      ${fileHasStorageIssue(file) && file.state !== 'hold' ? button('Повторить', 'file-retry', 'secondary', file.id) : ''}
      ${stored || file.document ? `<details class="file-actions"><summary>Действия</summary><div class="inline-actions">
        ${stored && file.file_format === '.pdf' && file.size <= 80 * 1048576 ? `<a class="button quiet" target="_blank" rel="noopener" href="/api/files/${file.id}">Открыть PDF ↗</a>` : ''}
        ${stored ? `<a class="button quiet" href="/api/files/${file.id}/source" download>Скачать исходник ↓</a>` : ''}
        ${file.document && stored ? button(file.assigned_farm?'Изменить хозяйство':'Привязать хозяйство','farm-assign','quiet',file.id) : ''}
        ${file.document && !(attention && stored) ? button('Изменить тип', 'file-edit', 'quiet', file.id) : ''}
        ${pending && stored && !file.review_problem ? button('Принять отдельно', 'file-accept', 'quiet', file.id) : ''}
      </div></details>` : ''}
    </div></div>`;
}

function documentGroup(title, files, attention = false) {
  if (!files.length) return '';
  return `<section class="document-group"><h4>${title}</h4>
    ${files.map((file) => fileRow(file, attention)).join('')}</section>`;
}

function letterFiles(row, attention, expanded, preserve, tableView) {
  const children = new Map();
  const parents = new Map();
  for (const file of row.files) {
    const siblings = children.get(file.parent_id) || [];
    siblings.push(file);
    children.set(file.parent_id, siblings);
    parents.set(file.id, file.parent_id);
  }
  const attentionBranches = new Set(attention);
  for (const fileId of attention) {
    let parent = parents.get(fileId);
    while (parent && !attentionBranches.has(parent)) {
      attentionBranches.add(parent);
      parent = parents.get(parent);
    }
  }

  function branch(file) {
    const content = fileRow(file, attention.has(file.id));
    if (!file.archive_state) return content;
    const members = children.get(file.id) || [];
    const needsAttention = attentionBranches.has(file.id);
    const open = expanded.get(file.id) ?? true;
    const archiveLabel = file.archive_state === 'done' && !members.length
      ? 'Распакован, файлов нет' : archiveLabels[file.archive_state];
    return `<details class="file-group" data-archive="${file.id}" ${open ? 'open' : ''}>
      <summary>${esc(file.name)} · ${archiveLabel}${needsAttention && file.archive_state === 'done' ? ' · Требует внимания' : ''}</summary>
      ${content}${members.map(branch).join('')}</details>`;
  }

  const roots = (children.get(null) || []).filter((file) => file.source !== 'original');
  const unlinked = roots.filter((file) => file.link_id == null);
  const archives = unlinked.filter((file) => file.archive_state);
  const attachments = unlinked.filter((file) => !file.archive_state);
  const linked = row.links.map((link) => `<div class="linked-files">
    ${linkRow(link, row.files)}${roots.filter((file) => file.link_id === link.id).map(branch).join('')}
  </div>`).join('');
  const upload = `<div class="upload-zone" data-drop="">Перетащите файлы или папки сюда</div>
    <div class="inline-actions">${button('Добавить файлы', 'upload', 'secondary')}${button('Добавить папку', 'upload-folder', 'secondary')}</div>`;
  if (tableView) {
    return `<div class="file-columns">
      <section class="file-column"><h3>Архивы</h3>${archives.map(branch).join('') || '<p class="hint">Архивов нет</p>'}</section>
      <section class="file-column"><h3>Вложения</h3>${attachments.map(branch).join('') || '<p class="hint">Вложений нет</p>'}${upload}</section>
      <section class="file-column"><h3>Файлы по ссылкам</h3>${linked || '<p class="hint">Облачных ссылок нет</p>'}</section>
    </div>`;
  }
  const documents = row.files.filter((file) => file.source !== 'original' && file.document && !file.archive_state);
  const attentionFiles = documents.filter((file) => attention.has(file.id));
  const ready = documents.filter((file) => !attention.has(file.id) && file.review === 'pending');
  const reviewed = documents.filter((file) => !attention.has(file.id) && file.review !== 'pending');
  const sourceFiles = [...archives, ...attachments.filter((file) => !file.document)];
  const sourcesOpen = (preserve ? $('.letter-archives')?.open : undefined)
    ?? (archives.length > 0 || sourceFiles.some((file) => attentionBranches.has(file.id)));
  const historyOpen = preserve && $('.document-history')?.open;
  return `<div class="file-list">
    ${linked ? `<section><h3>Файлы по ссылкам</h3>${linked}</section>` : ''}
    <section><h3>Документы</h3>${upload}
      ${documentGroup('Требуют внимания', attentionFiles, true)}
      ${documentGroup('Готовы к подтверждению', ready)}
      ${reviewed.length ? `<details class="document-history" ${historyOpen ? 'open' : ''}><summary>Уже проверены · ${reviewed.length}</summary>${reviewed.map((file) => fileRow(file)).join('')}</details>` : ''}
      ${sourceFiles.length ? `<details class="letter-archives" ${sourcesOpen ? 'open' : ''}><summary>Архивы и исходные материалы</summary>${sourceFiles.map(branch).join('')}</details>` : ''}
      ${!documents.length && !sourceFiles.length && !linked ? '<p class="hint">В письме нет документов.</p>' : ''}
    </section>
  </div>`;
}

function renderLetter(preserve = false) {
  const row = state.letter;
  const status = state.inbox.find((item) => item.id === row.id) || {};
  const dedicatedTab = workbench && new URLSearchParams(location.search).get('letter') === row.id;
  const bodyOpen = preserve ? $('.mail-body')?.open : dedicatedTab;
  const expanded = new Map(preserve ? [...letterPanel.querySelectorAll('details[data-archive]')]
    .map((node) => [node.dataset.archive, node.open]) : []);
  const storageIssues = row.files.filter(fileHasStorageIssue);
  const originalIssues = storageIssues.filter((file) => file.source === 'original');
  const classificationIssues = row.files.filter((file) =>
    file.document && file.review === 'pending' && file.classification_problem);
  const attention = new Set([...storageIssues, ...classificationIssues].map((file) => file.id));
  const blockers = [];
  const farmsInLetter=[...new Set(row.files.filter(f=>f.document && f.assigned_farm).flatMap(f=>f.assigned_names||[f.assigned_farm]))];
  const needsRegion = !row.region || !row.period || row.region_conflict;
  const regionAction = Object.keys(state.catalog.regions).length
    ? button(!row.region ? 'Назначить регион' : needsRegion ? 'Уточнить регион и год' : !row.region_confirmed ? 'Подтвердить регион и год' : 'Изменить', 'region', needsRegion || !row.region_confirmed ? 'secondary' : 'quiet')
    : '<small>Регион может назначить администратор</small>';
  if (needsRegion) blockers.push(row.region_conflict ? 'Есть разные варианты региона. Уточните регион и год.' : 'Укажите регион и отчётный год.');
  if (row.layout_pending) blockers.push(row.layout_issue || 'Файлы ожидают раскладки по папкам.');
  if (!row.parsed) blockers.push(row.import_issue || 'Письмо ещё обрабатывается.');
  if (row.links.some((link) => !link.confirmed && link.status !== 'ignored')) {
    blockers.push('Завершите загрузку файлов по открытым ссылкам.');
  }
  if (storageIssues.length) blockers.push('Устраните ошибки хранения и распаковки в списке файлов.');
  if (classificationIssues.length) blockers.push('Уточните типы или направления документов, отмеченных в списке.');
  const tableView = workspace.dataset.view === 'table';
  const fileView = state.fileView || workspace.dataset.view;
  const subject = esc(row.subject || 'Без темы');
  const letterUrl = '/?letter=' + encodeURIComponent(row.id);
  const newTab = workbench
    ? button('Открыть во вкладке', 'work-letter', 'quiet', row.id)
    : `<a class="button quiet" href="/workspace?open=${encodeURIComponent(letterUrl)}">Открыть во вкладке</a>`;
  const sender = esc(row.sender || 'Отправитель неизвестен');
  const date = esc(displayDate(row, fullDateFormatter, true));
  const statusPill = pill(status.status_name || 'Письмо', status.status || '');
  const statuses = tableView
    ? `<div class="table-statuses">${statusPill}${row.informational ? pill('Информационное письмо') : ''}</div>`
    : statusPill;
  letterPanel.innerHTML = `<header class="card-header">
    ${backToLetters}
    <div class="card-top"><h2 tabindex="-1" id="letter-title" title="${subject}">${subject}</h2>${statuses}</div>
    ${dedicatedTab ? '' : newTab}
    <p class="metadata"><span>${sender}</span>${date ? `<span>${date}</span>` : ''}</p>
    ${approvalBlock(row.approval, 'Обработал письмо')}
    ${row.last_change ? `<p class="metadata">${esc(approvalLabel(row.last_change, row.last_change.event))}</p>` : ''}
    <div class="region-strip"><div><small>Регион и отчётный год</small><strong>${esc(row.region_name || 'Регион не определён')}${row.period ? ` · ${esc(row.period)}` : ' · год не указан'}</strong></div>${regionAction}</div>
    ${farmsInLetter.length?`<p class="metadata farm-names">${row.region_confirmed?'Хозяйства':'Предложенные хозяйства'} · ${esc(farmsInLetter.slice(0,3).join(', '))}${farmsInLetter.length>3?' и ещё '+(farmsInLetter.length-3):''}</p>`:''}
    <details class="mail-body" ${bodyOpen || originalIssues.length ? 'open' : ''}><summary>Исходное письмо</summary>
      <p class="body-text">${esc(row.body || 'В письме нет текста.')}</p>
      ${row.files.filter((file) => file.source === 'original' && file.state === 'stored').map((file) => `<a class="button quiet" href="/api/files/${file.id}/source" download>Скачать EML ↓</a>`).join('')}
      ${originalIssues.map((file) => fileRow(file, true)).join('')}</details>
  </header><div class="sections">
    <div class="file-views queue-views" role="group" aria-label="Вид файлов письма">
      ${[['list', 'Список'], ['table', 'Таблица']].map(([view, label]) => `<button type="button" class="button quiet"
        data-action="file-view" data-id="${view}" aria-pressed="${fileView === view}" aria-controls="letter-files">${label}</button>`).join('')}
    </div>
    <div id="letter-files">${letterFiles(row, attention, expanded, preserve, fileView === 'table')}</div>
    <div class="footer"><label class="check-label"><input id="informational" type="checkbox" ${row.informational ? 'checked' : ''}> Информационное письмо</label>
      <div>${row.completed ? '' : `<button class="button primary" type="button" data-action="complete" ${blockers.length || completing === row.id ? 'disabled' : ''}>Подтвердить и завершить обработку</button>`}
      ${blockers.length && !row.completed ? `<ul class="completion-blockers">${blockers.map((item) => `<li>${esc(item)}</li>`).join('')}</ul>` : ''}</div>
    </div>
  </div>`;
}

function renderRegistryRow(row, file) {
  const symbol = { accepted: '✓', missing: '✕', pending: '○', unavailable: '!', indexing: '○',
    online_received: '✓', online_missing: '✕' }[file.status];
  const heading = file.form_code || file.name;
  const description = file.form_code && file.id ? file.name : file.direction;
  row.innerHTML = `<span><span class="registry-file-name">${esc(heading)}</span>${description ? `<small>${esc(description)}</small>` : ''}</span><span class="registry-file-status ${esc(file.status)}">
    <span aria-hidden="true">${symbol}</span> ${esc(file.status_name)}</span>`;
}

function showRegistryFile(file, region, name, period, row, refresh) {
  const receiptDate = formatMailDate(file.received, fullDateFormatter);
  const renderFields = (fields) => `<dl class="registry-file-details">${fields
    .filter(([, value]) => value)
    .map(([label, value]) => `<dt>${label}</dt><dd>${esc(value)}</dd>`).join('')}</dl>`;
  const mailDetails = file.id ? renderFields([
    ['Отправитель письма', file.sender || 'Не указан'],
    ['Письмо получено', receiptDate ? `${receiptDate} МСК` : 'Дата получения неизвестна'],
  ]) : '';
  const fields = [
    ['Отчётный год', period], ['Регион', name], ['Тип документа', file.kind], ['Номер формы', file.form_code],
    ['Лист книги', file.sheet], ['Направление', file.direction], ['Хозяйство', file.farm], ['Статус', file.status_name],
    ['Тема письма', file.subject],
    ['Источник файла', file.source], ['Исходный путь', file.relative_name], ['Формат', file.file_format],
    ['Размер', file.id ? fileSize(file.size) : ''],
    ['Распознавание', file.ocr], ['Признаки классификации', file.evidence], ['Причина ошибки', file.issue],
  ];
  const details = renderFields(fields);
  if (typeof file.online_received === 'boolean') {
    formDialog(file.name, `${details}<p class="hint">Форму заполняют по ссылке на сайте института.</p>
      <fieldset class="receipt-options"><legend>Отметка о получении</legend>
        <label class="check-label"><input type="radio" name="received" value="yes" ${file.online_received ? 'checked' : ''}> Получен</label>
        <label class="check-label"><input type="radio" name="received" value="no" ${file.online_received ? '' : 'checked'}> Не получен</label>
      </fieldset>`,
    (data) => request(`/api/completeness/${period}/${encodeURIComponent(region)}`,
      {form_code: file.form_code, received: data.received === 'yes'}),
    async (result) => {
      Object.assign(file, result);
      if (refresh) await refresh(); else renderRegistryRow(row, file);
    });
    return;
  }
  $('#dialog-content').innerHTML = `<div class="dialog-head"><h2>${esc(file.name)}</h2>${button('Закрыть', 'close')}</div>
    ${mailDetails}
    ${file.email_id || file.downloadable ? `<div class="inline-actions">
      ${file.email_id ? `<a class="button secondary" href="/?letter=${encodeURIComponent(file.email_id)}" title="Открыть исходное письмо">Письмо</a>` : ''}
      ${file.downloadable ? `<a class="button secondary" href="/api/files/${esc(file.id)}/source" download>${file.sheet ? 'Скачать книгу Excel' : 'Скачать файл'}</a>` : ''}
    </div>` : ''}
    ${details}`;
  dialog.showModal();
}

async function openRegion(branch, region, name, period) {
  const list = branch.querySelector('.region-files');
  if (!branch.open || list.dataset.status) return;
  list.dataset.status = 'loading';
  list.textContent = 'Загрузка…';
  try {
    const data = await request(`/api/completeness/${period}/${encodeURIComponent(region)}`);
    const sections = [['reports', 'Отчётные документы'], ['appendices', 'Приложения']];
    list.innerHTML = sections.map(([section, title]) => `<section class="region-file-section"><h3>${title}</h3>
      <div class="registry-file-list"></div></section>`).join('');
    const containers = list.querySelectorAll('.registry-file-list');
    for (const [index, [section]] of sections.entries()) {
      const entries = data.files.filter((file) => file.section === section);
      if (!entries.length) containers[index].textContent = 'Нет записей';
      for (const file of entries) {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'registry-file-row';
        renderRegistryRow(row, file);
        row.addEventListener('click', () => showRegistryFile(file, region, name, period, row));
        containers[index].append(row);
      }
    }
    if (data.note) {
      const note = document.createElement('p');
      note.className = 'hint';
      note.textContent = data.note;
      list.prepend(note);
    }
  } catch (error) {
    list.textContent = error.message;
  } finally {
    delete list.dataset.status;
  }
}

function renderCompleteness() {
  const period = $('#completeness-year').value;
  const tree = $('#completeness-regions');
  const regions = Object.entries(state.catalog.regions).sort((a, b) => a[1].localeCompare(b[1], 'ru'));
  tree.replaceChildren();
  for (const [region, name] of regions) {
    const branch = document.createElement('details');
    branch.dataset.region = region;
    branch.innerHTML = `<summary>${esc(name)}</summary><div class="region-files" aria-live="polite"></div>`;
    branch.addEventListener('toggle', () => openRegion(branch, region, name, period));
    tree.append(branch);
  }
  $('#completeness-region-options').innerHTML = regions.map(([, name]) => option(name, name)).join('');
  filterCompletenessRegions();
}

function filterCompletenessRegions() {
  const query = $('#completeness-search').value.trim();
  const branches = [...$('#completeness-regions').children];
  for (const branch of branches) {
    const region = branch.dataset.region;
    branch.hidden = !regionMatches(`${state.catalog.regions[region]} ${region}`, query);
  }
  const empty = $('#completeness-empty');
  empty.hidden = branches.some((branch) => !branch.hidden);
  empty.textContent = branches.length ? 'Регионы по этому запросу не найдены' : 'Вам пока не назначены регионы';
}

function openMatchedCompletenessRegion() {
  const query = $('#completeness-search').value.trim();
  if (!query) return;
  const [branch, ...others] = [...$('#completeness-regions').children].filter((node) => !node.hidden);
  if (branch && !others.length) branch.open = true;
}

function formDialog(title, content, submit, afterSave) {
  $('#dialog-content').innerHTML = `<form><div class="dialog-head"><h2>${esc(title)}</h2>${button('Закрыть', 'close')}</div>${content}<p class="file-issue" role="alert" id="form-error"></p><div class="dialog-actions">${button('Отмена', 'close')}<button class="button primary" type="submit">Сохранить</button></div></form>`;
  const form = $('#dialog-content form');
  const draft = { dirty: false, saving: false };
  if (workbench) {
    draftForm = draft;
    const changed = () => {
      draft.dirty = true;
      workbench.draft(window, true, draft.saving);
    };
    form.addEventListener('input', changed);
    form.addEventListener('change', changed);
    form.addEventListener('click', event => {
      if (event.target.closest('#plan-defaults, #plan-clear, #add-part, [data-remove]')) changed();
    });
  }
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const submitButton = form.querySelector('[type=submit]');
    submitButton.disabled = true;
    draft.saving = true;
    workbench?.draft(window, draft.dirty, true);
    let result;
    try {
      result = await submit(Object.fromEntries(new FormData(form)));
      draft.dirty = false;
      workbench?.draft(window, false, false, true);
      if (form.isConnected && dialog.open) dialog.close();
    } catch (error) {
      if (form.isConnected && dialog.open) form.querySelector('#form-error').textContent = error.message;
      else notice(error.message, true);
      return;
    } finally {
      draft.saving = false;
      if (draftForm === draft) workbench?.draft(window, draft.dirty, false);
      submitButton.disabled = false;
    }
    if (afterSave) await afterSave(result).catch((error) => notice(error.message, true));
  });
  dialog.showModal();
  return form;
}

function yearField(saved, fallback) {
  const years = state.catalog.periods;
  const selected = years.includes(String(saved)) ? String(saved) : String(fallback);
  return `<label class="field">Отчётный год<select name="period">${years
    .map((year) => option(year, year, selected)).join('')}</select></label>`;
}

async function settings(showMailFolders = false, category = 'storage') {
  const mail = showMailFolders || category === 'mail';
  const config = await request('/api/settings');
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
    ${yearField(config.period, config.default_period)}
    <label class="check-label"><input type="checkbox" name="descendants" ${config.descendants ? 'checked' : ''}> Проверять вложенные папки</label>` : ''}`, async (data) => {
    if (mail) data.descendants = Boolean(data.descendants);
    const response = await request('/api/settings', data);
    notice(response.storage_error || 'Настройки сохранены', Boolean(response.storage_error));
  }, async () => { if (mail) await updateMailStatus(); });
  if (form.elements.database) form.elements.database.placeholder = 'Локальная папка профиля';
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
      if (state.target === id) {
        const visible = state.inbox.some((row) => row.id === id);
        await (visible ? openLetter(id, false, true) : showFirstVisibleLetter()).catch(() => {});
      }
    }
    throw error;
  }
  await loadInbox();
  if (action !== 'complete' && state.target === id) {
    if (action === 'region' && ($('#region-filter').value === 'unknown' || !state.inbox.some((row) => row.id === id))) {
      await showFirstVisibleLetter();
    } else {
      await openLetter(id, false, true);
    }
  }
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
    'choose-folder': 'Выберите папку почты', ready: 'Почта подключена',
    running: 'Проверяем почту', done: 'Почта проверена', error: 'Ошибка почты' }[info.state];
  indicator.title = [info.message, info.storage_issue, ...(info.issues || [])].filter(Boolean).join('\n');
  const check = $('#check');
  check.disabled = info.state === 'running' || (!state.catalog.admin && ['idle', 'choose-folder'].includes(info.state));
  check.textContent = info.state === 'running' ? 'Проверяем почту…' : 'Проверить почту';
  if (!scansPage && !completenessPage && (show || info.state !== state.mailStatus) && ['done', 'error'].includes(info.state)) await loadInbox();
  if (show || (state.mailStatus === 'running' && info.state !== 'running')) {
    notice(indicator.title || indicator.querySelector('span').textContent, info.state === 'error');
  }
  state.mailStatus = info.state;
}

function adminMenu(title = 'Администрирование', entries = [
  ...(!scansPage && !completenessPage ? [['Импорт EML','admin-eml']] : []),
  ['Почта', 'admin-mail'], ['Хранилище и база данных', 'admin-storage'],
  ['Совместная работа', 'admin-network'], ['Пользователи', 'admin-users'],
  ['Резервное копирование', 'registry-backup'], ['Обновление', 'admin-update'], ['Технические ошибки', 'admin-diagnostics'],
]) {
  $('#dialog-content').innerHTML = `<div class="dialog-head"><h2>${esc(title)}</h2>${button('Закрыть', 'close')}</div>
    <div class="admin-list">${entries.map(([label, action, id]) => button(label, action, 'secondary', id)).join('')}</div>`;
  if (!dialog.open) dialog.showModal();
}

function updateText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function renderUpdateProgress(selector, visible, value) {
  const meter = $(selector);
  meter.hidden = !visible;
  if (!Number.isFinite(value)) meter.removeAttribute('value');
  else if (!meter.hasAttribute('value') || meter.value !== value) meter.value = value;
}

function renderUpdate() {
  const status = updater.status;
  const release = state.catalog.admin ? status?.available : null;
  const offer = release && !release.dismissed;
  const maintenance = Boolean(status?.maintenance || updater.reconnecting);
  const reconnect = 'Сервер перезапускается. Подключение восстановится автоматически.';
  const banner = $('#update-banner');
  const bannerMessage = maintenance ? (updater.reconnecting ? reconnect : status.message || 'Сервер обновляется. Работа с реестром временно приостановлена.')
    : offer ? `Доступно обновление ${release.version}` : '';
  banner.hidden = !bannerMessage;
  banner.dataset.maintenance = maintenance;
  updateText($('#update-banner-message'), bannerMessage);
  $('#update-banner-open').hidden = !state.catalog.admin;
  renderUpdateProgress('#update-banner-progress', maintenance, status?.progress);

  if (!state.catalog.admin) return;
  const busy = Boolean(status?.busy || maintenance || updater.actionPending);
  const controlsUnavailable = !status || status.supported === false || busy || Boolean(updater.statusError);
  updateText($('#update-current-version'), status?.current_version || state.version || '—');
  const channel = $('#update-channel');
  channel.disabled = controlsUnavailable;
  if (!updater.actionPending && status?.channel) channel.value = status.channel;
  const message = updater.reconnecting ? reconnect : status?.message
    || (status?.supported === false ? 'Установка обновлений на этом сервере недоступна.'
      : status ? 'Проверьте наличие новой версии.' : 'Загружаем состояние обновления…');
  const statusMessage = $('#update-status-message');
  statusMessage.classList.toggle('file-issue', !updater.reconnecting && status?.phase === 'failed');
  updateText(statusMessage, message);
  renderUpdateProgress('#update-progress', busy, status?.progress);
  const error = updater.actionError || (updater.reconnecting ? '' : updater.statusError) || '';
  $('#update-error').hidden = !error;
  updateText($('#update-error'), error);

  $('#update-release').hidden = !release;
  updateText($('#update-release-title'), release ? `${release.prerelease ? 'Предварительная версия' : 'Версия'} ${release.version}` : '');
  const notes = $('#update-release-notes');
  notes.hidden = !release?.notes;
  updateText(notes, release?.notes || '');
  $('#update-release-warning').hidden = status?.trusted === false || status?.supported === false;
  $('#update-release-trust').hidden = status?.trusted !== false;
  $('[data-action="update-check"]').disabled = controlsUnavailable;
  const install = $('[data-action="update-install"]');
  install.hidden = !release;
  install.disabled = controlsUnavailable || status?.trusted === false;
  const later = $('[data-action="update-later"]');
  later.hidden = !offer;
  later.disabled = controlsUnavailable;
}

function reloadAfterUpdate() {
  if (updater.reloading || draftForm?.dirty || draftForm?.saving) return;
  updater.reloading = true;
  if (updateDialog.open) sessionStorage.setItem('bonit-reopen-update', '1');
  location.reload();
}

function acceptUpdateStatus(status) {
  if (typeof status.current_version !== 'string' || typeof status.maintenance !== 'boolean') {
    throw new Error('Сервер вернул неполное состояние обновления.');
  }
  const recovered = updater.awaitingRestart && (updateOutcomePhases.has(status.phase)
    || ((updater.reconnecting || !state.workspaceReady) && !updateInstallPhases.has(status.phase)));
  updater.status = status;
  updater.statusError = '';
  updater.reconnecting = false;
  updater.awaitingRestart = status.maintenance;
  renderUpdate();
  if (!status.maintenance && (recovered || (state.version && status.current_version !== state.version))) reloadAfterUpdate();
}

async function pollUpdateStatus() {
  if (updater.polling || updater.reloading) return;
  clearTimeout(updater.timer);
  updater.polling = true;
  const revision = updater.revision;
  const options = { keepPage: true, cache: 'no-store', signal: AbortSignal.timeout(6000) };
  try {
    if (updater.actionPending) return;
    const status = await request('/api/update-status', undefined, options);
    if (revision === updater.revision) acceptUpdateStatus(status);
  } catch (error) {
    if (revision !== updater.revision) return;
    updater.statusError = 'Не удалось получить состояние обновления. Проверка повторится автоматически.';
    if (updater.awaitingRestart || updateInstallPhases.has(updater.status?.phase)) {
      updater.awaitingRestart = true;
      updater.reconnecting = true;
    }
    renderUpdate();
    if (!updater.status) return;
    try {
      const health = await request('/api/health', undefined, { ...options, signal: AbortSignal.timeout(6000) });
      if (revision !== updater.revision || health.app !== 'bonit-report-intake' || health.maintenance || !health.version) return;
      const newInstance = !state.instanceId || !health.instance_id || health.instance_id !== state.instanceId;
      const statusUnavailableAfterRestart = updater.awaitingRestart && newInstance && (error.status === 404 || error.status === 401);
      if (statusUnavailableAfterRestart || (state.version && health.version !== state.version)) reloadAfterUpdate();
    } catch {
      // Keep the last known progress until the server answers again.
    }
  } finally {
    updater.polling = false;
    if (!updater.reloading) updater.timer = setTimeout(pollUpdateStatus, updater.awaitingRestart ? 1200 : 2500);
  }
}

function openUpdate() {
  if (!state.catalog.admin) return;
  if (dialog.open) {
    dialog.close();
    $('#settings').focus();
  }
  if (!updateDialog.open) updateDialog.showModal();
  renderUpdate();
  void pollUpdateStatus();
}

async function updateCommand(command, data = {}) {
  if (!state.catalog.admin || updater.actionPending || updater.reloading) return;
  updater.actionPending = true;
  updater.actionError = '';
  updater.revision += 1;
  renderUpdate();
  try {
    const status = await request(`/api/admin/update/${command}`, data, { keepPage: true, signal: AbortSignal.timeout(15000) });
    acceptUpdateStatus(status);
  } catch (error) {
    updater.actionError = error.status && error.message ? error.message : 'Не удалось завершить запрос к серверу. Проверьте состояние обновления.';
  } finally {
    updater.actionPending = false;
    renderUpdate();
    void pollUpdateStatus();
  }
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
    ...users.map((user) => [`${user.full_name ? `${user.full_name} · ` : ''}${user.login} · ${user.admin ? 'Администратор' : 'Оператор'}${user.enabled ? '' : ' · отключён'}`,
                             'admin-user-edit', user.login])]);
}

function userForm(login) {
  const user = state.users.find((item) => item.login === login);
  const form = formDialog(user ? 'Права пользователя' : 'Новый пользователь', `
    <label class="field">Логин<input name="login" value="${esc(login)}" required ${user ? 'readonly' : ''}></label>
    ${user?.full_name ? `<p class="hint">ФИО: ${esc(user.full_name)}</p>` : ''}
    <label class="field">Роль<select name="role">${option('operator', 'Оператор', user?.admin ? 'admin' : 'operator')}
      ${option('admin', 'Администратор', user?.admin ? 'admin' : 'operator')}</select></label>
    <label class="check-label"><input type="checkbox" name="enabled" ${user?.enabled !== false ? 'checked' : ''}> Доступ разрешён</label>
    <label class="check-label"><input type="checkbox" name="all_regions" ${user?.all_regions ? 'checked' : ''}> Все регионы</label>
    <fieldset class="operator-regions">
      <legend>Назначенные регионы <span class="count" data-region-count aria-live="polite"></span></legend>
      ${field('Поиск по названию или коду', 'region_query', '', 'search')}
      <div class="region-checklist">
        ${Object.entries(state.catalog.regions).map(([code, name]) => `<label class="check-label">
          <input type="checkbox" name="regions" value="${esc(code)}" ${user?.regions.includes(code) ? 'checked' : ''}>
          <span>${esc(`${code} — ${name}`)}</span></label>`).join('')}
        <p class="hint" data-region-empty hidden>По этому запросу регионов нет</p>
      </div>
    </fieldset>
    <label class="field">${user ? 'Новый пароль для сброса' : 'Пароль'}<input name="password" type="password" autocomplete="new-password" minlength="6" maxlength="256" ${user ? '' : 'required'}></label>`,
    (data) => request('/api/admin/users', {login: data.login, password: data.password,
      admin: data.role === 'admin', enabled: Boolean(data.enabled), all_regions: form.elements.all_regions.checked,
      regions: [...form.querySelectorAll('input[name="regions"]:checked')].map((item) => item.value)}),
    userList);
  const fieldset = form.querySelector('.operator-regions');
  const labels = [...fieldset.querySelectorAll('.check-label')];
  const count = fieldset.querySelector('[data-region-count]');
  function updateRegions() {
    const admin = form.elements.role.value === 'admin';
    form.elements.all_regions.disabled = admin;
    fieldset.hidden = admin || form.elements.all_regions.checked;
    count.textContent = form.querySelectorAll('input[name="regions"]:checked').length;
  }
  form.addEventListener('change', updateRegions);
  form.elements.region_query.addEventListener('input', (event) => {
    for (const label of labels) label.hidden = !regionMatches(label.textContent, event.target.value);
    fieldset.querySelector('[data-region-empty]').hidden = labels.some((label) => !label.hidden);
  });
  updateRegions();
}

function changePassword() {
  formDialog('Сменить пароль', `<label class="field">Текущий пароль<input name="current" type="password" autocomplete="current-password" maxlength="256" required></label>
    <label class="field">Новый пароль<input name="password" type="password" autocomplete="new-password" minlength="6" maxlength="256" required></label>`,
    (data) => request('/api/account/password', data), async () => location.reload());
}

const actions = {
  'admin-eml': () => { dialog.close(); pick(true); },
  'admin-mail': () => adminMenu('Почта', [['Подключить или сменить почту', 'admin-mail-connect'], ['Папка почты и отчётный год', 'admin-mail-settings']]),
  'admin-mail-connect': mailConnection,
  'admin-mail-settings': () => settings(false, 'mail'),
  'admin-storage': () => settings(),
  'admin-network': networkSettings,
  'admin-users': userList,
  'admin-user-edit': userForm,
  'admin-update': openUpdate,
  'update-close': () => updateDialog.close(),
  'update-check': () => updateCommand('check'),
  'update-install': () => updater.status?.available && updateCommand('install', { version: updater.status.available.version }),
  'update-later': () => updater.status?.available && updateCommand('later', { version: updater.status.available.version }),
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
  letter: (id) => {
    const current = new URLSearchParams(location.search).get('letter');
    if (workbench && current && current !== id) return workbench.open('/?letter=' + encodeURIComponent(id));
    return openLetter(id, true);
  },
  back: () => { workspace.classList.remove('show-letter'); queue.querySelector('[aria-current=true]')?.focus(); },
  'queue-view': (view) => {
    if (workspace.dataset.view === view) return;
    appearance.change({mail:view});
  },
  'file-view': (view) => {
    appearance.change({files:view});
    letterPanel.querySelector('[data-action="file-view"][aria-pressed="true"]').focus();
  },
  unassigned: () => {
    const regionFilter = $('#region-filter');
    const active = regionFilter.value === 'unknown';
    regionFilter.value = active ? 'all' : 'unknown';
    if (!active) {
      $('#status').value = 'all';
      $('#search').value = '';
    }
    return showFirstVisibleLetter();
  },
  filter: (id) => { state.verifyYear=''; $('#status').value = id; renderQueue(); $(`.metric[data-id="${id}"]`)?.focus(); },
  close: () => {
    if (!draftForm?.saving && (!draftForm?.dirty || confirm('Закрыть форму без сохранения изменений?'))) dialog.close();
  },
  'work-letter': id => workbench?.open('/?letter=' + encodeURIComponent(id), state.letter?.subject || 'Письмо'),
  import: () => pick(true),
  upload: (id) => pick(false, id),
  'upload-folder': (id) => pick(false, id, true),
  region: () => {
    const row = state.letter;
    const entries = Object.entries(state.catalog.regions).sort((a, b) => a[1].localeCompare(b[1], 'ru'));
    if (row.region && !state.catalog.regions[row.region]) entries.push([row.region, row.region_name || row.region]);
    const regionFilter = (query) => entries.filter(([code, name]) => regionMatches(`${code} ${name}`, query));
    const regionOptions = (items, value) => option('', 'Выберите регион', value) +
      items.map(([code, name]) => option(code, `${code} — ${name}`, value)).join('');
    const form = formDialog('Регион и отчётный год', `${field('Поиск по названию или коду', 'region_query', '', 'search')}<label class="field">Регион<select name="region" required>${regionOptions(entries, row.region)}</select></label>${yearField(row.period, state.catalog.default_period)}`,
      (data) => {
        if (state.letter?.id !== row.id) throw new Error('Письмо вышло из очереди. Откройте актуальную карточку.');
        return mutate('region', { ...data, previous: [row.region, row.period] }, row.region ? 'Регион подтверждён' : 'Письмо передано в регион');
      },
      async () => { if ($('#region-filter').value === 'unknown') $('#show-unassigned').focus(); });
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
  'farm-assign': id => {
    const letterId=state.letter.id;
    return farmAssign(id, () => openLetter(letterId,false,true));
  },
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
  'ocr-retry': async id => {
    const letterId=state.letter.id;
    await request('/api/files/'+encodeURIComponent(id)+'/retry-ocr',{});
    if (state.target===letterId) await openLetter(letterId,false,true);
    await loadInbox();
    notice('Файл поставлен в очередь на распознавание');
  },
  'file-retry': (id) => mutate('file', { id, operation: 'retry' }),

};

document.addEventListener('click', (event) => {
  const trigger = event.target.closest('button[data-action]');
  if (trigger && actions[trigger.dataset.action]) Promise.resolve().then(() => actions[trigger.dataset.action](trigger.dataset.id)).catch((error) => notice(error.message, true));
});
queue.addEventListener('click', (event) => {
  const row = event.target.closest('tr[data-letter]');
  if (row && !event.target.closest('button')) row.querySelector('button').click();
});

let paneDrag;
const paneMinimum = Number(letterSplitter.getAttribute('aria-valuemin'));
const paneMaximum = Number(letterSplitter.getAttribute('aria-valuemax'));
const paneWidth = () => Number(letterSplitter.getAttribute('aria-valuenow'));

function resizeLetterPanes(percent) {
  const width = Math.min(paneMaximum, Math.max(paneMinimum, Math.round(percent)));
  workspace.style.setProperty('--letter-queue-width', `${width}%`);
  letterSplitter.setAttribute('aria-valuenow', width);
}

letterSplitter.addEventListener('pointerdown', (event) => {
  if (event.button !== 0 || paneDrag) return;
  event.preventDefault();
  letterSplitter.setPointerCapture(event.pointerId);
  paneDrag = { id: event.pointerId, x: event.clientX, width: paneWidth() };
  workspace.classList.add('resizing-panes');
});
letterSplitter.addEventListener('pointermove', (event) => {
  if (event.pointerId !== paneDrag?.id) return;
  resizeLetterPanes(paneDrag.width + 100 * (event.clientX - paneDrag.x) / workspace.clientWidth);
});
letterSplitter.addEventListener('lostpointercapture', (event) => {
  if (event.pointerId !== paneDrag?.id) return;
  paneDrag = null;
  workspace.classList.remove('resizing-panes');
});
letterSplitter.addEventListener('keydown', (event) => {
  const widths = { ArrowLeft: paneWidth() - 2, ArrowRight: paneWidth() + 2, Home: paneMinimum, End: paneMaximum };
  if (!Object.hasOwn(widths, event.key)) return;
  event.preventDefault();
  resizeLetterPanes(widths[event.key]);
});

$('#search').addEventListener('input', renderQueue);
$('#status').addEventListener('change', () => {state.verifyYear='';renderQueue();});
$('#region-filter').addEventListener('change', renderQueue);
$('#settings').addEventListener('click', () => adminMenu());
$('#update-channel').addEventListener('change', (event) => updateCommand('channel', { channel: event.target.value }));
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
$('#mail-indicator').addEventListener('click', async () => {
  try { await mailConnection(); }
  catch (error) { notice(error.message, true); }
});
for (const selector of ['#logout', '#profile-logout']) $(selector).addEventListener('click', async () => {
  if (workbench && !workbench.canLogout()) return;
  try {
    await request('/api/logout', {});
    if (workbench) workbench.logout();
    else location.reload();
  }
  catch (error) { notice(error.message, true); }
});
$('#check').addEventListener('click', async () => {
  try {
    if (state.mailStatus === 'idle' && state.catalog.admin) { await mailConnection(); return; }
    if (state.mailStatus === 'choose-folder' && state.catalog.admin) { await settings(true); return; }
    await request('/api/mail-check', {});
    await updateMailStatus(true);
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
    if (updater.awaitingRestart || updater.reloading || workbench && !workbench.visible(window)) return;
    const updates = [updateMailStatus()];
    if (!scansPage && !completenessPage) updates.push(loadInbox());
    const results = await Promise.allSettled(updates);
    if (results.some((entry) => entry.status === 'rejected')) throw new Error('Сервер недоступен');
    const listed = state.inbox.find((row) => row.id === state.letter?.id);
    if (state.letter && state.target === state.letter.id) {
      if (!listed || (!state.letter.region && listed.region && $('#region-filter').value === 'unknown')) {
        await showFirstVisibleLetter();
      } else if (listed.revision !== state.letter.revision) {
        await openLetter(listed.id, false, true);
      }
    }
  } catch {
    $('#mail-indicator').title = 'Сервер недоступен';
  } finally {
    pollRunning = false;
    pollTimer = setTimeout(pollWorkspace, 3000);
  }
}

function renderAuthMode(setup) {
  $('#auth-title').textContent = setup ? 'Создайте администратора' : 'Войдите в аккаунт';
  $('#auth-description').textContent = setup
    ? 'Укажите рабочую почту и пароль от 6 символов. Администратор создаёт аккаунты операторов и назначает им доступ.'
    : 'Введите свой логин и пароль Bonit.';
  $('#auth-login-label').textContent = setup ? 'Рабочая почта администратора' : 'Логин или рабочая почта';
  $('#auth-email').type = setup ? 'email' : 'text';
  $('#auth-email').inputMode = setup ? 'email' : 'text';
  $('#auth-password').autocomplete = setup ? 'new-password' : 'current-password';
  $('#auth-password').minLength = setup ? 6 : 0;
  $('#auth-submit').textContent = setup ? 'Создать администратора' : 'Войти';
  $('#auth-network').hidden = !setup;
  $('#auth-connect').hidden = !setup;
}

async function start() {
  const session = await request('/api/session');
  state.version = session.version;
  state.instanceId = session.instance_id;
  $('#app-version').textContent = session.version || '';
  if (!session.user) {
    const form = $('#auth-form');
    let setup = session.setup;
    renderAuthMode(setup);
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      const errorBox = $('#auth-error');
      errorBox.hidden = true;
      $('#auth-submit').disabled = true;
      try {
        if (setup && [...data.password].length < 6) {
          throw new Error('Укажите пароль длиной от 6 символов.');
        }
        await request('/api/login', { email: data.email, password: data.password, remember: Boolean(data.remember), setup });
        if (setup) sessionStorage.setItem('bonit-setup-mode', data.network ? 'server' : 'local');
        location.reload();
      } catch (error) {
        let message = error.message;
        if (setup) {
          const current = await request('/api/session').catch(() => null);
          if (current?.user) {
            location.reload();
            return;
          }
          if (current && !current.setup) {
            setup = false;
            renderAuthMode(false);
            $('#auth-password').value = '';
            message = 'Администратор уже создан. Войдите в свой аккаунт.';
          }
        }
        errorBox.hidden = false;
        errorBox.textContent = message;
      } finally {
        $('#auth-submit').disabled = false;
      }
    });
    $('#auth-panel').hidden = false;
    $('#auth-email').focus();
    return;
  }
  if (session.needs_profile) {
    const form = $('#profile-form');
    const errorBox = $('#profile-error');
    $('#profile-login').textContent = session.user;
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      errorBox.hidden = true;
      $('#profile-submit').disabled = true;
      try {
        await request('/api/account/profile', { full_name: form.elements.full_name.value });
        location.reload();
      } catch (error) {
        if (error.status === 401) {
          location.reload();
          return;
        }
        errorBox.textContent = error.message;
        errorBox.hidden = false;
      } finally {
        $('#profile-submit').disabled = false;
      }
    });
    $('#profile-panel').hidden = false;
    $('#profile-name').focus();
    return;
  }
  $('#account-name').textContent = session.user;
  state.user = session.user;
  $('#account-name').title = session.user;
  let previousMail;
  window.addEventListener('bonit-layout', () => {
    const currentMail = appearance.value.mail + ':' + appearance.value.files;
    if (previousMail === currentMail) return;
    previousMail = currentMail;
    const view = appearance.value.mail === 'list' ? 'list' : 'table';
    state.fileView = appearance.value.files || (appearance.value.mail==='list'?'table':'list');
    workspace.dataset.view = view;
    for (const control of document.querySelectorAll('[data-action="queue-view"]')) {
      control.setAttribute('aria-pressed', control.dataset.id === view);
    }
    if (state.workspaceReady && !scansPage && !completenessPage) {
      renderQueue();
      if (state.letter) renderLetter(true);
    }
  });
  appearance.init(session.user);
  $('#account-actions').hidden = false;
  $('#inbox-page').hidden = completenessPage || scansPage;
  $('#scans-page').hidden = !scansPage;
  $('#completeness-page').hidden = !completenessPage;
  $(scansPage ? '#scans-nav' : completenessPage ? '#completeness-nav' : '#inbox-nav').setAttribute('aria-current', 'page');
  $('#application').hidden = false;
  void pollUpdateStatus();
  [state.catalog] = await Promise.all([request('/api/catalog'), scansPage || completenessPage ? null : loadInbox()]);
  const role = state.catalog.admin ? 'Администратор' : 'Оператор';
  $('#account-name').textContent = `${role} · ${session.full_name || session.user}`;
  $('#account-name').title = session.full_name
    ? `${role} · ${session.full_name} (${session.user})` : `${role} · ${session.user}`;
  $('#mail-indicator').disabled = !state.catalog.admin;
  $('#settings').hidden = !state.catalog.admin;
  $('#sections').hidden = false;
  $('#initials').textContent = (session.full_name || session.user).trim().split(/\s+/).slice(0,2).map(s=>s[0]).join('').toUpperCase();
  $('#profile-menu summary').title = $('#account-name').title;
  $('#check').hidden = false;
  renderUpdate();
  const reopenUpdate = sessionStorage.getItem('bonit-reopen-update');
  sessionStorage.removeItem('bonit-reopen-update');
  if (reopenUpdate && state.catalog.admin) openUpdate();
  const setupMode = sessionStorage.getItem('bonit-setup-mode');
  sessionStorage.removeItem('bonit-setup-mode');
  if (state.catalog.admin && setupMode === 'server') await networkSettings();
  if (state.catalog.admin && setupMode === 'local') await settings();
  if (scansPage) {
    await startScans();
  } else if (completenessPage) {
    document.title = 'Наполняемость — Приём отчётности';
    const { periods } = await request('/api/completeness');
    const requestedYear = new URLSearchParams(location.search).get('year');
    const currentPeriod = periods.includes(requestedYear) ? requestedYear : periods[0];
    $('#completeness-year').innerHTML = periods.map((period) => option(period, period, currentPeriod)).join('');
    await setupCoverage();
  } else {
    renderInboxRegions();
    const params=new URLSearchParams(location.search);
    if (params.get('filter')==='verify') {
      state.verifyYear=params.get('year');
      $('#status').value='verify';
      renderQueue();
    }
    const linkedLetter = new URLSearchParams(location.search).get('letter') || '';
    if (/^[a-f0-9]{32}$/.test(linkedLetter)) {
      await openLetter(linkedLetter, true).catch((error) => notice(error.message, true));
      const classify = new URLSearchParams(location.search).get('classify');
      if (state.letter?.id === linkedLetter && state.letter.files.some(f=>f.id===classify && f.document && !f.kind)) {
        actions['file-edit'](classify);
      }
    } else {
      await showFirstVisibleLetter();
    }
  }
  state.workspaceReady = true;
  await pollWorkspace();
}
start().catch((error) => { letterPanel.setAttribute('aria-busy', 'false'); notice(error.message, true); });

for (const menu of document.querySelectorAll('#profile-menu, .exports')) {
  document.addEventListener('click', event => {
    if (!menu.contains(event.target) || event.target.closest('button,a')) menu.open=false;
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && menu.open) {
      menu.open=false;
      menu.querySelector('summary').focus();
    }
  });
}
