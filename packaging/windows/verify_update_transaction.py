"""Exercise the installed update runner against an isolated Windows profile."""

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing
from email.message import EmailMessage
from http.cookiejar import CookieJar
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from bonit import __version__, update_transaction as transaction
from bonit.web_registry import read_location


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_health(url):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            with opener.open(url + '/api/health', timeout=2) as response:
                health = json.load(response)
            if health.get('app') == 'bonit-report-intake' and health.get('version') == __version__:
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f'Bonit {__version__} did not start at {url}')


def login(url, setup=False):
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    body = json.dumps({'email': 'fixture@example.test', 'password': 'Fixture only 123!', 'setup': setup}).encode()
    request = Request(url + '/api/login', body, {'Content-Type': 'application/json', 'X-Bonit-Request': 'workspace'})
    deadline = time.monotonic() + 10
    while True:
        try:
            with opener.open(request, timeout=10) as response:
                require(response.status == 200, 'Could not log in with the fixture account')
            return opener
        except HTTPError as error:
            if error.code != 503 or time.monotonic() >= deadline:
                raise
            error.close()
            time.sleep(0.2)


def check_register(opener, url):
    """Use the installed server to import an XLSX, save a plan and export a gap."""
    book = BytesIO()
    activity = 'Мясное скотоводство'
    with ZipFile(book, 'w') as archive:
        archive.writestr('xl/workbook.xml', '''
            <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
                xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
              <sheets><sheet name="Test" r:id="r1"/></sheets>
            </workbook>''')
        archive.writestr('xl/_rels/workbook.xml.rels', '''
            <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
              <Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
                  Target="worksheets/sheet1.xml"/>
            </Relationships>''')
        rows = [
            ('Регион', 'Вид деятельности', 'ИНН', 'КПП', 'Наименование', 'Порода'),
            ('Ростовская область', activity, '7707083893', '770701001', 'Учебное хозяйство', 'Калмыцкая'),
        ]
        sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        for number, row in enumerate(rows, 1):
            sheet += f'<row r="{number}">'
            for col, value in zip('CDEFGL', row):
                sheet += f'<c r="{col}{number}" t="inlineStr"><is><t>{value}</t></is></c>'
            sheet += '</row>'
        archive.writestr('xl/worksheets/sheet1.xml', sheet + '</sheetData></worksheet>')

    def post(path, body, content_type='application/json'):
        request = Request(url + path, body, {'X-Bonit-Request': 'workspace', 'Content-Type': content_type})
        with opener.open(request, timeout=15) as response:
            return response.read()

    imported = json.loads(post('/api/breeding/import', book.getvalue(), 'application/octet-stream'))
    with opener.open(url + '/api/farms/2025', timeout=15) as response:
        draft = json.load(response)
    require('КРС-9' in draft['suggested_rules'][activity], 'Missing beef cattle requirements')
    rules = {activity: ['КРС-9']}
    post('/api/farms', json.dumps(dict(action='plan', period='2025', version=imported['version'],
                                       revision=draft['plan']['revision'], rules=rules)).encode())
    with opener.open(url + '/api/farms/2025', timeout=15) as response:
        report = json.load(response)
    group, = report['groups']
    require(group['region'] == '61' and group['missing'] == ['КРС-9'], 'Incorrect farm coverage')
    selection = dict(ids=[str(group['id'])], snapshot=report['snapshot'])
    exported = post('/api/farms/2025/xlsx', json.dumps(selection).encode())
    with ZipFile(BytesIO(exported)) as archive:
        require('КРС-9'.encode() in archive.read('xl/worksheets/sheet1.xml'), 'Missing form in the export')
    print('Installed breeding register, annual plan and XLSX export verified.')


def import_message(opener, url):
    message = EmailMessage()
    message['From'] = 'fixture@example.test'
    message['Subject'] = 'Update transaction fixture'
    message.set_content('Synthetic message for a Windows installer check.')
    message.add_attachment(b'code,value\r\n1,bonit\r\n', maintype='text', subtype='csv', filename='fixture.csv')
    request = Request(url + '/api/eml', message.as_bytes(), {
        'X-Bonit-Request': 'workspace', 'X-File-Name': 'fixture.eml', 'Content-Type': 'message/rfc822',
    })
    with opener.open(request, timeout=15) as response:
        return json.load(response)['id']


def read_message(opener, url, ident):
    with opener.open(f'{url}/api/letters/{ident}', timeout=10) as response:
        letter = json.load(response)
    require(letter['id'] == ident and len(letter['files']) == 2, 'The fixture letter or its files are missing')
    contents = {}
    for entry in letter['files']:
        with opener.open(f"{url}/api/files/{entry['id']}/source", timeout=10) as response:
            contents[entry['id']] = response.read()
    return contents


def stop_fixture_app(executable, env):
    powershell = Path(env['SYSTEMROOT']) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
    command = """
        $ErrorActionPreference = 'Stop'
        # The finally block also runs after the fixture has already stopped.
        # A missing -Name match makes powershell.exe exit 1 even with SilentlyContinue.
        Get-Process | Where-Object {
            $_.ProcessName -eq 'Bonit' -and $_.Path -eq $env:BONIT_SMOKE_EXECUTABLE
        } |
            ForEach-Object {
                $_.Kill()
                if (-not $_.WaitForExit(15000)) { throw 'Bonit fixture server did not stop' }
            }
    """
    subprocess.run([powershell, '-NoProfile', '-NonInteractive', '-Command', command],
                   env={**env, 'BONIT_SMOKE_EXECUTABLE': str(executable)}, timeout=30, check=True)


def check_sqlite(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                and not db.execute('PRAGMA foreign_key_check').fetchall(), f'Invalid SQLite database: {path.name}')


def hashes(root):
    return {path.relative_to(root): transaction.file_hash(path)
            for path in root.rglob('*') if path.is_file()}


def run_transaction(data, app, installer, env, database, storage, identity, version):
    ident = uuid.uuid4().hex
    job = transaction.job_directory(data, ident)
    job.mkdir(parents=True)
    staged = job / transaction.INSTALLER
    shutil.copyfile(installer, staged)
    plan = {
        'app': str(app), 'database': str(database), 'storage': str(storage), 'identity': identity,
        'version': version, 'sha256': transaction.file_hash(staged), 'size': staged.stat().st_size,
    }
    transaction.prepare_runner(data, job, plan)
    transaction.phase(data, ident, 'queued', 'Windows CI fixture')
    previous = job / 'previous' / transaction.EXE
    subprocess.run([previous, '--update-run', ident], cwd=previous.parent, env=env, timeout=240, check=True)
    state = transaction.state(data)
    require(state.get('id') == ident, f'Missing updater state for {ident}')
    transitions = []
    for line in (transaction.directory(data) / 'update.log').read_text(encoding='utf-8').splitlines():
        fields = line.split(maxsplit=4)
        if len(fields) >= 4 and fields[2] == ident:
            transitions.append(fields[3])
    require((job / 'installer.log').is_file(), f'Inno Setup did not run. Update phases: {transitions}')
    require((job / 'backup' / 'complete.json').is_file(), 'The updater did not finish its backup')
    check_sqlite(job / 'backup' / 'registry.sqlite3')
    check_sqlite(job / 'backup' / 'access.sqlite3')
    require(read_location(job / 'backup' / 'registry.sqlite3') == (identity, storage),
            'The backup does not identify the existing registry and storage')
    return state['phase'], transitions, job / 'backup'


def main(installer, work):
    require(os.name == 'nt', 'This installer check requires Windows')
    installer = installer.resolve(strict=True)
    work = work.resolve()
    work.mkdir(parents=True)
    app = work / 'Bonit with spaces'
    executable = app / transaction.EXE
    profile = work / 'profile'
    data = profile / 'Bonit Workspace'
    storage = work / 'documents'
    data.mkdir(parents=True)
    env = {**os.environ, 'LOCALAPPDATA': str(profile), 'BROWSER': 'cmd /c rem %s'}
    system_root = Path(env['SYSTEMROOT'])
    env['PATH'] = os.pathsep.join(map(str, (system_root / 'System32', system_root)))
    env.pop('BONIT_LIBARCHIVE', None)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    settings = {'port': port, 'storage': str(storage)}
    config = data / 'server.json'
    config.write_text(json.dumps(settings), encoding='utf-8')
    config_bytes = config.read_bytes()
    subprocess.run([installer, '/SP-', '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
                    '/NOCLOSEAPPLICATIONS', f'/DIR={app}'], env=env, timeout=120, check=True)
    try:
        seed = subprocess.Popen([executable], cwd=app, env=env)
        try:
            wait_health(url)
            client = login(url, setup=True)
            check_register(client, url)
            ident = import_message(client, url)
            original = read_message(client, url, ident)
        finally:
            if seed.poll() is None:
                seed.terminate()
            seed.wait(timeout=20)
        database = Path(transaction.read_json(data / 'web-location.json')['database'])
        identity, actual_storage = read_location(database)
        require(actual_storage == storage, 'The fixture profile opened an unexpected storage directory')
        fixture_hashes = {hashlib.sha256(contents).hexdigest() for contents in original.values()}

        # Inno removes this obsolete DLL. Its restoration proves the rollback
        # restored the previous directory after a real setup modified it.
        marker = app / '_internal' / 'python313.dll'
        for requested, terminal in ((__version__, 'restarted'), ('999.999.999', 'failed')):
            marker.write_bytes(b'CI marker that Inno Setup removes')
            before = hashes(app) if terminal == 'failed' else None
            finished, transitions, backup = run_transaction(data, app, installer, env, database, storage, identity, requested)
            expected = ['queued', 'backup', 'installing', 'verifying']
            expected += ['restarted'] if terminal == 'restarted' else ['rolling_back', 'failed']
            require(finished == terminal and transitions == expected, f'Unexpected update phases: {transitions}')
            wait_health(url)
            require(read_message(login(url), url, ident) == original, 'The update changed fixture IDs or file bytes')
            stop_fixture_app(executable, env)
            require(config.read_bytes() == config_bytes, 'The update changed launch settings')
            require((backup / 'profile' / 'server.json').read_bytes() == config_bytes,
                    'The backup did not save launch settings')
            require(fixture_hashes.issubset(hashes(backup / 'documents').values()),
                    'The backup did not save both fixture files')
            require(read_location(database) == (identity, storage), 'The update changed the registry identity')
            check_sqlite(database)
            check_sqlite(data / 'web-access.sqlite3')
            if before is None:
                require(not marker.exists(), 'Inno Setup did not replace the old runtime files')
            else:
                require(hashes(app) == before, 'The rollback did not restore the full installed directory')
        print('Installed transaction and forced rollback verified: setup, backup, relaunch, account, registry and files.')
    finally:
        stop_fixture_app(executable, env)


if __name__ == '__main__':
    main(*map(Path, sys.argv[1:]))
