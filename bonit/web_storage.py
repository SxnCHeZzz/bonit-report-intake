"""Read-only directory chooser on the server that publishes documents."""

import heapq
import os
import string
import sys
from pathlib import Path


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
