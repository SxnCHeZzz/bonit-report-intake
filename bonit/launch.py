"""Start the browser workspace from a desktop icon."""

import json
import sqlite3
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.request import HTTPSHandler, build_opener

from . import web_config
from .imap import diagnostics, tls_context
from .settings import default_data, process_lock
from .web import SCHEMA, Workspace, workspace_options
from .web_registry import RegistryUnavailable, migrate_registry
from .web_accounts import has_managed_users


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


def open_workspace(data, config):
    port = int(config.get('port', 8765))
    if not 1 <= port <= 65535:
        raise ValueError('Проверьте порт в настройках запуска.')
    bind = config.get('bind', '127.0.0.1')
    hosts = config.get('hosts', [])
    accounts = None if has_managed_users(data) else config.get('accounts')
    options = workspace_options(bind, hosts, accounts, config.get('tls_cert'), config.get('tls_key'), managed=True)
    storage = Path(config['storage']) if config.get('storage') else None
    return Workspace(port, data, storage, defer_setup=True, **options)


def launch(data):
    config_path = data / web_config.ACTIVE
    pending = data / web_config.PENDING
    config = web_config.read(config_path)
    url = web_config.address(config)
    if running(url):
        webbrowser.open(url)
        return
    try:
        with process_lock(data), diagnostics(data):
            while True:
                candidate = None
                if pending.is_file():
                    try:
                        candidate = web_config.read(pending)
                        server = open_workspace(data, candidate)
                        try:
                            pending.replace(config_path)
                        except OSError:
                            server.server_close()
                            raise
                        config = candidate
                        (data / web_config.ERROR).unlink(missing_ok=True)
                    except (OSError, ValueError, RuntimeError, sqlite3.Error):
                        web_config.write(data / web_config.ERROR, {
                            'message': 'Не удалось применить новые параметры. Восстановлены прежние настройки запуска.'})
                        pending.unlink(missing_ok=True)
                        candidate = None
                if candidate is None:
                    server = open_workspace(data, config)
                with server:
                    server.can_restart = True
                    url = web_config.address(config)
                    if not webbrowser.open(url):
                        alert(f'Сервер запущен. Откройте в браузере {url}')
                    server.serve_forever()
                if not server.restart_requested:
                    return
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
