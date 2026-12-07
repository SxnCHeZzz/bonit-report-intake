"""Incremental IMAP import for the browser workspace."""

import hashlib
import imaplib
import re
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta, timezone

from . import imap
from .model import MAX_EMAIL, Register

WEB_DEFAULTS = {'folder': '', 'minutes': 10, 'descendants': False}
IMAP_MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()


class FolderInterrupted(imaplib.IMAP4.abort):
    def __init__(self, imported):
        super().__init__('Соединение прервано. Оставшиеся письма сохранены в очереди.')
        self.imported = imported


def profile_settings(register):
    return register.profile(defaults=WEB_DEFAULTS)


def previous_year():
    return str(datetime.now(timezone(timedelta(hours=3))).year - 1)


def history_period(start, end):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first.isoformat() != start or last.isoformat() != end or first > last:
            raise ValueError
        exclusive_end = last + timedelta(days=1)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('Укажите обе даты. Дата начала должна быть не позже даты окончания.') from None
    return first, exclusive_end


def imap_date(value):
    return f'{value.day:02d}-{IMAP_MONTHS[value.month - 1]}-{value.year:04d}'


def list_folders(profile, secret):
    with ExitStack() as session:
        client = session.enter_context(imap.connection(profile, secret))
        response = client.list_mailboxes()
    return [{'key': raw.hex(), 'parts': parts, 'selectable': selectable}
            for raw, parts, selectable in imap.folder_entries(response)]


def synchronize(profile, secret, data, storage, lock, stop, *, history=None, **registry):
    account = f"{profile['host']}:{profile['port']}:{profile['login'].lower()}"
    key = hashlib.sha256(account.encode()).hexdigest()[:20]
    imported = 0
    issues = []
    with imap.connection(profile, secret) as client:
        response = client.list_mailboxes()
        for folder, label in imap.folders(response, profile['folder'], profile['descendants'],
                                          folder_key=profile.get('folder_key', '')):
            if stop.is_set():
                break
            try:
                if client is None:
                    client = session.enter_context(imap.connection(profile, secret))
                imported += sync_folder(client, folder, key, profile, data, storage, lock, stop, issues,
                                        history=history, **registry)
            except (OSError, ValueError, RuntimeError, imaplib.IMAP4.error) as error:
                issues.append(f'{label} — {error}')
                if isinstance(error, imaplib.IMAP4.abort):
                    if isinstance(error, FolderInterrupted):
                        imported += error.imported
                    session.close()
                    client = None
    return imported, issues


def sync_folder(client, folder, key, profile, data, storage, lock, stop, issues, *, history=None, **registry):
    epoch = imap.select_epoch(client, folder)
    prefix = f'imap:{key}:{folder.hex()}'
    with lock, closing(Register(data, storage, **registry)) as register, register.db:
        db = register.db
        cursor = db.execute('SELECT epoch, last_uid FROM web_mail_cursor WHERE folder=?', (prefix,)).fetchone()
        if cursor is None:
            _, values = client.response('UIDNEXT')
            if not values or not values[0] or not values[0].isdigit():
                raise RuntimeError('Почтовый сервер не сообщил UIDNEXT')
            last_uid = int(values[0]) - 1
            db.execute('INSERT INTO web_mail_cursor VALUES (?,?,?)', (prefix, epoch, last_uid))
            if history is None:
                return 0
        elif cursor['epoch'] != epoch:
            raise RuntimeError('Идентификаторы папки изменились. Требуется сверка с реестром')
        else:
            last_uid = cursor['last_uid']
    if history is None:
        criteria = ('UID', f'{last_uid + 1}:*')
    else:
        criteria = ('SINCE', imap_date(history[0]), 'BEFORE', imap_date(history[1]))
    status, answer = client.uid('SEARCH', None, *criteria)
    if status != 'OK' or not answer or answer[0] is None:
        raise RuntimeError('Не удалось найти письма за выбранный период' if history else 'Не удалось получить новые письма')
    discovered = {int(uid) for uid in answer[0].split() if uid.isdigit() and (history or int(uid) > last_uid)}
    origin_prefix = f'{prefix}:{epoch}:'
    with lock, closing(Register(data, storage, **registry)) as register, register.db:
        db = register.db
        db.executemany('INSERT OR IGNORE INTO web_mail_queue VALUES (?,?,?)',
                       ((prefix, epoch, uid) for uid in discovered))
        if history is None and discovered:
            db.execute('UPDATE web_mail_cursor SET last_uid=? WHERE folder=?', (max(discovered), prefix))
        db.execute("""DELETE FROM web_mail_queue WHERE folder=? AND epoch=? AND EXISTS (
            SELECT 1 FROM email_sources s JOIN emails e ON e.id=s.email_id
            WHERE s.origin=? || web_mail_queue.uid AND e.parsed=1)""", (prefix, epoch, origin_prefix))
        pending = [row['uid'] for row in db.execute(
            'SELECT uid FROM web_mail_queue WHERE folder=? AND epoch=? ORDER BY uid', (prefix, epoch))
            if history is None or row['uid'] in discovered]
    imported = 0
    for number in pending:
        if stop.is_set():
            break
        uid = str(number)
        try:
            status, meta = client.uid('FETCH', uid, '(UID RFC822.SIZE INTERNALDATE)')
        except (OSError, imaplib.IMAP4.abort) as error:
            raise FolderInterrupted(imported) from error
        header = next((piece for piece in meta or () if isinstance(piece, bytes)
                       and imap.matches_uid(piece, uid) and b'RFC822.SIZE' in piece), b'')
        size = re.search(rb'RFC822.SIZE (\d+)', header)
        date = re.search(rb'INTERNALDATE "([^"]+)"', header)
        if status != 'OK' or size is None or int(size[1]) > MAX_EMAIL:
            issues.append(f'Письмо {uid} недоступно или превышает лимит. Оставлено на повторную проверку.')
            continue
        try:
            raw = imap.read_message(client, uid, int(size[1]), stop)
        except (OSError, imaplib.IMAP4.abort) as error:
            raise FolderInterrupted(imported) from error
        if stop.is_set():
            break
        with lock, closing(Register(data, storage, **registry)) as register:
            if stop.is_set():
                break
            origin = origin_prefix + uid
            try:
                register.ingest(raw, origin, received=date[1].decode() if date else '', period=profile['period'])
            except (OSError, ValueError) as error:
                issues.append(f'Письмо {uid} — {error}')
                continue
            with register.db:
                register.db.execute('DELETE FROM web_mail_queue WHERE folder=? AND epoch=? AND uid=?',
                                    (prefix, epoch, number))
        imported += 1
    return imported
