"""Local browser workspace backed by the existing Bonit register."""

import argparse
import imaplib
import json
import logging
import re
import ssl
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing, suppress
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from . import imap, web_mail
from .appendices import SIGNATURES
from .archives import MAX_FILE
from .layout import regional_candidates
from .message import web_link
from .model import MAX_EMAIL, Register, attachment_label
from .register_export import EXPORTS, STATUS_LABELS, export_csv, publish_snapshot
from .regions import REGIONS, region_label
from .rules import KINDS
from .settings import default_data, process_lock
from .web_accounts import SessionStore, load_accounts, make_password_hash
from .web_credentials import mail_password
from .web_storage import choose_windows_folder, folder_options
from .web_registry import RegistryLocation, default_database, migrate_registry

STATIC = Path(__file__).with_name('web_static')
REPORT_FORMS = ('КРС-3', 'КРС-5', 'КРС-6', *(code for code in SIGNATURES if code not in {'КРС-8', 'КРС-9'}))
ASSETS = {'/': ('index.html', 'text/html'), '/app.css': ('app.css', 'text/css'),
          '/app.js': ('app.js', 'text/javascript'), '/favicon.ico': ('bonit.ico', 'image/vnd.microsoft.icon')}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_letters (
    email_id TEXT PRIMARY KEY REFERENCES emails(id), informational INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS web_link_confirmations (link_id INTEGER PRIMARY KEY REFERENCES links(id));
CREATE TABLE IF NOT EXISTS web_mail_cursor (folder TEXT PRIMARY KEY, epoch TEXT NOT NULL, last_uid INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS web_mail_queue (folder TEXT, epoch TEXT, uid INTEGER, PRIMARY KEY(folder, epoch, uid));
''' + Path(__file__).with_name('register_views.sql').read_text(encoding='utf-8')


class StaleRevision(ValueError):
    pass


def letter_flags(register, ident):
    row = register.db.execute('SELECT informational,completed FROM web_letters WHERE email_id=?', (ident,)).fetchone()
    return dict(row) if row else {'informational': 0, 'completed': 0}


def link_waiting(register, ident):
    return register.db.execute('''SELECT count(*) FROM links WHERE email_id=? AND status<>'ignored'
        AND NOT EXISTS (SELECT 1 FROM web_link_confirmations WHERE link_id=links.id)''', (ident,)).fetchone()[0]


def letter_summary(register, row):
    result = {key: row[key] for key in ('id', 'subject', 'sender', 'region', 'period', 'received', 'sent', 'registered', 'revision')}
    result['subject'] = attachment_label(row['subject'])
    result.update(letter_flags(register, row['id']))
    result['region_name'] = region_label(row['region'])
    return result


def inbox(register, operator):
    result = []
    for row in register.inbox():
        if not operator.sees(row['region']):
            continue
        item = letter_summary(register, row)
        item['files'] = row['count_files']
        item['links'] = row['count_links']
        status = row['registry_status']
        item.update(status='review' if status == 'region' else status, status_name=STATUS_LABELS[status])
        result.append(item)
    return result


def register_csv(register, operator, kind='files'):
    return export_csv(register.db, kind, None if operator.admin else operator.regions)


def detail(register, ident):
    mail, files, links = register.detail(ident, classify=False)
    if mail is None:
        raise LookupError('Письмо не найдено')
    result = letter_summary(register, mail)
    status = register.db.execute('SELECT status FROM email_registry WHERE email_id=?', (ident,)).fetchone()[0]
    layout = register.db.execute('SELECT issue FROM layout_queue WHERE email_id=?', (ident,)).fetchone()
    result.update(body=mail['body'], region_confirmed=mail['region_confirmed'], parsed=mail['parsed'],
                  status=status, layout_pending=layout is not None, layout_issue=layout['issue'] if layout else '',
                  completed=status == 'done')
    result['files'] = []
    for row in files:
        item = {key: row[key] for key in ('id', 'parent_id', 'link_id', 'source', 'name', 'size', 'file_format',
                'state', 'archive_state', 'kind', 'direction', 'qualifier', 'form_code', 'review', 'evidence')}
        item['name'] = attachment_label(row['name'])
        item['issue'] = row['archive_issue'] or row['issue']
        item['document'] = not (row['archive_state'] or row['source'] == 'original' or row['file_format'] == '.eml')
        item['review_problem'] = register.review_problem(row, mail) if item['document'] else ''
        result['files'].append(item)
    result['links'] = []
    for row in links:
        confirmed = register.db.execute('SELECT 1 FROM web_link_confirmations WHERE link_id=?', (row['id'],)).fetchone()
        waiver = register.db.execute('SELECT reason FROM web_link_waivers WHERE link_id=?', (row['id'],)).fetchone()
        item = {key: row[key] for key in ('id', 'name', 'domain', 'status')}
        item['name'] = attachment_label(row['name'])
        item.update(url=row['url'] if web_link(row['url']) else '', confirmed=bool(confirmed),
                    unavailable_reason=waiver['reason'] if waiver else '')
        result['links'].append(item)
    return result


class OperatorRegister(Register):
    regional_reports = True

    def __init__(self, data, storage, operator, **registry):
        super().__init__(data, storage, **registry)
        self.operator = operator

    def audit(self, event, ident, payload):
        super().audit(event, ident, {**payload, 'оператор': self.operator.name})


class Workspace(ThreadingHTTPServer):
    def __init__(self, port, data, storage, *, bind='127.0.0.1', accounts=None, tls=None, hosts=()):
        self.data = data
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.mail_cancel = threading.Event()
        self.wake = threading.Event()
        self.secret = ''
        self.mail_revision = 0
        self.mail_history = None
        self.access = SessionStore(data, accounts)
        self.login_lock = threading.Lock()
        self.login_failures = {}
        self.scheme = 'https' if tls else 'http'
        self.mail_status = {'state': 'idle', 'message': ''}
        self.worker = None
        self.maintenance = None
        self.storage_status = ''
        self.registry = RegistryLocation(data, storage, SCHEMA)
        try:
            super().__init__((bind, port), Handler)
            self.hosts = {f'{host}:{self.server_port}' for host in (hosts or (bind, 'localhost'))}
            if self.server_port == (443 if tls else 80):
                self.hosts.update(hosts or (bind, 'localhost'))
            if tls:
                self.socket = tls.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
            self.worker = threading.Thread(target=self.mail_loop, daemon=True)
            self.worker.start()
            self.maintenance = threading.Thread(target=self.maintenance_loop, daemon=True)
            self.maintenance.start()
        except (OSError, ValueError, RuntimeError):
            self.registry.close()
            raise

    @property
    def storage(self):
        return self.registry.storage

    def register(self, operator=None):
        options = {'database': self.registry.database, 'expected_identity': self.registry.identity,
                   'regional_storage': True, 'local_database': self.registry.local,
                   'storage_guard': self.registry.guard_storage}
        instance = (OperatorRegister(self.data, self.storage, operator, **options)
                    if operator else Register(self.data, self.storage, **options))
        return closing(instance)

    def mail_loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                with self.lock, self.register() as register:
                    profile = web_mail.profile_settings(register)
                    storage = self.storage
                    database = self.registry.database
                    secret = self.secret
                    revision = self.mail_revision
            except (OSError, sqlite3.Error):
                with self.lock:
                    self.mail_history = None
                    self.mail_status = {'state': 'error', 'message': 'База реестра недоступна. Проверьте подключение диска.'}
                self.wake.wait(20)
                continue
            if profile['login'] and not secret:
                secret = self.saved_mail_secret(profile)
            ready = bool(profile['login'] and secret and profile['folder'])
            with self.lock:
                if self.stop.is_set():
                    return
                if revision != self.mail_revision:
                    continue
                history = self.mail_history
                self.mail_history = None
                if history:
                    self.wake.clear()
                if ready:
                    self.mail_cancel.clear()
                    self.mail_status = {'state': 'running', 'message': 'Загружаем письма за выбранный период…'
                                        if history else 'Проверяем почту…'}
                elif history:
                    self.mail_status = {'state': 'error', 'message': 'Подключите почту и выберите папку для загрузки.'}
                elif profile['login'] and secret:
                    self.mail_status = {'state': 'choose-folder', 'message': 'Выберите папку почты в настройках.'}
                else:
                    self.mail_status = {'state': 'idle', 'message': 'Подключите почту для приёма новых писем.'}
            if self.stop.is_set():
                return
            if ready:
                profile['period'] = profile['period'] or web_mail.previous_year()
                try:
                    count, issues = web_mail.synchronize(
                        profile, secret, self.data, storage, self.lock, self.mail_cancel, history=history,
                        database=database, expected_identity=self.registry.identity, regional_storage=True,
                        local_database=self.registry.local, storage_guard=self.registry.guard_storage)
                    status = {'state': 'error' if issues else 'done',
                              'message': (f'Загружено за выбранный период: {count}' if history
                                          else f'Получено писем: {count}'), 'issues': issues[:10]}
                except sqlite3.Error:
                    status = {'state': 'error', 'message': 'База реестра недоступна. Проверьте подключение диска.'}
                except imap.IMAPFailure as error:
                    status = {'state': 'error', 'message': str(error), 'category': error.kind, 'stage': error.stage}
                except (OSError, RuntimeError, ValueError, imaplib.IMAP4.error):
                    status = {'state': 'error', 'message': 'Не удалось обработать почту. Проверьте папку и хранилище.'}
                with self.lock:
                    if revision == self.mail_revision:
                        self.mail_status = status
            if self.stop.is_set():
                return
            self.wake.wait(profile['minutes'] * 60 if ready and profile['minutes'] else None)

    def maintenance_loop(self):
        while not self.stop.is_set():
            try:
                with self.lock, self.register() as register:
                    register.recover_web()
                    self.storage_status = ''
                    today = datetime.now(timezone.utc).date().isoformat()
                    day = register.db.execute("SELECT value FROM metadata WHERE key='snapshot_day'").fetchone()
                    if (not day or day[0] != today) and register.db.execute('SELECT 1 FROM emails LIMIT 1').fetchone():
                        publish_snapshot(register)
                        with register.db:
                            register.db.execute("INSERT OR REPLACE INTO metadata VALUES ('snapshot_day',?)", (today,))
            except (OSError, ValueError, sqlite3.Error) as error:
                self.storage_status = str(error)
            self.stop.wait(15)

    def server_close(self):
        self.stop.set()
        self.mail_cancel.set()
        self.wake.set()
        super().server_close()
        if self.worker is not None:
            self.worker.join()
        if self.maintenance is not None:
            self.maintenance.join()
        self.registry.close()

    def saved_mail_secret(self, profile):
        try:
            return mail_password(self.registry.identity, profile)
        except (OSError, RuntimeError):
            return None


class Handler(BaseHTTPRequestHandler):
    timeout = 45

    def log_message(self, fmt, *args):
        pass

    def allowed(self):
        host = self.headers.get('Host')
        origin = self.headers.get('Origin')
        return host in self.server.hosts and (origin is None or origin == f'{self.server.scheme}://{host}')

    def reply(self, body, mime, status=200, *, disposition=None):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if cookie := getattr(self, 'session_cookie', None):
            self.send_header('Set-Cookie', cookie)
        if disposition:
            self.send_header('Content-Disposition', disposition)
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, status=200):
        self.reply(json.dumps(data, ensure_ascii=False).encode(), 'application/json; charset=utf-8', status)

    def run_request(self, action):
        if not self.allowed():
            self.json({'error': 'Недопустимый адрес запроса'}, 403)
            return
        try:
            path = urlsplit(self.path).path
            if self.command == 'GET' and (path in ASSETS or path == '/api/health'):
                action(path)
                return
            self.token = self.session_token()
            self.operator = self.server.access.operator(self.token)
            public = ((self.command == 'GET' and path == '/api/session')
                      or (self.command == 'POST' and path in {'/api/login', '/api/logout'}))
            if self.operator is None and not public:
                self.json({'error': 'Войдите под своей учётной записью'}, 401)
                return
            action(path)
        except PermissionError as error:
            self.json({'error': str(error)}, 403)
        except LookupError as error:
            self.json({'error': str(error)}, 404)
        except imap.IMAPFailure as error:
            status = 400 if error.kind in {'auth', 'credentials', 'login_disabled'} else 502
            if error.kind == 'timeout':
                status = 504
            self.json({'error': str(error), 'category': error.kind, 'stage': error.stage}, status)
        except StaleRevision as error:
            self.json({'error': str(error)}, 409)
        except (ValueError, OSError) as error:
            self.json({'error': str(error)}, 400)
        except sqlite3.Error:
            self.json({'error': 'База реестра недоступна. Проверьте подключение диска.'}, 503)
        except Exception:
            logging.exception('Ошибка приложения')
            self.json({'error': 'Внутренняя ошибка приложения'}, 500)

    def do_GET(self):
        self.run_request(self.get)

    def do_POST(self):
        self.run_request(self.post)

    def session_token(self):
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', ''))
        except CookieError:
            return ''
        return cookie['bonit_session'].value if 'bonit_session' in cookie else ''

    def set_session_cookie(self, token, lifetime=None):
        cookie = SimpleCookie()
        cookie['bonit_session'] = token
        value = cookie['bonit_session']
        value['path'] = '/'
        value['httponly'] = True
        value['samesite'] = 'Strict'
        if lifetime is not None:
            value['max-age'] = lifetime
        if self.server.scheme == 'https':
            value['secure'] = True
        self.session_cookie = value.OutputString()

    def login(self, data):
        name, password = data.get('email'), data.get('password')
        if not isinstance(name, str) or not isinstance(password, str):
            raise ValueError('Введите почту и пароль')
        address = self.client_address[0]
        with self.server.login_lock:
            now = time.monotonic()
            failures = self.server.login_failures
            for peer in [peer for peer, (_, until) in failures.items() if until <= now]:
                del failures[peer]
            attempts, until = failures.get(address, (0, now + 60))
            if attempts >= 10:
                self.json({'error': 'Слишком много попыток. Попробуйте через минуту.'}, 429)
                return
            if data.get('setup') is True:
                operator = self.server.access.create_admin(name, password)
            else:
                operator = self.server.access.sign_in(name, password)
            if operator is None:
                failures[address] = (attempts + 1, until)
                self.json({'error': 'Неверная почта или пароль'}, 401)
                return
            failures.pop(address, None)
        self.server.access.revoke(self.token)
        self.set_session_cookie(*self.server.access.issue(operator, data.get('remember') is True))
        self.json({'user': operator.name, 'admin': operator.admin})

    def require_admin(self):
        if not self.operator.admin:
            raise PermissionError('Действие доступно администратору')

    def require_letter(self, register, ident):
        mail = register.db.execute('SELECT region FROM emails WHERE id=?', (ident,)).fetchone()
        if not mail or not self.operator.sees(mail['region']):
            raise LookupError('Письмо не найдено')

    def native_folder_picker(self):
        return sys.platform == 'win32' and self.server.server_address[0] == '127.0.0.1'

    def get(self, path):
        if path == '/api/health':
            self.json({'app': 'bonit-report-intake'})
            return
        if path in ASSETS:
            name, mime = ASSETS[path]
            self.reply((STATIC / name).read_bytes(), mime if path == '/favicon.ico' else mime + '; charset=utf-8')
            return
        if path == '/api/session':
            self.json({'user': self.operator.name if self.operator else None,
                       'setup': self.operator is None and self.server.access.needs_setup()})
            return
        if path == '/api/mail-status':
            info = {**self.server.mail_status, 'storage_issue': self.server.storage_status}
            self.json(info if self.operator.admin else {'state': info['state'], 'message': '',
                      'storage_issue': 'Запись на общий диск временно приостановлена' if info['storage_issue'] else ''})
            return
        if path == '/api/mail-folders':
            self.require_admin()
            with self.server.lock, self.server.register() as register:
                profile = web_mail.profile_settings(register)
                secret = self.server.secret
            secret = (secret or self.server.saved_mail_secret(profile)) if profile['login'] else None
            if not secret:
                raise ValueError('Подключите почту через кнопку в верхней панели.')
            self.json(web_mail.list_folders(profile, secret))
            return
        if path in {'/api/register.csv', '/api/email-registry.csv', '/api/file-registry.csv'}:
            kind = 'emails' if path == '/api/email-registry.csv' else 'files'
            with self.server.lock, self.server.register(self.operator) as register:
                content = register_csv(register, self.operator, kind)
            filename = quote(EXPORTS[kind][1])
            self.reply(content, 'text/csv; charset=utf-8', disposition=f"attachment; filename*=UTF-8''{filename}")
            return
        if match := re.fullmatch(r'/api/files/([a-f0-9]{32})(/source)?', path):
            self.download_file(match[1], bool(match[2]))
            return
        with self.server.lock, self.server.register(self.operator) as register:
            if path == '/api/inbox':
                response = inbox(register, self.operator)
            elif path == '/api/catalog':
                response = {'kinds': KINDS, 'report_forms': REPORT_FORMS,
                            'regions': {code: name for code, name in REGIONS.items()
                            if self.operator.sees(code)}, 'admin': self.operator.admin,
                            'default_period': web_mail.previous_year()}
            elif path == '/api/settings':
                self.require_admin()
                profile = web_mail.profile_settings(register)
                response = {key: profile.get(key, '') for key in ('folder', 'folder_key', 'descendants', 'minutes', 'period')}
                response.update(default_period=web_mail.previous_year(), storage=str(register.storage),
                                native_folder_picker=self.native_folder_picker(),
                                storage_error=register.storage_error, database=str(self.server.registry.database.parent),
                                database_default=self.server.registry.database == default_database(self.server.data),
                                region_choices=self.region_choices(register))
            elif path == '/api/mail-connection':
                self.require_admin()
                profile = web_mail.profile_settings(register)
                response = {key: profile[key] for key in ('host', 'port', 'login')}
            elif match := re.fullmatch(r'/api/letters/([a-f0-9]{32})', path):
                self.require_letter(register, match[1])
                response = detail(register, match[1])
            else:
                raise LookupError('Страница не найдена')
        self.json(response)

    def download_file(self, ident, source):
        with self.server.lock, self.server.register(self.operator) as register:
            row = register.file(ident)
            self.require_letter(register, row['email_id'])
            if row['state'] != 'stored':
                raise ValueError('Файл недоступен в хранилище')
            is_source = source and row['file_format'] in {'.xlsx', '.xlsm', '.xls', '.csv'}
            if row['size'] > MAX_EMAIL or not is_source and (source or row['file_format'] != '.pdf'):
                raise ValueError('Просмотр доступен для PDF до 80 МиБ')
            register.verify_storage()
            stream = register.file_path(row).open('rb')
        with stream:
            payload = stream.read(MAX_EMAIL + 1)
        if len(payload) > MAX_EMAIL or not is_source and not payload.startswith(b'%PDF-'):
            raise ValueError('Размер или формат файла изменился')
        filename = quote(row['name'])
        self.reply(payload, 'application/octet-stream' if is_source else 'application/pdf',
                   disposition=f"{'attachment' if is_source else 'inline'}; filename*=UTF-8''{filename}")

    def length(self, maximum):
        value = self.headers.get('Content-Length', '')
        if not value.isascii() or not value.isdecimal() or len(value) > 12 or int(value) > maximum:
            raise ValueError('Тело запроса отсутствует или превышает допустимый размер')
        return int(value)

    def post(self, path):
        if self.headers.get('X-Bonit-Request') != 'workspace':
            self.json({'error': 'Недопустимый источник запроса'}, 403)
            return
        upload = re.fullmatch(r'/api/(eml|letters/([a-f0-9]{32})/upload(?:/(\d{1,12}))?)', path)
        if upload:
            self.upload(upload[2], int(upload[3]) if upload[3] else None)
            return
        try:
            data = json.loads(self.rfile.read(self.length(64 * 1024)))
        except (ValueError, UnicodeError) as error:
            raise ValueError('Не удалось прочитать параметры запроса') from error
        if not isinstance(data, dict):
            raise ValueError('Ожидался объект настроек')
        if path == '/api/login':
            self.login(data)
            return
        if path == '/api/logout':
            self.server.access.revoke(self.token)
            self.set_session_cookie('', 0)
            self.json({'ok': True})
            return
        if path == '/api/mail-connection':
            self.require_admin()
            self.json(self.connect_mail(data))
            return
        if path == '/api/storage-folders':
            self.require_admin()
            value = data.get('path', '')
            if not isinstance(value, str) or '\x00' in value:
                raise ValueError('Введите путь к папке на сервере')
            if data.get('native') is True:
                if not self.native_folder_picker():
                    raise ValueError('Выбор папки Windows доступен на компьютере приложения')
                self.json({'selected': choose_windows_folder(value)})
                return
            self.json(folder_options(value, self.server.storage))
            return
        with self.server.lock, self.server.register(self.operator) as register:
            if path == '/api/mail-check':
                self.require_admin()
                if self.server.mail_status['state'] != 'running':
                    self.server.wake.set()
                response = {'ok': True}
            elif path == '/api/mail-history':
                self.require_admin()
                response = self.load_mail_history(register, data)
            elif path == '/api/mail-disconnect':
                self.require_admin()
                response = self.disconnect_mail(register)
            elif path == '/api/settings':
                self.require_admin()
                response = self.save_settings(register, data)
            elif path == '/api/region-folder':
                self.require_admin()
                register.choose_region_folder(str(data.get('region', '')), str(data.get('folder', '')))
                response = {'ok': True}
            elif path == '/api/registry-backup':
                self.require_admin()
                response = {'name': publish_snapshot(register)}
            elif match := re.fullmatch(r'/api/letters/([a-f0-9]{32})/(region|information|complete|link|file|batch)', path):
                self.require_letter(register, match[1])
                response = self.update(register, match[1], match[2], data)
            else:
                raise LookupError('Действие не найдено')
        self.json(response)

    def region_choices(self, register):
        if register.storage_problem():
            return []
        result = []
        for row in register.db.execute("""SELECT DISTINCT e.region FROM layout_queue q
                JOIN emails e ON e.id=q.email_id WHERE e.region<>''"""):
            region = row['region']
            candidates = regional_candidates(register.storage, region)
            if candidates:
                result.append({'region': region, 'name': region_label(region), 'folders': candidates})
        return result

    def load_mail_history(self, register, data):
        history = web_mail.history_period(data.get('start'), data.get('end'))
        if self.server.mail_status['state'] == 'running':
            raise ValueError('Дождитесь окончания текущей проверки почты.')
        profile = web_mail.profile_settings(register)
        if not profile['login'] or not (self.server.secret or self.server.saved_mail_secret(profile)):
            raise ValueError('Подключите почту для загрузки писем за период.')
        if not profile['folder']:
            raise ValueError('Выберите папку почты в настройках.')
        self.server.mail_history = history
        self.server.mail_status = {'state': 'running', 'message': 'Загружаем письма за выбранный период…'}
        self.server.wake.set()
        return {'ok': True}

    def upload(self, ident, link):
        if not ident:
            self.require_admin()
        original = re.split(r'[/\\]', unquote(self.headers.get('X-File-Name', '')))[-1]
        original = re.sub(r'[\x00-\x1f\x7f]', '', original).strip()
        if not original or not ident and not original.lower().endswith('.eml'):
            raise ValueError('Выберите файл письма в формате EML' if not ident else 'Укажите имя файла')
        remaining = self.length(MAX_FILE if ident else MAX_EMAIL)
        with tempfile.TemporaryDirectory(prefix='bonit-upload-', dir=self.server.data) as directory:
            path = Path(directory) / 'upload'
            with path.open('wb') as stream:
                while remaining:
                    chunk = self.rfile.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError('Загрузка прервалась. Добавьте файл ещё раз.')
                    stream.write(chunk)
                    remaining -= len(chunk)
            with self.server.lock, self.server.register(self.operator) as register:
                if ident:
                    self.require_letter(register, ident)
                    if link is not None and not register.db.execute(
                        "SELECT 1 FROM links WHERE id=? AND email_id=? AND status<>'ignored'", (link, ident)
                    ).fetchone():
                        raise ValueError('Эта ссылка закрыта или принадлежит другому письму')
                    file_id = register.add_manual(ident, path, link, name=original)
                    with register.db:
                        register.db.execute('UPDATE web_letters SET completed=0 WHERE email_id=?', (ident,))
                        if link is not None:
                            register.db.execute('DELETE FROM web_link_confirmations WHERE link_id=?', (link,))
                    row = register.file(file_id)
                    response = {'id': ident, 'issue': row['issue'] or row['archive_issue']}
                else:
                    profile = web_mail.profile_settings(register)
                    response = {'id': register.import_eml(path, period=profile['period'] or web_mail.previous_year())}
        self.json(response)

    def save_settings(self, register, data):
        profile = web_mail.profile_settings(register)
        profile['folder'] = str(data.get('folder', profile['folder'])).strip()
        folder_key = str(data.get('folder_key', profile.get('folder_key', '')))
        profile['period'] = str(data.get('period') or profile['period'] or web_mail.previous_year()).strip()
        profile['minutes'] = int(data.get('minutes', profile['minutes']))
        profile['descendants'] = bool(data.get('descendants', profile['descendants']))
        if not 0 <= profile['minutes'] <= 1440:
            raise ValueError('Проверьте частоту проверки почты')
        if not re.fullmatch(r'20[0-9]{2}', profile['period']):
            raise ValueError('Выберите отчётный год')
        if len(profile['folder']) > 1024 or (folder_key and not re.fullmatch(r'(?:[a-f0-9]{2}){1,1024}', folder_key)):
            raise ValueError('Выберите папку в списке почты')
        if self.server.mail_status['state'] == 'running':
            raise ValueError('Дождитесь окончания проверки почты и повторите сохранение')
        storage = str(data.get('storage', register.storage)).strip()
        if not storage or not Path(storage).expanduser().is_absolute():
            raise ValueError('Укажите абсолютный путь к папке на сервере')
        directory = str(data.get('database', self.server.registry.database.parent)).strip()
        self.server.registry.configure(register, profile, storage, directory, folder_key)
        self.server.mail_revision += 1
        self.server.wake.set()
        return {'storage_error': register.storage_error if self.server.storage == register.storage else ''}

    def connect_mail(self, data):
        host = str(data.get('host', '')).strip()
        login = str(data.get('login', '')).strip()
        port = int(data.get('port', '993'))
        secret = str(data.get('password', ''))
        if not host or not login or not 1 <= port <= 65535 or len(host) > 253 or any(c.isspace() for c in host):
            raise ValueError('Проверьте адрес почты, сервер IMAP и порт')
        with self.server.lock, self.server.register() as register:
            previous = web_mail.profile_settings(register)
            same_account = (host, port, login) == (previous['host'], previous['port'], previous['login'])
            if same_account:
                secret = secret or self.server.secret
            revision = self.server.mail_revision
        profile = {**previous, 'host': host, 'port': port, 'login': login}
        secret = secret or self.server.saved_mail_secret(profile)
        if not secret:
            raise ValueError('Введите пароль приложения для IMAP')
        web_mail.list_folders(profile, secret)
        with self.server.lock, self.server.register(self.operator) as register:
            if self.server.mail_status['state'] == 'running' or revision != self.server.mail_revision:
                raise ValueError('Настройки изменились или идёт проверка почты. Повторите подключение.')
            if not same_account:
                profile['folder'] = ''
                profile.pop('folder_key', None)
                if previous.get('mail_saved') and previous['login']:
                    try:
                        mail_password(self.server.registry.identity, previous, remove=True)
                    except (OSError, RuntimeError) as error:
                        raise ValueError('Не удалось удалить прежнее подключение из системного хранилища') from error
                profile.pop('mail_saved', None)
            try:
                mail_password(self.server.registry.identity, profile, value=secret)
                profile['mail_saved'] = True
            except (OSError, RuntimeError):
                pass
            register.save_profile(profile, register.storage, folder_key=profile.get('folder_key', ''))
            self.server.secret = secret
            self.server.mail_revision += 1
            self.server.wake.set()
        return {'needs_folder': not profile['folder'], 'mail_saved': bool(profile.get('mail_saved'))}

    def disconnect_mail(self, register):
        profile = web_mail.profile_settings(register)
        if profile.get('mail_saved'):
            try:
                mail_password(self.server.registry.identity, profile, remove=True)
            except (OSError, RuntimeError) as error:
                raise ValueError('Откройте системное хранилище паролей и повторите отключение почты') from error
        profile['login'] = ''
        profile.pop('mail_saved', None)
        register.save_profile(profile, register.storage, folder_key=profile.get('folder_key', ''))
        self.server.secret = ''
        self.server.mail_history = None
        self.server.mail_cancel.set()
        self.server.mail_revision += 1
        self.server.mail_status = {'state': 'idle', 'message': 'Почта отключена.'}
        self.server.wake.set()
        return {'ok': True}

    def update(self, register, ident, action, data):
        letter = detail(register, ident)
        response = {'ok': True}
        if action == 'complete' and letter['completed']:
            return response
        if data.get('revision') != letter['revision']:
            raise StaleRevision('Письмо изменилось. Откройте актуальную карточку и повторите действие.')
        if action == 'region':
            region = str(data.get('region', ''))
            if not self.operator.sees(region):
                raise PermissionError('Выберите один из закреплённых за вами регионов')
            if data.get('previous') != [letter['region'], letter['period']]:
                raise ValueError('Регион или год уже изменили. Загрузите актуальную карточку письма.')
            register.update_email(ident, region, str(data.get('period', '')), web=True)
        elif action == 'information':
            with register.db:
                register.db.execute('''INSERT INTO web_letters VALUES (?,?,0) ON CONFLICT(email_id)
                    DO UPDATE SET informational=excluded.informational,completed=0''',
                                    (ident, bool(data.get('enabled'))))
                register.audit('Изменена отметка о письме', ident, {'информационное': bool(data.get('enabled'))})
        elif action == 'complete':
            if not letter['parsed'] or not letter['region'] or not letter['region_confirmed']:
                raise ValueError('Подтвердите регион и дождитесь обработки письма')
            if not letter['period']:
                raise ValueError('Укажите отчётный год')
            if letter['layout_pending']:
                raise ValueError(letter['layout_issue'] or 'Письмо ожидает раскладки по папкам')
            if link_waiting(register, ident):
                raise ValueError('Подтвердите получение файлов по ссылкам')
            register.verify_storage()
            if any(row['state'] != 'stored' or row['archive_state'] in {'pending', 'issues'} for row in letter['files']):
                raise ValueError('Устраните ошибки у файлов письма')
            if not letter['informational'] and any(row['document'] and row['review'] == 'pending' for row in letter['files']):
                raise ValueError('Проверьте и примите документы письма')
            with register.db:
                register.db.execute('''INSERT INTO web_letters VALUES (?,0,1) ON CONFLICT(email_id)
                    DO UPDATE SET completed=1''', (ident,))
                register.audit('Письмо обработано', ident, {})
        elif action == 'link':
            link = next((row for row in letter['links'] if row['id'] == data.get('id')), None)
            if not link:
                raise LookupError('Ссылка не найдена в этом письме')
            operation = data.get('operation', 'confirm')
            if link['confirmed'] and operation == 'confirm':
                return response
            if link['status'] == 'ignored' or link['confirmed']:
                raise ValueError('Эта ссылка уже закрыта')
            if operation == 'attach':
                file = next((row for row in letter['files'] if row['id'] == data.get('file')
                             and row['source'] == 'manual' and row['state'] == 'stored'
                             and row['link_id'] is None), None)
                if not file:
                    raise ValueError('Выберите сохранённый файл, добавленный в это письмо')
                with register.db:
                    register.db.execute('UPDATE files SET link_id=? WHERE id=?', (link['id'], file['id']))
                    register.db.execute("UPDATE links SET status='added' WHERE id=?", (link['id'],))
                    register.audit('Файл связан с облачной ссылкой', file['id'], {'ссылка': link['id']})
                return response
            if operation == 'unavailable':
                reason = data.get('reason')
                if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
                    raise ValueError('Укажите причину недоступности ссылки, до 500 символов')
                with register.db:
                    register.db.execute("UPDATE links SET status='ignored' WHERE id=?", (link['id'],))
                    register.db.execute('INSERT INTO web_link_waivers VALUES (?,?)', (link['id'], reason.strip()))
                    register.audit('Ссылка отмечена недоступной', str(link['id']), {'причина': reason.strip()})
                return response
            if operation != 'confirm':
                raise ValueError('Неизвестное действие со ссылкой')
            if not any(row['link_id'] == link['id'] and row['state'] == 'stored' for row in letter['files']):
                raise ValueError('Добавьте и сохраните скачанные файлы перед подтверждением')
            with register.db:
                register.db.execute('INSERT OR IGNORE INTO web_link_confirmations VALUES (?)', (link['id'],))
                register.audit('Загрузка по ссылке завершена', str(link['id']), {})
        elif action == 'batch':
            selected = data.get('ids')
            permitted = {row['id'] for row in letter['files']}
            if (not isinstance(selected, list) or not selected
                    or not all(isinstance(item, str) and item in permitted for item in selected)):
                raise ValueError('Выберите документы')
            response['results'] = register.batch_accept(ident, selected)
        else:
            row = next((row for row in letter['files'] if row['id'] == data.get('id')), None)
            if not row:
                raise LookupError('Файл не найден в этом письме')
            operation = data.get('operation')
            if operation == 'edit':
                row = register.file(row['id'])
                previous = [row['kind'], row['direction'], row['qualifier']]
                if data.get('previous') not in (previous, previous[:2]):
                    raise ValueError('Документ уже изменили. Загрузите актуальную карточку письма.')
                kind = str(data.get('kind', row['kind'])).strip()
                direction = str(data.get('direction', row['direction'])).strip()
                qualifier = '' if kind == 'Приложение' and row['kind'] != kind else row['qualifier']
                if kind == 'Приложение' and qualifier in REPORT_FORMS:
                    qualifier = ''
                if kind.startswith('form:'):
                    qualifier = kind[5:]
                    if qualifier not in REPORT_FORMS:
                        raise ValueError('Выберите форму из списка')
                    kind = 'Приложение'
                register.edit(row['id'], kind, direction, row['farm'], qualifier, web=True)
            elif operation == 'accept':
                register.accept(row['id'])
            elif operation == 'retry':
                register.retry_file(row['id'])
            else:
                raise LookupError('Действие с файлом не найдено')
        return response


def workspace_options(bind, hosts, accounts_path, cert, key):
    tls = None
    if cert and key:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
    elif cert or key:
        raise ValueError('Укажите сертификат и ключ TLS вместе')
    if bind != '127.0.0.1' and not (tls and accounts_path and hosts):
        raise ValueError('Для запуска по сети укажите адрес сервера, учётные записи, сертификат и ключ.')
    return {'bind': bind, 'hosts': hosts, 'accounts': load_accounts(Path(accounts_path)) if accounts_path else None,
            'tls': tls}


def main():
    parser = argparse.ArgumentParser(description='Веб-приложение «Приём отчётности»')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data', type=Path, default=default_data().with_name('Bonit Workspace'))
    parser.add_argument('--storage', type=Path)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--host', action='append', default=[], help='IP или DNS-имя для входа в браузере')
    parser.add_argument('--accounts', type=Path, help='JSON с учётными записями операторов')
    parser.add_argument('--tls-cert', type=Path)
    parser.add_argument('--tls-key', type=Path)
    parser.add_argument('--hash-password', action='store_true', help='Сформировать хеш пароля оператора')
    parser.add_argument('--migrate-registry', type=Path, help='Явно перенести существующий реестр в новый локальный файл')
    args = parser.parse_args()
    if args.hash_password:
        print(make_password_hash())
        return
    if args.migrate_registry:
        print(migrate_registry(args.data.expanduser().absolute(), args.migrate_registry.expanduser().absolute(), SCHEMA))
        return
    try:
        options = workspace_options(args.bind, args.host, args.accounts, args.tls_cert, args.tls_key)
    except ValueError as error:
        parser.error(str(error))
    data = args.data.expanduser().resolve()
    with process_lock(data), imap.diagnostics(data):
        with Workspace(args.port, data, args.storage, **options) as server:
            print(f'Приём отчётности: {server.scheme}://{(args.host or [args.bind])[0]}:{server.server_port}', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
