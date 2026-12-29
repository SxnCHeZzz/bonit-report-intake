"""Local browser workspace backed by the existing Bonit register."""

import argparse
import hashlib
import imaplib
import json
import logging
import os
import re
import shutil
import ssl
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__, breeding, farms, imap, scanner, web_scans, web_completeness, web_config, web_mail
from .appendices import SIGNATURES
from .archives import CHUNK, MAX_FILE
from . import ocr
from .layout import regional_candidates
from .message import web_link
from .model import (INTEGRITY_ISSUE, MAX_EMAIL, MISSING_FILE, Register, attachment_label,
                    upload_relative_path, validate_report_year)
from .register_export import EXPORTS, STATUS_LABELS, export_csv, publish_snapshot
from .regions import REGIONS, region_label
from .rules import KINDS
from .settings import default_data, file_diagnostics, process_lock
from .updates import UpdateManager
from .web_accounts import SessionStore, load_accounts, make_password_hash
from .web_credentials import mail_password
from .web_storage import check_storage, choose_windows_folder, folder_options
from .web_registry import RegistryLocation, default_database, migrate_registry

STATIC = Path(__file__).with_name('web_static')
REPORT_FORMS = ('КРС-3', 'КРС-5', 'КРС-6', 'КРС-11', *(code for code in SIGNATURES if code not in {'КРС-8', 'КРС-9'}))
ASSETS = {'/farms.js': ('farms.js', 'text/javascript'), '/coverage.js': ('coverage.js', 'text/javascript'), '/scans': ('index.html', 'text/html'), '/scans.js': ('scans.js', 'text/javascript'),
          '/scan_sheet.js': ('scan_sheet.js', 'text/javascript'),
          '/': ('index.html', 'text/html'), '/completeness': ('index.html', 'text/html'), '/app.css': ('app.css', 'text/css'),
          '/app.js': ('app.js', 'text/javascript'), '/theme.js': ('theme.js', 'text/javascript'),
          '/workspace': ('workspace.html', 'text/html'), '/workspace.js': ('workspace.js', 'text/javascript'),
          '/workspace.css': ('workspace.css', 'text/css'),
          '/favicon.ico': ('bonit.ico', 'image/vnd.microsoft.icon')}
TEMPORARY_LIMIT = 2 * MAX_FILE
UPLOAD_TEMPORARY = re.compile(r'bonit-upload-[a-z0-9_]{8}')
CLIENT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError,
                 ssl.SSLEOFError, ssl.SSLZeroReturnError)
LOG = logging.getLogger(__name__)
SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_letters (
    email_id TEXT PRIMARY KEY REFERENCES emails(id), informational INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS web_link_confirmations (link_id INTEGER PRIMARY KEY REFERENCES links(id));
''' + Path(__file__).with_name('register_views.sql').read_text(encoding='utf-8')


class StaleRevision(ValueError):
    pass


class ClientDisconnected(Exception):
    pass


@contextmanager
def diagnostics(data):
    with imap.diagnostics(data), file_diagnostics(LOG, data / 'server.log'):
        yield


def log_application_error(message, error):
    location = traceback.extract_tb(error.__traceback__)[-1]
    LOG.error('%s (%s, %s:%d)', message, type(error).__name__, location.name, location.lineno)


def letter_flags(register, ident):
    row = register.db.execute('SELECT informational,completed FROM web_letters WHERE email_id=?', (ident,)).fetchone()
    return dict(row) if row else {'informational': 0, 'completed': 0}


def link_waiting(register, ident):
    return register.db.execute('''SELECT count(*) FROM links WHERE email_id=? AND status<>'ignored'
        AND NOT EXISTS (SELECT 1 FROM web_link_confirmations WHERE link_id=links.id)''', (ident,)).fetchone()[0]


def letter_summary(register, row):
    result = {key: row[key] for key in ('id', 'subject', 'sender', 'region', 'period', 'received', 'sent', 'registered', 'revision')}
    result['subject'] = attachment_label(row['subject'])
    result['region_confirmed'] = bool(row['region_confirmed'])
    result.update(letter_flags(register, row['id']))
    result['region_name'] = region_label(row['region'])
    return result


def inbox(register, operator):
    result = []
    failed = {r[0]:r[1] for r in register.db.execute("""SELECT f.email_id,count(*) FROM ocr_retries t
        JOIN files f ON f.id=t.file_id WHERE f.state='stored' AND f.review IN ('pending','accepted')
        GROUP BY f.email_id""")}
    for row in register.inbox():
        if not operator.sees(row['region']):
            continue
        item = letter_summary(register, row)
        item['ocr_errors'] = failed.get(row['id'], 0)
        item['files'] = row['count_files']
        item['links'] = row['count_links']
        status = row['registry_status']
        item.update(status='review' if status == 'region' else status, status_name=STATUS_LABELS[status])
        result.append(item)
    return result


def register_csv(register, operator, kind='files'):
    regions = None if operator.admin or operator.all_regions else operator.regions | {''}
    return export_csv(register.db, kind, regions)


def detail(register, ident, *, include_audit=False):
    mail, files, links = register.detail(ident, classify=False)
    if mail is None:
        raise LookupError('Письмо не найдено')
    result = letter_summary(register, mail)
    status = register.db.execute('SELECT status FROM email_registry WHERE email_id=?', (ident,)).fetchone()[0]
    layout = register.db.execute('SELECT issue FROM layout_queue WHERE email_id=?', (ident,)).fetchone()
    evidence = set(filter(None, mail['region_evidence'].split(', ')))
    result.update(body=mail['body'], region_confirmed=mail['region_confirmed'], parsed=mail['parsed'],
                  import_issue=register.import_issue(mail),
                  region_conflict=not mail['region_confirmed'] and bool(evidence - {mail['region']}),
                  status=status, layout_pending=layout is not None, layout_issue=layout['issue'] if layout else '',
                  completed=status == 'done')
    approvals, changes = {}, {}
    if include_audit:
        for record in register.db.execute('''SELECT object_id,event,created,payload FROM audit
            WHERE (object_id=? OR object_id IN (SELECT id FROM files WHERE email_id=?))
              AND event IN ('Письмо обработано','Принята редакция','Подтверждён повтор',
                            'Подтверждён регион и период письма','Изменена отметка о письме',
                            'Исправлена классификация','Файл связан с облачной ссылкой') ORDER BY id''', (ident, ident)):
            payload = json.loads(record['payload'])
            actor = {'operator': payload.get('оператор', ''), 'full_name': payload.get('ФИО', ''),
                     'created': record['created'], 'event': record['event']}
            if record['event'] in {'Письмо обработано', 'Принята редакция', 'Подтверждён повтор'}:
                approvals[record['object_id']] = actor
            elif actor['operator']:
                changes[record['object_id']] = actor
        result['approval'] = approvals.get(ident) if result['completed'] else None
        result['last_change'] = changes.get(ident)
    automatic = farms.letter_matches(register, mail)
    scans = {r['id']: json.loads(r['evidence']) for r in register.db.execute(
        """SELECT f.id,o.evidence FROM files f JOIN file_ocr o ON o.file_id=f.id AND o.sha256=f.sha256
           WHERE f.email_id=? AND o.version=?""", (ident,ocr.VERSION))}
    failures = {r['file_id']:dict(r) for r in register.db.execute("""SELECT t.* FROM ocr_retries t
        JOIN files f ON f.id=t.file_id WHERE f.email_id=?""", (ident,))}
    assigned, entries, stale = {}, {}, {}
    version = farms.plan(register.db, mail['period'])['version']
    for record in register.db.execute("""WITH assignments AS (
            SELECT file_id,entry,outside FROM farm_documents WHERE region=? AND period=?
            UNION ALL
            SELECT a.file_id,a.entry,'' FROM farm_document_entries a
            JOIN farm_documents d ON d.file_id=a.file_id WHERE d.region=? AND d.period=?
        ) SELECT a.file_id,a.entry,a.outside
        FROM assignments a JOIN files f ON f.id=a.file_id
        WHERE f.email_id=?""", (mail['region'],mail['period'],mail['region'],mail['period'],ident)):
        fid = record['file_id']
        if record['outside']:
            assigned.setdefault(fid, []).append(record['outside'])
        if not record['entry']:
            continue
        entry = farms.translated(register.db, record['entry'], version)
        current = register.db.execute("""SELECT coalesce(c.name,b.name) FROM breeding_entries b
            LEFT JOIN farm_cards c ON c.entry=b.id WHERE b.id=? AND b.region=?""",
            (entry, mail['region'])).fetchone()
        if not current:
            stale[fid] = stale.get(fid, 0) + 1
            continue
        assigned.setdefault(fid, []).append(current[0])
        entries.setdefault(fid, []).append(entry)
    manual_pages = farms.letter_pages(register, mail, entries, scans) if entries else {}
    result['files'] = []
    for row in files:
        item = {key: row[key] for key in ('id', 'parent_id', 'link_id', 'source', 'name', 'relative_name', 'size', 'file_format',
                'state', 'archive_state', 'kind', 'direction', 'qualifier', 'form_code', 'review', 'evidence')}
        item['name'] = attachment_label(row['name'])
        if row['id'] in scans:
            item['ocr'] = ocr.status(scans[row['id']])
            if row['id'] in failures:
                item['ocr_error'] = failures[row['id']]
        elif (row['file_format'] in ocr.FORMATS and row['state']=='stored'
              and row['review'] in ('pending','accepted') and not row['archive_state']):
            if row['file_format'] in ocr.IMAGES and row['size'] > ocr.CAP:
                item['ocr'] = 'Больше 24 МБ. Проверьте вручную'
            else:
                item['ocr'] = 'Ожидает распознавания' if ocr.engine() else 'Распознавание недоступно'
        if row['id'] in stale:
            item['stale_farms'] = stale[row['id']]
        if row['id'] in assigned:
            item['assigned_names'] = sorted(set(assigned[row['id']]))
            item['assigned_farm'] = ', '.join(item['assigned_names'])
            if row['file_format']=='.pdf' and row['id'] in manual_pages:
                item['farm_pages'] = manual_pages[row['id']]
        elif row['id'] in automatic:
            match = automatic[row['id']]
            item.update(assigned_farm=match['name'], farm_reason=match['reason'],
                        farm_proposed=not mail['region_confirmed'], owner_pages=match['owner_pages'],
                        farm_sections=match['sections'])
        if row['file_format'] == '.fdb':
            scan = register.db.execute('SELECT status FROM database_scans WHERE file_id=? ORDER BY id DESC LIMIT 1',
                                       (row['id'],)).fetchone()
            item['scan'] = scanner.STATUS[scan[0]] if scan else 'Ожидает проверки'
        item['issue'] = row['archive_issue'] or row['issue']
        item['document'] = not (row['archive_state'] or row['source'] == 'original'
                                or row['file_format'] == '.eml' or row['kind'] == 'Служебный файл')
        if include_audit:
            item['approval'] = approvals.get(row['id']) if row['review'] != 'pending' else None
            item['last_change'] = changes.get(row['id'])
        item['review_problem'] = register.review_problem(row, mail) if item['document'] else ''
        item['classification_problem'] = register.classification_problem(row) if item['document'] else ''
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
        super().audit(event, ident, {**payload, 'оператор': self.operator.name, 'ФИО': self.operator.full_name})


class Workspace(ThreadingHTTPServer):
    def __init__(self, port, data, storage, *, bind='127.0.0.1', accounts=None, tls=None, hosts=(), defer_setup=False,
                 update_trial=False):
        self.data = Path(data).resolve()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.scan_worker = None
        self.ocr_worker = None
        self.mail_cancel = threading.Event()
        self.wake = threading.Event()
        self.secret = ''
        self.mail_revision = 0
        self.import_lock = threading.RLock()
        self.uploading_letters = set()
        self.temporary_lock = threading.Lock()
        self.temporary_bytes = 0
        self.active_uploads = set()
        self.mail_busy = False
        self.mail_stage_name = 'Ожидание'
        self.mail_stage_started = ('Ожидание', time.monotonic())
        self.mail_timings = {}
        self.access = SessionStore(self.data, accounts)
        self.local_setup = bind == '127.0.0.1'
        if not self.local_setup and not (tls and hosts and not self.access.needs_setup()):
            raise ValueError('Для сетевого доступа требуются HTTPS, имя сервера и настроенный администратор')
        self.can_restart = False
        self.restart_requested = False
        self.login_lock = threading.Lock()
        self.login_failures = {}
        self.scheme = 'https' if tls else 'http'
        self.mail_status = {'state': 'idle', 'message': ''}
        self.worker = None
        self.maintenance = None
        self.storage_status = ''
        self.registry = None
        self.initial_storage = storage
        self.instance_id = uuid.uuid4().hex
        self.update_trial = update_trial
        self.updates = UpdateManager(self, trial=update_trial)
        try:
            super().__init__((bind, port), Handler)
            self.hosts = {f'{host}:{self.server_port}' for host in (hosts or (bind, 'localhost'))}
            if self.server_port == (443 if tls else 80):
                self.hosts.update(hosts or (bind, 'localhost'))
            if tls:
                self.socket = tls.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
            if not (defer_setup and self.access.needs_setup() and not (self.data / 'web-location.json').exists()):
                self.initialize_registry()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            self.server_close()
            raise

    def initialize_registry(self):
        with self.lock:
            if self.registry is not None:
                return
            self.registry = RegistryLocation(self.data, self.initial_storage, SCHEMA)
            if not self.update_trial:
                self.cleanup_uploads()
            with self.register() as register, register.db:
                self.mail_status = self.mail_connection_state(web_mail.profile_settings(register))
                register.db.execute("""UPDATE files SET kind='Служебный файл', evidence='Служебные настройки Бонмилк'
                    WHERE source='extracted' AND lower(name)='bonmilk.ini' AND kind='' AND review='pending'""")
            if not self.update_trial:
                self.start_background()

    def start_background(self):
        if self.worker is None:
            self.worker = threading.Thread(target=self.mail_loop, daemon=True)
            self.worker.start()
            self.maintenance = threading.Thread(target=self.maintenance_loop, daemon=True)
            self.maintenance.start()
            self.updates.start()
            with self.register() as reg, reg.db:
                scanner.initialize(reg.db)
                scanner.refresh_selex(reg)
            self.scan_worker = threading.Thread(target=scanner.loop, args=(self,), daemon=True)
            self.scan_worker.start()
            if binary := ocr.engine():
                self.ocr_worker = threading.Thread(target=ocr.loop, args=(self, binary), daemon=True)
                self.ocr_worker.start()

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

    @contextmanager
    def temporary_capacity(self, size):
        with self.temporary_lock:
            if self.temporary_bytes + size > TEMPORARY_LIMIT:
                raise ValueError('Дождитесь завершения других передач файлов и попробуйте снова')
            self.temporary_bytes += size
        try:
            yield
        finally:
            with self.temporary_lock:
                self.temporary_bytes -= size

    @contextmanager
    def upload_directory(self):
        with self.temporary_lock:
            directory = tempfile.TemporaryDirectory(prefix='bonit-upload-', dir=self.data)
            path = Path(directory.name)
            self.active_uploads.add(path)
        try:
            yield path
        finally:
            with self.temporary_lock:
                try:
                    directory.cleanup()
                finally:
                    self.active_uploads.discard(path)

    def cleanup_uploads(self):
        with self.temporary_lock:
            for path in self.data.iterdir():
                if (UPLOAD_TEMPORARY.fullmatch(path.name) and path not in self.active_uploads
                        and not path.is_symlink() and not getattr(path, 'is_junction', lambda: False)() and path.is_dir()):
                    try:
                        shutil.rmtree(path)
                    except OSError as error:
                        log_application_error('Не удалось удалить временную загрузку', error)

    def mail_stage(self, stage):
        now = time.monotonic()
        previous, started = self.mail_stage_started
        if previous != stage:
            metric = self.mail_timings.setdefault(previous, [0, 0.0, 0.0])
            metric[0] += 1
            metric[1] += now - started
            metric[2] = max(metric[2], now - started)
            self.mail_stage_started = (stage, now)
        self.mail_stage_name = stage

    def mail_connection_state(self, profile):
        if not (profile['login'] and (self.secret or profile.get('mail_saved'))):
            return {'state': 'idle', 'message': 'Подключите почту для приёма писем.'}
        if not profile['folder']:
            return {'state': 'choose-folder', 'message': 'Выберите папку почты.'}
        return {'state': 'ready', 'message': 'Нажмите «Проверить почту», чтобы проверить папку.'}

    def request_mail_check(self, profile):
        if self.mail_busy:
            return
        status = self.mail_connection_state(profile)
        if status['state'] != 'ready':
            raise ValueError(status['message'])
        self.mail_cancel.clear()
        self.mail_busy = True
        self.mail_status = {'state': 'running', 'message': 'Проверяем письма в выбранной папке…'}
        self.wake.set()

    def mail_loop(self):
        while True:
            self.wake.wait()
            with self.lock:
                self.wake.clear()
                if self.stop.is_set():
                    return
                revision = self.mail_revision
            status = {'state': 'error', 'message': 'Не удалось проверить почту. Повторите вручную.'}
            try:
                status = self.mail_iteration()
            except imap.IMAPFailure as error:
                status = {'state': 'error', 'message': str(error), 'category': error.kind, 'stage': error.stage}
            except ValueError as error:
                status = {'state': 'error', 'message': str(error)}
            except (OSError, sqlite3.Error, RuntimeError) as error:
                log_application_error('Не удалось проверить почту', error)
            finally:
                with self.lock:
                    if self.mail_revision == revision and not self.mail_cancel.is_set():
                        self.mail_status = status
                    self.mail_busy = False
                    self.mail_stage('Ожидание ручной проверки')

    def mail_iteration(self):
        with self.lock, self.register() as register:
            profile = web_mail.profile_settings(register)
            storage = self.storage
            options = {'database': self.registry.database, 'expected_identity': self.registry.identity,
                       'regional_storage': True, 'local_database': self.registry.local,
                       'storage_guard': self.registry.guard_storage}
            secret = self.secret
        secret = secret or self.saved_mail_secret(profile)
        if not secret:
            return {'state': 'idle', 'message': 'Подключите почту заново. Пароль IMAP недоступен.'}
        if self.mail_cancel.is_set():
            return self.mail_status
        profile['period'] = profile['period'] or web_mail.previous_year()
        result = web_mail.synchronize(profile, secret, self.data, storage, self.lock, self.mail_cancel,
                                      import_lock=self.import_lock, stage=self.mail_stage, **options)
        return {'state': 'error' if result.issues else 'done',
                'message': f'Новых писем: {result.imported}. Уже в реестре: {result.skipped}.',
                'issues': result.issues[:10]}

    def maintenance_loop(self):
        while not self.stop.is_set():
            try:
                with self.import_lock, self.lock:
                    if not self.updates.maintenance:
                        with self.register() as register:
                            self.cleanup_uploads()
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
        if self.scan_worker is not None:
            self.scan_worker.join()
        if self.ocr_worker is not None:
            self.ocr_worker.join()
        self.updates.close()
        if self.worker is not None:
            self.worker.join()
        if self.maintenance is not None:
            self.maintenance.join()
        if self.registry is not None:
            self.registry.close()

    def saved_mail_secret(self, profile):
        try:
            return mail_password(self.registry.identity, profile)
        except (OSError, RuntimeError):
            return None


class Handler(BaseHTTPRequestHandler):
    timeout = 45

    def handle(self):
        try:
            super().handle()
        except CLIENT_ERRORS:
            pass
        except ssl.SSLError as error:
            LOG.debug('Ошибка TLS в соединении с клиентом: %s', error)

    def log_message(self, fmt, *args):
        pass

    def allowed(self):
        host = self.headers.get('Host')
        origin = self.headers.get('Origin')
        return host in self.server.hosts and (origin is None or origin == f'{self.server.scheme}://{host}')

    def reply(self, body, mime, status=200, *, disposition=None, frameable=False):
        with suppress(*CLIENT_ERRORS):
            self.reply_headers(len(body), mime, status, disposition=disposition, frameable=frameable)
            self.wfile.write(body)

    def reply_headers(self, length, mime, status=200, *, disposition=None, frameable=False):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(length))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        ancestors = "'self'" if frameable else "'none'"
        self.send_header('Content-Security-Policy', f"default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors {ancestors}")
        if cookie := getattr(self, 'session_cookie', None):
            self.send_header('Set-Cookie', cookie)
        if disposition:
            self.send_header('Content-Disposition', disposition)
        self.end_headers()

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
            if self.operator and self.operator.needs_profile and not public and not (
                    self.command == 'POST' and path == '/api/account/profile'):
                self.json({'error': 'Заполните ФИО перед началом работы'}, 403)
                return
            if self.command == 'GET' and path in {'/api/session', '/api/update-status'}:
                action(path)
                return
            with self.server.updates.request() as admitted:
                if admitted:
                    action(path)
                else:
                    self.json({'error': 'Сервер обновляется. Текущие операции завершаются.'}, 503)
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
        except ClientDisconnected:
            return
        except (ValueError, OSError) as error:
            self.json({'error': str(error)}, 400)
        except sqlite3.Error:
            self.json({'error': 'База реестра недоступна. Проверьте подключение диска.'}, 503)
        except Exception as error:
            log_application_error('Ошибка приложения', error)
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
                if not self.server.local_setup or self.client_address[0] != '127.0.0.1':
                    raise PermissionError('Первоначальная настройка доступна только на компьютере сервера')
                self.server.initialize_registry()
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
            self.json({'app': 'bonit-report-intake', 'version': __version__,
                       'maintenance': self.server.updates.maintenance, 'instance_id': self.server.instance_id})
            return
        if path in ASSETS:
            name, mime = ASSETS[path]
            frameable = name == 'index.html' and self.headers.get('Sec-Fetch-Dest') == 'iframe'
            if name == 'index.html' and not frameable:
                name = 'workspace.html'
            self.reply((STATIC / name).read_bytes(), mime if path == '/favicon.ico' else mime + '; charset=utf-8',
                       frameable=frameable)
            return
        if path == '/api/session':
            self.json({'user': self.operator.name if self.operator else None, 'version': __version__,
                       'full_name': self.operator.full_name if self.operator else '',
                       'needs_profile': bool(self.operator and self.operator.needs_profile),
                       'instance_id': self.server.instance_id,
                       'setup': self.operator is None and self.server.local_setup and self.server.access.needs_setup()})
            return
        if path == '/api/update-status':
            self.json(self.server.updates.status(self.operator.admin))
            return
        if path in {'/api/admin/users', '/api/admin/network', '/api/admin/diagnostics'}:
            self.require_admin()
            if path == '/api/admin/users':
                self.json(self.server.access.users())
            elif path == '/api/admin/network':
                active = web_config.read(self.server.data / web_config.ACTIVE)
                pending = web_config.read(self.server.data / web_config.PENDING)
                self.json({'active': active, 'pending': pending, 'address': web_config.address(pending or active),
                           'error': web_config.read(self.server.data / web_config.ERROR).get('message', ''),
                           'can_restart': self.server.can_restart, 'native_picker': self.native_folder_picker()})
            else:
                self.json({'mail': self.server.mail_status, 'storage': self.server.storage_status,
                           'timings': dict(self.server.mail_timings)})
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
            elif path in ('/api/scans', '/api/scans/register'):
                include_register = path == '/api/scans/register'
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True) if include_register else {}
                response = web_scans.listing(register, include_register=include_register,
                                             register_period=query.get('year', [None])[0])
            elif match := re.fullmatch(r'/api/farms/(20[0-9]{2})', path):
                response = farms.report(register, match[1])
            elif match := re.fullmatch(r'/api/farms/file/([a-f0-9]{32})', path):
                response = farms.choices(register, match[1])
            elif match := re.fullmatch(r'/api/farms/activities/([0-9]{1,10})', path):
                self.require_admin()
                response = farms.activities(register.db, int(match[1]))
            elif match := re.fullmatch(r'/api/farms/suggestions/([0-9]{1,10})', path):
                self.require_admin()
                response = farms.plan_suggestions(register.db, int(match[1]))
            elif path == '/api/completeness':
                response = {'periods': web_completeness.periods()}
            elif match := re.fullmatch(r'/api/completeness/(20[0-9]{2})', path):
                response = web_completeness.matrix(register.db, self.operator, match[1])
            elif match := re.fullmatch(r'/api/completeness/(20[0-9]{2})/([0-9]{2,3})', path):
                period, region = match.groups()
                if region not in REGIONS or not self.operator.sees(region):
                    raise LookupError('Регион не найден')
                response = web_completeness.region_files(register.db, region, period)
            elif path == '/api/catalog':
                response = {'kinds': KINDS, 'report_forms': REPORT_FORMS,
                            'regions': {code: name for code, name in REGIONS.items()
                            if self.operator.sees(code)}, 'admin': self.operator.admin, 'can_triage': self.operator.sees(''),
                            'default_period': web_mail.previous_year(), 'periods': web_completeness.periods()}
            elif path == '/api/settings':
                self.require_admin()
                profile = web_mail.profile_settings(register)
                response = {key: profile.get(key, '') for key in ('folder', 'folder_key', 'descendants', 'period')}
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
                response = detail(register, match[1], include_audit=self.operator.admin)
            else:
                raise LookupError('Страница не найдена')
        self.json(response)

    def download_file(self, ident, source):
        with self.server.lock, self.server.register(self.operator) as register:
            row = register.file(ident)
            self.require_letter(register, row['email_id'])
            if row['state'] != 'stored':
                raise ValueError(row['issue'] or 'Файл недоступен в хранилище')
            if not source and (row['size'] > MAX_EMAIL or row['file_format'] != '.pdf'):
                raise ValueError('Просмотр доступен для PDF до 80 МиБ')
            storage = register.storage
        with self.server.temporary_capacity(row['size']), tempfile.TemporaryFile(dir=self.server.data) as checked:
            self.copy_download(row, storage, checked)
            if not source:
                if checked.read(5) != b'%PDF-':
                    raise ValueError('Файл не является PDF')
                checked.seek(0)
            with self.server.lock, self.server.register(self.operator) as register:
                if self.server.access.operator(self.token) != self.operator:
                    raise PermissionError('Войдите под действующей учётной записью оператора')
                self.require_letter(register, row['email_id'])
            self.send_download(row, source, checked)

    def copy_download(self, row, storage, checked):
        unavailable = 'Хранилище недоступно. Проверьте подключение и повторите.'
        def problem(state, message):
            with self.server.lock, self.server.register(self.operator) as register:
                if register.storage == storage:
                    register.record_download_problem(row, state, message)
            LOG.warning('Проверка файла %s: %s', row['id'], state)
            raise ValueError(message)

        with self.server.lock, self.server.register(self.operator) as register:
            if register.storage != storage:
                raise ValueError('Папка документов изменилась. Повторите скачивание.')
            try:
                register.verify_storage()
            except (OSError, ValueError):
                problem('unavailable', unavailable)
            try:
                stream = register.file_path(row).open('rb')
            except FileNotFoundError:
                problem('missing', MISSING_FILE)
            except (OSError, ValueError):
                problem('unavailable', unavailable)
        hasher = hashlib.sha256()
        size = 0
        with stream:
            while size <= row['size']:
                try:
                    chunk = stream.read(min(CHUNK, row['size'] + 1 - size))
                except OSError:
                    problem('unavailable', unavailable)
                if not chunk:
                    break
                size += len(chunk)
                hasher.update(chunk)
                if size <= row['size']:
                    checked.write(chunk)
        if size != row['size'] or hasher.hexdigest() != row['sha256']:
            problem('conflict', INTEGRITY_ISSUE)
        checked.seek(0)

    def send_download(self, row, source, checked):
        mime, mode = ('application/octet-stream', 'attachment') if source else ('application/pdf', 'inline')
        with suppress(*CLIENT_ERRORS):
            self.reply_headers(row['size'], mime, disposition=f"{mode}; filename*=UTF-8''{quote(row['name'])}")
            try:
                while chunk := checked.read(CHUNK):
                    self.wfile.write(chunk)
            except CLIENT_ERRORS:
                return
            except OSError as error:
                log_application_error('Не удалось завершить отправку проверенной копии', error)

    def read_request_body(self, size):
        try:
            return self.rfile.read(size)
        except CLIENT_ERRORS as error:
            raise ClientDisconnected from error

    def length(self, maximum):
        value = self.headers.get('Content-Length', '')
        if not value.isascii() or not value.isdecimal() or len(value) > 12 or int(value) > maximum:
            raise ValueError('Тело запроса отсутствует или превышает допустимый размер')
        return int(value)

    def post(self, path):
        if self.headers.get('X-Bonit-Request') != 'workspace':
            self.json({'error': 'Недопустимый источник запроса'}, 403)
            return
        if path in ('/api/breeding/import','/api/breeding/preview'):
            self.require_admin()
            with self.server.import_lock:
                content = self.read_request_body(self.length(24 * 1024**2))
                entries = breeding.parse_book(content)
                with self.server.lock, self.server.register(self.operator) as register:
                    digest = hashlib.sha256(content).hexdigest()
                    if path.endswith('/preview'):
                        result = breeding.preview(register, digest, entries)
                    else:
                        previous = register.db.execute('SELECT max(id) FROM breeding_imports').fetchone()[0] or 0
                        if self.headers.get('X-Bonit-Previous', str(previous)) != str(previous):
                            raise ValueError('Версия племрегистра изменилась. Выберите книгу ещё раз.')
                        result = breeding.import_book(register, digest, entries)
            self.json(result)
            return
        upload = re.fullmatch(r'/api/(eml|letters/([a-f0-9]{32})/upload(?:/(\d{1,12}))?)', path)
        if upload:
            self.upload(upload[2], int(upload[3]) if upload[3] else None)
            return
        try:
            limit = 4 * 1024**2 if re.fullmatch(r'/api/farms/20[0-9]{2}/xlsx', path) else 64 * 1024
            data = json.loads(self.read_request_body(self.length(limit)))
        except (ValueError, UnicodeError) as error:
            raise ValueError('Не удалось прочитать параметры запроса') from error
        if not isinstance(data, dict):
            raise ValueError('Ожидался объект настроек')
        if path == '/api/login':
            self.login(data)
            return
        if path == '/api/account/profile':
            with self.server.login_lock:
                actor = self.server.access.operator(self.token)
                if actor is None:
                    raise PermissionError('Войдите под своей учётной записью')
                self.server.access.set_full_name(actor.name, data.get('full_name'))
            self.json({'ok': True})
            return
        if path == '/api/account/password':
            with self.server.login_lock:
                self.server.access.change_password(self.operator.name, data.get('current'), data.get('password'))
            self.json({'ok': True})
            return
        if path.startswith('/api/admin/'):
            self.require_admin()
            if path.startswith('/api/admin/update/'):
                self.update_action(path, data)
                return
            self.admin_action(path, data)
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
        guard = self.server.import_lock if path.endswith('/file') and data.get('operation') == 'retry' else nullcontext()
        with guard, self.server.lock, self.server.register(self.operator) as register:
            if path == '/api/scans':
                response = web_scans.change(register, data)
            elif match := re.fullmatch(r'/api/files/([a-f0-9]{32})/retry-ocr',path):
                file = register.file(match[1])
                self.require_letter(register, file['email_id'])
                if not ocr.engine():
                    raise ValueError('Распознавание недоступно на сервере')
                response = ocr.retry(register, match[1])
            elif path == '/api/farms':
                response = farms.change(register, data)
            elif match := re.fullmatch(r'/api/farms/(20[0-9]{2})/xlsx', path):
                report = farms.report(register, match[1])
                if data.get('snapshot') != report['snapshot']:
                    raise ValueError('Отчёт изменился. Проверьте обновлённый список и повторите выгрузку.')
                content = farms.workbook(report, data.get('ids'))
                self.reply(content, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                           disposition=f'attachment; filename="Bonit-{match[1]}.xlsx"')
                return
            elif path == '/api/mail-check':
                self.server.request_mail_check(web_mail.profile_settings(register))
                response = {'ok': True}
            elif path == '/api/mail-disconnect':
                self.require_admin()
                response = self.disconnect_mail(register)
            elif path == '/api/settings':
                self.require_admin()
                response = self.save_settings(register, data)
            elif path == '/api/region-folder':
                self.require_admin()
                if self.server.mail_busy or self.server.uploading_letters:
                    raise ValueError('Изменение общей папки доступно между партиями импорта')
                register.choose_region_folder(str(data.get('region', '')), str(data.get('folder', '')))
                response = {'ok': True}
            elif path == '/api/registry-backup':
                self.require_admin()
                response = {'name': 'Резервные копии/' + publish_snapshot(register)}
            elif match := re.fullmatch(r'/api/completeness/(20[0-9]{2})/([0-9]{2,3})', path):
                period, region = match.groups()
                if region not in REGIONS or not self.operator.sees(region):
                    raise LookupError('Регион не найден')
                response = web_completeness.set_online_receipt(
                    register.db, region, period, data.get('form_code'), data.get('received'))
            elif match := re.fullmatch(r'/api/letters/([a-f0-9]{32})/(region|information|complete|link|file|batch)', path):
                self.require_letter(register, match[1])
                response = self.update(register, match[1], match[2], data)
            else:
                raise LookupError('Действие не найдено')
        self.json(response)

    def admin_action(self, path, data):
        if path == '/api/admin/network':
            with self.server.lock:
                active = web_config.read(self.server.data / web_config.ACTIVE)
                config = web_config.candidate(data, active, self.server.server_port)
                web_config.write(self.server.data / web_config.PENDING, config)
                (self.server.data / web_config.ERROR).unlink(missing_ok=True)
            self.json({'address': web_config.address(config), 'can_restart': self.server.can_restart})
        elif path == '/api/admin/network-file':
            if not self.native_folder_picker():
                raise ValueError('Выбор файла Windows доступен на компьютере приложения')
            self.json({'selected': choose_windows_folder('', certificate=True)})
        elif path == '/api/admin/restart':
            with self.server.lock:
                if self.server.updates.installing:
                    raise ValueError('Дождитесь завершения обновления приложения.')
                if not self.server.can_restart or not (self.server.data / web_config.PENDING).is_file():
                    raise ValueError('Нет сохранённых параметров для перезапуска из приложения')
                if self.server.restart_requested:
                    self.json({'ok': True})
                    return
                self.server.restart_requested = True
            self.json({'ok': True})
            threading.Timer(0.25, self.server.shutdown).start()
        elif path == '/api/admin/users':
            with self.server.login_lock, self.server.lock, self.server.register(self.operator) as register:
                actor = self.server.access.operator(self.token)
                if actor is None or not actor.admin:
                    raise PermissionError('Войдите под действующей учётной записью администратора')
                login = self.server.access.save_user(data, REGIONS)
                with register.db:
                    register.audit('Обновлена учётная запись', login, {})
            self.json({'ok': True})
        elif path == '/api/admin/storage-check':
            with self.server.lock, self.server.register() as register:
                report = check_storage(data.get('path'), register.identity)
            self.json(report)
        else:
            raise LookupError('Действие не найдено')

    def update_action(self, path, data):
        manager = self.server.updates
        with self.server.login_lock:
            actor = self.server.access.operator(self.token)
            if actor is None or not actor.admin:
                raise PermissionError('Войдите под действующей учётной записью администратора')
            if path == '/api/admin/update/check':
                manager.check()
            elif path == '/api/admin/update/channel':
                manager.select_channel(data.get('channel'))
            elif path == '/api/admin/update/later':
                manager.later(data.get('version'))
            elif path == '/api/admin/update/install':
                manager.install(data.get('version'))
            else:
                raise LookupError('Действие не найдено')
        self.json(manager.status(True))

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

    def upload(self, ident, link):
        if not ident:
            self.require_admin()
        encoded_name = self.headers.get('X-File-Name', '')
        original = unquote(encoded_name, errors='strict')
        relative = self.headers.get('X-Relative-Path')
        if relative is not None:
            if not ident or len(relative) > 24576:
                raise ValueError('Недопустимый относительный путь загружаемого файла')
            relative = upload_relative_path(unquote(relative, errors='strict'), original)
        else:
            original = original.replace(chr(92), '/').rsplit('/', 1)[-1]
            original = ''.join(char for char in original if ord(char) >= 32 and ord(char) != 127).strip()
        if not original or not ident and not original.lower().endswith('.eml'):
            raise ValueError('Выберите файл письма в формате EML' if not ident else 'Укажите имя файла')
        remaining = self.length(MAX_FILE if ident else MAX_EMAIL)
        with self.server.lock, self.server.register(self.operator) as register:
            self.authorize_upload(register, ident, link)
        with self.server.temporary_capacity(remaining), self.server.upload_directory() as directory:
            path = directory / 'upload'
            with path.open('wb') as stream:
                while remaining:
                    chunk = self.read_request_body(min(remaining, CHUNK))
                    if not chunk:
                        raise ClientDisconnected
                    stream.write(chunk)
                    remaining -= len(chunk)
            with self.server.import_lock:
                if ident:
                    response = self.add_uploaded_file(ident, link, path, original, relative)
                else:
                    with self.server.lock, self.server.register(self.operator) as register:
                        self.authorize_upload(register, ident, link)
                        profile = web_mail.profile_settings(register)
                        response = {'id': register.import_eml(path, period=profile['period'] or web_mail.previous_year())}
        self.json(response)

    def authorize_upload(self, register, ident, link):
        actor = self.server.access.operator(self.token)
        if actor is None or actor != self.operator:
            raise PermissionError('Войдите под действующей учётной записью оператора')
        if not ident:
            self.require_admin()
            return None
        self.require_letter(register, ident)
        mail = register.db.execute('SELECT * FROM emails WHERE id=?', (ident,)).fetchone()
        if not mail['parsed']:
            raise ValueError(register.import_issue(mail)
                             or 'Дождитесь окончания первоначального импорта письма')
        if link is not None and not register.db.execute(
            "SELECT 1 FROM links WHERE id=? AND email_id=? AND status<>'ignored'", (link, ident)
        ).fetchone():
            raise ValueError('Эта ссылка закрыта или принадлежит другому письму')
        return mail

    def add_uploaded_file(self, ident, link, path, original, relative):
        with self.server.lock, self.server.register(self.operator) as register:
            mail = self.authorize_upload(register, ident, link)
            self.server.uploading_letters.add(ident)
        try:
            with self.server.register(self.operator) as register:
                file_id = register.add_manual(ident, path, link, name=original, relative_name=relative)
                row = register.file(file_id)
                return {'id': ident, 'file_id': file_id, 'issue': row['issue'] or row['archive_issue']}
        finally:
            with self.server.lock:
                try:
                    with self.server.register(self.operator) as register, register.db:
                        current = register.db.execute('SELECT revision FROM emails WHERE id=?', (ident,)).fetchone()[0]
                        if mail['revision'] != current:
                            register.db.execute('UPDATE web_letters SET completed=0 WHERE email_id=?', (ident,))
                            if link is not None:
                                register.db.execute('DELETE FROM web_link_confirmations WHERE link_id=?', (link,))
                finally:
                    self.server.uploading_letters.discard(ident)

    def save_settings(self, register, data):
        profile = web_mail.profile_settings(register)
        profile['folder'] = str(data.get('folder', profile['folder'])).strip()
        folder_key = str(data.get('folder_key', profile.get('folder_key', '')))
        profile['period'] = str(data.get('period') or profile['period'] or web_mail.previous_year()).strip()
        profile['minutes'] = 0
        profile['descendants'] = bool(data.get('descendants', profile['descendants']))
        validate_report_year(profile['period'])
        if len(profile['folder']) > 1024 or (folder_key and not re.fullmatch(r'(?:[a-f0-9]{2}){1,1024}', folder_key)):
            raise ValueError('Выберите папку в списке почты')
        if self.server.mail_busy or self.server.uploading_letters:
            raise ValueError('Дождитесь окончания проверки почты или загрузки файлов перед изменением настроек')
        storage = str(data.get('storage', register.storage)).strip()
        if not storage or not Path(storage).expanduser().is_absolute():
            raise ValueError('Укажите абсолютный путь к папке на сервере')
        directory = str(data.get('database', self.server.registry.database.parent)).strip()
        self.server.registry.configure(register, profile, storage, directory, folder_key)
        self.server.mail_revision += 1
        self.server.mail_status = self.server.mail_connection_state(profile)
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
            if self.server.mail_busy or revision != self.server.mail_revision:
                raise ValueError('Дождитесь окончания проверки почты или обновите настройки подключения.')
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
            self.server.mail_status = self.server.mail_connection_state(profile)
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
        self.server.mail_cancel.set()
        self.server.mail_revision += 1
        self.server.mail_status = {'state': 'idle', 'message': 'Почта отключена.'}
        return {'ok': True}

    def complete_letter(self, register, letter):
        ident = letter['id']
        if not letter['parsed']:
            raise ValueError('Дождитесь обработки письма')
        if not letter['region'] or not letter['period'] or letter['region_conflict']:
            raise ValueError('Уточните регион и отчётный год письма')
        if letter['layout_pending']:
            raise ValueError(letter['layout_issue'] or 'Письмо ожидает раскладки по папкам')
        if link_waiting(register, ident):
            raise ValueError('Подтвердите получение файлов по ссылкам')
        if any(row['state'] != 'stored' or row['archive_state'] in {'pending', 'issues'} for row in letter['files']):
            raise ValueError('Устраните ошибки у файлов письма')

        mail, files, _ = register.detail(ident, classify=False)
        documents = []
        pending = {row['id'] for row in letter['files'] if row['document'] and row['review'] == 'pending'}
        for row in files:
            if row['id'] in pending:
                key = register.file_key(row, mail)
                documents.append((row, key))
        register.verify_storage()
        for row in files:
            register.verify_saved_file(row)
        register.verify_storage()

        # Storage is already laid out. Only review decisions and their audit records are written here.
        with register.db:
            if not mail['region_confirmed']:
                register.db.execute('UPDATE emails SET region_confirmed=1,revision=revision+1 WHERE id=?', (ident,))
                register.audit('Подтверждён регион и период письма', ident,
                               {'было': [mail['region'], mail['period']], 'стало': [mail['region'], mail['period']]})
            for row, key in documents:
                register.record_acceptance(row, key)
            register.db.execute('''INSERT INTO web_letters VALUES (?,0,1) ON CONFLICT(email_id)
                DO UPDATE SET completed=1''', (ident,))
            register.audit('Письмо обработано', ident, {})

    def update(self, register, ident, action, data):
        if ident in self.server.uploading_letters:
            raise StaleRevision('Файл ещё загружается. Обновите карточку и повторите действие.')
        letter = detail(register, ident)
        response = {'ok': True}
        if action == 'complete' and letter['completed']:
            return response
        if not letter['parsed']:
            raise ValueError('Дождитесь окончания первоначального импорта письма')
        if data.get('revision') != letter['revision']:
            raise StaleRevision('Письмо изменилось. Откройте актуальную карточку и повторите действие.')
        if action == 'region':
            region = str(data.get('region', ''))
            if not self.operator.can_assign_region(region):
                raise PermissionError('Выберите один из закреплённых за вами регионов')
            if data.get('previous') != [letter['region'], letter['period']]:
                raise ValueError('Регион или год уже изменили. Загрузите актуальную карточку письма.')
            register.update_email(ident, region, str(data.get('period', '')), web=True)
            with register.db:
                scanner.refresh_selex(register, email_id=ident)
        elif action == 'information':
            with register.db:
                register.db.execute('''INSERT INTO web_letters VALUES (?,?,0) ON CONFLICT(email_id)
                    DO UPDATE SET informational=excluded.informational,completed=0''',
                                    (ident, bool(data.get('enabled'))))
                register.audit('Изменена отметка о письме', ident, {'информационное': bool(data.get('enabled'))})
        elif action == 'complete':
            self.complete_letter(register, letter)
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


def workspace_options(bind, hosts, accounts_path, cert, key, *, managed=False):
    tls = None
    if cert and key:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key, password=lambda: '')
    elif cert or key:
        raise ValueError('Укажите сертификат и ключ TLS вместе')
    if bind != '127.0.0.1' and not (tls and (accounts_path or managed) and hosts):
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
    with process_lock(data), diagnostics(data):
        with Workspace(args.port, data, args.storage, **options) as server:
            print(f'Приём отчётности: {server.scheme}://{(args.host or [args.bind])[0]}:{server.server_port}', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
