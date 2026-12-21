'use strict';

async function startScans() {
  const page = $('#scans-page');
  document.title = 'Сканирование БД — Приём отчётности';
  let files = {}, pairs = [], selected = null, only = false, limit = 60, busy = false, timer, generation = 0, scrollYBefore = 0;
  let focus = new URLSearchParams(location.search).get('file') || '';
  let tab = new URLSearchParams(location.search).get('tab') === 'duplicates' ? 'pairs' : 'all';
  function scanUrl(section) {
    const params = new URLSearchParams();
    if (section === 'pairs') params.set('tab', 'duplicates');
    if (focus) params.set('file', focus);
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
  page.innerHTML = `<div class="heading"><div><h1>Сканирование БД</h1><p>СЕЛЭКС и картотека быков</p></div>
    <div class="scan-bar"><span id="scan-view"></span>${btn('Обновить','refresh')}</div></div>
    <nav id="scan-tabs" aria-label="Подразделы сканера"></nav><div id="scan-filters">
    <div class="scan-bar scan-controls"><input type="search" aria-label="Поиск баз" id="scan-q" placeholder="Хозяйство, NHOZ или файл">
    ${inputs.map((k,i)=>`<select id="scan-${k}" aria-label="${['Год','Регион','Категория','Результат'][i]}"></select>`).join('')}
    ${btn('Сбросить','reset')}</div></div><div id="scan-content"></div>`;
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
    return [f.name, f.scan.farm, f.scan.nhoz, f.scan.nobl, f.subject, ...(csvOpen()?f.cells:[])].join(' ').toLowerCase().includes(q) &&
      inputs.slice(0,3).every(k=>!$('#scan-'+k).value || $('#scan-'+k).value===f[k]);
  }
  function database(f) {
    const metrics = Object.entries(f.metrics).map(([k,v])=>[esc(k),value(v)]);
    return `<article><div class="scan-bar"><h2>${esc(f.name)}</h2>${badge(f)} ${tag(f)}
      ${letter(f)} ${!['running','queued'].includes(f.status)?btn('Повторить проверку','retry',f.id):''}</div>
      <p>${owner(f)} · ${details(f)}</p>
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
      all.filter(f=>(!focus||focus===f.id) && (!status||f.label===status) && matches(f));
    if (csvOpen()) return sheet.render(columns,items,limit);
    if (!items.length) return `<p class="empty">${!all.length?'В доступных письмах пока нет сохранённых FDB.':'Нет совпадений по заданным условиям.'}</p>`;
    const rows = items.slice(0,limit).map(item=>{
      if (tab==='all') {
        const f=item;
        return [fileLabel(f),owner(f)+`<small>${details(f)}</small>`,badge(f)+`<small>${esc(f.issue)}</small>`,
          `<div class="scan-bar">${letter(f)}${btn('Показатели','file',f.id)}</div>`];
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
  function draw() {
    $('#scan-view').innerHTML = act('Список','view','list',view==='list'||(view==='csv'&&!csvOpen()))+
      act('Таблица','view','table',view==='table')+
      (tab==='all'&&!selected?act('Таблица CSV','view','csv',csvOpen()):'');
    $('#scan-q').placeholder = csvOpen()?'Поиск по всем столбцам':'Хозяйство, NHOZ или файл';
    const tabs = [['all','Все базы',Object.keys(files).length],['pairs','Поиск дублей',pairs.length]];
    $('#scan-tabs').innerHTML = tabs.map(([key,title,count]) =>
      `<a href="${esc(scanUrl(key))}" data-scan="tab" data-key="${key}" ${key===tab?'aria-current="page"':''}>${title} <span>${count}</span></a>`).join('') +
      (focus?btn('Снять фильтр файла','unfocus'):'');
    $('#scan-filters').hidden = !!selected;
    const box=$('#scan-content');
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
      box.innerHTML = btn(tab==='pairs'?'← К поиску дублей':'← Ко всем базам','back')+(pair?comparison(pair):files[selected]?database(files[selected])+btn('Найти дубли файла','related',selected):'<p>Данные изменились. Вернитесь к списку.</p>');
    }
  }
  async function load() {
    clearTimeout(timer);
    if(sheet.editing()) {
      timer=setTimeout(()=>load().catch(e=>notice(e.message,true)),4000);
      return;
    }
    const revision = ++generation;
    const data = await request('/api/scans');
    if (revision !== generation) return;
    ({files,pairs,columns}=data);
    filters();
    draw();
    if(Object.values(files).some(f=>['running','queued'].includes(f.status))) timer=setTimeout(()=>load().catch(e=>notice(e.message,true)),4000);
  }
  page.addEventListener('input',e=>{
    if (e.target.id==='scan-jump') return;
    if (e.target.id==='scan-only') only=e.target.checked;
    limit=60;
    draw();
  });
  page.addEventListener('click',async e=>{
    const button=e.target.closest('[data-scan]');
    if (!button || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    if (busy) return;
    const {scan:cmd,key}=button.dataset;
    try {
      busy=true;
      if(cmd==='refresh') return await load();
      if(cmd==='view') {view=key;localStorage.setItem('bonit-scans-view',view);}
      if(cmd==='tab'||cmd==='related') {
        tab=cmd==='related'?'pairs':key;
        if(cmd==='related') focus=key;
        selected=null;
        $('#scan-status').value='';
        filters();
      }
      if(cmd==='reset'||cmd==='related') {
        page.querySelectorAll('#scan-filters input, #scan-filters select').forEach(el=>el.value='');
        sheet.reset();
      }
      if(cmd==='reset'||cmd==='unfocus') focus='';
      if(['tab','related','unfocus','reset'].includes(cmd)) {
        const url = scanUrl(tab);
        if (url !== location.pathname + location.search) history.pushState(null,'',url);
      }
      if(cmd==='file'||cmd==='compare'){
        scrollYBefore=window.scrollY;
        selected=key;
        only=false;
        window.scrollTo(0,0);
      }
      if(cmd==='back') selected=null;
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
      if(cmd==='back') window.scrollTo(0,scrollYBefore);
    } catch (error) {notice(error.message,true);}
    finally {busy=false;}
  });
  window.addEventListener('popstate',()=>{
    const params=new URLSearchParams(location.search);
    tab=params.get('tab')==='duplicates'?'pairs':'all';
    focus=params.get('file')||'';
    selected=null;
    filters();
    draw();
  });
  await load();
}
