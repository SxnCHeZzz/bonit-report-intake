"""Location and exclusive access for the shared web registry."""

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import ExitStack, closing
from pathlib import Path

from .model import MARKER, Register
from .publication import publish_exclusive
from .settings import process_lock

FILENAME = 'register.sqlite3'
DEFAULT_DIRECTORY = '.bonit-registry'


def default_database(data):
    return data / DEFAULT_DIRECTORY / FILENAME


def absolute(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError('Укажите абсолютный путь к папке на сервере')
    return Path(os.path.abspath(path))


def require_local_database(database):
    if os.name == 'nt':
        import ctypes
        if database.drive.startswith('\\\\') or ctypes.windll.kernel32.GetDriveTypeW(str(database.anchor)) == 4:
            raise ValueError('Выберите локальный диск сервера для рабочей базы SQLite')


def database_uri(path, mode):
    # SQLite accepts a UNC path in the path component, without a URI authority.
    uri = path.as_uri()
    if os.name == 'nt' and path.drive.startswith('\\\\'):
        uri = 'file:////' + uri.removeprefix('file://')
    return uri + '?mode=' + mode


class RegistryUnavailable(OSError):
    def __init__(self, path):
        super().__init__(f'База реестра недоступна по сохранённому пути.\n\n{path}\n\n'
                         'Откройте папку в Проводнике и убедитесь, что файл базы доступен. '
                         'Если папка находится на сетевом диске, восстановите его подключение.')


def read_location(database):
    if not database.is_file():
        raise RegistryUnavailable(database)
    try:
        with closing(sqlite3.connect(database_uri(database, 'ro'), uri=True, timeout=10)) as db:
            values = dict(db.execute("SELECT key,value FROM metadata WHERE key IN ('uuid','storage')"))
    except sqlite3.OperationalError as error:
        if (error.sqlite_errorcode & 0xff) != sqlite3.SQLITE_CANTOPEN:
            raise
        raise RegistryUnavailable(database) from error
    if not values.get('uuid') or not values.get('storage'):
        raise ValueError('В базе отсутствуют параметры хранилища')
    return values['uuid'], absolute(values['storage'])


def write_location(path, database, identity, *, local=False):
    fd, filename = tempfile.mkstemp(prefix='.web-location-', dir=path.parent)
    scratch = Path(filename)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'database': str(database), 'identity': identity, 'local': local}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, path)
    finally:
        scratch.unlink(missing_ok=True)


def copy_registry(data, storage, target, schema, source=None, configure=None):
    fd, filename = tempfile.mkstemp(prefix='.registry-', suffix='.sqlite3', dir=target.parent)
    os.close(fd)
    scratch = Path(filename)
    try:
        if source is not None:
            with closing(sqlite3.connect(scratch)) as db:
                source.backup(db)
        with closing(Register(data, storage, database=scratch)) as register:
            register.db.executescript(schema)
            if configure is not None:
                configure(register)
            register.verify_storage()
            if (register.db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok'
                    or register.db.execute('PRAGMA foreign_key_check').fetchone()):
                raise OSError('Сверка копии базы завершилась ошибкой')
            identity = register.identity
        publish_exclusive(scratch, target)
        return identity
    finally:
        scratch.unlink(missing_ok=True)


class RegistryLocation:
    def __init__(self, data, storage, schema):
        self.data = data
        self.schema = schema
        self.pin = data / 'web-location.json'
        self.lock = ExitStack()
        self.storage_lock = ExitStack()
        self.storage_guard_lock = threading.RLock()
        self.locked_storage = None
        if self.pin.is_file():
            info = json.loads(self.pin.read_text(encoding='utf-8'))
            self.database = absolute(info['database'])
            self.local = info.get('local', False)
            if self.local:
                require_local_database(self.database)
            self.identity, self.storage = read_location(self.database)
            with ExitStack() as opened:
                opened.enter_context(self.lock_database(self.database))
                if (self.identity, self.storage) != read_location(self.database) or self.identity != info['identity']:
                    raise ValueError('Расположение или идентификатор реестра изменились')
                if not self.local:
                    raise ValueError('Прежний реестр требует явного переноса на локальный диск. См. инструкцию обновления.')
                self.initialize()
                self.lock = opened.pop_all()
            return

        self.local = True
        self.storage = absolute(storage or data / 'Документы')
        self.database = default_database(data)
        require_local_database(self.database)
        self.database.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.storage.mkdir(parents=True, exist_ok=True)
        with ExitStack() as opened:
            opened.enter_context(self.lock_database(self.database))
            if self.database.exists():
                self.identity, self.storage = read_location(self.database)
            else:
                legacy = data / FILENAME
                if legacy.exists() or (self.storage / DEFAULT_DIRECTORY / FILENAME).exists():
                    raise ValueError('Найдена прежняя база. Выполните явный перенос по инструкции обновления.')
                with self.lock_storage(self.storage):
                    self.identity = copy_registry(data, self.storage, self.database, schema)
            self.initialize()
            write_location(self.pin, self.database, self.identity, local=True)
            self.lock = opened.pop_all()

    def initialize(self):
        with closing(Register(self.data, self.storage, database=self.database,
                              expected_identity=self.identity, local_database=self.local,
                              storage_guard=self.guard_storage)) as register:
            register.db.executescript(self.schema)

    @staticmethod
    def lock_database(database):
        return process_lock(database.parent, filename='.bonit-db.lock', create=False)

    @staticmethod
    def lock_storage(storage):
        return process_lock(storage, filename='.bonit-files.lock', create=False)

    def guard_storage(self, storage):
        with self.storage_guard_lock:
            if storage != self.storage:
                raise OSError('Папка документов изменилась во время операции')
            try:
                marker = storage / MARKER
                if marker.is_symlink() or marker.read_text(encoding='ascii') != self.identity:
                    raise ValueError('Это другое хранилище. Проверьте путь')
                if self.locked_storage != storage:
                    try:
                        self.storage_lock.enter_context(self.lock_storage(storage))
                    except RuntimeError as error:
                        raise OSError('Хранилище уже используется другим сервером') from error
                    self.locked_storage = storage
            except (OSError, ValueError):
                self.storage_lock.close()
                self.locked_storage = None
                raise

    def configure(self, register, profile, storage, directory, folder_key):
        storage = absolute(storage)
        target = absolute(directory) / FILENAME if directory else default_database(self.data)
        require_local_database(target)
        if target == self.data / FILENAME:
            raise ValueError('Выберите отдельную папку для рабочей базы')
        storage_changed = storage != self.storage
        if storage_changed:
            storage.mkdir(parents=True, exist_ok=True)
        with ExitStack() as documents, ExitStack() as opened:
            if storage_changed:
                documents.enter_context(self.lock_storage(storage))
            # The proposed share is guarded independently until the new configuration is committed.
            guard = register.storage_guard
            register.storage_guard = None
            try:
                if target == self.database:
                    register.save_profile(profile, storage, folder_key=folder_key)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    opened.enter_context(self.lock_database(target))
                    if any(target.with_name(target.name + suffix).exists() for suffix in ('', '-wal', '-shm', '-journal')):
                        raise ValueError('В этой папке уже есть база. Выберите другую папку')
                    backup_dir = self.data / 'резервные-копии-переноса'
                    backup_dir.mkdir(mode=0o700, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=backup_dir, suffix='.sqlite3', delete=False) as handle:
                        backup_path = Path(handle.name)
                    try:
                        with closing(sqlite3.connect(backup_path)) as backup:
                            register.db.backup(backup)
                            if backup.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or backup.execute(
                                    'PRAGMA foreign_key_check').fetchone():
                                raise OSError('Резервная копия базы не прошла проверку')
                    except BaseException:
                        backup_path.unlink(missing_ok=True)
                        raise
                    copy_registry(self.data, self.storage, target, self.schema, register.db,
                                  lambda copy: copy.save_profile(profile, storage, folder_key=folder_key))
                    write_location(self.pin, target, self.identity, local=True)
                    self.lock.close()
                    self.lock = opened.pop_all()
                    self.database = target
            finally:
                register.storage_guard = guard
            self.storage = storage
            if storage_changed:
                self.storage_lock.close()
                self.storage_lock = documents.pop_all()
                self.locked_storage = storage

    def close(self):
        self.lock.close()
        self.storage_lock.close()


def migrate_registry(data, target, schema):
    """Prepare a local copy explicitly, leaving the old database and documents in place."""
    data = absolute(data)
    pin = data / 'web-location.json'
    target = absolute(target)
    require_local_database(target)
    with process_lock(data):
        info = json.loads(pin.read_text(encoding='utf-8'))
        source = absolute(info['database'])
        identity, storage = read_location(source)
        if identity != info['identity']:
            raise ValueError('Идентификатор реестра не совпадает с профилем')
        target.parent.mkdir(parents=True, exist_ok=True)
        with RegistryLocation.lock_storage(storage), RegistryLocation.lock_database(source):
            if target == source or any(target.with_name(target.name + suffix).exists()
                                       for suffix in ('', '-wal', '-shm', '-journal')):
                raise ValueError('Для рабочей базы выберите новый путь')
            saved = pin.with_name('web-location.before-local.json')
            if saved.exists():
                if json.loads(saved.read_text(encoding='utf-8')) != info:
                    raise ValueError('Сохранённый профиль прежней базы относится к другому переносу')
            else:
                write_location(saved, source, identity, local=info.get('local', False))
            with closing(sqlite3.connect(database_uri(source, 'ro'), uri=True, timeout=10)) as db:
                if copy_registry(data, storage, target, schema, db) != identity:
                    raise ValueError('Копия получила другой идентификатор реестра')
            write_location(pin, target, identity, local=True)
    return target
