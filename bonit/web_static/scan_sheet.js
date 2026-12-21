'use strict';

// The grid and CSV always use the same filtered, sorted snapshot, including off-screen rows.
function scanCsv(columns, rows) {
  function cell(text) {
    let v = String(text);
    if (/^[\s\uFEFF]*[=+@-]/.test(v)) v = "'" + v;
    return /[;"\r\n]/.test(v) ? '"' + v.replaceAll('"','""') + '"' : v;
  }
  return '\uFEFF' + [columns, ...rows.map(f=>f.cells)].map(row=>row.map(cell).join(';')).join('\r\n') + '\r\n';
}

function scanSheet(redraw) {
  let columns = [], source = [], rows = [], column = 0, order = 1, horizontal = 0;
  const filters = new Map();
  const collator = new Intl.Collator('ru',{numeric:true});
  const popup = document.createElement('dialog');
  popup.id = 'scan-column';
  popup.setAttribute('aria-labelledby','scan-column-title');
  document.body.append(popup);

  function reset() {
    column = 0;
    order = 1;
    horizontal = 0;
    filters.clear();
  }
  function included(file, except = -1) {
    for (const [i, allowed] of filters) {
      if (i !== except && !allowed.has(file.cells[i])) return false;
    }
    return true;
  }
  function download() {
    if (!rows.length) return;
    const url = URL.createObjectURL(new Blob([scanCsv(columns, rows)],{type:'text/csv;charset=utf-8'}));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'ScanFDB.csv';
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),30000);
  }
  function openFilter(i) {
    const values = [...new Set(source.filter(f=>included(f,i)).map(f=>f.cells[i]))].sort(collator.compare);
    let chosen = new Set(filters.get(i) || values);
    popup.innerHTML = `<div class="dialog-head"><h2 id="scan-column-title">${esc(columns[i])}</h2>
      <button class="button quiet" data-op="close" aria-label="Закрыть">✕</button></div>
      <div class="column-actions"><button class="button secondary" data-op="asc">↑ По возрастанию</button>
      <button class="button secondary" data-op="desc">↓ По убыванию</button></div>
      <input type="search" aria-label="Поиск значений" placeholder="Поиск по значениям" autofocus>
      <div class="column-actions"><button class="button quiet" data-op="all">Выбрать найденные</button>
      <button class="button quiet" data-op="none">Снять все</button><span id="scan-count"></span></div>
      <div class="column-values"></div>
      <div class="column-actions"><button class="button secondary" data-op="clear">Сбросить фильтр</button>
      <button class="button primary" data-op="apply">Применить</button></div>`;
    const input=popup.querySelector('input'), list=popup.querySelector('.column-values');
    const count=()=>{ $('#scan-count').textContent='Выбрано · '+chosen.size; };
    let found, dirty=false;
    function search() {
      const term=input.value.trim().toLowerCase();
      found=values.map((v,n)=>[v,n]).filter(([v])=>(v||'(Пустые)').toLowerCase().includes(term));
      if (!dirty) chosen = new Set(term ? found.map(([v])=>v) : filters.get(i) || values);
      list.innerHTML=found.map(([v,n])=>`<label><input type="checkbox" value="${n}" ${chosen.has(v)?'checked':''}>
        <span>${esc(v||'(Пустые)')}</span></label>`).join('') || '<p>Значений не найдено</p>';
      popup.querySelector('[data-op=apply]').disabled=!found.length && !dirty;
      count();
    }
    input.oninput=search;
    input.onkeydown=e=>{
      if (e.key==='Enter') {e.preventDefault();popup.querySelector('[data-op=apply]').click();}
    };
    list.onchange=e=>{
      const v=values[e.target.value];
      dirty=true;
      if(e.target.checked) chosen.add(v); else chosen.delete(v);
      count();
    };
    popup.onclick=e=>{
      const op=e.target.closest('[data-op]')?.dataset.op;
      if (!op) return;
      if(op==='close') return popup.close();
      if(op==='all'||op==='none') {
        if(op==='none') chosen.clear();
        if(op==='all') for(const [v] of found) chosen.add(v);
        dirty=true;
        search();
        return;
      }
      if(op==='asc'||op==='desc') {column=i;order=op==='asc'?1:-1;}
      if(op==='clear') filters.delete(i);
      if(op==='apply'){
        if(!input.value.trim() && values.length && values.every(v=>chosen.has(v))) filters.delete(i);
        else filters.set(i,chosen);
      }
      popup.close();
      redraw();
      $('#scan-sheet [data-col="'+i+'"]')?.focus({preventScroll:true});
    };
    search();
    popup.showModal();
  }
  function render(heads, items, limit) {
    columns=heads;
    source=items;
    rows=items.filter(f=>included(f)).sort((a,b)=>order*collator.compare(a.cells[column],b.cells[column]));
    const actions = `<div class="scan-bar sheet-tools">
      <b>Строк · ${rows.length} из ${items.length}</b>
      <select aria-label="Перейти к столбцу" id="scan-jump"><option value="">К столбцу…</option>
      ${columns.map((name,i)=>option(String(i),name)).join('')}</select>
      ${filters.size?`<button class="button secondary" data-sheet="clear">Снять фильтры · ${filters.size}</button>`:''}
      <button class="button primary" data-sheet="download" ${rows.length?'':'disabled'}>↓ Скачать CSV</button></div>`;
    const header=columns.map((name,i)=>`<th scope="col" aria-sort="${i===column?(order===1?'ascending':'descending'):'none'}">
      <button data-col="${i}" class="${filters.has(i)?'filtered':''}" aria-haspopup="dialog"
      aria-label="${esc(name)} · сортировка и фильтр${filters.has(i)?' активен':''}">${esc(name)}
      <span>${i===column?(order===1?'↑':'↓'):''}${filters.has(i)?'●':''} ▾</span></button></th>`).join('');
    const body=rows.slice(0,limit).map(f=>`<tr>${f.cells.map((v,i)=>i===0?
      `<td><button class="sheet-path" data-scan="file" data-key="${esc(f.id)}" title="${esc(v)}"><b>${esc(f.name)}</b><small>${esc(v)}</small></button></td>`:
      `<td>${esc(v)}</td>`).join('')}</tr>`).join('');
    return actions+`<div id="scan-sheet" class="scan-scroll" tabindex="0" role="region" aria-label="Результаты ScanFDB">
      <table><thead><tr>${header}</tr></thead><tbody>${body}</tbody></table></div>`+
      (rows.length?'':'<p class="empty">Нет подходящих строк. Измените условия или сбросьте фильтр.</p>')+
      (rows.length>limit?`<button class="button secondary" data-scan="more">Показать ещё</button>`:'');
  }
  function bind() {
    const grid=$('#scan-sheet');
    if(!grid) return;
    grid.scrollLeft=horizontal;
    grid.onscroll=()=>{horizontal=grid.scrollLeft;};
    grid.onclick=e=>{
      const head=e.target.closest('[data-col]');
      if(head) openFilter(Number(head.dataset.col));
    };
    $('#scan-jump').onchange=e=>{
      const target=grid.querySelector('[data-col="'+e.target.value+'"]');
      if(!target) return;
      grid.scrollLeft=target.closest('th').offsetLeft-grid.querySelector('th').offsetWidth;
      target.focus({preventScroll:true});
      e.target.value='';
    };
    $('[data-sheet="download"]').onclick=download;
    const clear=$('[data-sheet="clear"]');
    if(clear) clear.onclick=()=>{filters.clear();redraw();};
  }
  return {render,bind,reset,editing:()=>popup.open};
}
