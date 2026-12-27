'use strict';

function setupCoverage() {
  const box = $('#coverage'), grid = $('#coverage-scroll'), panel = $('#coverage-detail');
  const year = $('#completeness-year'), search = $('#completeness-search'), tree = $('#completeness-regions');
  const gaps = $('#gaps'), empty = $('#completeness-empty');
  const farms=$('#farm-report'), report=farmReport(farms,year,search);
  let section = new URLSearchParams(location.search).get('section')==='farms'?'farms':'appendices', data, revision = 0, selection = null;
  const good = s => ['accepted','online_received'].includes(s);
  const missing = s => ['missing','online_missing','unavailable'].includes(s);
  const style = s => good(s) ? 'good' : missing(s) ? 'bad' : 'wait';
  const symbol = s => good(s) ? '✓' : missing(s) ? (s==='unavailable'?'!':'−') : '◷';
  const hide = () => {
    panel.hidden = true;
    panel.replaceChildren();
    selection = null;
    grid.querySelector('[aria-selected=true]')?.removeAttribute('aria-selected');
    grid.querySelector('[aria-current=true]')?.removeAttribute('aria-current');
  };
  function drawUntyped() {
    const group = $('#untyped');
    const files = data.untyped.filter(f=>regionMatches(f.region+' '+(state.catalog.regions[f.region] || 'Без региона'), search.value));
    group.hidden = !files.length;
    group.querySelector('.count').textContent = files.length;
    group.querySelector('div').innerHTML = files.map(f => {
      const url = '/?letter='+encodeURIComponent(f.email_id);
      return `<article><div><b>${esc(f.name)}</b><small>${esc(state.catalog.regions[f.region] || 'Без региона')} · ${esc(f.period || 'Без года')} · ${esc(f.subject)}</small></div>
        <a href="${url}">Письмо</a><a class="button secondary" href="${url}&classify=${encodeURIComponent(f.id)}">Уточнить тип</a></article>`;
    }).join('');
  }
  let chosen = '';
  function drawRegions(rows, columns) {
    const current = rows.find(r=>r.region===chosen) || rows[0];
    if (!current) { grid.replaceChildren(); return; }
    chosen = current.region;
    const count = r => columns.filter(c=>good(r.cells[c.key])).length+'/'+columns.length;
    const regions = rows.map(r=>`<button data-choose="${esc(r.region)}" aria-pressed="${r===current}">${esc(r.name)}<small>${count(r)}</small></button>`).join('');
    const items = columns.map(c=>{
      const s=current.cells[c.key];
      return `<button data-slot="${c.key}"><b>${esc(c.label)} ${esc(c.direction)}</b><span class="${style(s)}">${symbol(s)} ${esc(data.labels[s])}</span></button>`;
    });
    grid.innerHTML = `<div class="by-region"><div class="region-list">${regions}</div>
      <div class="region-summary" data-region="${esc(current.region)}">
        <h3>${esc(current.name)}</h3><button data-slot="all">Все файлы региона ↗</button>
        <div class="region-items">${items.join('')}</div>
      </div></div>`;
    const list=grid.querySelector('.region-list');
    const active=list.querySelector('[aria-pressed=true]');
    list.scrollTop = Math.max(0,active.offsetTop-list.clientHeight/2);
  }
  let layout = appearance.value.coverage;
  window.addEventListener('bonit-layout',()=>{
    if (layout !== appearance.value.coverage) {
      layout = appearance.value.coverage;
      draw();
    }
  });
  function draw() {
    hide();
    if (!data) return;
    const byFarm=section==='farms';
    farms.hidden=!byFarm;
    box.querySelector('.coverage-body').hidden=gaps.hidden=byFarm || !data.columns[section];
    for(const t of box.querySelectorAll('[data-section]')) t.setAttribute('aria-pressed',String(t.dataset.section===section));
    if(byFarm) {
      $('#untyped').hidden=tree.hidden=empty.hidden=true;
      report.draw();
      return;
    }
    drawUntyped();
    if (tree.hidden === false) return filterCompletenessRegions();
    const columns = data.columns[section];
    const rows = data.rows.filter(r => regionMatches(r.region+' '+r.name, search.value) &&
      (gaps.getAttribute('aria-pressed')!=='true' || columns.some(c=>missing(r.cells[c.key]))));
    empty.hidden = rows.length > 0;
    empty.textContent = 'Нет регионов по выбранным условиям';
    if (appearance.value.coverage !== 'matrix') return drawRegions(rows,columns);
    const headers = columns.map(c => section === 'reports'
      ? '<th>'+esc(c.label)+'<br><small>'+esc(c.direction)+'</small></th>'
      : '<th>'+esc(c.label).replace('-', '<br>')+'</th>');
    const body = rows.map(r => {
      const cells = columns.map(c => {
        const s = r.cells[c.key];
        const label = esc([r.name,c.label,c.direction,data.labels[s]].filter(Boolean).join(' · '));
        return `<td><button class="${style(s)}" data-slot="${c.key}" title="${label}" aria-label="${label}">${symbol(s)}</button></td>`;
      });
      return `<tr data-region="${esc(r.region)}"><th scope="row"><button data-slot="all" title="Все файлы региона">${esc(r.name)}${r.cells.extra?' +':''}</button></th>
        <td><b>${columns.filter(c=>good(r.cells[c.key])).length}</b>/${columns.length}</td>${cells.join('')}</tr>`;
    });
    grid.innerHTML = '<table><thead><tr><th>Регион</th><th>Принято</th>'+headers.join('')+'</tr></thead><tbody>'+body.join('')+'</tbody></table>';
  }
  async function load() {
    const current = ++revision;
    hide();
    data = null;
    $('#untyped').hidden = box.hidden = tree.hidden = true;
    empty.hidden = false;
    empty.textContent = 'Загрузка…';
    try {
      const result = await request('/api/completeness/'+year.value);
      if (current !== revision) return;
      data = result;
      box.hidden=false;
      const legacy=!data.columns.reports;
      for(const b of box.querySelectorAll('[data-section]')) {
        b.hidden=legacy && !['farms','reports'].includes(b.dataset.section);
        if(b.dataset.section==='reports') b.textContent=legacy?'Файлы регионов':'Отчётные документы';
      }
      if(legacy && section!=='farms') {
        section='reports';
        tree.hidden=false;
        renderCompleteness();
        draw();
        return;
      }
      $('#completeness-region-options').innerHTML = Object.entries(state.catalog.regions)
        .sort((a,b)=>a[1].localeCompare(b[1],'ru')).map(([code,name])=>option(name,code)).join('');
      draw();
      if(section==='farms') await report.load();
    } catch (e) {
      if (current === revision) empty.textContent = e.message;
    }
  }
  async function openCell(target) {
    hide();
    const row = target.closest('[data-region]'), region = row.dataset.region, period = year.value;
    const name = state.catalog.regions[region], key = target.dataset.slot;
    selection = target;
    row.setAttribute('aria-selected','true');
    target.setAttribute('aria-current','true');
    panel.hidden = false;
    panel.innerHTML = `<div class="dialog-head"><h3>${esc(name)}</h3><button class="button quiet" aria-label="Закрыть" type="button">×</button></div><div class="entries">Загрузка…</div>`;
    panel.querySelector('button').onclick = () => { hide(); target.focus(); };
    panel.scrollTop = 0;
    target.scrollIntoView({block:'nearest',inline:'nearest'});
    if (matchMedia('(max-width: 860px)').matches) panel.focus();
    const entries = panel.querySelector('.entries');
    try {
      const result = await request('/api/completeness/'+period+'/'+region);
      if (selection !== target || !entries.isConnected) return;
      entries.replaceChildren();
      const files = result.files.filter(f=>key==='all'||f.slot===key);
      if (!files.length) entries.textContent = 'Данные изменились. Обновите страницу.';
      for (const f of files) {
        const card = document.createElement('article');
        const fields = [['Отчётный год',period],['Направление',f.direction],['Хозяйство',f.farm],
          ['Источник файла',f.source],['Имя файла',f.id && f.name],['Лист книги',f.sheet],
          ['Тема письма',f.subject],['Отправитель',f.sender],['Получено',f.id && displayDate(f,fullDateFormatter)],
          ['Путь',f.relative_name!==f.name && f.relative_name],['Формат',f.file_format],['Размер',f.id && fileSize(f.size)],
          ['Классификация',f.evidence],['Причина ошибки',f.issue]];
        card.innerHTML = `<h2>${esc(f.form_code || f.kind || f.name)}</h2>
          <span class="${style(f.status)}">${symbol(f.status)} ${esc(f.status_name)}</span>
          <dl>${fields.filter(([,v])=>v).map(([k,v])=>'<dt>'+k+'</dt><dd>'+esc(v)+'</dd>').join('')}</dl>
          <div class="inline-actions">
          ${f.email_id?`<a class="button secondary" href="/?letter=${esc(f.email_id)}">Письмо</a>`:''}
          ${f.downloadable?`<a class="button primary" href="/api/files/${esc(f.id)}/source" download>${f.sheet?'Скачать книгу Excel':'Скачать файл'}</a>`:''}</div>`;
        if (f.id) card.querySelector('dl').before(card.querySelector('.inline-actions'));
        if (typeof f.online_received === 'boolean') {
          const edit = document.createElement('button');
          edit.className='button secondary';
          edit.textContent='Изменить отметку';
          edit.onclick=()=>showRegistryFile(f,region,name,period,null,load);
          card.append(edit);
        }
        entries.append(card);
      }
    } catch(e) { entries.textContent = e.message; }
  }
  grid.onclick = e => {
    const choice = e.target.closest('[data-choose]');
    if (choice) { chosen=choice.dataset.choose; draw(); return; }
    const cell = e.target.closest('[data-slot]');
    if (cell) openCell(cell);
  };
  for (const b of box.querySelectorAll('[data-section]')) b.onclick = () => {
    if(section===b.dataset.section) return;
    section = b.dataset.section;
    const url=new URL(location.href);
    if(section==='farms') url.searchParams.set('section','farms');
    else url.searchParams.delete('section');
    url.searchParams.set('year',year.value);
    history.replaceState(null,'',url);
    if(!data?.columns[section] && section!=='farms') return load();
    if(section==='farms') report.load();
    for (const t of box.querySelectorAll('[data-section]')) t.setAttribute('aria-pressed',String(t===b));
    draw();
    grid.scrollTo(0,0);
  };
  gaps.onclick = () => {
    gaps.setAttribute('aria-pressed', String(gaps.getAttribute('aria-pressed')!=='true'));
    draw();
  };
  year.onchange = ()=>{
    const url=new URL(location.href);
    url.searchParams.set('year',year.value);
    history.replaceState(null,'',url);
    load();
  };
  search.oninput = draw;
  search.onkeydown = e => {
    if (e.key!=='Enter'||section==='farms') return;
    if (!tree.hidden) openMatchedCompletenessRegion();
    else if (grid.querySelectorAll('tbody tr,[data-choose]').length===1) grid.querySelector('[data-slot=all]').click();
  };
  document.addEventListener('keydown', e=>{
    if (e.key==='Escape' && selection && !document.querySelector('dialog[open]')) panel.querySelector('button').click();
  });
  return load();
}
