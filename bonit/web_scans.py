"""Region-scoped scan history and reviewed pairs of database submissions."""
from collections import defaultdict
from datetime import date
import hashlib
import json
import uuid

from . import breeding, farms
from .model import validate_report_year
from .scanner import BEEF, BULLS, DAIRY, STATUS, validate

TITLES = {'calving': 'Последний отёл', 'milk': 'Контрольная дойка',
          'semen_date': 'Изменение данных о семени', 'bulls': 'Записей быков и семени',
          'total': 'Всего коров'}
BUSY = {'queued', 'running'}


CSV_COLUMNS = (
    'Полный путь', 'Читаемость', 'Nhoz', 'Код базы данных', 'Название хозяйства',
    'Регион', 'Тип БД', 'Дата последнего отела', 'Дата последнего контроля молока',
    'Распределение пород', 'Дата последнего редактирования семени', 'Распределение семени',
    'Число быков и семени', 'Сообщение об ошибке',
)


def csv_row(f, path):
    """Match ScanFDB's CsvExporter, using the stored file rather than the scratch copy."""
    scan = f['scan']
    m = scan.get('metrics', {})
    breeds = sorted((m.get('breeds') or {}).items(), key=lambda item: (-item[1], int(item[0])))
    code = None
    if scan:
        prefix = f"{scan['nobl']}_{scan['nhoz']}"
        if scan['type'] == 'BULLS':
            code = prefix + '_BULLS'
        elif breeds:
            code = prefix + '_' + '_'.join(key for key, _ in breeds)
        else:
            code = f"{scan['nhoz']}_NO_DATA"
    readable = 'Успешно' if scan else f['label']
    values = (path, readable, scan.get('nhoz'), code, scan.get('farm'), scan.get('region'),
              scan.get('type'), m.get('calving'), m.get('milk'),
              ' | '.join(f'{key} - {count}' for key, count in breeds) or None,
              m.get('semen_date'),
              ' | '.join(f'{year} - {count}' for year, count in (m.get('semen') or {}).items()) or None,
              m.get('bulls'))
    return ['Н/Д' if v is None or v == '' else str(v) for v in values] + [f['issue']]


def advice(a, b, entry):
    """Report differences, never select a version as a side effect."""
    if entry['separate']:
        return 'Базы отмечены как самостоятельные. Сравнивайте каждую со своими редакциями.', []
    if entry['status'] == 'Точная копия':
        return 'Содержимое файлов совпадает. Сверьте назначение и не учитывайте одну сдачу дважды.', []
    if entry['status'] == 'Возможная копия':
        return 'Показатели совпадают, но файлы разные. Проверьте сопроводительные письма перед выбором версии.', []
    if entry['status'] == 'Конфликт':
        return 'Сверьте владельца в SHOZ, категорию, регион и год с обоими письмами.', []
    if entry['status'] == 'Недостаточно данных':
        return 'Повторите проверку баз. Для выбора версии нужны сопоставимые показатели.', []

    left, right = a['scan']['metrics'], b['scan']['metrics']
    notes, newer = [], set()
    for key in ('calving', 'milk', 'semen_date'):
        x, y = left.get(key), right.get(key)
        if x and y and x != y:
            days = (date.fromisoformat(y) - date.fromisoformat(x)).days
            label = 'Б' if days > 0 else 'А'
            newer.add(label)
            notes.append(f"{TITLES[key]} в версии {label} позже на {abs(days)} дн.")
    if left.get('breeds') != right.get('breeds'):
        x, y = sum(left['breeds'].values()), sum(right['breeds'].values())
        notes.append(f'Коров в базе А — {x}, в базе Б — {y} ({y-x:+d}).' if x != y
                     else 'Поголовье совпадает, распределение по породам изменилось.')
    if left.get('bulls') != right.get('bulls'):
        notes.append(f"Записей быков и семени в А — {left['bulls']}, в Б — {right['bulls']}.")
    if left.get('semen') != right.get('semen'):
        notes.append('Различаются год или остаток доз семени.')
        if left['semen'].keys() != right['semen'].keys():
            return 'Остатки за разные годы. Сверьте отчётный период вручную.', notes
    if len(newer) > 1:
        return 'Даты указывают на разные версии. Проверьте обе базы вручную.', notes
    if not newer:
        return 'По показателям нельзя определить, какая база новее. Уточните редакцию по письмам.', notes
    label = next(iter(newer))
    return f'В версии {label} более поздние события. Проверьте её первой перед выбором актуальной базы.', notes


def digest(*values):
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def metrics(scan):
    data = {}
    for key, value in scan.get('metrics', {}).items():
        if key in ('breeds', 'semen'):
            prefix = 'Порода №' if key == 'breeds' else 'Остаток доз за '
            if value:
                for code in sorted(value, key=int):
                    data[prefix + code] = value[code]
                if key == 'breeds':
                    data[TITLES['total']] = sum(value.values())
            else:
                data['Распределение пород' if key == 'breeds' else 'Остаток доз'] = None
        elif key in TITLES:
            data[TITLES[key]] = value
    return data


def inventory(reg):
    rows = reg.db.execute("""SELECT f.id,f.email_id,f.name,f.storage_path,f.sha256,f.kind,f.review,f.size,
        e.period,e.region,e.region_confirmed,e.received,e.registered,e.subject,s.id AS attempt,s.status,s.issue,
        s.result,s.finished,s.version,m.series,m.current,m.snapshot
        FROM files f JOIN emails e ON e.id=f.email_id
        LEFT JOIN database_scans s ON s.id=(SELECT MAX(id) FROM database_scans WHERE file_id=f.id)
        LEFT JOIN database_series_files m ON m.file_id=f.id
        WHERE f.file_format='.fdb' AND f.state='stored' ORDER BY e.registered, f.rowid""")
    files = {}
    for row in rows:
        if not reg.operator.sees(row['region']):
            continue
        f = dict(row)
        scan = json.loads(f.pop('result') or '{}')
        f.update(scan=scan, metrics=metrics(scan))
        if scan:
            f['status'] = 'partial' if validate(scan, f['kind']) else 'ok'
            f['issue'] = 'Часть показателей недоступна' if f['status'] == 'partial' else ''
        f['label'] = STATUS.get(f['status'], 'Ожидает проверки')
        identity = digest(f['id'], f['region'], f['period'], f['kind'], f['sha256'],
                          scan.get('nhoz'), scan.get('nobl'), scan.get('type'))
        if f['snapshot'] != identity:
            f.update(series=None, current=None)
        f['snapshot'] = identity
        files[f['id']] = f
    return files


def group(f):
    scan = f['scan']
    if f['period'] and f['region'] and scan:
        return (f['period'], f['region'], scan['nobl'], scan['nhoz'], scan['type'])


def classify(a, b):
    same = a['sha256'] == b['sha256']
    if not same and (not group(a) or group(a) != group(b)):
        return None
    if same and (not a['kind'] or not b['kind']) and a['region'] == b['region'] and a['period'] == b['period']:
        return 'Точная копия', 'Совпадает SHA-256, уточните категорию'
    if any(a[k] != b[k] for k in ('region', 'period', 'kind')):
        return ('Конфликт', 'Совпадает файл, различается назначение') if same else None
    if same:
        return 'Точная копия', 'Совпадает SHA-256'
    if a['kind'] not in (BULLS, DAIRY, BEEF) or (a['kind'] == BULLS) != (a['scan']['type'] == 'BULLS'):
        return 'Конфликт', 'Проверьте категорию базы'
    if a['scan']['farm'].casefold() != b['scan']['farm'].casefold():
        return 'Конфликт', 'Разные названия в SHOZ'
    if a['status'] != 'ok' or b['status'] != 'ok' or a['version'] != b['version']:
        return 'Недостаточно данных', 'Нет полных сопоставимых показателей'
    if a['metrics'] == b['metrics']:
        return 'Возможная копия', 'Показатели совпали, файлы разные'
    return 'Разные версии', 'Есть различия в показателях'


def decisions(reg):
    latest = {}
    for row in reg.db.execute("""SELECT id,first_id,second_id,decision,snapshot FROM database_comparisons
            WHERE id IN (SELECT MAX(id) FROM database_comparisons GROUP BY first_id,second_id)"""):
        latest[(row['first_id'],row['second_id'])] = row
    return latest


def pair(a, b, latest):
    match = classify(a, b)
    if not match:
        return None
    ids = sorted((a['id'], b['id']))
    snapshot = digest(*sorted((a['snapshot'], b['snapshot'])))
    old = latest.get(tuple(ids))
    separate = bool(old and old['snapshot'] == snapshot and old['decision'] == 'separate')
    same_series = bool(a['series'] and a['series'] == b['series'])
    current = next((f['id'] for f in (a, b) if same_series and f['current']), None)
    token = digest(snapshot, old['id'] if old else 0, *[(f['attempt'], f['series'], f['current']) for f in (a, b)])
    return dict(a=a['id'], b=b['id'], status=match[0], reason=match[1], token=token,
                separate=separate and not same_series, current=current, linked=same_series,
                selectable=match[0] in ('Разные версии', 'Точная копия', 'Возможная копия')
                and bool(a['region'] and a['period'] and a['kind'] and b['kind']) and all(f['status'] not in BUSY for f in (a,b)))


def listing(reg, *, include_register=False, register_period=None):
    if register_period is not None:
        validate_report_year(register_period)
    files = inventory(reg)
    hashes, owners = defaultdict(set), defaultdict(set)
    latest = decisions(reg)
    actors = {}
    if reg.operator.admin:
        for record in reg.db.execute("SELECT payload,created FROM audit WHERE event='Сравнение баз'"):
            data = json.loads(record['payload'])
            actors[data.get('сравнение')] = dict(created=record['created'], operator=data.get('оператор'),
                                                full_name=data.get('ФИО'))
    pairs = []
    for ident, f in files.items():
        key = group(f)
        prior = hashes[f['sha256']] | (owners[key] if key else set())
        for other in sorted(prior):
            entry = pair(files[other], f, latest)
            if entry:
                entry['advice'], entry['notes'] = advice(files[other], f, entry)
                old = latest.get(tuple(sorted((other, ident))))
                if old and old['id'] in actors and old['snapshot'] == digest(*sorted((files[other]['snapshot'],f['snapshot']))):
                    entry['actor'] = actors[old['id']]
                pairs.append(entry)
        hashes[f['sha256']].add(ident)
        if key:
            owners[key].add(ident)
    book = reg.db.execute('SELECT id,created FROM breeding_imports ORDER BY id DESC LIMIT 1').fetchone()
    pinned = dict(reg.db.execute('SELECT period,version FROM farm_plans'))
    overrides = {r['file_id']: r for r in reg.db.execute('''SELECT d.* FROM farm_documents d
        JOIN files f ON f.id=d.file_id JOIN emails e ON e.id=f.email_id
        WHERE e.region=d.region AND e.period=d.period AND e.region_confirmed=1 AND f.file_format='.fdb' ''')}
    for f in files.values():
        version = pinned.get(f['period'], book['id'] if book else None)
        manual = overrides.get(f['id'])
        if manual:
            linked = [manual['entry'], *farms.extra_document_entries(reg.db, f['id'])]
            entries = [farms.translated(reg.db, entry, version) for entry in linked if entry]
            records = [dict(record) for entry in entries if entry and (record := reg.db.execute(
                'SELECT * FROM breeding_entries WHERE id=? AND region=?', (entry, f['region'])).fetchone())]
            name = manual['outside'] or ', '.join(dict.fromkeys(r['name'] for r in records))
            stale = len(entries) - len(records)
            label = ('Вне перечня · ' if manual['outside'] else 'Привязано вручную · ')+name
            if stale or not name:
                label = 'Перепроверьте привязку файла' + (' · '+name if name else '')
            f['breeding'] = dict(label=label, manual=True, review=bool(stale),
                                 confirmed=records[0]['id'] if records and not stale else None, candidates=records)
        elif f['scan'].get('type') == 'SELEX' and book:
            f['breeding'] = breeding.resolve(reg.db, f, version, archived=version!=book['id'])
        if 'breeding' in f and book and version!=book['id']:
            f['breeding']['archive'] = version
        for field in ('breedNames', 'inn', 'kpp'):
            f['scan'].pop(field, None)
        relative = f.pop('storage_path')
        path = str(reg.storage / relative) if reg.operator.admin else relative
        f['cells'] = csv_row(f, path)
        for key in ('series', 'snapshot'):
            del f[key]
    result = {'files': files, 'pairs': pairs[::-1], 'columns': CSV_COLUMNS, 'book': dict(book) if book else None}
    if include_register:
        register_book = book
        if book and register_period is not None:
            version = pinned.get(register_period, book['id'])
            register_book = reg.db.execute('SELECT id,created FROM breeding_imports WHERE id=?', (version,)).fetchone()
        result['book'] = dict(register_book) if register_book else None
        result['latest_version'] = book['id'] if book else None
        result['entries'] = farms.directory(reg, register_book['id']) if register_book else []
        if register_period is not None:
            result['farm_files'] = [
                {'entries': [row['id'] for row in group['records']], 'files': group['files']}
                for group in farms.report(reg, register_period)['groups'] if group['records'] and group['files']
            ]
    return result


def change(reg, data):
    with reg.db:
        reg.db.execute('BEGIN IMMEDIATE')
        files = inventory(reg)
        first, second = data.get('a'), data.get('b')
        if not isinstance(first, str) or first not in files:
            raise LookupError('База не найдена')
        a = files[first]
        action = data.get('action')
        if action == 'breeding':
            return breeding.decide(reg, a, data)
        if action == 'retry':
            if a['status'] in BUSY or a['attempt'] != data.get('attempt'):
                raise ValueError('Состояние изменилось. Обновите список.')
            reg.db.execute("INSERT INTO database_scans(file_id,sha256,status) VALUES(?,?,'queued')",
                           (first, a['sha256']))
            reg.audit('Повторная проверка базы', first, {})
            return {'ok': True}
        if not isinstance(second, str) or second not in files or first == second:
            raise LookupError('Пара не найдена')
        b = files[second]
        p = pair(a, b, decisions(reg))
        if not p or data.get('token') != p['token']:
            raise ValueError('Сравнение изменилось. Обновите список.')
        if action not in ('choose', 'separate', 'undo'):
            raise ValueError('Неизвестное действие')
        db = reg.db
        decision = action
        previous = [f['id'] for f in files.values() if f['current'] and f['series'] in (a['series'], b['series'])]
        if action == 'choose':
            decision = data.get('selected')
            if not p['selectable'] or decision not in (first, second):
                raise ValueError('Выбор версии недоступен')
            if a['series'] and b['series'] and not p['linked']:
                raise ValueError('Базы принадлежат разным сериям. Сначала отмените прежний выбор.')
            series = a['series'] or b['series'] or uuid.uuid4().hex
            db.execute('UPDATE database_series_files SET current=0 WHERE series=?', (series,))
            for f in (a, b):
                db.execute('INSERT OR REPLACE INTO database_series_files VALUES(?,?,?,?)',
                           (f['id'], series, f['snapshot'], int(f['id'] == decision)))
        elif p['linked']:
            # Split the second file out without deleting either original.
            db.execute('DELETE FROM database_series_files WHERE file_id=?', (second,))
            if db.execute('SELECT COUNT(*) FROM database_series_files WHERE series=?',
                          (a['series'],)).fetchone()[0] == 1:
                db.execute('DELETE FROM database_series_files WHERE series=?', (a['series'],))
        comparison = db.execute("""INSERT INTO database_comparisons(first_id,second_id,snapshot,decision)
            VALUES(?,?,?,?)""", (*sorted((first, second)), digest(*sorted((a['snapshot'], b['snapshot']))), decision))
        reg.audit('Сравнение баз', first, {'сравнение': comparison.lastrowid, 'второй файл': second, 'решение': decision,
                  'предыдущий выбор': previous, 'основание': p['reason'], 'проверки': [a['attempt'], b['attempt']]})
    return {'ok': True}
