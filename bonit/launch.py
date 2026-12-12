"""Start the browser workspace from a desktop icon."""

import json
import http.client
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import closing
from pathlib import Path
from urllib.request import HTTPSHandler, build_opener

from . import __version__, update_transaction, web_config
from .imap import tls_context
from .settings import default_data, process_lock
from .web import SCHEMA, Workspace, diagnostics, workspace_options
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


def open_workspace(data, config, *, update_trial=False):
    port = int(config.get('port', 8765))
    if not 1 <= port <= 65535:
        raise ValueError('Проверьте порт в настройках запуска.')
    bind = config.get('bind', '127.0.0.1')
    hosts = config.get('hosts', [])
    accounts = None if has_managed_users(data) else config.get('accounts')
    options = workspace_options(bind, hosts, accounts, config.get('tls_cert'), config.get('tls_key'), managed=True)
    storage = Path(config['storage']) if config.get('storage') else None
    return Workspace(port, data, storage, defer_setup=not update_trial, update_trial=update_trial, **options)


def resume_update(data):
    status = update_transaction.state(data)
    if status.get('phase') not in update_transaction.IN_PROGRESS:
        return False
    job = update_transaction.job_directory(data, status['id'])
    runner = job / 'previous'
    update_transaction.spawn(update_transaction.installed_command(runner, '--update-run', job.name), cwd=runner)
    return True


def launch(data, *, open_browser=True, apply_pending=True):
    if resume_update(data):
        return
    config_path = data / web_config.ACTIVE
    pending = data / web_config.PENDING
    config = web_config.read(config_path)
    url = web_config.address(config)
    if running(url):
        if open_browser:
            webbrowser.open(url)
        return
    try:
        with process_lock(data), diagnostics(data):
            if resume_update(data):
                return
            while True:
                candidate = None
                if apply_pending and pending.is_file():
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
                    if open_browser and not webbrowser.open(url):
                        alert(f'Сервер запущен. Откройте в браузере {url}')
                    server.serve_forever()
                if not server.restart_requested:
                    return
                apply_pending = True
    except (OSError, RuntimeError):
        if not running(url):
            raise
        if open_browser:
            webbrowser.open(url)


def probe_update(server, config):
    bind, port = server.server_address
    host = config.get('hosts', [])[0] if config.get('hosts') else bind
    address = '127.0.0.1' if bind == '0.0.0.0' else bind
    with closing(http.client.HTTPConnection(host, port, timeout=5)) as client:
        with socket.create_connection((address, port), timeout=5) as local:
            if server.scheme == 'https':
                context = tls_context()
                # This loopback readiness check trusts the certificate configured
                # for this server. Hostname and certificate verification stay on.
                context.load_verify_locations(cafile=config['tls_cert'])
                context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
                client.sock = context.wrap_socket(local, server_hostname=host)
            else:
                client.sock = local
            client.request('GET', '/api/health', headers={'Host': f'{host}:{port}'})
            health = client.getresponse()
            status = json.loads(health.read(4096))
            if (health.status != 200 or status.get('app') != 'bonit-report-intake'
                    or status.get('version') != __version__ or status.get('instance_id') != server.instance_id):
                raise OSError('Новая версия не прошла проверку HTTP.')


def trial_update(data, ident):
    job = update_transaction.job_directory(data, ident)
    plan = update_transaction.read_json(job / 'plan.json')
    status = update_transaction.state(data)
    if status.get('id') != ident or status.get('phase') != 'verifying' or plan.get('version') != __version__:
        raise ValueError('Установленная версия не совпадает с проверяемым обновлением.')
    config = web_config.read(data / web_config.ACTIVE)
    with process_lock(data), diagnostics(data), open_workspace(data, config, update_trial=True) as server:
        server.can_restart = True
        with server.register() as register:
            register.verify_storage()
            if register.db.execute('PRAGMA quick_check').fetchone()[0] != 'ok' or register.db.execute(
                    'PRAGMA foreign_key_check').fetchone():
                raise OSError('Реестр не прошёл проверку после запуска новой версии.')
        http = threading.Thread(target=server.serve_forever, name='Bonit trial HTTP')
        http.start()
        try:
            probe_update(server, config)
            update_transaction.write_json(job / 'ready.json', {'pid': os.getpid(), 'version': __version__})
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                current = update_transaction.state(data)
                if current.get('id') != ident:
                    break
                if current.get('phase') == 'restarted':
                    with server.updates.changed:
                        server.updates.maintenance = False
                    server.start_background()
                    http.join()
                    break
                if current.get('phase') != 'verifying':
                    break
                time.sleep(0.2)
        finally:
            if http.is_alive():
                server.shutdown()
                http.join()
    if server.restart_requested:
        launch(data, open_browser=False)


def main():
    data = default_data().with_name('Bonit Workspace')
    if len(sys.argv) > 1:
        mode = sys.argv[1]
        if os.name == 'nt' and getattr(sys, 'frozen', False):
            if len(sys.argv) == 3 and mode == '--update-run':
                raise SystemExit(0 if update_transaction.run(data, sys.argv[2]) else 1)
            if len(sys.argv) == 3 and mode == '--update-trial':
                try:
                    trial_update(data, sys.argv[2])
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    raise SystemExit(1) from None
                return
            if len(sys.argv) == 2 and mode == '--update-restart':
                launch(data, open_browser=False, apply_pending=False)
                return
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
