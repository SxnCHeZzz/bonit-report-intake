"""Resolve a SELEX owner, keeping directory evidence separate from reviewed links."""

from collections import Counter
import hashlib
from io import BytesIO
import json
from functools import lru_cache
import re
from xml.etree import ElementTree
from zipfile import BadZipFile

from .appendices import Spreadsheet
from .regions import REGIONS, named_regions, normalized


def clean(value):
    return re.sub(r'[\W_]', '', normalized(str(value or '')))


def inn(value):
    text = str(value or '').strip()
    if not re.fullmatch(r'[0-9]{10}(?:[0-9]{2})?', text) or not int(text):
        return ''

    def check(code, weights):
        return sum(int(a) * b for a, b in zip(code, weights)) % 11 % 10 == int(code[-1])

    if len(text) == 10:
        return text if check(text, [2,4,10,3,5,9,4,6,8]) else ''
    return text if (check(text[:-1], [7,2,4,10,3,5,9,4,6,8]) and
                    check(text, [3,7,2,4,10,3,5,9,4,6,8])) else ''


def kpp(value):
    text = str(value or '').strip().upper()
    return text if re.fullmatch('[0-9]{4}[0-9A-Z]{2}[0-9]{3}', text) and text != '000000000' else ''


def observations(rows):
    if not rows:
        return []
    if not isinstance(rows, list) or len(rows) > 100000:
        raise ValueError('Некорректный размер SHOZ')
    result = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 4:
            raise ValueError('Некорректная запись SHOZ')
        region, owner, tax, branch = row
        if not all(type(v) is int and 0 < v <= 2147483647 for v in (region, owner)):
            continue
        tax = inn(tax)
        if tax:
            result.add((region, owner, tax, kpp(branch)))
    return sorted(result)


@lru_cache(maxsize=512)
def region_code(name):
    exact = [code for code, label in REGIONS.items() if clean(name) == clean(label)]
    if exact:
        return exact[0]
    codes = named_regions(name)
    return next(iter(codes)) if len(codes) == 1 else ''


class BookRows(list):
    """Preserve the unique import key separately from the visible Excel row."""
    def __init__(self):
        super().__init__()
        self.sources = {}
        self.sheets = []


def parse_book(content):
    result = BookRows()
    try:
        sheets = Spreadsheet(BytesIO(content)).sheets(row_limit=1_048_576, numbered=True)
        for index, (title, rows) in enumerate(sheets):
            stats = dict(title=title, accepted=0, skipped=max(len(rows)-1,0), issues=0, recognized=False)
            result.sheets.append(stats)
            if not rows:
                continue
            header = rows[0][1]
            if [clean(header.get(i)) for i in (2,3,4,5)] != ['регион','виддеятельности','инн','кпп']:
                continue
            if 'наименован' not in clean(header.get(6)) or 'пород' not in clean(header.get(11)):
                continue
            stats['recognized'] = True
            for line, row in rows[1:]:
                if not any(row.get(i) for i in (2,3,4,6)):
                    continue
                values = [row.get(i, '').strip() for i in (2,3,4,5,6,8,11,7)]
                if any(len(v) > 2048 for v in values) or not 1 <= line <= 1_048_576:
                    raise ValueError('Некорректная строка')
                region = region_code(values[0])
                if not values[4] or not values[1]:
                    stats['issues'] += 1
                    continue
                key = index * 1_048_576 + line
                if key in result.sources or len(result) >= 100000:
                    raise ValueError('Повтор строки или превышен лимит записей')
                result.sources[key] = (title, line)
                result.append((key, region, *values[1:]))
                stats['accepted'] += 1
                stats['skipped'] -= 1
                if not region or not inn(values[2]):
                    stats['issues'] += 1
        if result and any(r[1] for r in result):
            return result
    except (BadZipFile, KeyError, IndexError, OSError, RuntimeError, ElementTree.ParseError,
            ValueError, UnicodeError, NotImplementedError) as exc:
        raise ValueError('Не удалось прочитать лист племрегистра XLSX') from exc
    raise ValueError('Нужен племрегистр XLSX с колонками региона, деятельности, ИНН, КПП, хозяйства и породы')


def unique_records(rows):
    found = {}
    for row in rows:
        key = tuple(row[1:])
        found[key] = None if key in found else row[0]
    return found


def book_keys(db, version):
    return unique_records(db.execute("""SELECT id,region,activity,inn,kpp,name,address,breed,ogrn
                                         FROM breeding_entries WHERE version=?""", (version,)))


def preview(reg, digest, entries):
    if not reg.operator.admin:
        raise PermissionError('Импорт доступен администратору')
    db = reg.db
    if db.execute('SELECT 1 FROM breeding_imports WHERE digest=?', (digest,)).fetchone():
        raise ValueError('Эта версия уже загружена')
    previous = db.execute('SELECT max(id) FROM breeding_imports').fetchone()[0]
    old = book_keys(db, previous)
    same = sum(1 for key,line in unique_records(entries).items() if line and old.get(key))
    return dict(previous=previous, total=len(entries), sheets=getattr(entries,'sheets', []), unknown=sum(not r[1] for r in entries), unchanged=same)


def carry_forward(db, previous, version):
    """Keep earlier decisions and transfer only identical, unique registry records."""
    before, after = book_keys(db, previous), book_keys(db, version)
    pairs = [(old, after[key]) for key, old in before.items() if old and after.get(key)]
    db.executemany('INSERT INTO breeding_successors VALUES(?,?)', pairs)
    db.execute("""INSERT INTO breeding_history
        SELECT ?,l.region,l.nobl,l.nhoz,l.entry,l.evidence FROM breeding_links l
        JOIN breeding_entries e ON e.id=l.entry WHERE e.version=?""", (previous, previous))
    db.execute("""INSERT INTO farm_cards SELECT s.next,c.name,c.address,c.note,c.revision
        FROM farm_cards c JOIN breeding_successors s ON s.previous=c.entry
        JOIN breeding_entries e ON e.id=s.next WHERE e.version=?""", (version,))
    db.execute("""UPDATE breeding_links SET entry=(SELECT next FROM breeding_successors WHERE previous=entry)
        WHERE entry IN (SELECT previous FROM breeding_successors JOIN breeding_entries ON id=next
                        WHERE version=?)""", (version,))
    return len(pairs)


def import_book(reg, digest, entries):
    if not reg.operator.admin:
        raise PermissionError('Импорт доступен администратору')
    db = reg.db
    with db:
        if db.execute('SELECT 1 FROM breeding_imports WHERE digest=?', (digest,)).fetchone():
            raise ValueError('Эта версия уже загружена')
        previous = db.execute('SELECT max(id) FROM breeding_imports').fetchone()[0]
        version = db.execute('INSERT INTO breeding_imports(digest) VALUES(?)', (digest,)).lastrowid
        db.executemany('''INSERT INTO breeding_entries
            (version,line,region,activity,inn,kpp,name,address,breed,ogrn) VALUES(?,?,?,?,?,?,?,?,?,?)''',
            ((version, *r) for r in entries))
        if getattr(entries, 'sources', None):
            db.executemany("""INSERT INTO breeding_sources(entry,sheet,source_line)
                SELECT id,?,? FROM breeding_entries WHERE version=? AND line=?""",
                ((sheet, line, version, key) for key,(sheet,line) in entries.sources.items()))
        stats = dict(version=version, total=len(entries), unknown=sum(not r[1] for r in entries))
        if previous:
            stats['unchanged'] = carry_forward(db, previous, version)
        reg.audit('Импорт племрегистра', str(version), stats)
        from .scanner import refresh_selex
        refresh_selex(reg)
    return stats


def register_rows(reg, version, region=None):
    """Use the same book version as the scan suggestions. Unknown regions are admin-only."""
    allowed = {code for code in REGIONS if reg.operator.can_assign_region(code)}
    if reg.operator.admin:
        allowed.add('')
    if region is not None:
        allowed.intersection_update({region})
    if not allowed:
        return []
    places = ','.join('?' for _ in allowed)
    rows = reg.db.execute(f"""SELECT e.id,coalesce(s.source_line,e.line) AS line,region,name,inn,kpp,activity,breed,address,ogrn,
        coalesce(s.sheet,'') AS source_sheet FROM breeding_entries e LEFT JOIN breeding_sources s ON s.entry=e.id
        WHERE version=? AND region IN ({places}) ORDER BY e.line""",
        (version, *sorted(allowed)))
    return [dict(row) for row in rows]


def breed(value):
    name = clean(value)
    if name in ('чпголштинская', 'крпестрголштинская'):
        return 'голштинская'
    if name == 'айрширскаякарельскийтип':
        return 'айрширская'
    return 'казахскаябелоголовая' if name == 'казахскаябелогол' else name


def dominant(scan):
    counts = Counter()
    names = scan.get('breedNames') or {}
    for code, count in (scan['metrics'].get('breeds') or {}).items():
        counts[breed(names.get(code))] += count
    ranking = counts.most_common()
    if not ranking or not ranking[0][1] or len(ranking) > 1 and ranking[0][1] == ranking[1][1]:
        return ''
    return ranking[0][0]


def address_key(value):
    text = normalized(value or '')
    text = re.sub(r'(?<!\w)г\.\s*', 'город ', text)
    text = re.sub(r'\bм\.\s*о\.(?=\s|,|$)', '', text)
    return clean(text)


def comparison(row, branch, district, main):
    # A missing value cannot establish a discrepancy.
    # Candidates are selected by exact INN and region in resolve().
    checks = {'inn': 'match'}
    for key, source, target in [('kpp', branch, kpp(row['kpp'])),
                                ('breed', main, breed(row['breed'])),
                                ('district', district, address_key(row['address']))]:
        if not source or not target:
            checks[key] = 'unknown'
        else:
            matches = source in target if key == 'district' else source == target
            checks[key] = 'match' if matches else 'different'
    return checks


def district_name(scan):
    return clean(scan.get('district')).replace('стшайговский', 'старошайговский')


def snapshot(scan, tax, branch):
    return json.dumps([tax, branch, district_name(scan), dominant(scan), clean(scan['farm'])])


def resolve(db, file, version, *, archived=False):
    scan = file['scan']
    region = file['region']
    key = scan['nobl'], scan['nhoz']
    if not region or not file['region_confirmed']:
        return {'label': 'Сначала подтвердите регион письма'}
    detected = region_code(scan.get('region') or '')
    if detected and detected != region:
        return {'label': 'Регион SHOZ расходится с письмом'}
    if 'inn' not in scan:
        return {'label': 'Повторите сканирование для сверки SHOZ'}
    # Legacy data has only its first source. Never infer additional years.
    period = file.get('period', '')
    evidence = db.execute('''WITH sources AS (
        SELECT inn,kpp,scan_id FROM shoz_scan_evidence WHERE nobl=? AND nhoz=?
        UNION ALL SELECT inn,kpp,first_scan FROM shoz_evidence WHERE nobl=? AND nhoz=?
        ) SELECT DISTINCT a.inn,a.kpp FROM sources a
        JOIN database_scans s ON s.id=a.scan_id AND s.status IN ('ok','partial')
        JOIN files f ON f.id=s.file_id AND f.sha256=s.sha256 AND f.state='stored'
        JOIN emails e ON e.id=f.email_id AND e.region=? AND e.region_confirmed=1 AND e.period=?
        WHERE f.review IN ('pending','accepted')
          AND s.id=(SELECT max(id) FROM database_scans WHERE file_id=f.id)
        ''', (*key, *key, region, period)).fetchall() if period else []
    taxes = {r[0] for r in evidence} | {inn(scan.get('inn'))}
    taxes.discard('')
    if len(taxes) != 1:
        return {'label': 'Разные ИНН в SHOZ' if taxes else 'Нет ИНН в SHOZ'}
    tax = taxes.pop()
    branches = {r[1] for r in evidence} | {kpp(scan.get('kpp'))}
    branches.discard('')
    if len(branches) > 1:
        return {'label': 'Разные КПП в SHOZ'}
    branch = next(iter(branches), '')
    entries = [dict(row) for row in db.execute('''SELECT e.id,coalesce(s.source_line,e.line) AS line,
        coalesce(s.sheet,'') AS source_sheet,activity,name,address,breed,inn,kpp,ogrn
        FROM breeding_entries e LEFT JOIN breeding_sources s ON s.entry=e.id
        WHERE version=? AND region=? AND inn=?''', (version, region, tax))]
    candidates = [r for r in entries if 'скотоводство' in normalized(r['activity'])]
    result = dict(inn=tax, kpp=branch, candidates=candidates,
                  recovered=[name for name, value, own in [('ИНН', tax, inn(scan.get('inn'))),
                                                           ('КПП', branch, kpp(scan.get('kpp')))]
                             if value and not own])
    if not candidates:
        return {**result, 'label': 'В реестре только другие виды деятельности' if entries else 'Нет совпадения по ИНН и региону'}
    if archived:
        link = db.execute("""SELECT entry,evidence FROM breeding_history
            WHERE version=? AND region=? AND nobl=? AND nhoz=?""", (version, region, *key)).fetchone()
    else:
        link = db.execute('SELECT entry,evidence FROM breeding_links WHERE region=? AND nobl=? AND nhoz=?',
                          (region, *key)).fetchone()
    district = address_key(scan.get('district')).replace('стшайговский', 'старошайговский')
    main = dominant(scan)
    for row in candidates:
        row['checks'] = comparison(row, branch, district, main)
    eligible = [r for r in candidates if r['checks']['kpp'] == 'match']
    filtered = [r for r in eligible if (not main or r['checks']['breed'] == 'match')
                and (not district or r['checks']['district'] == 'match')]
    evidence = snapshot(scan, tax, branch)
    selected = next((r for r in candidates if link and r['id'] == link[0] and link[1] == evidence), None)
    if selected:
        result.update(label='Связь подтверждена', confirmed=selected['id'])
    elif link:
        result.update(label='Перепроверьте сохранённую связь')
    elif not eligible:
        result.update(label='Проверьте КПП')
    elif not filtered:
        reasons = [title for field, title, source in [('breed', 'породу', main), ('district', 'район', district)]
                   if source and any(r['checks'][field] != 'match' for r in eligible)]
        result.update(label='Проверьте ' + ' и '.join(reasons))
    elif len(filtered) > 1:
        addresses = {clean(r['address']) for r in filtered if r['address']}
        result.update(label='Несколько адресов' if len(addresses) > 1 else 'Несколько записей хозяйства')
    else:
        result.update(label='Найден кандидат', suggested=filtered[0]['id'])
    names = scan.get('breedNames') or {}
    counts = scan['metrics'].get('breeds') or {}
    breakdown = sorted([(names.get(code) or 'Код ' + code, count) for code, count in counts.items()],
                       key=lambda pair: pair[1], reverse=True)
    result.update(linked=link[0] if link else None, breed=main, breakdown=breakdown,
                  breed_label=next((v for v, _ in breakdown if main and breed(v) == main), ''),
                  review=not selected and 'suggested' not in result)
    preferred = result.get('confirmed') or result.get('suggested')
    filtered_ids = {row['id'] for row in filtered}
    candidates.sort(key=lambda r: (r['id'] != preferred, r['id'] not in filtered_ids,
                                   r['checks']['kpp'] != 'match', r['line']))
    result['token'] = hashlib.sha256(json.dumps([file['attempt'], region, version, evidence, result],
                                               sort_keys=True).encode()).hexdigest()
    return result


def decide(reg, file, data):
    version = reg.db.execute('SELECT max(id) FROM breeding_imports').fetchone()[0]
    scan = file['scan']
    if not version or scan.get('type') != 'SELEX' or not reg.operator.can_assign_region(file['region']):
        raise LookupError('Хозяйство недоступно')
    if 'period' in file and reg.db.execute(
            'SELECT 1 FROM farm_plans WHERE period=? AND version<>?', (file['period'],version)).fetchone():
        raise ValueError('Для этого года закреплена другая версия. Укажите хозяйство файла.')
    if reg.db.execute('SELECT 1 FROM farm_documents WHERE file_id=? AND region=? AND period=?',
                      (file['id'],file['region'],file.get('period',''))).fetchone():
        raise ValueError('У файла есть ручная привязка. Обновите список.')
    result = resolve(reg.db, file, version)
    if not result.get('token') or data.get('token') != result['token']:
        raise ValueError('Данные изменились. Обновите список.')
    key = file['region'], scan['nobl'], scan['nhoz']
    entry = data.get('entry')
    if entry is None and result.get('linked'):
        reg.db.execute('DELETE FROM breeding_links WHERE region=? AND nobl=? AND nhoz=?', key)
    elif type(entry) is int and entry in [r['id'] for r in result['candidates']]:
        evidence = snapshot(scan, result['inn'], result['kpp'])
        reg.db.execute('INSERT OR REPLACE INTO breeding_links VALUES(?,?,?,?,?,?)',
                       (*key, entry, file['id'], evidence))
    else:
        raise ValueError('Выберите запись из списка')
    reg.audit('Связь с племрегистром', file['id'], {'entry':entry, 'previous':result.get('linked')})
    from .scanner import refresh_selex
    refresh_selex(reg, region=file['region'])
    return {'ok': True}
