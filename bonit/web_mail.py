"""On-demand IMAP import for the browser workspace."""

import hashlib
import imaplib
import re
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import imap
from .model import MAX_EMAIL, Register

WEB_DEFAULTS = {'folder': '', 'minutes': 0, 'descendants': False}


@dataclass
class ScanResult:
    imported: int = 0
    skipped: int = 0
    issues: list[str] = field(default_factory=list)


def profile_settings(register):
    return register.profile(defaults=WEB_DEFAULTS)


def previous_year():
    return str(datetime.now(timezone(timedelta(hours=3))).year - 1)


def list_folders(profile, secret):
    with ExitStack() as session:
        client = session.enter_context(imap.connection(profile, secret))
        response = client.list_mailboxes()
    return [{'key': raw.hex(), 'parts': parts, 'selectable': selectable}
            for raw, parts, selectable in imap.folder_entries(response)]


def synchronize(profile, secret, data, storage, lock, stop, *, stage=None, import_lock=None, **registry):
    account = f"{profile['host']}:{profile['port']}:{profile['login'].lower()}"
    key = hashlib.sha256(account.encode()).hexdigest()[:20]
    result = ScanResult()
    with imap.connection(profile, secret) as client:
        response = client.list_mailboxes()
        folders = list(imap.folders(response, profile['folder'], profile['descendants'],
                                   folder_key=profile.get('folder_key', '')))
        for folder, label in folders:
            if stop.is_set():
                break
            try:
                sync_folder(client, folder, key, profile, data, storage, lock, stop, result,
                            stage=stage, import_lock=import_lock, **registry)
            except (OSError, ValueError, RuntimeError, imaplib.IMAP4.error) as error:
                result.issues.append(f'{label} — {error}')
                if isinstance(error, (OSError, imaplib.IMAP4.abort)):
                    break
    return result


def sync_folder(client, folder, key, profile, data, storage, lock, stop, result, *,
                stage=None, import_lock=None, **registry):
    report = stage or (lambda _: None)
    report('Поиск писем в папке')
    epoch, uids = imap.snapshot(client, folder)
    origin_prefix = f'imap:{key}:{folder.hex()}:{epoch}:'
    discovered = {int(number) for number in uids if number.isdigit()} - {0}
    with lock, closing(Register(data, storage, **registry)) as register:
        known = register.known_origins(origin_prefix)
    pending = sorted(number for number in discovered if f'{origin_prefix}{number}' not in known)
    result.skipped += len(discovered) - len(pending)
    if not pending or stop.is_set():
        return
    with closing(Register(data, storage, **registry)) as register:
        for number in pending:
            if stop.is_set():
                break
            origin = origin_prefix + str(number)
            try:
                report('Скачивание письма и вложений')
                raw, received = fetch_message(client, str(number), stop)
            except ValueError as error:
                result.issues.append(f'Письмо {number} — {error}')
                continue
            if stop.is_set():
                break
            try:
                report('Ожидание записи')
                with (import_lock or lock):
                    report('Разбор письма')
                    register.refresh_stage_size()
                    previous = register.db.execute('SELECT 1 FROM email_sources WHERE origin=?', (origin,)).fetchone()
                    ident = register.ingest(raw, origin, received=received, period=profile['period'],
                                            progress=report, deduplicate=True)
                    initial_origin = register.db.execute('SELECT origin FROM emails WHERE id=?', (ident,)).fetchone()[0]
            except (OSError, ValueError) as error:
                result.issues.append(f'Письмо {number} — {error}')
                continue
            if previous or initial_origin != origin:
                result.skipped += 1
            else:
                result.imported += 1


def fetch_message(client, uid, stop):
    status, meta = client.uid('FETCH', uid, '(UID RFC822.SIZE INTERNALDATE)')
    header = next((piece for piece in meta or () if isinstance(piece, bytes)
                   and imap.matches_uid(piece, uid) and b'RFC822.SIZE' in piece), b'')
    size = re.search(rb'RFC822.SIZE (\d+)', header)
    received = re.search(rb'INTERNALDATE "([^"]+)"', header)
    if status != 'OK' or size is None or int(size[1]) > MAX_EMAIL:
        raise ValueError('Письмо недоступно или превышает лимит')
    return imap.read_message(client, uid, int(size[1]), stop), received[1].decode() if received else ''
