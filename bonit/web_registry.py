"""Location and exclusive access for the shared web registry."""

import json
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

from .model import Register
from .publication import publish_exclusive
from .settings import process_lock, saved_storage

FILENAME = 'register.sqlite3'
DEFAULT_DIRECTORY = '.bonit-registry'


def default_database(storage):
    return storage / DEFAULT_DIRECTORY / FILENAME


def absolute(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError('Укажите абсолютный путь к папке на сервере')
    return path.resolve()


def existing_parent(path):
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def require_same_disk(storage, database):
    if (os.name == 'nt' and storage.drive.casefold() != database.drive.casefold()
            or existing_parent(storage).stat().st_dev != existing_parent(database.parent).stat().st_dev):
        raise ValueError('Выберите папку базы на том же диске, где лежат документы')


class RegistryUnavailable(OSError):
    def __init__(self, path):
        super().__init__(f'База реестра недоступна по сохранённому пути.\n\n{path}\n\n'
                         'Откройте папку в Проводнике и убедитесь, что файл базы доступен. '
                         'Если папка находится на сетевом диске, восстановите его подключение.')


def read_location(database):
    if not database.is_file():
        raise RegistryUnavailable(database)
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
            values = dict(db.execute("SELECT key,value FROM metadata WHERE key IN ('uuid','storage')"))
    except sqlite3.OperationalError as error:
        if (error.sqlite_errorcode & 0xff) != sqlite3.SQLITE_CANTOPEN:
            raise
        raise RegistryUnavailable(database) from error
    if not values.get('uuid') or not values.get('storage'):
        raise ValueError('В базе отсутствуют параметры хранилища')
    return values['uuid'], absolute(values['storage'])


def write_location(path, database, identity):
    fd, filename = tempfile.mkstemp(prefix='.web-location-', dir=path.parent)
    scratch = Path(filename)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'database': str(database), 'identity': identity}, stream, ensure_ascii=False)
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
        if self.pin.is_file():
            info = json.loads(self.pin.read_text(encoding='utf-8'))
            self.database = absolute(info['database'])
            self.identity, self.storage = read_location(self.database)
            with ExitStack() as opened, ExitStack() as documents:
                documents.enter_context(self.lock_storage(self.storage))
                opened.enter_context(self.lock_database(self.database))
                checked_identity, checked_storage = read_location(self.database)
                if self.identity != info['identity']:
                    raise ValueError('По сохранённому пути находится другая база реестра')
                if (checked_identity, checked_storage) != (self.identity, self.storage):
                    raise ValueError('Расположение реестра изменилось. Повторите запуск.')
                require_same_disk(self.storage, self.database)
                self.lock = opened.pop_all()
                self.storage_lock = documents.pop_all()
            return

        self.storage = absolute(storage or saved_storage(data))
        self.database = default_database(self.storage)
        legacy = data / FILENAME
        self.database.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with ExitStack() as opened, ExitStack() as documents:
            documents.enter_context(self.lock_storage(self.storage))
            opened.enter_context(self.lock_database(self.database))
            if self.database.exists():
                self.identity, registered_storage = read_location(self.database)
                if registered_storage != self.storage or (legacy.is_file() and read_location(legacy)[0] != self.identity):
                    raise ValueError('В выбранном хранилище уже есть другой реестр')
                with closing(Register(data, self.storage, database=self.database)) as register:
                    register.verify_storage()
            elif legacy.is_file():
                with closing(sqlite3.connect(legacy.as_uri() + '?mode=ro', uri=True)) as source:
                    self.identity = copy_registry(data, self.storage, self.database, schema, source)
            else:
                self.identity = copy_registry(data, self.storage, self.database, schema)
            write_location(self.pin, self.database, self.identity)
            self.lock = opened.pop_all()
            self.storage_lock = documents.pop_all()

    @staticmethod
    def lock_database(database):
        return process_lock(database.parent, filename='.bonit-db.lock', create=False)

    @staticmethod
    def lock_storage(storage):
        return process_lock(storage, filename='.bonit-files.lock', create=False)

    def configure(self, register, profile, storage, directory, folder_key):
        storage = absolute(storage)
        target = absolute(directory) / FILENAME if directory else default_database(storage)
        if target == self.data / FILENAME:
            raise ValueError('Выберите отдельную папку базы на диске документов')
        require_same_disk(storage, target)

        def configure_copy(copy):
            copy.save_profile(profile, storage, folder_key=folder_key)

        with ExitStack() as documents:
            storage_changed = storage != self.storage
            if storage_changed:
                storage.mkdir(parents=True, mode=0o700, exist_ok=True)
                documents.enter_context(self.lock_storage(storage))
            if target == self.database:
                configure_copy(register)
            else:
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                require_same_disk(storage, target)
                with ExitStack() as opened:
                    opened.enter_context(self.lock_database(target))
                    if any(target.with_name(target.name + suffix).exists() for suffix in ('', '-wal', '-shm', '-journal')):
                        raise ValueError('В этой папке уже есть база. Выберите другую папку')
                    copy_registry(self.data, self.storage, target, self.schema, register.db, configure_copy)
                    write_location(self.pin, target, self.identity)
                    previous = self.lock
                    self.lock = opened.pop_all()
                    self.database = target
                    previous.close()
            self.storage = storage
            if storage_changed:
                previous = self.storage_lock
                self.storage_lock = documents.pop_all()
                previous.close()

    def close(self):
        self.lock.close()
        self.storage_lock.close()
