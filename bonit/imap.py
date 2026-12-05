import base64
import hashlib
import imaplib
import re
import ssl
import sys
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .model import MAX_EMAIL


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
            context.load_verify_locations(cafile=str(system_bundle))
    return context


@contextmanager
def connection(profile, secret):
    conn = imaplib.IMAP4_SSL(profile['host'], profile['port'], ssl_context=tls_context(), timeout=35)
    try:
        # ASCII handles ordinary app passwords. Quoting also permits spaces in logins.
        conn.login(quoted(profile['login'].encode()), secret)
        yield conn
    finally:
        with suppress(imaplib.IMAP4.error, OSError):
            conn.logout()


def check(profile, secret):
    with connection(profile, secret) as client:
        status, response = client.list()
        if status != 'OK':
            raise RuntimeError('Не удалось получить список папок')
        selected = folders(response, profile['folder'], profile['descendants'])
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
        status, response = client.list()
        if status != 'OK':
            raise RuntimeError('Не удалось получить список папок')
        selected = folders(response, profile['folder'], profile['descendants'])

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
            except (imaplib.IMAP4.abort, OSError) as exc:
                if attempt == 2:
                    pending.append(f'{label}: не удалось получить список писем ({exc})')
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
            except (imaplib.IMAP4.abort, OSError) as exc:
                if attempt == 2:
                    pending.append(f'{label}: {exc}')
                else:
                    send(f'Восстанавливаем соединение · {label}')
                    stop.wait(attempt + 1)
            except RuntimeError as exc:
                pending.append(f'{label}: {exc}')
                break
    return received, oversized, pending
