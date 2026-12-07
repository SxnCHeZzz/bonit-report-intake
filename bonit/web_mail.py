"""Incremental IMAP import for the browser workspace."""

import hashlib
import imaplib
import re
import time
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


HISTORY_SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_history (
    id INTEGER PRIMARY KEY CHECK(id=1), first TEXT NOT NULL, last TEXT NOT NULL,
    started INTEGER NOT NULL, state TEXT NOT NULL, finished INTEGER
);
CREATE TABLE IF NOT EXISTS web_history_items (
    folder TEXT NOT NULL, epoch TEXT NOT NULL, uid INTEGER NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(folder, epoch, uid)
);
CREATE TABLE IF NOT EXISTS web_mail_retry (
    folder TEXT NOT NULL, epoch TEXT NOT NULL, uid INTEGER NOT NULL,
    attempted INTEGER NOT NULL, PRIMARY KEY(folder, epoch, uid)
);
'''
BATCH = 8


def history_status(db):
    job = db.execute('SELECT first,last,started,state,finished FROM web_history').fetchone()
    if job is None:
        return None
    status = dict(job)
    counts = dict(db.execute('SELECT outcome,count(*) FROM web_history_items GROUP BY outcome').fetchall())
    status.update(found=None if job['state'] == 'search' else sum(counts.values()),
                  imported=counts.get('imported', 0), skipped=counts.get('skipped', 0),
                  errors=counts.get('error', 0), remaining=counts.get('pending', 0))
    return status


def start_history(db, period, now):
    with db:
        db.execute('DELETE FROM web_history_items')
        db.execute('INSERT OR REPLACE INTO web_history(id,first,last,started,state) VALUES (1,?,?,?,?)',
                   (period[0].isoformat(), (period[1]-timedelta(days=1)).isoformat(), now, 'search'))


def synchronize(profile, secret, data, storage, lock, stop, *, history=None, job=None,
                limit=None, stage=None, import_lock=None, **registry):
    account = f"{profile['host']}:{profile['port']}:{profile['login'].lower()}"
    key = hashlib.sha256(account.encode()).hexdigest()[:20]
    imported = 0
    issues = []
    with imap.connection(profile, secret) as client:
        response = client.list_mailboxes()
        folders = list(imap.folders(response, profile['folder'], profile['descendants'],
                                   folder_key=profile.get('folder_key', '')))
        if job and not folders:
            raise ValueError('Выбранная почтовая папка недоступна')
        for folder, label in folders:
            if stop.is_set():
                break
            try:
                imported += sync_folder(client, folder, key, profile, data, storage, lock, stop, issues,
                                        history=history, job=job, limit=limit, stage=stage,
                                        import_lock=import_lock, **registry)
            except FolderInterrupted as error:
                imported += error.imported
                issues.append(str(error))
                break
            except (OSError, ValueError, RuntimeError, imaplib.IMAP4.error) as error:
                issues.append(f'{label} — {error}')
                if isinstance(error, imaplib.IMAP4.abort):
                    break
    return imported, issues


def sync_folder(client, folder, key, profile, data, storage, lock, stop, issues, *,
                history=None, job=None, limit=None, stage=None, import_lock=None, **registry):
    report = stage or (lambda _: None)
    report('Поиск писем')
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
    discovered = set()
    if job != 'run':
        criteria = (('UID', f'{last_uid + 1}:*') if history is None else
                    ('SINCE', imap_date(history[0]), 'BEFORE', imap_date(history[1])))
        status, answer = client.uid('SEARCH', None, *criteria)
        if status != 'OK' or not answer or answer[0] is None:
            raise RuntimeError('Почтовый сервер не вернул результаты поиска')
        discovered = {int(uid) for uid in answer[0].split() if uid.isdigit() and (history or int(uid) > last_uid)}
    origin_prefix = f'{prefix}:{epoch}:'
    with lock, closing(Register(data, storage, **registry)) as register, register.db:
        pending = queue_items(register.db, prefix, epoch, origin_prefix, discovered, last_uid,
                              history=history, job=job, limit=limit)
    if not pending:
        return 0
    imported = 0
    with closing(Register(data, storage, **registry)) as register:
        for number in pending:
            if stop.is_set():
                break
            origin = origin_prefix + str(number)
            if job == 'run' and register.db.execute("""SELECT 1 FROM email_sources s JOIN emails e ON e.id=s.email_id
                    WHERE s.origin=? AND e.parsed=1""", (origin,)).fetchone():
                finish_item(register.db, prefix, epoch, number, 'skipped')
                continue
            try:
                report('Скачивание письма и вложений')
                raw, received = fetch_message(client, str(number), stop)
            except (OSError, imaplib.IMAP4.abort) as error:
                raise FolderInterrupted(imported) from error
            except ValueError as error:
                issues.append(f'Письмо {number} — {error}')
                record_failure(register.db, prefix, epoch, number, job)
                continue
            if stop.is_set():
                break
            try:
                report('Ожидание записи')
                with (import_lock or lock):
                    report('Разбор письма')
                    register.refresh_stage_size()
                    register.ingest(raw, origin, received=received, period=profile['period'], progress=report)
            except (OSError, ValueError) as error:
                issues.append(f'Письмо {number} — {error}')
                record_failure(register.db, prefix, epoch, number, job)
                continue
            report('Запись результата')
            if job == 'run':
                finish_item(register.db, prefix, epoch, number, 'imported')
            with register.db:
                register.db.execute('DELETE FROM web_mail_queue WHERE folder=? AND epoch=? AND uid=?',
                                    (prefix, epoch, number))
                register.db.execute('DELETE FROM web_mail_retry WHERE folder=? AND epoch=? AND uid=?',
                                    (prefix, epoch, number))
            imported += 1
    return imported


def queue_items(db, prefix, epoch, origin_prefix, discovered, last_uid, *, history, job, limit):
    if job == 'search':
        db.executemany('INSERT OR IGNORE INTO web_history_items(folder,epoch,uid) VALUES (?,?,?)',
                       ((prefix, epoch, uid) for uid in discovered))
        db.execute("""UPDATE web_history_items SET outcome='skipped' WHERE folder=? AND epoch=?
            AND outcome='pending' AND EXISTS (SELECT 1 FROM email_sources s JOIN emails e ON e.id=s.email_id
               WHERE s.origin=? || web_history_items.uid AND e.parsed=1)""", (prefix, epoch, origin_prefix))
        return []
    if job == 'run':
        return [row['uid'] for row in db.execute("""SELECT uid FROM web_history_items
            WHERE folder=? AND epoch=? AND outcome='pending' ORDER BY uid LIMIT ?""",
            (prefix, epoch, limit or -1))]
    db.executemany('INSERT OR IGNORE INTO web_mail_queue VALUES (?,?,?)',
                   ((prefix, epoch, uid) for uid in discovered))
    if history is None and discovered:
        db.execute('UPDATE web_mail_cursor SET last_uid=? WHERE folder=?', (max(discovered), prefix))
    db.execute("""DELETE FROM web_mail_queue WHERE folder=? AND epoch=? AND EXISTS (
        SELECT 1 FROM email_sources s JOIN emails e ON e.id=s.email_id
        WHERE s.origin=? || web_mail_queue.uid AND e.parsed=1)""", (prefix, epoch, origin_prefix))
    return [row['uid'] for row in db.execute("""SELECT q.uid FROM web_mail_queue q
        LEFT JOIN web_mail_retry r ON (r.folder,r.epoch,r.uid)=(q.folder,q.epoch,q.uid)
        WHERE q.folder=? AND q.epoch=? ORDER BY q.uid>? DESC,COALESCE(r.attempted,0),q.uid""",
        (prefix, epoch, last_uid)) if history is None or row['uid'] in discovered][:limit]


def record_failure(db, folder, epoch, uid, job):
    if job == 'run':
        finish_item(db, folder, epoch, uid, 'error')
    else:
        with db:
            db.execute('INSERT OR REPLACE INTO web_mail_retry VALUES (?,?,?,?)',
                       (folder, epoch, uid, time.time_ns()))


def finish_item(db, folder, epoch, uid, outcome):
    with db:
        db.execute('UPDATE web_history_items SET outcome=? WHERE folder=? AND epoch=? AND uid=?',
                   (outcome, folder, epoch, uid))


def fetch_message(client, uid, stop):
    status, meta = client.uid('FETCH', uid, '(UID RFC822.SIZE INTERNALDATE)')
    header = next((piece for piece in meta or () if isinstance(piece, bytes)
                   and imap.matches_uid(piece, uid) and b'RFC822.SIZE' in piece), b'')
    size = re.search(rb'RFC822.SIZE (\d+)', header)
    received = re.search(rb'INTERNALDATE "([^"]+)"', header)
    if status != 'OK' or size is None or int(size[1]) > MAX_EMAIL:
        raise ValueError('Письмо недоступно или превышает лимит')
    return imap.read_message(client, uid, int(size[1]), stop), received[1].decode() if received else ''
