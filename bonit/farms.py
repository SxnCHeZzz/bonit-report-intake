"""Annual obligations by site and activity, independent of file acceptance and scan deduplication."""
from collections import defaultdict
import hashlib
import json
import re
import uuid

from . import breeding, farm_match, farm_parts, ocr
from .rules import KINDS, form_direction
from .web_completeness import APPENDICES, FILE_FORMS, ONLINE_FORMS, REPORTS, file_parts
from .model import SOURCE_FOLDERS, attachment_label, validate_report_year
from .regions import REGIONS, normalized
from .scanner import BEEF, DAIRY, refresh_selex

MATERIALS = tuple(dict.fromkeys([*(k for k in KINDS if k not in farm_match.SKIP | farm_match.REGIONAL),
                                *FILE_FORMS, *ONLINE_FORMS, 'КРС-3', 'КРС-5', 'КРС-6']))
REASONS = {'stale':'Обновился племрегистр','region':'Уточнить регион','error':'Ошибки OCR',
           'queue':'Ожидают распознавания','split':'Проверить формы','owner':'Уточнить хозяйство'}
STATUSES = {'done': 'Сдано', 'missing': 'Не поступило', 'partial': 'Частично',
            'pending': 'На проверке', 'unplanned': 'Без требований',
            'outside': 'Сверх перечня', 'extra_wait': 'Вне перечня · ожидает приёмки', 'unlinked': 'Проверить привязку'}


def plan(db, period):
    row = db.execute('SELECT * FROM farm_plans WHERE period=?', (period,)).fetchone()
    latest = db.execute('SELECT max(id) FROM breeding_imports').fetchone()[0]
    return dict(period=period, latest=latest, version=row['version'] if row else latest,
                revision=row['revision'] if row else 0, rules=json.loads(row['rules']) if row else {})


def directory(reg, version, region=None):
    rows = breeding.register_rows(reg, version, region)
    edits = {r['entry']: dict(r) for r in reg.db.execute("""SELECT c.* FROM farm_cards c
        JOIN breeding_entries e ON e.id=c.entry WHERE e.version=? AND (? IS NULL OR e.region=?)""", (version,region,region))}
    for row in rows:
        edit = edits.get(row['id'])
        if edit:
            row.update(original_name=row['name'], original_address=row['address'],
                       name=edit['name'], address=edit['address'], note=edit['note'], revision=edit['revision'])
    return rows


def activities(db, version):
    return [r[0] for r in db.execute("""SELECT DISTINCT activity FROM breeding_entries
        WHERE version=? AND activity<>'' ORDER BY activity""", (version,))]


def suggested_materials(activity):
    """Draft only. The saved plan remains the sole source of obligations."""
    direction = farm_match.activity_direction(activity)
    if direction:
        reports = [kind for kind, scope in REPORTS if scope == direction and kind not in farm_match.REGIONAL]
        forms = [code for code in (*FILE_FORMS, *ONLINE_FORMS) if form_direction(code) == direction]
        return reports + forms + ['КРС-11']
    if activity == 'Сервисные организации':
        return [code for code in FILE_FORMS if code.startswith('Лаб-')] + ['КРС-10']
    if activity == 'Организация по искусственному осеменению':
        return ['Картотека быков', 'Справка о БД', 'КРС-3', 'КРС-5', 'КРС-6']
    return ['Карточка хозяйства', 'Зоотехнический отчёт']


def plan_suggestions(db, version):
    return {activity: suggested_materials(activity) for activity in activities(db, version)}


def versions(db):
    return [dict(row) for row in db.execute("""SELECT id,created FROM breeding_imports ORDER BY id DESC""")]


def save_plan(reg, period, data):
    if not reg.operator.admin:
        raise PermissionError('Правила задаёт администратор')
    validate_report_year(period)
    current = plan(reg.db, period)
    if current['revision'] != data.get('revision'):
        raise ValueError('Правила изменились. Обновите страницу.')
    version, rules = data.get('version'), data.get('rules')
    if type(version) is not int or version not in {v['id'] for v in versions(reg.db)}:
        raise ValueError('Выберите версию племрегистра')
    allowed = activities(reg.db, version)
    if not isinstance(rules, dict) or not all(
            k in allowed and isinstance(v, list) and v and all(x in MATERIALS for x in v)
            and len(set(v)) == len(v) for k, v in rules.items()):
        raise ValueError('Проверьте виды деятельности и документы')
    reg.db.execute("""INSERT INTO farm_plans VALUES(?,?,?,1)
        ON CONFLICT(period) DO UPDATE SET version=excluded.version, rules=excluded.rules,
        revision=farm_plans.revision+1""", (period, version, json.dumps(rules, ensure_ascii=False)))
    reg.audit('Изменены требования за год', period, dict(previous=current, version=version, rules=rules))
    refresh_selex(reg, period=period)


def text_field(data, key, limit=500):
    value = data.get(key, '')
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('Проверьте длину поля')
    return value.strip()


def edit_card(reg, data):
    if not reg.operator.admin:
        raise PermissionError('Карточку изменяет администратор')
    ident = data.get('entry')
    if type(ident) is not int or not reg.db.execute('SELECT 1 FROM breeding_entries WHERE id=?', (ident,)).fetchone():
        raise LookupError('Хозяйство не найдено')
    old = reg.db.execute('SELECT * FROM farm_cards WHERE entry=?', (ident,)).fetchone()
    if (old['revision'] if old else '') != data.get('revision'):
        raise ValueError('Карточка уже изменена. Обновите страницу.')
    values = dict(name=text_field(data,'name',2048), address=text_field(data,'address',2048),
                  note=text_field(data,'note',1000))
    if not values['name']:
        raise ValueError('Введите название')
    reg.db.execute('INSERT OR REPLACE INTO farm_cards VALUES(?,?,?,?,?)',
                   (ident, *values.values(), uuid.uuid4().hex))
    reg.audit('Правка карточки хозяйства', str(ident), dict(previous=dict(old) if old else None, **values))


def file_context(reg, ident):
    row = reg.db.execute("""SELECT f.id,f.name,e.region,e.period,e.region_confirmed,
        d.entry,d.outside,d.revision,d.region AS old_region,d.period AS old_period
        FROM files f JOIN emails e ON e.id=f.email_id LEFT JOIN farm_documents d ON d.file_id=f.id
        WHERE f.id=? AND f.source<>'original' AND f.archive_state='' AND f.file_format<>'.eml'
        AND f.state='stored'""", (ident,)).fetchone()
    if not row or not row['region'] or not reg.operator.can_assign_region(row['region']):
        raise LookupError('Сначала назначьте доступный регион письма')
    if not row['region_confirmed'] or not row['period']:
        raise ValueError('Подтвердите регион и год письма')
    validate_report_year(row['period'])
    cfg = plan(reg.db, row['period'])
    same = row['old_region']==row['region'] and row['old_period']==row['period']
    entries = ([row['entry'], *extra_document_entries(reg.db, ident)] if same and row['entry'] else [])
    linked = [entry for value in entries if (entry := translated(reg.db, value, cfg['version']))]
    return dict(id=ident, region=row['region'], period=row['period'], version=cfg['version'],
                name=row['name'], revision=row['revision'] or '', outside=row['outside'] if same else '',
                entry=linked[0] if linked else None, linked_entries=linked,
                stale=len(entries)-len(linked))


def extra_document_entries(db, ident):
    return [row[0] for row in db.execute(
        'SELECT entry FROM farm_document_entries WHERE file_id=? ORDER BY entry', (ident,))]


def translated(db, entry, version):
    # Identical records can move to another Excel line between releases.
    while entry:
        row = db.execute("""SELECT e.version,s.next FROM breeding_entries e
            LEFT JOIN breeding_successors s ON s.previous=e.id WHERE e.id=?""", (entry,)).fetchone()
        if not row or row['version'] >= version:
            return entry if row and row['version']==version else None
        entry = row['next']


def letter_matches(reg, mail):
    region = mail['region']
    if not region or not mail['period'] or not reg.operator.can_assign_region(region):
        return {}
    cfg = plan(reg.db, mail['period'])
    if not cfg['version']:
        return {}
    lookup = farm_match.Directory(directory(reg, cfg['version'], region))
    found = {}
    for raw in reg.db.execute("""SELECT f.*,h.evidence AS hints,o.evidence AS ocr,w.sheets,s.id AS attempt,s.result
            FROM files f LEFT JOIN file_farm_hints h ON h.file_id=f.id
            LEFT JOIN file_ocr o ON o.file_id=f.id AND o.sha256=f.sha256 AND o.version=?
            LEFT JOIN file_workbook_forms w ON w.file_id=f.id
            LEFT JOIN database_scans s ON s.id=(SELECT max(id) FROM database_scans WHERE file_id=f.id)
            WHERE f.email_id=? AND f.source<>'original' AND NOT EXISTS (
                SELECT 1 FROM farm_documents d WHERE d.file_id=f.id AND d.region=? AND d.period=?)""",
            (ocr.VERSION,mail['id'],region,mail['period'])):
        f = dict(raw, period=mail['period'], region=region, region_confirmed=mail['region_confirmed'])
        f['scan'] = json.loads(f['result'] or '{}')
        m = match_file(reg.db, cfg, lookup, f)
        if m.get('confirmed') in lookup.rows:
            found[f['id']] = dict(entry=m['confirmed'], name=lookup.rows[m['confirmed']]['name'],
                                  reason=m.get('automatic','Подтверждена связь СЕЛЭКС'),
                                  owner_pages=m.get('owner_pages', []),
                                  sections=[dict(page=n, kind=k) for n,k in m.get('sections', [])])
    return found


def letter_pages(reg, mail, assignments, scans):
    """For manually linked PDFs, keep the page list separate for each site."""
    region = mail['region']
    if not region or not mail['period'] or not reg.operator.can_assign_region(region):
        return {}
    version = plan(reg.db, mail['period'])['version']
    if not version:
        return {}
    lookup = farm_match.Directory(directory(reg, version, region))
    sites = defaultdict(set)
    for row in lookup.rows.values():
        sites[site(row)].add(row['id'])
    pages = defaultdict(list)
    for fid, entries in assignments.items():
        seen = set()
        manual = list(reg.db.execute('SELECT entry,page,last_page,material FROM farm_part_links WHERE file_id=?',(fid,)))
        for entry in entries:
            record = lookup.rows.get(translated(reg.db, entry, version))
            if not record or site(record) in seen:
                continue
            seen.add(site(record))
            members = sites[site(record)]
            numbers = lookup.manual_pages(region, members, scans.get(fid, {}))
            sections = []
            if manual:
                sections = [farm_parts.part(p['material'],p['page'],p['last_page']) for p in manual
                            if p['page'] and translated(reg.db,p['entry'],version) in members]
                ranges = [(p['page'],p['last_page']) for p in sections]
                numbers = sorted({n for n in numbers if any(a<=n<=b for a,b in ranges)} | {a for a,_ in ranges})
            if numbers:
                pages[fid].append(dict(name=record['name'], pages=numbers, **({'sections':sections} if sections else {})))
    return pages


def match_file(db, cfg, lookup, f):
    if f['scan'].get('type')=='SELEX':
        return breeding.resolve(db,f,cfg['version'],archived=cfg['version']!=cfg['latest'])
    hints = json.loads(f['hints'] or '{}')
    if f.get('ocr'):
        hints['ocr'] = json.loads(f['ocr'])
    return lookup.resolve(f, f['region'], hints, json.loads(f['sheets'] or '[]'))


def choices(reg, ident):
    context = file_context(reg, ident)
    context['rows'] = directory(reg, context['version'], context['region'])
    if not context['revision']:
        mail = reg.db.execute('SELECT * FROM emails WHERE id=(SELECT email_id FROM files WHERE id=?)',
                              (ident,)).fetchone()
        match = letter_matches(reg, mail).get(ident)
        if match:
            context['linked_entries'] = [match['entry']]
            if reg.file(ident)['file_format'] != '.fdb':
                context['automatic'] = match['reason']
    farm_parts.editor(reg.db, context, translated)
    return context


def assign(reg, data):
    ident = data.get('id')
    if not isinstance(ident,str):
        raise ValueError('Выберите файл')
    current = file_context(reg, ident)
    if any(current[k] != data.get(k) for k in ('revision','region','period','version')):
        raise ValueError('Изменились письмо или привязка. Откройте карточку заново.')
    legacy = None if data.get('clear') or data.get('block') else data.get('entry')
    entries = data.get('entries', [legacy] if legacy is not None else [])
    outside = text_field(data, 'outside', 250)
    if (not isinstance(entries, list) or not all(type(entry) is int for entry in entries)
            or len(set(entries)) != len(entries) or (entries and outside)):
        raise ValueError('Выберите записи этого региона')
    if entries:
        allowed = {r['id'] for r in directory(reg, current['version']) if r['region']==current['region']}
        if not allowed.issuperset(entries):
            raise ValueError('Выберите записи этого региона')
    elif not outside and data.get('clear') is not True and data.get('block') is not True:
        raise ValueError('Введите название хозяйства или выберите запись')
    if current['stale'] and data.get('reviewed_stale') is not True:
        raise ValueError('Подтвердите проверку изменившихся связей')
    links = farm_parts.validate(reg.db, ident, entries, current['version'], data, translated) if entries else []
    reg.db.execute('DELETE FROM farm_documents WHERE file_id=?', (ident,))
    if entries or outside or data.get('block') is True:
        reg.db.execute('INSERT INTO farm_documents VALUES(?,?,?,?,?,?)',
                       (ident, current['region'], current['period'], entries[0] if entries else None,
                        outside, uuid.uuid4().hex))
        reg.db.executemany('INSERT INTO farm_document_entries VALUES(?,?)',
                           ((ident, entry) for entry in entries[1:]))
        farm_parts.save(reg.db, ident, links)
    reg.audit('Хозяйство документа', ident, dict(previous=current, entries=entries, outside=outside, parts=links))
    file = reg.file(ident)
    if file['file_format'] == '.fdb':
        refresh_selex(reg, email_id=file['email_id'])


def change(reg, data):
    with reg.db:
        reg.db.execute('BEGIN IMMEDIATE')
        if data.get('action')=='assign':
            assign(reg,data)
        elif data.get('action')=='edit':
            edit_card(reg,data)
        elif data.get('action')=='plan':
            save_plan(reg, str(data.get('period', '')), data)
        else:
            raise ValueError('Неизвестное действие')
    return {'ok':True}


def site(row):
    # Preserve separate addresses and activities. Never merge unidentified parties.
    tax = breeding.inn(row['inn'])
    return (row['region'], tax or row['id'], row['ogrn'], row['kpp'],
            normalized(row.get('original_address',row['address'])) or row['id'], row['activity'])


def evaluate(group):
    required = group['required']
    accepted, waiting = set(), set()
    for doc in group['files']:
        for kind in set(doc['materials']).intersection(required):
            if doc['accepted'] and not doc['conflict'] and kind not in doc.get('conflicting_forms', ()):
                accepted.add(kind)
            else:
                waiting.add(kind)
    waiting.update(f['kind'] for f in group['checks'] if f['kind'] in required)
    if 'Приложение' in required:
        for doc in group['files']:
            codes = set(doc['materials']).intersection(farm_parts.CODES)
            if codes and 'Приложение' not in doc['materials']:
                valid = codes.difference(doc.get('conflicting_forms', ()))
                (accepted if valid and not doc['conflict'] and doc['accepted'] else waiting).add('Приложение')
    group['accepted'] = sorted(accepted)
    group['waiting'] = sorted(waiting - accepted)
    group['missing'] = [k for k in required if k not in accepted | waiting]
    if not required:
        return 'unplanned'
    if len(accepted)==len(required):
        return 'done'
    if group['waiting'] or group['checks'] or any(f['conflict'] for f in group['files']):
        return 'pending'
    return 'partial' if accepted else 'missing'


def suggest_files(f, doc, scan, lookup, by_id, checks):
    """Offer unresolved originals for review without changing the annual counts."""
    if (not doc['downloadable'] or not f['region_confirmed'] or f['manual']
            or scan.get('summary')):
        return
    region = f['region']
    hints = json.loads(f['hints'] or '{}')
    table = hints.get('table') or {}
    if hints.get('letter') or hints.get('multiple'):
        return
    if table.get('region') and farm_match.table_region(table['region']) != region:
        return

    found = {}
    def offer(entries, rank, reason, page=0):
        for entry in entries:
            if entry in by_id and (entry not in found or found[entry][0] < rank):
                found[entry] = (rank, reason, page)

    for name, pages in scan.get('mentions', {}).items():
        if pages:
            page = min(pages)
            offer(lookup.by_table.get((region, name), ()), 3, f'Название на стр. {page}', page)
    for name in [*hints.get('name', ()), table.get('name', '')]:
        key = farm_match.canonical(name)
        offer(lookup.by_table.get((region, key), ()), 3, 'Название в документе')

    # Name in a filename is a weaker clue. Prefer an exact name from the contents.
    if not found:
        tokens = farm_match.canonical(farm_match.name_key(f['name'].rsplit('.', 1)[0], region)).split()[:48]
        for start in range(len(tokens)):
            for end in range(len(tokens), start+1, -1):
                key = ' '.join(tokens[start:end])
                if len(key) < 7 or not farm_match.LEGAL.match(key):
                    break
                if entries := lookup.by_table.get((region, key)):
                    offer(entries, 2, 'Название в имени файла')
                    break

    if len({by_id[entry]['id'] for entry in found}) > 1 and f['direction'] in ('молочный', 'мясной'):
        same_direction = {entry: clue for entry, clue in found.items()
                          if farm_match.activity_direction(by_id[entry]['activity']) == f['direction']}
        if same_direction:
            found = same_direction
    if not found or len({by_id[entry]['id'] for entry in found}) != 1:
        return
    entry = next(iter(found))
    g = by_id[entry]
    rank, reason, page = max(found.values(), key=lambda item: (item[0], -item[2]))
    direction = farm_match.activity_direction(g['activity'])
    if direction and f['direction'] in ('молочный', 'мясной') and f['direction'] != direction:
        return
    materials = set(doc['materials'])
    if materials.intersection(farm_parts.CODES):
        materials.add('Приложение')
    unknown = not materials and f['file_format']=='.pdf' and page and scan.get('pages')
    if unknown:
        materials.update(farm_parts.REPORTS)
    for kind in g['required']:
        if kind not in materials or (direction and form_direction(kind) not in ('', direction)):
            continue
        item = dict(doc, owner_pages=[page] if page else [], suggested_entry=entry if len(found)==1 else None,
                    suggestion=reason, needs_type=bool(unknown), reason=doc['reason'])
        checks[g['id'],kind].append((rank - bool(unknown), item))


def report(reg, period):
    validate_report_year(period)
    db = reg.db
    cfg = plan(db, period)
    version = cfg['version']
    rows = directory(reg, version) if version else []
    lookup = farm_match.Directory(rows)
    groups, by_id, extra, unresolved = {}, {}, {}, []
    for r in rows:
        if not r['region']:
            continue
        g = groups.setdefault(site(r), dict(id=r['id'], region=r['region'], name=r['name'],
            activity=r['activity'], records=[], files=[], checks=[],
            required=cfg['rules'].get(r['activity'], [])))
        g['records'].append(r)
        by_id[r['id']] = g
    decisions = defaultdict(list)
    for row in db.execute('''SELECT p.* FROM farm_part_links p JOIN farm_documents d
                           ON d.file_id=p.file_id WHERE d.period=?''', (period,)):
        decisions[row['file_id']].append(row)
    additional = defaultdict(list)
    for row in db.execute("""SELECT a.file_id,a.entry FROM farm_document_entries a
            JOIN farm_documents d ON d.file_id=a.file_id WHERE d.period=? ORDER BY a.entry""", (period,)):
        additional[row['file_id']].append(row['entry'])
    progress = dict(done=0, failed=0, waiting=0)
    suggestions = defaultdict(list)
    docs = db.execute("""SELECT f.id,f.name,f.kind,f.direction,f.file_format,f.review,f.state,
        f.storage_path,f.relative_name,f.source,f.size,f.issue,f.form_code,f.archive_state,f.evidence,
        h.evidence AS hints,o.evidence AS ocr,w.sheets,t.reason AS failure,
        e.id AS email_id,e.period,e.region,e.region_confirmed,e.subject,e.sender,e.received,e.sent,e.registered,
        s.id AS attempt,s.result,
        d.entry,d.outside,d.file_id AS manual FROM files f JOIN emails e ON e.id=f.email_id
        LEFT JOIN file_farm_hints h ON h.file_id=f.id
        LEFT JOIN file_ocr o ON o.file_id=f.id AND o.sha256=f.sha256 AND o.version=?
        LEFT JOIN file_workbook_forms w ON w.file_id=f.id
        LEFT JOIN ocr_retries t ON t.file_id=f.id AND o.version IS NOT NULL
        LEFT JOIN farm_documents d ON d.file_id=f.id AND d.region=e.region AND d.period=e.period
        LEFT JOIN database_scans s ON s.id=(SELECT max(id) FROM database_scans WHERE file_id=f.id)
        WHERE e.period=? AND f.source<>'original' AND f.archive_state='' AND f.file_format<>'.eml'
        AND f.review IN ('accepted','pending') ORDER BY e.registered DESC,f.name""", (ocr.VERSION,period,))
    for record in docs:
        region = record['region']
        if not region or not reg.operator.can_assign_region(region):
            continue
        f = dict(record)
        is_db = f['file_format']=='.fdb'
        if not f['manual'] and f['kind'] in farm_match.SKIP | farm_match.REGIONAL:
            continue
        scan = json.loads(f.pop('result') or '{}')
        f['scan'] = scan
        doc = {k:f[k] for k in ('id','email_id','kind','region','state','direction','sender','received',
                                'sent','registered','file_format','relative_name','size','issue')}
        stored = f['state']=='stored'
        path = f['storage_path']
        doc.update(name=attachment_label(f['name']), subject=attachment_label(f['subject']),
                   source=SOURCE_FOLDERS.get(f['source'], f['source']),
                   storage_path=str(reg.storage / path) if path and reg.operator.admin else path,
                   downloadable=stored, database=is_db, accepted=f['review']=='accepted' and stored
                   and bool(f['region_confirmed']), conflict=False, manual=bool(f['manual']),
                   owner=scan.get('farm',''), nhoz=scan.get('nhoz'))
        match = {}
        if version and f['region_confirmed'] and not f['manual']:
            match = match_file(db, cfg, lookup, f)
            doc['automatic'] = match.get('automatic', '')
        if match.get('scan_kind') and not f['kind'] and f['review']=='pending':
            doc['kind'] = f['kind'] = match['scan_kind']
        parts = file_parts(f, json.loads(f['sheets'] or '[]'))
        scan_info = json.loads(f['ocr'] or '{}')
        detected = farm_parts.detected(scan_info, json.loads(f['sheets'] or '[]'))
        eligible = stored and f['file_format'] in ocr.FORMATS and (f['file_format']=='.pdf' or f['size']<=ocr.CAP)
        if eligible:
            state = 'failed' if scan_info.get('error') or scan_info.get('failed') else 'done' if scan_info else 'waiting'
            progress[state] += 1
        doc['retry_ocr'] = bool(eligible and f['failure'])
        doc['review_group'] = ('region' if not f['region_confirmed'] else
                               'error' if scan_info.get('error') or scan_info.get('failed') else
                               'queue' if not scan_info and eligible else
                               'split' if len(detected)>1 or scan_info.get('mixed') else 'owner')
        if f['file_format']=='.pdf' and detected:
            parts = detected
        if match.get('sections') and f['file_format']!='.pdf':
            parts = [farm_parts.part(kind) for _,kind in match['sections']]
        if match.get('verified_forms'):
            # A package may include other, region-wide sheets.
            parts = [part for part in parts if part['form_code'] in match['verified_forms']
                     and ('sheet' not in part or part['sheet'] in match['verified_sheets'])]
            doc['kind'] = match['verified_forms'][0]
        def documents(selected, required=()):
            materials = {farm_parts.material(p) for p in selected} - {''}
            if 'Приложение' in required and materials.intersection(farm_parts.CODES):
                materials.add('Приложение')
            return dict(doc, parts=selected, materials=sorted(materials))
        doc = documents(parts)
        original = [e for e in [f['entry'], *additional.get(f['id'], ())] if e and f['manual']]
        mapping = {e:translated(db, e, version) for e in original}
        entries = list(mapping.values())
        if match.get('confirmed'):
            entries.append(match['confirmed'])
        linked = {by_id[e]['id']:by_id[e] for e in entries if e in by_id and by_id[e]['region']==region}
        stale = len(original)-sum(e in by_id and by_id[e]['region']==region for e in mapping.values())
        if f['region_confirmed'] and f['outside']:
            key = (region, normalized(f['outside']))
            g = extra.setdefault(key,dict(id='x'+f['id'],name=f['outside'],region=region,
                activity='',records=[],files=[],checks=[],required=[]))
            g['files'].append(doc)
            if doc['retry_ocr']:
                unresolved.append(dict(doc,reason=f['failure']))
        elif f['region_confirmed'] and linked:
            saved = decisions.get(f['id'], ()) if f['manual'] else ()
            owners = farm_parts.page_owners(lookup,region,scan_info) if f['manual'] else {}
            shared = (len(linked)>1 or stale or scan_info.get('mixed')
                      or json.loads(f['hints'] or '{}').get('multiple'))
            needs_review = False
            assigned_parts = set()
            for g in linked.values():
                ids = {r['id'] for r in g['records']}
                selected = parts
                if saved:
                    selected = [farm_parts.part(l['material'], l['page'], l['last_page'], l['sheet'])
                                for l in saved if mapping.get(l['entry']) in ids]
                elif f['manual'] and detected:
                    selected = farm_parts.scoped(detected, ids, owners, shared)
                    assigned_parts.update((farm_parts.material(p),p.get('page'),p.get('sheet')) for p in selected)
                elif f['manual'] and shared and f['file_format'] in ('.pdf','.xlsx','.xlsm','.xls'):
                    selected = []
                item = documents(selected, g['required'])
                if f['file_format']=='.pdf':
                    numbers = (lookup.manual_pages(region, ids, scan_info)
                               if f['manual'] else match.get('owner_pages', []))
                    if saved:
                        numbers = [n for n in numbers if any(p['page']<=n<=p['last_page'] for p in selected)]
                    item['owner_pages'] = sorted(set(numbers).union(p['page'] for p in selected if saved and p.get('page')))
                blocked = f['manual'] and not saved and eligible and (
                    not scan_info or scan_info.get('error') or scan_info.get('failed'))
                if blocked or not selected:
                    item['accepted'] = False
                    item['issue'] = ('Ожидает распознавания' if not scan_info and blocked else
                                     'Ошибка распознавания' if blocked else 'Укажите формы этого хозяйства')
                    needs_review = True
                if stale:
                    item['issue'] = 'После обновления племрегистра проверьте остальные привязки'
                direction = farm_match.activity_direction(g['activity'])
                conflict = bool(direction and (f['direction'] in ('мясной','молочный') and
                    f['direction']!=direction or f['kind'] in (DAIRY,BEEF) and direction not in f['kind']))
                conflicts = [k for k in item['materials'] if direction and form_direction(k) not in ('', direction)]
                if 'Приложение' in item['materials'] and conflicts and not (
                        set(item['materials']).intersection(farm_parts.CODES)-set(conflicts)):
                    conflicts.append('Приложение')
                if selected and (saved or detected):
                    item['kind'] = selected[0]['kind'] if len(selected)==1 else 'Несколько форм'
                g['files'].append(dict(item, conflict=conflict, conflicting_forms=conflicts))
            if f['manual'] and not saved and len(assigned_parts)<len(detected):
                needs_review = True
                if doc['review_group']=='owner':
                    doc['review_group'] = 'split'
            if doc['retry_ocr'] and not stale and not needs_review:
                unresolved.append(dict(doc, reason=f['failure']))
            if stale or needs_review:
                reason = (f'Проверьте привязки после обновления племрегистра · {stale}' if stale else
                          next((i['issue'] for g in linked.values() for i in g['files'][-1:] if i['issue']),
                               'Проверьте формы'))
                unresolved.append(dict(doc, reason=reason, stale=stale))
        else:
            doc['reason'] = f['failure'] or ('Фото больше 24 МБ. Проверьте вручную' if
                f['file_format'] in ocr.IMAGES and f['size']>ocr.CAP else '') or match.get('label') or ('Подтвердите регион' if not f['region_confirmed']
                else 'Привязка снята' if f['manual'] and not f['entry'] else 'Перепроверьте привязку' if f['manual'] else 'Укажите хозяйство')
            if stale:
                doc.update(stale=stale, reason='Повторите привязку после обновления племрегистра')
            unresolved.append(doc)
            suggest_files(f, doc, scan_info, lookup, by_id, suggestions)
            marked = set()
            for candidate in match.get('candidates',[]):
                if match.get('suggested') and candidate['id'] != match['suggested']:
                    continue
                g = by_id.get(candidate['id'])
                if g and g['id'] not in marked:
                    g['checks'].append(doc)
                    marked.add(g['id'])
    result = list(groups.values()) + list(extra.values())
    for g in result:
        g['status'] = evaluate(g)
        candidates = {}
        for kind in g['missing']:
            choices = suggestions.get((g['id'],kind), ())
            if choices:
                candidates[kind] = [item for _,item in sorted(choices, key=lambda pair: -pair[0])[:5]]
        if candidates:
            g['suggestions'] = candidates
        if not g['records']:
            g['status'] = 'outside' if any(f['accepted'] for f in g['files']) else 'extra_wait'
    result.sort(key=lambda g:(g['status']=='unplanned', REGIONS[g['region']], normalized(g['name'])))
    for file in unresolved:
        if file.get('stale'):
            file['review_group'] = 'stale'
    # Include letters with no reporting period separately, without assuming a year.
    has_web = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_letters'").fetchone()
    skip_info = 'AND NOT EXISTS (SELECT 1 FROM web_letters w WHERE w.email_id=e.id AND w.informational=1)' if has_web else ''
    pending = sum(n for region,n in db.execute(f'''SELECT region,count(*) FROM emails e
        WHERE (period='' OR (period=? AND (region='' OR region_confirmed=0))) {skip_info}
        GROUP BY region''', (period,)) if reg.operator.sees(region))
    snapshot = hashlib.sha256(json.dumps([cfg, result, unresolved, pending], sort_keys=True,
                                          ensure_ascii=False).encode()).hexdigest()
    regional = list(dict.fromkeys(kind for kind, _ in REPORTS if kind in farm_match.REGIONAL))
    reports = [kind for kind, _ in REPORTS if kind not in farm_match.REGIONAL]
    reports.extend(k for k in KINDS if k not in farm_match.SKIP | farm_match.REGIONAL | APPENDICES)
    columns = {'reports': list(dict.fromkeys(reports)),
               'appendices': [*FILE_FORMS, *ONLINE_FORMS, 'Приложение', 'Комплект приложений', 'Пояснение']}
    for g in result:
        for doc in g['files']:
            for part in doc['parts']:
                key = part['form_code'] or part['kind'] or 'Без типа'
                if key not in columns[part['section']]:
                    columns[part['section']].append(key)
    for k in ('КРС-3', 'КРС-5', 'КРС-6'):
        if any(k in rules for rules in cfg['rules'].values()) and k not in columns['appendices']:
            columns['appendices'].append(k)
    suggested_rules = plan_suggestions(db, version) if reg.operator.admin else {}
    return dict(plan=cfg, progress=progress, pending_letters=pending, columns=columns, regional=regional, groups=result, snapshot=snapshot, unknown=sum(not row['region'] for row in rows), unresolved=unresolved, statuses=STATUSES, reasons=REASONS,
                versions=versions(db) if reg.operator.admin else [], materials=MATERIALS,
                activities=list(suggested_rules), suggested_rules=suggested_rules)


def workbook(result, selection):
    """Export the visible rows as literal Excel strings, including leading zeroes."""
    from io import BytesIO
    from xml.sax.saxutils import escape
    from zipfile import ZipFile, ZIP_DEFLATED

    if not isinstance(selection, list) or not all(isinstance(s, str) for s in selection):
        raise ValueError('Некорректный список строк')
    selected = set(selection)
    cfg = result['plan']
    rows = [('Год','Версия','Регион','Хозяйство','Деятельность','Состояние','Принято',
             'Не поступило','На проверке','ИНН','КПП','Адрес','Файлы')]
    for g in result['groups']:
        if str(g['id']) not in selected:
            continue
        r = g['records'][0] if g['records'] else {}
        rows.append((cfg['period'],cfg['version'],REGIONS.get(g['region']),g['name'],g['activity'],
                     STATUSES[g['status']],', '.join(g['accepted']),', '.join(g['missing']),
                     ', '.join(g['waiting']),r.get('inn'),r.get('kpp'),r.get('address'),
                     ', '.join(f['name'] for f in g['files'])))
    for f in result['unresolved']:
        if f['id'] in selected:
            rows.append((cfg['period'],cfg['version'],REGIONS.get(f['region']),f['owner'],'',
                         STATUSES['unlinked'],'','',f['reason'],'','','',f['name']))
    if not selected or len(rows) != len(selected)+1:
        raise ValueError('Данные изменились. Обновите отчёт.')
    ns = 'http://schemas.openxmlformats.org/'
    rel = ns+'officeDocument/2006/relationships'
    def links(kind, target):
        return f'<Relationships xmlns="{ns}package/2006/relationships"><Relationship Id="rId1" Type="{rel}/{kind}" Target="{target}"/></Relationships>'
    def cell(value):
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]', '', str(value or ''))[:32767]
        return '<c t="inlineStr"><is><t>'+escape(text)+'</t></is></c>'
    out = BytesIO()
    with ZipFile(out, 'w', ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', f'<Types xmlns="{ns}package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        z.writestr('_rels/.rels',links('officeDocument','xl/workbook.xml'))
        z.writestr('xl/_rels/workbook.xml.rels',links('worksheet','worksheets/sheet1.xml'))
        z.writestr('xl/workbook.xml', f'<workbook xmlns="{ns}spreadsheetml/2006/main" xmlns:r="{rel}"><sheets><sheet name="Хозяйства" sheetId="1" r:id="rId1"/></sheets></workbook>')
        cols = ''.join(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>'
                       for i,width in enumerate([9,10,26,42,30,22,32,32,32,16,14,54,38],1))
        body = ''.join('<row>'+''.join(map(cell,row))+'</row>' for row in rows)
        z.writestr('xl/worksheets/sheet1.xml',f'<worksheet xmlns="{ns}spreadsheetml/2006/main">'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
            f'<cols>{cols}</cols><sheetData>{body}</sheetData><autoFilter ref="A1:M{len(rows)}"/></worksheet>')
    return out.getvalue()
