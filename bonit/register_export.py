"""Consistent views and CSV snapshots for the reporting registry."""

import csv
import io
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path

from .model import SOURCE_FOLDERS
from .publication import publish_exclusive

EXPORTS = {
    'emails': ('email_registry', 'Реестр писем.csv', (
        ('email_id', 'ID письма'), ('sender', 'Отправитель'), ('subject', 'Тема письма'),
        ('received', 'Дата и время получения'), ('registered', 'Дата регистрации'), ('region', 'Регион'),
        ('period', 'Отчётный год'), ('status', 'Статус обработки'))),
    'files': ('file_registry', 'Реестр файлов.csv', (
        ('file_id', 'ID файла'), ('email_id', 'ID письма'), ('region', 'Регион'), ('period', 'Отчётный год'),
        ('original_name', 'Оригинальное имя'), ('storage_path', 'Путь от папки документов'),
        ('kind', 'Тип документа'), ('form_code', 'Номер формы'), ('direction', 'Направление'),
        ('file_format', 'Формат'), ('source', 'Источник файла'), ('acceptance_status', 'Статус приёма'),
        ('storage_status', 'Статус хранения'), ('issue', 'Причина ошибки'),
        ('relative_name', 'Исходный относительный путь'), ('link_id', 'ID облачной ссылки'))),
}
STATUS_LABELS = {
    'error': 'Ошибка обработки', 'storage_pending': 'Ожидает записи или раскладки',
    'cloud': 'Ожидает файлы', 'region': 'Уточнить регион или год', 'review': 'На проверке',
    'done': 'Обработано',
}
FILE_STATES = {
    'pending': 'Ожидает обработки', 'stored': 'Сохранён', 'accepted': 'Принят',
    'duplicate': 'Повтор', 'previous': 'Предыдущая редакция', 'hold': 'Удержан',
    'missing': 'Нет локальной копии', 'unavailable': 'Хранилище недоступно', 'conflict': 'Конфликт имён',
}


def csv_value(value):
    value = '' if value is None else str(value)
    if value.lstrip(' \t\r\n\ufeff').startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def export_csv(db, kind, regions=None):
    view, _, fields = EXPORTS[kind]
    from .regions import region_label
    output = io.StringIO(newline='')
    writer = csv.writer(output, delimiter=';')
    writer.writerow([label for _, label in fields])
    sql = f'SELECT {", ".join(key for key, _ in fields)} FROM {view}'
    args = ()
    if regions is not None:
        if not regions:
            return output.getvalue().encode('utf-8-sig')
        args = tuple(sorted(regions))
        sql += ' WHERE region IN (' + ','.join('?' for _ in args) + ')'
    for row in db.execute(sql + ' ORDER BY email_id', args):
        values = []
        for (key, _), value in zip(fields, row):
            if key == 'region':
                value = region_label(value) or 'Без региона'
            elif key == 'status':
                value = STATUS_LABELS.get(value, value)
            elif key == 'source':
                value = SOURCE_FOLDERS.get(value, value)
            elif key.endswith('_status'):
                value = FILE_STATES.get(value, value)
            values.append(csv_value(value))
        writer.writerow(values)
    return output.getvalue().encode('utf-8-sig')


def publish_snapshot(register):
    register.verify_storage()
    destination = register.checked_storage_path('Реестр отчётности')
    backups = register.checked_storage_path('Реестр отчётности/Резервные копии')
    backups.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=register.data) as folder:
        local = Path(folder) / 'register.sqlite3'
        with closing(sqlite3.connect(local)) as snapshot:
            register.db.backup(snapshot)
            if snapshot.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or snapshot.execute(
                'PRAGMA foreign_key_check').fetchone():
                raise OSError('Резервная копия не прошла проверку SQLite')
            exports = {name: export_csv(snapshot, kind) for kind, (_, name, _) in EXPORTS.items()}
        timestamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%fZ')
        target = backups / f'Реестр {timestamp}.sqlite3'
        published = []
        try:
            for name, content in exports.items():
                csv_file = Path(folder) / name
                csv_file.write_bytes(content)
                manifest_file = destination / f'{timestamp} — {name}'
                atomic_output(manifest_file, csv_file)
                published.append(manifest_file)
            atomic_output(target, local)
        except OSError:
            for published_file in published:
                with suppress(OSError):
                    published_file.unlink()
            raise
    return target.name


def atomic_output(target, source):
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.bonit-', delete=False) as temporary:
        path = Path(temporary.name)
        try:
            with source.open('rb') as original:
                shutil.copyfileobj(original, temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            publish_exclusive(path, target)
        finally:
            temporary.close()
            with suppress(OSError):
                path.unlink(missing_ok=True)
