"""Regional document lists for the completeness page."""

import json
import re
from pathlib import PurePosixPath

from .appendices import CAP as WORKBOOK_LIMIT
from . import ocr
from .model import (FIRST_REPORT_YEAR, SOURCE_FOLDERS, UNINDEXED_WORKBOOK,
                    attachment_label, current_report_year, validate_report_year)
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


def periods():
    return [str(year) for year in range(current_report_year(), FIRST_REPORT_YEAR - 1, -1)]


def file_parts(file, sheets):
    """Regional and farm views use the same verified forms of an attachment."""
    if file['form_code']:
        sheets = [(code, title) for code, title in sheets if code == file['form_code']]
    if sheets and file['kind'] in (APPENDICES | {''}):
        return [dict(section='appendices', form_code=code, sheet=title,
                     kind=form_kind(code), direction=form_direction(code)) for code, title in sheets]
    section = 'appendices' if file['kind'] in APPENDICES or genotype_material(file) else 'reports'
    return [dict(section=section, form_code=file['form_code'], kind=file['kind'], direction=file['direction'])]


def region_files(db, region, period):
    validate_report_year(period)
    rows = db.execute(f"""SELECT f.id, f.email_id, f.name, f.form_code, f.kind, f.direction, f.farm,
             f.relative_name, f.file_format, f.source, f.size, f.review, f.state, f.issue, f.evidence,
             e.region_confirmed, e.sender, e.subject, e.received, e.sent, e.registered,
             x.sheets, o.evidence AS scan_info, ({UNINDEXED_WORKBOOK} AND f.size<=?) AS awaiting_index
        FROM emails e JOIN files f ON f.email_id=e.id
        LEFT JOIN file_workbook_forms x ON x.file_id=f.id
        LEFT JOIN file_ocr o ON o.file_id=f.id AND o.sha256=f.sha256 AND o.version=?
        WHERE e.region=? AND e.period=?
          AND f.source<>'original' AND f.archive_state='' AND f.file_format<>'.eml'
          AND f.kind NOT IN ('Служебный файл', 'Сопроводительное письмо')
          AND f.review IN ('accepted', 'pending')
        ORDER BY f.kind, f.direction, f.form_code, f.name, f.id""", (WORKBOOK_LIMIT, ocr.VERSION, region, period))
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
        info = json.loads(file.pop('scan_info') or '{}')
        parts = file_parts(file, sheets)
        if (file['file_format']=='.pdf' and file['kind']=='Комплект приложений'
                and info.get('forms') and not info.get('failed') and not info.get('mixed')):
            parts = [dict(section='appendices', form_code=code, page=n,
                          kind=form_kind(code), direction=form_direction(code)) for n,code in info['forms']]
        for part in parts:
            result.append({**file, **part})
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
    validate_report_year(period)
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
    for index, key in enumerate(REPORTS):
        for item in reports[key]:
            item['slot'] = f'r{index}'
    for code, entries in appendices.items():
        for item in entries:
            if 'online_received' in item or code in FILE_FORMS:
                item['slot'] = code
    extra_reports = [entries for key, entries in reports.items() if key not in REPORTS]
    extra_appendices = [entries for code, entries in appendices.items() if code not in FILE_FORMS + ONLINE_FORMS]
    groups = [*(reports[key] for key in REPORTS), *extra_reports,
              *(appendices[code] for code in FILE_FORMS + ONLINE_FORMS), *extra_appendices]
    return [file for entries in groups for file in entries]


def placeholder(name, kind, direction, section, status, code=''):
    return {'name': name, 'kind': kind, 'form_code': code, 'direction': direction, 'section': section,
            'status': status, 'status_name': STATUS_NAMES[status]}


def matrix(db, operator, period):
    """Send only cell states. File metadata stays behind the regional endpoint."""
    validate_report_year(period)
    if period not in REFERENCE_PERIODS:
        return {'columns': {}, 'rows': [], 'untyped': untyped(db, operator, period)}
    columns = {
        'reports': [{'key': f'r{i}', 'label': kind, 'direction': direction}
                    for i, (kind, direction) in enumerate(REPORTS)],
        'appendices': [{'key': code, 'label': code} for code in FILE_FORMS],
        'online': [{'key': code, 'label': code} for code in ONLINE_FORMS],
    }
    priority = ['accepted', 'online_received', 'pending', 'indexing', 'unavailable', 'missing', 'online_missing']
    rows = []
    for region, name in sorted(REGIONS.items(), key=lambda item: item[1]):
        if not operator.sees(region):
            continue
        cells = {}
        for file in region_files(db, region, period)['files']:
            slot = file.get('slot', 'extra')
            cells.setdefault(slot, []).append(file)
        states = {}
        for slot, files in cells.items():
            status = min((f['status'] for f in files), key=priority.index)
            if slot == 'r2' and all(f['kind'] in ('Коды районов', 'Коды хозяйств') for f in files):
                if len({f['kind'] for f in files if f['status'] == 'accepted'}) < 2:
                    status = 'pending'
            states[slot] = status
        rows.append({'region': region, 'name': name, 'cells': states})
    return {'columns': columns, 'rows': rows, 'labels': STATUS_NAMES, 'untyped': untyped(db, operator, period)}


def untyped(db, operator, period):
    rows = db.execute("""SELECT f.id,f.email_id,f.name,e.region,e.period,e.subject
        FROM files f JOIN emails e ON e.id=f.email_id
        WHERE e.period IN (?, '') AND trim(f.kind)='' AND f.source<>'original'
          AND f.file_format<>'.eml' AND f.archive_state='' AND f.review='pending'
        ORDER BY e.registered DESC,f.name""", (period,))
    return [dict(row) for row in rows if operator.sees(row['region'])]
