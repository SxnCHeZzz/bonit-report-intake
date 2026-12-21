"""Durable Windows installation and rollback outside the running application."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from . import __version__, web_config
from .settings import process_lock
from .web_registry import RegistryLocation, database_uri, read_location


IN_PROGRESS = frozenset({'queued', 'backup', 'installing', 'verifying', 'rolling_back'})
INSTALLER = 'Bonit-Setup-x64.exe'
EXE = 'Bonit.exe'
EXTRA_SPACE = 64 * 1024**2
SQLITE_SUFFIXES = ('', '-wal', '-shm', '-journal')


def directory(data):
    return data / '.updates'


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def write_json(path, value):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temporary = path.with_name(f'.{path.name}-{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def state(data):
    return read_json(directory(data) / 'state.json')


def phase(data, ident, name, message, progress=None):
    info = {'id': ident, 'phase': name, 'message': message, 'progress': progress}
    write_json(directory(data) / 'state.json', info)
    with suppress(OSError):
        with (directory(data) / 'update.log').open('a', encoding='utf-8') as log:
            log.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {ident} {name} {message}\n')


def job_directory(data, ident):
    if not isinstance(ident, str) or not re.fullmatch(r'[a-f0-9]{32}', ident):
        raise ValueError('Некорректный идентификатор обновления.')
    return directory(data) / ident


def protected_path(path):
    # Python 3.11 lacks Path.is_junction(). Refuse all Windows reparse points,
    # including directory junctions, without following the path.
    if path.is_symlink() or (os.name == 'nt' and path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f'В путях обновления обнаружена ссылка: {path}')
    return path


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def space(path, required):
    if shutil.disk_usage(path).free < required:
        raise OSError('Недостаточно места для обновления и резервной копии.')


def files_below(root, excluded=()):
    protected_path(root)
    for folder, dirs, names in os.walk(root, onerror=_raise):
        current = Path(folder)
        dirs[:] = [name for name in dirs if current / name not in excluded]
        for name in dirs:
            protected_path(current / name)
        for name in names:
            path = current / name
            if path not in excluded:
                yield protected_path(path)


def _raise(error):
    raise error


def copy_checked(source, target):
    original = source.stat()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    if target.stat().st_size != original.st_size or file_hash(source) != file_hash(target):
        raise OSError(f'Резервная копия файла не прошла проверку: {source.name}')
    if source.stat().st_mtime_ns != original.st_mtime_ns:
        raise OSError(f'Файл изменился во время резервного копирования: {source.name}')


def copy_tree(source, target, excluded=()):
    target.mkdir(parents=True, exist_ok=True)
    for path in files_below(source, excluded):
        copy_checked(path, target / path.relative_to(source))


def sqlite_backup(source, target):
    protected_path(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database_uri(source, 'ro'), uri=True)) as live, closing(sqlite3.connect(target)) as backup:
        live.backup(backup)
        if (backup.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete'
                or backup.execute('PRAGMA quick_check').fetchall() != [('ok',)]
                or backup.execute('PRAGMA foreign_key_check').fetchone()):
            raise OSError(f'Не удалось проверить резервную копию базы {source.name}.')


def external_certificates(data, storage):
    result = set()
    for name in (web_config.ACTIVE, web_config.PENDING):
        config = read_json(data / name)
        for key in ('tls_cert', 'tls_key'):
            if config.get(key):
                path = Path(config[key]).absolute()
                if not path.is_relative_to(data) and not path.is_relative_to(storage):
                    result.add(protected_path(path))
    return sorted(result)


def snapshot(data, job, database, storage):
    # The server and all writers are stopped; the application and storage locks
    # are held by the runner until the backup and installation finish.
    if storage == data or data.is_relative_to(storage):
        raise ValueError('Для обновления хранилище должно быть отдельной папкой внутри профиля или вне него.')
    backup = job / 'backup'
    if backup.exists():
        shutil.rmtree(backup)
    backup.mkdir(mode=0o700)
    access = data / 'web-access.sqlite3'
    databases = {database: backup / 'registry.sqlite3', access: backup / 'access.sqlite3'}
    excluded = {directory(data), data / '.app.lock', database.parent / '.bonit-db.lock', storage}
    storage_excluded = {storage / '.bonit-files.lock'}
    for path in databases:
        excluded.update(path.with_name(path.name + suffix) for suffix in SQLITE_SUFFIXES)
    certs = external_certificates(data, storage)
    required = sum(path.stat().st_size for path in files_below(data, excluded))
    required += sum(path.stat().st_size for path in files_below(storage, storage_excluded))
    required += sum(path.stat().st_size for path in (*databases, *certs))
    space(backup, required + EXTRA_SPACE)
    for source, target in databases.items():
        sqlite_backup(source, target)
    copy_tree(data, backup / 'profile', excluded)
    copy_tree(storage, backup / 'documents', storage_excluded)
    for index, path in enumerate(certs):
        copy_checked(path, backup / 'certificates' / str(index) / path.name)
    write_json(backup / 'complete.json', {'certificates': [str(path) for path in certs]})


def restore_sqlite(source, target):
    staged = target.with_name(f'.update-restore-{target.name}')
    copy_checked(source, staged)
    try:
        for suffix in SQLITE_SUFFIXES[1:]:
            target.with_name(target.name + suffix).unlink(missing_ok=True)
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def registry_locations(plan):
    database, storage = (Path(plan[key]) for key in ('database', 'storage'))
    return database, storage


@contextmanager
def stopped_profile(data, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        lock = process_lock(data)
        try:
            lock.__enter__()
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise TimeoutError('Сервер Bonit не завершил работу.')
            time.sleep(0.2)
        else:
            break
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def installed_command(app, *args):
    return [str(app / EXE), *args]


def spawn(command, *, cwd):
    env = os.environ.copy()
    # PyInstaller onedir must resolve the DLLs for the child executable.
    env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    if os.name != 'nt':
        return subprocess.Popen(command, cwd=cwd, env=env)
    import ctypes

    frozen_dlls = getattr(sys, '_MEIPASS', None)
    # Do not let a child inherit the running application's DLL search directory.
    # In particular, the detached runner must load its own _internal directory.
    if frozen_dlls:
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        return subprocess.Popen(command, cwd=cwd, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    finally:
        if frozen_dlls:
            ctypes.windll.kernel32.SetDllDirectoryW(str(frozen_dlls))


def installer_command(job, app):
    return [str(job / INSTALLER), '/SP-', '/VERYSILENT', '/SUPPRESSMSGBOXES',
            '/NORESTART', '/RESTARTEXITCODE=3010', '/NOCLOSEAPPLICATIONS',
            f'/DIR={app}', f'/LOG={job / "installer.log"}']


def prepare_runner(data, job, plan):
    app = Path(plan['app'])
    if any(first.is_relative_to(second) for first, second in (
            (data, app), (app, data), (app, Path(plan['storage'])), (Path(plan['storage']), app),
            (Path(plan['database']), app))):
        raise ValueError('Папка приложения должна быть отделена от профиля и хранилища.')
    required = sum(path.stat().st_size for path in files_below(app))
    space(job, required + EXTRA_SPACE)
    copy_tree(app, job / 'previous')
    write_json(job / 'plan.json', plan)


def validate_installer(job, plan):
    path = protected_path(job / INSTALLER)
    if path.stat().st_size != plan['size'] or file_hash(path) != plan['sha256']:
        raise ValueError('Установщик изменился после проверки SHA-256.')


def install(job, plan):
    validate_installer(job, plan)
    app = Path(plan['app'])
    space(app, sum(path.stat().st_size for path in files_below(job / 'previous')) + EXTRA_SPACE)
    process = spawn(installer_command(job, app), cwd=job)
    try:
        code = process.wait(timeout=900)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=15)
        raise TimeoutError('Установщик не завершил работу за отведённое время.') from None
    if code != 0:
        raise OSError(f'Установщик завершился с кодом {code}.')


def restore(data, job, plan):
    app = Path(plan['app'])
    backup = job / 'backup'
    if not (backup / 'complete.json').is_file():
        raise OSError('Резервная копия не завершена.')
    database, _ = registry_locations(plan)
    # Trial startup does not run operators' requests or background workers.
    # Its only persistent changes are to SQLite and profile metadata.
    restore_sqlite(backup / 'registry.sqlite3', database)
    restore_sqlite(backup / 'access.sqlite3', data / 'web-access.sqlite3')
    for name in (web_config.ACTIVE, web_config.PENDING, web_config.ERROR, 'web-location.json'):
        original = backup / 'profile' / name
        if original.is_file():
            staged = data / f'.update-restore-{name}'
            copy_checked(original, staged)
            os.replace(staged, data / name)
        else:
            (data / name).unlink(missing_ok=True)

    staged_app = app.with_name(f'.bonit-restore-{job.name}')
    failed_app = app.with_name(f'.bonit-failed-{job.name}')
    if staged_app.exists():
        shutil.rmtree(staged_app)
    copy_tree(job / 'previous', staged_app)
    if app.exists():
        if failed_app.exists():
            shutil.rmtree(failed_app)
        app.rename(failed_app)
    try:
        staged_app.rename(app)
    except OSError:
        if not app.exists() and failed_app.exists():
            failed_app.rename(app)
        raise
    with suppress(OSError):
        shutil.rmtree(failed_app)


def wait_trial(process, job, version, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise OSError('Новая версия завершилась до проверки работоспособности.')
        ready = read_json(job / 'ready.json')
        if ready.get('pid') == process.pid and ready.get('version') == version:
            return
        time.sleep(0.2)
    raise TimeoutError('Новая версия не подтвердила запуск.')


def run(data, ident):
    job = job_directory(data, ident)
    try:
        with process_lock(directory(data), filename='.runner.lock'):
            _run(data, job)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        with (job / 'runner-error.log').open('a', encoding='utf-8') as log:
            log.write(f'{type(error).__name__}: {error}\n')
        return False
    return True


def _run(data, job):
    current = state(data)
    if current.get('id') != job.name or current.get('phase') not in IN_PROGRESS:
        return
    plan = read_json(job / 'plan.json')
    app = Path(plan['app'])
    if not app.is_absolute() or Path(sys.executable).resolve().parent != (job / 'previous').resolve():
        raise ValueError('Некорректное место запуска процесса обновления.')
    database, storage = registry_locations(plan)
    should_restore = current['phase'] in {'installing', 'verifying', 'rolling_back'}
    candidate = None
    try:
        if should_restore:
            raise OSError('Прерванное обновление будет отменено.')
        with stopped_profile(data), RegistryLocation.lock_database(database), RegistryLocation.lock_storage(storage):
            if read_location(database) != (plan['identity'], storage):
                raise OSError('Расположение реестра изменилось после подготовки обновления.')
            phase(data, job.name, 'backup', 'Создаётся резервная копия данных.')
            snapshot(data, job, database, storage)
            phase(data, job.name, 'installing', 'Устанавливается новая версия Bonit.')
            should_restore = True
            install(job, plan)
        phase(data, job.name, 'verifying', 'Проверяется запуск новой версии Bonit.')
        (job / 'ready.json').unlink(missing_ok=True)
        candidate = spawn(installed_command(app, '--update-trial', job.name), cwd=app)
        wait_trial(candidate, job, plan['version'])
        phase(data, job.name, 'restarted', f"Bonit обновлён до версии {plan['version']}.", 100)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        if candidate is not None and candidate.poll() is None:
            candidate.terminate()
            candidate.wait(timeout=20)
        if should_restore:
            phase(data, job.name, 'rolling_back', 'Восстанавливается предыдущая версия Bonit.')
            with stopped_profile(data), RegistryLocation.lock_database(database), RegistryLocation.lock_storage(storage):
                restore(data, job, plan)
            phase(data, job.name, 'failed', f'Обновление отменено, восстановлена предыдущая версия. {error}')
        else:
            phase(data, job.name, 'failed', f'Обновление остановлено до установки. {error}')
        spawn(installed_command(app, '--update-restart'), cwd=app)
