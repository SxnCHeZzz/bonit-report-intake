"""Read-only directory chooser on the server that publishes documents."""

import heapq
import os
import string
import sys
from pathlib import Path
from threading import Lock


_dialog_lock = Lock()


def choose_windows_folder(value, *, certificate=False):
    import tkinter as tk
    from tkinter import filedialog

    if not _dialog_lock.acquire(blocking=False):
        raise ValueError('Окно выбора папки уже открыто в Windows')
    try:
        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes('-topmost', True)
            path = Path(value).expanduser() if value else None
            options = {'initialdir': str(path)} if path and path.is_absolute() and path.is_dir() else {}
            if certificate:
                return filedialog.askopenfilename(parent=root, title='Выберите PEM-файл',
                                                  filetypes=[('PEM', '*.pem *.crt *.cer *.key'), ('Все файлы', '*.*')],
                                                  **options)
            return filedialog.askdirectory(parent=root, title='Выберите папку хранилища',
                                           mustexist=True, **options)
        finally:
            root.destroy()
    except tk.TclError as exc:
        raise ValueError('Windows не открыла окно выбора папки') from exc
    finally:
        _dialog_lock.release()


def server_roots(storage):
    if sys.platform == 'win32':
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        locations = [(f'{letter}:', Path(f'{letter}:\\')) for bit, letter in enumerate(string.ascii_uppercase)
                     if mask & (1 << bit)]
    else:
        locations = [('Корень сервера', Path('/'))]
        for path in (Path('/Volumes'), Path('/mnt'), Path('/media')):
            if path.is_dir():
                locations.append(('Подключённые диски' if path.name == 'Volumes' else str(path), path))
    locations.insert(0, ('Текущее хранилище', storage))
    return [{'name': name, 'path': str(path)} for name, path in locations]


def folder_options(value, storage):
    path = Path(value).expanduser() if value else storage
    if not path.is_absolute():
        raise ValueError('Введите абсолютный путь к папке на сервере')
    path = Path(os.path.normpath(path))
    parent = str(path.parent) if path != path.parent else None
    result = {'path': str(path), 'parent': parent, 'folders': [], 'roots': server_roots(storage),
              'available': False, 'limited': False}
    try:
        with os.scandir(path) as entries:
            folders = heapq.nsmallest(301, ((entry.name, entry.path) for entry in entries
                         if not entry.name.startswith('.') and entry.is_dir()), key=lambda item: item[0].casefold())
    except OSError:
        return result
    result.update(folders=[{'name': name, 'path': child} for name, child in folders[:300]],
                  available=True, limited=len(folders) > 300)
    return result


def check_storage(value, identity):
    """Probe only a disposable subdirectory of the selected folder."""
    import shutil
    import tempfile
    from .model import MARKER

    if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
        raise ValueError('Укажите абсолютный путь к папке на сервере')
    directory = Path(value).expanduser()
    if not directory.is_dir():
        raise ValueError('Папка не существует или недоступна с сервера')
    marker = directory / MARKER
    if marker.is_symlink():
        raise ValueError('Служебная метка папки является ссылкой')
    try:
        matching = 'same' if marker.read_text(encoding='ascii') == identity else 'different'
    except FileNotFoundError:
        matching = 'missing'
    try:
        with tempfile.TemporaryDirectory(prefix='.bonit-probe-', dir=directory) as work:
            source = Path(work) / 'probe'
            target = Path(work) / 'renamed'
            source.write_bytes(b'Bonit storage test')
            source.rename(target)
            if target.read_bytes() != b'Bonit storage test':
                raise OSError('Тестовый файл изменился')
    except OSError:
        raise ValueError('Серверу не удалось создать, переименовать и прочитать тестовый файл') from None
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        free = None
    return {'path': str(directory), 'free': free, 'marker': matching}
