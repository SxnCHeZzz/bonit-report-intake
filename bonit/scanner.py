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
SELEX_EVIDENCE = 'ScanFDB · SHOZ и племрегистр'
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


def selex_direction(reg, file, version, archived):
    from . import breeding, farm_match, farms

    scan = file['scan']
    if not version or not file['region_confirmed'] or not file['period']:
        return ''
    detected = breeding.region_code(scan.get('region') or '')
    if detected and detected != file['region']:
        return ''
    if file['manual']:
        entry = farms.translated(reg.db, file['entry'], version)
        row = reg.db.execute('SELECT activity FROM breeding_entries WHERE id=? AND region=?',
                             (entry, file['region'])).fetchone()
        if not row or farms.extra_document_entries(reg.db, file['id']):
            return ''
        return farm_match.activity_direction(row['activity'])

    match = breeding.resolve(reg.db, file, version, archived=archived)
    preferred = match.get('confirmed') or match.get('suggested')
    candidates = match.get('candidates', [])
    if preferred:
        row = next(r for r in candidates if r['id'] == preferred)
        return farm_match.activity_direction(row['activity'])
    if match.get('linked') or not candidates:
        return ''
    # Missing fields cannot distinguish two activities. A contradictory value rules a row out.
    possible = [r for r in candidates if 'different' not in r['checks'].values()]
    directions = {farm_match.activity_direction(r['activity']) for r in possible}
    if len(directions) != 1:
        return ''
    if not any(r['checks']['kpp'] == 'match' or
               (r['checks']['breed'] == r['checks']['district'] == 'match') for r in possible):
        return ''
    return directions.pop()


def refresh_selex(reg, *, email_id=None, period=None, region=None):
    """Recheck only pending classifications, using the latest scan and the year's book."""
    db = reg.db
    latest = db.execute('SELECT max(id) FROM breeding_imports').fetchone()[0]
    pinned = dict(db.execute('SELECT period,version FROM farm_plans'))
    rows = db.execute("""SELECT f.id,f.email_id,f.kind,f.direction,f.evidence,e.region,e.period,
        e.region_confirmed,s.id AS attempt,s.result,d.revision AS manual,d.entry
        FROM files f JOIN emails e ON e.id=f.email_id
        JOIN database_scans s ON s.id=(SELECT max(id) FROM database_scans WHERE file_id=f.id)
        LEFT JOIN farm_documents d ON d.file_id=f.id AND d.region=e.region AND d.period=e.period
        WHERE f.file_format='.fdb' AND f.state='stored' AND f.review='pending'
        AND f.evidence<>'Решение оператора' AND (f.kind='' OR f.evidence=?
            OR (f.kind=? AND lower(f.name)='selex.fdb'))
        AND s.status IN ('ok','partial') AND s.sha256=f.sha256
        AND (? IS NULL OR e.id=?) AND (? IS NULL OR e.period=?) AND (? IS NULL OR e.region=?)""",
        (SELEX_EVIDENCE, DAIRY, email_id, email_id, period, period, region, region))
    for row in rows:
        file = dict(row, scan=json.loads(row['result']))
        if file['scan'].get('type') != 'SELEX':
            continue
        version = pinned.get(file['period'], latest)
        direction = selex_direction(reg, file, version, version != latest)
        kind = {'молочный': DAIRY, 'мясной': BEEF}.get(direction, '')
        if not kind and file['evidence'] != SELEX_EVIDENCE:
            continue
        if kind == file['kind']:
            continue
        evidence = SELEX_EVIDENCE if kind else 'Нужна классификация оператором'
        db.execute('UPDATE files SET kind=?,direction=?,evidence=? WHERE id=?',
                   (kind, direction, evidence, file['id']))
        missing = validate(file['scan'], kind)
        db.execute('UPDATE database_scans SET status=?,issue=? WHERE id=?',
                   ('partial' if missing else 'ok', 'Часть показателей недоступна' if missing else '',
                    file['attempt']))
        db.execute('UPDATE emails SET revision=revision+1 WHERE id=?', (file['email_id'],))
        if reg.regional_storage and direction != file['direction']:
            reg.queue_layout(file['email_id'])
        reg.audit('Категория СЕЛЭКС по племрегистру', file['id'],
                  {'было': file['kind'], 'стало': kind, 'версия': version, 'проверка': file['attempt']})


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
        if status in ('ok', 'partial') and result['type'] == 'SELEX':
            refresh_selex(reg, email_id=job['email_id'])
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
