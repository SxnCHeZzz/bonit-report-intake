"""Start the browser workspace from a desktop icon."""

import json
import sqlite3
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.request import HTTPSHandler, build_opener

from .imap import diagnostics, tls_context
from .settings import default_data, process_lock
from .web import SCHEMA, Workspace, workspace_options
from .web_registry import RegistryUnavailable, migrate_registry


def alert(message, *, retry=False):
    if sys.platform == 'darwin':
        script = 'on run argv\n display alert "Приём отчётности" message (item 1 of argv)\nend run'
        subprocess.run(['/usr/bin/osascript', '-e', script, message], check=False)
    elif sys.platform == 'win32':
        import ctypes

        flags = 0x35 if retry else 0x10
        return ctypes.windll.user32.MessageBoxW(None, message, 'Приём отчётности', flags) == 4
    else:
        print(message, file=sys.stderr)


def running(url):
    try:
        with build_opener(HTTPSHandler(context=tls_context())).open(url + '/api/health', timeout=1) as response:
            return json.loads(response.read(1024)).get('app') == 'bonit-report-intake'
    except (OSError, ValueError):
        return False


def launch(data):
    config_path = data / 'server.json'
    config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.is_file() else {}
    port = int(config.get('port', 8765))
    if not 1 <= port <= 65535:
        raise ValueError('Проверьте порт в настройках запуска.')
    bind = config.get('bind', '127.0.0.1')
    hosts = config.get('hosts', [])
    options = workspace_options(bind, hosts, config.get('accounts'), config.get('tls_cert'), config.get('tls_key'))
    scheme = 'https' if options['tls'] else 'http'
    url = f'{scheme}://{(hosts or [bind])[0]}:{port}'
    if running(url):
        webbrowser.open(url)
        return
    storage = Path(config['storage']) if config.get('storage') else None
    try:
        with process_lock(data), diagnostics(data), Workspace(port, data, storage, **options) as server:
            if not webbrowser.open(url):
                alert(f'Сервер запущен. Откройте в браузере {url}')
            server.serve_forever()
    except (OSError, RuntimeError):
        if not running(url):
            raise
        webbrowser.open(url)


def main():
    data = default_data().with_name('Bonit Workspace')
    if len(sys.argv) > 1:
        if len(sys.argv) != 3 or sys.argv[1] != '--migrate-registry':
            alert('Для переноса укажите --migrate-registry и путь к новой локальной базе.')
            return
        try:
            target = migrate_registry(data, Path(sys.argv[2]), SCHEMA)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            alert(str(error))
        else:
            alert(f'Локальная копия подготовлена. Запустите приложение с ярлыка.\n\n{target}')
        return
    while True:
        try:
            launch(data)
            return
        except RegistryUnavailable as error:
            if not alert(str(error), retry=True):
                return
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            alert(f'Не удалось открыть приложение.\n\n{error}')
            return


if __name__ == '__main__':
    main()
