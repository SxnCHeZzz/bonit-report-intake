import errno
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
import uuid
import zipfile
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .appendices import CAP as WORKBOOK_LIMIT, EXCEL, EXTENSIONS as CONTENT_EXTENSIONS, classify_content, workbook_appendices
from .archives import ARCHIVES, CHUNK, MAX_DEPTH, MAX_FILE, ArchiveError, Budget, archive_entries, checked_path
from .filenames import display_name
from .layout import (WINDOWS_FORBIDDEN, LayoutConflict, direction_folder, extended_windows_path,
                     path_key, regional_candidates, valid_windows_component, windows_reserved,
                     windows_units, year_folder)
from .message import eml_received, parse_email
from .publication import publish_exclusive
from .register_upgrade import VERSION, form_code, upgrade
from .regions import region_label
from .rules import (CONFLICTING_DIRECTION, CONFLICTING_FORM, KINDS, REQUIRED, classify, normalized,
                    reporting_period, suggested_region)


MAX_EMAIL = 80 * 1024**2
STAGE_LIMIT = 40 * 1024**3
UNINDEXED_WORKBOOK = """x.file_id IS NULL AND f.file_format IN ('.xlsx', '.xlsm', '.xls')
    AND f.state='stored' AND f.form_code='' AND f.kind IN ('', 'Приложение', 'Комплект приложений')
    AND f.review IN ('accepted', 'pending') AND f.source<>'original' AND f.archive_state=''"""
OWNER_INDEX_VERSION = 3
UPLOAD_DEPTH = 20
UPLOAD_PATH_LIMIT = 2048
MARKER = '.bonit-storage'
STAGED_FILE = re.compile(r'[a-f0-9]{32}-.+')
INTEGRITY_ISSUE = 'Нарушена целостность: контрольная сумма файла отличается'
MISSING_FILE = 'Файл отсутствует в хранилище'
ARCHIVE_IO_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EBUSY, errno.EIO, errno.ENOENT, errno.ENOSPC,
                     errno.EROFS, errno.ETIMEDOUT, getattr(errno, 'EDQUOT', errno.ENOSPC)}
ARCHIVE_WINERRORS = {32, 33, 53, 64, 67, 112}
LEGACY_ARCHIVE_IO = re.compile(r'^\[(Errno|WinError) (\d+)\]')
VOLUMES = re.compile(r'(?i)\.(?:7z|zip|rar)\.\d{3}$|\.part\d+\.rar$|\.r\d{2}$')
DANGEROUS = {
    '.exe', '.com', '.bat', '.cmd', '.scr', '.msi', '.ps1', '.js', '.jse', '.vbs',
    '.vbe', '.reg', '.lnk', '.url', '.hta', '.chm', '.dll', '.jar', '.app', '.sh',
}
CORE = {'База Бонмилк', 'Региональный свод', 'Справка о БД', 'Коды районов',
        'Коды хозяйств', 'Коды районов и хозяйств'}
SOURCE_FOLDERS = {'original': 'Письмо', 'attachments': 'Вложения', 'manual': 'Добавленные файлы',
                  'extracted': 'Из архивов'}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def safe_name(name):
    leaf = re.split(r'[/\\]', visible_name(name))[-1].rstrip(' .')
    stem, suffix = os.path.splitext(leaf)
    stem = WINDOWS_FORBIDDEN.sub('_', stem).strip(' .')
    stem = stem.encode('utf-16-le')[:130].decode('utf-16-le', errors='ignore').rstrip(' .') or 'файл'
    suffix = suffix if re.fullmatch(r'\.[A-Za-z0-9]{1,9}', suffix) else ''
    result = stem + suffix.lower()
    return f'_{result}' if windows_reserved(result) else result


def upload_relative_path(value, original):
    parts = value.split('/')
    if (len(parts) > UPLOAD_DEPTH or windows_units(value) > UPLOAD_PATH_LIMIT
            or parts[-1] != original or visible_name(value) != value
            or any(not valid_windows_component(part) for part in parts)):
        raise ValueError('Недопустимый относительный путь загружаемого файла')
    return value


def visible_name(name):
    return ''.join(char for char in name if unicodedata.category(char) not in {'Cc', 'Cf'})


FIRST_REPORT_YEAR = 2000


def current_report_year():
    return datetime.now(timezone(timedelta(hours=3))).year


def validate_report_year(period):
    last = current_report_year()
    if not re.fullmatch(r'[0-9]{4}', period) or not FIRST_REPORT_YEAR <= int(period) <= last:
        raise ValueError(f'Укажите отчётный год от {FIRST_REPORT_YEAR} до {last}')


def attachment_label(name):
    name = visible_name(name)
    match = re.fullmatch(r'cloud attachment(\.[A-Za-z0-9]+)?', name, re.I)
    return 'Облачное вложение' + (match[1] or '') if match else name


def available_name(name, taken):
    stem, suffix = os.path.splitext(name)
    if windows_reserved(name):
        stem = '_' + stem
    result = stem + suffix
    number = 2
    while taken(result):
        result = f'{stem} ({number}){suffix}'
        number += 1
    return result


def effective_format(name, signature):
    leaf = re.split(r'[/\\]', visible_name(name))[-1].rstrip(' .')
    ext = Path(leaf).suffix.casefold()
    known = next((candidate for magic, candidate in (
        (b'PK\x03\x04', '.zip'), (b'PK\x05\x06', '.zip'),
        (b'Rar!\x1a\x07', '.rar'), (b"7z\xbc\xaf\x27\x1c", '.7z'),
        (b'%PDF-', '.pdf'),
    ) if signature.startswith(magic)), '')
    if ext in ARCHIVES and known != ext:
        return ext, 'Расширение архива не соответствует сигнатуре'
    if ext == '.pdf' and known != '.pdf':
        return ext, 'Расширение PDF не соответствует сигнатуре'
    if ext in DANGEROUS or signature.startswith(b'MZ'):
        return ext, 'Исполняемый или активный файл, открытие из реестра запрещено'
    if known in ARCHIVES and ext not in {'.xlsx', '.xlsm', '.docx', '.pptx', '.odt', '.ods'}:
        return known, ''
    return ext, ''


class Register:
    regional_reports = False

    def __init__(self, data, storage, *, database=None, expected_identity=None, regional_storage=False, local_database=False, storage_guard=None):
        self.data = Path(data).resolve()
        self.data.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.stage = self.data / 'ожидающие-и-резервные-копии'
        self.stage.mkdir(mode=0o700, exist_ok=True)
        self.storage = Path(storage).absolute()
        self.regional_storage = regional_storage
        self.storage_guard = storage_guard
        if database is None:
            self.db = sqlite3.connect(self.data / 'register.sqlite3', timeout=10)
            self.db.execute('PRAGMA journal_mode=WAL')
        else:
            self.db = sqlite3.connect(Path(database).as_uri() + '?mode=rw', uri=True, timeout=10)
            try:
                if expected_identity is not None:
                    identity = self.db.execute("SELECT value FROM metadata WHERE key='uuid'").fetchone()
                    if identity is None or identity[0] != expected_identity:
                        raise OSError('По сохранённому пути находится другая база реестра')
                mode = 'wal' if local_database else 'delete'
                current = self.db.execute('PRAGMA journal_mode').fetchone()[0]
                if current != mode and self.db.execute(f'PRAGMA journal_mode={mode}').fetchone()[0] != mode:
                    raise OSError('Диск не поддерживает нужный режим записи реестра')
            except (OSError, sqlite3.Error):
                self.db.close()
                raise
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version > VERSION:
            self.db.close()
            raise ValueError('База создана более новой версией приложения')
        self.db.executescript(Path(__file__).with_name('schema.sql').read_text(encoding='utf-8'))
        if version == 0:
            self.db.execute('BEGIN')
            with self.db:
                self.db.execute('ALTER TABLE emails ADD COLUMN region_confirmed INTEGER NOT NULL DEFAULT 0')
                self.db.execute('PRAGMA user_version=1')
        if version < 2:
            self.db.execute('BEGIN')
            with self.db:
                self.db.execute("ALTER TABLE files ADD COLUMN breed TEXT NOT NULL DEFAULT ''")
                self.db.execute("ALTER TABLE files ADD COLUMN farm_status TEXT NOT NULL DEFAULT ''")
                self.db.execute('PRAGMA user_version=2')
        if version < 3:
            self.db.execute('BEGIN')
            with self.db:
                self.db.execute('ALTER TABLE files ADD COLUMN content_checked INTEGER NOT NULL DEFAULT 0')
                self.db.execute('PRAGMA user_version=3')
        upgrade(self.db, version)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('uuid', ?)", (uuid.uuid4().hex,))
        self.identity = self.db.execute("SELECT value FROM metadata WHERE key='uuid'").fetchone()[0]
        self.storage_error = ''
        self.refresh_stage_size()
        try:
            self.prepare_storage()
        except (ValueError, OSError) as exc:
            self.storage_error = str(exc)

    def close(self):
        self.db.close()

    def refresh_stage_size(self):
        self.stage_size = 0
        with os.scandir(self.stage) as entries:
            for entry in entries:
                with suppress(FileNotFoundError):
                    if entry.is_file(follow_symlinks=False):
                        self.stage_size += entry.stat(follow_symlinks=False).st_size

    def prepare_storage(self):
        marker = self.storage / MARKER
        previous = self.db.execute("SELECT value FROM metadata WHERE key='storage'").fetchone()
        if previous is None:
            self.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not marker.exists():
                with marker.open('x', encoding='ascii') as handle:
                    handle.write(self.identity)
                    handle.flush()
                    os.fsync(handle.fileno())
        self.verify_storage()
        if previous is None or previous[0] != str(self.storage):
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('storage', ?)", (str(self.storage),))

    def verify_storage(self):
        if self.storage_guard is not None:
            self.storage_guard(self.storage)
        marker = self.storage / MARKER
        try:
            if marker.is_symlink() or marker.read_text(encoding='ascii') != self.identity:
                raise ValueError('Это другое хранилище. Проверьте путь')
        except FileNotFoundError as exc:
            raise OSError('Хранилище или его служебная метка недоступны') from exc

    def audit(self, event, ident, payload):
        self.db.execute('INSERT INTO audit(event,object_id,payload) VALUES(?,?,?)',
                        (event, ident, json.dumps(payload, ensure_ascii=False)))

    def file_path(self, row):
        return self.checked_storage_path(row['storage_path'])

    def checked_storage_path(self, relative_path, *, legacy=False):
        parts = relative_path.split('/')
        if not relative_path or any(not part or part in {'.', '..'} or '\\' in part or ':' in part for part in parts):
            raise ValueError('Путь указывает за пределы хранилища')
        if not legacy and not all(valid_windows_component(part) for part in parts):
            raise ValueError('Некорректное имя в пути Windows')
        storage = Path(extended_windows_path(str(self.storage))) if os.name == 'nt' else self.storage
        root = storage.resolve()
        dest = storage.joinpath(*parts)
        if not dest.resolve().is_relative_to(root):
            raise ValueError('Путь указывает за пределы хранилища')
        current = storage
        for part in parts:
            current = current / part
            if current.is_symlink() or getattr(current, 'is_junction', lambda: False)():
                raise ValueError('Путь хранения содержит ссылку или перенаправление')
        return dest

    def letter_name(self, letter):
        date = letter['registered'][:10]
        with self.db:
            found = self.db.execute('SELECT name FROM letter_folders WHERE email_id=?', (letter['id'],)).fetchone()
            if found and valid_windows_component(found['name']):
                return found['name']
            subject = attachment_label(letter['subject']) or 'Без темы'
            base = f"{date} — {safe_name(subject)}"
            name = available_name(base, lambda value: self.db.execute(
                'SELECT 1 FROM letter_folders WHERE name_key=? AND email_id<>?',
                (path_key(value), letter['id'])).fetchone())
            self.db.execute("""INSERT INTO letter_folders VALUES (?,?,?) ON CONFLICT(email_id)
                               DO UPDATE SET name=excluded.name,name_key=excluded.name_key""",
                            (letter['id'], name, path_key(name)))
        return name

    def region_folder(self, region):
        self.verify_storage()
        if not region:
            return 'Без региона'
        pin = self.db.execute('SELECT path FROM region_folders WHERE region=?', (region,)).fetchone()
        candidates = regional_candidates(self.storage, region)
        if pin and pin['path'] in candidates:
            return pin['path']
        if len(candidates) > 1 or pin and candidates:
            raise LayoutConflict(f'Выберите папку региона {region}: {", ".join(candidates)}')
        folder = pin['path'] if pin else candidates[0] if candidates else safe_name(region_label(region))
        self.checked_storage_path(folder).mkdir(exist_ok=True)
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO region_folders VALUES (?,?,?)',
                            (region, folder, path_key(folder)))
        return folder

    def choose_region_folder(self, region, folder):
        self.verify_storage()
        if not re.fullmatch(r'[0-9]{2,3}', region) or folder not in regional_candidates(self.storage, region):
            raise ValueError('Выберите существующую папку с этим кодом региона')
        with self.db:
            self.db.execute('''INSERT INTO region_folders VALUES (?,?,?) ON CONFLICT(region)
                               DO UPDATE SET path=excluded.path,path_key=excluded.path_key''',
                            (region, folder, path_key(folder)))
            self.db.execute('INSERT OR IGNORE INTO layout_queue(email_id) SELECT id FROM emails WHERE region=?',
                            (region,))
            self.audit('Выбрана папка региона', region, {'папка': folder})

    def letter_directory(self, letter, folder, direction):
        base = self.checked_storage_path(folder)
        period = letter['period']
        year = year_folder(base, period) if period else 'Без отчётного года'
        group = direction_folder(base / year, direction)
        return f'{folder}/{year}/{group}/{self.letter_name(letter)}'

    def occupied_paths(self, directory, source):
        prefix = f'{directory}/{SOURCE_FOLDERS[source]}'
        occupied = {path_key(row['storage_path']) for row in self.db.execute(
            'SELECT storage_path FROM files WHERE substr(storage_path,1,?)=?', (len(prefix)+1, prefix+'/'))}
        with suppress(OSError, ValueError):
            folder = self.checked_storage_path(prefix)
            occupied.update(path_key(f'{prefix}/{item.name}') for item in folder.iterdir())
        return occupied

    @staticmethod
    def regional_file_path(directory, source, name, occupied):
        folder = f'{directory}/{SOURCE_FOLDERS[source]}'
        filename = 'Исходное письмо.eml' if source == 'original' else safe_name(attachment_label(name))
        leaf = available_name(filename, lambda value: path_key(f'{folder}/{value}') in occupied)
        return f'{folder}/{leaf}'

    def file(self, ident):
        row = self.db.execute('SELECT * FROM files WHERE id=?', (ident,)).fetchone()
        if not row:
            raise ValueError('Файл в реестре не найден')
        return row

    def stage_stream(self, stream, name, budget=None, *, stage_id=None):
        is_original = stage_id is not None
        stage_id = stage_id or uuid.uuid4().hex
        current = self.stage / f'{stage_id}-{safe_name(name)}'
        total, hasher, signature = 0, hashlib.sha256(), b''
        total_written = 0
        try:
            with current.open('xb') as handle:
                while True:
                    block = stream.read(CHUNK)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_FILE:
                        raise ArchiveError('Достигнут лимит размера файла')
                    if self.stage_size + len(block) > STAGE_LIMIT:
                        raise OSError(errno.ENOSPC, 'Достигнут лимит локального резерва')
                    if budget:
                        budget.consume(len(block))
                    if not signature:
                        signature = block[:16]
                    handle.write(block)
                    self.stage_size += len(block)
                    total_written += len(block)
                    hasher.update(block)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            with suppress(OSError):
                current.unlink(missing_ok=True)
            self.stage_size -= total_written
            raise
        extension, issue = effective_format(name, signature)
        if not is_original and extension in ARCHIVES and current.suffix != extension:
            alias = current.with_name(current.name + extension)
            current.rename(alias)
            current = alias
        return stage_id, current.name, hasher.hexdigest(), total, extension, issue

    def upsert_file(self, email_id, origin, source, name, relative_name, stream,
                    parent=None, link=None, budget=None, expected_hash=None, prepared=None):
        existing = self.db.execute('SELECT id FROM files WHERE email_id=? AND origin=?',
                                   (email_id, origin)).fetchone()
        if existing:
            if budget:
                budget.consume(self.file(existing['id'])['size'])
            self.publish(existing['id'])
            self.classify_file_contents(self.file(existing['id']))
            return existing['id']
        ident, staged, sha, size, extension, issue = prepared or self.stage_stream(stream, name, budget)
        if expected_hash is not None and sha != expected_hash:
            raise OSError('Исходный файл изменился во время приёма. Повторите добавление')
        kind, direction, farm, qualifier, evidence = classify(name, relative_name)
        if source == 'extracted' and name.casefold() == 'bonmilk.ini':
            kind, evidence = 'Служебный файл', 'Служебные настройки Бонмилк'
        breed = qualifier if kind in {'КРС-8', 'КРС-9'} else ''
        farm_status = ''
        if kind in {'КРС-8', 'КРС-9'}:
            label = re.sub(r'\([^)]*\)', '', Path(name).stem).strip(' _-')
            status = re.search(r'(?:^|[_ -])(ПР|ПЗ)$', label, re.I)
            farm_status = status[1].upper() if status else ''
        if source == 'original':
            kind, direction, farm, qualifier, evidence = '', '', '', '', 'Оригинал письма'
        letter = self.db.execute('SELECT id, registered, region, period, subject FROM emails WHERE id=?',
                                 (email_id,)).fetchone()
        if self.regional_storage:
            try:
                directory = self.letter_directory(letter, self.region_folder(letter['region']), direction)
            except (OSError, ValueError) as error:
                directory = f"Без региона/{self.letter_name(letter)}"
                with self.db:
                    self.queue_layout(email_id, str(error))
            occupied = self.occupied_paths(directory, source)
            path = self.regional_file_path(directory, source, name, occupied)
        else:
            date = letter['registered'][:7].replace('-', '/')
            path = f'{date}/{email_id}/{source}/{ident[:16]}-{safe_name(name)}'
        with self.db:
            self.db.execute(
                """INSERT INTO files(id,email_id,parent_id,link_id,origin,source,name,relative_name,
                stage_path,storage_path,file_format,sha256,size,kind,direction,farm,qualifier,evidence,
                state,issue,archive_state,breed,farm_status,form_code) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ident, email_id, parent, link, origin, source, name, relative_name, staged, path,
                 extension, sha, size, kind, direction, farm, qualifier, evidence,
                 'hold' if issue else 'pending', issue,
                 'pending' if (extension in ARCHIVES or VOLUMES.search(name)) and not issue else '', breed, farm_status, form_code(kind, qualifier)),
            )
        self.publish(ident)
        self.classify_file_contents(self.file(ident))
        return ident

    def classify_file_contents(self, row):
        if (row['content_checked'] or row['source'] == 'original' or row['archive_state']
                or row['state'] == 'hold' or row['review'] != 'pending'
                or row['evidence'] == 'Решение оператора' or row['file_format'] not in CONTENT_EXTENSIONS):
            return False
        path = self.stage / row['stage_path']
        if not path.is_file() or path.is_symlink():
            try:
                self.verify_storage()
                path = self.file_path(row)
                if not path.is_file():
                    return False
            except (OSError, ValueError):
                return False
        owner = {}
        result = classify_content(path, row['name'], row['relative_name'], row['file_format'], owner=owner)
        with self.db:
            self.store_owner(row['id'], owner)
            if row['file_format'] in EXCEL:
                self.store_workbook_forms(row['id'], result.sheets if result else ())
            if result:
                if self.regional_storage and result.direction != row['direction']:
                    self.queue_layout(row['email_id'])
                keep_farm = result.kind in {'КРС-8', 'КРС-9'} and row['kind'] == result.kind
                self.db.execute('''UPDATE files SET kind=?,qualifier=?,direction=?,evidence=?,farm=?,breed=?,
                    farm_status=?,form_code=?,content_checked=1 WHERE id=?''', (result.kind,
                    row['qualifier'] if keep_farm else result.qualifier, result.direction,
                    result.evidence, row['farm'] if keep_farm else '', row['breed'] if keep_farm else '',
                    row['farm_status'] if keep_farm else '', form_code(result.kind, result.qualifier), row['id']))
            else:
                self.db.execute('UPDATE files SET content_checked=1 WHERE id=?', (row['id'],))
        return bool(result)

    def store_workbook_forms(self, file_id, sheets):
        self.db.execute('INSERT OR REPLACE INTO file_workbook_forms(file_id,sheets) VALUES (?,?)',
                        (file_id, json.dumps(sheets, ensure_ascii=False)))

    def store_owner(self, file_id, owner):
        hints = dict(owner, version=OWNER_INDEX_VERSION)
        self.db.execute('INSERT OR REPLACE INTO file_farm_hints VALUES(?,?)',
                        (file_id, json.dumps(hints, ensure_ascii=False)))

    def index_existing_owner(self):
        """Refresh one old attachment per maintenance pass without reclassifying it."""
        row = self.db.execute("""SELECT f.*, x.file_id AS indexed FROM files f
            LEFT JOIN file_farm_hints h ON h.file_id=f.id
            LEFT JOIN file_workbook_forms x ON x.file_id=f.id
            WHERE f.state='stored' AND f.source<>'original' AND f.archive_state=''
              AND f.review IN ('accepted','pending') AND f.size<=?
              AND f.file_format IN ('.xlsx','.xlsm','.xls','.csv','.pdf')
              AND coalesce(json_extract(h.evidence,'$.version'),0) <
                  CASE WHEN f.file_format IN ('.xlsx','.xlsm','.xls') THEN ? ELSE 2 END
            ORDER BY f.rowid LIMIT 1""", (WORKBOOK_LIMIT, OWNER_INDEX_VERSION)).fetchone()
        if row is None:
            return
        self.verify_storage()
        owner = {'incomplete': True}
        result = None
        with suppress(OSError, ValueError):
            path = self.file_path(row)
            if (path.is_file() and not path.is_symlink() and path.stat().st_size == row['size']
                    and digest(path) == row['sha256']):
                hints = {}
                result = classify_content(path, row['name'], row['relative_name'], row['file_format'], owner=hints)
                owner = hints
        with self.db:
            self.store_owner(row['id'], owner)
            if row['indexed'] is None and result and result.sheets:
                self.store_workbook_forms(row['id'], result.sheets)

    def index_existing_workbook(self):
        row = self.db.execute(f"""SELECT f.* FROM files f
            LEFT JOIN file_workbook_forms x ON x.file_id=f.id
            WHERE {UNINDEXED_WORKBOOK} AND f.size<=? ORDER BY f.rowid LIMIT 1""", (WORKBOOK_LIMIT,)).fetchone()
        if row is None:
            return self.index_existing_owner()
        self.verify_storage()
        sheets = ()
        with suppress(OSError, ValueError):
            path = self.file_path(row)
            if path.is_file() and not path.is_symlink() and path.stat().st_size == row['size'] and digest(path) == row['sha256']:
                sheets = workbook_appendices(path, row['file_format'])
        with self.db:
            self.store_workbook_forms(row['id'], sheets)

    def publish(self, ident, allow_conflict=False):
        row = self.file(ident)
        if row['state'] == 'hold' or row['state'] == 'conflict' and not allow_conflict:
            return
        if self.regional_storage and not all(valid_windows_component(part) for part in row['storage_path'].split('/')):
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO layout_queue(email_id) VALUES (?)', (row['email_id'],))
            self.apply_queued_layout(row['email_id'])
            row = self.file(ident)
            if not all(valid_windows_component(part) for part in row['storage_path'].split('/')):
                error = self.db.execute('SELECT issue FROM layout_queue WHERE email_id=?', (row['email_id'],)).fetchone()
                self.set_state(ident, 'pending', error['issue'] if error else 'Не удалось исправить путь Windows')
                return
        try:
            self.verify_storage()
            final = self.file_path(row)
            if final.exists():
                if not final.is_file() or final.stat().st_size != row['size'] or digest(final) != row['sha256']:
                    if allow_conflict and row['issue'] == INTEGRITY_ISSUE:
                        stage = self.stage / row['stage_path']
                        if stage.is_file() and not stage.is_symlink() and digest(stage) == row['sha256']:
                            self.copy_to_storage(stage, final, row, replace=True)
                            self.set_state(ident, 'stored', '')
                        return
                    self.set_state(ident, 'conflict', 'На конечном пути другое содержимое')
                    return
            else:
                stage = self.stage / row['stage_path']
                if not stage.is_file() or stage.is_symlink() or digest(stage) != row['sha256']:
                    self.set_state(ident, 'missing', 'Нет проверенной локальной копии')
                    return
                try:
                    self.copy_to_storage(stage, final, row)
                except FileExistsError:
                    if not final.is_file() or digest(final) != row['sha256']:
                        self.set_state(ident, 'conflict', 'На конечном пути другое содержимое')
                        return
            self.set_state(ident, 'stored', '')
        except (OSError, ValueError) as exc:
            if row['issue'] == INTEGRITY_ISSUE:
                self.set_state(ident, 'conflict', INTEGRITY_ISSUE)
            else:
                self.set_state(ident, 'unavailable' if row['state'] == 'stored' else 'pending', str(exc))

    @staticmethod
    def copy_to_storage(source, final, row, *, replace=False):
        final.parent.mkdir(parents=True, exist_ok=True)
        prefix = f".part-{row['id']}-"
        # All publishers hold the import or register lock for this file.
        for stale in final.parent.glob(prefix + '*'):
            if re.fullmatch(r'[a-f0-9]{32}', stale.name.removeprefix(prefix)) and not stale.is_symlink() and stale.is_file():
                stale.unlink(missing_ok=True)
        scratch = final.with_name(prefix + uuid.uuid4().hex)
        try:
            with source.open('rb') as reader, scratch.open('xb') as writer:
                shutil.copyfileobj(reader, writer, CHUNK)
                writer.flush()
                os.fsync(writer.fileno())
            if digest(scratch) != row['sha256']:
                raise ValueError('Контрольная сумма сетевой копии отличается')
            if replace:
                os.replace(scratch, final)
            else:
                publish_exclusive(scratch, final)
        finally:
            with suppress(OSError):
                scratch.unlink(missing_ok=True)

    def cleanup_retired_storage(self, email_id=None):
        sql = 'SELECT r.path, f.* FROM retired_storage_paths r JOIN files f ON f.id=r.file_id'
        rows = (self.db.execute(sql) if email_id is None else
                self.db.execute(sql + ' WHERE f.email_id=?', (email_id,))).fetchall()
        if not rows:
            return
        self.verify_storage()
        for row in rows:
            try:
                old = self.checked_storage_path(row['path'], legacy=True)
                if row['path'] != row['storage_path'] and old.exists() and digest(old) == row['sha256']:
                    current = self.file_path(row)
                    if not current.is_file() or digest(current) != row['sha256']:
                        continue
                    if not old.samefile(current):
                        old.unlink()
                with self.db:
                    self.db.execute('DELETE FROM retired_storage_paths WHERE path=?', (row['path'],))
            except (OSError, ValueError):
                continue

    def prepare_regional_move(self, letter, files, region):
        folder = self.region_folder(region)
        occupied = {}
        changes = []
        for row in files:
            directory = self.letter_directory(letter, folder, row['direction'])
            prefix = f"{directory}/{SOURCE_FOLDERS[row['source']]}/"
            if (row['storage_path'].startswith(prefix)
                    and all(valid_windows_component(part) for part in row['storage_path'].split('/'))):
                continue
            if prefix not in occupied:
                occupied[prefix] = self.occupied_paths(directory, row['source'])
            reserved = occupied[prefix]
            for old in self.db.execute('SELECT path FROM retired_storage_paths WHERE file_id=?', (row['id'],)):
                if old['path'].startswith(prefix):
                    path = self.checked_storage_path(old['path'])
                    if path.is_file() and digest(path) == row['sha256']:
                        reserved.discard(path_key(old['path']))
            path = self.regional_file_path(directory, row['source'], row['name'], reserved)
            reserved.add(path_key(path))
            changes.append((row, path))
        if not changes:
            return changes
        self.verify_storage()
        # Until the database switches paths, the old location remains authoritative.
        with self.db:
            self.db.executemany('INSERT OR IGNORE INTO retired_storage_paths VALUES (?,?)',
                                ((path, row['id']) for row, path in changes))
        try:
            for row, path in changes:
                destination = self.checked_storage_path(path)
                if destination.exists():
                    if not destination.is_file() or digest(destination) != row['sha256']:
                        raise ValueError(f"В папке региона уже есть другой файл «{row['name']}».")
                    continue
                old_path = row['storage_path']
                legacy = not all(valid_windows_component(part) for part in old_path.split('/'))
                source = self.checked_storage_path(old_path, legacy=True)
                stage = self.stage / row['stage_path']
                if legacy:
                    aliases = [self.checked_storage_path('/'.join(part.rstrip(' .') for part in old_path.split('/')),
                                                         legacy=True)]
                    if row['state'] != 'hold':
                        candidates = [stage, source, *aliases]
                        verified = next((candidate for candidate in candidates if candidate.is_file()
                                         and not candidate.is_symlink() and digest(candidate) == row['sha256']), None)
                        if verified is None:
                            raise ValueError(f"Не удалось исправить путь «{row['name']}»: нет копии с исходной контрольной суммой")
                        self.copy_to_storage(verified, destination, row)
                elif source.is_file():
                    self.copy_to_storage(source, destination, row)
                elif row['state'] == 'stored':
                    raise ValueError(f"Не найден сохранённый файл «{row['name']}».")

        except (OSError, ValueError):
            with suppress(OSError, ValueError):
                self.cleanup_retired_storage(letter['id'])
            raise
        return changes

    def set_state(self, ident, state, issue):
        with self.db:
            self.db.execute("""UPDATE files SET state=?, issue=?, publish_attempt=strftime('%Y-%m-%dT%H:%M:%f','now')
                               WHERE id=?""", (state, issue, ident))
            if state == 'stored':
                self.db.execute("""UPDATE links SET status='added' WHERE status='pending' AND id=
                    (SELECT link_id FROM files WHERE id=?)""", (ident,))

    def record_download_problem(self, row, state, issue):
        current = self.file(row['id'])
        if (current['state'] != 'stored'
                or (current['storage_path'], current['sha256']) != (row['storage_path'], row['sha256'])):
            return
        with self.db:
            self.db.execute('UPDATE files SET state=?,issue=? WHERE id=?', (state, issue, row['id']))
            self.audit('Ошибка при проверке файла', row['id'], {'состояние': state})

    def store_regional_paths(self, moves):
        for file, path in moves:
            self.db.execute('UPDATE files SET storage_path=? WHERE id=?', (path, file['id']))
            self.db.execute('DELETE FROM retired_storage_paths WHERE path=?', (path,))
            self.db.execute('INSERT OR IGNORE INTO retired_storage_paths VALUES (?,?)',
                            (file['storage_path'], file['id']))

    def queue_layout(self, ident, issue=''):
        self.db.execute('''INSERT INTO layout_queue(email_id,issue) VALUES (?,?) ON CONFLICT(email_id)
                           DO UPDATE SET issue=excluded.issue''', (ident, issue))

    def apply_queued_layout(self, ident):
        if not self.db.execute('SELECT 1 FROM layout_queue WHERE email_id=?', (ident,)).fetchone():
            return
        mail, files, _ = self.detail(ident, classify=False)
        try:
            moves = self.prepare_regional_move(mail, files, mail['region'])
        except (OSError, ValueError) as error:
            with self.db:
                self.queue_layout(ident, str(error))
                self.db.execute("""UPDATE layout_queue SET attempted=strftime('%Y-%m-%dT%H:%M:%f','now')
                                   WHERE email_id=?""", (ident,))
            return
        with self.db:
            self.store_regional_paths(moves)
            self.db.execute('DELETE FROM layout_queue WHERE email_id=?', (ident,))
        with suppress(OSError, ValueError):
            self.cleanup_retired_storage(ident)

    def queue_original(self, raw, origin, raw_hash, region, received, period):
        queued = self.db.execute('SELECT * FROM import_queue WHERE origin=?', (origin,)).fetchone()
        if queued and queued['sha256'] != raw_hash:
            raise ValueError('Ожидающий источник уже зарегистрирован с другим содержимым')
        if queued:
            path = self.stage / queued['stage_path']
            if path.is_file() and not path.is_symlink() and digest(path) == raw_hash:
                return path
            path.unlink(missing_ok=True)
            self.refresh_stage_size()
            stage_id = path.name.split('-', 1)[0]
        else:
            stage_id = uuid.uuid4().hex
            path = self.stage / f'{stage_id}-original.eml'
            with self.db:
                self.db.execute("""INSERT INTO import_queue(origin,sha256,stage_path,region,received,period)
                    VALUES (?,?,?,?,?,?)""", (origin, raw_hash, path.name, region, received, period))
        self.stage_stream(io.BytesIO(raw), 'original.eml', stage_id=stage_id)
        if os.name != 'nt':
            directory = os.open(self.stage, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return path

    def recover_imports(self):
        for row in self.db.execute('SELECT * FROM import_queue WHERE retry_at <= ? ORDER BY retry_at LIMIT 20',
                                   (int(time.time()),)).fetchall():
            try:
                path = self.stage / row['stage_path']
                try:
                    raw = self.read_original(path, row['sha256'])
                except (OSError, ValueError) as error:
                    if (isinstance(error, ValueError) and path.is_file() and not path.is_symlink()
                            and not self.db.execute('SELECT 1 FROM files WHERE stage_path=?', (path.name,)).fetchone()):
                        path.unlink()
                        self.refresh_stage_size()
                    original = self.db.execute("""SELECT f.* FROM files f
                        JOIN email_sources s ON s.email_id=f.email_id
                        WHERE s.origin=? AND f.source='original'""", (row['origin'],)).fetchone()
                    if original is None:
                        raise
                    self.verify_storage()
                    raw = self.read_original(self.file_path(original), row['sha256'])
                self.ingest(raw, row['origin'], row['region'], row['received'], row['period'])
            except (OSError, ValueError):
                with self.db:
                    self.db.execute('UPDATE import_queue SET retry_at=?,issue=? WHERE origin=?',
                        (int(time.time()) + 60, 'Не удалось прочитать или обработать сохранённый оригинал',
                         row['origin']))
        # Profiles from earlier versions can still have an incomplete letter and a registered original.
        for row in self.db.execute("""SELECT f.*, e.origin AS email_origin, e.raw_hash, e.received, e.period
              FROM files f JOIN emails e ON e.id=f.email_id
              WHERE e.parsed=0 AND f.source='original'
                AND NOT EXISTS (SELECT 1 FROM import_queue q WHERE q.origin=e.origin) LIMIT 20""").fetchall():
            with suppress(OSError, ValueError):
                path = self.stage / row['stage_path']
                try:
                    raw = self.read_original(path, row['raw_hash'])
                except (OSError, ValueError):
                    self.verify_storage()
                    raw = self.read_original(self.file_path(row), row['raw_hash'])
                self.ingest(raw, row['email_origin'], received=row['received'], period=row['period'])

    @staticmethod
    def read_original(path, expected_hash):
        if path.is_symlink():
            raise ValueError('Недопустимый путь к локальному оригиналу')
        with path.open('rb') as handle:
            raw = handle.read(MAX_EMAIL + 1)
        if len(raw) > MAX_EMAIL or hashlib.sha256(raw).hexdigest() != expected_hash:
            raise ValueError('Контрольная сумма сохранённого оригинала отличается')
        return raw

    def import_issue(self, letter):
        if letter['parsed']:
            return ''
        queued = self.db.execute("""SELECT q.issue FROM import_queue q
            JOIN email_sources s ON s.origin=q.origin WHERE s.email_id=?""", (letter['id'],)).fetchall()
        if queued:
            return next((row[0] for row in queued if row[0]), '')
        return 'Импорт прерван. Если оригинал не восстановится, повторите получение письма или импорт EML.'

    def ingest(self, raw, origin, region='', received='', period='', *, progress=None, deduplicate=False):
        report = progress or (lambda _: None)
        if len(raw) > MAX_EMAIL:
            raise ValueError('Письмо превышает установленный лимит')
        raw_hash = hashlib.sha256(raw).hexdigest()
        existing = self.db.execute('''SELECT e.* FROM email_sources s JOIN emails e ON e.id=s.email_id
                                     WHERE s.origin=?''', (origin,)).fetchone()
        if existing is None:
            existing = self.db.execute('SELECT * FROM emails WHERE origin=?', (origin,)).fetchone()
        channel = origin.partition(':')[0]
        if existing is None and deduplicate:
            existing = self.db.execute('SELECT * FROM emails WHERE raw_hash=? ORDER BY parsed DESC,rowid LIMIT 1',
                                       (raw_hash,)).fetchone()
        elif existing is None and channel in {'imap', 'eml'}:
            other = 'eml:%' if channel == 'imap' else 'imap:%'
            matches = self.db.execute('SELECT * FROM emails WHERE raw_hash=? LIMIT 2', (raw_hash,)).fetchall()
            if len(matches) == 1 and self.db.execute(
                'SELECT 1 FROM email_sources WHERE email_id=? AND origin LIKE ?', (matches[0]['id'], other)
            ).fetchone():
                existing = matches[0]
        if existing and existing['raw_hash'] != raw_hash:
            raise ValueError('Источник уже зарегистрирован с другим содержимым')
        ident = existing['id'] if existing else uuid.uuid4().hex
        queued_path = None
        if not existing or not existing['parsed']:
            queued_path = self.queue_original(raw, origin, raw_hash, region, received, period)
        parsed = None
        with self.db:
            if not existing:
                parsed = parse_email(raw)
                found, evidence = suggested_region(parsed['subject'], [f[1] for f in parsed['files']] +
                    [item['name'] for item in parsed['links']], parsed['sender'], parsed['body'])
                self.db.execute("""INSERT INTO emails(id,origin,raw_hash,subject,sender,sent,
                    received,message_id,body,region,period,region_evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ident, origin, raw_hash, parsed['subject'], parsed['sender'], parsed['sent'], received,
                     parsed['message_id'], parsed['body'], region or found,
                     reporting_period(parsed['subject'], parsed['body'], period), evidence))
                self.audit('Письмо зарегистрировано', ident, {'источник': origin.split(':')[0]})
            self.db.execute('''INSERT INTO email_sources(origin,email_id,received) VALUES(?,?,?)
                ON CONFLICT(origin) DO UPDATE SET received=excluded.received WHERE email_sources.received='' ''',
                            (origin, ident, received))
            if received and existing and not existing['received']:
                self.db.execute('UPDATE emails SET received=? WHERE id=?', (received, ident))
        if existing and existing['parsed']:
            with self.db:
                self.db.execute('DELETE FROM import_queue WHERE origin=?', (origin,))
            return ident
        if parsed is None:
            parsed = parse_email(raw)
        with self.db:
            self.db.executemany('INSERT OR IGNORE INTO links(email_id,url,domain,name,size) VALUES(?,?,?,?,?)',
                [(ident, l['url'], l['domain'], l['name'], l['size']) for l in parsed['links']])
        report('Сохранение исходного письма')
        extension, issue = effective_format('original.eml', raw[:16])
        prepared = (queued_path.name.split('-', 1)[0], queued_path.name, raw_hash, len(raw), extension, issue)
        self.upsert_file(ident, 'eml', 'original', 'original.eml', 'original.eml', None, prepared=prepared)
        budget = Budget()
        for section, name, content in parsed['files']:
            report('Сохранение и классификация вложений')
            item = self.upsert_file(ident, f'mime:{section}', 'attachments', name, name, io.BytesIO(content))
            if self.file(item)['archive_state'] == 'pending':
                report('Распаковка и классификация архива')
            self.expand(item, budget)
        report('Раскладка файлов и запись реестра')
        self.update_region_evidence(ident)
        if self.regional_storage:
            self.apply_queued_layout(ident)
        with self.db:
            self.db.execute('UPDATE emails SET parsed=1 WHERE id=?', (ident,))
            self.db.execute('DELETE FROM import_queue WHERE origin=?', (origin,))
        return ident

    def import_eml(self, path, period=''):
        with Path(path).open('rb') as stream:
            raw = stream.read(MAX_EMAIL + 1)
        return self.ingest(raw, 'eml:' + hashlib.sha256(raw).hexdigest(), received=eml_received(raw), period=period)

    def add_manual(self, email_id, path, link=None, *, name=None, relative_name=None):
        path = Path(path)
        if link is not None and not self.db.execute(
            'SELECT 1 FROM links WHERE id=? AND email_id=?', (link, email_id)
        ).fetchone():
            raise ValueError('Ссылка принадлежит другому письму')
        if not path.is_file() or path.is_symlink():
            raise ValueError('Выберите обычный локальный файл')
        if path.stat().st_size > MAX_FILE:
            raise ValueError('Файл превышает установленный лимит')
        with path.open('rb') as stream:
            hasher = hashlib.file_digest(stream, 'sha256').hexdigest()
            stream.seek(0)
            name = path.name if name is None else name
            relative_name = name if relative_name is None else upload_relative_path(relative_name, name)
            origin = f'manual:{link or 0}:{hasher}:{relative_name}'
            ident = self.upsert_file(email_id, origin, 'manual', name, relative_name, stream,
                                     link=link, expected_hash=hasher)
        self.expand(ident, Budget())
        self.update_region_evidence(email_id)
        if self.regional_storage:
            self.apply_queued_layout(email_id)
        return ident

    def update_region_evidence(self, ident):
        mail, files, links = self.detail(ident)
        region, evidence = suggested_region(mail['subject'],
            [display_name(f['relative_name']) for f in files] + [link['name'] for link in links],
            mail['sender'], mail['body'])
        resolved = mail['region']
        if not mail['region_confirmed']:
            codes = set(filter(None, evidence.split(', ')))
            if ',' in mail['region_evidence']:
                codes.update(mail['region_evidence'].split(', '))
            if resolved and codes:
                codes.add(resolved)
            if len(codes) > 1:
                resolved = ''
                evidence = ', '.join(sorted(codes))
            elif not resolved:
                resolved = region
        with self.db:
            self.db.execute("""UPDATE emails SET region_evidence=?,region=? WHERE id=?
                AND (region_evidence<>? OR region<>?)""", (evidence, resolved, ident, evidence, resolved))
            if self.regional_storage and resolved != mail['region']:
                self.queue_layout(ident)
        if self.regional_storage and resolved != mail['region']:
            self.apply_queued_layout(ident)

    def refresh_regions(self):
        if self.db.execute("SELECT 1 FROM metadata WHERE key='region_rules_v2'").fetchone():
            return
        for row in self.db.execute("SELECT id FROM emails WHERE region_confirmed=0").fetchall():
            self.update_region_evidence(row['id'])
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('region_rules_v2', '1')")

    def storage_problem(self):
        try:
            self.verify_storage()
        except (OSError, ValueError) as exc:
            return str(exc)
        return ''

    def last_mail_check(self, value=None):
        if value is not None:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('last_mail_check', ?)", (value,))
            return value
        row = self.db.execute("SELECT value FROM metadata WHERE key='last_mail_check'").fetchone()
        return row[0] if row else ''

    def defer_archive(self, ident):
        previous = self.db.execute('SELECT failures FROM archive_retries WHERE file_id=?', (ident,)).fetchone()
        failures = min((previous[0] if previous else 0) + 1, 6)
        retry_at = int(time.time()) + min(15 * 2 ** (failures - 1), 300)
        with self.db:
            self.db.execute("""INSERT INTO archive_retries VALUES (?,?,?)
                ON CONFLICT(file_id) DO UPDATE SET retry_at=excluded.retry_at, failures=excluded.failures""",
                (ident, retry_at, failures))
            self.db.execute("""UPDATE files SET archive_state='pending', archive_issue=? WHERE id=?""",
                ('Распаковка приостановлена: нет доступа к файлу или свободного места. Повторим автоматически.', ident))
        return False

    def archive_depth(self, item):
        depth = 1
        while item['parent_id']:
            item = self.file(item['parent_id'])
            depth += 1
        return depth

    def recover_archives(self, limit):
        self.requeue_legacy_archive_errors()
        rows = self.db.execute("""SELECT f.* FROM files f
              LEFT JOIN archive_retries r ON r.file_id=f.id
              WHERE f.archive_state='pending' AND (r.retry_at IS NULL OR r.retry_at<=?)
                AND NOT EXISTS (SELECT 1 FROM files parent WHERE parent.id=f.parent_id
                                AND parent.archive_state='pending')
              ORDER BY COALESCE(r.retry_at,0), f.rowid LIMIT ?""", (int(time.time()), limit)).fetchall()
        for row in rows:
            if self.expand(row['id'], Budget(), self.archive_depth(row), replay=True):
                self.update_region_evidence(row['email_id'])

    def requeue_legacy_archive_errors(self):
        if self.db.execute("SELECT 1 FROM metadata WHERE key='archive_io_queue_v1'").fetchone():
            return
        previous = self.db.execute("""SELECT id,parent_id,archive_issue FROM files WHERE archive_state='issues'""").fetchall()
        with self.db:
            for row in previous:
                failure = LEGACY_ARCHIVE_IO.match(row['archive_issue'])
                if not failure:
                    continue
                codes = ARCHIVE_WINERRORS if failure[1] == 'WinError' else ARCHIVE_IO_ERRNOS
                if int(failure[2]) not in codes:
                    continue
                self.db.execute("""WITH RECURSIVE archive(id,parent_id) AS (
                    SELECT id,parent_id FROM files WHERE id=?
                    UNION ALL SELECT f.id,f.parent_id FROM files f JOIN archive a ON f.id=a.parent_id
                ) UPDATE files SET archive_state='pending',archive_issue=''
                  WHERE id IN (SELECT id FROM archive) AND archive_state<>''""", (row['id'],))
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('archive_io_queue_v1','1')")

    def expand(self, ident, budget, depth=1, *, replay=False):
        parent = self.file(ident)
        if (parent['archive_state'] in {'', 'issues'} or parent['state'] == 'hold'
                or parent['archive_state'] == 'done' and not replay):
            return True
        issues = []
        if VOLUMES.search(parent['name']):
            issues.append('Многотомный архив. Требуется полный набор томов и ручное добавление извлечённых файлов')
        elif depth > MAX_DEPTH:
            issues.append('Превышена глубина вложенных архивов')
        else:
            stage = self.stage / parent['stage_path']
            using_archive_copy = not stage.is_file()
            if using_archive_copy:
                try:
                    self.verify_storage()
                except (OSError, ValueError):
                    return False
            try:
                if using_archive_copy:
                    stage = self.file_path(parent)
                if not stage.is_file() or stage.is_symlink() or digest(stage) != parent['sha256']:
                    raise ArchiveError('Проверенная копия архива недоступна или изменена')
                with archive_entries(stage, issues.append, file_format=parent['file_format']) as entries:
                    for index, name, stream, size in entries:
                        budget.entry()
                        try:
                            entry = checked_path(name)
                        except ArchiveError as exc:
                            issues.append(str(exc))
                            continue
                        if stream is None:
                            continue
                        if size > min(MAX_FILE, budget.remaining):
                            issues.append('Запись превышает лимит распаковки')
                            continue
                        item = self.upsert_file(parent['email_id'], f'archive:{ident}:{index}', 'extracted',
                            entry.rsplit('/', 1)[-1], f"{parent['relative_name']}/{entry}",
                            stream, parent=ident, budget=budget)
                        if not self.expand(item, budget, depth + 1, replay=replay):
                            return self.defer_archive(ident)
            except OSError as exc:
                if exc.errno is None or exc.errno in ARCHIVE_IO_ERRNOS or getattr(exc, 'winerror', None) in ARCHIVE_WINERRORS:
                    return self.defer_archive(ident)
                issues.append(str(exc))
            except (ValueError, zipfile.BadZipFile, RuntimeError) as exc:
                issues.append(str(exc))
        with self.db:
            self.db.execute('UPDATE files SET archive_state=?, archive_issue=? WHERE id=?',
                ('issues' if issues else 'done', '; '.join(dict.fromkeys(issues))[:500], ident))
            self.db.execute('DELETE FROM archive_retries WHERE file_id=?', (ident,))
        return True

    def recover(self, verify_all=True):
        self.prepare_storage()
        query = "SELECT * FROM files WHERE state NOT IN ('hold','conflict')"
        if not verify_all:
            query += " AND state <> 'stored'"
        for row in self.db.execute(query).fetchall():
            self.publish(row['id'])
        self.recover_imports()
        self.recover_archives(-1)
        self.prune_orphan_stage()

    def recover_web(self):
        # Archive parsing can continue from local stage while publication is suspended.
        self.recover_imports()
        self.recover_archives(40)
        self.prune_orphan_stage()
        from .register_export import cleanup_pending_snapshots
        cleanup_pending_snapshots(self)
        self.cleanup_retired_storage()
        for row in self.db.execute('SELECT email_id FROM layout_queue ORDER BY attempted,rowid LIMIT 20').fetchall():
            self.apply_queued_layout(row['email_id'])
        for row in self.db.execute("""SELECT id FROM files WHERE state IN ('pending','unavailable','missing')
              ORDER BY publish_attempt,rowid LIMIT 40""").fetchall():
            self.publish(row['id'])
        self.prune_verified_stage()
        self.index_existing_workbook()

    def prune_orphan_stage(self):
        candidates = [path for path in self.stage.iterdir()
                      if STAGED_FILE.fullmatch(path.name) and not path.is_symlink() and path.is_file()]
        if not candidates:
            return
        registered = {row[0] for row in self.db.execute('SELECT stage_path FROM files UNION ALL SELECT stage_path FROM import_queue')}
        for path in candidates:
            aliases = (path.name, *(path.name + extension for extension in sorted(ARCHIVES)))
            if registered.intersection(aliases):
                continue
            with suppress(FileNotFoundError):
                size = path.stat().st_size
                path.unlink()
                self.stage_size = max(0, self.stage_size - size)

    def prune_verified_stage(self):
        # Restrict work to existing files. Do not remove archive-error or recovery input.
        present = {path.name: path for path in self.stage.iterdir() if path.is_file() and not path.is_symlink()}
        if not present:
            return
        rows = self.db.execute("""SELECT f.* FROM files f JOIN emails e ON e.id=f.email_id
            WHERE e.parsed=1 AND f.state='stored' AND f.archive_state IN ('','done')
             AND NOT EXISTS (SELECT 1 FROM layout_queue WHERE email_id=e.id)""")
        for row in rows:
            staged = present.get(row['stage_path'])
            if staged is None:
                continue
            with suppress(OSError, ValueError):
                published = self.file_path(row)
                if not published.is_file() or digest(published) != row['sha256']:
                    continue
                size = staged.stat().st_size
                original = present.get(staged.stem)
                is_alias = original and original.is_file() and original.samefile(staged)
                staged.unlink()
                self.stage_size = max(0, self.stage_size - size)
                if row['archive_state'] == 'done' and is_alias:
                    if not self.db.execute('SELECT 1 FROM files WHERE stage_path=?', (original.name,)).fetchone():
                        original.unlink()
                        self.stage_size = max(0, self.stage_size - size)

    def retry_file(self, ident):
        item = self.file(ident)
        self.publish(ident, allow_conflict=True)
        if item['archive_state'] == 'issues':
            with self.db:
                self.db.execute("UPDATE files SET archive_state='pending', archive_issue='' WHERE id=?", (ident,))
        self.expand(ident, Budget(), self.archive_depth(item), replay=True)
        self.classify_file_contents(self.file(ident))
        self.update_region_evidence(item['email_id'])

    def update_email(self, ident, region, period, *, web=False):
        if region and not re.fullmatch(r'\d{2,3}', region):
            raise ValueError('Введите двух- или трёхзначный код региона')
        if period:
            validate_report_year(period)
        row, _, _ = self.detail(ident, classify=False)
        changed = (row['region'], row['period']) != (region, period)
        with self.db:
            self.db.execute('UPDATE emails SET region=?,period=?,region_confirmed=1,revision=revision+1 WHERE id=?',
                            (region, period, ident))
            if changed:
                self.db.execute("""UPDATE files SET review='pending', report_key=NULL
                                 WHERE email_id=? AND review IN ('accepted','duplicate')""", (ident,))
            if web:
                self.db.execute('UPDATE web_letters SET completed=0 WHERE email_id=?', (ident,))
            if self.regional_storage:
                self.queue_layout(ident)
            self.audit('Подтверждён регион и период письма', ident,
                       {'было': [row['region'], row['period']], 'стало': [region, period]})
        if self.regional_storage:
            self.apply_queued_layout(ident)

    def edit(self, ident, kind, direction, farm, qualifier, *, breed=None, farm_status=None, web=False):
        file = self.file(ident)
        if file['archive_state'] or file['source'] == 'original' or file['file_format'] == '.eml':
            raise ValueError('Выберите отдельный отчётный файл')
        if kind not in KINDS or direction not in {'', 'молочный', 'мясной', 'прочее'}:
            raise ValueError('Укажите тип документа и допустимое направление')
        before = [file[k] for k in ('kind', 'direction', 'farm', 'qualifier', 'breed', 'farm_status')]
        after = [kind, direction, farm, qualifier, file['breed'] if breed is None else breed,
                 file['farm_status'] if farm_status is None else farm_status]
        if before == after:
            return
        with self.db:
            self.db.execute("""UPDATE files SET kind=?,direction=?,farm=?,qualifier=?,breed=?,farm_status=?,
              evidence='Решение оператора',review='pending',report_key=NULL,form_code=? WHERE id=?""",
                            (*after, form_code(kind, qualifier), ident))
            if self.regional_storage and direction != file['direction']:
                self.queue_layout(file['email_id'])
            if web:
                self.db.execute('UPDATE web_letters SET completed=0 WHERE email_id=?', (file['email_id'],))
            self.audit('Исправлена классификация', ident, {'было': before, 'стало': after})
        if self.regional_storage:
            self.apply_queued_layout(file['email_id'])

    @classmethod
    def review_problem(cls, row, mail):
        if not mail:
            return 'Укажите регион и отчётный год письма, чтобы принять документ.'
        codes = set(filter(None, mail['region_evidence'].split(', ')))
        if not mail['region_confirmed'] and codes - {mail['region']}:
            return 'Есть расхождение кодов. Подтвердите регион в карточке письма.'
        if not mail['region'] or not mail['period']:
            return 'Укажите регион и отчётный год письма, чтобы принять документ.'
        return cls.classification_problem(row)

    @classmethod
    def classification_problem(cls, row):
        if not row['kind']:
            return 'Укажите тип документа, чтобы принять его к учёту.'
        if not row['direction'] and (row['kind'] in CORE or CONFLICTING_DIRECTION in row['evidence']):
            return 'Укажите направление отчёта.'
        if CONFLICTING_FORM in row['evidence'] and not row['form_code']:
            return 'Уточните номер отчётной формы.'
        if cls.regional_reports:
            return ''
        keyed_farm = row['kind'] in {'КРС-8', 'КРС-9', 'Зоотехнический отчёт', 'Карточка хозяйства'} or row['kind'].startswith('Селэкс')
        if keyed_farm and not row['farm']:
            return 'Укажите хозяйство.'
        if row['kind'] == 'Приложение' and not row['qualifier']:
            return 'Укажите номер или другой идентификатор приложения.'
        return ''

    def file_key(self, row, mail=None):
        if mail is None:
            mail = self.db.execute('SELECT * FROM emails WHERE id=?', (row['email_id'],)).fetchone()
        if problem := self.review_problem(row, mail):
            raise ValueError(problem)
        if self.regional_reports:
            return json.dumps([mail['region'], mail['period'], row['direction'], row['kind'], row['form_code'], row['sha256']],
                              ensure_ascii=False)
        unique = row['id'] if row['kind'] in {'Сопроводительное письмо', 'Дополнительный материал', 'Пояснение',
                                             'Комплект приложений', 'Информация'} else ''
        qualifier, breed = normalized(row['qualifier']), normalized(row['breed'])
        # Keep existing keys for legacy rows whose sole qualifier was the breed.
        discriminator = qualifier if not breed or breed == qualifier else (
            breed if not qualifier else [qualifier, breed])
        return json.dumps([mail['region'], mail['period'], row['direction'], row['kind'],
                          normalized(row['farm']), discriminator, unique], ensure_ascii=False)

    def accept(self, ident, replace=False, *, expected_current=None):
        self.publish(ident)
        row = self.file(ident)
        if self.classify_file_contents(row):
            row = self.file(ident)
        if row['state'] != 'stored' or row['source'] == 'original' or row['archive_state'] or row['file_format'] == '.eml':
            raise ValueError('Принять можно только сохранённый отчётный файл')
        with self.db:
            self.record_acceptance(row, self.file_key(row), replace, expected_current=expected_current)

    def verify_saved_file(self, row):
        path = self.file_path(row)
        if not path.is_file() or path.stat().st_size != row['size'] or digest(path) != row['sha256']:
            raise ValueError(f"Файл «{row['name']}» отсутствует или изменился. Проверьте хранилище.")

    def record_acceptance(self, row, key, replace=False, *, expected_current=None):
        # The caller validates the file and owns the transaction.
        ident = row['id']
        current = self.db.execute("SELECT * FROM files WHERE report_key=? AND review='accepted'", (key,)).fetchone()
        if self.regional_reports and current is None:
            # Recognize accepted files saved before the regional workflow used content-based keys.
            current = self.db.execute("""SELECT f.* FROM files f
                JOIN emails e ON e.id=f.email_id JOIN emails incoming ON incoming.id=?
                WHERE f.review='accepted' AND f.sha256=? AND f.kind=? AND f.direction=? AND f.form_code=?
                  AND e.region=incoming.region AND e.period=incoming.period
                ORDER BY f.rowid LIMIT 1""", (row['email_id'], row['sha256'], row['kind'], row['direction'], row['form_code'])).fetchone()
        if expected_current and (not current or current['id'] != expected_current):
            raise ValueError('Действующая редакция изменилась. Проверьте её перед заменой.')
        if current and current['id'] == ident:
            return
        if current and current['sha256'] == row['sha256']:
            self.db.execute("UPDATE files SET review='duplicate', report_key=? WHERE id=?", (key, ident))
            self.audit('Подтверждён повтор', ident, {'исходный файл': current['id']})
            return
        if current and not replace:
            raise ValueError('Есть действующая редакция. Проверьте оба файла и подтвердите замену')
        if current:
            self.db.execute("UPDATE files SET review='previous' WHERE id=?", (current['id'],))
        self.db.execute("UPDATE files SET review='accepted', report_key=? WHERE id=?", (key, ident))
        self.audit('Принята редакция', ident, {'предыдущая': current['id'] if current else None})

    def batch_accept(self, email_id, identifiers):
        candidates, results = {}, {}
        for ident in dict.fromkeys(identifiers):
            row = self.file(ident)
            if (row['email_id'] != email_id or row['source'] == 'original' or row['archive_state']
                    or row['file_format'] == '.eml' or row['state'] != 'stored' or row['review'] != 'pending'):
                results[ident] = 'Документ нельзя принять в составе группы'
                continue
            try:
                key = self.file_key(row)
            except ValueError as exc:
                results[ident] = str(exc)
                continue
            candidates.setdefault(key, []).append(row)
        for group in candidates.values():
            if len({row['sha256'] for row in group}) > 1:
                for row in group:
                    results[row['id']] = 'В группе несколько редакций одного документа'
                continue
            for row in group:
                try:
                    self.accept(row['id'])
                    results[row['id']] = ''
                except (ValueError, OSError) as exc:
                    results[row['id']] = str(exc)
        return results

    def batch_edit(self, email_id, identifiers, kind='', direction=''):
        results = {}
        for ident in dict.fromkeys(identifiers):
            row = self.file(ident)
            if (row['email_id'] != email_id or row['source'] == 'original' or row['archive_state']
                    or row['file_format'] == '.eml' or row['state'] != 'stored' or row['review'] != 'pending'):
                results[ident] = 'Можно уточнять только сохранённые документы на проверке'
                continue
            try:
                self.edit(ident, kind or row['kind'], direction or row['direction'], row['farm'], row['qualifier'])
                results[ident] = ''
            except ValueError as exc:
                results[ident] = str(exc)
        return results

    def current_for(self, ident):
        return self.db.execute("SELECT * FROM files WHERE report_key=? AND review='accepted' AND id<>?",
                               (self.file_key(self.file(ident)), ident)).fetchone()

    def ignore_link(self, ident, reason):
        if not reason.strip():
            raise ValueError('Укажите причину')
        with self.db:
            self.db.execute("UPDATE links SET status='ignored' WHERE id=? AND status='pending'", (ident,))
            self.audit('Ссылка закрыта оператором', str(ident), {'причина': reason})

    def detail(self, ident, *, classify=True):
        mail = self.db.execute('SELECT * FROM emails WHERE id=?', (ident,)).fetchone()
        files = self.db.execute('SELECT * FROM files WHERE email_id=? ORDER BY rowid', (ident,)).fetchall()
        if classify:
            files = [self.file(row['id']) if self.classify_file_contents(row) else row for row in files]
        return mail, files, self.db.execute('SELECT * FROM links WHERE email_id=? ORDER BY id', (ident,)).fetchall()

    def history(self, ident):
        return self.db.execute("""SELECT * FROM audit WHERE object_id=? OR
            object_id IN (SELECT id FROM files WHERE email_id=?) OR
            object_id IN (SELECT CAST(id AS TEXT) FROM links WHERE email_id=?)
            ORDER BY id DESC LIMIT 100""", (ident, ident, ident)).fetchall()

    def known_origins(self, prefix):
        return {row['origin'] for row in self.db.execute(
            """SELECT s.origin FROM email_sources s JOIN emails e ON e.id=s.email_id
               WHERE s.origin>=? AND s.origin<? AND e.parsed=1""", (prefix, prefix + '\U0010ffff'))}

    def inbox(self):
        web = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='email_registry'").fetchone()
        status = '(SELECT status FROM email_registry WHERE email_id=e.id)' if web else 'NULL'
        return self.db.execute(f"""SELECT e.*, {status} AS registry_status,
             (SELECT count(*) FROM files f WHERE f.email_id=e.id AND f.source<>'original' AND f.archive_state='' AND f.file_format<>'.eml') AS count_files,
             (SELECT count(*) FROM files f WHERE f.email_id=e.id AND (f.state<>'stored' OR f.archive_state='issues')) AS errors,
             (SELECT count(*) FROM links l WHERE l.email_id=e.id AND l.status='pending') AS pending_links,
             (SELECT count(*) FROM links l WHERE l.email_id=e.id) AS count_links,
             (SELECT count(*) FROM files f WHERE f.email_id=e.id AND f.archive_state<>'') AS count_archives,
             (SELECT count(*) FROM files f WHERE f.email_id=e.id AND f.source<>'original' AND
                 f.archive_state='' AND f.file_format<>'.eml' AND f.state='stored' AND f.review='pending') AS pending_review
             FROM emails e ORDER BY registered DESC, rowid DESC""").fetchall()

    def coverage(self, region, period):
        rows = self.db.execute("""SELECT f.* FROM files f JOIN emails e ON e.id=f.email_id
            WHERE e.region=? AND e.period=? AND f.source<>'original'""", (region, period)).fetchall()
        storage_available = True
        try:
            self.verify_storage()
        except (OSError, ValueError):
            storage_available = False
        accepted = [r for r in rows if storage_available and r['review'] == 'accepted' and r['state'] == 'stored']
        available = {(r['direction'], r['kind']) for r in accepted}
        known = {(d, k): ((d, k) in available if storage_available else None)
                 for d, kinds in REQUIRED.items() for k in kinds}
        count = sum(r['kind'] in {'КРС-8', 'КРС-9'} and r['state'] == 'stored' for r in rows)
        return accepted, known, count

    def duplicates(self, row):
        return self.db.execute("SELECT count(*) FROM files WHERE size=? AND sha256=? AND id<>?",
                               (row['size'], row['sha256'], row['id'])).fetchone()[0]

    def backup(self, directory=None):
        directory = Path(directory) if directory else self.data / 'Резервные копии'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / (datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '.sqlite3')
        with target.open('xb'):
            pass
        with closing(sqlite3.connect(target)) as backup:
            self.db.backup(backup)
            if backup.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or backup.execute('PRAGMA foreign_key_check').fetchone():
                raise OSError('Проверка резервной копии не прошла')
        return target

    def profile(self, *, defaults=None):
        from .settings import DEFAULTS
        row = self.db.execute("SELECT value FROM metadata WHERE key='profile'").fetchone()
        return {**DEFAULTS, **(defaults or {}), **(json.loads(row[0]) if row else {})}

    def save_profile(self, values, storage, *, folder_key=''):
        from .settings import DEFAULTS
        configuration = {key: values[key] for key in DEFAULTS}
        if folder_key:
            configuration['folder_key'] = folder_key
        if values.get('mail_saved'):
            configuration['mail_saved'] = True
        storage = Path(storage).expanduser().absolute()
        old_storage = self.storage
        if storage != old_storage:
            try:
                self.storage = storage
                occupied = self.db.execute('SELECT 1 FROM files LIMIT 1').fetchone()
                if not occupied:
                    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
                    marker = storage / MARKER
                    if not marker.exists():
                        with marker.open('x', encoding='ascii') as handle:
                            handle.write(self.identity)
                self.verify_storage()
            except (OSError, ValueError):
                self.storage = old_storage
                raise
        else:
            try:
                self.prepare_storage()
            except (OSError, ValueError) as exc:
                self.storage_error = str(exc)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('storage', ?)", (str(self.storage),))
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('profile', ?)", (json.dumps(configuration),))
            self.audit('Сохранены настройки', 'settings', {'хранилище': str(self.storage)})
        if storage != old_storage:
            self.storage_error = ''

    def backup_today(self):
        profile = self.profile()
        last = self.db.execute("SELECT value FROM metadata WHERE key='last_backup'").fetchone()
        today = datetime.now().date().isoformat()
        if last and last[0] == today:
            return
        target = self.backup(profile['backup'] or None)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('last_backup', ?)", (today,))
            self.audit('Создана копия базы', 'backup', {'имя': target.name})
        return target
