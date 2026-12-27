"""One private Firebird copy at a time. Never attach the stored original."""
import hashlib
import json
import logging
import math
import os
from datetime import date
from pathlib import Path
import subprocess
import sys
import tempfile

BULLS = 'Картотека быков'
DAIRY = 'Селэкс — молочный скот'
BEEF = 'Селэкс — мясной скот'
STATUS = {'queued': 'В очереди', 'running': 'Сканируется', 'ok': 'Проверено',
          'partial': 'Частичные показатели', 'error': 'Ошибка'}
ERRORS = {3: 'Не настроена учётная запись Firebird на сервере Bonit.',
          4: 'Превышено время сканирования.', 5: 'Не удалось определить владельца базы по SHOZ.',
          6: 'Не удалось открыть базу. Проверьте Firebird, права доступа и формат файла.'}


def validate(result, kind):
    if not isinstance(result, dict) or result.get('version') != 1 or result.get('type') not in ('SELEX', 'BULLS'):
        raise ValueError('Неизвестный формат ответа ScanFDB')
    if not all(type(result.get(k)) is int and result[k] > 0 for k in ('nhoz', 'nobl')):
        raise ValueError('Не удалось определить NHOZ и NOBL')
    if not isinstance(result.get('farm'), str) or not result['farm'].strip():
        raise ValueError('В SHOZ отсутствует название хозяйства')
    m = result.get('metrics')
    if not isinstance(m, dict):
        raise ValueError('Нет результатов измерений')
    keys = ('semen_date', 'semen', 'bulls') if result['type'] == 'BULLS' else ('calving', 'breeds', 'milk')
    for key in keys:
        v = m.get(key)
        if v is None:
            continue
        if key in ('breeds', 'semen'):
            if not isinstance(v, dict) or not all(k.isdecimal() and type(n) in (float, int)
                                                 and math.isfinite(n) and n >= 0 for k, n in v.items()):
                raise ValueError('Некорректное распределение')
        elif key == 'bulls':
            if type(v) is not int or v < 0:
                raise ValueError('Некорректное количество записей')
        elif not isinstance(v, str) or date.fromisoformat(v).isoformat() != v:
            raise ValueError('Некорректная дата')
    return [k for k in keys if (m.get(k) is None or m[k] == {}) and not (k == 'milk' and kind == BEEF)]


def run_worker(path):
    binary = Path(__file__).with_name('scanner') / 'ScanFDB.exe'
    command = [str(binary)]
    if not binary.is_file():
        if getattr(sys, 'frozen', False):
            raise ValueError('Модуль ScanFDB отсутствует в сборке Bonit.')
        dll = binary.parents[2] / 'scanner/bin/Release/net8.0/ScanFDB.dll'
        if not dll.is_file():
            raise ValueError('Модуль ScanFDB отсутствует в сборке Bonit.')
        command = ['dotnet', str(dll)]
    proc = subprocess.run([*command, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=125,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if proc.returncode:
        raise ValueError(ERRORS.get(proc.returncode, 'Не удалось выполнить ScanFDB.'))
    if len(proc.stdout) > 12 * 1024 * 1024:
        raise ValueError('Слишком большой ответ ScanFDB')
    return json.loads(proc.stdout)


def initialize(db):
    db.execute("UPDATE database_scans SET status='queued' WHERE status='running'")
    db.execute("""INSERT INTO database_scans(file_id,sha256,status)
        SELECT id,sha256,'queued' FROM files f WHERE file_format='.fdb' AND state='stored'
        AND NOT EXISTS (SELECT 1 FROM database_scans WHERE file_id=f.id AND sha256=f.sha256)""")


def scan_one(server):
    with server.lock, server.register() as reg, reg.db:
        job = reg.db.execute("""SELECT f.*, s.id AS attempt FROM database_scans s JOIN files f ON f.id=s.file_id
            WHERE s.status='queued' AND f.state='stored' ORDER BY s.id LIMIT 1""").fetchone()
        if not job:
            return False
        reg.db.execute("UPDATE database_scans SET status='running' WHERE id=?", (job['attempt'],))
        storage = reg.storage
    directory = []
    status, issue, result = 'error', '', {}
    try:
        if not os.getenv('BONIT_FB_USER') or not os.getenv('BONIT_FB_PASSWORD'):
            raise ValueError(ERRORS[3])
        with server.temporary_capacity(job['size']), tempfile.TemporaryDirectory(
                dir=os.getenv('BONIT_FB_TEMP') or server.data, prefix='bonit-scan-') as tmp:
            copy = Path(tmp).resolve() / 'input.fdb'
            with server.lock, server.register() as reg:
                if reg.storage != storage:
                    raise ValueError('Изменилось хранилище. Повторите проверку.')
                reg.verify_storage()
                source = reg.file_path(job)
            digest = hashlib.sha256()
            with source.open('rb') as src, copy.open('xb') as dst:
                while chunk := src.read(1024 * 1024):
                    if dst.tell() + len(chunk) > job['size']:
                        raise ValueError('Изменился размер файла')
                    digest.update(chunk)
                    dst.write(chunk)
            if digest.hexdigest() != job['sha256']:
                raise ValueError('Контрольная сумма файла изменилась')
            data = run_worker(copy)
            missing = validate(data, job['kind'])
            from .breeding import observations
            directory = observations(data.pop('shoz', None))
            result = data
            status = 'partial' if missing else 'ok'
            if missing:
                issue = 'Часть показателей недоступна'
    except subprocess.TimeoutExpired:
        issue = ERRORS[4]
    except ValueError as exc:
        issue = str(exc)[:240]
    except (OSError, RuntimeError):
        issue = 'Проверьте доступность хранилища, временной папки и ScanFDB.'
    with server.lock, server.register() as reg, reg.db:
        if directory:
            reg.db.executemany("INSERT OR IGNORE INTO shoz_scan_evidence VALUES(?,?,?,?,?)",
                               ((*row, job['attempt']) for row in directory))
        reg.db.execute("""UPDATE database_scans SET status=?,issue=?,result=?,finished=CURRENT_TIMESTAMP
            WHERE id=? AND status='running'""", (status, issue, json.dumps(result), job['attempt']))
        reg.db.execute('UPDATE emails SET revision=revision+1 WHERE id=?', (job['email_id'],))
        if status in ('ok', 'partial') and result['type'] == 'BULLS':
            reg.db.execute("""UPDATE files SET kind=?, evidence='ScanFDB · G_CONSTB'
                WHERE id=? AND kind='' AND review='pending'""", (BULLS, job['id']))
    return True


def loop(server):
    while not server.stop.is_set():
        try:
            with server.updates.request() as admitted:
                if admitted and scan_one(server):
                    continue
        except Exception:
            logging.getLogger(__name__).exception('Сбой очереди ScanFDB')
            try:
                with server.lock, server.register() as reg, reg.db:
                    reg.db.execute("""UPDATE database_scans SET status='error', issue='Сбой проверки',
                        finished=CURRENT_TIMESTAMP WHERE status='running'""")
            except Exception:
                logging.getLogger(__name__).exception('Реестр ScanFDB недоступен')
        server.stop.wait(5)
