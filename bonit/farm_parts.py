"""Form-level decisions. A page mention is never enough to close an obligation."""
from collections import defaultdict
import hashlib
import json

from . import farm_match, ocr
from .rules import form_kind, form_direction
from .web_completeness import FILE_FORMS, ONLINE_FORMS, APPENDICES

REPORTS = ('Карточка хозяйства', 'Зоотехнический отчёт')
CODES = (*FILE_FORMS, *ONLINE_FORMS, 'КРС-3', 'КРС-5', 'КРС-6')
MATERIALS = (*REPORTS, *CODES, 'Приложение', 'Пояснение', 'Справка о БД', 'Дополнительный материал')


def material(part):
    return part['form_code'] or part['kind']


def part(kind, page=0, last_page=0, sheet=''):
    code = kind if kind in CODES else ''
    result = dict(kind=form_kind(code) if code else kind, form_code=code,
                  section='appendices' if code or kind in APPENDICES else 'reports',
                  direction=form_direction(code))
    if page:
        result.update(page=page, last_page=last_page or page)
    if sheet:
        result['sheet'] = sheet
    return result


def detected(scan, sheets):
    return [part(kind, page) for page, kind in sorted(
        scan.get('sections', []) + scan.get('forms', [])) if kind in MATERIALS] + [
        part(code, sheet=sheet) for code, sheet in sheets if code in MATERIALS and sheet]


def page_owners(lookup, region, scan):
    owners = defaultdict(set)
    for name, numbers in scan.get('mentions', {}).items():
        for number in numbers:
            owners[number].update(lookup.by_table.get((region, name), ()))
    return owners


def scoped(parts, ids, owners, shared):
    """Retain a title only if it can be attributed to this site alone."""
    result = []
    for item in parts:
        candidates = owners.get(item.get('page'))
        if candidates and candidates <= ids:
            result.append(item)
        elif not shared and not candidates:
            result.append(item)
    return result


def context(db, ident, version, translate):
    row = db.execute("""SELECT f.sha256,f.file_format,f.kind,f.form_code,f.size,o.evidence,w.sheets,h.evidence AS hints
        FROM files f LEFT JOIN file_ocr o ON o.file_id=f.id AND o.sha256=f.sha256 AND o.version=?
        LEFT JOIN file_workbook_forms w ON w.file_id=f.id
        LEFT JOIN file_farm_hints h ON h.file_id=f.id WHERE f.id=?""",(ocr.VERSION,ident)).fetchone()
    scan = json.loads(row['evidence'] or '{}')
    sheets = json.loads(row['sheets'] or '[]')
    known = {title for _,title in sheets}
    for title in json.loads(row['hints'] or '{}').get('worksheets', ()):
        if title not in known:
            sheets.append(('', title))
    saved = []
    for link in db.execute('SELECT * FROM farm_part_links WHERE file_id=? ORDER BY page,sheet',(ident,)):
        saved.append(dict(entry=translate(db, link['entry'], version), material=link['material'],
                          page=link['page'], last_page=link['last_page'], sheet=link['sheet']))
    token = hashlib.sha256(json.dumps(list(row), ensure_ascii=False).encode()).hexdigest()
    return row, scan, sheets, saved, token


def editor(db, data, translate):
    row, scan, sheets, saved, token = context(db, data['id'], data['version'], translate)
    pdf = row['file_format']=='.pdf'
    lookup = farm_match.Directory(data['rows'])
    region = data['region']
    owners = page_owners(lookup, region, scan)
    suggestions = defaultdict(list)
    for number, matches in owners.items():
        for entry in matches:
            if not suggestions[entry]:
                suggestions[entry].append('Название на стр. '+str(number) if pdf else 'Название в документе')
    hints = json.loads(row['hints'] or '{}')
    table = hints.get('table') or {}
    for value in [*hints.get('name', []),table.get('name', '')]:
        for entry in lookup.by_table.get((region, farm_match.canonical(value)), ()):
            if not suggestions[entry]:
                suggestions[entry].append('Название в документе')
    for tax in set(scan.get('inn', [])) | set(hints.get('inn', [])):
        for entry in lookup.by_tax.get((region, tax), ()):
            suggestions[entry].append('ИНН в документе')
    key = farm_match.name_key(data['name'].rsplit('.',1)[0], region)
    for entry in lookup.by_name.get((region,key), ()):
        suggestions[entry].append('Название файла')
    data['suggestions'] = {entry:', '.join(labels) for entry, labels in suggestions.items()}
    if not pdf and not sheets:
        return
    links = []
    for p in detected(scan, sheets):
        ids = owners.get(p.get('page'), set())
        choice = next(iter(ids)) if len(ids)==1 and not scan.get('uncertain_id') else None
        if choice and any(scan.get(k) and set(scan[k])!={lookup.rows[choice].get(k)} for k in ('inn','kpp','ogrn')):
            choice = None
        links.append(dict(entry=choice, material=material(p), sheet=p.get('sheet',''),
                          page=p.get('page',0), last_page=p.get('last_page',0)))
    data['editor'] = dict(pdf=pdf, shared=bool(hints.get('multiple') or scan.get('mixed')),
                          inline=pdf and row['size']<=80*1048576, pages=scan.get('pages',0),
                          error=bool(scan.get('error') or scan.get('failed')), token=token,
                          options=MATERIALS, sheets=list(dict.fromkeys(t for _,t in sheets)),
                          default=row['form_code'] or row['kind'], links=saved or links, saved=bool(saved))


def validate(db, file_id, entries, version, data, translate):
    row, scan, sheets, saved, token = context(db, file_id, version, translate)
    links = data.get('parts')
    if links is None:
        if saved and entries:
            if {link['entry'] for link in saved} != set(entries):
                raise ValueError('Уточните хозяйства для ранее распределённых форм')
            return saved
        return []
    if data.get('parts_token') != token:
        raise ValueError('Распознавание изменилось. Откройте документ заново.')
    if not isinstance(links, list) or not 1 <= len(links) <= 256:
        raise ValueError('Укажите формы и хозяйства')
    valid, seen = [], set()
    for link in links:
        if not isinstance(link, dict):
            raise ValueError('Проверьте распределение форм')
        entry, kind = link.get('entry'), link.get('material')
        start, end, sheet = link.get('page'), link.get('last_page'), link.get('sheet')
        if (type(entry) is not int or entry not in entries or kind not in MATERIALS or
                type(start) is not int or type(end) is not int or not isinstance(sheet,str)):
            raise ValueError('Выберите форму и хозяйство для каждой строки')
        if row['file_format']=='.pdf':
            if sheet or not 1 <= start <= end <= scan.get('pages', 0):
                raise ValueError('Проверьте номера страниц PDF')
        elif start or end or not sheet or sheet not in {t for _,t in sheets}:
            raise ValueError('Выберите лист этой книги')
        key = (entry, kind, start, end, sheet)
        if key in seen:
            raise ValueError('Одна и та же форма указана дважды')
        seen.add(key)
        valid.append(dict(entry=entry,material=kind,page=start,last_page=end,sheet=sheet))
    if set(entries) != {link['entry'] for link in valid}:
        raise ValueError('Укажите форму для каждого выбранного хозяйства')
    return valid


def save(db, ident, links):
    db.executemany('INSERT INTO farm_part_links(file_id,entry,page,last_page,sheet,material) VALUES(?,?,?,?,?,?)',
                   ((ident, l['entry'], l['page'], l['last_page'], l['sheet'], l['material']) for l in links))
