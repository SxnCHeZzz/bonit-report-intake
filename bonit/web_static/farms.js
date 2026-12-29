'use strict';

const farmButton = (text, cmd, id='', primary=false) =>
  `<button type="button" class="button ${primary?'primary':'secondary'}" data-farm="${cmd}" data-key="${esc(id)}">${esc(text)}</button>`;

async function farmAssign(id, refresh, candidate=null) {
  const {rows,editor,suggestions,...context}=await request('/api/farms/file/'+id);
  const selected=new Set(context.linked_entries);
  if(candidate && (selected.size || context.revision || context.period!==candidate.period || context.version!==candidate.version)) {
    await refresh();
    throw Error('Данные изменились. Проверьте обновлённый список файлов.');
  }
  const preferred=(!selected.size && !context.revision && candidate && rows.some(r=>r.id===candidate.entry))
    ?candidate.entry:null;
  if(preferred) selected.add(preferred);
  rows.sort((a,b)=>Number(b.id===preferred)-Number(a.id===preferred)
    || Number(!!suggestions[b.id])-Number(!!suggestions[a.id]));
  const split=editor && (editor.pdf ? editor.pages>0 : editor.sheets.length>0);
  const fromPage=split && editor.pdf && !context.revision && !editor.links.length && candidate?.needsType
    && candidate.page>0 && candidate.page<=editor.pages && editor.options.includes(candidate.material);
  const multiple=split && (fromPage || editor.shared || editor.saved || editor.links.length>1 || selected.size>1);
  const initial=context.outside?'outside':multiple?'parts':'entry';
  const lines=split?editor.links.map(l=>({...l})):[];
  if(fromPage) lines.push({entry:preferred,material:candidate.material,page:candidate.page,last_page:editor.pages===candidate.page?candidate.page:'',sheet:''});
  const single=selected.size===1?[...selected][0]:null;
  if(!editor?.saved && single && !editor?.error && !editor?.shared && !context.stale) {
    for(const l of lines) if(!l.entry) l.entry=single;
  }
  const names=new Map(rows.map(r=>[r.id,r]));
  const form=formDialog('Хозяйства документа',`
    <div class="farm-origin"><strong>${esc(context.name)}</strong>
      <small>${esc(state.catalog.regions[context.region])} · ${context.period} год${editor?.pages?' · Страниц '+editor.pages:''}</small></div>
    ${context.stale?`<label class="farm-hint"><input type="checkbox" name="reviewed"> Я проверил привязки после обновления племрегистра. Требуют сверки · ${context.stale}</label>`:''}
    ${preferred?`<p class="hint">Проверьте привязку к хозяйству «${esc(names.get(preferred).name)}».</p>`:''}
    ${fromPage?'<p class="hint">Проверьте вид документа и укажите последнюю страницу формы по оригиналу.</p>':''}
    <label class="field">Как учитывать файл<select name="mode">
      ${split && (fromPage || editor.saved || editor.shared)?'':option('entry','Целиком',initial)}
      ${split?option('parts',editor.pdf?'По страницам и формам':'По листам и формам',initial):''}
      ${option('outside','Вне обязательного перечня',initial)}
      ${context.automatic?option('block','Оставить без привязки'):''}
      ${context.revision?option('clear','Вернуть автоматический подбор'):''}</select></label>
    <div id="farm-picker"><label class="field">Поиск хозяйства<input type="search" placeholder="Название, ИНН или адрес"></label>
      <div id="whole-choice">
        <p class="hint" id="pick-details" role="status"></p>
        <fieldset class="farm-options farm-picker-options"><legend>Хозяйства региона</legend><div></div></fieldset></div>
      <div id="farm-distribution" hidden>
        <div class="farm-actions"><strong>Распределение форм</strong>
          <button type="button" class="button secondary" id="add-part">+ Добавить форму</button></div>
        <div id="parts-list"></div>
        <small id="parts-note" role="status"></small>
      </div>
    </div>
    <label class="field" id="outside-name">Название хозяйства вне перечня
      <input name="outside" maxlength="250" value="${esc(context.outside)}"></label>`,
    values=>{
      const byPart=values.mode==='parts';
      if(values.mode==='entry' && !selected.size) throw Error('Выберите хозяйство из списка');
      if(values.mode==='entry' && split && selected.size>1) throw Error('Для нескольких хозяйств выберите распределение по формам.');
      if(values.mode==='outside' && !values.outside.trim()) throw Error('Введите название хозяйства');
      if(context.stale && !values.reviewed) throw Error('Подтвердите проверку изменившихся связей.');
      if(byPart && (!lines.length || lines.some(l=>!l.entry || !l.material))) throw Error('Для каждой формы выберите хозяйство и вид документа.');
      if(byPart && editor.pdf && lines.some(l=>!Number.isInteger(l.page)||!Number.isInteger(l.last_page)||l.page<1||l.last_page<l.page||l.last_page>editor.pages))
        throw Error('Проверьте начало и конец диапазона страниц.');
      const entries=byPart?[...new Set(lines.map(l=>l.entry))]:values.mode==='entry'?[...selected]:[];
      return request('/api/farms',{...context,action:'assign',entries,reviewed_stale:!!values.reviewed,
        ...(byPart?{parts:lines,parts_token:editor.token}:{}),
        outside:values.mode==='outside'?values.outside:'',clear:values.mode==='clear',block:values.mode==='block'});
    }, refresh);
  const {mode}=form.elements;
  const search=form.querySelector('input[type=search]');
  const choices=form.querySelector('.farm-picker-options div');
  const box=$('#parts-list');
  const matches=r=>regionMatches([r.name,r.inn,r.address,r.kpp,r.line,r.breed,r.activity,r.source_sheet].join(' '),search.value);
  const caption=r=>[r.name,r.breed,r.address,r.source_sheet,'строка '+r.line,suggestions[r.id]].filter(Boolean).join(' · ');
  function describe() {
    $('#pick-details').textContent=selected.size?'Выбрано · '+selected.size:'Выберите хозяйство';
  }
  function drawChoices() {
    choices.innerHTML=rows.filter(matches)
      .map(r=>`<label><input type="checkbox" value="${r.id}" ${selected.has(r.id)?'checked':''}>
        <span>${suggestions[r.id]?`<small class="farm-suggest">Проверьте · ${esc(suggestions[r.id])}</small>`:''}${esc(r.source_sheet||'')} ${r.line} · ${esc(r.name)}<small>${esc([r.activity,r.breed,r.address,r.inn].filter(Boolean).join(' · '))}</small></span></label>`)
      .join('') || '<p class="hint">Подходящих записей нет.</p>';
  }
  function newPart(){
    const n=editor.pdf?Math.min(editor.pages,(lines.at(-1)?.last_page||0)+1):0;
    return {entry:single,material:editor.options.includes(editor.default)?editor.default:'',page:n,last_page:n,sheet:editor.sheets[0]||''};
  }
  function drawParts(){
    const candidates=rows.filter(matches);
    box.innerHTML=lines.map((l,i)=>{
      const current=names.get(l.entry);
      const opts=current && !candidates.includes(current)?[current,...candidates]:candidates;
      return `<section class="farm-part" data-index="${i}">
        <div class="part-top"><b>Форма ${i+1}</b>
          ${editor.inline?`<a href="/api/files/${encodeURIComponent(id)}#page=${l.page}" target="_blank" rel="noopener">Открыть стр. ${l.page} ↗</a>`:''}
          <button type="button" class="button quiet" data-remove aria-label="Убрать форму ${i+1}">Убрать</button></div>
        <label class="field part-owner">Хозяйство<select data-part="entry">
          ${option('','Выберите хозяйство',l.entry)}${opts.map(r=>option(r.id,caption(r),l.entry)).join('')}</select></label>
        <label class="field">Документ<select data-part="material">
          ${option('','Выберите форму',l.material)}${editor.options.map(k=>option(k,k,l.material)).join('')}</select></label>
        ${editor.pdf?`<div class="part-range">${[['page','Со стр.'],['last_page','По стр.']].map(([k,t])=>
          `<label class="field">${t}<input type="number" min="1" max="${editor.pages}" data-part="${k}" value="${l[k]}"></label>`).join('')}</div>`:
          `<label class="field">Лист<select data-part="sheet">${editor.sheets.map(s=>option(s,s,l.sheet)).join('')}</select></label>`}
      </section>`;
    }).join('');
    $('#parts-note').textContent=(!candidates.length?'По запросу нет хозяйств. ':'')+
      (editor.error?'Часть страниц не прочитана. Проверьте оригинал. ':'')+
      (lines.length?'Проверьте каждую форму перед сохранением. Оригинал останется без изменений.':'Добавьте хотя бы одну форму.');
  }
  box.oninput=e=>{
    const k=e.target.dataset.part;
    if(!k) return;
    const block=e.target.closest('section'), l=lines[Number(block.dataset.index)];
    const value=['entry','page','last_page'].includes(k)?Number(e.target.value):e.target.value;
    if(k==='page' && value>0) {
      if(l.page===l.last_page || value>l.last_page){
        l.last_page=value;block.querySelector('[data-part=last_page]').value=value;
      }
      const a=block.querySelector('a');
      if(a){a.hash='page='+value;a.textContent='Открыть стр. '+value+' ↗';}
    }
    l[k]=value;
  };
  box.onclick=e=>{
    if(!e.target.closest('[data-remove]')) return;
    lines.splice(Number(e.target.closest('section').dataset.index),1);
    drawParts();
  };
  $('#add-part').onclick=()=>{
    lines.push(newPart());drawParts();
    box.lastElementChild.querySelector('select').focus();
  };
  mode.onchange=()=>{
    const byPart=mode.value==='parts';
    $('#farm-picker').hidden=!byPart && mode.value!=='entry';
    $('#whole-choice').hidden=byPart;
    $('#farm-distribution').hidden=!byPart;
    $('#outside-name').hidden=mode.value!=='outside';
    if(byPart){if(!lines.length)lines.push(newPart());drawParts();}
    else {box.innerHTML='';drawChoices();}
  };
  choices.onchange=e=>{
    const id=Number(e.target.value);
    if(e.target.checked) selected.add(id);
    else selected.delete(id);
    describe();
  };
  search.oninput=()=>mode.value==='parts'?drawParts():drawChoices();
  mode.onchange();
  describe();
}

function farmFileLabel(file) {
  const reports = file.parts?.filter(p=>p.page).map(p=>p.form_code||p.kind) || [];
  return reports.length ? [...new Set(reports)].join(', ') :
    file.parts?.length===1 && file.parts[0].form_code || file.kind || 'Тип не указан';
}

function farmPageLinks(file, material='', showUnknown=false, owner='Хозяйство') {
  if(file.file_format!=='.pdf') return '';
  const owners=file.owner_pages || [];
  const forms=(file.farm_sections || file.parts || []).filter(p=>p.page && (!material || p.kind===material || p.form_code===material));
  const open=(file.downloadable ?? file.state==='stored') && file.size<=80*1048576;
  function link(page,title) {
    const text=esc(title);
    return open?`<a href="/api/files/${encodeURIComponent(file.id)}#page=${page}" target="_blank" rel="noopener" aria-label="Открыть PDF на странице ${page}">${text} ↗</a>`:text;
  }
  const lines=[];
  const onForm=forms.filter(p=>owners.includes(p.page));
  if(onForm.some(p=>p.last_page>p.page)) {
    for(const p of onForm) {
      const range=p.last_page>p.page?p.page+'–'+p.last_page:p.page;
      lines.push((owner==='Хозяйство'?'':esc(owner)+' · ')+esc(p.form_code||p.kind)+' · '+link(p.page,'стр. '+range));
    }
  } else if(onForm.length>1) {
    lines.push(esc(owner)+' · формы');
    for(const p of onForm) lines.push(esc(p.form_code||p.kind)+' · '+link(p.page,'стр. '+p.page));
  } else if(owners.length) {
    const first=onForm[0]?.page || owners[0];
    lines.push(esc(owner)+' · стр. '+link(first,String(first)));
  } else if(showUnknown) lines.push('Страница хозяйства не определена');
  for(const p of forms.filter(p=>!owners.includes(p.page))) {
    lines.push('Начало формы · '+esc(p.form_code||p.kind)+' · '+link(p.page,'стр. '+p.page));
  }
  const others=onForm.length?owners.filter(n=>!onForm.some(p=>p.page===n)):owners.slice(1);
  if(others.length) lines.push(`<details><summary>Другие упоминания · ${others.length}</summary>
    ${others.map(n=>link(n,String(n))).join(', ')}</details>`);
  return lines.length?`<div class="farm-pages">${lines.map(line=>'<div>'+line+'</div>').join('')}</div>`:'';
}

function farmDocumentRow(file, {check=false, assign=false, compact=false, material=''}={}) {
  const url='/?letter='+encodeURIComponent(file.email_id);
  const status=check?'Проверить привязку':file.conflict||file.conflicting_forms?.length?'Проверьте направление':
    file.accepted?'Принят':file.downloadable?'На проверке':'Файл недоступен';
  const receiptDate=formatMailDate(file.received,fullDateFormatter);
  const label=farmFileLabel(file);
  const pdf=file.downloadable && file.file_format==='.pdf' && file.size<=80*1048576;
  const pages=farmPageLinks(file,material,!check);
  const preview=pdf && !file.owner_pages?.length && !file.parts?.some(p=>p.page) ?
    `<a class="button secondary" target="_blank" rel="noopener" href="/api/files/${encodeURIComponent(file.id)}">Открыть PDF ↗</a>`:'';
  const fields=[
    ['Отправитель',file.sender],
    ['Привязка',file.automatic],['Формы и листы',file.parts?.filter(p=>p.sheet || (file.parts.length>1 && p.form_code))
      .map(p=>(p.form_code||p.kind)+(p.sheet && p.sheet!==p.form_code?' · '+p.sheet:'')).join(', ')],
    [state.catalog.admin?'Путь хранения':'Путь в хранилище',file.storage_path],
    ['Исходный путь',file.relative_name!==file.name && file.relative_name],
    ['Источник',file.source],['Причина ошибки',file.issue],
  ];
  return `<article class="farm-document"><h3>${esc(file.name)}</h3>
    <small>${esc(label)} · ${status}</small>
    <small>${receiptDate?'Получено '+esc(receiptDate)+' МСК · ':''}${esc(file.subject||'Без темы')}</small>
    ${file.issue && !check?`<small class="file-issue">${esc(file.issue)}</small>`:''}
    ${pages}
    <div class="inline-actions">
      ${file.downloadable?`<a class="button secondary" href="/api/files/${encodeURIComponent(file.id)}/source" download>Скачать файл</a>`:''}
      ${preview}
      <a class="button secondary" href="${url}">Письмо</a>
      ${file.database?`<a href="/scans?detail=1&file=${encodeURIComponent(file.id)}">Сканирование</a>`:''}
      ${file.retry_ocr && assign?farmButton('Повторить OCR','retry',file.id):''}
      ${file.downloadable && assign && file.review_group!=='region'?farmButton(file.manual||file.automatic?'Изменить привязку':'Указать хозяйство','assign',file.id):''}
    </div>
    <details ${compact || check || scansPage?'':'open'}><summary>Путь и сведения о файле</summary>
    <dl class="registry-file-details">${fields.filter(([,v])=>v).map(([k,v])=>'<dt>'+esc(k)+'</dt><dd>'+esc(v)+'</dd>').join('')}</dl></details></article>`;
}

function farmDocuments(files, options={}) {
  if(!files.length) return '';
  const stamp=f=>Date.parse(f.received || f.registered) || 0;
  const docs=files.slice().sort((a,b)=>stamp(b)-stamp(a));
  const controls=docs.length>1?`<div class="farm-doc-tools">
    <input type="search" aria-label="Поиск по файлам хозяйства" placeholder="Файл, форма или письмо">
    <small aria-live="polite">Файлов · ${docs.length}</small></div>`:'';
  return `<div class="farm-docs">${controls}${docs.map(f=>farmDocumentRow(f,{...options,compact:docs.length>1})).join('')}</div>`;
}

document.addEventListener('input',event=>{
  if(!event.target.matches('.farm-doc-tools input')) return;
  const box=event.target.closest('.farm-docs');
  let shown=0;
  for(const row of box.querySelectorAll('.farm-document')) {
    row.hidden=!regionMatches(row.textContent,event.target.value);
    if(!row.hidden) shown++;
  }
  box.querySelector('small').textContent=shown?'Файлов · '+shown:'Нет совпадений';
});

function farmCard(row, refresh) {
  const original = row.original_name ? `<p class="hint">В Excel · ${esc(row.original_name)} · ${esc(row.original_address)}</p>` : '';
  const content = `<p class="hint">${row.source_sheet?esc(row.source_sheet)+' · ':''}Строка ${row.line} · ${esc(row.activity)} · ${esc(row.breed)}</p>
    <p>ИНН ${esc(row.inn)} · КПП ${esc(row.kpp)}<br>ОГРН ${esc(row.ogrn)}</p>${original}`;
  if (!state.catalog.admin) {
    $('#dialog-content').innerHTML = `<div class="dialog-head"><h2>${esc(row.name)}</h2>${button('Закрыть','close')}</div>
      ${content}<p>${esc(row.address)}</p><p>${esc(row.note)}</p>`;
    dialog.showModal();
    return;
  }
  formDialog('Карточка хозяйства',content+field('Название','name',row.name)+field('Адрес','address',row.address)+
    field('Примечание','note',row.note)+
    '<p class="hint">Изменения видны в карточке. Для сверки СЕЛЭКС используются реквизиты исходной книги.</p>',
    values=>request('/api/farms',{...values,action:'edit',entry:row.id,revision:row.revision||''}),refresh);
}

function farmPlan(data, refresh) {
  const {plan,versions,materials}=data;
  const rules=Object.assign(Object.create(null),plan.rules);
  let suggestions=data.suggested_rules, loading=false;
  for(const name of data.activities) {
    rules[name] ??= plan.revision ? [] : suggestions[name];
  }
  const form=formDialog('Что сдавать за '+plan.period+' год',`
    <label class="field">Версия племрегистра<select name="version">
      ${versions.map(v=>option(v.id,'№ '+v.id+' · загружена '+v.created.slice(0,10),plan.version)).join('')}</select></label>
    <p class="hint">Проверьте отметки по каждому виду деятельности. Сохранение применит весь список за год ко всем регионам. Снимите все отметки, чтобы исключить направление.</p>
    <label class="field">Вид деятельности<select name="activity"></select></label>
    <div class="plan-actions"><span class="hint" id="plan-summary"></span>
      <button class="button quiet" type="button" id="plan-defaults">Предложенный список</button>
      <button class="button quiet" type="button" id="plan-clear">Снять все</button></div>
    <div class="farm-options" id="plan-options"></div>`,
    values=>{
      if(loading) throw Error('Дождитесь загрузки версии');
      return request('/api/farms',{action:'plan',period:plan.period,revision:plan.revision,
        version:Number(values.version),rules:Object.fromEntries(Object.entries(rules).filter(([a,k])=>Object.hasOwn(suggestions,a)&&k.length))});
    },refresh);
  const {activity,version}=form.elements;
  const box=form.querySelector('#plan-options');
  form.querySelector('[type=submit]').textContent='Сохранить за '+plan.period+' год';
  function show() {
    const selected=rules[activity.value] || [];
    const preferred=suggestions[activity.value] || [];
    const ordered=[...preferred,...materials.filter(k=>!preferred.includes(k))];
    box.innerHTML=ordered.map(k=>`<label><input type="checkbox" value="${esc(k)}" ${selected.includes(k)?'checked':''}>${esc(k)}</label>`).join('');
    box.scrollTop=0;
  }
  function options() {
    const old=activity.value;
    const sorted=Object.keys(suggestions).sort((a,b)=>Number(b.includes('скотоводство'))-Number(a.includes('скотоводство'))||a.localeCompare(b,'ru'));
    activity.innerHTML=sorted.map(a=>option(a,a+' · '+rules[a].length,old)).join('');
    const active=sorted.filter(a=>rules[a]?.length);
    form.querySelector('#plan-summary').textContent='В расчёте '+active.length+' из '+sorted.length+' направлений';
    form.querySelector('.plan-actions').hidden=!sorted.length;
    box.hidden=!sorted.length;
  }
  function applySelection(selected) {
    rules[activity.value]=selected;
    options();
    show();
  }
  form.querySelector('#plan-defaults').onclick=()=>applySelection(suggestions[activity.value]);
  form.querySelector('#plan-clear').onclick=()=>applySelection([]);
  box.onchange=()=>{
    rules[activity.value]=Array.from(box.querySelectorAll(':checked'),el=>el.value);
    options();
  };
  activity.onchange=show;
  version.onchange=async()=>{
    loading=true;
    version.disabled=activity.disabled=box.inert=form.querySelector('.plan-actions').inert=true;
    try {
      suggestions=await request('/api/farms/suggestions/'+version.value);
      for(const [name,selected] of Object.entries(suggestions)) rules[name] ??= selected;
      if(form.isConnected) {options();show();}
    } catch(e) {version.value=String(plan.version);suggestions=data.suggested_rules;options();show();notice(e.message,true);}
    finally {loading=version.disabled=activity.disabled=box.inert=form.querySelector('.plan-actions').inert=false;}
  };
  options();
  show();
}

function farmReport(root, year, region, {register=false}={}) {
  let data, generation=0, status='all', active='', limit=80, visible=[], timer;
  const regionLabel=code=>state.catalog.regions[code]||code;
  const displayName=name=>name
    .replace(/^Общество с ограниченной ответственностью /i,'ООО ')
    .replace(/^Сельскохозяйственный производственный кооператив /i,'СПК ')
    .replace(/^Закрытое акционерное общество /i,'ЗАО ')
    .replace(/^Открытое акционерное общество /i,'ОАО ')
    .replace(/^Акционерное общество /i,'АО ');
  const badge=g=>pill(data.statuses[g.status],({done:'done',missing:'error',partial:'review',pending:'review',outside:'cloud'})[g.status]);
  const filters=[['all','Все'],['missing','Не поступило'],['partial','Частично'],['pending','На проверке'],
    ['done','Сдано'],['outside','Сверх перечня'],['extra_wait','Вне перечня на проверке'],['unlinked','Разобрать файлы'],['unplanned','Без требований']];
  let gapsOnly=false, allColumns=false, reason='', view='reports', slot='';
  function matchesSlot(f,k,g) {
    return f.parts.some(p=>p.section===view && (p.form_code||p.kind||'Без типа')===k)
      || (g.required.includes(k) && f.materials.includes(k));
  }
  function mark(g,k) {
    if(data.regional.includes(k)) {
      return '<span class="farm-none" title="Сводные данные региона">·</span>';
    }
    const docs=g.files.filter(f=>matchesSlot(f,k,g));
    const ok=docs.some(f=>f.accepted && !f.conflict && !f.conflicting_forms?.includes(k));
    const pending=docs.length || g.checks.some(f=>matchesSlot(f,k,g));
    if(!pending && !g.required.includes(k)) return '<span class="farm-none" title="Нет поступлений, не требуется">·</span>';
    const [style,symbol,state]=ok?['good','✓','Принят']:pending?['wait','◷','Проверить']:['bad','−','Нет файла'];
    const count=g.suggestions?.[k]?.length || 0;
    const icon=register && style==='bad'?'×':symbol;
    const label=esc([g.name,k,count?'Есть возможные файлы ('+count+')':state].join(' · '));
    return `<button data-farm="slot" data-key="${esc(g.id)}" data-material="${esc(k)}" class="${style}${count?' has-suggestions':''}"
      aria-current="${String(g.id)===active && slot===k}" title="${label}" aria-label="${label}">${icon}${count?`<small aria-hidden="true">${count}</small>`:''}</button>`;
  }
  const q=()=>$('#farms-q')?.value||'';
  const activity=()=>$('#farms-activity')?.value||'';
  async function load() {
    const revision=++generation, oldQuery=q(), oldActivity=activity(), oldTop=$('#farm-list')?.scrollTop||0;
    clearTimeout(timer);
    root.setAttribute('aria-busy','true');
    root.inert=true;
    try {
      const result=await request('/api/farms/'+year.value);
      if(revision!==generation) return;
      if(data?.plan.period!==result.plan.period || data?.plan.revision!==result.plan.revision) {status='all'; active=slot=''; reason=''; limit=80; gapsOnly=false;}
      data=result;
      const {plan,progress,pending_letters}=data;
      if(register && !plan.version) {
        root.innerHTML='<div class="book-empty"><h2>Племрегистр пока не загружен</h2><p>'+
          (state.catalog.admin?'Нажмите «Племрегистр XLSX» и выберите книгу.':'Попросите администратора загрузить книгу XLSX.')+'</p></div>';
        return result;
      }
      const total=progress.done+progress.failed+progress.waiting;
      const configured=Object.keys(plan.rules).length>0;
      const choices=[...new Set(data.groups.map(g=>g.activity).filter(Boolean))].sort((a,b)=>a.localeCompare(b,'ru'));
      root.innerHTML=`<div class="farms-toolbar">
        <select id="farm-view" aria-label="Вид отчёта">
          ${option('reports','Отчётные документы',view)}${option('appendices','Приложения',view)}${option('summary','Сводка',view)}</select>
        <select hidden id="farm-reason" aria-label="Причина проверки">${option('','Все причины',reason)}
          ${Object.entries(data.reasons).map(([k,label])=>option(k,label,reason)).join('')}</select>
        <input id="farms-q" type="search" aria-label="Поиск хозяйств" placeholder="Хозяйство, ИНН, адрес или файл" value="${esc(oldQuery)}">
        <select id="farms-activity" aria-label="Вид деятельности">${option('','Все направления')}${choices.map(a=>option(a,a,oldActivity)).join('')}</select>
        ${configured?farmButton('Только пропуски','gaps'):''}
        <span class="farm-version" ${register?'hidden':''}>${plan.version?'Племрегистр № '+plan.version:''}</span>
        <div class="farm-report-actions">
          ${plan.version && state.catalog.admin?farmButton(configured?'Требования':'Задать требования','plan','',!configured):''}
          ${farmButton('Скачать Excel','xlsx')}
        </div></div>
        ${!plan.version ? '<p class="farm-hint">Племрегистр пока не загружен. <a href="/scans?tab=register">Открыть сканер</a></p>' :
          !configured ? '<p class="farm-hint">За '+plan.period+' год требования не заданы. Видны поступления, пропуски пока не считаются.</p>':''}
        ${data.unknown?`<details class="farm-unknown"><summary>Без региона · ${data.unknown} строк вне расчёта</summary>Уточните регион в исходной книге. <a href="/scans?tab=register&amp;view=records&amp;year=${plan.period}">Посмотреть записи</a></details>`:''}
        ${total || pending_letters?`<div class="farm-progress">
          ${total?`<span>Распознано · ${progress.done} из ${total}</span><progress aria-label="Распознано файлов" max="${total}" value="${progress.done}"></progress>`:''}
          ${progress.waiting?`<span>В очереди · ${progress.waiting}</span>`:''}
          ${progress.failed?`<button data-farm="errors">Ошибки OCR · ${progress.failed}</button>`:''}
          ${progress.waiting||progress.failed?'<button data-farm="reload">Обновить</button>':''}
          ${pending_letters?`<a href="/?filter=verify&year=${plan.period}">Уточнить регион или год · ${pending_letters}</a>`:''}
        </div>`:''}
        <div class="farm-tabs" role="group" aria-label="Состояние сдачи"></div>
        <div class="farm-work"><div id="farm-list"></div><aside id="farm-panel" tabindex="-1" hidden></aside></div>`;
      $('#farms-q').oninput=()=>{clearTimeout(timer);timer=setTimeout(resetRows,100);};
      $('#farms-activity').onchange=resetRows;
      $('#farm-reason').onchange=e=>{reason=e.target.value;resetRows();};
      $('#farm-view').onchange=e=>{view=e.target.value;resetRows();};
      draw();
      if(active && $('#farm-list')) $('#farm-list').scrollTop=oldTop;
      return result;
    } catch(e) {if(revision===generation){data=null;root.textContent=e.message;}}
    finally {if(revision===generation){root.inert=false;root.removeAttribute('aria-busy');}}
  }
  function resetRows() {
    active=slot='';
    limit=80;
    draw();
    $('#farm-list')?.scrollTo(0,0);
  }
  function draw() {
    if(!data || root.hidden || data.plan.period!==year.value || !root.querySelector('.farm-tabs')) return;
    const search=q(), direction=activity();
    const inRegion=code=>register ? region.value==='*' || !region.value || code===region.value
      : regionMatches(code+' '+regionLabel(code),region.value);
    const toggle=root.querySelector('[data-farm=gaps]');
    if(toggle) toggle.setAttribute('aria-pressed',String(gapsOnly));
    const groups=data.groups.filter(g=>(!gapsOnly || g.missing.length) && inRegion(g.region)
      && (!direction||g.activity===direction) && (!search||regionMatches([g.name,displayName(g.name),...g.files.flatMap(f=>[f.name,f.subject]),...g.records.flatMap(r=>[r.inn,r.kpp,r.name,r.address,r.breed])].join(' '),search)));
    const unlinked=gapsOnly ? [] : data.unresolved.filter(f=>inRegion(f.region) &&
      (!search||regionMatches([f.owner,f.name,f.subject,f.nhoz].join(' '),search)));
    const repeated = new Set(), seen = new Set();
    for(const g of groups) {
      const key=g.region+'|'+g.name+(register?'|'+g.activity:'');
      if(seen.has(key)) repeated.add(key);
      seen.add(key);
    }
    const planned=Object.keys(data.plan.rules).length>0;
    const matches=(g,k)=>k==='all'?(register?g.records.length>0:!planned||g.required.length>0):g.status===k;
    const count=k=>k==='unlinked'?unlinked.length:groups.filter(g=>matches(g,k)).length;
    const tabs=root.querySelector('.farm-tabs');
    const focusedFilter=tabs.contains(document.activeElement) ? document.activeElement.dataset.key : '';
    tabs.innerHTML=filters.filter(([k])=>k==='all'||k===status||((planned||k!=='unplanned') && count(k)))
      .map(([k,label])=>`<button aria-pressed="${k===status}" data-farm="filter" data-key="${k}">${k==='all' && planned?(gapsOnly?'С пропусками':register?'Все хозяйства':'По плану'):label} <b>${count(k)}</b></button>`).join('');
    if(focusedFilter) tabs.querySelector('[data-key="'+CSS.escape(focusedFilter)+'"]')?.focus({preventScroll:true});
    const loose=status==='unlinked';
    $('#farms-activity').hidden=loose;
    $('#farm-view').hidden=loose;
    $('#farm-reason').hidden=!loose;
    $('#farms-q').placeholder=loose?'Имя файла или тема письма':'Хозяйство, ИНН, адрес или файл';
    if(toggle) toggle.hidden=loose;
    visible=loose?unlinked.filter(f=>!reason||f.review_group===reason||(reason==='error' && f.retry_ocr)):groups.filter(g=>matches(g,status));
    $('#farm-report [data-farm=xlsx]').disabled=!visible.length;
    const matrix=!loose && view!=='summary';
    $('#farm-view').disabled=loose;
    const available=matrix ? [...data.columns[view]] : [];
    if(register && view==='reports') available.push(...data.regional);
    const used=new Set();
    if(matrix) for(const g of visible) {
      for(const k of g.required) used.add(k);
      for(const f of [...g.files,...g.checks]) {
        for(const p of f.parts) if(p.section===view) used.add(p.form_code||p.kind||'Без типа');
      }
    }
    const relevant=available.filter(k=>used.has(k));
    const canCollapse=relevant.length>0 && relevant.length<available.length;
    const columns=canCollapse && !allColumns?relevant:available;
    columns.sort((a,b)=>Number(used.has(b))-Number(used.has(a)));
    const heads=matrix?['Хозяйство',register?'Файлы':'Всего принято',...columns]:loose?['Файл','Регион','Причина','Действие']:['Хозяйство','Деятельность','Принято','Чего не хватает','Состояние'];
    const rows=visible.slice(0,limit).map(g=>{
      const name=g.name;
      const place=!loose && repeated.has(g.region+'|'+name+(register?'|'+g.activity:'')) && g.records[0]?.address;
      const caption=register && !loose?displayName(name):name;
      const title=`<button class="farm-title" data-farm="show" data-key="${esc(g.id)}" title="${esc(name)}">${esc(caption||'Без названия')}</button>
        <small>${esc(loose?g.owner:[regionLabel(g.region),place].filter(Boolean).join(' · '))}</small>
        ${register && !loose?`<small>${esc(g.activity)}</small>`:''}`;
      const score=g.required?.length?`<strong>${g.accepted.length}</strong> / ${g.required.length}`:'—';
      const files=matrix && register?farmButton('Файлы · '+g.files.length,'show',g.id):score;
      const cells=matrix ? [title,files,...columns.map(k=>mark(g,k))] : loose ? [title,esc(regionLabel(g.region)),esc(g.reason),farmButton('Разобрать','show',g.id)] :
        [title,esc(g.activity||'Вне перечня'),score,
        esc(g.missing.join(', ')||(g.checks.length?'Сверить базу':g.waiting.length?'На проверке':'—')),badge(g)];
      return `<tr data-row="${esc(g.id)}" aria-selected="${String(g.id)===active}">${cells.map(c=>'<td>'+c+'</td>').join('')}</tr>`;
    });
    const list=$('#farm-list'), top=list.scrollTop, left=list.scrollLeft;
    list.classList.toggle('farm-matrix',matrix);
    list.innerHTML=rows.length?`<table><thead><tr>${heads.map(v=>'<th>'+v+'</th>').join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>
      ${visible.length>limit?farmButton('Показать ещё','more'):''}`:'<p class="empty">По выбранным условиям записей нет.</p>';
    if(matrix && rows.length) list.insertAdjacentHTML(register?'afterbegin':'beforeend',
      '<div class="coverage-key"><span class="good">✓ Принят</span><span class="wait">◷ Проверить</span>'+
      '<span class="bad">'+(register?'×':'−')+' Нет файла</span><small>· Не требуется</small>'+
      (canCollapse?farmButton(allColumns?'Скрыть пустые столбцы':'Все столбцы · '+available.length,'columns'):'')+'</div>');
    if(register && matrix && view==='reports' && columns.some(k=>data.regional.includes(k))) {
      list.insertAdjacentHTML('afterbegin','<p class="farm-scope">Своды и коды районов и хозяйств учитываются по региону.</p>');
    }
    list.scrollTop=top;
    list.scrollLeft=left;
    const current=visible.find(g=>String(g.id)===active);
    const panel=$('#farm-panel');
    panel.hidden=!current;
    if(current) show(current);
  }
  function candidateRows(g, material) {
    const candidates=g.suggestions?.[material];
    if(!candidates?.length) return '';
    return `<section class="farm-suggestions"><h3>Возможные файлы · ${candidates.length}</h3>
      <p class="hint">Сверьте оригинал перед привязкой.</p>
      ${candidates.map(f=>{
        const received=formatMailDate(f.received,fullDateFormatter);
        const pdf=f.file_format==='.pdf' && f.size<=80*1048576;
        const href='/api/files/'+encodeURIComponent(f.id)+(pdf?(f.owner_pages[0]?'#page='+f.owner_pages[0]:''):'/source');
        return `<article class="farm-document">
          <h4>${esc(f.name)}</h4><small>${esc(f.suggestion)}${f.needs_type?' · Уточнить тип файла':''}</small>
          <small>${received?'Получено '+esc(received)+' · ':''}${esc(f.subject||'Без темы')}</small>
          <small>${esc(f.reason)}</small>
          <div class="inline-actions">
            <a class="button secondary" href="${href}" ${pdf?'target="_blank" rel="noopener"':'download'}>${pdf?'Открыть оригинал ↗':'Скачать оригинал'}</a>
            <a class="button secondary" href="/?letter=${encodeURIComponent(f.email_id)}">Письмо</a>
            ${farmButton('Привязать к хозяйству','assign-suggestion',f.id,true)}
          </div></article>`;
      }).join('')}</section>`;
  }
  function show(g) {
    const panel=$('#farm-panel'), loose=status==='unlinked';
    const heading=`<div class="dialog-head"><h2>${esc(register && !loose?displayName(g.name):g.name)}</h2><button class="button quiet" data-farm="close" aria-label="Закрыть">×</button></div>
      <small>${esc(regionLabel(g.region))} · ${data.plan.period}</small>`;
    const list=(name,items,missing=false)=>items.length?`<h3>${name}</h3>${items.map(k=>missing && g.suggestions?.[k]?.length
      ? `<div><button class="farm-title" data-farm="slot" data-key="${esc(g.id)}" data-material="${esc(k)}">${esc(k)} · Возможные файлы (${g.suggestions[k].length})</button></div>`
      :'<div>'+esc(k)+'</div>').join('')}`:'';
    if(slot && !loose) {
      const docs=farmDocuments(g.files.filter(f=>matchesSlot(f,slot,g)),{assign:true,material:slot});
      const checks=farmDocuments(g.checks.filter(f=>matchesSlot(f,slot,g)),{assign:true,check:true,material:slot});
      const candidates=candidateRows(g,slot);
      panel.innerHTML=heading+`<div class="farm-actions">${farmButton('Все файлы · '+g.files.length,'show',g.id)}</div>
        <strong>${esc(slot)}</strong>`+(docs+checks+candidates || '<p>Нет файла за выбранный год.</p>');
      panel.scrollTop=0;
      return;
    }
    panel.innerHTML=loose ? heading+`<p>${esc(g.reason)}</p>`+farmDocumentRow(g,{check:true,assign:true}) :
      heading+`<p>${badge(g)}</p>${esc(g.activity)}
      <h3>Файлы · ${g.files.length}</h3>${farmDocuments(g.files,{assign:true})||'<small>Нет привязанных файлов</small>'}
      ${g.checks.length?'<h3>Сверить хозяйство</h3>'+farmDocuments(g.checks,{check:true,assign:true}):''}
      ${list('Не поступило',g.missing,true)}${list('На проверке',g.waiting)}${list('Принято',g.accepted)}
      ${g.records.map(r=>`<div class="farm-address-line">${esc(r.address)}<small>${esc(r.breed)} · ИНН ${esc(r.inn)}</small>
        ${r.note?`<p>${esc(r.note)}</p>`:''}${farmButton('Карточка · '+(r.source_sheet?r.source_sheet+' · ':'')+'строка '+r.line,'card',r.id)}</div>`).join('')}`;
    panel.scrollTop=0;
  }
  async function download() {
    const period=data.plan.period;
    const concerns=[];
    if(data.unresolved.length) concerns.push('Документов для проверки за '+period+' год · '+data.unresolved.length);
    if(data.pending_letters) concerns.push('Писем без года или подтверждённого региона · '+data.pending_letters);
    if(status!=='unlinked' && concerns.length && !confirm(concerns.join('\n')+'\nПосле проверки список пропусков может измениться. Скачать текущий отчёт?')) return;
    const response=await fetch('/api/farms/'+period+'/xlsx',{method:'POST',headers:{'Content-Type':'application/json','X-Bonit-Request':'workspace'},
      body:JSON.stringify({ids:visible.map(g=>String(g.id)),snapshot:data.snapshot})});
    if(!response.ok) {const error=await response.json(); await load(); throw Error(error.error);}
    const a=document.createElement('a');
    a.href=URL.createObjectURL(await response.blob());
    a.download='Хозяйства '+period+'.xlsx';
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),30000);
  }
  root.onclick=async e=>{
    const button=e.target.closest('[data-farm]'), row=e.target.closest('[data-row]');
    if(!button && !row) return;
    const cmd=button?.dataset.farm||'show', key=button?.dataset.key||row?.dataset.row;
    try {
      if(cmd==='reload') return await load();
      if(cmd==='errors') {
        region.value=register?'*':'';gapsOnly=false;status='unlinked';reason='error';
        $('#farm-reason').value=reason;$('#farms-q').value='';
        resetRows();return;
      }
      if(cmd==='retry') {
        await request('/api/files/'+encodeURIComponent(key)+'/retry-ocr',{});
        await load();
        notice('Файл поставлен в очередь на распознавание');return;
      }
      if(cmd==='xlsx') return await download();
      if(cmd==='plan') return farmPlan(data,load);
      if(cmd==='assign') return await farmAssign(key,load);
      if(cmd==='assign-suggestion') {
        const g=visible.find(row=>String(row.id)===active);
        const candidate=g?.suggestions?.[slot]?.find(f=>f.id===key);
        if(!candidate) return;
        return await farmAssign(key,async()=>{
          await load();
          if(!visible.some(row=>String(row.id)===active)) {
            notice('Привязка сохранена. Хозяйство вышло из текущего фильтра.');
          }
        },{
          entry:candidate.suggested_entry, material:slot, page:candidate.owner_pages[0],
          needsType:candidate.needs_type, period:data.plan.period, version:data.plan.version,
        });
      }
      if(cmd==='card') return farmCard(data.groups.flatMap(g=>g.records).find(r=>String(r.id)===key),load);
      if(cmd==='gaps') {gapsOnly=!gapsOnly;status='all';resetRows();return;}
      if(cmd==='filter') {status=key;reason='';$('#farm-reason').value='';resetRows();return;}
      if(cmd==='columns') {allColumns=!allColumns;draw();return;}
      if(cmd==='more') limit+=80;
      if(cmd==='show' || cmd==='slot') {
        // This draw uses the current query. A delayed search must not close the selected card.
        clearTimeout(timer);
        active=key;
        slot=button?.dataset.material||'';
      }
      const activeKey=active;
      if(cmd==='close') active=slot='';
      draw();
      if(cmd==='slot') {
        const cell=root.querySelector('[data-farm=slot][aria-current=true]');
        cell?.scrollIntoView({block:'nearest',inline:'nearest'});
        cell?.focus({preventScroll:true});
      }
      if(cmd==='show' || cmd==='slot' && innerWidth<=980) $('#farm-panel').focus({preventScroll:innerWidth>980});
      if(cmd==='close') root.querySelector('[data-farm=show][data-key="'+CSS.escape(activeKey)+'"]')?.focus();
    } catch(e) {notice(e.message,true);}
  };
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape' && !root.hidden && active && !dialog.open) root.querySelector('[data-farm=close]')?.click();
  });
  window.addEventListener('pageshow', event=>{if(event.persisted && !root.hidden) load();});
  return {load,draw:resetRows};
}
