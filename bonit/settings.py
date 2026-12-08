import logging
import os
import shutil
import sqlite3
import sys
from contextlib import contextmanager, closing
from logging.handlers import RotatingFileHandler
from pathlib import Path


DEFAULTS = {'host': 'imap.yandex.ru', 'port': 993, 'login': '', 'folder': 'Бонитировка 2025',
            'descendants': True, 'minutes': 0, 'period': '', 'backup': ''}


def default_data():
    base = os.environ.get('LOCALAPPDATA') if os.name == 'nt' else None
    if base:
        return Path(base) / 'Bonit'
    return Path.home() / ('Library/Application Support/Bonit' if sys.platform == 'darwin' else '.local/share/Bonit')


@contextmanager
def file_diagnostics(logger, path):
    handler = RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=2, encoding='utf-8', delay=True)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()


def saved_storage(data):
    database = data / 'register.sqlite3'
    if database.exists():
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone():
                result = connection.execute("SELECT value FROM metadata WHERE key='storage'").fetchone()
                if result:
                    return Path(result[0])
    return data / 'Документы'


def restore_db(source, destination):
    source = source.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError('Укажите файл проверенной резервной копии')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as check:
        if (check.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or
                check.execute('PRAGMA foreign_key_check').fetchone()):
            raise ValueError('Проверка резервной копии не прошла')
        metadata = dict(check.execute('SELECT key,value FROM metadata'))
        if 'uuid' not in metadata or 'storage' not in metadata:
            raise ValueError('Копия не содержит идентификатор реестра и путь к хранилищу')
    target = destination / 'register.sqlite3'
    if any((destination / ('register.sqlite3' + suffix)).exists() for suffix in ('', '-wal', '-shm')):
        raise ValueError('Выберите отдельный пустой локальный профиль для восстановления')
    with source.open('rb') as current, target.open('xb') as recovered:
        shutil.copyfileobj(current, recovered)
        recovered.flush()
        os.fsync(recovered.fileno())
    return target


def system_keyring():
    try:
        import keyring
        backend = keyring.get_keyring()
        module = type(backend).__module__.lower()
        if module not in {'keyring.backends.macos', 'keyring.backends.windows',
                          'keyring.backends.secretservice', 'keyring.backends.kwallet'}:
            raise RuntimeError('Системное хранилище паролей недоступно')
    except ImportError as exc:
        raise RuntimeError('Для сохранения пароля в системном хранилище установите keyring') from exc
    return backend


def credential(profile, value=None):
    if not profile['login']:
        return None
    backend = system_keyring()
    service = f"Bonit/IMAP/{profile['host']}:{profile['port']}"
    if value is not None:
        backend.set_password(service, profile['login'], value)
    return backend.get_password(service, profile['login'])


@contextmanager
def process_lock(data, *, filename='.app.lock', create=True):
    if create:
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = (data / filename).open('a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            file.seek(0, os.SEEK_END)
            if not file.tell():
                file.write(b'0')
                file.flush()
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        file.close()
        raise RuntimeError('Этот реестр уже открыт в другом процессе') from exc
    try:
        yield
    finally:
        file.close()
