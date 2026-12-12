"""Regional document lists for the completeness page."""

import json
import re
from pathlib import PurePosixPath

from .appendices import CAP as WORKBOOK_LIMIT
from .model import SOURCE_FOLDERS, UNINDEXED_WORKBOOK, attachment_label
from .regions import REGIONS
from .rules import form_direction, form_kind


APPENDICES = {'КРС-8', 'КРС-9', 'Приложение', 'Комплект приложений', 'Пояснение'}
REFERENCE_PERIODS = {'2025', '2026'}
REPORTS = (
    ('База Бонмилк', 'молочный'), ('Региональный свод', 'молочный'),
    ('Коды районов и хозяйств', 'молочный'), ('Справка о БД', 'молочный'),
    ('Зоотехнический отчёт', 'молочный'), ('Карточка хозяйства', 'молочный'),
    ('Селэкс — молочный скот', 'молочный'), ('Региональный свод', 'мясной'),
    ('Зоотехнический отчёт', 'мясной'), ('Карточка хозяйства', 'мясной'), ('Селэкс — мясной скот', 'мясной'),
)
FILE_FORMS = (
    *(f'КРС-{number}.{direction}' for number in (3, 5, 6) for direction in (1, 2)),
    *(f'КРС-{number}' for number in range(7, 11)),
    *(f'Лаб-{number}' for number in range(1, 7)),
)
ONLINE_FORMS = (*(f'КРС-{number}.{direction}' for number in (1, 2, 4) for direction in (1, 2)), 'КРС-11')
STATUS_NAMES = {
    'accepted': 'Принят', 'pending': 'На проверке', 'unavailable': 'Файл недоступен',
    'missing': 'Нет файла', 'indexing': 'Проверяем книги',
    'online_received': 'Получен', 'online_missing': 'Не получен',
}


def periods(db, operator, default):
    years = {default, *REFERENCE_PERIODS}
    for row in db.execute("SELECT DISTINCT region, period FROM emails WHERE period<>''"):
        if row['region'] in REGIONS and operator.sees(row['region']) and re.fullmatch(r'20[0-9]{2}', row['period']):
            years.add(row['period'])
    return sorted(years, reverse=True)


def region_files(db, region, period):
    rows = db.execute(f"""SELECT f.id, f.email_id, f.name, f.form_code, f.kind, f.direction, f.farm,
             f.relative_name, f.file_format, f.source, f.size, f.review, f.state, f.issue, f.evidence,
             e.region_confirmed, e.sender, e.subject, e.received, e.sent, e.registered,
             x.sheets, ({UNINDEXED_WORKBOOK} AND f.size<=?) AS awaiting_index
        FROM emails e JOIN files f ON f.email_id=e.id
        LEFT JOIN web_letters w ON w.email_id=e.id
        LEFT JOIN file_workbook_forms x ON x.file_id=f.id
        WHERE e.region=? AND e.period=? AND NOT COALESCE(w.informational, 0)
          AND f.source<>'original' AND f.archive_state='' AND f.file_format<>'.eml'
          AND f.kind NOT IN ('Служебный файл', 'Сопроводительное письмо')
          AND f.review IN ('accepted', 'pending')
        ORDER BY f.kind, f.direction, f.form_code, f.name, f.id""", (WORKBOOK_LIMIT, region, period))
    result = []
    awaiting_index = False
    for row in rows:
        file = dict(row)
        awaiting_index |= bool(file.pop('awaiting_index'))
        sheets = json.loads(file.pop('sheets') or '[]')
        stored = file.pop('state') == 'stored'
        region_confirmed = file.pop('region_confirmed')
        accepted = file.pop('review') == 'accepted' and region_confirmed
        status = ('accepted' if accepted else 'pending') if stored else 'unavailable'
        file.update(
            name=attachment_label(file['name']), subject=attachment_label(file['subject']),
            source=SOURCE_FOLDERS.get(file['source'], file['source']),
            status=status, status_name=STATUS_NAMES[status], downloadable=stored,
        )
        if file['form_code']:
            sheets = [(code, title) for code, title in sheets if code == file['form_code']]
        if sheets and file['kind'] in (APPENDICES | {''}):
            for code, title in sheets:
                result.append({**file, 'section': 'appendices', 'form_code': code, 'sheet': title,
                               'kind': form_kind(code), 'direction': form_direction(code)})
        else:
            appendices = file['kind'] in APPENDICES or genotype_material(file)
            file['section'] = 'appendices' if appendices else 'reports'
            result.append(file)
    if period not in REFERENCE_PERIODS:
        return {'files': result, 'note': 'Показаны поступившие файлы. Перечень ожидаемых позиций доступен за 2025 и 2026 годы.'}
    received = {row['form_code'] for row in db.execute(
        'SELECT form_code FROM online_form_receipts WHERE region=? AND period=?', (region, period))}
    return {'files': expected_coverage(result, awaiting_index, received),
            'note': 'Для онлайн-форм отметку ставит оператор. Применимость по хозяйствам и лабораториям здесь не проверяется.'}


def online_status(received):
    status = 'online_received' if received else 'online_missing'
    return {'status': status, 'status_name': STATUS_NAMES[status], 'online_received': received}


def set_online_receipt(db, region, period, code, received):
    if period not in REFERENCE_PERIODS or code not in ONLINE_FORMS or not isinstance(received, bool):
        raise ValueError('Укажите онлайн-форму за 2025 или 2026 год и отметку о получении')
    with db:
        if received:
            db.execute('INSERT OR IGNORE INTO online_form_receipts(region, period, form_code) VALUES(?, ?, ?)',
                       (region, period, code))
        else:
            db.execute('DELETE FROM online_form_receipts WHERE region=? AND period=? AND form_code=?',
                       (region, period, code))
    return online_status(received)


def genotype_material(file):
    name = PurePosixPath(file['name']).stem.casefold()
    name = re.sub(r'[\W_]+', ' ', name)
    return file['file_format'] == '.idat' or any(label in name for label in ('sample sheet', 'final report', 'опись проб'))


def expected_coverage(files, awaiting_index, received):
    reports = {}
    appendices = {}
    for file in files:
        if file['section'] == 'reports':
            reports.setdefault((file['kind'], file['direction']), []).append(file)
        else:
            appendices.setdefault(file['form_code'], []).append(file)
    for kind, direction in REPORTS:
        key = kind, direction
        if kind == 'Коды районов и хозяйств' and key not in reports:
            district = 'Коды районов', direction
            farm = 'Коды хозяйств', direction
            if district in reports and farm in reports:
                reports[key] = reports.pop(district) + reports.pop(farm)
        reports.setdefault(key, [placeholder(kind, kind, direction, 'reports', 'missing')])
    for code in FILE_FORMS:
        status = 'indexing' if awaiting_index else 'missing'
        appendices.setdefault(code, [placeholder(code, form_kind(code), form_direction(code), 'appendices', status, code)])
    for code in ONLINE_FORMS:
        status = online_status(code in received)
        online = {**placeholder(code, form_kind(code), form_direction(code), 'appendices', status['status'], code), **status}
        appendices.setdefault(code, []).append(online)
    extra_reports = [entries for key, entries in reports.items() if key not in REPORTS]
    extra_appendices = [entries for code, entries in appendices.items() if code not in FILE_FORMS + ONLINE_FORMS]
    groups = [*(reports[key] for key in REPORTS), *extra_reports,
              *(appendices[code] for code in FILE_FORMS + ONLINE_FORMS), *extra_appendices]
    return [file for entries in groups for file in entries]


def placeholder(name, kind, direction, section, status, code=''):
    return {'name': name, 'kind': kind, 'form_code': code, 'direction': direction, 'section': section,
            'status': status, 'status_name': STATUS_NAMES[status]}
