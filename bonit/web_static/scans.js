'use strict';

async function startScans() {
  const page = $('#scans-page');
  document.title = 'Сканирование БД — Приём отчётности';
  let files = {}, pairs = [], selected = null, only = false, limit = 60, busy = false, timer, generation = 0, scrollYBefore = 0;
  let reviewOnly = false;
  let focus = new URLSearchParams(location.search).get('file') || '';
  const currentTab = params => params.get('tab')==='duplicates' ? 'pairs' : params.get('tab')==='register' ? 'register' : 'all';
  let tab = currentTab(new URLSearchParams(location.search));
  if(focus && tab==='all' && new URLSearchParams(location.search).get('detail')==='1') selected=focus;
  let book = null, entries = [], bookLimit = 60, latestVersion;
  const years = state.catalog.periods;
  function requestedYear() {
    const year = new URLSearchParams(location.search).get('year');
    return years.includes(year) ? year : years[0];
  }
  let bookYear = requestedYear(), loadedBookYear = '';
  let farmFiles = new Map(), scansLoaded=false;
  let bookView = new URLSearchParams(location.search).get('view')==='records' ? 'records' : 'matrix';
  const regionName = code => state.catalog.regions[code] || 'Регион не определён';
  function scanUrl(section) {
    const params = new URLSearchParams();
    if (section === 'pairs') params.set('tab', 'duplicates');
    if (section==='register') {
      params.set('tab','register');
      params.set('year',bookYear);
      if(bookView==='records') params.set('view','records');
    } else if (focus) params.set('file', focus);
    return '/scans' + (params.size ? '?' + params : '');
  }
  const savedView = localStorage.getItem('bonit-scans-view');
  let view = ['table','csv'].includes(savedView) ? savedView : 'list';
  let columns = [];
  const sheet = scanSheet(()=>{limit=60;draw();});
  const csvOpen = () => tab==='all' && view==='csv' && !selected;
  const colors = { 'Точная копия':'done', 'Разные версии':'cloud', 'Возможная копия':'review',
    'Конфликт':'error', 'Недостаточно данных':'review', ok:'done', partial:'review', error:'error' };
  const btn = (label, cmd, id='', primary=false) =>
    `<button type="button" class="button ${primary?'primary':'secondary'}" data-scan="${cmd}" data-key="${esc(id)}">${esc(label)}</button>`;
  const act = (label, cmd, id, active) => btn(label, cmd, id).replace('type="button"', `type="button" aria-pressed="${active}"`);
  const badge = f => pill(f.label, colors[f.status] || 'cloud');
  const letter = f => `<a href="/?letter=${esc(f.email_id)}" title="${esc(f.subject)}">Письмо ↗</a>`;
  const date = f => esc(displayDate(f,fullDateFormatter));
  const owner = f => esc(f.scan.farm || 'Хозяйство не определено');
  const details = f => `${esc(f.region || 'Без региона')} · ${esc(f.period || 'Без года')} · ${esc(f.kind || 'Уточните категорию')}`;
  const tag = f => f.current ? pill('Актуальная','done') : '';
  const fileLabel = f => `<b>${esc(f.name)}</b> ${tag(f)}<small>${date(f)} МСК</small>`;
  const table = (heads, rows) => `<div class="scan-scroll"><table><thead><tr>${heads.map(x=>`<th>${x}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
  const value = v => esc(v ?? 'Нет данных');
  const inputs = ['period','region','kind','status'];
  const elapsed = (x,y) => (Date.parse(y) - Date.parse(x)) / 86400000;
  page.innerHTML = `<div class="heading"><div><h1>Сканирование БД</h1><p id="book-version">СЕЛЭКС и картотека быков</p></div>
    <div class="scan-bar">${state.catalog.admin?btn('Племрегистр XLSX','import-book'):''}<span id="scan-view"></span>${btn('Обновить','refresh')}</div></div>
    <nav id="scan-tabs" aria-label="Подразделы сканера"></nav><div id="scan-filters">
    <div class="scan-bar scan-controls"><input type="search" aria-label="Поиск баз" id="scan-q" placeholder="Хозяйство, ИНН, КПП, NHOZ или файл">
    ${inputs.map((k,i)=>`<select id="scan-${k}" aria-label="${['Год','Регион','Категория','Результат'][i]}"></select>`).join('')}
    <span id="farm-filter"></span>${btn('Сбросить','reset')}</div></div>
    <div id="book-filters" hidden><div class="scan-bar book-controls">
      <label class="book-field">Отчётный год <select id="book-year">${years.map(y=>option(y,y,bookYear)).join('')}</select></label>
      <label class="book-field">Регион <select id="book-region" aria-label="Регион хозяйства"><option value="*">Все регионы</option></select></label>
      <div id="book-details" class="scan-bar" hidden>
      <input type="search" id="book-q" aria-label="Поиск по племрегистру" placeholder="Хозяйство, ИНН, адрес или файл">
      <select id="book-docs" aria-label="Файлы за выбранный год">
        <option value="">Все хозяйства</option><option value="yes">Есть файлы</option><option value="no">Без файлов</option>
      </select>
      <select id="book-status" aria-label="Связь с базой СЕЛЭКС">
        <option value="">Все связи СЕЛЭКС</option><option value="review">Спорные</option>
        <option value="suggested">Кандидаты</option><option value="confirmed">Подтвержденные</option>
        <option value="none">Без совпадений</option>
      </select>${btn('Сбросить','book-reset')}</div></div></div>
    <div id="scan-content"></div>`;
  const matrix = $('#farm-report');
  page.append(matrix);
  const report = farmReport(matrix,$('#book-year'),$('#book-region'),{register:true});
  const showingMatrix = () => tab==='register' && !selected && bookView==='matrix';
  function filters() {
    const all = Object.values(files);
    inputs.forEach((key,i)=>{
      const el = $('#scan-'+key), old = el.value;
      const options = key === 'status' ? (tab === 'all' ? all.map(f=>f.label) : pairs.map(p=>p.status)) : all.map(f=>f[key]);
      el.innerHTML = option('', ['Все годы','Все регионы','Все категории','Все результаты'][i]) +
        [...new Set(options.filter(Boolean))].sort().map(v=>option(v,key==='region' ? v+' · '+(state.catalog.regions[v]||'') : v,old)).join('');
    });
  }
  function matches(f) {
    const q = $('#scan-q').value.trim().toLowerCase();
    return [f.name, f.scan.farm, f.scan.nhoz, f.scan.nobl, f.subject, f.breeding?.inn, f.breeding?.kpp, ...(csvOpen()?f.cells:[])].join(' ').toLowerCase().includes(q) &&
      inputs.slice(0,3).every(k=>!$('#scan-'+k).value || $('#scan-'+k).value===f[k]);
  }
  function checkText(r, key) {
    const status = r.checks[key];
    if (status === 'unknown') return 'Недостаточно данных';
    if (key === 'district') return status === 'match' ? 'Район есть в адресе' : 'Район не найден в адресе';
    return status === 'match' ? 'Совпадает' : 'Отличается';
  }
  function breedingCard(f) {
    const m = f.breeding;
    if (!m) return '';
    if(m.manual) return `<section class="farm-match"><div class="farm-heading"><h3>Племрегистр</h3>${pill(m.label,m.review?'review':'cloud')}</div></section>`;
    const records = m.candidates || [];
    const heading = `<div class="farm-heading"><h3>Племрегистр</h3>
      ${pill(m.label, m.confirmed ? 'done' : m.suggested ? 'cloud' : 'review')}
      ${m.archive ? '<small>Год закреплён за версией № '+m.archive+'. Для изменений нажмите «Хозяйство файла».</small>' :
        m.linked ? btn('Отменить связь','unlink') : ''}</div>`;
    if (!records.length) {
      const facts = [m.inn && 'ИНН '+m.inn, m.kpp && 'КПП '+m.kpp, f.scan.district,
        m.recovered?.length && 'Из других справочников SHOZ · '+m.recovered.join(', ')];
      return `<section class="farm-match">${heading}${facts.some(Boolean) ? `<p>${esc(facts.filter(Boolean).join(' · '))}</p>` : ''}</section>`;
    }
    const addresses = new Set(records.map(r=>r.address.trim()).filter(Boolean));
    const fields = [
      ['name','Хозяйство',f.scan.farm],
      ['inn','ИНН',m.inn],
      ['kpp','КПП',m.kpp],
      ['district','Район и адрес',f.scan.district],
      ['breed','Основная порода',m.breed_label],
      ['activity','Категория и вид деятельности',f.kind],
    ];
    const header = records.map(r=>`<th scope="col">${esc(r.source_sheet||'Племрегистр')} · строка ${r.line}
      ${r.id===m.confirmed ? pill('Выбрано','done') : r.id===m.suggested ? pill('Предложено','cloud') : ''}</th>`).join('');
    const rows = fields.map(([key,title,source])=>{
      const recovered = m.recovered.includes(title);
      const cells = records.map(r=>{
        const text = key==='district' ? r.address : r[key];
        const status = r.checks[key];
        const label = status ? checkText(r,key) : '';
        return `<td class="${status||''}"><span class="farm-mobile">${r.source_sheet?esc(r.source_sheet)+' · ':''}Строка ${r.line}</span>${esc(text||'Нет данных')}
          ${label ? `<span class="farm-check">${status==='match'?'✓ ':status==='different'?'! ':''}${label}</span>` : ''}
          ${key==='district' && addresses.size>1 ? '<span class="farm-address">Сверьте площадку</span>' : ''}</td>`;
      }).join('');
      return `<tr><th scope="row">${title}</th><td><span class="farm-mobile">СЕЛЭКС</span>${esc(source||'Нет данных')}
        ${key==='breed' && m.breakdown?.length>1 ? '<small>'+esc(m.breakdown.map(([title,n])=>title+' · '+n).join(', '))+'</small>' : ''}
        ${recovered ? '<small>Из других справочников SHOZ</small>' : ''}</td>${cells}</tr>`;
    }).join('');
    const actions = records.map(r=>`<td>${m.confirmed===r.id ? pill('Выбрана строка '+r.line,'done') :
      m.archive?'Строка '+r.line:btn((m.linked?'Заменить на строку ':'Выбрать строку ')+r.line,'bind',r.id,m.suggested===r.id)}</td>`).join('');
    return `<section class="farm-match">${heading}
      <div class="farm-scroll"><table aria-label="Сравнение хозяйства с племрегистром">
      <thead><tr><th scope="col">Поле</th><th scope="col">СЕЛЭКС</th>${header}</tr></thead>
      <tbody>${rows}</tbody><tfoot><tr><td colspan="2">${esc(state.catalog.regions[f.region])} · ${esc(f.period || 'Без года')}</td>${actions}</tr></tfoot>
      </table></div></section>`;
  }
  function confirmBinding(f, entry) {
    const m = f.breeding;
    const row = m.candidates.find(r=>r.id===entry);
    const scope = `Связь действует для NOBL ${f.scan.nobl} и NHOZ ${f.scan.nhoz} в регионе «${state.catalog.regions[f.region]}».`;
    if (entry===null) return confirm('Отменить связь с племрегистром?\n\n'+scope);
    if (!row) return false;
    const warnings = [['kpp','КПП'],['district','Район'],['breed','Порода']]
      .filter(([k])=>row.checks[k]!=='match').map(([k,name])=>name+' · '+checkText(row,k));
    return confirm([`${m.linked?'Заменить связь на':'Выбрать'} строку ${row.line}?`,row.name,row.address,
      row.kpp && 'КПП '+row.kpp,row.activity,row.breed,...warnings,scope].filter(Boolean).join('\n'));
  }
  function database(f) {
    const metrics = Object.entries(f.metrics).map(([k,v])=>[esc(k),value(v)]);
    return `<article><div class="scan-bar"><h2>${esc(f.name)}</h2>${badge(f)} ${tag(f)}
      ${letter(f)} ${!['running','queued'].includes(f.status)?btn('Повторить проверку','retry',f.id):''}</div>
      ${f.breeding?.candidates?.length ? '' : `<p>${owner(f)} · ${details(f)}</p>`}
      ${breedingCard(f)}
      ${f.region && f.period && f.region_confirmed ? '<div class="farm-actions">'+btn('Хозяйство файла','assign',f.id)+
        `<a href="/completeness?section=farms&year=${esc(f.period)}">Сдача за ${esc(f.period)} год →</a></div>` : ''}
      <small>NHOZ ${value(f.scan.nhoz)} · NOBL ${value(f.scan.nobl)} · ${esc(f.scan.region)} · ${esc(f.scan.type)} · ${fileSize(f.size)}</small>
      <small>SHA-256 · ${esc(f.sha256)}</small>
      ${f.issue?`<p class="file-issue">${esc(f.issue)}</p>`:''}
      ${metrics.length ? table(['Показатель','Значение'],metrics) : ''}</article>`;
  }
  function results() {
    const all = Object.values(files).reverse();
    const status = $('#scan-status').value;
    const items = tab==='pairs' ? pairs.filter(p=>(!focus || [p.a,p.b].includes(focus)) &&
      (!status||p.status===status) && (matches(files[p.a])||matches(files[p.b]))) :
      all.filter(f=>(!focus||focus===f.id) && (!status||f.label===status) && matches(f) && (!reviewOnly || f.breeding?.review));
    if (csvOpen()) return sheet.render(columns,items,limit);
    if (!items.length) return `<p class="empty">${!all.length?'В доступных письмах пока нет сохранённых FDB.':'Нет совпадений по заданным условиям.'}</p>`;
    const rows = items.slice(0,limit).map(item=>{
      if (tab==='all') {
        const f=item;
        return [fileLabel(f),owner(f)+`<small>${details(f)}</small>`,badge(f)+`<small>${f.breeding?.review ? pill(f.breeding.label,'review') : esc(f.breeding?.label)}</small><small>${esc(f.issue)}</small>`,
          `<div class="scan-bar">${letter(f)}${btn(f.breeding?.review?'Сверить':'Показатели','file',f.id,f.breeding?.review)}</div>`];
      }
      const p=item, a=files[p.a], b=files[p.b];
      const decision = p.separate?'Самостоятельные базы':p.linked?'Одна серия':p.reason;
      return [`<b>${owner(a.scan.farm?a:b)}</b><small>NHOZ ${esc(a.scan.nhoz||b.scan.nhoz||'—')} · ${details(a)}</small>`,
        fileLabel(a),fileLabel(b),pill(p.status,colors[p.status])+`<small>${esc(decision)}</small>`,btn('Сравнить →','compare',p.a+':'+p.b,true)];
    });
    const heads=tab==='all'?['Файл','Хозяйство','Сканирование','Действия']:['Хозяйство','Первый файл','Повторное поступление','Результат','Действие'];
    return `<p>Найдено · ${items.length}</p>` + (view==='table'?table(heads,rows):
      `<div class="scan-grid">${rows.map(r=>`<article><div>${r[0]}</div><div class="scan-source">${r.slice(1,-2).map(c=>`<div>${c}</div>`).join('')}</div>
      <div class="scan-bar"><div>${r.at(-2)}</div>${r.at(-1)}</div></article>`).join('')}</div>`)
      + (items.length>limit?btn('Показать ещё','more'):'');
  }
  function comparison(p) {
    const a=files[p.a], b=files[p.b];
    const keys=[...new Set([...Object.keys(a.metrics),...Object.keys(b.metrics)])];
    const rows = [...keys.map(k=>[k,a.metrics[k],b.metrics[k]]),
      ['Хозяйство',a.scan.farm,b.scan.farm],
      ['Регион',a.region,b.region],['Год',a.period,b.period],['Категория',a.kind,b.kind],
      ['NOBL',a.scan.nobl,b.scan.nobl],['NHOZ',a.scan.nhoz,b.scan.nhoz],
      ['SHA-256',a.sha256,b.sha256]].filter(([,x,y])=>!only || x!==y)
      .map(([k,x,y])=>{
        let label=x==null||y==null?'Нет данных':x===y?'Без изменений':'Изменилось';
        if(x!==y && /^\d{4}-\d{2}-\d{2}$/.test(x) && /^\d{4}-\d{2}-\d{2}$/.test(y))
          label=(y>x?'+':'')+elapsed(x,y)+' дн.';
        if(typeof x==='number' && typeof y==='number' && x!==y && !['NHOZ','NOBL'].includes(k)) label=(y>x?'+':'')+Number((y-x).toFixed(6));
        return [esc(k),value(x),value(y),pill(label,x!==y?'cloud':'')];
      });
    const body = !rows.length?'<p>Различий нет</p>':view==='table'?table(['Показатель','А · Первый файл','Б · Повторное поступление','Изменение'],rows):
      rows.map(r=>`<div class="scan-diff"><b>${r[0]}</b><span>А · ${r[1]}</span><span>Б · ${r[2]}</span>${r[3]}</div>`).join('');
    return `<div class="scan-bar"><h2>Сравнение версий</h2>${pill(p.status,colors[p.status])}${esc(p.reason)}</div>
      <div class="scan-grid">${[a,b].map((f,i)=>`<article><div class="scan-bar"><div>${i?'Б':'А'} · ${fileLabel(f)}</div>${letter(f)}${badge(f)}</div></article>`).join('')}</div>
      <aside class="scan-advice"><strong>Рекомендация сканера</strong>
        <p>${esc(p.advice)}</p>
        ${p.notes.length?`<ul>${p.notes.map(note=>`<li>${esc(note)}</li>`).join('')}</ul>`:''}
      </aside>
      ${approvalBlock(p.actor,'Последнее решение по паре',true)}
      <label class="scan-bar"><input id="scan-only"  type="checkbox" ${only?'checked':''}>Только различия</label>${body}
      <div class="scan-bar scan-controls">${p.separate?'Самостоятельные базы':p.linked?'Одна серия':'Выбор версии не меняет статус приёма.'}
      ${p.separate||p.linked?btn('Отменить решение','undo'):''}
      ${!p.separate?btn('Разные базы','separate'):''}
      ${p.selectable?btn('Выбрать А','choose',a.id)+btn('Выбрать Б','choose',b.id):''}</div>`;
  }
  function registerFilters() {
    const region = $('#book-region'), old = region.value;
    const codes = [...new Set(entries.map(row=>row.region))];
    codes.sort((a,b)=>regionName(a).localeCompare(regionName(b),'ru'));
    region.innerHTML = option('*','Все регионы',old) +
      codes.map(code=>option(code,regionName(code),old)).join('');
  }
  function registerTable() {
    if (loadedBookYear!==bookYear) return '<p class="empty" role="status">Загрузка файлов…</p>';
    if (!book) return `<div class="book-empty"><h2>Племрегистр пока не загружен</h2>
      <p>${state.catalog.admin ? 'Нажмите «Племрегистр XLSX» вверху и выберите книгу.' :
        'Попросите администратора загрузить книгу XLSX.'}</p>
      <p>Здесь появятся хозяйства и их файлы.</p></div>`;
    if (!entries.length) return '<p class="empty">В этой версии нет записей по доступным регионам.</p>';
    const links = new Map();
    for (const f of Object.values(files)) {
      const m = f.breeding;
      if (f.period!==bookYear || (m?.archive || latestVersion)!==book.id) continue;
      for (const row of m?.candidates || []) {
        if (m.confirmed && !m.manual && m.confirmed!==row.id) continue;
        const status = m.confirmed ? 'confirmed' : m.review ? 'review' :
          m.suggested===row.id ? 'suggested' : 'alternative';
        if (!links.has(row.id)) links.set(row.id,[]);
        links.get(row.id).push({f,status});
      }
    }
    const labels = {confirmed:'Подтверждено',review:'Сверить',suggested:'Кандидат',alternative:'Другой вариант'};
    const q = $('#book-q').value.trim().toLowerCase(), code = $('#book-region').value;
    const filter = $('#book-status').value, presence = $('#book-docs').value;
    const rows = entries.filter(r=>{
      if (code!=='*' && code!==r.region) return false;
      const docs = farmFiles.get(r.id) || [];
      if (presence && (presence==='yes') !== !!docs.length) return false;
      const matches = links.get(r.id) || [];
      if (filter==='none' ? matches.length : filter && !matches.some(x=>x.status===filter)) return false;
      return !q || [r.name,r.inn,r.kpp,r.ogrn,r.line,r.source_sheet,r.address,r.activity,r.breed,regionName(r.region),
        ...docs.flatMap(f=>[f.name,f.subject]),...matches.flatMap(({f})=>[f.scan.farm,f.scan.nhoz,f.scan.nobl])].join(' ').toLowerCase().includes(q);
    });
    const body = rows.slice(0,bookLimit).map(r=>{
      const matches = links.get(r.id) || [];
      const actions = matches.filter(x=>!filter||filter===x.status).map(({f,status})=>
        `<div class="book-link">${btn(labels[status]+' · NHOZ '+f.scan.nhoz,'file',f.id,status==='review')}
          <small>${esc(f.name)} · ${esc(f.period||'Без года')}</small></div>`).join('');
      const documents = farmFiles.get(r.id) || [];
      return [`<button class="farm-title" data-scan="card" data-key="${r.id}">${esc(r.name||'Без названия')}</button>
        <small>${r.source_sheet?esc(r.source_sheet)+' · ':''}Строка ${r.line}</small>`, esc(regionName(r.region)),
        `${esc(r.activity)}<small>${esc(r.breed)}</small>`, esc(r.address),
        btn('Файлы · '+documents.length,'farm-files',r.id),
        actions || '<small>Нет совпадения</small>'];
    });
    return `<div class="farm-actions"><span>Строк реестра · ${rows.length} из ${entries.length}</span>
      <a href="/completeness?section=farms&amp;year=${bookYear}">Сдача по хозяйствам →</a></div>` +
      (body.length ? table(['Хозяйство','Регион','Деятельность и порода','Адрес','Файлы за '+bookYear,'Базы СЕЛЭКС'],body) :
        '<p class="empty">Нет записей по заданным условиям.</p>') +
      (rows.length>bookLimit ? btn('Показать ещё','book-more') : '');
  }
  function draw() {
    const inBook = tab==='register';
    $('#scan-view').innerHTML = inBook && !selected
      ? act('Документы','book-view','matrix',bookView==='matrix')+act('Сведения','book-view','records',bookView==='records')
      : inBook ? '' : act('Список','view','list',view==='list'||(view==='csv'&&!csvOpen()))+
      act('Таблица','view','table',view==='table')+
      (tab==='all'&&!selected?act('Таблица CSV','view','csv',csvOpen()):'');
    $('#scan-q').placeholder = csvOpen()?'Поиск по всем столбцам':'Хозяйство, ИНН, КПП, NHOZ или файл';
    const tabs = [['all','Все базы',scansLoaded?Object.keys(files).length:null],
      ['pairs','Поиск дублей',scansLoaded?pairs.length:null],
      ['register','Племрегистр',inBook && book && bookView==='records' ? entries.length : null]];
    $('#scan-tabs').innerHTML = tabs.map(([key,title,count]) =>
      `<a href="${esc(scanUrl(key))}" data-scan="tab" data-key="${key}" ${key===tab?'aria-current="page"':''}>${title}${count===null?'':` <span>${count}</span>`}</a>`).join('') +
      (focus&&!inBook?btn('Снять фильтр файла','unfocus'):'');
    const count = Object.values(files).filter(f=>f.breeding?.review && (!focus || focus===f.id) &&
      (!$('#scan-status').value || $('#scan-status').value===f.label) && matches(f)).length;
    $('#farm-filter').innerHTML = tab==='all' && (count || reviewOnly)
      ? act('Спорные · '+count,'review','',reviewOnly) : '';
    $('#scan-filters').hidden = !!selected || inBook;
    $('#book-filters').hidden = !!selected || !inBook;
    $('#book-details').hidden=bookView!=='records';
    const box=$('#scan-content');
    matrix.hidden=!showingMatrix();
    box.hidden=showingMatrix();
    if(showingMatrix()) {
      box.replaceChildren();
      return;
    }
    box.classList.toggle('book-list',inBook && !selected);
    if (!selected && inBook) {
      box.innerHTML = registerTable();
      return;
    }
    if (!selected) {
      const top = $('#scan-sheet')?.scrollTop || 0;
      box.innerHTML = results();
      if(csvOpen()) {
        sheet.bind();
        $('#scan-sheet').scrollTop=top;
      }
    }
    else {
      const pair = pairs.find(p=>p.a+':'+p.b===selected);
      box.innerHTML = btn(inBook?'← К племрегистру':tab==='pairs'?'← К поиску дублей':reviewOnly?'← К спорным базам':'← Ко всем базам','back')+(pair?comparison(pair):files[selected]?database(files[selected])+btn('Найти дубли файла','related',selected):'<p>Данные изменились. Вернитесь к списку.</p>');
    }
  }
  async function load() {
    clearTimeout(timer);
    if(sheet.editing()) {
      timer=setTimeout(()=>load().catch(e=>notice(e.message,true)),4000);
      return;
    }
    const revision = ++generation;
    const year = tab==='register' ? bookYear : '';
    if(showingMatrix()) {
      draw();
      const result=await report.load();
      if(revision!==generation || !result) return;
      const codes = [...new Set([...result.groups, ...result.unresolved].map(row=>row.region))];
      const region=$('#book-region'), old=region.value;
      codes.sort((a,b)=>regionName(a).localeCompare(regionName(b),'ru'));
      region.innerHTML=option('*','Все регионы',old)+codes.map(code=>option(code,regionName(code),old)).join('');
      $('#book-version').textContent=result.plan.version?'Племрегистр · версия '+result.plan.version:'Племрегистр';
      if(region.value!==old) report.draw();
      return;
    }
    const data = await request(year ? '/api/scans/register?year='+year : '/api/scans');
    if (revision !== generation) return;
    ({files,pairs,columns,book,entries=[],latest_version:latestVersion}=data);
    scansLoaded=true;
    if (year) {
      loadedBookYear = year;
      farmFiles = new Map(data.farm_files.flatMap(group=>group.entries.map(id=>[id, group.files])));
      registerFilters();
    }
    if (!data.book) $('#book-version').textContent='СЕЛЭКС и картотека быков';
    if (data.book) $('#book-version').textContent = 'Племрегистр · версия '+data.book.id+' · '+data.book.created.slice(0,10);
    filters();
    draw();
    if(Object.values(files).some(f=>['running','queued'].includes(f.status))) timer=setTimeout(()=>load().catch(e=>notice(e.message,true)),4000);
  }
  page.addEventListener('input',e=>{
    if(e.target.closest('#farm-report')) return;
    if (e.target.id==='scan-jump') return;
    if (e.target.id==='book-year') return;
    if (e.target.closest('#book-filters')) {
      if(showingMatrix()) return report.draw();
      bookLimit=60;
      draw();
      return;
    }
    if (e.target.id==='scan-only') only=e.target.checked;
    limit=60;
    draw();
  });
  $('#book-year').onchange = e => {
    bookYear = e.target.value;
    bookLimit = 60;
    history.replaceState(null,'',scanUrl(tab));
    draw();
    const year = bookYear;
    load().catch(error=>{
      if (tab==='register' && bookYear===year) $('#scan-content').textContent = error.message;
    });
  };
  page.addEventListener('click',async e=>{
    const target=e.target.closest('[data-scan]');
    if (!target || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    if (busy) return;
    const {scan:cmd,key}=target.dataset;
    try {
      busy=true;
      if(cmd==='assign') return await farmAssign(key,load);
      if(cmd==='card') return farmCard(entries.find(r=>r.id===Number(key)),load);
      if(cmd==='farm-files') {
        const row = entries.find(r=>r.id===Number(key));
        const docs = farmFiles.get(row.id) || [];
        $('#dialog-content').innerHTML = `<div class="dialog-head"><h2>${esc(row.name)}</h2>${button('Закрыть','close')}</div>
          <p class="hint">${esc(regionName(row.region))} · ${esc(row.activity)} · ${bookYear} год</p>
          ${farmDocuments(docs) || '<p>За выбранный год привязанных файлов нет.</p>'}`;
        dialog.showModal();
        return;
      }
      if(cmd==='import-book') {
        const input=document.createElement('input');
        input.type='file';
        input.accept='.xlsx';
        input.onchange=async()=>{
          const file=input.files[0];
          if (!file) return;
          try {
            if(file.size>24*1024*1024) throw Error('Размер книги превышает 24 МиБ');
            const upload={method:'POST',headers:{'X-Bonit-Request':'workspace'},body:file};
            const preview=await request('/api/breeding/preview',undefined,upload);
            const summary=['Загрузить «'+file.name+'»?', 'Строк к загрузке · '+preview.total,
              'Без региона · '+preview.unknown];
            for(const s of preview.sheets) summary.push(s.title+' · '+(s.recognized?
              'к загрузке '+s.accepted+', пропущено '+s.skipped+', замечаний '+s.issues:'пропущен, нет заголовков племрегистра'));
            if(preview.previous) summary.push('Без изменений · '+preview.unchanged,
              'Новые или требуют сверки · '+(preview.total-preview.unchanged),
              'Закреплённые за годами версии сохранятся.');
            if(!confirm(summary.join('\n'))) return;
            upload.headers['X-Bonit-Previous']=String(preview.previous||0);
            const info=await request('/api/breeding/import',undefined,upload);
            await load();
            notice('Загружено строк · '+info.total+'. Без кода региона · '+info.unknown+(info.unchanged!=null?'. Без изменений · '+info.unchanged:''));
          } catch(error) {notice(error.message,true);}
        };
        input.click();
        return;
      }
      if(cmd==='bind'||cmd==='unlink') {
        const f=files[selected];
        const entry=cmd==='bind'?Number(key):null;
        if(!confirmBinding(f,entry)) return;
        await request('/api/scans',{action:'breeding',a:f.id,entry,token:f.breeding.token});
        await load();
        notice(entry===null?'Связь отменена':'Связь с племрегистром сохранена');
        return;
      }
      if(cmd==='book-view') {
        if(bookView===key) return;
        bookView=key;
        history.replaceState(null,'',scanUrl(tab));
        return await load();
      }
      if(cmd==='book-more') bookLimit+=60;
      if(cmd==='book-reset') {
        $('#book-q').value='';
        $('#book-region').value='*';
        $('#book-status').value='';
        $('#book-docs').value='';
        bookLimit=60;
      }
      if(cmd==='review') {reviewOnly=!reviewOnly;limit=60;}
      if(cmd==='refresh') return await load();
      if(cmd==='view') {view=key;localStorage.setItem('bonit-scans-view',view);}
      if(cmd==='tab'||cmd==='related') {
        tab=cmd==='related'?'pairs':key;
        if(cmd==='related') focus=key;
        if(tab==='register') focus='';
        selected=null;
        $('#scan-status').value='';
        filters();
      }
      if(cmd==='reset'||cmd==='related') {
        reviewOnly=false;
        page.querySelectorAll('#scan-filters input, #scan-filters select').forEach(el=>el.value='');
        sheet.reset();
      }
      if(cmd==='reset'||cmd==='unfocus') focus='';
      if(['tab','related','unfocus','reset'].includes(cmd)) {
        const url = scanUrl(tab);
        if (url !== location.pathname + location.search) history.pushState(null,'',url);
      }
      if(cmd==='tab' && (tab==='register' || !scansLoaded)) return await load();
      if(cmd==='file'||cmd==='compare'){
        scrollYBefore=window.scrollY;
        selected=key;
        only=false;
        window.scrollTo(0,0);
      }
      if(cmd==='back') {
        selected=null;
        if(new URLSearchParams(location.search).has('detail')) history.replaceState(null,'',scanUrl(tab));
      }
      if(cmd==='more') limit+=60;
      if(['retry','choose','separate','undo'].includes(cmd)) {
        const pair=pairs.find(p=>p.a+':'+p.b===selected);
        if(cmd!=='retry'&&!confirm(cmd==='choose'?'Сделать актуальной базу '+files[key].name+' для всей серии? Оригиналы сохранятся.':cmd==='separate'?'Считать базы самостоятельными? Файл Б будет отделён от общей серии.':'Отменить решение для этой пары? Файл Б будет отделён от общей серии.')) return;
        const data=cmd==='retry'?{a:key,attempt:files[key].attempt}:{a:pair.a,b:pair.b,token:pair.token,selected:key};
        await request('/api/scans',{action:cmd,...data});
        await load();
        notice(cmd==='retry'?'База поставлена в очередь':'Решение сохранено');
        return;
      }
      draw();
      if(cmd==='file' && files[key]?.breeding?.review) {
        $('#scan-content').scrollIntoView({block:'start'});
      }
      if(cmd==='back') window.scrollTo(0,scrollYBefore);
    } catch (error) {
      if(cmd==='bind' || cmd==='unlink') await load().catch(()=>{});
      notice(error.message,true);
    }
    finally {busy=false;}
  });
  window.addEventListener('popstate',()=>{
    const params=new URLSearchParams(location.search);
    tab=currentTab(params);
    bookView=params.get('view')==='records'?'records':'matrix';
    bookYear=requestedYear();
    $('#book-year').value=bookYear;
    focus=params.get('file')||'';
    selected=null;
    load().catch(e=>notice(e.message,true));
  });
  await load();
}
