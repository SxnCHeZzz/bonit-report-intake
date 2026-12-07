import base64
import errno
import hashlib
import imaplib
import logging
import re
import socket
import ssl
import sys
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from secrets import token_hex
from time import monotonic

from .model import MAX_EMAIL


LOG = logging.getLogger('bonit.imap')
LOG.propagate = False
LOG.addHandler(logging.NullHandler())
LOG.setLevel(logging.INFO)

STAGE_LABELS = {'credentials': 'проверка данных входа', 'connect': 'поиск сервера и подключение',
                'tls_config': 'подготовка проверки сертификата',
                'tls': 'защищённое соединение', 'greeting': 'ответ сервера IMAP',
                'login': 'вход в почту', 'list': 'получение списка папок', 'scan': 'проверка папки'}
ERROR_MESSAGES = {
    'dns': 'Не удалось найти сервер IMAP. Проверьте его адрес и настройки DNS.',
    'network': 'Не удалось установить или удержать связь с сервером IMAP. Проверьте сеть, адрес и порт.',
    'certificate': 'Не удалось подтвердить сертификат сервера IMAP. Проверьте имя сервера, дату и доверенные сертификаты системы.',
    'tls': 'Не удалось установить защищённое соединение с сервером IMAP. Проверьте адрес и порт SSL/TLS.',
    'auth': 'Сервер отклонил вход. Проверьте полный адрес почты, пароль приложения и разрешение доступа по IMAP.',
    'login_disabled': 'Сервер IMAP запретил вход по паролю. Проверьте разрешение на использование паролей приложений.',
    'imap': 'Служба IMAP недоступна или вернула ошибку',
    'credentials': 'Проверьте логин и пароль приложения. В данных входа есть неподдерживаемые символы или пустое значение.',
}
IMAP_ERRORS = (OSError, EOFError, imaplib.IMAP4.error)


class IMAPFailure(RuntimeError):
    def __init__(self, kind, stage):
        self.kind = kind
        self.stage = stage
        if kind == 'timeout':
            message = f'Сервер IMAP не ответил вовремя. Этап — {STAGE_LABELS[stage]}.'
        elif kind == 'imap':
            message = f'{ERROR_MESSAGES[kind]}. Этап — {STAGE_LABELS[stage]}.'
        else:
            message = ERROR_MESSAGES[kind]
        super().__init__(message)

    @property
    def retryable(self):
        return self.kind in {'dns', 'network', 'timeout', 'imap'}


@contextmanager
def diagnostics(data):
    path = data / 'imap.log'
    handler = RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=2, encoding='utf-8', delay=True)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    LOG.addHandler(handler)
    try:
        yield
    finally:
        LOG.removeHandler(handler)
        handler.close()


def failure_kind(error, stage):
    # imaplib may wrap socket failures in IMAP4.abort. Only classify the underlying exception.
    if isinstance(error, imaplib.IMAP4.abort) and isinstance(error.__context__, OSError):
        error = error.__context__
    if isinstance(error, socket.gaierror):
        return 'dns'
    if isinstance(error, TimeoutError) or getattr(error, 'errno', None) == errno.ETIMEDOUT:
        return 'timeout'
    if isinstance(error, ssl.SSLCertVerificationError):
        return 'certificate'
    if isinstance(error, ssl.SSLError) or stage == 'tls_config':
        return 'tls'
    if isinstance(error, OSError):
        return 'network'
    if stage == 'login' and isinstance(error, imaplib.IMAP4.error) and not isinstance(error, imaplib.IMAP4.abort):
        detail = error.args[0] if error.args else ''
        if isinstance(detail, bytes):
            detail = detail.decode('ascii', 'replace')
        # A server reply may contain sensitive text. Keep only the locally defined category.
        detail = detail.upper()
        code = detail.partition(']')[0]
        if detail.startswith('LOGIN COMMAND ERROR:') or code in {'[UNAVAILABLE', '[SERVERBUG', '[CONTACTADMIN', '[LIMIT'}:
            return 'imap'
        if code in {'[PRIVACYREQUIRED', '[NOPERM'}:
            return 'login_disabled'
        return 'auth'
    return 'imap'


class Attempt:
    def __init__(self):
        self.id = token_hex(4)

    @contextmanager
    def stage(self, stage):
        start = monotonic()
        LOG.info('imap=%s stage=%s result=start', self.id, stage)
        try:
            yield
        except IMAPFailure as error:
            self.failed(error, start)
            raise
        except IMAP_ERRORS as error:
            failure = IMAPFailure(failure_kind(error, stage), stage)
            self.failed(failure, start)
            raise failure from None
        LOG.info('imap=%s stage=%s result=ok duration_ms=%d', self.id, stage, (monotonic() - start) * 1000)

    def failed(self, failure, start):
        LOG.warning('imap=%s stage=%s result=error category=%s duration_ms=%d',
                    self.id, failure.stage, failure.kind, (monotonic() - start) * 1000)


class IMAPSession(imaplib.IMAP4_SSL):
    def __init__(self, host, port, context, attempt):
        self.attempt = attempt
        super().__init__(host, port, ssl_context=context, timeout=35)

    def _create_socket(self, timeout):
        self.debug = 0  # imaplib's wire transcript can include the LOGIN command and its arguments.
        with self.attempt.stage('connect'):
            sock = super(imaplib.IMAP4_SSL, self)._create_socket(timeout)
        with self.attempt.stage('tls'):
            try:
                return self.ssl_context.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise

    def _connect(self):
        with self.attempt.stage('greeting'):
            super()._connect()

    def list_mailboxes(self):
        with self.attempt.stage('list'):
            status, response = self.list()
            if status != 'OK':
                raise IMAPFailure('imap', 'list')
            return response


def decode_name(raw):
    def decode(match):
        if not match[1]:
            return b'&'
        data = match[1].replace(b',', b'/')
        return base64.b64decode(data + b'=' * (-len(data) % 4)).decode('utf-16-be').encode()
    return re.sub(rb'&([^-]*)-', decode, raw).decode('utf-8', 'replace')


def quoted(value):
    return b'"' + value.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'


def folder_entries(data):
    for line in data:
        if not isinstance(line, bytes):
            continue
        match = re.fullmatch(rb'\(([^)]*)\) ("(?:\\.|[^"\\])*"|NIL) (.+)', line)
        if not match:
            continue
        flags, delim, name = match.groups()
        if name.startswith(b'"'):
            name = re.sub(rb'\\(.)', rb'\1', name[1:-1])
        delim = re.sub(rb'\\(.)', rb'\1', delim[1:-1]) if delim != b'NIL' else b''
        parts = tuple(decode_name(part) for part in (name.split(delim) if delim else [name]))
        yield name, parts, b'\\NOSELECT' not in flags.upper() and b'\\NONEXISTENT' not in flags.upper()


def folders(data, selected, descendants, *, folder_key=''):
    entries = list(folder_entries(data))
    if folder_key:
        paths = {parts for raw, parts, selectable in entries if selectable and raw.hex() == folder_key}
    else:
        wanted = selected.casefold().strip().split('/')
        paths = {parts[:i] for _, parts, _ in entries for i, part in enumerate(parts, 1)
                 if (len(wanted) == 1 and part.casefold() == wanted[0]) or
                    [p.casefold() for p in parts[:i]] == wanted}
    if len(paths) != 1:
        raise ValueError(f'Папок с названием «{selected}» найдено: {len(paths)}. Можно указать полный путь через /')
    root = paths.pop()
    result = [(raw, '/'.join(path)) for raw, path, selectable in entries
              if selectable and (path == root or descendants and path[:len(root)] == root)]
    if not result:
        raise ValueError('В выбранном разделе нет доступных папок')
    return result


def tls_context():
    context = ssl.create_default_context()
    if sys.platform == 'darwin':
        paths = ssl.get_default_verify_paths()
        system_bundle = Path('/etc/ssl/cert.pem')
        if not (paths.cafile or paths.capath) and system_bundle.is_file():
            context.load_verify_locations(cafile=system_bundle.as_posix())
    return context


@contextmanager
def connection(profile, secret):
    attempt = Attempt()
    with attempt.stage('credentials'):
        login = profile['login']
        # imaplib LOGIN accepts ASCII quoted strings. Reject control characters before serialization.
        if not login.strip() or not secret.strip() or any(not ' ' <= char <= '~' for char in login + secret):
            raise IMAPFailure('credentials', 'credentials')
    with attempt.stage('tls_config'):
        context = tls_context()
    conn = IMAPSession(profile['host'], profile['port'], context, attempt)
    try:
        with attempt.stage('login'):
            if 'LOGINDISABLED' in conn.capabilities:
                raise IMAPFailure('login_disabled', 'login')
            # Older imaplib versions pass the login verbatim. imaplib quotes the password itself.
            try:
                conn.login(quoted(login.encode('ascii')), secret)
            except imaplib.IMAP4.error as error:
                if conn.state == 'AUTH':
                    # Newer Python versions refresh CAPABILITY after LOGIN succeeds.
                    raise IMAPFailure(failure_kind(error, 'greeting'), 'greeting') from None
                raise
        yield conn
    except BaseException:
        with suppress(*IMAP_ERRORS):
            conn.shutdown()
        raise
    else:
        with suppress(*IMAP_ERRORS):
            conn.logout()


def check(profile, secret):
    with connection(profile, secret) as client:
        selected = folders(client.list_mailboxes(), profile['folder'], profile['descendants'])
        return [name for _, name in selected]


@dataclass(frozen=True)
class ScanProgress:
    message: str
    done: int | None = None
    total: int | None = None


def select_epoch(client, folder):
    status, _ = client.select(quoted(folder), readonly=True)
    if status != 'OK':
        raise RuntimeError('Не удалось открыть выбранную папку в режиме чтения')
    _, values = client.response('UIDVALIDITY')
    if not values or not values[-1] or not values[-1].isdigit():
        raise RuntimeError('Сервер не сообщил UIDVALIDITY')
    return values[-1].decode()


def snapshot(client, folder):
    epoch = select_epoch(client, folder)
    status, result = client.uid('SEARCH', None, 'ALL')
    if status != 'OK':
        raise RuntimeError('Не удалось получить список писем')
    return epoch, (result[0] or b'').decode().split()


def matches_uid(metadata, uid):
    return re.search(rb'(?<![A-Z])UID ' + uid.encode('ascii') + rb'(?=[ )]|$)', metadata, re.I) is not None


def read_message(client, uid, size, stop):
    raw = bytearray()
    while len(raw) < size and not stop.is_set():
        offset = len(raw)
        requested = min(1024 * 1024, size - offset)
        status, payload = client.uid('FETCH', uid, f'(UID BODY.PEEK[]<{offset}.{requested}>)')
        response = None
        for index, piece in enumerate(payload or ()):
            if not isinstance(piece, tuple) or not re.search(
                rb'BODY\[\]<' + str(offset).encode() + rb'>', piece[0], re.I
            ):
                continue
            tail = payload[index + 1] if index + 1 < len(payload) else None
            if matches_uid(piece[0], uid) or (not re.search(rb'\bUID ', piece[0], re.I)
                    and isinstance(tail, bytes) and tail.startswith(b' ') and matches_uid(tail, uid)):
                response = piece
                break
        if status != 'OK' or response is None or len(response[1]) != requested:
            raise imaplib.IMAP4.abort(f'Неполный ответ при получении UID {uid}')
        raw.extend(response[1])
    return bytes(raw)


def synchronize(profile, secret, register, progress, stop):
    account = f"{profile['host']}:{profile['port']}:{profile['login'].lower()}"
    key = hashlib.sha256(account.encode()).hexdigest()[:20]
    progress(ScanProgress('Подключаемся к почте'))
    with connection(profile, secret) as client:
        selected = folders(client.list_mailboxes(), profile['folder'], profile['descendants'])

    received, oversized, pending = 0, 0, []
    inventory = []
    for index, (folder, label) in enumerate(selected, 1):
        if stop.is_set():
            return received, oversized, pending
        progress(ScanProgress(f'Считаем письма · папка {index} из {len(selected)}'))
        for attempt in range(3):
            try:
                with connection(profile, secret) as client:
                    epoch, uids = snapshot(client, folder)
                inventory.append((folder, label, epoch, uids))
                break
            except (imaplib.IMAP4.abort, OSError, IMAPFailure) as exc:
                retryable = not isinstance(exc, IMAPFailure) or exc.retryable
                if attempt == 2 or not retryable:
                    pending.append(f'{label}: не удалось получить список писем ({exc})')
                    break
                else:
                    stop.wait(attempt + 1)
            except RuntimeError as exc:
                pending.append(f'{label}: {exc}')
                break

    total = sum(len(uids) for _, _, _, uids in inventory)
    counted = len(inventory) == len(selected)
    checked = 0

    def send(message):
        progress(ScanProgress(message, checked if counted else None, total if counted else None))

    send('Начинаем проверку писем')
    for folder, label, epoch, uids in inventory:
        if stop.is_set():
            break
        prefix = f'imap:{key}:{folder.hex()}:{epoch}:'
        known = register.known_origins(prefix)
        todo = [uid for uid in uids if prefix + uid not in known]
        checked += len(uids) - len(todo)
        send(f'Проверяем · {label}')
        position = 0
        for attempt in range(3):
            if position == len(todo) or stop.is_set():
                break
            try:
                with connection(profile, secret) as client:
                    if select_epoch(client, folder) != epoch:
                        pending.append(f'{label}: папка изменилась во время проверки. Запустите её ещё раз.')
                        break
                    while position < len(todo) and not stop.is_set():
                        uid = todo[position]
                        status, meta = client.uid('FETCH', uid, '(UID RFC822.SIZE INTERNALDATE)')
                        header = next((piece for piece in (meta or ()) if isinstance(piece, bytes)
                                       and matches_uid(piece, uid) and b'RFC822.SIZE' in piece), None)
                        if status != 'OK' or header is None:
                            pending.append(f'{label} UID {uid}: письмо исчезло или недоступно')
                        else:
                            size = re.search(rb'RFC822.SIZE (\d+)', header)
                            date = re.search(rb'INTERNALDATE "([^"]+)"', header)
                            if not size or int(size[1]) > MAX_EMAIL:
                                oversized += 1
                                pending.append(f'{label} UID {uid}: письмо превышает лимит или нет размера')
                            else:
                                raw = read_message(client, uid, int(size[1]), stop)
                                if stop.is_set():
                                    break
                                send(f'Сохраняем письмо и файлы · {label}')
                                register.ingest(raw, prefix + uid, received=date[1].decode() if date else '',
                                                period=profile.get('period', ''))
                                received += 1
                        position += 1
                        checked += 1
                        send(f'Проверяем · {label}')
                break
            except (imaplib.IMAP4.abort, OSError, IMAPFailure) as exc:
                retryable = not isinstance(exc, IMAPFailure) or exc.retryable
                if attempt == 2 or not retryable:
                    pending.append(f'{label}: {exc}')
                    break
                else:
                    send(f'Восстанавливаем соединение · {label}')
                    stop.wait(attempt + 1)
            except RuntimeError as exc:
                pending.append(f'{label}: {exc}')
                break
    return received, oversized, pending
